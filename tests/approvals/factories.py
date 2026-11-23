import datetime
import string

import factory.fuzzy
from django.utils import timezone
from faker import Faker

from itou.approvals.enums import (
    ApprovalStatus,
    Origin,
    ProlongationReason,
    ProlongationRequestDenyProposedAction,
    ProlongationRequestDenyReason,
    ProlongationRequestStatus,
)
from itou.approvals.models import (
    Approval,
    CancelledApproval,
    Prolongation,
    ProlongationRequest,
    ProlongationRequestDenyInformation,
    Suspension,
)
from itou.approvals.utils import SUSPENSION_DURATION_BEFORE_APPROVAL_CLOSABLE
from itou.companies.enums import CompanyKind
from itou.job_applications.enums import JobApplicationState, SenderKind
from tests.companies.factories import CompanyFactory, ContractFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.files.factories import FileFactory
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.users.factories import JobSeekerFactory, JobSeekerProfileFactory, PrescriberFactory
from tests.utils.factory_boy import AutoNowOverrideMixin


fake = Faker("fr_FR")


class ApprovalFactory(AutoNowOverrideMixin, factory.django.DjangoModelFactory):
    class Meta:
        model = Approval
        skip_postgeneration_save = True

    class Params:
        # Use old (but realistic) dates so `expired` can be used anywhere without triggering specials cases
        expired = factory.Trait(
            start_at=factory.Faker("date_between", start_date="-5y", end_date="-3y"),
            end_at=factory.Faker("date_between", start_date="-3y", end_date="-2y"),
        )
        origin_pe_approval = factory.Trait(origin=Origin.PE_APPROVAL, eligibility_diagnosis=None)
        origin_ai_stock = factory.Trait(origin=Origin.AI_STOCK, eligibility_diagnosis=None)
        for_snapshot = factory.Trait(
            number="999999999999",
            user__for_snapshot=True,
            start_at=datetime.date(2000, 1, 1),
            end_at=datetime.date(3000, 1, 1),
            origin_pe_approval=True,
        )
        with_diagnosis_from_employer = factory.Trait(
            eligibility_diagnosis=factory.SubFactory(
                IAEEligibilityDiagnosisFactory, from_employer=True, job_seeker=factory.SelfAttribute("..user")
            )
        )

    user = factory.SubFactory(JobSeekerFactory)
    number = factory.fuzzy.FuzzyText(length=7, chars=string.digits, prefix=Approval.ASP_ITOU_PREFIX)
    start_at = factory.LazyFunction(timezone.localdate)
    end_at = factory.LazyAttribute(lambda obj: Approval.get_default_end_date(obj.start_at))
    eligibility_diagnosis = factory.SubFactory(
        IAEEligibilityDiagnosisFactory, from_prescriber=True, job_seeker=factory.SelfAttribute("..user")
    )
    origin_siae_kind = factory.fuzzy.FuzzyChoice(CompanyKind.siae_kinds())
    origin_siae_siret = factory.fuzzy.FuzzyText(length=13, chars=string.digits, prefix="1")
    origin_sender_kind = SenderKind.EMPLOYER
    origin_prescriber_organization_kind = ""

    @factory.post_generation
    def with_jobapplication(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            from tests.job_applications.factories import JobApplicationFactory

            eligibility_diagnosis = kwargs.pop("eligibility_diagnosis", self.eligibility_diagnosis)
            sent_by_authorized_prescriber = kwargs.pop("sent_by_authorized_prescriber", True)
            JobApplicationFactory(
                sent_by_authorized_prescriber=sent_by_authorized_prescriber,
                state=JobApplicationState.ACCEPTED,
                job_seeker=self.user,
                with_iae_eligibility_diagnosis=True,
                eligibility_diagnosis=eligibility_diagnosis,
                approval=self,
                **kwargs,
            )

    @factory.post_generation
    def with_ongoing_contract(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            company = kwargs.pop("company", self.jobapplication_set.first().to_company)
            start_date = kwargs.pop("start_date", timezone.localdate())
            end_date = kwargs.pop("end_date", None)
            ContractFactory(
                job_seeker=self.user,
                company=company,
                start_date=start_date,
                end_date=end_date,
                **kwargs,
            )

    @factory.post_generation
    def with_status(obj, create, extracted, **kwargs):
        if extracted:
            match extracted:
                case ApprovalStatus.VALID:
                    obj.start_at = timezone.localdate()
                    obj.end_at = Approval.get_default_end_date(obj.start_at)
                case ApprovalStatus.FUTURE:
                    obj.start_at = timezone.localdate() + datetime.timedelta(days=30)
                    obj.end_at = Approval.get_default_end_date(obj.start_at)
                case ApprovalStatus.SUSPENDED:
                    obj.start_at = timezone.localdate() - datetime.timedelta(Approval.DEFAULT_APPROVAL_DAYS / 2)
                    suspension = SuspensionFactory(approval=obj, start_at=timezone.localdate())
                    obj.end_at = suspension.end_at + datetime.timedelta(Approval.DEFAULT_APPROVAL_DAYS / 2)
                case ApprovalStatus.EXPIRED:
                    obj.start_at = timezone.localdate() - datetime.timedelta(Approval.DEFAULT_APPROVAL_DAYS + 1)
                    obj.end_at = Approval.get_default_end_date(obj.start_at)
                case _:
                    raise ValueError(f"Invalid status={extracted}")
            obj.save()


class CancelledApprovalFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = CancelledApproval

    number = factory.fuzzy.FuzzyText(length=7, chars=string.digits, prefix=Approval.ASP_ITOU_PREFIX)
    start_at = factory.LazyFunction(timezone.localdate)
    end_at = factory.LazyAttribute(lambda obj: Approval.get_default_end_date(obj.start_at))

    user_first_name = factory.Faker("first_name")
    user_last_name = factory.Faker("last_name")
    user_birthdate = factory.fuzzy.FuzzyDate(datetime.date(1968, 1, 1), datetime.date(2000, 1, 1))

    origin_siae_kind = factory.fuzzy.FuzzyChoice(CompanyKind.siae_kinds())
    origin_siae_siret = factory.fuzzy.FuzzyText(length=13, chars=string.digits, prefix="1")
    origin_sender_kind = SenderKind.EMPLOYER
    origin_prescriber_organization_kind = ""

    @factory.lazy_attribute
    def user_nir(self):
        return JobSeekerProfileFactory.build(birthdate=self.user_birthdate).nir


class SuspensionFactory(AutoNowOverrideMixin, factory.django.DjangoModelFactory):
    """Generate a Suspension() object for unit tests."""

    class Meta:
        model = Suspension

    class Params:
        # Makes the approval eligible for closure on its own (see can_close_approval).
        long_enough_to_close = factory.Trait(
            start_at=factory.LazyFunction(
                lambda: (
                    timezone.localdate() - SUSPENSION_DURATION_BEFORE_APPROVAL_CLOSABLE - datetime.timedelta(days=2)
                )
            ),
        )

    approval = factory.SubFactory(ApprovalFactory)
    start_at = factory.Faker(
        "date_between",
        start_date=factory.SelfAttribute("..approval.start_at"),
        end_date=factory.LazyFunction(timezone.localdate),
    )
    end_at = factory.LazyAttribute(lambda obj: Suspension.get_max_end_at(obj.start_at))
    siae = factory.SubFactory(CompanyFactory)


class BaseProlongationFactory(factory.django.DjangoModelFactory):
    class Meta:
        abstract = True

    class Params:
        for_snapshot = factory.Trait(
            pk=666,
            approval__for_snapshot=True,
            start_at=factory.SelfAttribute("approval.start_at"),
            declared_by_siae__for_snapshot=True,
            reason=ProlongationReason.SENIOR.value,
            report_file=factory.SubFactory(FileFactory, for_snapshot=True),
            require_phone_interview=True,
            contact_email="email@example.com",
            contact_phone="+33123456789",
            created_at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC),
        )

    approval = factory.SubFactory(ApprovalFactory)
    start_at = factory.Faker(
        "date_between",
        start_date=factory.SelfAttribute("..approval.start_at"),
        end_date=factory.LazyFunction(timezone.localdate),
    )
    end_at = factory.LazyAttribute(lambda obj: obj.start_at + datetime.timedelta(days=30))
    reason = ProlongationReason.COMPLETE_TRAINING.value
    reason_explanation = "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
    declared_by = factory.LazyAttribute(lambda obj: obj.declared_by_siae.members.first())
    declared_by_siae = factory.SubFactory(CompanyFactory, with_membership=True, subject_to_iae_rules=True)
    created_by = factory.SelfAttribute("declared_by")


class ProlongationRequestFactory(BaseProlongationFactory):
    prescriber_organization = factory.SubFactory(
        PrescriberOrganizationFactory,
        authorized=True,
    )
    assigned_to = factory.SubFactory(
        PrescriberFactory, membership__organization=factory.SelfAttribute("...prescriber_organization")
    )

    class Meta:
        model = ProlongationRequest

    class Params:
        processed = factory.Trait(
            processed_by=factory.SelfAttribute("assigned_to"),
            processed_at=factory.Maybe(
                "for_snapshot",
                datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC),
                factory.LazyFunction(timezone.now),
            ),
        )
        for_snapshot = factory.Trait(
            **BaseProlongationFactory._meta.parameters["for_snapshot"].overrides,
            prescriber_organization__for_snapshot=True,
            assigned_to__for_snapshot=True,
        )


class ProlongationRequestDenyInformationFactory(factory.django.DjangoModelFactory):
    request = factory.SubFactory(ProlongationRequestFactory, status=ProlongationRequestStatus.DENIED, processed=True)
    reason = factory.fuzzy.FuzzyChoice(ProlongationRequestDenyReason)
    reason_explanation = factory.Faker("paragraph")

    proposed_actions = factory.Maybe(
        "with_proposed_actions",
        yes_declaration=factory.fuzzy.FuzzyChoice(ProlongationRequestDenyProposedAction, getter=lambda c: [c]),
    )
    proposed_actions_explanation = factory.Maybe("proposed_actions", yes_declaration=factory.Faker("paragraph"))

    class Meta:
        model = ProlongationRequestDenyInformation

    class Params:
        with_proposed_actions = factory.LazyAttribute(lambda o: o.reason == ProlongationRequestDenyReason.IAE)
        for_snapshot = factory.Trait(
            request__for_snapshot=True,
            reason=ProlongationRequestDenyReason.IAE,
            reason_explanation="[reason_explanation]",
            proposed_actions=list(ProlongationRequestDenyProposedAction),
            proposed_actions_explanation="[proposed_actions_explanation]",
        )


class ProlongationFactory(AutoNowOverrideMixin, BaseProlongationFactory):
    validated_by = factory.SubFactory(PrescriberFactory, membership__organization__authorized=True)

    class Meta:
        model = Prolongation
        skip_postgeneration_save = True

    class Params:
        for_snapshot = factory.Trait(
            **BaseProlongationFactory._meta.parameters["for_snapshot"].overrides,
            validated_by__for_snapshot=True,
        )

    @factory.post_generation
    def with_request(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            self.request = ProlongationRequestFactory(
                status=ProlongationRequestStatus.GRANTED,
                processed_at=timezone.now(),
                processed_by=self.validated_by,
                updated_by=self.validated_by,
                **{
                    field: getattr(self, field)
                    for field in (
                        "approval",
                        "start_at",
                        "end_at",
                        "reason",
                        "reason_explanation",
                        "declared_by",
                        "declared_by_siae",
                        "prescriber_organization",
                        "created_by",
                        "report_file",
                        "require_phone_interview",
                        "contact_email",
                        "contact_phone",
                    )
                    if getattr(self, field)
                }
                | kwargs,
            )
            self.save(update_fields=("request", "updated_at"))
