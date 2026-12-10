from django.urls import reverse

from itou.communications import NotificationCategory, registry as notifications_registry
from itou.communications.dispatch import (
    EmailNotification,
    JobSeekerNotification,
    ProfessionalNotification,
)
from itou.companies.models import Company
from itou.job_applications.enums import RefusalReason
from itou.job_applications.utils import show_afpa_ad
from itou.utils.perms.utils import _can_view_personal_information
from itou.utils.urls import get_absolute_url


class WithJobSeekersApplicationsLink:
    def get_context(self):
        context = super().get_context()
        job_application = context["job_application"]
        path = reverse(
            "job_seekers_views:details",
            kwargs={"public_id": job_application.job_seeker.public_id},
        )
        context["job_seekers_job_applications_link"] = get_absolute_url(path)
        return context


class ProxyNotification(ProfessionalNotification, EmailNotification):
    def get_context(self):
        context = super().get_context()
        job_application = context["job_application"]
        return context | {
            "can_view_personal_information": _can_view_personal_information(
                viewer=self.user,
                user=job_application.job_seeker,
                is_allowed=self.user.is_prescriber_with_authorized_org_memberships
                or isinstance(self.structure, Company),
            ),
        }


@notifications_registry.register
class JobApplicationNewForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when created"""

    name = "Confirmation d’envoi de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/new_for_job_seeker_subject.txt"
    body_template = "apply/email/new_for_job_seeker_body.md"


@notifications_registry.register
class JobApplicationNewForProxyNotification(WithJobSeekersApplicationsLink, ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when created"""

    name = "Confirmation d’envoi de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/new_for_prescriber_subject.txt"
    body_template = "apply/email/new_for_prescriber_body.md"


@notifications_registry.register
class JobApplicationNewForProfessionalNotification(ProfessionalNotification, EmailNotification):
    """Notification sent to new employers when created"""

    name = "Nouvelle candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/new_for_employer_subject.txt"
    body_template = "apply/email/new_for_employer_body.md"


@notifications_registry.register
class JobApplicationAddedToPoolForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when added to pool"""

    name = "Ajout de candidature au vivier"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/add_to_pool_for_job_seeker_subject.txt"
    body_template = "apply/email/add_to_pool_for_job_seeker_body.md"


@notifications_registry.register
class JobApplicationAddedToPoolForProxyNotification(WithJobSeekersApplicationsLink, ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when added to pool"""

    name = "Ajout au vivier d’une candidature envoyée"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/add_to_pool_for_proxy_subject.txt"
    body_template = "apply/email/add_to_pool_for_proxy_body.md"


@notifications_registry.register
class JobApplicationPostponedForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when postponed"""

    name = "Mise en attente de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/postpone_for_job_seeker_subject.txt"
    body_template = "apply/email/postpone_for_job_seeker_body.md"


@notifications_registry.register
class JobApplicationPostponedForProxyNotification(WithJobSeekersApplicationsLink, ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when postponed"""

    name = "Mise en attente d’une candidature envoyée"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/postpone_for_proxy_subject.txt"
    body_template = "apply/email/postpone_for_proxy_body.md"


@notifications_registry.register
class JobApplicationAcceptedForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when accepted"""

    name = "Confirmation d’acceptation de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/accept_for_job_seeker_subject.txt"
    body_template = "apply/email/accept_for_job_seeker_body.md"


@notifications_registry.register
class JobApplicationAcceptedForProxyNotification(ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when accepted"""

    name = "Confirmation d’acceptation de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/accept_for_proxy_subject.txt"
    body_template = "apply/email/accept_for_proxy_body.md"


@notifications_registry.register
class JobApplicationRefusedForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when transferred"""

    name = "Refus de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/refuse_subject.txt"
    body_template = "apply/email/refuse_body_for_job_seeker.md"

    def get_context(self):
        context = super().get_context()
        context["show_afpa_ad"] = show_afpa_ad(self.user)
        return context


@notifications_registry.register
class JobApplicationRefusedForProxyNotification(WithJobSeekersApplicationsLink, ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when refused"""

    name = "Refus de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/refuse_subject.txt"
    body_template = "apply/email/refuse_body_for_proxy.md"

    def is_applicable(self):
        if job_application := self.context.get("job_application"):
            return super().is_applicable() and job_application.refusal_reason != RefusalReason.AUTO
        return super().is_applicable()


@notifications_registry.register
class JobApplicationTransferredForJobSeekerNotification(JobSeekerNotification, EmailNotification):
    """Notification sent to job seeker when transferred"""

    name = "Transfert de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/transfer_job_seeker_subject.txt"
    body_template = "apply/email/transfer_job_seeker_body.md"


@notifications_registry.register
class JobApplicationTransferredForProxyNotification(WithJobSeekersApplicationsLink, ProxyNotification):
    """Notification sent to proxy (prescriber or employer/orienter) when transferred"""

    name = "Transfert d'une candidature envoyée"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/transfer_prescriber_subject.txt"
    body_template = "apply/email/transfer_prescriber_body.md"


@notifications_registry.register
class JobApplicationTransferredForProfessionalNotification(ProfessionalNotification, EmailNotification):
    """Notification sent to original employer when transferred"""

    name = "Transfert de candidature"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/transfer_source_employer_subject.txt"
    body_template = "apply/email/transfer_source_employer_body.md"


@notifications_registry.register
class JobApplicationCanceledNotification(ProxyNotification):
    name = "Embauche annulée"
    category = NotificationCategory.JOB_APPLICATION
    subject_template = "apply/email/cancel_subject.txt"
    body_template = "apply/email/cancel_body.md"
