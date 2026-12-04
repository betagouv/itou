from itou.job_applications.utils import xp_ref_iae_departments
from itou.users.models import JobSeekerAssignment


def can_orient_towards_insertion_service(request):
    return bool(request.user.is_authenticated and (request.from_employer or request.from_prescriber))


def can_register_mobilization_event(request):
    return bool(
        not request.user.is_authenticated
        or request.user.is_job_seeker
        or request.from_employer
        or request.from_prescriber
    )


def add_user_can_view_personal_information(objects, can_view, user_attr="job_seeker"):
    for obj in objects:
        obj.user_can_view_personal_information = can_view(getattr(obj, user_attr))


def can_fill_pro_support_report(request):
    return request.from_employer and request.from_iae_actor


def _is_followed_by_current_organization(request, job_seeker_id):
    return (
        JobSeekerAssignment.objects.assigned_to(request.user, request.current_organization, from_all_coworkers=True)
        .filter(job_seeker_id=job_seeker_id)
        .exists()
    )


def can_view_pro_support_report(request, report):
    if request.from_employer:
        return report.company_id == request.current_organization.pk
    if request.from_authorized_prescriber:
        return (
            report.notified_prescriber_organization_id == request.current_organization.pk
            or (report.company is not None and report.company.department in xp_ref_iae_departments(request))
            or _is_followed_by_current_organization(request, report.job_seeker_id)
        )
    return False


def can_request_pro_support_report(request, job_seeker):
    return request.from_authorized_prescriber and _is_followed_by_current_organization(request, job_seeker.pk)
