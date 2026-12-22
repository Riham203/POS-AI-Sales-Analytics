"""Route guards: authentication and role-based access control.

Enforced on both HTML routes and JSON APIs. Unauthenticated users are sent to
the login page (HTML) or get a 401 JSON response for API routes. Authenticated
users with the wrong role receive 403.
"""

from functools import wraps

from flask import abort, jsonify, request
from flask_login import current_user, login_required

def wants_json() -> bool:
    if request.is_json:
        return True
    if request.headers.get("X-Requested-With") == "fetch":
        return True
    accept = request.headers.get("Accept", "")
    if accept.startswith("application/json"):
        return True
    return request.path.startswith(("/api/", "/webhook"))


def role_required(*roles: str):
    """Restrict a view to one or more User roles.

    Usage::

        @role_required(User.ROLE_ADMIN)
        def admin_dashboard(): ...
    """

    def decorator(view):
        @wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            # LocalProxy does not pass isinstance(..., User); check the role attribute.
            if getattr(current_user, "role", None) not in roles:
                if wants_json():
                    return (
                        jsonify(
                            {
                                "error": "forbidden",
                                "message": "You do not have access to this resource.",
                            }
                        ),
                        403,
                    )
                abort(403)
            return view(*args, **kwargs)

        return wrapper

    return decorator
