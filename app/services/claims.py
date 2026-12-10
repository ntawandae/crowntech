"""
Commission claims (contract section 7): the employee claims a till sale as "my own customer" and attaches
proof (WhatsApp chat export or screenshots); an admin checks it and approves or rejects.

* The amount is never stored: it is worked out from the receipt's current sale lines, so it is always
  after discounts, never includes delivery, and drops to nothing if the sale is reversed.
  (The payroll run will freeze the figure when a month is closed.)
* Proof files go to the same private bucket as contracts, or to instance/claim_proofs without Supabase.
"""
import mimetypes
import os
import secrets
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app, redirect, send_file

from .. import db
from ..models import ClaimProof, CommissionClaim, Order, PayrollSetting, Quotation, Receipt
from ..utils.timeutil import ZIM_OFFSET, zim_now
from . import storage as cloud
from .pos import D

DEFAULTS = {"commission_rate": "5", "claim_window_days": "7"}
PROOF_EXTENSIONS = {".txt", ".zip", ".jpg", ".jpeg", ".png", ".webp", ".pdf"}
MAX_PROOFS = 8
MAX_PROOF_BYTES = 10 * 1024 * 1024
OPEN_STATUSES = ("needs_proof", "pending")


class ClaimError(Exception):
    """Something the employee or admin can fix (message is safe to show)."""


# ---------------------------------------------------------------- settings
def get_setting(key):
    row = db.session.get(PayrollSetting, key)
    return row.value if row else DEFAULTS[key]


def set_setting(key, value, user_id=None):
    row = db.session.get(PayrollSetting, key)
    if row:
        row.value, row.updated_by = str(value), user_id
    else:
        db.session.add(PayrollSetting(key=key, value=str(value), updated_by=user_id))
    db.session.commit()


def commission_rate():
    try:
        return Decimal(get_setting("commission_rate"))
    except Exception:
        return Decimal(DEFAULTS["commission_rate"])


def window_days():
    try:
        return max(1, int(get_setting("claim_window_days")))
    except (TypeError, ValueError):
        return int(DEFAULTS["claim_window_days"])


# ---------------------------------------------------------------- phones and money
def norm_phone(value):
    """Digits only, last 9 kept, so 077 123 4567 and +263 77 123 4567 compare equal."""
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    return digits[-9:]


def valid_phone(value):
    return len(norm_phone(value)) >= 9


def claim_base(receipt):
    """What commission is worked out on: the sale lines after discount; delivery is not in them."""
    return sum((D(s.total_price) for s in receipt.sales), Decimal("0.00"))


def claim_amount(claim):
    return (claim_base(claim.receipt) * commission_rate() / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)


# ---------------------------------------------------------------- checks shown to the admin
def review_flags(claim):
    """[(level, text)] where level is 'bad' or 'warn'. These help the admin decide; they never decide."""
    r = claim.receipt
    mine = norm_phone(claim.customer_phone)
    flags = []
    if claim_base(r) <= 0:
        flags.append(("bad", "This sale has been reversed, so there is nothing to earn commission on."))
    if not valid_phone(claim.customer_phone):
        flags.append(("bad", "No valid customer phone number on the claim."))
    if r.customer_phone and mine and norm_phone(r.customer_phone) != mine:
        flags.append(("warn", f"Claim phone does not match the receipt's phone ({r.customer_phone})."))
    if not mine:
        return flags

    earlier = (db.session.query(Receipt.receipt_number, Receipt.customer_phone, Receipt.cashier_id, Receipt.timestamp)
               .filter(Receipt.id != r.id, Receipt.timestamp < r.timestamp,
                       Receipt.customer_phone.isnot(None), Receipt.customer_phone != "").all())
    hits = [e for e in earlier if norm_phone(e.customer_phone) == mine]
    if hits:
        first = min(h.timestamp for h in hits)
        others = {h.cashier_id for h in hits if h.cashier_id != claim.employee_id}
        text = f"Repeat customer: {len(hits)} earlier purchase(s), first on {first:%d %b %Y}."
        if others:
            text += " Some were served by someone else."
        flags.append(("warn", text))

    orders = (db.session.query(Order.created_at, Order.customer_phone)
              .filter(Order.customer_phone.isnot(None)).all())
    web = [o for o in orders if norm_phone(o.customer_phone) == mine and o.created_at + ZIM_OFFSET <= r.timestamp]
    if web:
        flags.append(("warn", f"This phone already placed {len(web)} online order(s) before this sale."))

    quotes = (Quotation.query.filter(Quotation.customer_phone.isnot(None), Quotation.created_at <= r.timestamp,
                                     Quotation.created_by_id != claim.employee_id).all())
    other_q = [q for q in quotes if norm_phone(q.customer_phone) == mine]
    if other_q:
        who = ", ".join(sorted({(q.created_by.full_name or q.created_by.username) for q in other_q if q.created_by}))
        flags.append(("warn", f"A quotation for this phone was made by someone else ({who})."))

    rival = [c for c in CommissionClaim.query.filter(CommissionClaim.id != claim.id).all()
             if norm_phone(c.customer_phone) == mine and c.employee_id != claim.employee_id]
    if rival:
        names = ", ".join(sorted({(c.employee.full_name or c.employee.username) for c in rival}))
        flags.append(("warn", f"Another employee has also claimed this phone ({names})."))
    return flags


# ---------------------------------------------------------------- creating and changing claims
def create_claim(receipt, user, phone=None, note=None):
    if receipt.cashier_id != user.id:
        raise ClaimError("You can only claim your own sales.")
    if not (receipt.receipt_number or "").startswith("SALE-"):
        raise ClaimError("Only till sales can be claimed.")
    if claim_base(receipt) <= 0:
        raise ClaimError("That sale has no value left to claim on.")
    if CommissionClaim.query.filter_by(receipt_id=receipt.id).first():
        raise ClaimError("That sale already has a claim.")
    if zim_now() - receipt.timestamp > timedelta(days=window_days()):
        raise ClaimError(f"Claims must be started within {window_days()} days of the sale.")
    phone = (phone or receipt.customer_phone or "").strip()
    if not valid_phone(phone):
        raise ClaimError("Enter the customer's phone number.")
    claim = CommissionClaim(receipt_id=receipt.id, employee_id=user.id, customer_phone=phone[:30],
                            note=(note or "").strip()[:300] or None)
    db.session.add(claim)
    db.session.commit()
    return claim


def _local_dir():
    return os.path.join(current_app.instance_path, "claim_proofs")


def _key(stored_name):
    return f"claims/{os.path.basename(stored_name)}"


def save_proofs(claim, files):
    """Store uploaded files. Returns how many were saved. A first upload moves the claim to 'pending'."""
    files = [f for f in files if f and f.filename]
    if not files:
        raise ClaimError("Choose at least one file.")
    if claim.status not in OPEN_STATUSES:
        raise ClaimError("This claim has already been decided.")
    if len(claim.proofs) + len(files) > MAX_PROOFS:
        raise ClaimError(f"A claim can have at most {MAX_PROOFS} files.")
    prepared = []
    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in PROOF_EXTENSIONS:
            raise ClaimError("Proof must be a WhatsApp export (.txt or .zip), an image or a PDF.")
        data = f.read()
        if not data:
            raise ClaimError(f"{f.filename} is empty.")
        if len(data) > MAX_PROOF_BYTES:
            raise ClaimError(f"{f.filename} is too big (10 MB limit).")
        prepared.append((f.filename, f"{claim.id}_{secrets.token_hex(6)}{ext}", data))

    stored = []
    try:
        for original, name, data in prepared:
            if cloud.enabled():
                cloud.ensure_buckets()
                cloud.upload(cloud.bucket_docs(), _key(name), data,
                             mimetypes.guess_type(name)[0] or "application/octet-stream", cache_seconds=0)
            else:
                os.makedirs(_local_dir(), exist_ok=True)
                with open(os.path.join(_local_dir(), name), "wb") as fh:
                    fh.write(data)
            stored.append(name)
            db.session.add(ClaimProof(claim_id=claim.id, stored_name=name, original_name=original[:200]))
    except cloud.StorageError as exc:
        current_app.logger.error("Claim proof upload failed: %s", exc)
        _remove_files(stored)
        db.session.rollback()
        raise ClaimError("We couldn't save the file just now. Please try again in a moment.")
    if claim.status == "needs_proof":
        claim.status, claim.submitted_at = "pending", zim_now()
    db.session.commit()
    return len(prepared)


def _remove_files(names):
    for name in names:
        path = os.path.join(_local_dir(), os.path.basename(name))
        if os.path.isfile(path):
            os.remove(path)
    if cloud.enabled() and names:
        try:
            cloud.delete(cloud.bucket_docs(), [_key(n) for n in names])
        except cloud.StorageError as exc:
            current_app.logger.warning("Could not remove claim proof from cloud storage: %s", exc)


def delete_claim(claim):
    if claim.status == "approved":
        raise ClaimError("An approved claim can't be withdrawn.")
    names = [p.stored_name for p in claim.proofs]
    db.session.delete(claim)
    db.session.commit()
    _remove_files(names)


def proof_response(proof):
    path = os.path.join(_local_dir(), os.path.basename(proof.stored_name))
    if os.path.isfile(path):
        return send_file(path, as_attachment=False, download_name=proof.original_name or proof.stored_name)
    if cloud.enabled():
        try:
            return redirect(cloud.signed_url(cloud.bucket_docs(), _key(proof.stored_name), expires=60))
        except cloud.StorageError as exc:
            current_app.logger.error("Could not open claim proof: %s", exc)
    return None


def decide(claim, admin, action, chat_started=None, admin_note=None):
    admin_note = (admin_note or "").strip()[:300] or None
    if action == "approve":
        if not claim.proofs:
            raise ClaimError("There is no proof attached to this claim.")
        if claim_base(claim.receipt) <= 0:
            raise ClaimError("This sale has been reversed, so it can't be approved.")
        if not chat_started:
            raise ClaimError("Enter the date of the first message in the chat.")
        if chat_started > claim.receipt.timestamp.date():
            raise ClaimError("The chat started after the sale, so the customer wasn't sourced before it.")
        claim.status, claim.chat_started = "approved", chat_started
    elif action == "reject":
        if not admin_note:
            raise ClaimError("Give a reason when rejecting, so the employee knows why.")
        claim.status, claim.chat_started = "rejected", None
    elif action == "reopen":
        claim.status = "pending" if claim.proofs else "needs_proof"
        claim.chat_started = None
    else:
        raise ClaimError("Unknown action.")
    claim.admin_note = admin_note
    claim.reviewed_by, claim.reviewed_at = (admin.id, zim_now()) if action != "reopen" else (None, None)
    db.session.commit()
