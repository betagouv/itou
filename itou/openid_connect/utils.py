from django.contrib.auth import SESSION_KEY, login, logout

from itou.utils import constants as global_constants


def init_user_nir_from_session(request, user):
    existing_subscription_data = request.session.get(global_constants.ITOU_SESSION_JOB_SEEKER_SIGNUP_KEY)
    if existing_subscription_data:
        user.jobseeker_profile.nir = existing_subscription_data["nir"]
        user.jobseeker_profile.lack_of_nir_reason = ""
        user.jobseeker_profile.save(update_fields=["nir", "lack_of_nir_reason"])
        request.session.pop(global_constants.ITOU_SESSION_JOB_SEEKER_SIGNUP_KEY)


def login_with_session_data(request, user, session_data):
    """Log the user in, keeping the identity provider data in the session.

    `login()` flushes the session when it holds another account, which drops the data written
    just before it: logout token, audit trail metadata read by the `user_logged_in` receivers.
    Logging the other account out first makes `login()` only cycle the session key.
    This includes an account deactivated since it logged in: resolving `request.user` returns
    an anonymous user but leaves its id in the session.
    A same user whose session hash changed doesn't trigger the flush either: resolving
    `request.user` already flushes the session and returns an anonymous user, and the
    callbacks don't change the password in between.
    """
    if request.user != user and SESSION_KEY in request.session:
        logout(request)
    request.session.update(session_data)
    login(request, user)
