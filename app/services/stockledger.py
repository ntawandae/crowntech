"""
Stock ledger: records every change to a product's quantity so the admin can see what was in
stock on any past day.

How "stock on a date" is answered
---------------------------------
* From the day the ledger started (the baseline snapshot) onward the answer is EXACT: it is the
  quantity right after the last recorded change on or before that day.
* Before the ledger started nothing was recorded, so the answer is an ESTIMATE: we start from
  the baseline and undo the movements we can still find in the old data (sales, reversals,
  approved stock requests, approved/returned defects, paid online orders).
  Direct "Add stock" and "Edit product" changes made before the ledger existed were never
  recorded anywhere, so estimates can be off by those amounts.
"""
import logging
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import func

from .. import db
from ..models import (DefectRequests, Order, OrderItem, Product, Receipt, Sale, SaleReversal,
                      StockMovement, StockRequest)
from ..utils.timeutil import day_range, zim_now

log = logging.getLogger(__name__)

ZIM_OFFSET = timedelta(hours=2)  # online orders store UTC; everything else is Zimbabwe time

SOURCE_LABELS = {
    "baseline": "Starting snapshot",
    "sale": "Sale",
    "sale_reversal": "Sale reversed",
    "request_add": "Stock request (add)",
    "request_deduct": "Stock request (remove)",
    "defect": "Defect removed",
    "defect_return": "Defect returned",
    "online_order": "Online order",
    "online_order_release": "Online order released",
    "stock_added": "Stock added by admin",
    "new_product": "New product",
    "manual_edit": "Edited by admin",
    "count_adjust": "Stock count correction",
}


# ----------------------------------------------------------------------
# writing
# ----------------------------------------------------------------------
def log_stock(product_id, change, source, note=None, ref_id=None, user_id=None, timestamp=None):
    """
    Record one quantity change. Call it AFTER the product's quantity was changed and BEFORE the
    caller commits, so the ledger row is saved (or rolled back) together with the change.
    Never raises: a ledger problem must not stop a sale.
    """
    if not product_id:
        return
    try:
        with db.session.begin_nested():
            db.session.flush()
            after = db.session.query(Product.quantity).filter(Product.id == product_id).scalar()
            db.session.add(StockMovement(
                product_id=product_id, change=int(change), qty_after=int(after or 0), source=source,
                note=(note or None) and str(note)[:255], ref_id=ref_id, user_id=user_id,
                timestamp=timestamp or zim_now()))
    except Exception:  # pragma: no cover - defensive
        log.exception("Could not write stock ledger row")


def ensure_baseline():
    """One-time snapshot of every product's current quantity (the ledger's starting point)."""
    if StockMovement.query.filter_by(source="baseline").first():
        return
    now = zim_now()
    for pid, qty in db.session.query(Product.id, Product.quantity).all():
        db.session.add(StockMovement(product_id=pid, change=0, qty_after=int(qty or 0),
                                     source="baseline", note="Ledger started", timestamp=now))
    db.session.commit()


def ledger_start():
    return db.session.query(func.min(StockMovement.timestamp)).filter(
        StockMovement.source == "baseline").scalar()


# ----------------------------------------------------------------------
# reading
# ----------------------------------------------------------------------
def _legacy_net(product_ids, after, upto):
    """
    {product_id: net change} of the movements we can reconstruct from old records with
    after < time <= upto. Used only for dates before the ledger started.
    """
    net = defaultdict(int)
    if not product_ids or after >= upto:
        return net
    ids = set(product_ids)

    # sales (online-order sales are counted below at the time the stock was actually taken)
    for pid, qty in (db.session.query(Sale.product_id, func.sum(Sale.quantity))
                     .filter(Sale.timestamp > after, Sale.timestamp <= upto,
                             Sale.product_id.in_(ids))
                     .group_by(Sale.product_id)):
        net[pid] -= int(qty or 0)
    # take the online-order sales back out of that total
    for pid, qty in (db.session.query(Sale.product_id, func.sum(Sale.quantity))
                     .join(Receipt, Receipt.id == Sale.receipt_id)
                     .filter(Receipt.receipt_number.like("WEB-%"),
                             Sale.timestamp > after, Sale.timestamp <= upto, Sale.product_id.in_(ids))
                     .group_by(Sale.product_id)):
        net[pid] += int(qty or 0)
    # paid online orders: stock was taken when the order was placed (UTC -> Zimbabwe time)
    rows = (db.session.query(OrderItem.product_id, OrderItem.quantity, Order.created_at)
            .join(Order, Order.id == OrderItem.order_id)
            .filter(Order.receipt_id.isnot(None), OrderItem.product_id.in_(ids),
                    Order.created_at > after - ZIM_OFFSET, Order.created_at <= upto - ZIM_OFFSET))
    for pid, qty, _created in rows:
        net[pid] -= int(qty or 0)

    for pid, qty in (db.session.query(SaleReversal.product_id, func.sum(SaleReversal.quantity))
                     .filter(SaleReversal.timestamp > after, SaleReversal.timestamp <= upto,
                             SaleReversal.product_id.in_(ids)).group_by(SaleReversal.product_id)):
        net[pid] += int(qty or 0)

    # approved stock requests (older rows never saved the approval time, so use the request time)
    when = func.coalesce(StockRequest.approved_at, StockRequest.timestamp)
    for pid, action, qty in (db.session.query(StockRequest.product_id, StockRequest.action,
                                              func.sum(StockRequest.quantity))
                             .filter(StockRequest.status == "approved", when > after, when <= upto,
                                     StockRequest.product_id.in_(ids))
                             .group_by(StockRequest.product_id, StockRequest.action)):
        net[pid] += int(qty or 0) * (-1 if action == "deduct" else 1)

    # defects: removed when approved, put back when returned
    for pid, qty in (db.session.query(DefectRequests.product_id, func.sum(DefectRequests.quantity))
                     .filter(DefectRequests.approved_at > after, DefectRequests.approved_at <= upto,
                             DefectRequests.product_id.in_(ids)).group_by(DefectRequests.product_id)):
        net[pid] -= int(qty or 0)
    for pid, qty in (db.session.query(DefectRequests.product_id, func.sum(DefectRequests.quantity))
                     .filter(DefectRequests.returned_at > after, DefectRequests.returned_at <= upto,
                             DefectRequests.product_id.in_(ids)).group_by(DefectRequests.product_id)):
        net[pid] += int(qty or 0)
    return net


def stock_levels(day, products):
    """
    Quantity of each product at the END of `day`.
    Returns ({product_id: qty or None}, exact: bool). None = the product was not in the system yet.
    `exact` is False when the date is before the ledger started (estimate).
    """
    end = day_range(day)[1]
    start = ledger_start()
    ids = [p.id for p in products]
    levels = {}

    if start is not None and end >= start:
        last_ids = (db.session.query(func.max(StockMovement.id))
                    .filter(StockMovement.timestamp <= end, StockMovement.product_id.in_(ids))
                    .group_by(StockMovement.product_id))
        got = {m.product_id: m.qty_after
               for m in StockMovement.query.filter(StockMovement.id.in_(last_ids.subquery())).all()}
        has_any = {pid for (pid,) in db.session.query(StockMovement.product_id)
                   .filter(StockMovement.product_id.in_(ids)).distinct()}
        for p in products:
            if p.id in got:
                levels[p.id] = got[p.id]
            elif p.id in has_any:
                levels[p.id] = None                      # first ledger row is after this day
            else:
                levels[p.id] = int(p.quantity or 0)      # never logged: best guess is today's number
        return levels, True

    # before the ledger: start from the baseline snapshot and undo what we can find
    base = {}
    if start is not None:
        for m in StockMovement.query.filter_by(source="baseline").filter(StockMovement.product_id.in_(ids)):
            base[m.product_id] = m.qty_after
    anchor = start or zim_now()
    net = _legacy_net(ids, end, anchor)
    for p in products:
        added = (p.date_added + ZIM_OFFSET) if p.date_added else None
        if added and added > end:
            levels[p.id] = None
            continue
        current = base.get(p.id, int(p.quantity or 0))
        levels[p.id] = max(current - net.get(p.id, 0), 0)
    return levels, False


def day_movements(day, product_id=None):
    """Ledger rows recorded on `day` (only available from the day the ledger started)."""
    s, e = day_range(day)
    q = StockMovement.query.filter(StockMovement.timestamp.between(s, e), StockMovement.source != "baseline")
    if product_id:
        q = q.filter(StockMovement.product_id == product_id)
    return q.order_by(StockMovement.id.asc()).all()
