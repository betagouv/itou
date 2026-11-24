import enum

from itou.utils.ordering import OrderEnum


class JobSeekerSessionKinds(enum.StrEnum):
    CHECK_NIR_JOB_SEEKER = "job-seeker-check-nir-job-seeker"
    GET_OR_CREATE = "job-seeker-get-or-create"
    UPDATE = "job-seeker-update"


class JobSeekerOrder(OrderEnum):
    FULL_NAME_ASC = "full_name"
    FULL_NAME_DESC = "-full_name"
    LAST_ACTION_AT_ASC = "last_action_at"
    LAST_ACTION_AT_DESC = "-last_action_at"
    JOB_APPLICATIONS_NB_ASC = "job_applications_nb"
    JOB_APPLICATIONS_NB_DESC = "-job_applications_nb"
    ADVISORS_NB_ASC = "active_advisors_nb"
    ADVISORS_NB_DESC = "-active_advisors_nb"


# As in gip-inclusion/les-emplois#9357, for the "Prochaines étapes" experiment: the most relevant action for each
# job seeker of the list, by priority.
class ActionForJobSeeker(enum.IntEnum):
    PROLONG_IAE_PASS = 0
    FILL_REPORT = 1
    ASK_FOR_REPORT = 2
    EVALUATE_IAE_ELIGIBILITY = 3
    APPLY = 4

    # Make the Enum work in Django's templates
    # See :
    # - https://docs.djangoproject.com/en/dev/ref/templates/api/#variables-and-lookups
    # - https://github.com/django/django/pull/12304
    do_not_call_in_templates = enum.nonmember(True)


# The experiment's « Action attendue » filter, on ActionForJobSeeker: the prescribers' actions.
EXPECTED_ACTION_CHOICES = [
    (str(ActionForJobSeeker.PROLONG_IAE_PASS.value), "Prolongation à traiter"),
    (str(ActionForJobSeeker.ASK_FOR_REPORT.value), "Bilan à demander"),
    (str(ActionForJobSeeker.EVALUATE_IAE_ELIGIBILITY.value), "Éligibilité à valider"),
    (str(ActionForJobSeeker.APPLY.value), "Rien d’urgent"),
]
