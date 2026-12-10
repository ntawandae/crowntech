# -*- coding: utf-8 -*-
"""Commission claims: the cashier side (/claims/mine) and the admin review queue (/claims/review)."""
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import db
from ..models import ClaimProof, CommissionClaim, Receipt
from ..security import protect_blueprint
from ..services import claims as svc
from ..utils.timeutil import zim_now

claims_bp = Blueprint("claims", __name__, url_prefix="/claims")
protect_blueprint(claims_bp)

STATUS_LABELS = {"needs_proof": ("Needs proof", "badge-warn"), "pending": ("With admin", "badge-info"),
                 "approved": ("Approved", "badge-ok"), "rejected": ("Rejected", "badge-bad")}


def _role_required(role):
    def deco(f):
        @wraps(f)
        @login_required
        def inner(*args, **kwargs):
            if current_user.role != role:
                abort(403)
            return f(*args, **kwargs)
        return inner
    return deco


cashier_only = _role_required("cashier")
admin_only = _role_required("admin")


def _own_claim(claim_id):
    claim = db.session.get(CommissionClaim, claim_id) or abort(404)
    if claim.employee_id != current_user.id:
        abort(403)
    return claim


# ------------------------------------------------------------------ cashier side
@claims_bp.route("/mine")
@cashier_only
def mine():
    claims = (CommissionClaim.query.filter_by(employee_id=current_user.id)
              .order_by(CommissionClaim.created_at.desc()).limit(100).all())
    since = zim_now() - timedelta(days=svc.window_days())
    claimable = (Receipt.query.outerjoin(CommissionClaim, CommissionClaim.receipt_id == Receipt.id)
                 .filter(Receipt.cashier_id == current_user.id, Receipt.receipt_number.like("SALE-%"),
                         Receipt.timestamp >= since, CommissionClaim.id.is_(None))
                 .order_by(Receipt.timestamp.desc()).all())
    claimable = [r for r in claimable if svc.claim_base(r) > 0]
    month_start = zim_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    totals = {"approved": 0, "pending": 0}
    for c in claims:
        if c.receipt.timestamp >= month_start:
            if c.status == "approved":
                totals["approved"] += svc.claim_amount(c)
            elif c.status in svc.OPEN_STATUSES:
                totals["pending"] += svc.claim_amount(c)
    return render_template("claims_mine.html", claims=claims, claimable=claimable, totals=totals,
                           rate=svc.commission_rate(), window=svc.window_days(), amount=svc.claim_amount,
                           labels=STATUS_LABELS, max_files=svc.MAX_PROOFS)


@claims_bp.route("/start/<int:receipt_id>", methods=["POST"])
@cashier_only
def start(receipt_id):
    receipt = db.session.get(Receipt, receipt_id) or abort(404)
    try:
        svc.create_claim(receipt, current_user, phone=request.form.get("customer_phone"),
                         note=request.form.get("note"))
        flash("Claim started. Now add the WhatsApp proof.", "success")
    except svc.ClaimError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("claims.mine"))


@claims_bp.route("/<int:claim_id>/proof", methods=["POST"])
@cashier_only
def add_proof(claim_id):
    claim = _own_claim(claim_id)
    try:
        if claim.status in svc.OPEN_STATUSES:
            phone = (request.form.get("customer_phone") or "").strip()
            if phone:
                if not svc.valid_phone(phone):
                    raise svc.ClaimError("That phone number looks too short.")
                claim.customer_phone = phone[:30]
            if "note" in request.form:
                claim.note = request.form["note"].strip()[:300] or None
        count = svc.save_proofs(claim, request.files.getlist("proof"))
        flash(f"{count} file(s) added. The admin will review your claim.", "success")
    except svc.ClaimError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("claims.mine"))


@claims_bp.route("/<int:claim_id>/withdraw", methods=["POST"])
@cashier_only
def withdraw(claim_id):
    claim = _own_claim(claim_id)
    try:
        svc.delete_claim(claim)
        flash("Claim withdrawn.", "success")
    except svc.ClaimError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("claims.mine"))


# ------------------------------------------------------------------ admin side
@claims_bp.route("/review")
@admin_only
def review():
    status = request.args.get("status", "pending")
    query = CommissionClaim.query
    if status != "all":
        query = query.filter_by(status=status)
    rows = query.order_by(CommissionClaim.created_at.desc()).limit(100).all()
    items = [{"claim": c, "amount": svc.claim_amount(c), "base": svc.claim_base(c.receipt),
              "flags": svc.review_flags(c) if c.status in svc.OPEN_STATUSES else []} for c in rows]
    counts = {s: CommissionClaim.query.filter_by(status=s).count() for s in STATUS_LABELS}
    return render_template("admin_claims.html", items=items, status=status, counts=counts, labels=STATUS_LABELS,
                           rate=svc.commission_rate(), window=svc.window_days())


@claims_bp.route("/<int:claim_id>/decide", methods=["POST"])
@admin_only
def decide(claim_id):
    claim = db.session.get(CommissionClaim, claim_id) or abort(404)
    chat = None
    if request.form.get("chat_started"):
        try:
            chat = datetime.strptime(request.form["chat_started"], "%Y-%m-%d").date()
        except ValueError:
            flash("That date wasn't understood.", "danger")
            return redirect(request.referrer or url_for("claims.review"))
    try:
        svc.decide(claim, current_user, request.form.get("action"), chat, request.form.get("admin_note"))
        flash("Claim updated.", "success")
    except svc.ClaimError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("claims.review", status=request.form.get("back_status", "pending")))


@claims_bp.route("/settings", methods=["POST"])
@admin_only
def settings():
    try:
        rate = float(request.form.get("commission_rate", ""))
        days = int(request.form.get("claim_window_days", ""))
        if not 0 <= rate <= 50 or not 1 <= days <= 31:
            raise ValueError
    except ValueError:
        flash("Commission must be 0-50% and the claim window 1-31 days.", "danger")
        return redirect(url_for("claims.review"))
    svc.set_setting("commission_rate", f"{rate:g}", current_user.id)
    svc.set_setting("claim_window_days", str(days), current_user.id)
    flash("Settings saved.", "success")
    return redirect(url_for("claims.review"))


@claims_bp.route("/proof/<int:proof_id>")
@login_required
def proof_file(proof_id):
    proof = db.session.get(ClaimProof, proof_id) or abort(404)
    if current_user.role != "admin" and proof.claim.employee_id != current_user.id:
        abort(403)
    resp = svc.proof_response(proof)
    if resp is None:
        abort(404)
    return resp
