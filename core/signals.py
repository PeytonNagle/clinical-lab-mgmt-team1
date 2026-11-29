from axes.helpers import get_failure_limit
from axes.signals import user_locked_out
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.dispatch import receiver

from .models import User
from .utils import log_event, notify_lab_managers


@receiver(user_locked_out)
def report_lockout(sender, request, username, **kwargs):
    # Axes fires this on every attempt while locked; only report the one that caused the lock.
    limit = get_failure_limit(request, request.axes_credentials)
    if getattr(request, "axes_failures_since_start", None) != limit:
        return
    # Guessed usernames lock too, but only real accounts are worth a manager's inbox.
    if not User.objects.filter(username=username).exists():
        return
    log_event(None, "account_locked", details=f"{username} locked after {limit} failed logins")
    notify_lab_managers(
        f"CLMS account locked: {username}",
        f"The account {username} was locked after {limit} failed sign-in attempts in a row.\n"
        "A lab manager must unlock it before it can sign in again.",
    )


@receiver(user_logged_in)
def log_login(sender, request, user, **kwargs):
    """Spec 6.5.1: every sign-in goes in the activity log."""
    log_event(user, "logged_in")


@receiver(user_logged_out)
def log_logout(sender, request, user, **kwargs):
    # user is None when the session had already expired, so there is no one to log.
    if user is not None:
        log_event(user, "logged_out")
