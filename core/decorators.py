from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied


def role_required(*roles):
    """Allow a view only for users whose role is one of `roles` (SXFT-93: the one rule for "not allowed").

    Not logged in: sent to the login page (LoginRequiredMiddleware already does this; checked here too
    so the decorator is safe on its own). Logged in with another role: PermissionDenied, which Django
    turns into a 403 with templates/403.html.
    Usage: @role_required(User.Role.LAB_MANAGER, User.Role.CASHIER)
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if request.user.role not in roles:
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapper

    return decorator
