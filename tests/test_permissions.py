"""
Tests for the role/permission table and for the access rules in the views.
They read the code instead of importing the app, so they run without Flask installed:
    python tests/test_permissions.py     (or: pytest tests)
"""
import ast
import importlib.util
import pathlib
import re
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("permissions", ROOT / "app" / "permissions.py")
perm = importlib.util.module_from_spec(spec)
sys.modules["permissions"] = perm
spec.loader.exec_module(perm)


def user(role, active=True, authed=True):
    return SimpleNamespace(role=role, active=active, is_authenticated=authed)


def test_admin_can_do_everything():
    assert perm.can(user("admin"), "sales.reverse")
    assert perm.can(user("admin"), "anything.at.all")


def test_cashier_is_limited():
    c = user("cashier")
    assert perm.can(c, "till.use")
    for denied in ("sales.reverse", "users.manage", "stock.approve", "products.manage",
                   "reports.view", "payroll.manage", "claims.review"):
        assert not perm.can(c, denied), denied


def test_finance_role_matches_the_plan():
    f = user("finance")
    for allowed in ("till.use", "reports.view", "expenses.record", "payroll.manage", "claims.review", "hr.self"):
        assert perm.can(f, allowed), allowed
    for denied in ("sales.reverse", "users.manage", "stock.approve", "products.manage"):
        assert not perm.can(f, denied), denied


def test_disabled_inactive_system_and_anonymous_get_nothing():
    assert not perm.can(user("disabled"), "staff.access")
    assert not perm.can(user("system"), "staff.access")
    assert not perm.can(user("admin", active=False), "staff.access")
    assert not perm.can(user("cashier", authed=False), "staff.access")
    assert not perm.can(None, "staff.access")
    assert not perm.can(user("customer"), "staff.access")


def _admin_routes():
    tree = ast.parse((ROOT / "app" / "views" / "admin.py").read_text())
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and any("admin_bp.route" in ast.unparse(d) for d in fn.decorator_list):
            asked = [re.search(r'["\']([^"\']+)["\']', ast.unparse(d)).group(1)
                     for d in fn.decorator_list if ast.unparse(d).startswith("requires(")]
            yield fn.name, asked


def test_every_admin_route_names_a_known_permission_or_falls_back_to_admin_only():
    known = {p for perms in perm.ROLE_PERMISSIONS.values() for p in perms if p != "*"} | {
        "sales.reverse", "users.manage", "stock.approve", "products.manage", "admin.panel"}
    for name, asked in _admin_routes():
        assert len(asked) <= 1, name
        for p in asked:
            assert p in known, (name, p)


def test_reverse_sale_is_locked_down():
    routes = dict(_admin_routes())
    assert routes["reverse_sale"] == ["sales.reverse"]
    src = (ROOT / "app" / "views" / "admin.py").read_text()
    body = src[src.index("def reverse_sale"):]
    body = body[:body.index("\n@admin_bp.route", 1)] if "\n@admin_bp.route" in body[1:] else body
    assert "verify_csrf()" in body
    assert "len(reason) < 3" in body
    assert not perm.can(user("cashier"), "sales.reverse")


def test_no_view_still_compares_role_names_to_gate_access():
    for f in (ROOT / "app" / "views").glob("*.py"):
        text = f.read_text()
        for m in re.finditer(r"current_user\.role\s*(!=|==|not in|in)\s*[\(\"']?(admin|cashier)", text):
            line = text[:m.start()].count("\n") + 1
            # login redirects and logout/home pages legitimately look at the role
            assert f.name in ("auth.py", "main.py", "shop.py"), f"{f.name}:{line} {m.group(0)}"


def _routes_of(filename, bp_name):
    tree = ast.parse((ROOT / "app" / "views" / filename).read_text())
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and any(f"{bp_name}.route" in ast.unparse(d) for d in fn.decorator_list):
            asked = [re.search(r"['\"]([^'\"]+)['\"]", ast.unparse(d)).group(1)
                     for d in fn.decorator_list if ast.unparse(d).startswith("requires(")]
            yield fn.name, asked


def test_every_finance_page_declares_who_may_use_it():
    known = {p for perms in perm.ROLE_PERMISSIONS.values() for p in perms if p != "*"}
    seen = dict(_routes_of("finance.py", "finance_bp"))
    assert set(seen) == {"overview", "expenses", "expenses_save", "owner_money", "stock_value", "stock_take", "cashups", "cashup_confirm"}
    for name, asked in seen.items():
        assert len(asked) == 1 and asked[0] in known, name
    assert not perm.can(user("cashier"), "expenses.categorize")
    assert not perm.can(user("cashier"), "stock.count")
    assert perm.can(user("finance"), "stock.count")


def test_removing_users_is_admin_only_and_finance_cannot_manage_users():
    assert dict(_admin_routes())["delete_user"] == ["users.manage"]
    assert not perm.can(user("finance"), "users.manage")


def test_finance_staff_are_on_payroll_but_not_scored_on_kpis():
    src = (ROOT / "app" / "services" / "hr.py").read_text()
    assert 'PAID_ROLES = ("cashier", "finance")' in src
    assert 'KPI_ROLES = ("cashier",)' in src


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok ", name)
