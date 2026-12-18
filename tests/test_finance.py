"""
Tests for the money rules (profit and loss, business value, restock check, average cost).
Pure calculations, so they run without Flask:   python tests/test_finance.py   (or: pytest tests)
"""
import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("finance", ROOT / "app" / "services" / "finance.py")
fin = importlib.util.module_from_spec(spec)
sys.modules["finance"] = fin
spec.loader.exec_module(fin)


def raw(**kw):
    base = dict(revenue=0, gross_profit=0, income_by_cat={}, expense_by_cat={}, expense_counts={},
                stock_added_cost=0, stock_adjust_cost=0, cash_start=0, cash_end=0, inv_start=0, inv_end=0)
    base.update(kw)
    return base


def test_airpods_example_buying_stock_is_not_a_loss():
    # 5 AirPods at $100 + $1,000 cash. Buy 15 more for $1,500: cash goes to -500, stock to $2,000.
    s = fin.summarise(raw(cash_start=1000, cash_end=-500, inv_start=500, inv_end=2000,
                          expense_by_cat={"restock": 1500}, stock_added_cost=1500))
    assert s["net_profit"] == 0
    assert s["bv_start"] == 1500 and s["bv_end"] == 1500 and s["bv_change"] == 0
    assert s["restock_gap"] == 0 and s["unexplained"] == 0


def test_restock_is_not_double_counted_against_profit():
    # sell 2 AirPods at 150 (cost 100): profit 100. Restock 1,500 recorded as an expense must not hit profit.
    s = fin.summarise(raw(revenue=300, gross_profit=100, expense_by_cat={"restock": 1500, "transport": 20},
                          stock_added_cost=1500, cash_start=1000, cash_end=1000 + 300 - 1500 - 20,
                          inv_start=500, inv_end=500 - 200 + 1500))
    assert s["gross_profit"] == 100 and s["cogs"] == 200
    assert s["operating_expenses"] == 20
    assert s["net_profit"] == 80
    assert s["unexplained"] == 0


def test_owner_money_moves_cash_but_never_profit():
    s = fin.summarise(raw(income_by_cat={"owner_investment": 500, "delivery": 10},
                          expense_by_cat={"owner_drawings": 200},
                          cash_start=0, cash_end=310, inv_start=0, inv_end=0))
    assert s["owner_investment"] == 500 and s["owner_drawings"] == 200
    assert s["other_income"] == 10 and s["net_profit"] == 10
    assert s["unexplained"] == 0


def test_restock_gap_shows_stock_that_arrived_without_recorded_cash():
    # 10 units at $100 arrived but only $400 of restock cash was written down
    s = fin.summarise(raw(stock_added_cost=1000, expense_by_cat={"restock": 400},
                          cash_start=0, cash_end=-400, inv_start=0, inv_end=1000))
    assert s["restock_gap"] == 600
    assert s["unexplained"] == 0          # the gap explains the whole rise in business value


def test_stock_losses_reduce_profit_at_cost():
    s = fin.summarise(raw(revenue=100, gross_profit=40, stock_adjust_cost=-90,
                          cash_start=0, cash_end=100, inv_start=500, inv_end=500 - 60 - 90))
    assert s["stock_loss"] == 90
    assert s["net_profit"] == -50
    assert s["unexplained"] == 0


def test_unsorted_expenses_count_as_running_costs_and_are_flagged():
    s = fin.summarise(raw(expense_by_cat={None: 75.5, "rent": 100}, expense_counts={None: 3, "rent": 1}))
    assert s["operating_expenses"] == 175.5
    assert s["unsorted_amount"] == 75.5 and s["unsorted_count"] == 3
    assert fin.expense_label(None) == fin.UNSORTED_LABEL


def test_unexplained_catches_a_cost_price_change():
    # nothing happened but stock value rose $50 because a cost price was edited
    s = fin.summarise(raw(inv_start=500, inv_end=550, cash_start=10, cash_end=10))
    assert s["unexplained"] == 50


def test_weighted_average_cost():
    assert fin.weighted_average_cost(5, 100, 15, 100) == 100
    assert fin.weighted_average_cost(10, 100, 10, 120) == 110
    assert fin.weighted_average_cost(0, 80, 4, 95) == 95
    assert fin.weighted_average_cost(-3, 80, 4, 95) == 95          # negative stock is treated as empty
    assert fin.weighted_average_cost(10, 100, 0, 500) == 100       # nothing added, nothing changes


def test_restock_suggestions_only_preselect_obvious_ones():
    for text in ("Restock airpods", "bought stock from supplier", "Inventory purchase", "goods from Dubai"):
        assert fin.looks_like_restock(text), text
    for text in ("Lunch", "Rent for December", "Airtime", ""):
        assert not fin.looks_like_restock(text), text


def test_classification():
    assert fin.classify_expense("restock") == "restock"
    assert fin.classify_expense("owner_drawings") == "drawings"
    assert fin.classify_expense("rent") == "operating"
    assert fin.classify_expense(None) == "operating"
    assert fin.valid_expense_category("rent") == "rent"
    assert fin.valid_expense_category("nonsense") is None
    assert fin.valid_expense_category("owner_drawings", fin.CASHIER_EXPENSE_KEYS) is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok ", name)
