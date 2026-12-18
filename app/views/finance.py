"""Finance pages: profit and loss, sorting expenses, owner money, stock value and the stock take."""
from datetime import date, datetime, timedelta

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import db
from ..models import Expense, ExtraIncome, Product
from ..permissions import enforce_declared, requires
from ..security import protect_blueprint, safe_next
from ..services import finance, pos
from ..services.stockledger import log_stock
from ..utils.timeutil import day_range, parse_day, zim_now, zim_today

finance_bp = Blueprint("finance", __name__)
protect_blueprint(finance_bp)
finance_bp.before_request(enforce_declared("reports.view"))   # a page with no declared permission needs this one

PERIODS = (("this_month", "This month"), ("last_month", "Last month"), ("this_quarter", "This quarter"),
           ("this_year", "This year"), ("custom", "Custom dates"))


def _period():
    today = zim_today()
    first_of_month = today.replace(day=1)
    key = request.args.get("period") or "this_month"
    if key == "last_month":
        last = first_of_month - timedelta(days=1)
        first = last.replace(day=1)
    elif key == "this_quarter":
        first, last = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1), today
    elif key == "this_year":
        first, last = date(today.year, 1, 1), today
    elif key == "custom":
        first = parse_day(request.args.get("from"), first_of_month)
        last = parse_day(request.args.get("to"), today)
    else:
        key, first, last = "this_month", first_of_month, today
    if last < first:
        first, last = last, first
    return key, first, last


# ----------------------------------------------------------------------
# Profit and loss
# ----------------------------------------------------------------------
@finance_bp.route("/")
@login_required
@requires("reports.view")
def overview():
    from .admin import backfill_balances_until_today
    backfill_balances_until_today()          # makes sure every day's cash balance exists up to today
    key, first, last = _period()
    return render_template("finance_overview.html", r=finance.report(first, last), period=key,
                           first=first, last=last, periods=PERIODS)


# ----------------------------------------------------------------------
# Sorting expenses + owner money
# ----------------------------------------------------------------------
@finance_bp.route("/expenses")
@login_required
@requires("expenses.categorize")
def expenses():
    show = request.args.get("show", "unsorted")
    month = (request.args.get("month") or "").strip()
    q = Expense.query
    if show == "unsorted":
        q = q.filter(Expense.category.is_(None))
    elif finance.valid_expense_category(show):
        q = q.filter(Expense.category == show)
    else:
        show = "all"
    if month:
        try:
            first = datetime.strptime(month + "-01", "%Y-%m-%d").date()
            last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            q = q.filter(Expense.timestamp.between(day_range(first)[0], day_range(last)[1]))
        except ValueError:
            month = ""
    page = request.args.get("page", 1, type=int)
    rows = q.order_by(Expense.timestamp.desc()).paginate(page=page, per_page=100, error_out=False)
    suggested = {e.id for e in rows.items if not e.category and finance.looks_like_restock(e.description)}
    unsorted = db.session.query(db.func.count(Expense.id), db.func.coalesce(db.func.sum(Expense.amount), 0.0)) \
        .filter(Expense.category.is_(None)).one()
    return render_template("finance_expenses.html", rows=rows, show=show, month=month, suggested=suggested,
                           unsorted_count=int(unsorted[0]), unsorted_total=float(unsorted[1]))


@finance_bp.route("/expenses/save", methods=["POST"])
@login_required
@requires("expenses.categorize")
def expenses_save():
    changed = 0
    for key, value in request.form.items():
        if not key.startswith("cat_") or not finance.valid_expense_category(value):
            continue
        try:
            expense = db.session.get(Expense, int(key[4:]))
        except ValueError:
            continue
        if expense is not None and expense.category != value:
            expense.category = value
            changed += 1
    db.session.commit()
    flash(f"{changed} expense(s) updated." if changed else "Nothing to change.", "success" if changed else "info")
    return redirect(safe_next(request.form.get("next"), url_for("finance.expenses")))


@finance_bp.route("/owner-money", methods=["POST"])
@login_required
@requires("expenses.categorize")
def owner_money():
    """Money the owner puts in (not profit) or takes out for personal use (not a running cost)."""
    kind = request.form.get("kind")
    note = (request.form.get("note") or "").strip()[:150]
    try:
        amount = round(float(request.form.get("amount", 0)), 2)
    except ValueError:
        amount = 0
    if kind not in ("investment", "drawing") or amount <= 0:
        flash("Choose investment or drawing and enter an amount above zero.", "danger")
        return redirect(url_for("finance.expenses"))
    now = zim_now()
    if kind == "investment":
        db.session.add(ExtraIncome(description=f"Owner investment{': ' + note if note else ''}", amount=amount,
                                   category=finance.INVESTMENT, recorded_by=current_user.id, timestamp=now))
    else:
        db.session.add(Expense(description=f"Owner drawings{': ' + note if note else ''}", amount=amount,
                               category=finance.DRAWINGS, recorded_by=current_user.id, timestamp=now))
    db.session.commit()
    pos.recompute_day(now.date())
    flash(f"Recorded ${amount:,.2f} as owner {'investment' if kind == 'investment' else 'drawings'}. "
          "It changes the cash balance but not profit.", "success")
    return redirect(url_for("finance.expenses"))


# ----------------------------------------------------------------------
# Stock value and stock take
# ----------------------------------------------------------------------
@finance_bp.route("/stock-value")
@login_required
@requires("reports.view")
def stock_value():
    rows = finance.valuation_rows()
    totals = {"qty": sum(r["qty"] for r in rows), "value": round(sum(r["value"] for r in rows), 2),
              "retail": round(sum(r["retail"] for r in rows), 2), "margin": round(sum(r["margin"] for r in rows), 2)}
    return render_template("finance_stock_value.html", rows=rows, totals=totals)


@finance_bp.route("/stock-take", methods=["GET", "POST"])
@login_required
@requires("stock.count")
def stock_take():
    if request.method == "POST":
        note = (request.form.get("note") or "Stock take").strip()[:100]
        fixed, value, bad, moved = 0, 0.0, [], []
        for p in Product.query.all():
            raw = (request.form.get(f"count_{p.id}") or "").strip()
            if raw == "":
                continue
            try:
                counted = int(raw)
                if counted < 0:
                    raise ValueError
            except ValueError:
                bad.append(p.name)
                continue
            current = int(p.quantity or 0)
            if request.form.get(f"expected_{p.id}", type=int) != current:
                moved.append(p.name)           # stock changed (a sale, say) while the page was open
                continue
            if counted == current:
                continue
            p.quantity = counted
            log_stock(p.id, counted - current, "count_adjust", note=note, user_id=current_user.id)
            value += (counted - current) * float(p.cost_price or 0)
            fixed += 1
        db.session.commit()
        if fixed:
            flash(f"{fixed} product(s) corrected. Net change in stock value: ${value:,.2f}"
                  f"{' (a shortage; it counts against profit as stock lost)' if value < 0 else ''}.", "success")
        else:
            flash("No differences to save.", "info")
        if moved:
            flash("Skipped because their stock changed while you were counting: " + ", ".join(moved[:8])
                  + ". Count them again.", "warning")
        if bad:
            flash("Skipped (not a whole number): " + ", ".join(bad[:8]), "warning")
        return redirect(url_for("finance.stock_take"))
    products = Product.query.order_by(Product.name).all()
    return render_template("finance_stock_take.html", products=products)


# ----------------------------------------------------------------------
# Cash-ups: every cashier's till closes, and confirming the cash handed over
# ----------------------------------------------------------------------
@finance_bp.route("/cash-ups")
@login_required
@requires("cashup.review")
def cashups():
    from ..models import CashUp, User
    from ..services import cashup as cashup_svc
    uid = request.args.get("user", type=int)
    q = CashUp.query
    if uid:
        q = q.filter(CashUp.user_id == uid)
    if request.args.get("pending"):
        q = q.filter(CashUp.handed_over.isnot(None), CashUp.received_at.is_(None))
    rows = q.order_by(CashUp.until.desc(), CashUp.id.desc()).limit(100).all()
    pending = CashUp.query.filter(CashUp.handed_over.isnot(None), CashUp.received_at.is_(None)).count()
    staff = User.query.filter(User.role.in_(("cashier", "finance"))).order_by(User.full_name).all()
    return render_template("finance_cashups.html", rows=rows, summary=cashup_svc.review_summary(30), pending=pending,
                           staff=staff, uid=uid, only_pending=bool(request.args.get("pending")),
                           label=cashup_svc.variance_label, diff=cashup_svc.receipt_difference)


@finance_bp.route("/cash-ups/<int:cashup_id>/confirm", methods=["POST"])
@login_required
@requires("cashup.review")
def cashup_confirm(cashup_id):
    from ..models import CashUp
    from ..services import cashup as cashup_svc
    row = db.session.get(CashUp, cashup_id)
    if row is None:
        flash("That close was not found.", "danger")
        return redirect(url_for("finance.cashups"))
    raw = (request.form.get("received") or "").strip().replace(",", "")
    try:
        cashup_svc.confirm_handover(row, current_user, raw, request.form.get("note"))
    except cashup_svc.CashUpError as e:
        flash(str(e), "danger")
    else:
        d = cashup_svc.receipt_difference(row.handed_over, row.received_amount)
        flash("Handover confirmed." if abs(d) < 0.005 else
              f"Confirmed, but you received {abs(d):.2f} {'less' if d < 0 else 'more'} than {row.user.full_name or row.user.username} said they handed over.",
              "success" if abs(d) < 0.005 else "warning")
    return redirect(url_for("finance.cashups", pending=1))
