"""
Money rules in one place: categories, profit and loss, inventory value and the restock check.

The thinking behind the numbers
-------------------------------
* A sale already carries its cost (Sale.profit = price - cost at the time of the sale), so
  gross profit needs no help from the expense list.
* Cash taken out to BUY STOCK ("restock") turns cash into stock; it is not a running cost, so it
  never reduces profit. Owner drawings (money taken for personal use) and owner investment (money put
  in) are not profit or cost either. They only move cash.
* Running costs (rent, transport, airtime, payroll...) reduce profit.
* Stock lost or corrected (removed defects, deductions, count corrections) reduces profit at cost.
* "Business value" = cash balance + stock at cost. It can rise while cash falls (buying stock).

        change in business value = net profit + owner investment - owner drawings
                                   + (stock added at cost - restock cash)  + whatever is unexplained

The last two parts are the checks: if more stock arrived than restock cash was recorded (or the other
way round) something was not written down, or a cost price is wrong.

The top half of this file is plain Python (easy to test). The database readers are below it.
"""
import re

# ----------------------------------------------------------------------
# Categories
# ----------------------------------------------------------------------
RESTOCK = "restock"
DRAWINGS = "owner_drawings"
INVESTMENT = "owner_investment"

EXPENSE_CATEGORIES = (
    (RESTOCK, "Restock (buying stock)"),
    ("rent", "Rent"),
    ("transport", "Transport and delivery"),
    ("utilities", "Electricity, water, internet"),
    ("airtime", "Airtime and data"),
    ("marketing", "Marketing and ads"),
    ("repairs", "Repairs and maintenance"),
    ("supplies", "Shop supplies"),
    ("payroll", "Payroll (added automatically)"),
    (DRAWINGS, "Owner drawings (personal use)"),
    ("other", "Other"),
)
INCOME_CATEGORIES = (
    ("other", "Other income"),
    ("delivery", "Delivery fees"),
    (INVESTMENT, "Owner investment (not profit)"),
)
# what a cashier may pick when recording an expense at the till
CASHIER_EXPENSE_KEYS = (RESTOCK, "transport", "utilities", "airtime", "marketing", "repairs", "supplies", "other")

_EXPENSE_LABELS = dict(EXPENSE_CATEGORIES)
_INCOME_LABELS = dict(INCOME_CATEGORIES)
UNSORTED_LABEL = "Not sorted yet"


def expense_label(key):
    return _EXPENSE_LABELS.get(key, UNSORTED_LABEL if not key else key)


def income_label(key):
    return _INCOME_LABELS.get(key, "Other income" if not key else key)


def valid_expense_category(key, allowed=None):
    return key if key in (allowed or _EXPENSE_LABELS) else None


def classify_expense(category):
    """'restock', 'drawings' or 'operating' (a running cost). Unsorted counts as operating until sorted."""
    if category == RESTOCK:
        return "restock"
    if category == DRAWINGS:
        return "drawings"
    return "operating"


# stock movements (see services/stockledger.py) that mean "stock arrived" and "stock lost or corrected"
RESTOCK_SOURCES = ("stock_added", "new_product", "request_add")
ADJUSTMENT_SOURCES = ("request_deduct", "defect", "defect_return", "manual_edit", "count_adjust")

_RESTOCK_WORDS = re.compile(r"\b(re-?stock\w*|stock\w*|inventory|supplier|suppliers|purchas\w*|bought|buying|goods)\b", re.I)


def looks_like_restock(description):
    """Used only to PRE-SELECT old entries for review. Nothing is changed without a person confirming."""
    return bool(_RESTOCK_WORDS.search(description or ""))


def weighted_average_cost(old_qty, old_cost, added_qty, unit_cost):
    """New cost per unit after receiving `added_qty` at `unit_cost` on top of what is on the shelf."""
    old_qty = max(int(old_qty or 0), 0)
    old_cost = float(old_cost or 0)
    added_qty = int(added_qty or 0)
    unit_cost = float(unit_cost or 0)
    if added_qty <= 0:
        return round(old_cost, 2)
    if old_qty == 0:
        return round(unit_cost, 2)
    return round((old_qty * old_cost + added_qty * unit_cost) / (old_qty + added_qty), 2)


# ----------------------------------------------------------------------
# The calculation (pure)
# ----------------------------------------------------------------------
def r2(x):
    return round(float(x or 0) + 0.0, 2)


def summarise(raw):
    """
    raw (all money at cost or as recorded):
      revenue, gross_profit            - from sales in the period
      income_by_cat, expense_by_cat    - {category or None: amount}
      expense_counts                   - {category or None: number of entries}
      stock_added_cost                 - stock received in the period, at cost
      stock_adjust_cost                - net stock corrections at cost (negative = stock lost)
      cash_start, cash_end             - cash balance at the start and end of the period
      inv_start, inv_end               - stock at cost at the start and end of the period
    """
    revenue, gross = r2(raw["revenue"]), r2(raw["gross_profit"])
    income_by_cat = {k: r2(v) for k, v in (raw.get("income_by_cat") or {}).items()}
    expense_by_cat = {k: r2(v) for k, v in (raw.get("expense_by_cat") or {}).items()}
    counts = raw.get("expense_counts") or {}

    investment = income_by_cat.get(INVESTMENT, 0.0)
    other_income = r2(sum(v for k, v in income_by_cat.items() if k != INVESTMENT))
    restock_cash = expense_by_cat.get(RESTOCK, 0.0)
    drawings = expense_by_cat.get(DRAWINGS, 0.0)
    opex_rows = sorted(((k, v) for k, v in expense_by_cat.items() if classify_expense(k) == "operating" and v),
                       key=lambda kv: -kv[1])
    opex = r2(sum(v for _, v in opex_rows))

    stock_loss = r2(-float(raw.get("stock_adjust_cost") or 0))          # positive = lost stock
    net_profit = r2(gross + other_income - opex - stock_loss)

    cash_start, cash_end = r2(raw["cash_start"]), r2(raw["cash_end"])
    inv_start, inv_end = r2(raw["inv_start"]), r2(raw["inv_end"])
    bv_start, bv_end = r2(cash_start + inv_start), r2(cash_end + inv_end)
    stock_added = r2(raw.get("stock_added_cost"))
    restock_gap = r2(stock_added - restock_cash)
    expected_change = r2(net_profit + investment - drawings + restock_gap)
    unexplained = r2((bv_end - bv_start) - expected_change)

    unsorted_amount = expense_by_cat.get(None, 0.0)
    return {
        "revenue": revenue, "cogs": r2(revenue - gross), "gross_profit": gross,
        "gross_margin": round(gross / revenue * 100, 1) if revenue else 0.0,
        "other_income": other_income, "operating_expenses": opex, "opex_rows": opex_rows,
        "stock_loss": stock_loss, "net_profit": net_profit,
        "restock_cash": restock_cash, "owner_drawings": drawings, "owner_investment": investment,
        "total_expenses_cash": r2(sum(expense_by_cat.values())),
        "total_income_cash": r2(sum(income_by_cat.values())),
        "unsorted_amount": unsorted_amount, "unsorted_count": int(counts.get(None, 0)),
        "cash_start": cash_start, "cash_end": cash_end, "inv_start": inv_start, "inv_end": inv_end,
        "bv_start": bv_start, "bv_end": bv_end, "bv_change": r2(bv_end - bv_start),
        "stock_added_cost": stock_added, "restock_gap": restock_gap, "unexplained": unexplained,
        "inv_exact": bool(raw.get("inv_exact", True)),
    }


# ----------------------------------------------------------------------
# Database readers
# ----------------------------------------------------------------------
def figures(first, last):
    """Sales, expenses, income and stock movements between two dates (inclusive), straight from the records."""
    from sqlalchemy import func

    from .. import db
    from ..models import Expense, ExtraIncome, Product, Sale, StockMovement
    from ..utils.timeutil import day_range

    start, end = day_range(first)[0], day_range(last)[1]
    revenue, gross = db.session.query(
        func.coalesce(func.sum(Sale.total_price), 0.0), func.coalesce(func.sum(Sale.profit), 0.0)
    ).filter(Sale.timestamp.between(start, end)).one()

    exp = db.session.query(Expense.category, func.sum(Expense.amount), func.count(Expense.id)) \
        .filter(Expense.timestamp.between(start, end)).group_by(Expense.category).all()
    inc = db.session.query(ExtraIncome.category, func.sum(ExtraIncome.amount)) \
        .filter(ExtraIncome.timestamp.between(start, end)).group_by(ExtraIncome.category).all()

    moved = dict(db.session.query(StockMovement.source, func.sum(StockMovement.change * Product.cost_price))
                 .join(Product, Product.id == StockMovement.product_id)
                 .filter(StockMovement.timestamp.between(start, end),
                         StockMovement.source.in_(RESTOCK_SOURCES + ADJUSTMENT_SOURCES))
                 .group_by(StockMovement.source).all())

    return {
        "revenue": float(revenue or 0), "gross_profit": float(gross or 0),
        "expense_by_cat": {c: float(a or 0) for c, a, _ in exp},
        "expense_counts": {c: int(n) for c, _, n in exp},
        "income_by_cat": {_income_key(c): float(a or 0) for c, a in inc},
        "stock_added_cost": sum(float(moved.get(s) or 0) for s in RESTOCK_SOURCES),
        "stock_adjust_cost": sum(float(moved.get(s) or 0) for s in ADJUSTMENT_SOURCES),
    }


def _income_key(category):
    return category or "other"


def cash_between(first, last):
    """(cash at the start of `first`, cash at the end of `last`) from the daily cash balances."""
    from ..models import DailyCashBalance
    from ..utils.timeutil import zim_today

    last = min(last, zim_today())
    row = DailyCashBalance.query.filter_by(date=first).first()
    if row is not None:
        start = float(row.opening_balance or 0)
    else:
        before = (DailyCashBalance.query.filter(DailyCashBalance.date < first)
                  .order_by(DailyCashBalance.date.desc()).first())
        start = float(before.closing_balance or 0) if before is not None else 0.0
    end_row = (DailyCashBalance.query.filter(DailyCashBalance.date <= last)
               .order_by(DailyCashBalance.date.desc()).first()) if last >= first else None
    end = float(end_row.closing_balance or 0) if end_row is not None and end_row.date >= first else start
    return start, end


def inventory_value(day=None):
    """(stock value at cost at the END of `day` (None = right now), exact?)."""
    from ..models import Product
    from ..utils.timeutil import zim_today
    from .stockledger import stock_levels

    products = Product.query.all()
    if day is None or day >= zim_today():
        return r2(sum(int(p.quantity or 0) * float(p.cost_price or 0) for p in products)), True
    levels, exact = stock_levels(day, products)
    return r2(sum(int(levels.get(p.id) or 0) * float(p.cost_price or 0) for p in products)), exact


def quick(first, last):
    """Profit figures only (no cash or stock value): what the dashboard tiles need."""
    raw = figures(first, last)
    raw.update(cash_start=0.0, cash_end=0.0, inv_start=0.0, inv_end=0.0)
    return summarise(raw)


def report(first, last):
    """Everything the finance overview shows for first..last (inclusive dates)."""
    from datetime import timedelta

    from ..utils.timeutil import zim_today

    raw = figures(first, last)
    raw["cash_start"], raw["cash_end"] = cash_between(first, last)
    raw["inv_start"], exact_a = inventory_value(first - timedelta(days=1))
    raw["inv_end"], exact_b = inventory_value(last if last < zim_today() else None)
    raw["inv_exact"] = exact_a and exact_b
    out = summarise(raw)
    out.update({"first": first, "last": last})
    return out


def valuation_rows():
    """One row per product: quantity, cost, value at cost, selling price, profit if all sold."""
    from ..models import Product

    rows = []
    for p in Product.query.order_by(Product.name).all():
        qty, cost, price = int(p.quantity or 0), float(p.cost_price or 0), float(p.price or 0)
        rows.append({"product": p, "qty": qty, "cost": cost, "price": price,
                     "value": r2(qty * cost), "retail": r2(qty * price), "margin": r2(qty * (price - cost))})
    return rows
