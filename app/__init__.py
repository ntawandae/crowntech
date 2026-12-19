import os
from datetime import datetime, timedelta

from flask import Flask, render_template
from flask_login import LoginManager, current_user
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"

STAFF_ROLES = ("admin", "cashier", "finance")


def create_app(config_object=None):
    if config_object is None:
        from config import Config as config_object

    app = Flask(__name__)
    app.config.from_object(config_object)
    app.config["UPLOAD_FOLDER"] = os.path.join(app.root_path, "static", "uploads")

    if os.environ.get("BEHIND_PROXY", "").lower() in ("1", "true", "yes"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    login_manager.init_app(app)

    from .utils import pdf_docs
    pdf_docs.register(app)                                # |pdftext and |pdfmoney filters used by the PDF templates

    from .services.photos import photo_src
    app.jinja_env.globals["photo_src"] = photo_src      # {{ photo_src(filename, 'card') }} in any template

    from .services import finance as finance_rules      # expense categories for forms and badges
    app.jinja_env.globals.update(
        expense_categories=finance_rules.EXPENSE_CATEGORIES,
        cashier_expense_categories=tuple(c for c in finance_rules.EXPENSE_CATEGORIES if c[0] in finance_rules.CASHIER_EXPENSE_KEYS),
        expense_label=finance_rules.expense_label, income_label=finance_rules.income_label)
    app.jinja_env.filters["expense_label"] = finance_rules.expense_label

    from .models import User

    @login_manager.user_loader
    def load_user(user_id):
        user = db.session.get(User, int(user_id))
        # Disabled staff and the internal system account lose access immediately,
        # even if they still have an open session.
        if user and (user.is_disabled or user.role == "system"):
            return None
        return user

    from .views.auth import auth_bp
    from .views.admin import admin_bp
    from .views.cashier import cashier_bp
    from .views.shop import shop_bp
    from .views.staff_orders import staff_orders_bp
    from .views.claims import claims_bp
    from .views.hr import hr_bp
    from .views.finance import finance_bp

    app.register_blueprint(shop_bp)                                   # public storefront at /
    app.register_blueprint(auth_bp, url_prefix="/auth")               # staff + shared login
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(cashier_bp, url_prefix="/cashier")
    app.register_blueprint(staff_orders_bp, url_prefix="/staff/orders")
    app.register_blueprint(claims_bp)                                 # commission claims (urls start /claims)
    app.register_blueprint(finance_bp, url_prefix="/finance")          # profit and loss, expense sorting, stock value, stock take
    app.register_blueprint(hr_bp)                                     # my work, attendance, KPI scorecard, payroll (/hr)

    from .security import csrf_token
    from .permissions import can

    @app.template_filter("money")
    def money(value):
        try:
            return f"{app.config['SHOP_CURRENCY_SYMBOL']}{float(value):,.2f}"
        except (TypeError, ValueError):
            return value

    @app.template_filter("when")
    def when(value, fmt="%d %b %Y, %H:%M"):
        """Show a stored UTC time in the shop's local time."""
        if not value:
            return ""
        return (value + timedelta(hours=app.config["SHOP_UTC_OFFSET_HOURS"])).strftime(fmt)

    SOCIAL_NETWORKS = (("facebook", "Facebook", "SOCIAL_FACEBOOK"),
                       ("instagram", "Instagram", "SOCIAL_INSTAGRAM"),
                       ("tiktok", "TikTok", "SOCIAL_TIKTOK"),
                       ("x", "X", "SOCIAL_X"),
                       ("youtube", "YouTube", "SOCIAL_YOUTUBE"),
                       ("linkedin", "LinkedIn", "SOCIAL_LINKEDIN"))

    def social_links():
        """[(key, label, url)] for the footer. Only http(s) links are ever shown; WhatsApp comes from BUSINESS_WHATSAPP."""
        links = []
        for key, label, cfg in SOCIAL_NETWORKS:
            url = (app.config.get(cfg) or "").strip()
            if url.lower().startswith(("https://", "http://")):
                links.append((key, label, url))
        whatsapp = app.config.get("BUSINESS_WHATSAPP")
        if whatsapp:
            links.append(("whatsapp", "WhatsApp", f"https://wa.me/{whatsapp}"))
        return links

    @app.context_processor
    def inject_globals():
        from flask import session
        cart = session.get("shop_cart") or {}
        pending = 0
        pending_claims = pending_content = 0
        if current_user.is_authenticated and current_user.role in STAFF_ROLES:
            from .models import Order
            pending = Order.query.filter(Order.status.in_(["paid", "reserved"])).count()
            if current_user.role in ("admin", "finance"):
                from .models import CommissionClaim
                from .models import ActivityEntry
                pending_claims = CommissionClaim.query.filter_by(status="pending").count()
                pending_content = ActivityEntry.query.filter_by(status="pending").count()
        nav_cats = []
        try:
            from flask import request as _rq
            if _rq.blueprint in ("shop", "auth", None):   # every customer-facing page (incl. error pages)
                from .views.shop import nav_categories
                nav_cats = nav_categories()
        except Exception:
            nav_cats = []
        return {
            "nav_categories": nav_cats,
            "csrf_token": csrf_token,
            "can": lambda permission: can(current_user, permission),   # {% if can("reports.view") %} in templates
            "biz": {
                "name": app.config["BUSINESS_NAME"],
                "address": app.config["BUSINESS_ADDRESS"],
                "phone": app.config["BUSINESS_PHONE"],
                "email": app.config["BUSINESS_EMAIL"],
                "whatsapp": app.config["BUSINESS_WHATSAPP"],
            },
            "cart_count": sum(int(q) for q in cart.values()),
            "socials": social_links(),
            "google_on": bool(app.config["GOOGLE_CLIENT_ID"] and app.config["GOOGLE_CLIENT_SECRET"]
                          and app.config["GOOGLE_REDIRECT_URI"]),
            "staff_pending_orders": pending,
            "staff_pending_claims": pending_claims,
            "staff_pending_content": pending_content,
            "current_year": datetime.utcnow().year,
        }

    @app.before_request
    def force_password_change():
        """Staff whose password was set or reset by an admin must choose their own before doing anything else."""
        from flask import redirect, request, url_for
        if (current_user.is_authenticated and getattr(current_user, "must_change_password", False)
                and request.endpoint not in ("auth.change_password_first", "auth.logout", "static")
                and not request.path.startswith("/static/")):
            return redirect(url_for("auth.change_password_first"))

    @app.before_request
    def block_public_contracts():
        from flask import abort, request
        if request.path.startswith("/static/uploads/contracts"):
            abort(404)

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return resp

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def friendly_error(err):
        code = getattr(err, "code", 500)
        messages = {
            400: (getattr(err, "description", None) or "That request didn't look right."),
            403: "You don't have access to that page.",
            404: "We couldn't find that page.",
        }
        return render_template("shop/error.html", code=code, message=messages.get(code, "Something went wrong.")), code

    with app.app_context():
        db.create_all()  # adds new tables; existing tables and data are untouched
        from .migrate import upgrade_schema
        upgrade_schema(db)  # adds new columns (e.g. receipt.discount / delivery_fee) if missing
        from .migrate import move_legacy_contracts
        move_legacy_contracts(app, db)  # contracts are private now
        try:
            from .services.stockledger import ensure_baseline
            ensure_baseline()  # one-time snapshot so "stock on a past date" has a starting point
        except Exception:
            db.session.rollback()
            app.logger.exception("Stock ledger baseline failed")

    return app
