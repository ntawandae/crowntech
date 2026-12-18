# -*- coding: utf-8 -*-
from datetime import datetime, date, timedelta
import logging
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, current_app, abort, jsonify, send_file
)
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename
from sqlalchemy import func
from xhtml2pdf import pisa
from io import BytesIO
import os
import re
import json
import secrets
from werkzeug.security import generate_password_hash
from .. import login_manager
from ..services import documents, finance, pos, quotes
from ..security import safe_next
from ..permissions import enforce_declared, requires
from ..services import photos as photo_svc
from ..services.stockledger import log_stock, stock_levels, day_movements, ledger_start, SOURCE_LABELS
from ..services import storage as cloud
from ..services.pos import PricingError, SaleError
from ..utils.receipts import receipt_items, receipt_pdf, render_pdf, static_link_callback, quotation_pdf, catalog_pdf, stock_list_pdf
from ..utils.timeutil import day_range, parse_day, zim_now, zim_today

# ----------------------------------------------------------------------
# TIMEZONE HELPER – Zimbabwe (UTC+2, no DST)
# ----------------------------------------------------------------------
ZIM_OFFSET = timedelta(hours=2)  # Zimbabwe is UTC+2

def get_utc_range_for_zim_date(zim_date: date):
    """Start/end of a Zimbabwe business day. (Name kept for older callers. Stored times are Zimbabwe
    local time, so this is a plain local-day range - it no longer shifts by 2 hours, which is what
    pushed late-evening sales onto the next day's report.)"""
    return day_range(zim_date)

# ----------------------------------------------------------------------
# Backfill & Balance Correction – Uses Zimbabwe day ranges
# ----------------------------------------------------------------------
def _daily_totals(model, amount_col, first_day, last_day):
    """{date: SUM(amount)} for every day in [first_day, last_day] in ONE grouped query.
    Stored times are Zimbabwe local time, so grouping by the stored date matches day_range()."""
    start, _ = day_range(first_day)
    _, end = day_range(last_day)
    day_col = func.date(model.timestamp)
    rows = (db.session.query(day_col, func.sum(amount_col))
            .filter(model.timestamp.between(start, end))
            .group_by(day_col).all())
    out = {}
    for d, total in rows:
        if isinstance(d, str):
            d = date.fromisoformat(d[:10])
        elif isinstance(d, datetime):
            d = d.date()
        out[d] = float(total or 0.0)
    return out


def backfill_balances_until_today():
    """Recompute and correct DailyCashBalance records up to today (Zimbabwe business days).

    Uses 3 grouped queries for the whole history (previously 3 queries PER DAY on every
    dashboard load, which got slower daily and could exceed the gunicorn worker timeout),
    and commits once at the end."""
    today = zim_now().date()
    all_balances = DailyCashBalance.query.order_by(DailyCashBalance.date.asc()).all()

    if not all_balances:
        db.session.add(DailyCashBalance(date=today, opening_balance=0.0, closing_balance=0.0, updated_at=zim_now()))
        db.session.commit()
        logger.info(f"Initialized first balance for {today}")
        return

    def _as_date(v):
        return v.date() if isinstance(v, datetime) else v

    first_day = _as_date(all_balances[0].date)
    last_day = max(today, _as_date(all_balances[-1].date))

    sales = _daily_totals(Sale, Sale.total_price, first_day, last_day)
    income = _daily_totals(ExtraIncome, ExtraIncome.amount, first_day, last_day)
    expenses = _daily_totals(Expense, Expense.amount, first_day, last_day)

    prev_closing = 0.0
    changed = 0
    for balance in all_balances:
        day = _as_date(balance.date)
        net = sales.get(day, 0.0) + income.get(day, 0.0) - expenses.get(day, 0.0)
        expected_opening = prev_closing
        expected_closing = expected_opening + net

        if abs(balance.opening_balance - expected_opening) > 0.01 or abs(balance.closing_balance - expected_closing) > 0.01:
            balance.opening_balance = round(expected_opening, 2)
            balance.closing_balance = round(expected_closing, 2)
            balance.updated_at = zim_now()
            changed += 1
            logger.info(f"Corrected {day}: Open={expected_opening:.2f}, Close={expected_closing:.2f}")
        prev_closing = balance.closing_balance

    # Backfill missing days up to today
    current_date = _as_date(all_balances[-1].date) + timedelta(days=1)
    while current_date <= today:
        net = sales.get(current_date, 0.0) + income.get(current_date, 0.0) - expenses.get(current_date, 0.0)
        closing = round(prev_closing + net, 2)
        db.session.add(DailyCashBalance(date=current_date, opening_balance=round(prev_closing, 2),
                                        closing_balance=closing, updated_at=zim_now()))
        prev_closing = closing
        changed += 1
        logger.info(f"Backfilled {current_date}: Opening={prev_closing - net:.2f}, Closing={closing:.2f}")
        current_date += timedelta(days=1)

    if changed:
        db.session.commit()

# ----------------------------------------------------------------------
# Blueprint + logger
# ----------------------------------------------------------------------
admin_bp = Blueprint('admin', __name__, url_prefix='/admin')
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
logger.addHandler(handler)

# ----------------------------------------------------------------------
# Models & Utils
# ----------------------------------------------------------------------
from ..models import (
    db, Product, Sale, Expense, DefectRequests, StockRequest, User, UserProfile,
    Quotation, QuotationItem, Receipt, ExtraIncome, DailyCashBalance, SaleReversal, ProductImage,
    StockMovement
)
from app.utils.pdf_generator import generate_quotation_number, generate_pdf

# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def validate_date(date_obj):
    try:
        if isinstance(date_obj, str):
            return datetime.strptime(date_obj, "%Y-%m-%d").date()
        if isinstance(date_obj, (datetime, date)):
            return date_obj if isinstance(date_obj, date) else date_obj.date()
        return None
    except Exception as e:
        logger.error(f"Date validation error: {str(e)}")
        return None

def update_cash_balance(local_date, sales_amount=0.0, income_amount=0.0, expense_amount=0.0):
    """Rebuild that day's balance from the records (the amounts are ignored: the records are the truth)."""
    try:
        pos.recompute_day(local_date)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error updating cash balance {local_date}: {str(e)}")

def calculate_cumulative_balances(selected_date):
    try:
        selected_date = selected_date if isinstance(selected_date, date) else zim_today()
        start_utc, end_utc = get_utc_range_for_zim_date(selected_date)
        prev_day = selected_date - timedelta(days=1)
        prev_balance = DailyCashBalance.query.filter_by(date=prev_day).first()
        opening_balance = round(prev_balance.closing_balance if prev_balance else 0.0, 2)

        total_sales   = db.session.query(func.sum(Sale.total_price))  .filter(Sale.timestamp.between(start_utc, end_utc)).scalar() or 0.0
        total_income  = db.session.query(func.sum(ExtraIncome.amount)).filter(ExtraIncome.timestamp.between(start_utc, end_utc)).scalar() or 0.0
        total_expenses = db.session.query(func.sum(Expense.amount))   .filter(Expense.timestamp.between(start_utc, end_utc)).scalar() or 0.0

        sales = Sale.query.filter(Sale.timestamp.between(start_utc, end_utc)).all()
        total_profit = sum(float(s.profit or 0.0) for s in sales)

        net_cash_flow = total_sales + total_income - total_expenses
        # Profit ignores restock cash and owner money (see services/finance.py); cash flow above still counts them.
        net_profit    = finance.quick(selected_date, selected_date)["net_profit"]

        current = DailyCashBalance.query.filter_by(date=selected_date).first()
        closing_balance = round(current.closing_balance if current else opening_balance + net_cash_flow, 2)

        return (
            opening_balance, round(total_sales, 2), round(total_income, 2), round(total_expenses, 2),
            round(total_profit, 2), round(net_cash_flow, 2), round(net_profit, 2), closing_balance
        )
    except Exception as e:
        logger.error(f"Error calculating balances for {selected_date}: {str(e)}")
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0

# ----------------------------------------------------------------------
# ADMIN DASHBOARD
# ----------------------------------------------------------------------
@admin_bp.route("/dashboard", methods=["GET", "POST"])
@login_required
@requires("reports.view")
def admin_dashboard():
    if request.method == "GET" and request.args.get("view") in ("requests", "defects"):
        return redirect(url_for("admin.stock_requests_page"))

    backfill_balances_until_today()

    view = request.form.get("view", request.args.get("view", "overview"))
    selected_date_str = request.form.get("selected_date", request.args.get("selected_date", zim_now().strftime('%Y-%m-%d')))
    range_type = request.form.get("range_type", request.args.get("range_type", "daily"))  # daily / monthly / quarterly / yearly
    if range_type not in ("daily", "monthly", "quarterly", "yearly"):
        range_type = "daily"

    try:
        base_date = datetime.strptime(selected_date_str, "%Y-%m-%d").date()
    except ValueError:
        base_date = zim_now().date()
        flash("Invalid date format, defaulting to today.", "warning")

    # Quarterly / yearly pickers send a year (and quarter) instead of a date
    pick_year = request.values.get("year", type=int)
    pick_quarter = request.values.get("quarter", type=int)
    if range_type in ("quarterly", "yearly") and pick_year and 2000 <= pick_year <= 2100:
        q = pick_quarter if pick_quarter in (1, 2, 3, 4) else ((base_date.month - 1) // 3 + 1)
        base_date = date(pick_year, 3 * (q - 1) + 1 if range_type == "quarterly" else 1, 1)

    # Determine date range based on view type
    if range_type == "monthly":
        start_date = date(base_date.year, base_date.month, 1)
        end_date = (date(base_date.year + 1, 1, 1) if base_date.month == 12
                    else date(base_date.year, base_date.month + 1, 1)) - timedelta(days=1)
        title_date = start_date.strftime("%B %Y")  # e.g., "February 2026"
    elif range_type == "quarterly":
        quarter = (base_date.month - 1) // 3 + 1
        first_month = 3 * (quarter - 1) + 1
        start_date = date(base_date.year, first_month, 1)
        end_date = (date(base_date.year + 1, 1, 1) if first_month == 10
                    else date(base_date.year, first_month + 3, 1)) - timedelta(days=1)
        title_date = f"Q{quarter} {base_date.year} ({start_date.strftime('%b')} - {end_date.strftime('%b')})"
    elif range_type == "yearly":
        start_date = date(base_date.year, 1, 1)
        end_date = date(base_date.year, 12, 31)
        title_date = str(base_date.year)
    else:
        start_date = base_date
        end_date = base_date
        title_date = start_date.strftime("%Y-%m-%d")

    # Get UTC range covering the full period
    start_utc, end_utc = get_utc_range_for_zim_date(start_date)
    # Extend end_utc to cover the last day fully
    _, end_utc_last = get_utc_range_for_zim_date(end_date)
    end_utc = max(end_utc, end_utc_last)

    # Core financials – aggregate over full range
    # We need to adjust calculate_cumulative_balances to support range instead of single date
    # For now, we'll sum directly (later we can refactor calculate function)
    total_sales = db.session.query(func.sum(Sale.total_price))\
        .filter(Sale.timestamp.between(start_utc, end_utc)).scalar() or 0.0
    total_income = db.session.query(func.sum(ExtraIncome.amount))\
        .filter(ExtraIncome.timestamp.between(start_utc, end_utc)).scalar() or 0.0
    total_expenses = db.session.query(func.sum(Expense.amount))\
        .filter(Expense.timestamp.between(start_utc, end_utc)).scalar() or 0.0
    total_profit = db.session.query(func.sum(Sale.profit))\
        .filter(Sale.timestamp.between(start_utc, end_utc)).scalar() or 0.0

    net_cash_flow = total_sales + total_income - total_expenses
    # Profit ignores restock cash and owner money (see services/finance.py); cash flow above still counts them.
    fin = finance.quick(start_date, end_date)
    net_profit = fin["net_profit"]

    # Opening/closing balance: use first day's opening + monthly net flow
    first_day_balance = DailyCashBalance.query.filter_by(date=start_date).first()
    opening_balance = round(first_day_balance.opening_balance if first_day_balance else 0.0, 2)
    closing_balance = round(opening_balance + net_cash_flow, 2)

    # Products (top sold – full period)
# Products for 'products' view
    products = []
    if view == "products":
        products = (
            Product.query
            .outerjoin(Sale)  # left join so zero-sales products are included
            .group_by(Product.id)
            .order_by(func.coalesce(func.sum(Sale.quantity), 0).desc(), Product.name.asc())
            .all()
        )
    # Paginated data (all transactions in period)
    page = request.args.get("page", 1, type=int)
    per_page = 100
    sales = Sale.query.filter(Sale.timestamp.between(start_utc, end_utc)).order_by(Sale.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    expenses = Expense.query.filter(Expense.timestamp.between(start_utc, end_utc)).order_by(Expense.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    incomes = ExtraIncome.query.filter(ExtraIncome.timestamp.between(start_utc, end_utc)).order_by(ExtraIncome.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)

    # Stock/defect requests: everything raised in the chosen period, plus anything still pending
    stock_requests = StockRequest.query.filter(
        (StockRequest.status == 'pending') | (StockRequest.timestamp.between(start_utc, end_utc))
    ).order_by(StockRequest.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    defect_requests = DefectRequests.query.filter(
        (DefectRequests.status == 'Pending') | (DefectRequests.timestamp.between(start_utc, end_utc))
    ).order_by(DefectRequests.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)

    # Chart / breakdown: one bar per day (daily, monthly) or per month (quarterly, yearly).
    # Four grouped queries cover the whole period, however long it is.
    d_sales = _daily_totals(Sale, Sale.total_price, start_date, end_date)
    d_income = _daily_totals(ExtraIncome, ExtraIncome.amount, start_date, end_date)
    d_expenses = _daily_totals(Expense, Expense.amount, start_date, end_date)
    d_profit = _daily_totals(Sale, Sale.profit, start_date, end_date)

    by_month = range_type in ("quarterly", "yearly")
    buckets = {}  # key -> [label, sales, expenses, income, profit]
    current = start_date
    while current <= end_date:
        key = (current.year, current.month) if by_month else current
        label = current.strftime("%b") if by_month else current.strftime("%d")
        row = buckets.setdefault(key, [label, 0.0, 0.0, 0.0, 0.0])
        row[1] += d_sales.get(current, 0.0)
        row[2] += d_expenses.get(current, 0.0)
        row[3] += d_income.get(current, 0.0)
        row[4] += d_profit.get(current, 0.0)
        current += timedelta(days=1)

    labels = [r[0] for r in buckets.values()]
    sales_data = [round(r[1], 2) for r in buckets.values()]
    expenses_data = [round(r[2], 2) for r in buckets.values()]
    income_data = [round(r[3], 2) for r in buckets.values()]
    profit_data = [round(r[4], 2) for r in buckets.values()]
    breakdown = []
    if by_month:
        for (label, sv, ev, iv, pv) in buckets.values():
            breakdown.append({"label": label, "sales": round(sv, 2), "income": round(iv, 2),
                              "expenses": round(ev, 2), "profit": round(pv, 2),
                              "net_cash": round(sv + iv - ev, 2)})

    # PDF Export – update to monthly if needed
    if request.method == "POST" and request.form.get("action") == "export_pdf":
        try:
            html = render_template(
                "report_pdf.html",
                sales=sales.items,
                expenses=expenses.items,
                incomes=incomes.items,
                stock_requests=stock_requests.items,
                defect_requests=defect_requests.items,
                products=products,
                total_sales=total_sales,
                total_expenses=total_expenses,
                total_income=total_income,
                total_profit=total_profit,
                net_profit=net_profit,
                net_cash_flow=net_cash_flow,
                opening_balance=opening_balance,
                closing_balance=closing_balance,
                date=title_date,  # e.g., "February 2026" or single date
                range_type=range_type,
                current_range=range_type,
                logo_path=url_for("static", filename="images/cthlogo.jpg", _external=True)
            )
            buffer = BytesIO()
            pisa.CreatePDF(html, dest=buffer, link_callback=static_link_callback)
            buffer.seek(0)
            filename = f"admin_report_{title_date.replace(' ', '_')}.pdf"
            return send_file(buffer, as_attachment=True, download_name=filename, mimetype="application/pdf")
        except Exception as e:
            logger.error(f"PDF generation failed: {str(e)}")
            flash("Failed to generate PDF.", "danger")

    # Summary
    summary = {
        "opening_balance": round(opening_balance, 2),
        "total_sales": round(total_sales, 2),
        "total_income": round(total_income, 2),
        "total_expenses": round(total_expenses, 2),
        "total_profit": round(total_profit, 2),
        "net_cash_flow": round(net_cash_flow, 2),
        "net_profit": round(net_profit, 2),
        "closing_balance": round(closing_balance, 2),
        "operating_expenses": fin["operating_expenses"],
        "restock_cash": fin["restock_cash"],
        "owner_drawings": fin["owner_drawings"],
        "owner_investment": fin["owner_investment"],
        "stock_loss": fin["stock_loss"],
        "unsorted_count": fin["unsorted_count"],
    }

    return render_template(
        "admin_dashboard.html",
        view=view,
        selected_date=base_date.strftime("%Y-%m-%d"),
        range_type=range_type,
        title_date=title_date,
        summary=summary,
        opening_balance=summary["opening_balance"],
        closing_balance=summary["closing_balance"],
        total_sales=summary["total_sales"],
        total_income=summary["total_income"],
        total_expenses=summary["total_expenses"],
        total_profit=summary["total_profit"],
        net_cash_flow=summary["net_cash_flow"],
        net_profit=summary["net_profit"],
        fin=fin,
        sales=sales,
        products=products,
        expenses=expenses,
        incomes=incomes,
        stock_requests=stock_requests,
        defect_requests=defect_requests,
        labels=labels,
        sales_data=sales_data,
        expenses_data=expenses_data,
        income_data=income_data,
        profit_data=profit_data,
        breakdown=breakdown,
        pick_year=start_date.year,
        pick_quarter=(start_date.month - 1) // 3 + 1,
        this_year=zim_now().year,
        report_page=True
    )
@admin_bp.route("/backfill_balances", methods=["GET"])
@login_required
@requires("admin.panel")
def backfill_balances():
    backfill_balances_until_today()
    flash("Balances recalculated and backfilled successfully.", "success")
    return redirect(url_for("admin.admin_dashboard"))


@admin_bp.route("/products", methods=["GET"])
@login_required
@requires("products.manage")
def admin_products():
    # Fetch all products ordered by name
    products = Product.query.order_by(Product.name).all()

    return render_template(
        "admin_dashboard.html",  # Or a separate template like "admin_products.html"
        view='products',
        products=products
    )

@admin_bp.route('/add-stock', methods=['GET', 'POST'])
@login_required
@requires("products.manage")
def add_stock():
    if request.method == 'POST':
        mode = request.form.get('mode')
        if mode == 'existing':
            product_id = int(request.form.get('product_id', 0))
            quantity = int(request.form.get('quantity', 0))
            product = Product.query.get(product_id)
            if product and quantity > 0:
                note = ""
                raw_cost = (request.form.get('unit_cost') or '').strip()
                if raw_cost:
                    try:
                        unit_cost = float(raw_cost)
                        if unit_cost < 0:
                            raise ValueError
                    except ValueError:
                        flash("The cost per item must be a number (or leave it empty).", "danger")
                        return redirect(url_for('admin.add_stock'))
                    old_cost = float(product.cost_price or 0)
                    new_cost = finance.weighted_average_cost(product.quantity, old_cost, quantity, unit_cost)
                    product.cost_price = new_cost
                    if abs(new_cost - old_cost) >= 0.005:
                        note = f" Cost price is now ${new_cost:.2f} (was ${old_cost:.2f})."
                product.quantity += quantity
                log_stock(product.id, quantity, "stock_added", user_id=current_user.id)
                db.session.commit()
                flash(f"{quantity} added to {product.name}.{note}", "success")
            else:
                flash("Invalid product or quantity.", "danger")
            return redirect(url_for('admin.add_stock'))

        elif mode == 'new':
            name = request.form.get('name', '').strip()
            brand = request.form.get('brand', '').strip()
            category = request.form.get('category', '').strip()
            price = float(request.form.get('price', 0))
            cost_price = float(request.form.get('cost_price', 0))
            quantity = int(request.form.get('quantity', 0))
            image = request.files.get('image')

            if Product.query.filter(func.lower(Product.name) == func.lower(name)).first():
                flash(f"Product '{name}' already exists.", "danger")
                return redirect(url_for('admin.add_stock'))

            if not image or image.filename == '' or not name or not brand or price < 0 or cost_price < 0 or quantity < 0:
                flash('Please provide valid product details and image.', 'danger')
                return redirect(url_for('admin.add_stock'))

            try:
                filename = _save_photo(image, "new")
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for('admin.add_stock'))

            new_product = Product(
                name=name,
                brand=brand,
                category=category,
                price=price,
                cost_price=cost_price,
                quantity=quantity,
                image_filename=filename
            )
            db.session.add(new_product)
            db.session.flush()
            log_stock(new_product.id, quantity, "new_product", user_id=current_user.id)
            db.session.commit()
            flash(f"New product '{name}' added with {quantity} in stock.", "success")
            more = [f for f in request.files.getlist('more_images') if f and f.filename]
            if more:
                added, problems = _add_extra_photos(new_product, more)
                if added:
                    flash(f"{added} extra photo{'s' if added != 1 else ''} added.", "success")
                for msg in problems:
                    flash(msg, "warning")
            return redirect(url_for('admin.add_stock'))

    products = Product.query.order_by(Product.name).all()
    summary = calculate_cumulative_balances(zim_today())
    summary = {
        "opening_balance": round(summary[0], 2),
        "total_sales": round(summary[1], 2),
        "total_income": round(summary[2], 2),
        "total_expenses": round(summary[3], 2),
        "total_profit": round(summary[4], 2),
        "net_cash_flow": round(summary[5], 2),
        "net_profit": round(summary[6], 2),
        "closing_balance": round(summary[7], 2)
    }
    return render_template(
        'admin_dashboard.html',
        products=products,
        summary=summary,
        view='stock',
        sales=[],
        expenses=[],
        stock_requests=[],
        defect_requests=[],
        sales_labels=[],
        sales_data=[],
        expense_data=[],
        income_data=[],
        selected_date=zim_today(),
        report_page=False
    )

@admin_bp.route('/delete_product/<int:product_id>', methods=['POST'])
@login_required
@requires("products.manage")
def delete_product(product_id):
    product = Product.query.get_or_404(product_id)
    sales_count = Sale.query.filter_by(product_id=product_id).count()
    stock_requests_count = StockRequest.query.filter_by(product_id=product_id).count()
    defect_requests_count = DefectRequests.query.filter_by(product_id=product_id).count()
    quotation_items_count = QuotationItem.query.filter_by(product_id=product_id).count()

    if sales_count > 0 or stock_requests_count > 0 or defect_requests_count > 0 or quotation_items_count > 0:
        flash(f"Cannot delete '{product.name}' as it has associated records.", "danger")
        return redirect(url_for('admin.admin_dashboard', view='products'))

    try:
        photo_files = list(product.all_images)
        db.session.delete(product)
        db.session.commit()
        for fn in photo_files:
            _remove_photo_file(fn)
        flash(f"Product '{product.name}' deleted successfully.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting product: {str(e)}", "danger")
        logger.error(f"Error deleting product ID {product_id}: {str(e)}")

    return redirect(url_for('admin.admin_dashboard', view='products'))

# ----------------------------------------------------------------------
# Product photos (several per product: the shop shows them as a gallery and rotates them on cards)
# ----------------------------------------------------------------------
PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
MAX_PRODUCT_PHOTOS = 8        # per product, including the main photo


def _save_photo(upload, tag):
    """Check one uploaded photo and store it under a unique name (Supabase Storage, or the local disk if that
    isn't set up). Returns the filename or raises ValueError with a message that can be shown to the admin."""
    from PIL import Image
    original = upload.filename or "photo"
    safe = secure_filename(original)
    ext = safe.rsplit(".", 1)[-1].lower() if "." in safe else ""
    if ext not in PHOTO_EXTENSIONS:
        raise ValueError(f"'{original}' isn't a photo file. Use JPG, PNG or WebP.")
    try:
        upload.stream.seek(0)
        with Image.open(upload.stream) as im:
            im.verify()
        upload.stream.seek(0)
    except Exception:
        raise ValueError(f"'{original}' couldn't be read as a photo.")
    filename = f"p{tag}_{secrets.token_hex(5)}.{ext}"
    try:
        photo_svc.store_product_photo(upload.stream, filename)
    except cloud.StorageError as exc:
        logger.error("Photo upload failed: %s", exc)
        raise ValueError(f"'{original}' couldn't be saved to cloud storage. Please try again in a moment.")
    return filename


def _remove_photo_file(filename):
    """Delete a photo (and its cached frames / cloud copies) once nothing refers to it any more."""
    if not filename:
        return
    if Product.query.filter_by(image_filename=filename).count() or ProductImage.query.filter_by(filename=filename).count():
        return
    photo_svc.remove_product_photo(filename)


def _add_extra_photos(product, files):
    """Add uploaded files as extra photos. Returns (how many were added, [problem messages])."""
    added, problems = 0, []
    used = len(product.all_images)
    position = max([img.position for img in product.extra_images] + [-1]) + 1
    for storage in files:
        if used >= MAX_PRODUCT_PHOTOS:
            problems.append(f"A product can have up to {MAX_PRODUCT_PHOTOS} photos, so the rest were skipped.")
            break
        try:
            filename = _save_photo(storage, product.id)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if not product.image_filename:
            product.image_filename = filename            # a product with no photo yet: the first one becomes the main photo
        else:
            db.session.add(ProductImage(product_id=product.id, filename=filename, position=position))
            position += 1
        used += 1
        added += 1
    db.session.commit()
    return added, problems


def _photo_admin(product_id):
    return Product.query.get_or_404(product_id)


@admin_bp.route('/product/<int:product_id>/photos')
@login_required
@requires("products.manage")
def product_photos(product_id):
    product = _photo_admin(product_id)
    photos = []
    if product.image_filename:
        photos.append({"id": 0, "filename": product.image_filename, "main": True})
    photos += [{"id": img.id, "filename": img.filename, "main": False} for img in product.extra_images]
    return render_template('admin_product_photos.html', product=product, photos=photos, max_photos=MAX_PRODUCT_PHOTOS)


@admin_bp.route('/product/<int:product_id>/photos/add', methods=['POST'])
@login_required
@requires("products.manage")
def product_photos_add(product_id):
    product = _photo_admin(product_id)
    from ..security import verify_csrf
    verify_csrf()
    files = [f for f in request.files.getlist('photos') if f and f.filename]
    if not files:
        flash("Choose one or more photos first.", "warning")
    else:
        added, problems = _add_extra_photos(product, files)
        if added:
            flash(f"{added} photo{'s' if added != 1 else ''} added.", "success")
        for msg in problems:
            flash(msg, "warning")
    return redirect(url_for('admin.product_photos', product_id=product.id))


@admin_bp.route('/product/<int:product_id>/photos/<int:photo_id>/main', methods=['POST'])
@login_required
@requires("products.manage")
def product_photo_make_main(product_id, photo_id):
    product = _photo_admin(product_id)
    from ..security import verify_csrf
    verify_csrf()
    img = ProductImage.query.filter_by(id=photo_id, product_id=product.id).first_or_404()
    product.image_filename, img.filename = img.filename, product.image_filename     # swap: old main takes its place
    if not img.filename:
        db.session.delete(img)
    db.session.commit()
    flash("Main photo changed.", "success")
    return redirect(url_for('admin.product_photos', product_id=product.id))


@admin_bp.route('/product/<int:product_id>/photos/<int:photo_id>/move', methods=['POST'])
@login_required
@requires("products.manage")
def product_photo_move(product_id, photo_id):
    product = _photo_admin(product_id)
    from ..security import verify_csrf
    verify_csrf()
    extras = list(product.extra_images)
    index = next((i for i, img in enumerate(extras) if img.id == photo_id), None)
    if index is None:
        abort(404)
    target = index - 1 if request.form.get('direction') == 'left' else index + 1
    if 0 <= target < len(extras):
        extras[index], extras[target] = extras[target], extras[index]
    for pos, img in enumerate(extras):
        img.position = pos
    db.session.commit()
    return redirect(url_for('admin.product_photos', product_id=product.id))


@admin_bp.route('/product/<int:product_id>/photos/<int:photo_id>/delete', methods=['POST'])
@login_required
@requires("products.manage")
def product_photo_delete(product_id, photo_id):
    product = _photo_admin(product_id)
    from ..security import verify_csrf
    verify_csrf()
    if photo_id == 0:                                      # the main photo: the next one takes over
        extras = list(product.extra_images)
        if not extras:
            flash("This is the only photo. Add another one first, then remove this one.", "warning")
            return redirect(url_for('admin.product_photos', product_id=product.id))
        old = product.image_filename
        product.image_filename = extras[0].filename
        db.session.delete(extras[0])
    else:
        img = ProductImage.query.filter_by(id=photo_id, product_id=product.id).first_or_404()
        old = img.filename
        db.session.delete(img)
    db.session.commit()
    _remove_photo_file(old)
    flash("Photo removed.", "info")
    return redirect(url_for('admin.product_photos', product_id=product.id))


@admin_bp.route('/edit_product/<int:product_id>', methods=['POST'])
@login_required
@requires("products.manage")
def edit_product(product_id):
    product = Product.query.get_or_404(product_id)
    data = request.get_json()
    name = data.get('name', '').strip()
    try:
        price = float(data.get('price', 0))
        cost_price = float(data.get('cost_price', 0))
        quantity = int(data.get('quantity', 0))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': "Invalid numeric value."}), 400

    existing_product = Product.query.filter(
        func.lower(Product.name) == func.lower(name),
        Product.id != product_id
    ).first()
    if existing_product:
        return jsonify({'success': False, 'message': f"Product name '{name}' is already in use."}), 400

    if not name or price < 0 or cost_price < 0 or quantity < 0:
        return jsonify({'success': False, 'message': "Please provide valid product details."}), 400

    try:
        old_qty = int(product.quantity or 0)
        product.name = name
        product.price = price
        product.cost_price = cost_price
        product.quantity = quantity
        if quantity != old_qty:
            log_stock(product.id, quantity - old_qty, "manual_edit", user_id=current_user.id)
        db.session.commit()
        return jsonify({
            'success': True,
            'message': f"Product '{product.name}' updated successfully.",
            'product': {
                'id': product.id,
                'name': product.name,
                'price': f"{product.price:.2f}",
                'cost_price': f"{product.cost_price:.2f}",
                'quantity': product.quantity
            }
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error updating product ID {product_id}: {str(e)}")
        return jsonify({'success': False, 'message': f"Error updating product: {str(e)}"}), 500

@admin_bp.route('/record_expense', methods=['POST'])
@login_required
@requires("expenses.record")
def record_expense():
    description = request.form.get('description', '').strip()
    try:
        amount = float(request.form.get('amount', 0))
    except ValueError:
        flash("Invalid expense amount.", "danger")
        return redirect(url_for('admin.admin_dashboard', view='expenses'))

    if not description or amount <= 0:
        flash("Please provide valid expense details.", "danger")
        return redirect(url_for('admin.admin_dashboard', view='expenses'))
    category = finance.valid_expense_category(request.form.get('category'))
    if not category:
        flash("Choose what the expense was for.", "danger")
        return redirect(url_for('admin.admin_dashboard', view='expenses'))

    if not request.form.get('confirm_duplicate'):
        dup = pos.find_recent_duplicate_entry(Expense, description, amount)
        if dup:
            details = [("Earlier entry", f"{dup['row'].description} - ${dup['row'].amount:.2f}, recorded {dup['ago']} by {dup['who']}"),
                       ("This entry", f"{description} - ${amount:.2f}")]
            return pos.duplicate_prompt(f"The same expense was already recorded {dup['ago']}.", details,
                                        "Record this expense anyway",
                                        url_for('admin.admin_dashboard', view='expenses'))

    new_exp = Expense(description=description, amount=amount, category=category,
                      recorded_by=current_user.id, timestamp=zim_now())
    db.session.add(new_exp)
    db.session.commit()

    update_cash_balance(zim_today(), expense_amount=amount)
    flash("Expense recorded.", "success")
    return redirect(url_for('admin.admin_dashboard', view='expenses'))

def _quarter_bounds(day):
    q = (day.month - 1) // 3
    start = date(day.year, 3 * q + 1, 1)
    end = (date(day.year + 1, 1, 1) if q == 3 else date(day.year, 3 * q + 4, 1)) - timedelta(days=1)
    return start, end


@admin_bp.route('/stock-requests')
@login_required
@requires("stock.approve")
def stock_requests_page():
    """
    Requests from cashiers, in two groups: stock ADDED (stock requests) and stock REMOVED
    (defect requests), with a date range so long periods can be pulled.
    """
    today = zim_today()
    period = request.args.get('period', '30d')
    start_d = end_d = None
    if period == 'today':
        start_d = end_d = today
    elif period == '7d':
        start_d, end_d = today - timedelta(days=6), today
    elif period == '30d':
        start_d, end_d = today - timedelta(days=29), today
    elif period == 'quarter':
        start_d, end_d = _quarter_bounds(today)
    elif period == 'year':
        start_d, end_d = date(today.year, 1, 1), date(today.year, 12, 31)
    elif period == 'custom':
        start_d = parse_day(request.args.get('start'), today - timedelta(days=29))
        end_d = parse_day(request.args.get('end'), today)
        if start_d > end_d:
            start_d, end_d = end_d, start_d
    else:  # 'all'
        period = 'all'

    status = request.args.get('status', 'all')
    if status not in ('all', 'pending', 'approved', 'rejected', 'returned'):
        status = 'all'
    text = (request.args.get('q') or '').strip()
    lo = day_range(start_d)[0] if start_d else None
    hi = day_range(end_d)[1] if end_d else None

    def scoped(query, model, with_status=True):
        query = query.outerjoin(Product, Product.id == model.product_id)
        if start_d:
            query = query.filter(model.timestamp.between(lo, hi))
        if with_status and status != 'all':
            query = query.filter(func.lower(model.status) == status)
        if text:
            like = f"%{text.lower()}%"
            query = query.filter(func.lower(Product.name).like(like) | func.lower(func.coalesce(model.reason, '')).like(like))
        return query

    per_page = 50
    page_add = request.args.get('page_add', 1, type=int)
    page_rem = request.args.get('page_rem', 1, type=int)
    adds = scoped(StockRequest.query, StockRequest).order_by(
        StockRequest.timestamp.desc()).paginate(page=page_add, per_page=per_page, error_out=False)
    defects = scoped(DefectRequests.query, DefectRequests).order_by(
        DefectRequests.timestamp.desc()).paginate(page=page_rem, per_page=per_page, error_out=False)

    # what actually moved in the period, per product (approved requests only)
    names = {pid: n for pid, n in db.session.query(Product.id, Product.name)}
    moved = {}

    def bucket(pid):
        return moved.setdefault(pid, {'name': names.get(pid, 'Deleted product'), 'added': 0, 'removed': 0, 'returned': 0})

    for pid, action, qty in (scoped(db.session.query(StockRequest.product_id, StockRequest.action,
                                                     func.sum(StockRequest.quantity)), StockRequest, with_status=False)
                             .filter(func.lower(StockRequest.status) == 'approved')
                             .group_by(StockRequest.product_id, StockRequest.action)):
        bucket(pid)['removed' if action == 'deduct' else 'added'] += int(qty or 0)
    for pid, st, qty in (scoped(db.session.query(DefectRequests.product_id, DefectRequests.status,
                                                 func.sum(DefectRequests.quantity)), DefectRequests, with_status=False)
                         .filter(DefectRequests.status.in_(['Approved', 'Returned']))
                         .group_by(DefectRequests.product_id, DefectRequests.status)):
        b = bucket(pid)
        b['removed'] += int(qty or 0)          # a returned defect was removed first
        if st == 'Returned':
            b['returned'] += int(qty or 0)
    movement = sorted(moved.values(), key=lambda m: m['name'].lower())
    for m in movement:
        m['net'] = m['added'] - m['removed'] + m['returned']
    totals = {k: sum(m[k] for m in movement) for k in ('added', 'removed', 'returned')}
    totals['net'] = totals['added'] - totals['removed'] + totals['returned']

    pending_all = (StockRequest.query.filter_by(status='pending').count()
                   + DefectRequests.query.filter_by(status='Pending').count())
    pending_shown = (scoped(db.session.query(func.count(StockRequest.id)), StockRequest, with_status=False)
                     .filter(StockRequest.status == 'pending').scalar() or 0) + \
                    (scoped(db.session.query(func.count(DefectRequests.id)), DefectRequests, with_status=False)
                     .filter(DefectRequests.status == 'Pending').scalar() or 0)
    users = {u.id: (u.full_name or u.username) for u in User.query.filter(User.role.in_(['cashier', 'admin'])).all()}

    qs = {'period': period, 'status': status, 'q': text}
    if period == 'custom':
        qs.update(start=start_d.isoformat(), end=end_d.isoformat())
    return render_template(
        'admin_stock_requests.html', adds=adds, defects=defects, movement=movement, totals=totals,
        period=period, status=status, q=text, start=start_d, end=end_d, qs=qs, users=users,
        pending_outside=max(pending_all - pending_shown, 0), back=request.full_path.rstrip('?'))


@admin_bp.route('/stock-audit')
@login_required
@requires("reports.view")
def stock_audit():
    """What was in stock at the end of a chosen day (exact since the ledger started, estimated before)."""
    today = zim_today()
    day = min(parse_day(request.args.get('date'), today), today)
    text = (request.args.get('q') or '').strip().lower()
    category = (request.args.get('category') or '').strip()
    only_moved = request.args.get('moved') == '1'

    query = Product.query
    if category:
        query = query.filter(Product.category == category)
    if text:
        query = query.filter(func.lower(Product.name).like(f"%{text}%") | func.lower(func.coalesce(Product.brand, '')).like(f"%{text}%"))
    products = query.order_by(Product.name).all()

    closing, exact = stock_levels(day, products)
    opening, _ = stock_levels(day - timedelta(days=1), products)
    rows = []
    for p in products:
        c, o = closing.get(p.id), opening.get(p.id)
        if c is None:
            continue  # not in the system yet that day
        change = c - (o or 0) if o is not None else c
        if only_moved and change == 0:
            continue
        rows.append({'p': p, 'opening': o, 'change': change, 'closing': c})

    total_units = sum(r['closing'] for r in rows)
    total_value = round(sum(r['closing'] * float(r['p'].cost_price or 0) for r in rows), 2)
    started = ledger_start()
    moves = day_movements(day) if exact else []
    if moves:
        shown = {p.id for p in products}
        moves = [m for m in moves if m.product_id in shown]
    users = {u.id: (u.full_name or u.username) for u in User.query.filter(User.role.in_(['cashier', 'admin'])).all()}
    names = {p.id: p.name for p in products}
    categories = [c for (c,) in db.session.query(Product.category).filter(Product.category.isnot(None)).distinct().order_by(Product.category) if c]
    return render_template(
        'admin_stock_audit.html', day=day, rows=rows, exact=exact, started=started, moves=moves, users=users,
        names=names, labels=SOURCE_LABELS, q=text, category=category, categories=categories, only_moved=only_moved,
        total_units=total_units, total_value=total_value, today=today)


def _requests_back(default_view='requests'):
    """Where to go after approving/rejecting: back to the page the admin was on."""
    nxt = safe_next(request.form.get('next'), '')
    return redirect(nxt or url_for('admin.stock_requests_page'))


@admin_bp.route('/approve_stock_request/<int:request_id>', methods=['POST'])
@login_required
@requires("stock.approve")
def approve_stock_request(request_id):
    req = StockRequest.query.get_or_404(request_id)
    if req.status != 'pending':
        flash("Request already processed.", "warning")
        return _requests_back()

    product = req.product
    if not product or not req.quantity or req.quantity <= 0:
        flash("Invalid request or product.", "danger")
        return _requests_back()

    removing = (req.action or 'add') == 'deduct'
    if removing:
        if (product.quantity or 0) < req.quantity:
            flash(f"Cannot remove {req.quantity} of {product.name}: only {product.quantity} in stock.", "danger")
            return _requests_back()
        product.quantity -= req.quantity
    else:
        product.quantity += req.quantity
    req.status = 'approved'
    req.approved_by = current_user.id
    req.approved_at = zim_now()
    log_stock(product.id, -req.quantity if removing else req.quantity,
              'request_deduct' if removing else 'request_add',
              note=req.reason, ref_id=req.id, user_id=current_user.id)

    try:
        db.session.commit()
        flash(f"Request to {'remove' if removing else 'add'} {req.quantity} x {product.name} approved.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error approving request: {str(e)}", "danger")
        logger.error(f"Error approving StockRequest ID {request_id}: {str(e)}")

    return _requests_back()

@admin_bp.route('/reject_stock_request/<int:request_id>', methods=['POST'])
@login_required
@requires("stock.approve")
def reject_stock_request(request_id):
    req = StockRequest.query.get_or_404(request_id)
    if req.status != 'pending':
        flash("Request already processed.", "warning")
        return _requests_back()

    req.status = 'rejected'
    req.approved_by = current_user.id
    req.rejected_at = zim_now()
    db.session.commit()
    flash(f"Stock request for {req.product.name if req.product else 'product'} rejected.", "info")
    return _requests_back()

@admin_bp.route('/approve_defect/<int:request_id>', methods=['POST'])
@login_required
@requires("stock.approve")
def approve_defect(request_id):
    defect = DefectRequests.query.get_or_404(request_id)
    if defect.status != 'Pending':
        flash("Request already processed.", "warning")
        return _requests_back()

    product = defect.product
    if product.quantity < defect.quantity:
        flash(f"Not enough stock to approve {defect.quantity} units of {product.name}.", "danger")
        return _requests_back()

    product.quantity -= defect.quantity
    defect.status = 'Approved'
    defect.approved_at = zim_now()
    log_stock(product.id, -defect.quantity, 'defect', ref_id=defect.id, user_id=current_user.id)
    db.session.commit()
    flash(f"Defect request for {product.name} approved.", "success")
    return _requests_back()

@admin_bp.route('/reject_defect/<int:request_id>', methods=['POST'])
@login_required
@requires("stock.approve")
def reject_defect(request_id):
    defect = DefectRequests.query.get_or_404(request_id)
    if defect.status != 'Pending':
        flash("Request already processed.", "warning")
        return _requests_back()

    defect.status = 'Rejected'
    defect.rejected_at = zim_now()
    db.session.commit()
    flash(f"Defect request for {defect.product.name} rejected.", "info")
    return _requests_back()

@admin_bp.route('/return_defect/<int:request_id>', methods=['POST'])
@login_required
@requires("stock.approve")
def return_defect(request_id):
    defect = DefectRequests.query.get_or_404(request_id)
    if defect.status != 'Approved':
        flash("Only approved defects can be returned.", "warning")
        return _requests_back()

    product = defect.product
    product.quantity += defect.quantity
    defect.status = 'Returned'
    defect.returned_at = zim_now()
    log_stock(product.id, defect.quantity, 'defect_return', ref_id=defect.id, user_id=current_user.id)
    db.session.commit()
    flash(f"{defect.quantity} units of {product.name} returned to stock.", "success")
    return _requests_back()

@admin_bp.route('/export-report-pdf', methods=['POST'])
@login_required
@requires("reports.view")
def export_report_pdf():
    selected_date = request.form.get('selected_date', zim_now().strftime('%Y-%m-%d'))
    selected_date = validate_date(selected_date)
    if not selected_date:
        selected_date = zim_today()
        flash("Invalid date for PDF export, using today.", "warning")

    start, end = day_range(selected_date)

    sales = Sale.query.filter(Sale.timestamp.between(start, end)).all()
    expenses = Expense.query.filter(Expense.timestamp.between(start, end)).all()
    extra_incomes = ExtraIncome.query.filter(ExtraIncome.timestamp.between(start, end)).all()
    stock_requests = StockRequest.query.filter(StockRequest.timestamp.between(start, end)).all()
    defect_requests = DefectRequests.query.filter(DefectRequests.timestamp.between(start, end)).all()

    summary = calculate_cumulative_balances(selected_date)
    summary = {
        "opening_balance": round(summary[0], 2),
        "total_sales": round(summary[1], 2),
        "total_income": round(summary[2], 2),
        "total_expenses": round(summary[3], 2),
        "total_profit": round(summary[4], 2),
        "net_cash_flow": round(summary[5], 2),
        "net_profit": round(summary[6], 2),
        "closing_balance": round(summary[7], 2)
    }

    rendered = render_template(
        'report_pdf.html',
        summary=summary,
        sales=sales,
        expenses=expenses,
        extra_incomes=extra_incomes,
        stock_requests=stock_requests,
        defect_requests=defect_requests,
        current_range='Daily',
        total_sales=summary['total_sales'],
        total_expenses=summary['total_expenses'],
        total_profit=summary['total_profit'],
        net_profit=summary['net_profit'],
        date=selected_date.strftime('%Y-%m-%d'),
        selected_date=selected_date.strftime('%Y-%m-%d'),
        logo_path=url_for('static', filename='images/cthlogo.jpg', _external=True)
    )

    pdf = BytesIO()
    pisa_status = pisa.CreatePDF(BytesIO(rendered.encode('utf-8')), dest=pdf)
    if pisa_status.err:
        flash("Error generating PDF.", "danger")
        return redirect(url_for('admin.admin_dashboard', view='overview'))

    pdf.seek(0)
    filename = f"daily_report_{selected_date.strftime('%Y-%m-%d')}.pdf"
    return send_file(
        pdf,
        as_attachment=True,
        download_name=filename,
        mimetype='application/pdf'
    )

@admin_bp.route('/quotations', methods=['GET', 'POST'])
@login_required
def quotations():
    if request.method == 'POST':
        try:
            customer, items, discount = quotes.parse_quote_form(request.form)
            email, phone = quotes.parse_contact(request.form)
            q = quotes.save_quotation(current_user, customer, items, discount, email=email, phone=phone)
            flash(f"Quotation {q.quotation_number} created.", "success")
            if request.form.get('email_now'):
                if not email:
                    flash("Add the customer's email address to send the quotation.", "warning")
                else:
                    ok, msg = documents.email_quotation(q, email, current_user)
                    flash(f"Quotation {q.quotation_number}: {msg}" if ok else f"The quotation was saved, but it could not be emailed. {msg}",
                          "success" if ok else "warning")
            if request.form.get('whatsapp_now'):
                ok, msg, wa_url = documents.whatsapp_quotation(q, request.form.get('customer_phone'), current_user)
                if wa_url:
                    return redirect(wa_url)
                flash(f"Quotation {q.quotation_number}: {msg}" if ok else f"The quotation was saved, but it could not be sent on WhatsApp. {msg}",
                      "success" if ok else "warning")
        except PricingError as exc:
            flash(str(exc), "danger")
        except Exception:
            db.session.rollback()
            logger.exception("Error creating quotation")
            flash("The quotation could not be saved. Please try again.", "danger")
        return redirect(url_for('admin.quotations'))

    products = Product.query.order_by(Product.name).all()
    everything = Quotation.query.order_by(Quotation.created_at.desc()).all()
    return render_template('quotations.html', products=products, quotations=everything, edit=None)


@admin_bp.route('/quotations/<int:quotation_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_quotation(quotation_id):
    quotation = Quotation.query.get_or_404(quotation_id)
    if quotation.converted:
        flash("A converted quotation can't be edited.", "warning")
        return redirect(url_for('admin.quotations'))

    if request.method == 'POST':
        try:
            customer, items, discount = quotes.parse_quote_form(request.form)
            email, phone = quotes.parse_contact(request.form)
            quotes.save_quotation(current_user, customer, items, discount, quotation=quotation, email=email, phone=phone)
            flash(f"Quotation {quotation.quotation_number} updated.", "success")
            return redirect(url_for('admin.quotations'))
        except PricingError as exc:
            flash(str(exc), "danger")
        except Exception:
            db.session.rollback()
            logger.exception("Error updating quotation")
            flash("The quotation could not be saved. Please try again.", "danger")
        return redirect(url_for('admin.edit_quotation', quotation_id=quotation.id))

    products = Product.query.order_by(Product.name).all()
    everything = Quotation.query.order_by(Quotation.created_at.desc()).all()
    return render_template('quotations.html', products=products, quotations=everything,
                           edit=quotes.quotation_edit_payload(quotation), edit_id=quotation.id,
                           edit_number=quotation.quotation_number)

@admin_bp.route('/quotations/<int:quotation_id>/email', methods=['POST'])
@login_required
def send_quotation_email(quotation_id):
    from ..security import verify_csrf
    verify_csrf()
    quotation = Quotation.query.get_or_404(quotation_id)
    ok, msg = documents.email_quotation(quotation, request.form.get('email'), current_user, request.form.get('note', ''))
    flash(f"Quotation {quotation.quotation_number}: {msg}" if ok else msg, "success" if ok else "danger")
    return redirect(url_for('admin.quotations'))


@admin_bp.route('/receipt/<int:receipt_id>/email', methods=['POST'])
@login_required
def send_receipt_email(receipt_id):
    from ..security import verify_csrf
    verify_csrf()
    receipt = Receipt.query.get_or_404(receipt_id)
    ok, msg = documents.email_receipt(receipt, request.form.get('email'))
    flash(f"Receipt {receipt.receipt_number}: {msg}" if ok else msg, "success" if ok else "danger")
    return redirect(safe_next(request.form.get('next'), url_for('admin.view_sales')))


@admin_bp.route('/quotations/<int:quotation_id>/whatsapp', methods=['POST'])
@login_required
def send_quotation_whatsapp(quotation_id):
    from ..security import verify_csrf
    verify_csrf()
    quotation = Quotation.query.get_or_404(quotation_id)
    ok, msg, wa_url = documents.whatsapp_quotation(quotation, request.form.get('phone'), current_user, request.form.get('note', ''))
    if wa_url:
        return redirect(wa_url)
    flash(f"Quotation {quotation.quotation_number}: {msg}" if ok else msg, "success" if ok else "danger")
    return redirect(url_for('admin.quotations'))


@admin_bp.route('/receipt/<int:receipt_id>/whatsapp', methods=['POST'])
@login_required
def send_receipt_whatsapp(receipt_id):
    from ..security import verify_csrf
    verify_csrf()
    receipt = Receipt.query.get_or_404(receipt_id)
    ok, msg, wa_url = documents.whatsapp_receipt(receipt, request.form.get('phone'))
    if wa_url:
        return redirect(wa_url)
    flash(f"Receipt {receipt.receipt_number}: {msg}" if ok else msg, "success" if ok else "danger")
    return redirect(safe_next(request.form.get('next'), url_for('admin.view_sales')))


@admin_bp.route('/quotations/<int:quotation_id>/convert', methods=['POST'])
@login_required
def convert_quotation(quotation_id):
    quotation = Quotation.query.get_or_404(quotation_id)
    try:
        result = quotes.convert_to_sale(
            quotation, current_user,
            customer_email=request.form.get('customer_email', ''),
            customer_phone=request.form.get('customer_phone', ''),
            delivery_fee=request.form.get('delivery_fee') or 0)
    except (PricingError, SaleError) as exc:
        flash(str(exc), "danger")
        return redirect(url_for('admin.quotations'))
    except Exception:
        db.session.rollback()
        logger.exception("Error converting quotation")
        flash("Something went wrong converting that quotation. Nothing was changed.", "danger")
        return redirect(url_for('admin.quotations'))

    receipt = result['receipt']
    flash(f"Quotation {quotation.quotation_number} converted. Receipt #{receipt.receipt_number} recorded.", "success")
    emailed = documents.auto_email_receipt(receipt)
    if emailed:
        flash(emailed, "success")
    wa = documents.auto_whatsapp_receipt(receipt)
    if wa:
        flash(wa, "success")
    pdf = receipt_pdf(receipt, result['items'], current_user.full_name)
    if pdf is None:
        flash("The receipt PDF could not be created: reprint it from Sales.", "warning")
        return redirect(url_for('admin.quotations'))
    return send_file(pdf, as_attachment=True, download_name=f"receipt_{receipt.receipt_number}.pdf",
                     mimetype='application/pdf')

@admin_bp.route('/download_quotation/<int:quotation_id>')
@login_required
def download_quotation(quotation_id):
    quotation = Quotation.query.get_or_404(quotation_id)
    pdf = quotation_pdf(quotation, (quotation.created_by.full_name if quotation.created_by else None) or current_user.full_name)
    if pdf is None:
        flash("Failed to generate the quotation PDF.", "danger")
        return redirect(url_for('admin.quotations'))
    return send_file(pdf, as_attachment=True, download_name=f"quotation_{quotation.quotation_number}.pdf",
                     mimetype='application/pdf')


@admin_bp.route('/receipt/<int:receipt_id>/pdf')
@login_required
def reprint_receipt(receipt_id):
    receipt = Receipt.query.get_or_404(receipt_id)
    pdf = receipt_pdf(receipt, receipt_items(receipt), current_user.full_name)
    if pdf is None:
        flash("Could not create the receipt PDF.", "danger")
        return redirect(url_for('admin.view_sales'))
    return send_file(pdf, as_attachment=True, download_name=f"receipt_{receipt.receipt_number}.pdf",
                     mimetype='application/pdf')

@admin_bp.route('/download_catalog')
@login_required
@requires("products.manage")
def download_catalog():
    try:
        pdf = catalog_pdf(Product.query.all())
        if pdf is None:
            raise RuntimeError("the PDF engine could not build the document")
        return send_file(pdf, as_attachment=True, download_name="Crown_Tech_Hub_Catalogue.pdf", mimetype='application/pdf')
    except Exception as e:
        logger.exception("Catalogue PDF failed")
        flash(f"Error generating PDF: {str(e)}", "danger")
        return redirect(url_for('admin.admin_dashboard', view='products'))

@admin_bp.route('/download_stock_list')
@login_required
@requires("products.manage")
def download_stock_list():
    try:
        pdf = stock_list_pdf(Product.query.all())
        if pdf is None:
            raise RuntimeError("the PDF engine could not build the document")
        return send_file(pdf, as_attachment=True, download_name="Crown_Tech_Hub_Stock_List.pdf", mimetype='application/pdf')
    except Exception as e:
        logger.exception("Stock list PDF failed")
        flash(f"Error generating stock list PDF: {str(e)}", "danger")
        return redirect(url_for('admin.admin_dashboard', view='products'))


# inside your admin routes
@admin_bp.route('/view_sales', methods=['GET'])
@login_required
@requires("reports.view")
def view_sales():
    today = zim_now().date()
    date_filter = request.args.get('date', today.strftime('%Y-%m-%d'))
    search_query = request.args.get('search', '').strip()

    # --- Base query ---
    query = Sale.query.join(Product).outerjoin(Receipt)

    # --- Search first: if search query present, ignore date filter ---
    if search_query:
        query = query.filter(
            db.or_(
                Receipt.receipt_number.ilike(f"%{search_query}%"),
                Product.name.ilike(f"%{search_query}%")
            )
        )
        flash(f"Showing results for search: '{search_query}'", "info")
    else:
        # --- Otherwise, default to today's sales ---
        try:
            selected_date = datetime.strptime(date_filter, '%Y-%m-%d')
            start = selected_date.replace(hour=0, minute=0, second=0, microsecond=0)
            end = selected_date.replace(hour=23, minute=59, second=59, microsecond=999999)
            query = query.filter(Sale.timestamp.between(start, end))
        except ValueError:
            flash("Invalid date format provided.", "warning")

    # --- Sorting newest first ---
    query = query.order_by(Sale.timestamp.desc())

    # --- Pagination ---
    page = request.args.get('page', 1, type=int)
    per_page = 50
    sales = query.paginate(page=page, per_page=per_page, error_out=False)

    return render_template(
        'admin_view_sales.html',
        sales=sales.items,
        pagination=sales,
        date_filter=date_filter,
        search_query=search_query,
        today=today
    )


@admin_bp.route('/reverse_sale/<int:sale_id>', methods=['POST'])
@login_required
@requires("sales.reverse")
def reverse_sale(sale_id):
    """Undo one sale line: put the stock back, remove the sale and keep a record of who did it and why."""
    from ..security import verify_csrf
    verify_csrf()

    back = redirect(request.referrer or url_for('admin.view_sales'))
    reason = (request.form.get('reason') or '').strip()
    if len(reason) < 3:
        flash("Please give a reason for reversing this sale.", "danger")
        return back

    sale = Sale.query.get_or_404(sale_id)
    product = sale.product
    if not product:
        flash("Product not found for this sale.", "danger")
        return back

    # Work out everything we need to show afterwards before the row is deleted.
    sale_date = sale.timestamp.date()
    quantity = sale.quantity
    amount_reversed = sale.total_price
    receipt = sale.receipt

    # Put the stock back and write it in the stock ledger.
    product.quantity += quantity
    log_stock(product.id, quantity, 'sale_reversal', ref_id=sale.id, user_id=current_user.id)

    db.session.add(SaleReversal(
        sale_id=sale.id, product_id=product.id, quantity=quantity,
        amount_reversed=amount_reversed, reason=reason[:255], reversed_by=current_user.id))
    db.session.delete(sale)
    db.session.flush()

    # If that was the last item on the receipt, the delivery fee booked as income goes too.
    delivery_note = ""
    if receipt is not None and (receipt.delivery_fee or 0) > 0:
        left = Sale.query.filter(Sale.receipt_id == receipt.id).count()
        if left == 0:
            removed = ExtraIncome.query.filter_by(
                description=f"Delivery fee - {receipt.receipt_number}").delete(synchronize_session=False)
            if removed:
                delivery_note = f" The ${receipt.delivery_fee:.2f} delivery fee on {receipt.receipt_number} was removed too."

    try:
        db.session.commit()
        # The daily balances are rebuilt from the records, so this day and every later day are corrected.
        backfill_balances_until_today()
        flash(f"Sale reversed. ${amount_reversed:.2f} taken off {sale_date} and {quantity} unit(s) put back in stock.{delivery_note}",
              "success")
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error reversing sale {sale_id}: {e}")
        flash("The sale could not be reversed. Nothing was changed.", "danger")

    return back

import secrets
from werkzeug.security import generate_password_hash

STAFF_LOGIN_ROLES = ("admin", "cashier", "finance")
ANONYMISED_SUFFIX = "@removed.invalid"          # emails of staff who were removed but kept for the records
_DELETED_WITH_USER = {"user_profile", "auth_token", "customer_address", "pay_profile"}   # personal data, no history


def _user_history_count(user_id):
    """How many records (sales, receipts, expenses, payroll...) point at this user. Found from the table
    definitions, so a table added later is counted automatically."""
    total = 0
    for table in db.metadata.sorted_tables:
        if table.name == "user" or table.name in _DELETED_WITH_USER:
            continue
        for col in table.columns:
            if any(fk.column.table.name == "user" for fk in col.foreign_keys):
                total += db.session.query(func.count()).select_from(table).filter(col == user_id).scalar() or 0
    return total


def _delete_personal_rows(user):
    from .auth import remove_contract_file
    if user.profile is not None and user.profile.contract_file:
        remove_contract_file(user.profile.contract_file)
    for table in db.metadata.sorted_tables:
        if table.name in _DELETED_WITH_USER:
            for col in table.columns:
                if any(fk.column.table.name == "user" for fk in col.foreign_keys):
                    db.session.execute(table.delete().where(col == user.id))


@admin_bp.route("/users/delete/<int:user_id>", methods=["POST"])
@login_required
@requires("users.manage")
def delete_user(user_id):
    """Remove a DISABLED staff account. No records -> deleted for good. Has records -> anonymised: the login and
    personal details go, but sales, payroll and reports keep working under "Former staff #id"."""
    from ..security import verify_csrf
    verify_csrf()
    user = User.query.get_or_404(user_id)
    if user.role in ("customer", "system") or user.id == current_user.id:
        flash("That account can't be removed here.", "warning")
        return redirect(url_for("admin.users"))
    if not user.is_disabled:
        flash("Disable the account first, then you can remove it.", "warning")
        return redirect(url_for("admin.users"))

    name = user.full_name or user.username
    try:
        if _user_history_count(user.id) == 0:
            _delete_personal_rows(user)
            db.session.flush()
            db.session.delete(user)
            db.session.commit()
            flash(f"{name} was deleted.", "success")
        else:
            _delete_personal_rows(user)
            user.username = f"former-staff-{user.id}{ANONYMISED_SUFFIX}"
            user.full_name = f"Former staff #{user.id}"
            user.password = generate_password_hash(secrets.token_urlsafe(24))
            user.phone = None
            user.active = False
            user.must_change_password = False
            db.session.commit()
            flash(f"{name} has records (sales, payroll or similar), so the account was anonymised instead: the "
                  "sign-in and personal details are gone and the records now show \"Former staff #" + str(user.id) + "\".",
                  "success")
    except Exception:
        db.session.rollback()
        logger.exception("Could not remove user %s", user_id)
        flash("The account could not be removed. Nothing was changed.", "danger")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/create", methods=["POST"])
@login_required
@requires("users.manage")
def create_user():
    email = request.form["email"].lower()
    full_name = request.form["full_name"]
    role = request.form["role"]
    password = request.form["password"]

    if role not in STAFF_LOGIN_ROLES:
        flash("Invalid role.", "danger")
        return redirect(url_for("admin.users"))

    if User.query.filter_by(username=email).first():
        flash("User already exists.", "warning")
        return redirect(url_for("admin.users"))

    if len(password) < 8:
        flash("The temporary password must be at least 8 characters.", "danger")
        return redirect(url_for("admin.users"))

    user = User(
        username=email,
        full_name=full_name,
        role=role,
        password=generate_password_hash(password),
        email_verified=True,          # an admin vouches for staff
        must_change_password=True,    # they choose their own at first sign-in
    )

    db.session.add(user)
    db.session.commit()

    try:
        from ..services.mailer import abs_url, send_template
        send_template(email, "Your Crown Tech Hub staff account", "staff_welcome", name=full_name, role=role,
                      link=abs_url(url_for("auth.login")))
    except Exception:
        logger.exception("Could not queue the staff welcome email")

    flash("User created. They will be asked to choose their own password at first sign-in.", "success")
    return redirect(url_for("admin.users"))

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@admin_bp.route("/users/edit/<int:user_id>", methods=["POST"])
@login_required
@requires("users.manage")
def edit_user(user_id):
    """Change a staff member's name, email and (optionally) role."""
    from ..security import verify_csrf
    verify_csrf()

    user = User.query.get_or_404(user_id)
    if user.role in ("customer", "system"):
        flash("That account is not managed here.", "warning")
        return redirect(url_for("admin.users"))

    full_name = " ".join((request.form.get("full_name") or "").split())
    email = (request.form.get("email") or "").strip().lower()
    new_role = (request.form.get("role") or user.role).strip()

    if len(full_name) < 2 or len(full_name) > 100:
        flash("Enter the person's full name (2 to 100 characters).", "danger")
        return redirect(url_for("admin.users"))
    if not EMAIL_PATTERN.match(email) or len(email) > 100:
        flash("Enter a valid email address.", "danger")
        return redirect(url_for("admin.users"))
    clash = User.query.filter(User.username == email, User.id != user.id).first()
    if clash:
        flash(f"{email} is already used by another account.", "danger")
        return redirect(url_for("admin.users"))

    # Role changes: only between staff roles. Disabled accounts are re-enabled with the Enable button.
    if user.role in STAFF_LOGIN_ROLES and new_role in STAFF_LOGIN_ROLES and new_role != user.role:
        if user.id == current_user.id:
            flash("You can't change your own role. Ask another admin to do it.", "warning")
            return redirect(url_for("admin.users"))
        if user.role == "admin" and User.query.filter_by(role="admin").filter(User.active.isnot(False)).count() <= 1:
            flash("There must always be at least one admin.", "danger")
            return redirect(url_for("admin.users"))
        user.role = new_role
        changed_role = True
    else:
        changed_role = False

    changed = changed_role or user.username != email or (user.full_name or "") != full_name
    user.username = email
    user.full_name = full_name

    if not changed:
        flash("No changes to save.", "info")
        return redirect(url_for("admin.users"))

    db.session.commit()
    flash(f"{full_name}'s details were updated.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users")
@login_required
@requires("users.manage")
def users():
    # Staff only - online customers and the internal "Online shop" account are not managed here.
    users = (User.query.filter(User.role.in_(list(STAFF_LOGIN_ROLES) + ["disabled"]))
             .filter(~User.username.like("%" + ANONYMISED_SUFFIX))
             .order_by(User.role, User.full_name).all())

    # Data for the "View details" and "Edit" pop-ups (rendered with |tojson, so quotes etc. are safe).
    profiles = {}
    for u in users:
        p = u.profile
        profiles[u.id] = {
            "full_name": u.full_name or "",
            "email": u.username,
            "role": u.role,
            "disabled": u.is_disabled,
            "phone_number": (p.phone_number if p else None) or "N/A",
            "id_number": (p.id_number if p else None) or "N/A",
            "dob": (p.dob.strftime("%d %b %Y") if p and p.dob else "N/A"),
            "sex": (p.sex if p else None) or "N/A",
            "address": (p.address if p else None) or "N/A",
            "qualifications": (p.qualifications if p else None) or "N/A",
            "next_of_kin": (p.next_of_kin if p else None) or "N/A",
            "next_of_kin_contact": (p.next_of_kin_contact if p else None) or "N/A",
            "next_of_kin_address": (p.next_of_kin_address if p else None) or "N/A",
            "contract_file": url_for("auth.contract", user_id=u.id) if p and p.contract_file else "",
        }
    active_admins = sum(1 for u in users if u.role == "admin" and not u.is_disabled)
    return render_template("admin_users.html", users=users, profiles=profiles, active_admins=active_admins)
@admin_bp.route("/users/toggle/<int:user_id>", methods=["POST"])
@login_required
@requires("users.manage")
def toggle_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.role in ("customer", "system"):
        flash("Customer accounts are not managed here.", "warning")
        return redirect(url_for("admin.users"))

    if user.id == current_user.id:
        flash("You can't disable your own account.", "warning")
        return redirect(url_for("admin.users"))

    if user.is_disabled:
        # Turn back on. Accounts disabled before the active flag existed lost their role; they return as cashiers.
        if user.role == "disabled":
            user.role = "cashier"
        user.active = True
    else:
        # Protect last admin: at least one working admin must remain
        if user.role == "admin" and User.query.filter_by(role="admin").filter(User.active.isnot(False)).count() <= 1:
            flash("Cannot disable the last admin.", "danger")
            return redirect(url_for("admin.users"))
        user.active = False   # the role stays, so enabling again restores the same access

    db.session.commit()
    flash("User status updated.", "success")
    return redirect(url_for("admin.users"))

@admin_bp.route("/users/reset-password/<int:user_id>", methods=["POST"])
@login_required
@requires("users.manage")
def reset_password(user_id):
    user = User.query.get_or_404(user_id)
    if user.role == "system":
        flash("That account cannot be changed.", "warning")
        return redirect(url_for("admin.users"))

    new_password = secrets.token_urlsafe(8)
    user.password = generate_password_hash(new_password)
    user.must_change_password = True

    db.session.commit()

    flash(f"Temporary password: {new_password} (they will be asked to change it at next sign-in)", "info")
    return redirect(url_for("admin.users"))
@admin_bp.route("/users/unlock-profile/<int:user_id>", methods=["POST"])
@login_required
@requires("users.manage")
def unlock_profile(user_id):
    profile = UserProfile.query.filter_by(user_id=user_id).first_or_404()
    profile.editable = True
    db.session.commit()
    flash(f"{profile.user.full_name}'s profile is now editable.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route('/email-setup', methods=['GET', 'POST'])
@login_required
def email_setup():
    """Shows how email is configured and sends a real test message, reporting the exact result."""
    import os
    from ..security import client_key, record_failure, throttled
    from ..services.aliyun_dm import REGIONS
    from ..services.mailer import backend_name, send_email_sync

    cfg = current_app.config
    if request.method == 'POST':
        key = client_key('emailtest')
        if throttled(key, limit=10, window=3600):
            flash("Too many test emails this hour. Try again later.", "warning")
        else:
            record_failure(key)
            to = (request.form.get('to') or current_user.username).strip()
            ok, message = send_email_sync(
                to, f"{cfg['BUSINESS_NAME']} email test",
                f"This is a test email from {cfg['BUSINESS_NAME']}.\n\nIf you can read this, email sending works.\n",
                f"<p>This is a test email from <strong>{cfg['BUSINESS_NAME']}</strong>.</p><p>If you can read this, email sending works.</p>")
            flash(message, 'success' if ok else 'danger')
        return redirect(url_for('admin.email_setup'))

    on_render = os.environ.get('RENDER', '').lower() == 'true'
    behind_proxy = os.environ.get('BEHIND_PROXY', '').lower() in ('1', 'true', 'yes')
    backend = backend_name(cfg)
    warnings = []
    key_id = cfg['ALIYUN_DM_ACCESS_KEY_ID']
    if backend == 'aliyun_api':
        host, region_id = REGIONS.get(cfg['ALIYUN_DM_REGION'], (None, None))
        status = [
            ("Mode", "Alibaba Direct Mail (HTTPS API)"),
            ("Region", f"{cfg['ALIYUN_DM_REGION']} ({cfg['ALIYUN_DM_ENDPOINT'] or host or 'unknown region'})"),
            ("AccessKey ID", (key_id[:4] + '...' + key_id[-3:]) if len(key_id) > 8 else 'set'),
            ("AccessKey Secret", "set" if cfg['ALIYUN_DM_ACCESS_KEY_SECRET'] else "NOT SET"),
            ("Sent from", f"{cfg['MAIL_FROM_NAME']} <{cfg['MAIL_FROM']}>"),
        ]
        if not cfg['ALIYUN_DM_ACCESS_KEY_SECRET']:
            warnings.append("ALIYUN_DM_ACCESS_KEY_SECRET is empty. Set it to the secret of the AccessKey above.")
        if host is None and not cfg['ALIYUN_DM_ENDPOINT']:
            warnings.append("ALIYUN_DM_REGION must be hangzhou, singapore or sydney (the region where the sender address was created).")
    elif backend == 'smtp':
        encryption = 'SSL from the start' if cfg['MAIL_USE_SSL'] else ('STARTTLS' if cfg['MAIL_USE_TLS'] else 'None')
        status = [
            ("Mode", "SMTP"),
            ("Server", f"{cfg['MAIL_SERVER']}:{cfg['MAIL_PORT']}"),
            ("Encryption", encryption),
            ("Login", cfg['MAIL_USERNAME'] or '-'),
            ("Password", "set" if cfg['MAIL_PASSWORD'] else "NOT SET"),
            ("Sent from", f"{cfg['MAIL_FROM_NAME']} <{cfg['MAIL_FROM']}>"),
        ]
        if on_render and cfg['MAIL_PORT'] in (25, 465, 587):
            warnings.append("Render's free plan blocks outbound ports 25, 465 and 587. Use the Direct Mail API instead "
                            "(ALIYUN_DM_ACCESS_KEY_ID / SECRET), or SMTP on port 80 with MAIL_USE_TLS=true.")
    else:
        status = [("Mode", "Development: emails are only saved in instance/outbox/")]
        warnings.append("No email service is configured: customers will NOT receive verification, reset or order emails. "
                        "Set ALIYUN_DM_ACCESS_KEY_ID and ALIYUN_DM_ACCESS_KEY_SECRET (or the MAIL_* SMTP settings).")
    if not cfg['PUBLIC_BASE_URL']:
        warnings.append("PUBLIC_BASE_URL is not set. Links in emails will use whatever address the request arrived on. "
                        "Set it to your site address, e.g. https://crowntechhub.co.zw")
    elif not cfg['PUBLIC_BASE_URL'].startswith('https://'):
        warnings.append("PUBLIC_BASE_URL should start with https:// so email links are secure.")
    if on_render and not behind_proxy:
        warnings.append("BEHIND_PROXY is not set to true. On Render, every visitor then looks like the same address, so "
                        "login limits are shared by everyone and some links may use http. Set BEHIND_PROXY=true.")
    status += [
        ("Site address", cfg['PUBLIC_BASE_URL'] or "not set"),
        ("Google sign-in", "configured" if cfg['GOOGLE_CLIENT_ID'] and cfg['GOOGLE_CLIENT_SECRET'] else "not configured"),
        ("PayPal", f"configured ({cfg['PAYPAL_MODE']})" if cfg['PAYPAL_CLIENT_ID'] and cfg['PAYPAL_CLIENT_SECRET'] else "not configured"),
        ("Paynow", "configured" if cfg['PAYNOW_INTEGRATION_ID'] and cfg['PAYNOW_INTEGRATION_KEY'] else "not configured"),
    ]
    return render_template('admin_email_setup.html', status=status, warnings=warnings,
                           default_to=current_user.username)


# Blanket rule for this whole blueprint. A route's own @requires("...") decides who may use it; a route
# without one is admin-only ("admin.panel"), so a forgotten decorator can never open a page to cashiers.
admin_bp.before_request(enforce_declared("admin.panel"))
