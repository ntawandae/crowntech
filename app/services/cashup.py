"""
Till close ("cash-up") for each cashier's own drawer.

    expected cash = cash left at the last close + cash sales + extra income - expenses     (all entered by that person)

The cashier counts the drawer first and only then sees the expected figure (a "blind" count), so the count
can't be bent to fit. The difference is stored as the variance. Cash handed to finance/admin is recorded by
the cashier and confirmed by the receiver; what stays in the drawer opens the next period.

Online orders are not part of a drawer: they are recorded under the internal system account.
The top half is plain Python (tested); the database part is below.
"""

TOLERANCE = 0.005


def r2(x):
    return round(float(x or 0) + 0.0, 2)


def expected_cash(opening_float, cash_sales, extra_income, expenses):
    return r2(float(opening_float or 0) + float(cash_sales or 0) + float(extra_income or 0) - float(expenses or 0))


def variance_of(counted, expected):
    return r2(float(counted or 0) - float(expected or 0))


def variance_label(variance):
    v = r2(variance)
    if abs(v) < TOLERANCE:
        return "Matches"
    return f"Over by {v:.2f}" if v > 0 else f"Short by {abs(v):.2f}"


def handover_problem(counted, handed_over):
    """Why a handover amount can't be accepted (None if it is fine)."""
    if handed_over is None or handed_over < 0:
        return "Enter the amount handed over (zero if none)."
    if r2(handed_over) > r2(counted) + TOLERANCE:
        return "You can't hand over more than you counted."
    return None


def receipt_difference(handed_over, received):
    return r2(float(received or 0) - float(handed_over or 0))


# ----------------------------------------------------------------------
# Database part
# ----------------------------------------------------------------------
class CashUpError(Exception):
    """Something the person can fix (message is safe to show)."""


def last_close(user_id):
    from ..models import CashUp
    return CashUp.query.filter_by(user_id=user_id).order_by(CashUp.until.desc(), CashUp.id.desc()).first()


def period_for(user_id, now=None):
    """(since, opening_float) for this user's next close."""
    from ..utils.timeutil import day_range, zim_now
    now = now or zim_now()
    prev = last_close(user_id)
    if prev is not None:
        return prev.until, prev.closing_float
    return day_range(now)[0], 0.0            # first ever close: count from this morning


def period_totals(user_id, since, until):
    """Cash sales, extra income and expenses this person entered after `since` up to `until`."""
    from sqlalchemy import func

    from .. import db
    from ..models import Expense, ExtraIncome, Sale
    def total(col, user_col, ts_col):
        return float(db.session.query(func.coalesce(func.sum(col), 0.0))
                     .filter(user_col == user_id, ts_col > since, ts_col <= until).scalar() or 0.0)
    return {
        "cash_sales": r2(total(Sale.total_price, Sale.cashier_id, Sale.timestamp)),
        "extra_income": r2(total(ExtraIncome.amount, ExtraIncome.recorded_by, ExtraIncome.timestamp)),
        "expenses": r2(total(Expense.amount, Expense.recorded_by, Expense.timestamp)),
    }


def close_till(user, counted, note=None):
    """Record a close. Returns the saved CashUp. Raises CashUpError for a bad amount or a double click."""
    from .. import db
    from ..models import CashUp
    from ..utils.timeutil import zim_now

    try:
        counted = r2(counted)
    except (TypeError, ValueError):
        raise CashUpError("Enter the cash you counted as a number.")
    if counted < 0:
        raise CashUpError("The counted cash can't be negative.")
    now = zim_now()
    prev = last_close(user.id)
    if prev is not None and (now - prev.until).total_seconds() < 20:
        raise CashUpError("That close was just saved. Check the history below.")
    since, opening = period_for(user.id, now)
    t = period_totals(user.id, since, now)
    exp = expected_cash(opening, t["cash_sales"], t["extra_income"], t["expenses"])
    row = CashUp(user_id=user.id, since=since, until=now, opening_float=r2(opening), cash_sales=t["cash_sales"],
                 extra_income=t["extra_income"], expenses=t["expenses"], expected=exp, counted=counted,
                 variance=variance_of(counted, exp), note=(note or "").strip()[:255] or None)
    db.session.add(row)
    db.session.commit()
    return row


def record_handover(row, user, amount):
    from .. import db
    from ..utils.timeutil import zim_now
    if row.user_id != user.id:
        raise CashUpError("That close belongs to someone else.")
    if row.received_at is not None:
        raise CashUpError("This handover was already confirmed and can't be changed.")
    try:
        amount = r2(amount)
    except (TypeError, ValueError):
        raise CashUpError("Enter the amount as a number.")
    problem = handover_problem(row.counted, amount)
    if problem:
        raise CashUpError(problem)
    row.handed_over, row.handed_at = amount, zim_now()
    db.session.commit()


def confirm_handover(row, receiver, received, note=None):
    from .. import db
    from ..utils.timeutil import zim_now
    if row.handed_over is None:
        raise CashUpError("The cashier hasn't recorded a handover for this close.")
    if row.received_at is not None:
        raise CashUpError("Already confirmed.")
    if row.user_id == receiver.id:
        raise CashUpError("You can't confirm your own handover. Ask someone else.")
    try:
        received = r2(received)
    except (TypeError, ValueError):
        raise CashUpError("Enter the amount you received as a number.")
    if received < 0:
        raise CashUpError("The amount can't be negative.")
    row.received_by, row.received_amount, row.received_at = receiver.id, received, zim_now()
    row.receive_note = (note or "").strip()[:255] or None
    db.session.commit()


def review_summary(days=30):
    """Per cashier: closes, shortages/overs, and what has happened since their last close."""
    from datetime import timedelta

    from .. import db
    from ..models import CashUp, User
    from ..utils.timeutil import zim_now
    now = zim_now()
    start = now - timedelta(days=days)
    out = []
    users = User.query.filter(User.role.in_(("cashier", "finance"))).order_by(User.full_name).all()
    for u in users:
        if u.is_disabled:
            continue
        rows = CashUp.query.filter(CashUp.user_id == u.id, CashUp.until >= start).all()
        prev = last_close(u.id)
        since = prev.until if prev else None
        open_t = period_totals(u.id, since, now) if since else None
        out.append({
            "user": u, "closes": len(rows),
            "short": r2(sum(-r.variance for r in rows if r.variance < -TOLERANCE)),
            "over": r2(sum(r.variance for r in rows if r.variance > TOLERANCE)),
            "short_days": sum(1 for r in rows if r.variance < -TOLERANCE),
            "last_close": prev.until if prev else None,
            "since_last": None if open_t is None else r2(open_t["cash_sales"] + open_t["extra_income"] - open_t["expenses"]),
            "never_closed": prev is None,
        })
    return out
