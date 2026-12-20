# -*- coding: utf-8 -*-
"""Staff performance and payroll: employee 'My work' page and the admin tools (review, attendance, scorecard, payroll)."""
import json
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .. import db
from ..models import (ActivityEntry, AttendanceRecord, Holiday, PayProfile, PayrollAdjustment, PayrollLine,
                      PayrollRun, User, WeeklyReport)
from ..permissions import can, requires
from ..security import protect_blueprint
from ..services import hr
from ..utils.receipts import render_pdf
from ..utils.timeutil import zim_now, zim_today

hr_bp = Blueprint("hr", __name__, url_prefix="/hr")
protect_blueprint(hr_bp)


cashier_only = requires("hr.self")        # an employee's own pages: clock in, work log, payslips
admin_only = requires("payroll.manage")   # attendance, KPIs, payroll runs, pay settings


def _back(default="hr.admin_home", **kw):
    return redirect(request.form.get("next") or request.referrer or url_for(default, **kw))


def _month():
    return hr.parse_month(request.values.get("month") or hr.month_key(zim_today()))[0]


def _date(text, default=None):
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return default


def _shift(month, delta):
    _, first, _ = hr.parse_month(month)
    d = (first.replace(day=15) + timedelta(days=31 * delta)).replace(day=1)
    return hr.month_key(d)


# ------------------------------------------------------------------ employee: My work
@hr_bp.route("/me")
@cashier_only
def me():
    month = _month()
    _, first, last = hr.parse_month(month)
    today = zim_today()
    rec = AttendanceRecord.query.filter_by(user_id=current_user.id, day=today).first()
    entries = (ActivityEntry.query.filter(ActivityEntry.user_id == current_user.id, ActivityEntry.day.between(first, last))
               .order_by(ActivityEntry.day.desc(), ActivityEntry.id.desc()).all())
    reports = (WeeklyReport.query.filter_by(user_id=current_user.id).order_by(WeeklyReport.week_start.desc()).limit(8).all())
    slips = (PayrollLine.query.join(PayrollRun).filter(PayrollLine.user_id == current_user.id)
             .order_by(PayrollRun.month.desc()).limit(12).all())
    return render_template("hr_me.html", month=month, label=hr.month_label(month), prev=_shift(month, -1),
                           nxt=_shift(month, 1), today=today, rec=rec, entries=entries, reports=reports,
                           this_week=hr.week_start(today), kpi=hr.kpi(current_user.id, month), kinds=hr.KINDS,
                           slips=slips, can_clock=today.weekday() < 6)


@hr_bp.route("/clock", methods=["POST"])
@cashier_only
def clock():
    from ..services import cashup
    try:
        if request.form.get("action") == "in":
            hr.clock_in(current_user)
            flash("Clocked in.", "success")
        else:
            raw = request.form.get("handover")
            row = None
            if raw is not None and raw.strip() != "":
                try:
                    float(raw.replace(",", ""))          # check before clocking out, so a typo doesn't half-save
                except ValueError:
                    raise hr.HRError("Enter the cash handover as a number, or leave it empty.")
            hr.clock_out(current_user)
            try:
                row = cashup.hand_over(current_user, raw)
            except cashup.CashUpError as exc:
                raise hr.HRError(str(exc))
            flash("Clocked out. Handover of $%.2f recorded, waiting for finance to confirm." % row.handed_over
                  if row else "Clocked out.", "success")
    except hr.HRError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("hr.me"))


@hr_bp.route("/activity", methods=["POST"])
@cashier_only
def add_activity():
    try:
        hr.add_activity(current_user, request.form.get("kind"), _date(request.form.get("day"), zim_today()),
                        request.form.get("title"), request.form.get("link"), request.form.get("note"),
                        request.files.get("proof"))
        flash("Logged. The admin will review it.", "success")
    except hr.HRError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("hr.me"))


@hr_bp.route("/activity/<int:entry_id>/delete", methods=["POST"])
@cashier_only
def delete_activity(entry_id):
    entry = db.session.get(ActivityEntry, entry_id) or abort(404)
    if entry.user_id != current_user.id:
        abort(403)
    try:
        hr.delete_activity(entry)
        flash("Removed.", "success")
    except hr.HRError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("hr.me"))


@hr_bp.route("/report", methods=["POST"])
@cashier_only
def report():
    try:
        hr.submit_report(current_user, _date(request.form.get("week"), zim_today()), request.form.get("content_done"),
                         request.form.get("enquiries"), request.form.get("leads"), request.form.get("sales_notes"))
        flash("Weekly report submitted.", "success")
    except hr.HRError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("hr.me"))


@hr_bp.route("/activity/<int:entry_id>/proof")
@login_required
def activity_proof(entry_id):
    entry = db.session.get(ActivityEntry, entry_id) or abort(404)
    if not can(current_user, "payroll.manage") and entry.user_id != current_user.id:
        abort(403)
    return hr.activity_proof_response(entry) or abort(404)


@hr_bp.route("/payslip/<int:line_id>")
@login_required
def payslip(line_id):
    line = db.session.get(PayrollLine, line_id) or abort(404)
    if not can(current_user, "payroll.manage") and line.user_id != current_user.id:
        abort(403)
    from ..utils.pdf_docs import company
    pdf = render_pdf("payslip_pdf.html", co=company(), line=line, d=json.loads(line.details or "{}"),
                     label=hr.month_label(line.run.month))
    if pdf is None:
        flash("The payslip PDF could not be created.", "danger")
        return redirect(request.referrer or url_for("hr.me"))
    return send_file(pdf, mimetype="application/pdf", download_name=f"payslip_{line.run.month}_{line.user_id}.pdf")


# ------------------------------------------------------------------ admin
@hr_bp.route("/")
@admin_only
def admin_home():
    return redirect(url_for("hr.review"))


@hr_bp.route("/review")
@admin_only
def review():
    status = request.args.get("status", "pending")
    q = ActivityEntry.query
    if status != "all":
        q = q.filter_by(status=status)
    entries = q.order_by(ActivityEntry.created_at.desc()).limit(150).all()
    counts = {s: ActivityEntry.query.filter_by(status=s).count() for s in ("pending", "approved", "rejected")}
    return render_template("hr_review.html", entries=entries, status=status, counts=counts, kinds=hr.KINDS)


@hr_bp.route("/activity/<int:entry_id>/review", methods=["POST"])
@admin_only
def review_entry(entry_id):
    entry = db.session.get(ActivityEntry, entry_id) or abort(404)
    try:
        hr.review_activity(entry, current_user, request.form.get("action"), request.form.get("admin_note"))
    except hr.HRError as exc:
        flash(str(exc), "danger")
    return _back("hr.review")


@hr_bp.route("/attendance")
@admin_only
def attendance():
    month = _month()
    profs = hr.employees()
    uid = request.args.get("user", type=int) or (profs[0].user_id if profs else None)
    if not uid:
        return render_template("hr_attendance.html", profs=[], summary=None, month=month)
    s = hr.attendance_summary(uid, month)
    return render_template("hr_attendance.html", profs=profs, uid=uid, month=month, label=hr.month_label(month),
                           prev=_shift(month, -1), nxt=_shift(month, 1), summary=s, statuses=hr.ATT_STATUSES,
                           today=zim_today())


@hr_bp.route("/attendance/set", methods=["POST"])
@admin_only
def attendance_set():
    day = _date(request.form.get("day"))
    try:
        if not day or day > zim_today():
            raise hr.HRError("Pick a day that is not in the future.")
        hr.set_attendance(int(request.form["user_id"]), day, request.form.get("status"), request.form.get("note"))
    except (hr.HRError, KeyError, ValueError) as exc:
        flash(str(exc) if isinstance(exc, hr.HRError) else "Something was missing.", "danger")
    return _back("hr.attendance")


@hr_bp.route("/attendance/fill", methods=["POST"])
@admin_only
def attendance_fill():
    n = hr.fill_present(int(request.form["user_id"]), request.form["month"])
    flash(f"{n} unrecorded day(s) marked present.", "success")
    return _back("hr.attendance")


@hr_bp.route("/scorecard")
@admin_only
def scorecard():
    month = _month()
    profs = hr.employees(kpi_only=True)
    uid = request.args.get("user", type=int) or (profs[0].user_id if profs else None)
    if not uid:
        return render_template("hr_scorecard.html", profs=[], k=None, month=month)
    k = hr.kpi(uid, month)
    from ..models import ManagerScore
    notes = {s.key: s.note or "" for s in ManagerScore.query.filter_by(user_id=uid, month=month)}
    return render_template("hr_scorecard.html", profs=profs, uid=uid, month=month, label=hr.month_label(month),
                           prev=_shift(month, -1), nxt=_shift(month, 1), k=k, notes=notes,
                           closed=bool(PayrollRun.query.filter_by(month=month).first()))


@hr_bp.route("/scorecard", methods=["POST"])
@admin_only
def scorecard_save():
    month, uid = request.form["month"], int(request.form["user_id"])
    if PayrollRun.query.filter_by(month=month).first():
        flash("This month is closed. Reopen the payroll to change scores.", "danger")
    else:
        try:
            hr.save_scores(uid, month, request.form, request.form.get("target"))
            flash("Scores saved.", "success")
        except hr.HRError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
    return redirect(url_for("hr.scorecard", month=month, user=uid))


@hr_bp.route("/payroll")
@admin_only
def payroll_list():
    runs = {r.month: r for r in PayrollRun.query.all()}
    months, d = [], zim_today().replace(day=1)
    for _ in range(12):
        months.append(hr.month_key(d))
        d = (d - timedelta(days=1)).replace(day=1)
    return render_template("hr_payroll_list.html", months=months, runs=runs, label=hr.month_label)


@hr_bp.route("/payroll/<month>")
@admin_only
def payroll_month(month):
    month = hr.parse_month(month)[0]
    run = PayrollRun.query.filter_by(month=month).first()
    rows = None if run else hr.draft(month)
    adjustments = PayrollAdjustment.query.filter_by(month=month).all()
    names = {u.id: (u.full_name or u.username) for u in User.query.filter(User.role.in_(hr.PAID_ROLES))}
    return render_template("hr_payroll_month.html", month=month, label=hr.month_label(month), run=run, rows=rows,
                           adjustments=adjustments, names=names, profs=hr.employees(), details=json.loads)


@hr_bp.route("/payroll/<month>/finalize", methods=["POST"])
@admin_only
def payroll_finalize(month):
    try:
        hr.finalize(month, current_user, force=bool(request.form.get("force")))
        flash("Month closed. Payslips are ready.", "success")
    except hr.HRError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("hr.payroll_month", month=month))


@hr_bp.route("/payroll/<month>/reopen", methods=["POST"])
@admin_only
def payroll_reopen(month):
    run = PayrollRun.query.filter_by(month=month).first_or_404()
    try:
        hr.reopen(run)
        flash("Month reopened. Figures are live again.", "success")
    except hr.HRError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("hr.payroll_month", month=month))


@hr_bp.route("/payroll/<month>/paid", methods=["POST"])
@admin_only
def payroll_paid(month):
    hr.mark_paid(PayrollRun.query.filter_by(month=month).first_or_404(), current_user)
    flash("Marked as paid. The total was added to expenses as Payroll, so don't record the salaries again as an expense.", "success")
    return redirect(url_for("hr.payroll_month", month=month))


@hr_bp.route("/payroll/<month>/adjust", methods=["POST"])
@admin_only
def payroll_adjust(month):
    try:
        hr.add_adjustment(int(request.form["user_id"]), month, request.form.get("label"), request.form.get("amount"),
                          current_user)
    except (hr.HRError, KeyError, ValueError) as exc:
        flash(str(exc) if isinstance(exc, hr.HRError) else "Choose an employee.", "danger")
    return redirect(url_for("hr.payroll_month", month=month))


@hr_bp.route("/payroll/adjust/<int:adj_id>/delete", methods=["POST"])
@admin_only
def payroll_adjust_delete(adj_id):
    adj = db.session.get(PayrollAdjustment, adj_id) or abort(404)
    if PayrollRun.query.filter_by(month=adj.month).first():
        flash("This month is closed.", "danger")
    else:
        db.session.delete(adj)
        db.session.commit()
    return redirect(url_for("hr.payroll_month", month=adj.month))


@hr_bp.route("/settings")
@admin_only
def settings():
    hols = Holiday.query.filter(Holiday.day >= zim_today().replace(month=1, day=1)).order_by(Holiday.day).all()
    return render_template("hr_settings.html", s=hr.setting, profs=hr.employees(active_only=False), holidays=hols,
                           keys=hr.HR_DEFAULTS)


@hr_bp.route("/settings", methods=["POST"])
@admin_only
def settings_save():
    try:
        for key in hr.HR_DEFAULTS:
            if key == "default_basic" or key not in request.form:
                continue
            val = request.form[key].strip()
            if key.startswith("open_"):
                datetime.strptime(val, "%H:%M")
            else:
                if float(val) < 0:
                    raise ValueError
            hr.save_setting(key, val, current_user.id)
        flash("Settings saved.", "success")
    except ValueError:
        db.session.rollback()
        flash("Check the numbers and times (HH:MM).", "danger")
    return redirect(url_for("hr.settings"))


@hr_bp.route("/settings/employee", methods=["POST"])
@admin_only
def settings_employee():
    prof = db.session.get(PayProfile, int(request.form["user_id"])) or abort(404)
    try:
        salary = float(request.form.get("basic_salary", ""))
        if salary < 0:
            raise ValueError
        prof.basic_salary = salary
    except ValueError:
        flash("Enter the basic salary as a number.", "danger")
        return redirect(url_for("hr.settings"))
    prof.start_date = _date(request.form.get("start_date"))
    prof.active = bool(request.form.get("active"))
    db.session.commit()
    flash("Employee pay details saved.", "success")
    return redirect(url_for("hr.settings"))


@hr_bp.route("/settings/holiday", methods=["POST"])
@admin_only
def holiday_add():
    day = _date(request.form.get("day"))
    if not day:
        flash("Pick a date.", "danger")
    elif not Holiday.query.filter_by(day=day).first():
        db.session.add(Holiday(day=day, name=(request.form.get("name") or "").strip()[:80]))
        db.session.commit()
    return redirect(url_for("hr.settings"))


@hr_bp.route("/settings/holiday/<int:hid>/delete", methods=["POST"])
@admin_only
def holiday_delete(hid):
    h = db.session.get(Holiday, hid) or abort(404)
    db.session.delete(h)
    db.session.commit()
    return redirect(url_for("hr.settings"))
