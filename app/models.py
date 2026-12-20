from flask_login import UserMixin
from datetime import datetime
from . import db, login_manager
from .utils.timeutil import zim_now  # sale/expense/request times are stored in Zimbabwe local time

class User(UserMixin, db.Model):
    __tablename__ = "user"  # make sure table name matches the FK
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    password = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    full_name = db.Column(db.String(100))  # your new column
    email_verified = db.Column(db.Boolean, default=True)           # customers start False until they click the emailed link
    must_change_password = db.Column(db.Boolean, default=False)    # staff must pick their own password after an admin sets/resets it
    google_sub = db.Column(db.String(64), nullable=True, index=True)  # Google's id for the linked Google account
    phone = db.Column(db.String(30), nullable=True)                   # customers: contact number used to pre-fill checkout
    # False = staff account switched off. The role is kept, so turning it back on restores the same access.
    # (Older accounts disabled before this column existed still have role == "disabled".)
    active = db.Column(db.Boolean, nullable=True, default=True)

    @property
    def is_disabled(self):
        return self.role == "disabled" or self.active is False

    @property
    def is_active(self):  # Flask-Login: disabled and internal accounts can never sign in
        return not self.is_disabled and self.role != "system"

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    brand = db.Column(db.String(100), nullable=False)
    category = db.Column(db.String(100))
    quantity = db.Column(db.Integer, default=0)
    price = db.Column(db.Float, nullable=False)         # selling price
    cost_price = db.Column(db.Float, nullable=False)    # purchase price
    image_filename = db.Column(db.String(255))
    date_added = db.Column(db.DateTime, default=datetime.utcnow)

    def profit_per_item(self):
        return round(self.price - self.cost_price, 2)

    @property
    def all_images(self):
        """Every photo filename for this product: the main one first, then the extra ones in order."""
        files = [self.image_filename] if self.image_filename else []
        files += [img.filename for img in self.extra_images if img.filename]
        return files


class ProductImage(db.Model):
    """An extra photo for a product (the main photo stays in Product.image_filename)."""
    __tablename__ = "product_image"

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    position = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    product = db.relationship("Product", backref=db.backref(
        "extra_images", cascade="all, delete-orphan", order_by="(ProductImage.position, ProductImage.id)"))

class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'))
    quantity = db.Column(db.Integer)
    total_price = db.Column(db.Float)  # renamed from `total` to `total_price` to match usage
    profit = db.Column(db.Float)       # added profit field to use in queries
    timestamp = db.Column(db.DateTime, default=zim_now)
    cashier_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    receipt_id = db.Column(db.Integer, db.ForeignKey('receipt.id'), nullable=True)  # Link to Receipt
    product = db.relationship('Product', backref='sales')
    cashier = db.relationship('User', backref='sales')

class Receipt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    receipt_number = db.Column(db.String(20), unique=True, nullable=False)
    subtotal = db.Column(db.Float, nullable=False)
    tax = db.Column(db.Float, nullable=False)
    total = db.Column(db.Float, nullable=False)
    customer_name = db.Column(db.String(100), nullable=True)
    customer_email = db.Column(db.String(120), nullable=True)
    customer_phone = db.Column(db.String(20), nullable=True)
    timestamp = db.Column(db.DateTime, default=zim_now)
    cashier_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    discount = db.Column(db.Float, default=0.0)          # money taken off the subtotal
    delivery_fee = db.Column(db.Float, default=0.0)      # delivery charged on this sale (total includes it)
    delivery_address = db.Column(db.String(300), nullable=True)
    emailed_at = db.Column(db.DateTime, nullable=True)   # last time the receipt was emailed to the customer
    whatsapped_at = db.Column(db.DateTime, nullable=True)  # last time the receipt was sent on WhatsApp
    sales = db.relationship('Sale', backref='receipt', lazy=True)

class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    # What the money was for (keys in services/finance.py). None = not sorted yet.
    # "restock" and "owner_drawings" are cash going out that is NOT a running cost, so profit ignores them.
    category = db.Column(db.String(30), nullable=True)
    timestamp = db.Column(db.DateTime, default=zim_now)
    recorded_by = db.Column(db.Integer, db.ForeignKey('user.id'))

class StockRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'))
    action = db.Column(db.String(20), nullable=False, default='add')  # 'add' or 'deduct'
    quantity = db.Column(db.Integer)
    reason = db.Column(db.String(255))
    status = db.Column(db.String(20), default='pending')  # pending/approved/rejected
    requested_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    timestamp = db.Column(db.DateTime, default=zim_now)
    approved_at = db.Column(db.DateTime, nullable=True)   # when an admin approved it (Zimbabwe time)
    rejected_at = db.Column(db.DateTime, nullable=True)   # when an admin rejected it

    product = db.relationship('Product', backref='stock_requests')

class DefectRequests(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'))
    quantity = db.Column(db.Integer, nullable=False)
    reason = db.Column(db.String(255))
    status = db.Column(db.String(50), default='Pending')  # Pending / Approved / Rejected
    timestamp = db.Column(db.DateTime, default=zim_now)
    approved_at = db.Column(db.DateTime, nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    returned_at = db.Column(db.DateTime, nullable=True)
    submitted_by = db.Column(db.Integer, db.ForeignKey('user.id'))

    product = db.relationship('Product', backref='defect_requests')
    submitted_user = db.relationship('User', backref='defects')



class Quotation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    quotation_number = db.Column(db.String(20), unique=True, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=zim_now)
    items = db.relationship('QuotationItem', backref='quotation', cascade='all, delete-orphan')
    discount = db.Column(db.Float, default=0)   # <---- Add this line
    customer_name = db.Column(db.String(100))  # Optional customer info
    customer_email = db.Column(db.String(120))   # where the quotation can be emailed
    customer_phone = db.Column(db.String(30))
    emailed_at = db.Column(db.DateTime)          # last time it was emailed to the customer
    whatsapped_at = db.Column(db.DateTime)       # last time it was sent on WhatsApp
    created_by = db.relationship('User')
    converted = db.Column(db.Boolean, default=False)
    @property
    def total_price(self):
        return sum(item.total_price for item in self.items)

class QuotationItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    quotation_id = db.Column(db.Integer, db.ForeignKey('quotation.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=True)  # nullable because admin can add free-text
    product_name = db.Column(db.String(150))  # store product name here for non-product items
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Float, nullable=False)
    total_price = db.Column(db.Float, nullable=False)

    product = db.relationship('Product')

class ExtraIncome(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    category = db.Column(db.String(30), nullable=True)   # other / delivery / owner_investment (not profit)
    recorded_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    timestamp = db.Column(db.DateTime, default=zim_now)

class DailyCashBalance(db.Model):
    __tablename__ = 'daily_cash_balance'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, unique=True)
    opening_balance = db.Column(db.Float, nullable=False, default=0.0)
    closing_balance = db.Column(db.Float, nullable=False, default=0.0)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def __repr__(self):
        return f'<DailyCashBalance {self.date}: Opening={self.opening_balance}, Closing={self.closing_balance}>'

class SaleReversal(db.Model):
    __tablename__ = 'sale_reversal'
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id', ondelete='SET NULL'))
    product_id = db.Column(db.Integer, db.ForeignKey('product.id', ondelete='SET NULL'))
    quantity = db.Column(db.Integer, nullable=False)
    amount_reversed = db.Column(db.Float, nullable=False)
    reason = db.Column(db.String(255))
    reversed_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    timestamp = db.Column(db.DateTime, default=zim_now)

    sale = db.relationship('Sale', backref='reversal', lazy=True)
    product = db.relationship('Product', lazy=True)
class UserProfile(db.Model):
    __tablename__ = "user_profile"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), unique=True, nullable=False)

    dob = db.Column(db.Date, nullable=True)
    id_number = db.Column(db.String(50), nullable=True)
    address = db.Column(db.String(200), nullable=True)
    sex = db.Column(db.String(10), nullable=True)
    phone_number = db.Column(db.String(20), nullable=True)
    qualifications = db.Column(db.String(200), nullable=True)
    next_of_kin = db.Column(db.String(100), nullable=True)
    next_of_kin_contact = db.Column(db.String(20), nullable=True)
    next_of_kin_address = db.Column(db.String(200), nullable=True)
    contract_file = db.Column(db.String(200), nullable=True)  # path to uploaded signed contract

    # Track if the profile is editable by the user
    editable = db.Column(db.Boolean, default=True)

    # Relationship to User
    user = db.relationship("User", backref=db.backref("profile", uselist=False))




# ======================================================================
# ONLINE ORDERS (customer storefront)
# New tables only - existing tables and data are untouched.
# ======================================================================
class Order(db.Model):
    """An order placed through the online shop."""
    __tablename__ = "shop_order"

    id = db.Column(db.Integer, primary_key=True)
    order_number = db.Column(db.String(20), unique=True, nullable=False, index=True)
    access_token = db.Column(db.String(64), nullable=False)  # lets guests open their order page
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)  # null = guest checkout

    customer_name = db.Column(db.String(120), nullable=False)
    customer_email = db.Column(db.String(120), nullable=False)
    customer_phone = db.Column(db.String(30), nullable=False)
    delivery_method = db.Column(db.String(20), nullable=False, default="pickup")  # pickup / delivery
    delivery_address = db.Column(db.String(300))
    notes = db.Column(db.String(500))

    subtotal = db.Column(db.Float, nullable=False)
    delivery_fee = db.Column(db.Float, nullable=False, default=0.0)
    total = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="USD")

    # pending_payment -> paid -> ready -> completed   |  reserved (pay at shop)  |  cancelled
    status = db.Column(db.String(20), nullable=False, default="pending_payment", index=True)
    payment_status = db.Column(db.String(20), nullable=False, default="unpaid")  # unpaid / paid / failed
    payment_method = db.Column(db.String(20))  # paynow / paypal / pay_at_shop / manual
    stock_held = db.Column(db.Boolean, nullable=False, default=True)  # stock currently reserved for this order

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime)  # unpaid orders release their stock after this
    paid_at = db.Column(db.DateTime)
    receipt_id = db.Column(db.Integer, db.ForeignKey("receipt.id"), nullable=True)
    staff_note = db.Column(db.String(500))

    items = db.relationship("OrderItem", backref="order", cascade="all, delete-orphan")
    payments = db.relationship("Payment", backref="order", cascade="all, delete-orphan",
                               order_by="Payment.id")
    customer = db.relationship("User", foreign_keys=[user_id], backref="orders")
    receipt = db.relationship("Receipt", foreign_keys=[receipt_id])

    STATUS_LABELS = {
        "pending_payment": "Waiting for payment",
        "reserved": "Reserved - pay at shop",
        "paid": "Paid - being prepared",
        "ready": "Ready",
        "completed": "Completed",
        "cancelled": "Cancelled",
    }

    @property
    def status_label(self):
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def is_open(self):
        return self.status in ("pending_payment", "reserved", "paid", "ready")


class OrderItem(db.Model):
    __tablename__ = "shop_order_item"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("shop_order.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=True)
    product_name = db.Column(db.String(300), nullable=False)  # snapshot at time of order
    unit_price = db.Column(db.Float, nullable=False)           # snapshot at time of order
    quantity = db.Column(db.Integer, nullable=False)

    product = db.relationship("Product")

    @property
    def line_total(self):
        return round(self.unit_price * self.quantity, 2)


class Payment(db.Model):
    """One payment attempt for an order (an order can have several attempts)."""
    __tablename__ = "shop_payment"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("shop_order.id"), nullable=False)
    provider = db.Column(db.String(20), nullable=False)  # paynow / paypal / manual
    provider_ref = db.Column(db.String(120))   # Paynow reference or PayPal order id
    poll_url = db.Column(db.String(500))       # Paynow status URL
    amount = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="USD")
    status = db.Column(db.String(30), nullable=False, default="initiated")  # initiated / paid / failed / cancelled
    detail = db.Column(db.String(500))         # last status text from the provider (for staff)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AuthToken(db.Model):
    """One-time links sent by email (verify address / reset password). Only a hash is stored."""
    __tablename__ = "auth_token"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    purpose = db.Column(db.String(20), nullable=False)   # verify_email / reset_password
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)

    user = db.relationship("User", foreign_keys=[user_id])


class CustomerAddress(db.Model):
    """A delivery address saved on a customer's account (they can keep several; one is the default)."""
    __tablename__ = "customer_address"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    label = db.Column(db.String(40), nullable=False, default="Home")   # Home / Work / anything they like
    address = db.Column(db.String(220), nullable=False)                 # street, suburb, landmarks
    city = db.Column(db.String(80))
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship("User", backref=db.backref("addresses", cascade="all, delete-orphan",
                                                        order_by="CustomerAddress.id"))

    @property
    def full(self):
        """Single line used on orders and receipts (Order.delivery_address is one text column)."""
        return ", ".join(part for part in (self.address, self.city) if part)


class StockMovement(db.Model):
    """
    Stock ledger: one row every time a product's quantity changes (sale, reversal, approved
    request, defect, online order, direct edit...). Lets the admin see what was in stock on any
    past day. Times are Zimbabwe local time, like sales and requests.
    """
    __tablename__ = "stock_movement"

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id", ondelete="SET NULL"), nullable=True, index=True)
    change = db.Column(db.Integer, nullable=False)          # +added / -removed (0 for the starting snapshot)
    qty_after = db.Column(db.Integer, nullable=False)       # quantity in stock right after this change
    source = db.Column(db.String(30), nullable=False)       # baseline / sale / sale_reversal / request_add / ...
    note = db.Column(db.String(255))
    ref_id = db.Column(db.Integer)                          # id of the sale / request / order behind it
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    timestamp = db.Column(db.DateTime, default=zim_now, nullable=False, index=True)

    product = db.relationship("Product", lazy=True)


# ----------------------------------------------------------------------
# Staff pay: commission claims and payroll settings
# ----------------------------------------------------------------------
class PayrollSetting(db.Model):
    """Editable pay rules (commission rate, claim window...). Defaults live in services/claims.py."""
    __tablename__ = "payroll_setting"

    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(100), nullable=False)
    updated_at = db.Column(db.DateTime, default=zim_now, onupdate=zim_now)
    updated_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)


class CommissionClaim(db.Model):
    """
    An employee's claim that they brought in the customer on one till sale (contract section 7).
    status: needs_proof -> pending (proof uploaded) -> approved / rejected (admin). One claim per receipt.
    """
    __tablename__ = "commission_claim"

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(db.Integer, db.ForeignKey("receipt.id"), unique=True, nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    customer_phone = db.Column(db.String(30))
    note = db.Column(db.String(300))                       # employee: how they got this customer
    status = db.Column(db.String(20), nullable=False, default="needs_proof", index=True)
    created_at = db.Column(db.DateTime, default=zim_now, nullable=False)
    submitted_at = db.Column(db.DateTime)                  # first proof uploaded
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    reviewed_at = db.Column(db.DateTime)
    chat_started = db.Column(db.Date)                      # date of the earliest message, as read by the admin
    admin_note = db.Column(db.String(300))

    receipt = db.relationship("Receipt", backref=db.backref("commission_claim", uselist=False))
    employee = db.relationship("User", foreign_keys=[employee_id])
    reviewer = db.relationship("User", foreign_keys=[reviewed_by])
    proofs = db.relationship("ClaimProof", backref="claim", cascade="all, delete-orphan",
                             order_by="ClaimProof.id")


class ClaimProof(db.Model):
    """One uploaded proof file (WhatsApp chat export or screenshot). Stored privately."""
    __tablename__ = "claim_proof"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("commission_claim.id"), nullable=False, index=True)
    stored_name = db.Column(db.String(200), nullable=False)
    original_name = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=zim_now, nullable=False)


# ----------------------------------------------------------------------
# Staff performance and payroll (activity log, attendance, KPI scores, pay runs)
# ----------------------------------------------------------------------
class PayProfile(db.Model):
    """Who is paid through payroll, and their monthly basic salary."""
    __tablename__ = "pay_profile"

    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), primary_key=True)
    basic_salary = db.Column(db.Float, nullable=False, default=150.0)
    start_date = db.Column(db.Date)                       # first day of work; part months are pro-rated
    active = db.Column(db.Boolean, nullable=False, default=True)

    user = db.relationship("User")


class Holiday(db.Model):
    __tablename__ = "holiday"

    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.Date, unique=True, nullable=False)
    name = db.Column(db.String(80))


class AttendanceRecord(db.Model):
    """One row per employee per working day. status: present / late / offsite / leave / absent_notified / absent_unnotified."""
    __tablename__ = "attendance_record"
    __table_args__ = (db.UniqueConstraint("user_id", "day", name="uq_attendance_user_day"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="present")
    clock_in = db.Column(db.DateTime)
    clock_out = db.Column(db.DateTime)
    note = db.Column(db.String(200))

    user = db.relationship("User")


class ActivityEntry(db.Model):
    """Something the employee did that counts towards KPIs: post, reel, flyer or marketing idea. Admin approves."""
    __tablename__ = "activity_entry"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    kind = db.Column(db.String(12), nullable=False, index=True)   # post / reel / flyer / idea
    day = db.Column(db.Date, nullable=False, index=True)
    title = db.Column(db.String(150), nullable=False)
    link = db.Column(db.String(300))
    note = db.Column(db.String(600))
    proof_file = db.Column(db.String(200))                         # stored name of an optional screenshot
    proof_name = db.Column(db.String(200))
    status = db.Column(db.String(12), nullable=False, default="pending", index=True)
    admin_note = db.Column(db.String(300))
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=zim_now, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id])


class WeeklyReport(db.Model):
    __tablename__ = "weekly_report"
    __table_args__ = (db.UniqueConstraint("user_id", "week_start", name="uq_report_user_week"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    week_start = db.Column(db.Date, nullable=False, index=True)   # the Monday
    content_done = db.Column(db.String(1500))
    enquiries = db.Column(db.Integer, default=0)
    leads = db.Column(db.Integer, default=0)
    sales_notes = db.Column(db.String(1500))
    submitted_at = db.Column(db.DateTime, default=zim_now, nullable=False)

    user = db.relationship("User")


class MonthlyTarget(db.Model):
    __tablename__ = "monthly_target"
    __table_args__ = (db.UniqueConstraint("user_id", "month", name="uq_target_user_month"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    month = db.Column(db.String(7), nullable=False)               # 2026-12
    amount = db.Column(db.Float, nullable=False)


class ManagerScore(db.Model):
    """Points the admin gives for one judgement-based KPI line in one month."""
    __tablename__ = "manager_score"
    __table_args__ = (db.UniqueConstraint("user_id", "month", "key", name="uq_score_user_month_key"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False, index=True)
    key = db.Column(db.String(30), nullable=False)
    points = db.Column(db.Float, nullable=False, default=0.0)
    note = db.Column(db.String(200))


class PayrollAdjustment(db.Model):
    """A manual extra or deduction for one employee in one month (delivery pay, advance, correction...)."""
    __tablename__ = "payroll_adjustment"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False, index=True)
    label = db.Column(db.String(100), nullable=False)
    amount = db.Column(db.Float, nullable=False)                  # negative = deduction
    created_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))


class PayrollRun(db.Model):
    """A closed month. Lines hold frozen figures, so later changes to sales or settings never alter a payslip."""
    __tablename__ = "payroll_run"

    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.String(7), unique=True, nullable=False)
    status = db.Column(db.String(10), nullable=False, default="final")   # final / paid
    finalized_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    finalized_at = db.Column(db.DateTime, default=zim_now)
    paid_at = db.Column(db.DateTime)
    lines = db.relationship("PayrollLine", backref="run", cascade="all, delete-orphan", order_by="PayrollLine.id")


class PayrollLine(db.Model):
    __tablename__ = "payroll_line"

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    basic = db.Column(db.Float, nullable=False, default=0.0)          # basic for the month after pro-rating
    deduction = db.Column(db.Float, nullable=False, default=0.0)
    kpi_total = db.Column(db.Float, nullable=False, default=0.0)
    kpi_bonus = db.Column(db.Float, nullable=False, default=0.0)
    commission = db.Column(db.Float, nullable=False, default=0.0)
    adjustments = db.Column(db.Float, nullable=False, default=0.0)
    net = db.Column(db.Float, nullable=False, default=0.0)
    details = db.Column(db.Text)                                       # JSON: kpi lines, absences, claims, adjustments

    user = db.relationship("User")


class PayrollClaimLink(db.Model):
    """Marks a commission claim as paid in a payroll line, so it is never paid twice."""
    __tablename__ = "payroll_claim_link"

    claim_id = db.Column(db.Integer, db.ForeignKey("commission_claim.id"), primary_key=True)
    line_id = db.Column(db.Integer, db.ForeignKey("payroll_line.id"), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)


class CashUp(db.Model):
    """
    One till close by one cashier: how much cash they counted against how much the records say they should hold.
    The period runs from the cashier's previous close (`since`) to this one (`until`), so a forgotten day is
    never lost: it simply shows up in the next close.
    """
    __tablename__ = "cash_up"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    since = db.Column(db.DateTime, nullable=True)          # None for a cashier's first close (counts from that morning)
    until = db.Column(db.DateTime, nullable=False, default=zim_now, index=True)
    opening_float = db.Column(db.Float, nullable=False, default=0.0)   # cash left in the drawer at the last close
    cash_sales = db.Column(db.Float, nullable=False, default=0.0)
    extra_income = db.Column(db.Float, nullable=False, default=0.0)
    expenses = db.Column(db.Float, nullable=False, default=0.0)
    expected = db.Column(db.Float, nullable=False, default=0.0)
    counted = db.Column(db.Float, nullable=False, default=0.0)
    variance = db.Column(db.Float, nullable=False, default=0.0)        # counted - expected (negative = short)
    note = db.Column(db.String(255))
    # handover of cash to finance / admin
    handed_over = db.Column(db.Float, nullable=True)                    # None until the cashier records it
    handed_at = db.Column(db.DateTime, nullable=True)
    received_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    received_amount = db.Column(db.Float, nullable=True)
    received_at = db.Column(db.DateTime, nullable=True)
    receive_note = db.Column(db.String(255))

    user = db.relationship("User", foreign_keys=[user_id], backref="cash_ups")
    receiver = db.relationship("User", foreign_keys=[received_by])

    @property
    def closing_float(self):
        """Cash that should still be with the cashier after the handover (carried into the next period)."""
        return round(float(self.expected or 0) - float(self.handed_over or 0), 2)
