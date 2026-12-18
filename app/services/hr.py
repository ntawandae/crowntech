"""
Staff performance and payroll, following the Crown Tech Hub Employment & Performance Agreement.

KPI points (100): 45 are worked out by the system (sales target, posts, Reels, flyers, ideas, punctuality,
weekly reports) and 55 are scored by the admin per line. Pay = basic - absence deductions + KPI bonus
+ approved commission +/- adjustments. A finalised month is frozen into PayrollRun/PayrollLine rows.
"""
import calendar
import json
import mimetypes
import os
import secrets
from datetime import date, datetime, time, timedelta

from flask import current_app, redirect, send_file
from sqlalchemy import func

from .. import db
from ..models import (ActivityEntry, AttendanceRecord, CommissionClaim, Expense, Holiday, ManagerScore, MonthlyTarget,
                      PayProfile, PayrollAdjustment, PayrollClaimLink, PayrollLine, PayrollRun, PayrollSetting,
                      Sale, User, WeeklyReport)
from ..utils.timeutil import zim_now, zim_today
from . import claims as claims_svc
from . import storage as cloud


class HRError(Exception):
    """Something the employee or admin can fix (message is safe to show)."""


# ---------------------------------------------------------------- settings
HR_DEFAULTS = {
    "posts_per_week": "5", "reels_per_week": "3", "flyers_per_month": "4", "ideas_per_month": "2",
    "late_grace_minutes": "10", "open_weekday": "08:00", "open_saturday": "09:00",
    "tier1_min": "70", "tier1_bonus": "25", "tier2_min": "80", "tier2_bonus": "40",
    "tier3_min": "90", "tier3_bonus": "50", "default_basic": "150",
}


def setting(key):
    row = db.session.get(PayrollSetting, key)
    return row.value if row else HR_DEFAULTS[key]


def save_setting(key, value, user_id=None):
    claims_svc.set_setting(key, value, user_id)


def num(key):
    return float(setting(key))


# ---------------------------------------------------------------- the KPI sheet from the contract
# (key, area, label, max points, source)  source: auto = worked out here, manager = scored by the admin
KPI_LINES = [
    ("sales_target", "A. Sales", "Achieve agreed monthly sales targets", 15, "auto"),
    ("conversion", "A. Sales", "Convert customer enquiries into sales", 10, "manager"),
    ("followup_leads", "A. Sales", "Follow up on open sales leads until closed", 5, "manager"),
    ("records", "A. Sales", "Maintain accurate sales and customer lead records", 5, "manager"),
    ("posts", "B. Social media & content", "At least 5 quality social media posts weekly", 5, "auto"),
    ("reels", "B. Social media & content", "At least 3 promotional videos/Reels weekly", 5, "auto"),
    ("flyers", "B. Social media & content", "Create product flyers and promotional graphics", 5, "auto"),
    ("social_activity", "B. Social media & content", "Maintain social media activity and respond to comments", 5, "manager"),
    ("engaging", "B. Social media & content", "Create engaging content that generates enquiries", 5, "manager"),
    ("prompt_response", "C. Customer service", "Respond promptly to customer enquiries", 5, "manager"),
    ("first_followup", "C. Customer service", "First follow-up on new enquiries within 24 hours", 5, "manager"),
    ("professional", "C. Customer service", "Maintain professional customer communication", 5, "manager"),
    ("ideas", "D. Marketing initiative", "Suggest at least 2 marketing ideas monthly", 5, "auto"),
    ("initiative", "D. Marketing initiative", "Take initiative in executing approved campaigns", 5, "manager"),
    ("punctuality", "E. Attendance & reliability", "Punctuality and attendance", 5, "auto"),
    ("dependable", "E. Attendance & reliability", "Complete assigned duties and be dependable", 5, "manager"),
    ("reporting", "F. Reporting", "Submit weekly reports on content, enquiries, leads and sales", 5, "auto"),
]
MANAGER_KEYS = [k[0] for k in KPI_LINES if k[4] == "manager"]
KINDS = {"post": "Social media post", "reel": "Promotional video / Reel", "flyer": "Flyer or graphic",
         "idea": "Marketing idea"}
ATT_STATUSES = {"present": "Present", "late": "Late", "offsite": "Off-site (delivery/field)", "leave": "On leave",
                "absent_notified": "Absent - notified", "absent_unnotified": "Absent - not notified"}


# ---------------------------------------------------------------- calendar helpers
def month_key(day):
    return f"{day.year}-{day.month:02d}"


def parse_month(text):
    try:
        y, m = text.split("-")
        first = date(int(y), int(m), 1)
        return month_key(first), first, date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])
    except (AttributeError, ValueError):
        t = zim_today()
        return parse_month(month_key(t))


def month_label(month):
    return parse_month(month)[1].strftime("%B %Y")


def holidays_in(first, last):
    return {h.day for h in Holiday.query.filter(Holiday.day.between(first, last)).all()}


def working_days(first, last):
    """Mon-Sat that are not public holidays (the shop trades Saturdays; Sunday is closed)."""
    off = holidays_in(first, last)
    return [first + timedelta(days=i) for i in range((last - first).days + 1)
            if (first + timedelta(days=i)).weekday() < 6 and (first + timedelta(days=i)) not in off]


def mondays(first, last):
    d = first + timedelta(days=(7 - first.weekday()) % 7)
    out = []
    while d <= last:
        out.append(d)
        d += timedelta(days=7)
    return out


def week_start(day):
    return day - timedelta(days=day.weekday())


def money(x):
    return round(float(x or 0) + 0.0, 2)


# ---------------------------------------------------------------- people
PAID_ROLES = ("cashier", "finance")   # who is on payroll
KPI_ROLES = ("cashier",)              # KPI scoring (sales target, posts, reels...) is for sales staff only


def ensure_profiles():
    """Every cashier and finance/HR staff member gets a pay profile the first time anyone looks."""
    have = {p.user_id for p in PayProfile.query.all()}
    added = False
    for u in User.query.filter(User.role.in_(PAID_ROLES)).all():
        if u.id not in have:
            db.session.add(PayProfile(user_id=u.id, basic_salary=num("default_basic")))
            added = True
    if added:
        db.session.commit()


def employees(active_only=True, kpi_only=False):
    ensure_profiles()
    roles = KPI_ROLES if kpi_only else PAID_ROLES
    q = PayProfile.query.join(User, User.id == PayProfile.user_id).filter(User.role.in_(roles))
    if active_only:
        q = q.filter(PayProfile.active.is_(True))
    return q.order_by(User.full_name).all()


# ---------------------------------------------------------------- attendance
def opening_time(day):
    raw = setting("open_saturday" if day.weekday() == 5 else "open_weekday")
    h, m = raw.split(":")
    return time(int(h), int(m))


def clock_in(user):
    now = zim_now()
    today = now.date()
    if today.weekday() == 6 or today in holidays_in(today, today):
        raise HRError("The shop is closed today, so there is nothing to clock in to.")
    rec = AttendanceRecord.query.filter_by(user_id=user.id, day=today).first()
    if rec and rec.clock_in:
        raise HRError("You have already clocked in today.")
    if rec and rec.status == "leave":
        raise HRError("You are marked on leave today. Ask the admin to change it.")
    late_after = datetime.combine(today, opening_time(today)) + timedelta(minutes=int(num("late_grace_minutes")))
    status = "late" if now > late_after else "present"
    if not rec:
        rec = AttendanceRecord(user_id=user.id, day=today)
        db.session.add(rec)
    rec.clock_in, rec.status = now, status
    db.session.commit()
    return rec


def clock_out(user):
    today = zim_today()
    rec = AttendanceRecord.query.filter_by(user_id=user.id, day=today).first()
    if not rec or not rec.clock_in:
        raise HRError("Clock in first.")
    if rec.clock_out:
        raise HRError("You have already clocked out today.")
    rec.clock_out = zim_now()
    db.session.commit()


def attendance_summary(user_id, month):
    _, first, last = parse_month(month)
    recs = {r.day: r for r in AttendanceRecord.query.filter(AttendanceRecord.user_id == user_id,
                                                            AttendanceRecord.day.between(first, last)).all()}
    prof = db.session.get(PayProfile, user_id)
    wd = [d for d in working_days(first, last) if not (prof and prof.start_date and d < prof.start_date)]
    today = zim_today()
    unrecorded = [d for d in wd if d not in recs and d < today]
    count = lambda s: sum(1 for r in recs.values() if r.status == s)
    return {"records": recs, "workdays": wd, "unrecorded": unrecorded, "late": count("late"),
            "notified": count("absent_notified"), "unnotified": count("absent_unnotified"),
            "leave": count("leave")}


def fill_present(user_id, month):
    s = attendance_summary(user_id, month)
    for d in s["unrecorded"]:
        db.session.add(AttendanceRecord(user_id=user_id, day=d, status="present"))
    db.session.commit()
    return len(s["unrecorded"])


def set_attendance(user_id, day, status, note=None):
    if status not in ATT_STATUSES:
        raise HRError("Unknown attendance status.")
    rec = AttendanceRecord.query.filter_by(user_id=user_id, day=day).first()
    if not rec:
        rec = AttendanceRecord(user_id=user_id, day=day)
        db.session.add(rec)
    rec.status, rec.note = status, (note or "").strip()[:200] or None
    db.session.commit()


# ---------------------------------------------------------------- activity log and weekly reports
def _local_dir():
    return os.path.join(current_app.instance_path, "activity_proofs")


def _key(name):
    return f"activity/{os.path.basename(name)}"


def add_activity(user, kind, day, title, link, note, file):
    if kind not in KINDS:
        raise HRError("Choose what you are logging.")
    title, link, note = (title or "").strip()[:150], (link or "").strip()[:300], (note or "").strip()[:600]
    if not title:
        raise HRError("Give it a short title.")
    if link and not link.lower().startswith(("http://", "https://")):
        raise HRError("The link must start with http:// or https://.")
    if day > zim_today() or day < zim_today() - timedelta(days=45):
        raise HRError("The date must be within the last 45 days and not in the future.")
    stored = orig = None
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".pdf", ".mp4"):
            raise HRError("Proof must be an image, PDF or MP4.")
        data = file.read()
        if not data or len(data) > 10 * 1024 * 1024:
            raise HRError("The file is empty or bigger than 10 MB.")
        stored, orig = f"{user.id}_{secrets.token_hex(6)}{ext}", file.filename[:200]
        try:
            if cloud.enabled():
                cloud.ensure_buckets()
                cloud.upload(cloud.bucket_docs(), _key(stored), data,
                             mimetypes.guess_type(stored)[0] or "application/octet-stream", cache_seconds=0)
            else:
                os.makedirs(_local_dir(), exist_ok=True)
                with open(os.path.join(_local_dir(), stored), "wb") as fh:
                    fh.write(data)
        except cloud.StorageError as exc:
            current_app.logger.error("Activity proof upload failed: %s", exc)
            raise HRError("We couldn't save the file just now. Please try again.")
    if not (link or stored):
        raise HRError("Add a link or a screenshot so the admin can check it.")
    entry = ActivityEntry(user_id=user.id, kind=kind, day=day, title=title, link=link or None, note=note or None,
                          proof_file=stored, proof_name=orig)
    db.session.add(entry)
    db.session.commit()
    return entry


def activity_proof_response(entry):
    path = os.path.join(_local_dir(), os.path.basename(entry.proof_file or ""))
    if entry.proof_file and os.path.isfile(path):
        return send_file(path, as_attachment=False, download_name=entry.proof_name or entry.proof_file)
    if entry.proof_file and cloud.enabled():
        try:
            return redirect(cloud.signed_url(cloud.bucket_docs(), _key(entry.proof_file), expires=60))
        except cloud.StorageError:
            return None
    return None


def delete_activity(entry):
    if entry.status != "pending":
        raise HRError("Only entries still waiting for review can be removed.")
    name = entry.proof_file
    db.session.delete(entry)
    db.session.commit()
    if name:
        p = os.path.join(_local_dir(), os.path.basename(name))
        if os.path.isfile(p):
            os.remove(p)
        elif cloud.enabled():
            try:
                cloud.delete(cloud.bucket_docs(), [_key(name)])
            except cloud.StorageError:
                pass


def review_activity(entry, admin, action, note):
    if action not in ("approve", "reject"):
        raise HRError("Unknown action.")
    note = (note or "").strip()[:300]
    if action == "reject" and not note:
        raise HRError("Give a reason when rejecting.")
    entry.status = "approved" if action == "approve" else "rejected"
    entry.admin_note, entry.reviewed_by = note or None, admin.id
    db.session.commit()


def submit_report(user, wk, content, enquiries, leads, sales_notes):
    wk = week_start(wk)
    if wk > zim_today():
        raise HRError("You can't report on a week that hasn't started.")
    def n(v):
        try:
            return max(0, min(100000, int(v or 0)))
        except ValueError:
            raise HRError("Enquiries and leads must be whole numbers.")
    content = (content or "").strip()[:1500]
    if not content:
        raise HRError("Say what content you produced this week.")
    rep = WeeklyReport.query.filter_by(user_id=user.id, week_start=wk).first()
    if rep:
        raise HRError("You already submitted a report for that week.")
    db.session.add(WeeklyReport(user_id=user.id, week_start=wk, content_done=content, enquiries=n(enquiries),
                                leads=n(leads), sales_notes=(sales_notes or "").strip()[:1500]))
    db.session.commit()


# ---------------------------------------------------------------- KPI scoring
def net_sales(user_id, first, last):
    start = datetime.combine(first, time.min)
    end = datetime.combine(last, time.max)
    return float(db.session.query(func.coalesce(func.sum(Sale.total_price), 0.0))
                 .filter(Sale.cashier_id == user_id, Sale.timestamp.between(start, end)).scalar() or 0.0)


def _approved(user_id, kind, a, b):
    return ActivityEntry.query.filter(ActivityEntry.user_id == user_id, ActivityEntry.kind == kind,
                                      ActivityEntry.status == "approved", ActivityEntry.day.between(a, b)).count()


def _weekly(user_id, kind, target, first, last, maxp):
    wks = mondays(first, last)
    if not wks:
        return 0.0, "no full weeks in this month"
    counts = [_approved(user_id, kind, w, w + timedelta(days=6)) for w in wks]
    frac = sum(min(1.0, c / target) for c in counts) / len(wks)
    return maxp * frac, "approved per week: " + ", ".join(map(str, counts)) + f" (target {int(target)})"


def kpi(user_id, month):
    """Every KPI line with its points, plus total, bonus and what is still missing."""
    _, first, last = parse_month(month)
    scores = {s.key: s for s in ManagerScore.query.filter_by(user_id=user_id, month=month).all()}
    target = MonthlyTarget.query.filter_by(user_id=user_id, month=month).first()
    att = attendance_summary(user_id, month)
    lines, missing = [], []
    for key, area, label, maxp, source in KPI_LINES:
        pts, detail, miss = 0.0, "", False
        if key == "sales_target":
            actual = net_sales(user_id, first, last)
            if target and target.amount > 0:
                pts = maxp * min(1.0, actual / target.amount)
                detail = f"${actual:,.2f} of ${target.amount:,.2f} target"
            else:
                detail, miss = f"${actual:,.2f} sold; no target set", True
                missing.append("sales target")
        elif key == "posts":
            pts, detail = _weekly(user_id, "post", num("posts_per_week"), first, last, maxp)
        elif key == "reels":
            pts, detail = _weekly(user_id, "reel", num("reels_per_week"), first, last, maxp)
        elif key in ("flyers", "ideas"):
            kind, tgt = ("flyer", num("flyers_per_month")) if key == "flyers" else ("idea", num("ideas_per_month"))
            c = _approved(user_id, kind, first, last)
            pts, detail = maxp * min(1.0, c / tgt), f"{c} approved (target {int(tgt)})"
        elif key == "punctuality":
            pen = att["late"] + att["notified"] + 2 * att["unnotified"]
            pts, detail = max(0.0, maxp - pen), f"{att['late']} late, {att['notified']} notified and {att['unnotified']} unnotified absences"
        elif key == "reporting":
            wks = mondays(first, last)
            reps = {r.week_start: r for r in WeeklyReport.query.filter(
                WeeklyReport.user_id == user_id, WeeklyReport.week_start.in_(wks or [first])).all()}
            ok = sum(1 for w in wks if w in reps and reps[w].submitted_at <= datetime.combine(w + timedelta(days=7), time.max))
            pts, detail = (maxp * ok / len(wks) if wks else 0.0), f"{ok} of {len(wks)} weekly reports on time"
        else:
            s = scores.get(key)
            if s:
                pts, detail = min(float(maxp), max(0.0, s.points)), (s.note or "")
            else:
                miss = True
                missing.append(label)
        lines.append({"key": key, "area": area, "label": label, "max": maxp, "source": source,
                      "points": round(pts, 2), "detail": detail, "missing": miss})
    total = round(sum(l["points"] for l in lines), 1)
    return {"lines": lines, "total": total, "bonus": bonus_for(total), "missing": missing, "target": target,
            "attendance": att}


def bonus_for(total):
    if total >= num("tier3_min"):
        return num("tier3_bonus")
    if total >= num("tier2_min"):
        return num("tier2_bonus")
    if total >= num("tier1_min"):
        return num("tier1_bonus")
    return 0.0


def save_scores(user_id, month, form, target_amount):
    for key in MANAGER_KEYS:
        raw = (form.get(f"pts_{key}") or "").strip()
        if raw == "":
            continue
        maxp = next(k[3] for k in KPI_LINES if k[0] == key)
        try:
            pts = float(raw)
        except ValueError:
            raise HRError("Points must be numbers.")
        if not 0 <= pts <= maxp:
            raise HRError(f"Points for each line must be between 0 and its maximum ({maxp} at most).")
        row = ManagerScore.query.filter_by(user_id=user_id, month=month, key=key).first()
        if not row:
            row = ManagerScore(user_id=user_id, month=month, key=key)
            db.session.add(row)
        row.points, row.note = pts, (form.get(f"note_{key}") or "").strip()[:200] or None
    if target_amount not in (None, ""):
        try:
            amt = float(target_amount)
        except ValueError:
            raise HRError("The sales target must be a number.")
        if amt <= 0:
            raise HRError("The sales target must be more than zero.")
        t = MonthlyTarget.query.filter_by(user_id=user_id, month=month).first()
        if t:
            t.amount = amt
        else:
            db.session.add(MonthlyTarget(user_id=user_id, month=month, amount=amt))
    db.session.commit()


# ---------------------------------------------------------------- payroll
def compute(user_id, month):
    """Draft pay for one employee and month. Nothing is saved."""
    _, first, last = parse_month(month)
    prof = db.session.get(PayProfile, user_id)
    wd_all = working_days(first, last)
    att = attendance_summary(user_id, month)
    emp_days = att["workdays"]
    full = float(prof.basic_salary or 0)
    basic = round(full * len(emp_days) / len(wd_all), 2) if wd_all else 0.0
    daily = full / len(wd_all) if wd_all else 0.0
    ded = min(basic, round(daily * (att["notified"] + 2 * att["unnotified"]), 2))
    employee = db.session.get(User, user_id)
    if employee is not None and employee.role not in KPI_ROLES:
        # finance/HR staff are paid basic - absences + commission +/- adjustments, with no KPI bonus
        k = {"lines": [], "total": 0.0, "bonus": 0.0, "missing": [], "target": None, "attendance": att}
    else:
        k = kpi(user_id, month)

    end = datetime.combine(last, time.max)
    paid = {l.claim_id for l in PayrollClaimLink.query.all()}
    claims = []
    for c in CommissionClaim.query.filter(CommissionClaim.employee_id == user_id, CommissionClaim.status == "approved",
                                          CommissionClaim.reviewed_at <= end).all():
        amt = float(claims_svc.claim_amount(c))
        if c.id not in paid and amt > 0:
            claims.append({"claim_id": c.id, "receipt": c.receipt.receipt_number, "phone": c.customer_phone,
                           "base": float(claims_svc.claim_base(c.receipt)), "amount": amt})
    commission = round(sum(c["amount"] for c in claims), 2)
    adjs = PayrollAdjustment.query.filter_by(user_id=user_id, month=month).all()
    adj_total = round(sum(a.amount for a in adjs), 2)
    net = round(basic - ded + k["bonus"] + commission + adj_total, 2)
    problems = []
    if k["missing"]:
        problems.append("KPI items not scored: " + "; ".join(k["missing"]))
    if att["unrecorded"]:
        problems.append(f"{len(att['unrecorded'])} working day(s) with no attendance record")
    details = {
        "working_days": len(wd_all), "days_employed": len(emp_days), "basic_full": full, "daily_rate": round(daily, 2),
        "late": att["late"], "absent_notified": att["notified"], "absent_unnotified": att["unnotified"],
        "leave": att["leave"], "rate": float(claims_svc.commission_rate()),
        "kpi": [{k2: l[k2] for k2 in ("area", "label", "max", "points", "detail")} for l in k["lines"]],
        "claims": claims, "adjustments": [{"label": a.label, "amount": a.amount} for a in adjs],
    }
    return {"user_id": user_id, "basic": basic, "deduction": ded, "kpi_total": k["total"], "kpi_bonus": k["bonus"],
            "commission": commission, "adjustments": adj_total, "net": net, "problems": problems, "details": details}


def draft(month):
    _, first, last = parse_month(month)
    rows = []
    for prof in employees():
        if prof.start_date and prof.start_date > last:
            continue
        rows.append({"profile": prof, **compute(prof.user_id, month)})
    return rows


def finalize(month, admin, force=False):
    _, first, last = parse_month(month)
    if first > zim_today():
        raise HRError("That month hasn't started yet.")
    if PayrollRun.query.filter_by(month=month).first():
        raise HRError("This month is already closed.")
    rows = draft(month)
    if not rows:
        raise HRError("There are no employees to pay for this month.")
    problems = [f"{r['profile'].user.full_name}: {p}" for r in rows for p in r["problems"]]
    if problems and not force:
        raise HRError("Not ready yet. " + " | ".join(problems))
    run = PayrollRun(month=month, finalized_by=admin.id)
    db.session.add(run)
    db.session.flush()
    for r in rows:
        line = PayrollLine(run_id=run.id, user_id=r["user_id"], basic=r["basic"], deduction=r["deduction"],
                           kpi_total=r["kpi_total"], kpi_bonus=r["kpi_bonus"], commission=r["commission"],
                           adjustments=r["adjustments"], net=r["net"], details=json.dumps(r["details"]))
        db.session.add(line)
        db.session.flush()
        for c in r["details"]["claims"]:
            db.session.add(PayrollClaimLink(claim_id=c["claim_id"], line_id=line.id, amount=c["amount"]))
    db.session.commit()
    return run


def reopen(run):
    if run.status == "paid":
        raise HRError("A paid month can't be reopened.")
    for line in run.lines:
        PayrollClaimLink.query.filter_by(line_id=line.id).delete()
    db.session.delete(run)
    db.session.commit()


def mark_paid(run, user=None):
    """Mark a closed month as paid and book the money that left as one "Payroll" expense (counted once)."""
    if run.status == "paid":
        return
    run.status, run.paid_at = "paid", zim_now()
    total = round(sum(float(l.net or 0) for l in run.lines), 2)
    if total > 0:
        db.session.add(Expense(description=f"Payroll {run.month}", amount=total, category="payroll",
                               recorded_by=user.id if user is not None else None, timestamp=run.paid_at))
    db.session.commit()
    if total > 0:
        from .pos import recompute_day
        recompute_day(run.paid_at.date())


def add_adjustment(user_id, month, label, amount, admin):
    if PayrollRun.query.filter_by(month=month).first():
        raise HRError("This month is closed. Reopen it to change adjustments.")
    label = (label or "").strip()[:100]
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        raise HRError("Enter the amount as a number (negative for a deduction).")
    if not label or amt == 0:
        raise HRError("Give the adjustment a label and a non-zero amount.")
    db.session.add(PayrollAdjustment(user_id=user_id, month=month, label=label, amount=amt, created_by=admin.id))
    db.session.commit()
