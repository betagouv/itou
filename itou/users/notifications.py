from django.conf import settings
from django.urls import reverse

from itou.communications import NotificationCategory, registry as notifications_registry
from itou.communications.dispatch import EmailNotification, ProfessionalNotification
from itou.utils.urls import get_absolute_url


@notifications_registry.register
class OrganizationActiveMembersReminderNotification(ProfessionalNotification, EmailNotification):
    name = "Rappel périodique pour s'assurer que les membres de sa structure sont bien actifs et autorisés"
    category = NotificationCategory.MEMBERS_MANAGEMENT
    subject_template = "users/emails/check_authorized_members_email_subject.txt"
    body_template = "users/emails/check_authorized_members_email_body.md"
    can_be_disabled = False


@notifications_registry.register
class JobSeekerCreatedByProxyNotification(EmailNotification):
    name = "Invitation à accéder au compte d'un nouvel utilisateur créé par un tiers"
    category = NotificationCategory.REGISTRATION
    subject_template = "account/email/email_jobseeker_created_by_third_party_subject.txt"
    body_template = "account/email/email_jobseeker_created_by_third_party_body.md"
    can_be_disabled = False


@notifications_registry.register
class InactiveUser(EmailNotification):
    name = "Information avant suppression d'un compte utilisateur inactif"
    category = NotificationCategory.DELETION
    subject_template = "account/email/email_inactive_user_subject.txt"
    body_template = "account/email/email_inactive_user_body.md"
    can_be_disabled = False


@notifications_registry.register
class ArchiveUser(EmailNotification):
    name = "Suppression d'un compte utilisateur"
    category = NotificationCategory.DELETION
    subject_template = "account/email/email_archive_user_subject.txt"
    body_template = "account/email/email_archive_user_body.md"
    can_be_disabled = False


@notifications_registry.register
class DisablePasswordAuthNotification(EmailNotification):
    name = "Désactivation de l'authentification par mot de passe"
    category = NotificationCategory.ACCOUNT_MANAGEMENT
    subject_template = "account/email/email_disable_password_auth_subject.txt"
    body_template = "account/email/email_disable_password_auth_body.md"
    can_be_disabled = False

    def get_context(self):
        context = super().get_context()
        context["password_reset_url"] = get_absolute_url(reverse("account_reset_password"))
        return context


@notifications_registry.register
class EditJobSeekerInfoNotification(EmailNotification):
    name = "Modification des informations personnelles d'un usager"
    category = NotificationCategory.ACCOUNT_MANAGEMENT
    subject_template = "account/email/email_jobseeker_personal_info_edited_subject.txt"
    body_template = "account/email/email_jobseeker_personal_info_edited_body.md"
    can_be_disabled = False

    def get_context(self):
        context = super().get_context()
        context["edit_user_info_url"] = get_absolute_url(reverse("dashboard:edit_user_info"))
        return context


@notifications_registry.register
class EditJobSeekerEmailNotification(EmailNotification):
    name = "Modification des informations personnelles d'un usager"
    category = NotificationCategory.ACCOUNT_MANAGEMENT
    subject_template = "account/email/email_jobseeker_email_edited_subject.txt"
    body_template = "account/email/email_jobseeker_email_edited_body.md"
    can_be_disabled = False

    def get_context(self):
        context = super().get_context()
        context["edit_user_info_url"] = get_absolute_url(reverse("dashboard:edit_user_info"))
        return context

    def build(self):
        email_message = super().build()
        old_email_address = self.context["old_email_address"]
        if old_email_address:  # Do not include the old address if it doesn't exist
            email_message.to += [old_email_address]
        return email_message


@notifications_registry.register
class NewAPITokenNotification(EmailNotification):
    name = "Génération d'un nouveau token d’API"
    category = NotificationCategory.SECURITY
    subject_template = "account/email/email_new_API_token_subject.txt"
    body_template = "account/email/email_new_API_token_body.md"
    can_be_disabled = False


@notifications_registry.register
class ProSupportReportCreatedNotification(ProfessionalNotification, EmailNotification):
    """Notification sent to the authorized prescriber of an employee when their SIAE fills a pro support report"""

    name = "Bilan d’accompagnement partagé par une SIAE"
    category = NotificationCategory.IAE_PASS
    can_be_disabled = False
    subject_template = "users/emails/pro_support_report_created_subject.txt"
    body_template = "users/emails/pro_support_report_created_body.md"

    def get_build_extra(self):
        if settings.PRO_SUPPORT_REPORT_REPLY_TO_EMAIL:
            return {"reply_to": [settings.PRO_SUPPORT_REPORT_REPLY_TO_EMAIL]}
        return super().get_build_extra()

    def get_context(self):
        context = super().get_context()
        context["report_url"] = get_absolute_url(
            reverse("job_seekers_views:pro_support_report", kwargs={"public_id": context["report"].public_id})
        )
        return context


@notifications_registry.register
class ProSupportReportForwardedNotification(ProfessionalNotification, EmailNotification):
    """Notification sent to an authorized prescriber when a coworker forwards them a pro support report"""

    name = "Bilan d’accompagnement transmis par un collègue"
    category = NotificationCategory.IAE_PASS
    can_be_disabled = False
    subject_template = "users/emails/pro_support_report_forwarded_subject.txt"
    body_template = "users/emails/pro_support_report_forwarded_body.md"

    def get_build_extra(self):
        extra = {"reply_to": [self.context["prescriber"].email]}
        if self.context["report"].forwarded_to_organization_email:
            extra["cc"] = [self.structure.email]
        return extra

    def get_context(self):
        context = super().get_context()
        context["report_url"] = get_absolute_url(
            reverse("job_seekers_views:pro_support_report", kwargs={"public_id": context["report"].public_id})
        )
        return context
