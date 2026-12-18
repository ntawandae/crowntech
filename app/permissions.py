"""
Who may do what.

Every protected page asks for a *permission* (a short name such as "sales.reverse") instead of
comparing role names. To change what a role can do, edit ROLE_PERMISSIONS below - nothing else.

    @admin_bp.route("/reverse_sale/<int:sale_id>", methods=["POST"])
    @requires("sales.reverse")
    def reverse_sale(...): ...

In templates:  {% if can("reports.view") %} ... {% endif %}

The "finance" role is defined here ready for use, but it can't be handed out until the user screens
offer it (next step); until then no account has it.
"""
from functools import wraps

# role -> set of permissions ("*" = everything)
ROLE_PERMISSIONS = {
    "admin": {"*"},
    "cashier": {
        "staff.access",       # staff area: online orders list, own profile
        "till.use",           # sell, quote, till report, record expenses and extra income
        "hr.self",            # own clock-in, work log, payslips
        "claims.submit",      # own commission claims
    },
    "finance": {
        "staff.access",
        "till.use",           # helps at the till when cashiers are busy
        "hr.self",
        "claims.submit",
        "reports.view",       # cost prices, profit and loss, sales reports
        "expenses.record",
        "expenses.categorize",  # sort expenses into categories, record owner money in/out
        "stock.count",        # stock take: count the shelves and correct the system
        "cashup.review",      # see every cashier's till close, confirm cash handed over
        "payroll.manage",     # attendance, KPIs, payroll runs
        "claims.review",
    },
}

# Users with these roles cannot sign in, whatever they are given above.
BLOCKED_ROLES = ("disabled", "system")


def permissions_for(role):
    return ROLE_PERMISSIONS.get(role, set())


def can(user, permission):
    """True if this (logged-in) user holds the permission."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "role", None) in BLOCKED_ROLES or getattr(user, "active", True) is False:
        return False
    perms = permissions_for(user.role)
    return "*" in perms or permission in perms


def requires(permission):
    """Route decorator: signed in AND holding `permission`, otherwise 403.

    The permission is also stored on the view (`required_permission`) so a blueprint-wide
    before_request can see what each route asks for - see enforce_declared().
    """
    def deco(view):
        @wraps(view)
        def inner(*args, **kwargs):
            from flask import abort
            from flask_login import current_user
            if not current_user.is_authenticated:
                from . import login_manager
                return login_manager.unauthorized()
            if not can(current_user, permission):
                abort(403)
            return view(*args, **kwargs)
        inner.required_permission = permission
        return inner
    return deco


def enforce_declared(default_permission):
    """
    before_request handler for a whole blueprint: the route's own @requires(...) wins; a route that
    forgot to declare one needs `default_permission`. So a new route is locked down until someone
    decides who may use it.
    """
    def check():
        from flask import abort, current_app, request
        from flask_login import current_user
        if not current_user.is_authenticated:
            from . import login_manager
            return login_manager.unauthorized()
        view = current_app.view_functions.get(request.endpoint)
        needed = getattr(view, "required_permission", None) or default_permission
        if not can(current_user, needed):
            abort(403)
    return check
