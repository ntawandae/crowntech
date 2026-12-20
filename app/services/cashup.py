"""
Cash handover at clock-out.

    should hold = cash still with them at the last handover + cash sales + extra income - expenses   (all entered by that person)

When a cashier clocks out they may enter the cash they hand over. Finance (or admin) confirms what they actually
received. The handover is compared with what the records say that person should be holding, and what remains is
carried into the next handover.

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
    """(since, carried) for this user's next handover."""
    from ..utils.timeutil import day_range, zim_now
    now = now or zim_now()
    prev = last_close(user_id)
    if prev is not None:
        return prev.until, prev.closing_float
    return day_range(now)[0], 0.0            # first ever handover: count from this morning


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


def should_hold(user_id, now=None):
    """What the records say this person is holding right now."""
    from ..utils.timeutil import zim_now
    now = now or zim_now()
    since, carried = period_for(user_id, now)
    t = period_totals(user_id, since, now)
    return expected_cash(carried, t["cash_sales"], t["extra_income"], t["expenses"]), since, carried, t


def hand_over(user, amount, note=None):
    """Record the cash a person hands over when clocking out. Returns the saved row (None if nothing entered)."""
    from .. import db
    from ..models import CashUp
    from ..utils.timeutil import zim_now

    if amount is None or str(amount).strip() == "":
        return None
    try:
        amount = r2(str(amount).replace(",", ""))
    except (TypeError, ValueError):
        raise CashUpError("Enter the cash handover as a number, or leave it empty.")
    if amount < 0:
        raise CashUpError("The handover can't be negative.")
    now = zim_now()
    exp, since, carried, t = should_hold(user.id, now)
    row = CashUp(user_id=user.id, since=since, until=now, opening_float=r2(carried), cash_sales=t["cash_sales"],
                 extra_income=t["extra_income"], expenses=t["expenses"], expected=exp, counted=amount, variance=0.0,
                 handed_over=amount, handed_at=now, note=(note or "").strip()[:255] or None)
    db.session.add(row)
    db.session.commit()
    return row


def confirm_handover(row, receiver, received, note=None):
    from .. import db
    from ..utils.timeutil import zim_now
    if row.handed_over is None:
        raise CashUpError("No handover was recorded for this entry.")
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


def review_summary():
    """Per cashier: what they should be holding now, and their last handover."""
    from ..models import User
    out = []
    for u in User.query.filter(User.role.in_(("cashier", "finance"))).order_by(User.full_name).all():
        if u.is_disabled:
            continue
        exp, since, carried, t = should_hold(u.id)
        prev = last_close(u.id)
        out.append({"user": u, "holding": exp, "last_handover": prev.until if prev else None,
                    "last_amount": prev.handed_over if prev else None})
    return out
