import os, sys, re
import importlib.util, pathlib, ast
ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("cashup", ROOT / "app" / "services" / "cashup.py")
c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
# role table read straight from the source (the app package needs Flask extensions)
_src = (ROOT / "app" / "permissions.py").read_text()
_tree = ast.parse(_src)
ROLE_PERMISSIONS = next(ast.literal_eval(n.value) for n in _tree.body
                        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "ROLE_PERMISSIONS")


def test_should_hold():
    assert c.expected_cash(50, 300, 10, 40) == 320.0
    assert c.expected_cash(None, 0, 0, 0) == 0.0


def test_receipt_difference():
    assert c.receipt_difference(100, 95) == -5.0
    assert c.receipt_difference(100, 100) == 0.0


def test_handover_is_taken_at_clock_out_not_on_a_close_page():
    root = ROOT / "app"
    assert "cashup" not in (root / "views" / "cashier.py").read_text()
    assert 'name="handover"' in (root / "templates" / "hr_me.html").read_text()
    assert "cashup.hand_over" in (root / "views" / "hr.py").read_text()


def test_carry_over_is_what_should_still_be_held():
    src = (ROOT / "app" / "models.py").read_text()
    assert "float(self.expected or 0) - float(self.handed_over or 0)" in src


def test_permissions():
    assert "cashup.review" in ROLE_PERMISSIONS["finance"]
    assert "cashup.review" not in ROLE_PERMISSIONS["cashier"]


def test_routes_declare_permissions():
    src = open(os.path.join(os.path.dirname(__file__), "..", "app/views/finance.py")).read()
    for fn in ("def cashups", "def cashup_confirm"):
        i = src.index(fn)
        assert 'requires("cashup.review")' in src[max(0, i - 120):i]


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("PASS test_cashup")
