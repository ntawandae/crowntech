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


def test_expected_and_variance():
    assert c.expected_cash(50, 300, 10, 40) == 320.0
    assert c.expected_cash(None, 0, 0, 0) == 0.0
    assert c.variance_of(315, 320) == -5.0
    assert c.variance_of(320, 320) == 0.0


def test_labels():
    assert c.variance_label(0) == "Matches"
    assert c.variance_label(0.001) == "Matches"
    assert c.variance_label(-5) == "Short by 5.00"
    assert c.variance_label(2.5) == "Over by 2.50"


def test_handover_rules():
    assert c.handover_problem(100, 100) is None
    assert c.handover_problem(100, 0) is None
    assert c.handover_problem(100, 100.01)
    assert c.handover_problem(100, -1)
    assert c.handover_problem(100, None)
    assert c.receipt_difference(100, 95) == -5.0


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
