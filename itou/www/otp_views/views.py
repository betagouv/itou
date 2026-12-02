import base64
import binascii
import logging

import segno
import xworkflows
from django.contrib import messages
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.generic.edit import FormView
from django_otp import login as otp_login
from django_otp.plugins.otp_totp.models import default_key as generate_otp_key
from itoutils.urls import add_url_params

from itou.audit_trail.models import AuditTrail, AuditTrailEventType
from itou.otp.emails import notify_backup_code_has_been_used, notify_mfa_reset_request_init
from itou.otp.models import ItouStaticDevice, ItouTOTPDevice, ResetRequest
from itou.otp.signals import user_logged_in_with_2fa
from itou.otp.utils import (
    JUST_ENROLLED_DEVICE_NAME_SESSION_KEY,
    create_otp_backup_code,
    get_user_devices,
    user_can_enroll_otp_device,
    user_can_manage_otp_devices,
)
from itou.utils.auth import check_user_or_404
from itou.utils.readonly import http_methods, readonly_view
from itou.utils.urls import get_absolute_url, get_safe_url
from itou.www.otp_views.enums import DeviceType
from itou.www.otp_views.forms import ConfirmTOTPDeviceForm, LoginWithBackupCodeForm, VerifyOTPForm


logger = logging.getLogger(__name__)

check_user_can_enroll = check_user_or_404(user_can_enroll_otp_device)
check_user_can_manage_devices = check_user_or_404(user_can_manage_otp_devices)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_user_can_manage_devices
def otp_devices(request, template_name="otp_views/otp_devices.html"):
    devices = get_user_devices(request.user)
    if request.method == "POST":
        if device_id := request.POST.get("delete-device"):
            device = get_object_or_404(
                ItouTOTPDevice.objects.filter(user=request.user, disabled_at=None), pk=device_id
            )
            if device != request.user.otp_device:
                messages.success(request, "L’appareil a été supprimé.")
                # Soft delete for auditing purposes (see the command `purge_disabled_otp_devices`)
                device.disabled_at = timezone.now()
                device.save(update_fields=["disabled_at"])
                devices = get_user_devices(request.user)
            else:
                messages.error(request, "Impossible de supprimer l’appareil qui a été utilisé pour se connecter.")

    context = {"devices": devices}
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def reset_request_self_cancel(request, template_name="otp_views/reset_request_self_cancel.html"):
    context = {"account_login_url": reverse("account_login")}
    try:
        context["reset_request"] = reset_request = ResetRequest.objects.cancellable().get(user=request.user)
    except ResetRequest.DoesNotExist:
        context["reset_request"] = reset_request = None
    if request.method == "POST" and reset_request:
        reset_request.cancel(user=request.user, msg="Le lien d’annulation a été utilisé.")
        return HttpResponseRedirect(reverse("otp_views:reset_request_self_cancelled"))
    return render(request, template_name, context=context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def reset_request_init(request, template_name="otp_views/reset_request_init.html"):
    context = {"disabled": False}
    if not get_user_devices(request.user):
        messages.warning(request, "Aucune double authentification n’est configurée pour votre compte.")
        context["disabled"] = True
        return render(request, template_name, context)

    if request.user.is_verified():
        messages.warning(
            request,
            "Vous êtes correctement authentifié avec votre second facteur.",
        )
        context["disabled"] = True
        return render(request, template_name, context)

    if ResetRequest.objects.filter(user=request.user).cancellable().exists():
        messages.warning(request, "Une demande de réinitialisation est déjà en cours pour votre compte.")
        context["disabled"] = True
        return render(request, template_name, context)

    if request.method == "POST":
        reset_request = ResetRequest.objects.create(user=request.user)
        AuditTrail.objects.log(
            AuditTrailEventType.MFA_RESET_REQUEST,
            request,
            data={"itou_mfa_reset_request_pk": reset_request.pk},
        )
        notify_mfa_reset_request_init(reset_request)
        return HttpResponseRedirect(reverse("otp_views:reset_request_created"))

    return render(request, template_name, context)


@readonly_view
def reset_request_created(request, template_name="otp_views/reset_request_created.html"):
    return render(request, template_name, context={"next_url": reverse("account_login")})


@http_methods(db_write=["GET"])  # TODO : faire une page intermédiaire pour garder GET idempotent ?
def reset_request_do_reset(request, token, template_name="otp_views/reset_request_do_reset.html"):
    reset_request = get_object_or_404(ResetRequest.objects.select_for_update(of=("self",), no_key=True), token=token)
    if reset_request.user != request.user:
        logger.warning("User %s tried to use 2fa reset link of %s", request.user, reset_request.user)
        return render(request, template_name, {"success": False})
    context = {}
    try:
        context["success"] = reset_request.reset_devices(user=request.user)
        AuditTrail.objects.log(AuditTrailEventType.MFA_RESET, request)
        context["next_url"] = reverse("otp_views:enrollment_step_0_intro")
        status = 200
    except xworkflows.base.AbortTransition:
        context["success"] = False
        context["next_url"] = reverse("account_login")
        status = 400
    return render(request, template_name, context, status=status)


@check_user_can_enroll
def enrollment_step_0_intro(request, template_name="otp_views/enrollment_step_0_intro.html"):
    after_recovery = "after_recovery" in request.GET
    if after_recovery:
        disabled_devices = ItouTOTPDevice.objects.filter(user=request.user, disabled_at__isnull=False)
    else:
        disabled_devices = ()  # ignored by template
    context = {
        "after_recovery": after_recovery,
        "disabled_devices": disabled_devices,
        "next_step_url": reverse("otp_views:enrollment_step_1_choose_device_type"),
    }
    return render(request, template_name, context)


@check_user_can_enroll
def enrollment_step_1_choose_device_type(request, template_name="otp_views/enrollment_step_1_choose_device_type.html"):
    context = {
        "next_step_url": reverse("otp_views:enrollment_step_2_download_app"),
    }
    return render(request, template_name, context)


@check_user_can_enroll
def enrollment_step_2_download_app(request, template_name="otp_views/enrollment_step_2_download_app.html"):
    previous_step_url = reverse("otp_views:enrollment_step_1_choose_device_type")
    next_step_url = reverse("otp_views:enrollment_step_3_and_4_confirm_device")

    device_type = request.GET.get("device_type")
    if device_type not in DeviceType:
        # should not happen, unless user manipulates the request
        return HttpResponseRedirect(previous_step_url)

    if device_type == DeviceType.DESKTOP:
        # Skip step 2 for desktops
        return HttpResponseRedirect(add_url_params(next_step_url, {"device_type": device_type}))

    link_to_list_of_apps = get_absolute_url(reverse("otp_views:enrollment_step_2_download_app_for_phones"))
    qrcode = segno.make(link_to_list_of_apps).svg_data_uri()

    context = {
        "previous_step_url": previous_step_url,
        "device_type": device_type,
        "next_step_url": next_step_url,
        "link_to_list_of_apps": link_to_list_of_apps,
        "qrcode": qrcode,
    }
    return render(request, template_name, context)


@login_not_required
def enrollment_step_2_download_app_for_phones(
    request, template_name="otp_views/enrollment_step_2_download_app_for_phones.html"
):
    """This view is to be displayed on smartphones only, quickly accessible via a QR code.

    So this is a public documentation page, which varies depending on user-agents.
    """
    user_agent = request.headers.get("user-agent", "")
    for device_brand in "iPhone", "Android":
        if device_brand in user_agent:
            break
    else:
        device_brand = "Other"
    context = {"device_brand": device_brand}
    response = render(request, template_name, context)
    response.headers["Vary"] = "User-Agent"
    return response


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_user_can_enroll
def enrollment_step_3_and_4_confirm_device(
    request, template_name="otp_views/enrollment_step_3_and_4_confirm_device.html"
):
    device_type = request.GET.get("device_type") or request.POST.get("device_type")
    if device_type not in DeviceType:
        # should not happen, unless user manipulates the request
        return HttpResponseRedirect(reverse("otp_views:enrollment_step_1_choose_device_type"))

    match device_type:
        case DeviceType.SMARTPHONE:
            previous_step_url = add_url_params(
                reverse("otp_views:enrollment_step_2_download_app"), {"device_type": device_type}
            )
        case DeviceType.DESKTOP:
            previous_step_url = reverse("otp_views:enrollment_step_1_choose_device_type")

    if request.POST:
        if not request.POST.get("key"):
            return HttpResponseRedirect(previous_step_url)
        try:
            key = binascii.hexlify(base64.b32decode(request.POST["key"].encode())).decode()
        except KeyError, binascii.Error:
            return HttpResponseRedirect(previous_step_url)
    else:
        key = generate_otp_key()

    device = ItouTOTPDevice(user=request.user, key=key)

    backup_code = None
    post_save_url = None
    form = ConfirmTOTPDeviceForm(
        data=request.POST or None,
        device_type=device_type,
        device=device,
    )
    if request.method == "POST":
        if not form.is_valid():
            # Form calls `device.verify_token()` that saves the
            # object. If the form is not valid, the object is useless,
            # we can delete it.
            device.delete()
        else:
            device.name = form.cleaned_data["name"]
            device.save()
            messages.success(request, "Votre nouvel appareil est confirmé", extra_tags="toast")
            otp_login(request, device)  # mark the user as verified
            user_logged_in_with_2fa.send(
                sender=enrollment_step_3_and_4_confirm_device, request=request, user=request.user
            )
            backup_code = create_otp_backup_code(request.user)
            if len(get_user_devices(request.user)) > 1:
                # User added _another_ device, redirect user to where they
                # come from.
                post_save_url = reverse("otp_views:otp_devices")
            else:
                # User added their _only_ device (required to use the
                # application), they want to use the app.
                post_save_url = reverse("dashboard:index")
                # Suggest them to log out and in again to try the 2FA login flow.
                request.session[JUST_ENROLLED_DEVICE_NAME_SESSION_KEY] = device.name

    context = {
        "previous_step_url": previous_step_url,
        "form": form,
        "otp_secret": form.fields["key"].initial,
        "qrcode": segno.make(device.config_url).svg_data_uri(),
        "backup_code": backup_code,
        "post_save_url": post_save_url,
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["HEAD", "POST"])
@check_user_can_enroll
def enrollment_step_4_print_backup_code(request, template_name="otp_views/enrollment_step_4_print_backup_code.html"):
    backup_code = request.POST.get("backup_code")
    if not backup_code:
        # should not happen, unless user manipulates the request
        return HttpResponseRedirect(reverse("otp_views:enrollment_step_1_choose_device_type"))

    context = {
        "backup_code": backup_code,
        "now": timezone.now(),
        "site_url": get_absolute_url().rstrip("/"),
    }
    return render(request, template_name, context)


@method_decorator(check_user_can_manage_devices, name="dispatch")
class VerifyOTPView(FormView):
    template_name = "otp_views/verify_otp.html"
    form_class = VerifyOTPForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        devices = get_user_devices(self.request.user)
        return context | {
            "devices": devices,
            # Allow linking/displaying help directly, e.g. from a support article: /otp/verify?aide
            # TODO: Supprimer cette fonctionnalité ou la rendre vraiment utile (en passant le paramètre depuis..?).
            "show_help": "aide" in self.request.GET,
            "admin_colleague_names": self._get_admin_colleague_names(),
            "has_backup_code": ItouStaticDevice.objects.filter(user=self.request.user).exists(),
        }

    def _get_admin_colleague_names(self):
        # Admins of the current organization can invite the user.
        organization = getattr(self.request, "current_organization", None)
        if organization is None:
            return []
        admins = organization.active_admin_members.exclude(pk=self.request.user.pk).order_by(
            "first_name", "last_name"
        )[:3]
        return [admin.get_truncated_full_name() for admin in admins]

    def get_form_kwargs(self):
        return super().get_form_kwargs() | {"user": self.request.user}

    def form_valid(self, form):
        otp_login(self.request, self.request.user.otp_device)
        user_logged_in_with_2fa.send(sender=self.__class__, request=self.request, user=self.request.user)
        ResetRequest.objects.filter(user=self.request.user).cancellable().cancel(
            user=self.request.user,
            msg="Une connexion (incluant le second facteur) a eu lieu avec succès.",
        )  # Invalidate all 2FA reset requests as the user finally has it.
        return super().form_valid(form)

    def get_success_url(self):
        return get_safe_url(self.request, REDIRECT_FIELD_NAME, reverse("dashboard:index"))


@check_user_can_manage_devices
def login_with_backup_code(request, template_name="otp_views/login_with_backup_code.html"):
    static_device = ItouStaticDevice.objects.filter(user=request.user).first()
    if not static_device:
        # If user enrolled a device after June 2026, they must have a
        # static device (backup code). If they enrolled before (which
        # is the case for most staff users), they don't have a static
        # device and it's fine.
        if not request.user.is_staff:
            logger.error("User %s has a TOTP device but no backup code", request.user.id)
        context = {"form": LoginWithBackupCodeForm(static_device=None)}
        messages.warning(
            request,
            "Il semble que vous n’ayez pas de code de récupération. Veuillez contacter le support.",
        )
        return render(request, template_name, context)

    form = LoginWithBackupCodeForm(
        data=request.POST or None,
        static_device=static_device,
    )
    if request.method == "POST" and form.is_valid():
        logger.info("User %s authenticated with 2FA backup code", request.user.id)
        messages.success(
            request,
            "Code de récupération validé. Votre identité a été vérifiée. "
            "Vous pouvez maintenant reconfigurer votre double authentification",
            extra_tags="toast",
        )

        # No need to delete the ItouStaticToken, it's already been
        # done by `ItouStaticDevice.verify_token` (called by the
        # form). However, we need to delete all other TOTP devices,
        # since the user seems to have lost them.
        ItouTOTPDevice.objects.filter(user=request.user, disabled_at=None).update(disabled_at=timezone.now())
        ItouStaticDevice.objects.filter(user=request.user).delete()
        ResetRequest.objects.filter(user=request.user).cancellable().cancel(
            user=request.user, msg="Un code de récupération a été utilisé."
        )
        notify_backup_code_has_been_used(request.user)

        # FIXME (dbaty): shall we also logout the user so that they
        # have to input their password again?

        # Now that the user does not have any usable device anymore,
        # they must enroll again.
        return HttpResponseRedirect(
            reverse(
                "otp_views:enrollment_step_0_intro",
                query={
                    "after_recovery": "1",
                },
            )
        )

    context = {"form": form}
    return render(request, template_name, context)
