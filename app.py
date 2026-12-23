import sys
import calendar
import csv
import io
import os
import re
import secrets
import hashlib
import hmac
import smtplib
from email.message import EmailMessage
from collections import defaultdict, deque
from time import monotonic
from mpesa import DARAJA_ENV, stk_push2
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlsplit
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from maintenance import is_maintenance_on, set_maintenance
if (os.getenv('APP_ENV') or os.getenv('FLASK_ENV') or 'development').lower() == 'development':
    os.environ.setdefault('OAUTHLIB_INSECURE_TRANSPORT', '1')
try:
    import requests
    from sqlalchemy import inspect, or_
    from sqlalchemy.exc import IntegrityError, SQLAlchemyError
    from flask import Flask, abort, render_template, request, redirect, url_for, flash, jsonify, session, send_from_directory
    from flask_sqlalchemy import SQLAlchemy
    from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
    from flask_bcrypt import Bcrypt
    from flask_dance.contrib.google import make_google_blueprint, google
    from flask_migrate import Migrate
except ModuleNotFoundError as e:
    missing = str(e).split("'")[1] if "'" in str(e) else str(e)
    print('\nERROR: Missing package:', missing)
    print(f'Run: pip install {missing}')
    sys.exit(1)

app = Flask(__name__)
APP_ENV = (os.getenv('APP_ENV') or os.getenv('FLASK_ENV') or 'development').lower()
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY') or (
    secrets.token_hex(32) if APP_ENV != 'production' else None
)
if not app.config['SECRET_KEY']:
    raise RuntimeError('SECRET_KEY must be configured in the environment')
database_url = os.getenv('DATABASE_URL', '')
if database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql+psycopg://', 1)
elif database_url.startswith('postgresql://'):
    database_url = database_url.replace('postgresql://', 'postgresql+psycopg://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url or 'sqlite:///bomamanager.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
if app.config['SQLALCHEMY_DATABASE_URI'].startswith(('postgresql+', 'postgresql:', 'postgres://')):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
        'pool_size': 5,
        'max_overflow': 2,
    }
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = APP_ENV == 'production'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
app.config['PREFERRED_URL_SCHEME'] = 'https' if APP_ENV == 'production' else 'http'
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024 + 64 * 1024
app.config['MAINTENANCE_UPLOAD_FOLDER'] = os.path.abspath(
    os.getenv(
        'MAINTENANCE_UPLOAD_FOLDER',
        os.path.join(app.instance_path, 'maintenance_uploads'),
    )
)
app.config['PAYMENT_PROOF_UPLOAD_FOLDER'] = os.path.abspath(
    os.getenv(
        'PAYMENT_PROOF_UPLOAD_FOLDER',
        os.path.join(app.instance_path, 'payment_proofs'),
    )
)

# GOOGLE OAUTH SETUP
blueprint = make_google_blueprint(
    client_id=os.getenv('GOOGLE_CLIENT_ID', ''),
    client_secret=os.getenv('GOOGLE_CLIENT_SECRET', ''),
    scope=["openid", "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/userinfo.profile"],
    redirect_to="google_login"
)
app.register_blueprint(blueprint, url_prefix="/login")

# M-PESA DARAJA CONFIGURATION. Production values must be supplied through the
# environment; the defaults keep the existing sandbox setup usable locally.
CONSUMER_KEY = os.getenv('MPESA_CONSUMER_KEY', '')
CONSUMER_SECRET = os.getenv('MPESA_CONSUMER_SECRET', '')
BUSINESS_SHORTCODE = os.getenv(
    'MPESA_BUSINESS_SHORTCODE',
    '174379' if DARAJA_ENV == 'sandbox' else '',
)
PASSKEY = os.getenv('MPESA_PASSKEY', '')
CALLBACK_URL = os.getenv('MPESA_CALLBACK_URL', 'https://your-public-domain.example/api/mpesa/callback')
SUBSCRIPTION_CALLBACK_URL = os.getenv(
    'MPESA_SUBSCRIPTION_CALLBACK_URL',
    'https://your-public-domain.example/api/mpesa/callback/subscription',
)

db = SQLAlchemy(app)
migrate = Migrate(app, db)
bcrypt = Bcrypt(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

CSRF_EXEMPT_ENDPOINTS = {
    'mpesa_callback',
    'subscription_callback',
}
FAILED_LOGIN_ATTEMPTS = defaultdict(deque)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def valid_csrf_token(token):
    stored = session.get('_csrf_token')
    return bool(stored and token and hmac.compare_digest(str(stored), str(token)))


def is_rate_limited(key, limit=10, window_seconds=300):
    now = monotonic()
    attempts = FAILED_LOGIN_ATTEMPTS[key]
    while attempts and now - attempts[0] > window_seconds:
        attempts.popleft()
    if len(attempts) >= limit:
        return True
    attempts.append(now)
    return False


def password_is_strong(password):
    return (
        isinstance(password, str)
        and len(password) >= 8
        and re.search(r'[A-Z]', password)
        and re.search(r'[a-z]', password)
        and re.search(r'[0-9]', password)
    )


def sha256_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def mpesa_callback_source_allowed():
    allowed = os.getenv('MPESA_CALLBACK_IP_ALLOWLIST', '').strip()
    if not allowed:
        return True
    return request.remote_addr in {
        address.strip() for address in allowed.split(',') if address.strip()
    }

@login_manager.user_loader
def load_user(user_id):
    user = db.session.get(User, int(user_id))
    return user if user and user.is_active else None


@app.context_processor
def inject_csrf_token():
    return {'csrf_token': generate_csrf_token()}


@app.before_request
def protect_mutating_requests():
    if APP_ENV == 'testing':
        return None
    if request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        return None
    if request.endpoint in CSRF_EXEMPT_ENDPOINTS:
        return None
    token = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token')
    origin = request.headers.get('Origin') or request.referrer
    same_origin = False
    if origin:
        parsed_origin = urlsplit(origin)
        same_origin = (
            parsed_origin.scheme in {'http', 'https'}
            and parsed_origin.hostname == request.host.split(':')[0]
        )
    if not valid_csrf_token(token) and not same_origin:
        app.logger.warning(
            'Rejected request with invalid CSRF token: %s %s',
            request.method,
            request.path,
        )
        if request.is_json:
            return jsonify({'error': 'Invalid CSRF token'}), 403
        abort(403, description='Invalid or missing CSRF token.')
    return None


@app.after_request
def add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault(
        'Permissions-Policy',
        'camera=(), microphone=(), geolocation=()',
    )
    if APP_ENV == 'production':
        response.headers.setdefault(
            'Strict-Transport-Security',
            'max-age=31536000; includeSubDomains',
        )
        response.headers.setdefault(
            'Content-Security-Policy',
            "default-src 'self'; img-src 'self' data: https://www.gstatic.com; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
    return response


def subscription_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.is_authenticated and current_user.role == 'landlord' and not has_paid_subscription_access(current_user):
            flash('Your subscription is not active. Choose a plan to continue.', 'warning')
            return redirect(url_for('subscription_page'))
        return f(*args, **kwargs)
    return decorated_function


def has_paid_subscription_access(user):
    return user.has_active_subscription()


@app.before_request
def check_subscription_global():
    if session.get('is_super_admin') or not current_user.is_authenticated:
        return None
    if current_user.role != 'landlord' or has_paid_subscription_access(current_user):
        return None
    allowed_endpoints = {
        'admin.admin_login',
        'admin.admin_dashboard',
        'admin.admin_logout',
        'admin.toggle_landlord',
        'home',
        'login',
        'register',
        'google_login',
        'choose_role',
        'set_role',
        'reset_password',
        'subscription_page',
        'pay_subscription',
        'bank_subscription_payment',
        'subscription_callback',
        'logout',
    }
    if request.endpoint in allowed_endpoints:
        return None
    return redirect(url_for('subscription_page'))

@app.before_request
def enforce_maintenance_mode():
    is_super_admin = session.get('is_super_admin') and not current_user.is_authenticated
    if not is_maintenance_on() or is_super_admin:
        return None
    if request.path.startswith('/admin'):
        return None
    if request.endpoint in {
        'login', 'logout', 'register', 'google_login', 'static',
        'mpesa_callback', 'subscription_callback',
    }:
        return None
    return render_template('maintenance.html'), 503

# ==================== MODELS ====================
class MaintenanceSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(150), unique=True, nullable=False)
    password = db.Column(db.String(150), nullable=False)
    role = db.Column(db.String(50), nullable=False, default='pending')
    name = db.Column(db.String(100))
    contact_number = db.Column(db.String(30))
    phone_verified = db.Column(db.Boolean, default=False)
    must_change_password = db.Column(db.Boolean, default=False)
    password_reset_token = db.Column(db.String(255), nullable=True)
    password_reset_expires = db.Column(db.DateTime, nullable=True)
    landlord_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    tenants = db.relationship('User', backref=db.backref('landlord', remote_side=[id]), foreign_keys=[landlord_id])
    mpesa_till = db.Column(db.String(20), nullable=True)
    mpesa_type = db.Column(db.String(20), nullable=True)
    account_number = db.Column(db.String(100), nullable=True)
    bank_name = db.Column(db.String(100), nullable=True)
    is_landlord = db.Column(db.Boolean, default=False)
    subscription_status = db.Column(db.String(20), default='trial')
    subscription_plan = db.Column(db.String(20), default='basic')
    subscription_expiry = db.Column(db.DateTime, nullable=True)
    subscription_admin_updated_at = db.Column(db.DateTime, nullable=True)
    trial_ends_at = db.Column(db.DateTime, default=lambda: datetime.utcnow() + timedelta(days=14))
    archived_at = db.Column(db.DateTime, nullable=True)

    @property
    def is_active(self):
        return self.archived_at is None

    def has_active_subscription(self):
        if self.archived_at:
            return False
        if self.role == 'admin':
            return True
        if not self.is_landlord:
            return True
        if self.subscription_status == 'trial' and self.trial_ends_at and self.trial_ends_at > datetime.utcnow():
            return True
        if self.subscription_status == 'active' and self.subscription_expiry and self.subscription_expiry > datetime.utcnow():
            return True
        return False

    def room_count(self):
        return Room.query.join(Property).filter(
            Property.landlord_id == self.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
        ).count()

    def can_add_more_rooms(self, additional_rooms=1):
        if not self.has_active_subscription():
            return False
        if self.subscription_plan == 'pro':
            return True
        return self.room_count() + additional_rooms <= 20

    def subscription_deadline(self):
        if self.role == 'admin':
            return None
        if self.is_landlord:
            if self.subscription_status == 'active' and self.subscription_expiry:
                return self.subscription_expiry
            if self.trial_ends_at:
                return self.trial_ends_at
        return None

    def subscription_countdown(self):
        return get_countdown_parts(self.subscription_deadline())

    def days_remaining(self):
        end_date = self.subscription_deadline()
        if not end_date:
            return 0
        delta = end_date - datetime.utcnow()
        return max(0, delta.days)

# Keep imports from admin.py attached to this instance when started with
# `python app.py`, where this module is named `__main__`.
sys.modules.setdefault('app', sys.modules[__name__])
from admin import admin_bp, admin_credentials_valid
app.register_blueprint(admin_bp)

class Property(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    location = db.Column(db.String(200), nullable=False)
    property_type = db.Column(db.String(50), nullable=True)
    landlord_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    archived_at = db.Column(db.DateTime, nullable=True)
    landlord = db.relationship('User', backref='properties')

class Room(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_number = db.Column(db.String(20), nullable=False)
    room_type = db.Column(db.String(50), nullable=True)
    rent_amount = db.Column(db.Numeric(12, 2), nullable=False)
    is_occupied = db.Column(db.Boolean, default=False)
    property_id = db.Column(db.Integer, db.ForeignKey('property.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    assigned_date = db.Column(db.Date, nullable=True)
    archived_at = db.Column(db.DateTime, nullable=True)
    property = db.relationship('Property', backref='rooms')
    tenant = db.relationship('User', backref='room', foreign_keys=[tenant_id])

class RoomRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending')
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    room = db.relationship('Room', backref='requests')
    tenant = db.relationship('User', backref='room_requests', foreign_keys=[tenant_id])
    __table_args__ = (db.UniqueConstraint('room_id', 'tenant_id', name='unique_room_request_per_tenant'),)

class MaintenanceRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='open')
    priority = db.Column(db.String(20), nullable=False, default='normal')
    photo_path = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    room = db.relationship('Room', backref='maintenance_requests')
    tenant = db.relationship('User', backref='maintenance_requests', foreign_keys=[tenant_id])

class PaymentReminder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    month = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    channel = db.Column(db.String(20), nullable=False, default='manual')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    room = db.relationship('Room', backref='payment_reminders')
    tenant = db.relationship('User', backref='payment_reminders', foreign_keys=[tenant_id])

def reject_pending_room_requests(room_id=None, tenant_id=None, except_request_id=None):
    filters = [RoomRequest.status == 'pending']
    criteria = []
    if room_id is not None:
        criteria.append(RoomRequest.room_id == room_id)
    if tenant_id is not None:
        criteria.append(RoomRequest.tenant_id == tenant_id)
    if not criteria:
        return
    filters.append(or_(*criteria))
    if except_request_id is not None:
        filters.append(RoomRequest.id != except_request_id)
    for room_request in RoomRequest.query.filter(*filters).all():
        room_request.status = 'rejected'

class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    month = db.Column(db.String(20), nullable=False)
    date_paid = db.Column(db.DateTime, default=db.func.current_timestamp())
    mpesa_code = db.Column(db.String(50), nullable=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    room = db.relationship('Room', backref='payments')
    tenant = db.relationship('User', backref='payments', foreign_keys=[tenant_id])
    reversal = db.relationship(
        'PaymentReversal',
        back_populates='payment',
        uselist=False,
        lazy='joined',
    )


class PaymentProof(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    month = db.Column(db.String(20), nullable=False)
    reference = db.Column(db.String(100), nullable=True)
    message = db.Column(db.Text, nullable=True)
    image_path = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='pending')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    room = db.relationship('Room', backref='payment_proofs')
    tenant = db.relationship('User', foreign_keys=[tenant_id], backref='payment_proofs')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])


class TenantNotification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    category = db.Column(db.String(30), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    read_at = db.Column(db.DateTime, nullable=True)
    tenant = db.relationship('User', foreign_keys=[tenant_id], backref='notifications')


class PaymentAttempt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    checkout_request_id = db.Column(db.String(100), unique=True, nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    month = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    cancelled = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    room = db.relationship('Room', backref='payment_attempts')
    tenant = db.relationship('User', backref='payment_attempts', foreign_keys=[tenant_id])

class WaterBill(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    units_used = db.Column(db.Numeric(12, 3), nullable=False)
    rate_per_unit = db.Column(db.Numeric(12, 2), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    month = db.Column(db.String(20), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    room = db.relationship('Room', backref='water_bills')
    tenant = db.relationship('User', backref='water_bills', foreign_keys=[tenant_id])
    __table_args__ = (db.UniqueConstraint('room_id', 'month', name='unique_water_bill_per_room_month'),)

class PendingBill(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    note = db.Column(db.String(250), nullable=True)
    month = db.Column(db.String(20), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    is_paid = db.Column(db.Boolean, default=False)
    room = db.relationship('Room', backref='pending_bills')
    tenant = db.relationship('User', backref='pending_bills', foreign_keys=[tenant_id])
    __table_args__ = (db.UniqueConstraint('room_id', 'month', 'title', name='unique_pending_bill_per_room_month_title'),)

class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    admin_email = db.Column(db.String(150), nullable=False)
    action = db.Column(db.String(80), nullable=False)
    target_email = db.Column(db.String(150), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class SubscriptionPaymentAttempt(db.Model):
    checkout_request_id = db.Column(db.String(100), primary_key=True)
    merchant_request_id = db.Column(db.String(100), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    plan = db.Column(db.String(20), nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    processed_at = db.Column(db.DateTime, nullable=True)
    outcome = db.Column(db.String(20), nullable=False, default='pending')


class BankSubscriptionPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    plan = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    reference = db.Column(db.String(150), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending')
    submitted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by = db.Column(db.String(150), nullable=True)
    user = db.relationship('User', foreign_keys=[user_id])


class RegistrationPhoneChallenge(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.String(64), unique=True, nullable=False)
    email = db.Column(db.String(150), nullable=False)
    phone = db.Column(db.String(30), nullable=False)
    code_digest = db.Column(db.String(64), nullable=False)
    sent_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    consumed_at = db.Column(db.DateTime, nullable=True)


class PaymentReversal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(
        db.Integer,
        db.ForeignKey('payment.id'),
        nullable=False,
    )
    reversed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    reason = db.Column(db.String(255), nullable=False)
    reversed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('payment_id', name='uq_payment_reversal_payment_id'),
    )

    payment = db.relationship('Payment', back_populates='reversal')
    reversed_by = db.relationship('User')


def create_tenant_notification(tenant_id, category, title, message):
    db.session.add(TenantNotification(
        tenant_id=tenant_id,
        category=category,
        title=title,
        message=message,
    ))


def send_email(to_email, subject, body):
    host = os.getenv('SMTP_HOST', '').strip()
    if not host or not to_email:
        return False
    port = int(os.getenv('SMTP_PORT', '587'))
    username = os.getenv('SMTP_USERNAME', '')
    password = os.getenv('SMTP_PASSWORD', '')
    sender = os.getenv('SMTP_FROM', username or 'no-reply@bomamanager.local')
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = sender
    message['To'] = to_email
    message.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            smtp.ehlo()
            if os.getenv('SMTP_USE_TLS', '1') == '1':
                smtp.starttls()
                smtp.ehlo()
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
        return True
    except (OSError, smtplib.SMTPException):
        app.logger.exception('Could not send email to %s', to_email)
        return False


def send_sms(phone, message):
    api_key = os.getenv('AFRICASTALKING_API_KEY', '').strip()
    username = os.getenv('AFRICASTALKING_USERNAME', '').strip()
    if not api_key or not username or not phone:
        return False
    try:
        import africastalking
        africastalking.initialize(username, api_key)
        africastalking.SMS.send(message=message, recipients=[phone])
        return True
    except ImportError:
        app.logger.warning('Africa\'s Talking SDK is not installed')
        return False
    except (ValueError, RuntimeError, OSError):
        app.logger.exception('Could not send SMS to %s', phone)
        return False


# ==================== HELPERS ====================
def ensure_user_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('user')}
    additions = {
        'phone_verified': (db.Boolean(), 'FALSE'),
        'must_change_password': (db.Boolean(), 'FALSE'),
        'password_reset_token': (db.String(255), None),
        'password_reset_expires': (db.DateTime(), None),
        'mpesa_till': (db.String(20), None),
        'mpesa_type': (db.String(20), None),
        'account_number': (db.String(100), None),
        'bank_name': (db.String(100), None),
        'is_landlord': (db.Boolean(), 'FALSE'),
        'subscription_status': (db.String(20), "'trial'"),
        'subscription_plan': (db.String(20), "'basic'"),
        'subscription_expiry': (db.DateTime(), None),
        'subscription_admin_updated_at': (db.DateTime(), None),
        'trial_ends_at': (db.DateTime(), None),
    }
    with db.engine.begin() as connection:
        preparer = connection.dialect.identifier_preparer
        table_name = preparer.quote(User.__tablename__)
        for name, (column_type, default) in additions.items():
            if name not in columns:
                column_name = preparer.quote(name)
                compiled_type = column_type.compile(dialect=connection.dialect)
                default_sql = f' DEFAULT {default}' if default else ''
                connection.exec_driver_sql(
                    f'ALTER TABLE {table_name} ADD COLUMN {column_name} {compiled_type}{default_sql}'
                )
        connection.execute(
            User.__table__.update().where(
                User.trial_ends_at.is_(None),
                User.is_landlord.is_(True),
            ).values(trial_ends_at=datetime.utcnow() + timedelta(days=14))
        )

def ensure_property_columns():
    property_columns = {column['name'] for column in inspect(db.engine).get_columns('property')}
    room_columns = {column['name'] for column in inspect(db.engine).get_columns('room')}
    additions = {
        'property_type': 'VARCHAR(50)',
    }
    room_additions = {
        'room_type': 'VARCHAR(50)',
    }
    with db.engine.begin() as connection:
        for name, column_type in additions.items():
            if name not in property_columns:
                connection.exec_driver_sql(f'ALTER TABLE property ADD COLUMN {name} {column_type}')
        for name, column_type in room_additions.items():
            if name not in room_columns:
                connection.exec_driver_sql(f'ALTER TABLE room ADD COLUMN {name} {column_type}')

def ensure_maintenance_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('maintenance_request')}
    additions = {
        'priority': "VARCHAR(20) NOT NULL DEFAULT 'normal'",
        'photo_path': 'VARCHAR(255)',
    }
    with db.engine.begin() as connection:
        for name, column_type in additions.items():
            if name not in columns:
                connection.exec_driver_sql(
                    f'ALTER TABLE maintenance_request ADD COLUMN {name} {column_type}'
                )


def initialize_database():
    db.create_all()
    ensure_user_columns()
    ensure_property_columns()
    ensure_maintenance_columns()


with app.app_context():
    initialize_database()


@app.context_processor
def inject_pending_payment_proof_count():
    pending_count = 0
    unread_notification_count = 0
    if current_user.is_authenticated and current_user.role == 'landlord':
        pending_count = PaymentProof.query.join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
            PaymentProof.status == 'pending',
        ).count()
    elif current_user.is_authenticated and current_user.role == 'tenant':
        unread_notification_count = TenantNotification.query.filter_by(
            tenant_id=current_user.id,
            read_at=None,
        ).count()
    return {
        'pending_payment_proof_count': pending_count,
        'unread_notification_count': unread_notification_count,
    }


def generate_room_numbers(room_type, room_count, prefix=None, start_number=1):
    room_type = room_type or 'Room'
    prefix_map = {
        'Single Room': 'SR',
        'Bedsitter': 'BS',
        'One Bedroom': '1BR',
        'Two Bedroom': '2BR',
        'Three Bedroom': '3BR',
        'Studio': 'ST',
        'Apartment': 'APT',
        'Hostel': 'H',
        'Townhouse': 'TH',
        'Commercial Space': 'COM',
        'Air BnB': 'BnB'  
    }
    raw_prefix = (prefix or prefix_map.get(room_type, room_type[:2].upper())).strip().upper()
    start = max(1, int(start_number or 1))
    count = max(1, int(room_count or 1))
    room_numbers = []
    for index in range(start, start + count):
        room_numbers.append(f'{raw_prefix}-{index:02d}')
    return room_numbers


def suggest_next_room_number(property_id):
    room_numbers = [
        room_number
        for (room_number,) in Room.query.with_entities(Room.room_number)
        .filter_by(property_id=property_id)
        .order_by(Room.id.desc())
        .all()
    ]
    latest_numbered_room = None
    for room_number in room_numbers:
        latest_numbered_room = re.fullmatch(r'(.*?)(\d+)', room_number or '')
        if latest_numbered_room:
            break
    if latest_numbered_room:
        prefix, suffix = latest_numbered_room.groups()
        matching_numbers = []
        for room_number in room_numbers:
            match = re.fullmatch(r'(.*?)(\d+)', room_number or '')
            if match and match.group(1).casefold() == prefix.casefold():
                matching_numbers.append(int(match.group(2)))
        next_number = max(matching_numbers, default=int(suffix)) + 1
        return f'{prefix}{next_number:0{len(suffix)}d}'
    return f'Room {len(room_numbers) + 1}'


def format_phone(phone):
    return format_kenyan_phone(phone)


def decimal_money(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal('0')


def valid_callback_url(callback_url):
    try:
        parsed_url = urlsplit(callback_url or '')
        return (
            parsed_url.scheme == 'https'
            and bool(parsed_url.hostname)
            and 'your-public-domain.example' not in parsed_url.hostname
        )
    except (TypeError, ValueError):
        return False


def get_countdown_parts(target_datetime):
    if not target_datetime:
        return {
            'days': 0,
            'hours': 0,
            'minutes': 0,
            'seconds': 0,
            'total_seconds': 0,
            'is_expired': True,
            'text': '00d 00h 00m 00s'
        }

    now = datetime.utcnow()
    delta = target_datetime - now
    total_seconds = max(0, int(delta.total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)

    return {
        'days': days,
        'hours': hours,
        'minutes': minutes,
        'seconds': seconds,
        'total_seconds': total_seconds,
        'is_expired': target_datetime <= now,
        'text': f'{days:02d}d {hours:02d}h {minutes:02d}m {seconds:02d}s'
    }


def get_billing_period(room, today=None):
    if not room.assigned_date:
        return None
    today = today or date.today()

    months_since_assignment = ((today.year - room.assigned_date.year) * 12 +
                               today.month - room.assigned_date.month)
    months_since_assignment = max(0, months_since_assignment)
    period_start = add_months(room.assigned_date, months_since_assignment)
    if period_start > today:
        period_start = add_months(room.assigned_date, months_since_assignment - 1)
    period_end = add_months(period_start, 1) - timedelta(days=1)
    due_at = datetime.combine(period_end, datetime.max.time())
    return {
        'key': period_start.isoformat(),
        'label': f'{period_start.strftime("%d %b %Y")} - {period_end.strftime("%d %b %Y")}',
        'end_date': period_end,
        'due_at': due_at
    }

def add_months(start_date, months):
    month_index = start_date.month - 1 + months
    year = start_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)

def get_payment_summary(room, period_key):
    water_bill = WaterBill.query.filter_by(room_id=room.id, month=period_key).first()
    water_amount = decimal_money(water_bill.amount if water_bill else 0)
    pending_bills = PendingBill.query.filter_by(room_id=room.id, month=period_key).all()
    pending_total = sum((decimal_money(b.amount) for b in pending_bills), Decimal('0'))
    total_amount = decimal_money(room.rent_amount) + water_amount + pending_total
    total_paid = decimal_money(
        db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0))
        .filter(
            Payment.room_id == room.id,
            Payment.month == period_key,
            ~Payment.reversal.has(),
        )
        .scalar()
    )
    return {
        'water_bill': water_bill,
        'pending_bills': pending_bills,
        'pending_total': pending_total,
        'total_amount': total_amount,
        'total_paid': total_paid,
        'balance': max(0, total_amount - total_paid),
    }


def get_active_room(room_id):
    return Room.query.join(Property).filter(
        Room.id == room_id,
        Room.archived_at.is_(None),
        Property.archived_at.is_(None),
    ).first_or_404()


def normalize_kenyan_phone(value):
    cleaned = re.sub(r'[^\d+]', '', (value or '').strip())
    if not cleaned:
        return None
    if cleaned.startswith('00'):
        cleaned = cleaned[2:]
    if cleaned.startswith('+'):
        cleaned = cleaned[1:]
    digits = cleaned
    if digits.startswith('254') and len(digits) == 12 and digits.isdigit():
        return '+' + digits
    if digits.startswith('0') and len(digits) == 10 and digits.isdigit():
        return '+254' + digits[1:]
    if digits.isdigit() and len(digits) == 9 and digits[0] in {'1', '7'}:
        return '+254' + digits
    return None


def format_kenyan_phone(phone):
    normalized = normalize_kenyan_phone(phone)
    return normalized[1:] if normalized else None


# ==================== AUTH ROUTES ====================
@app.route('/admin/toggle-maintenance', methods=['POST'])
def toggle_maintenance():
    if not session.get('is_super_admin'):
        return "Unauthorized", 403
    session['role'] = 'super_admin'
    current = is_maintenance_on()
    set_maintenance(not current)
    return redirect(url_for('admin.admin_dashboard'))

@app.route('/admin/maintenance-status')
def maintenance_status():
    return {"maintenance": is_maintenance_on()}


@app.route('/health')
def health():
    try:
        db.session.execute(db.text('SELECT 1'))
        return jsonify({'status': 'ok'})
    except SQLAlchemyError:
        app.logger.exception('Health check database query failed')
        return jsonify({'status': 'error'}), 503

@app.route('/')
def home():
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        if is_rate_limited(f'login:{request.remote_addr}:{email}', limit=8):
            flash('Too many login attempts. Try again later.')
            return render_template('login.html')
        if admin_credentials_valid(email, password):
            logout_user()
            session['is_super_admin'] = True
            session['role'] = 'super_admin'
            session['admin_email'] = email
            return redirect(url_for('admin.admin_dashboard'))
        user = User.query.filter_by(email=email).first()
        if user and bcrypt.check_password_hash(user.password, password):
            session.pop('is_super_admin', None)
            session.pop('role', None)
            session.pop('admin_email', None)
            login_user(user)
            if user.must_change_password:
                return redirect(url_for('reset_password'))
            if user.role == 'pending':
                return redirect(url_for('choose_role'))
            return redirect(url_for('dashboard'))
        else:
            flash('Invalid email or password')
    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    landlords = User.query.filter_by(role='landlord', archived_at=None).all()
    google_registration = session.get('pending_google_registration')
    if request.method == 'POST':
        if google_registration:
            name = google_registration['name']
            email = google_registration['email'].strip().lower()
            password = request.form.get('password', '')
            role = request.form.get('role', '')
            landlord_id = request.form.get('landlord_id') if role == 'tenant' else None
        else:
            name = request.form.get('name', '').strip()
            email = request.form.get('email', '').strip().lower()
            password = request.form.get('password', '')
            role = request.form.get('role', '')
            landlord_id = request.form.get('landlord_id') if role == 'tenant' else None
        phone_input = request.form.get('phone', '').strip()
        normalized_phone = normalize_kenyan_phone(phone_input)

        form_values = {
            'name': name,
            'email': email,
            'role': role,
            'landlord_id': landlord_id or '',
            'phone': phone_input,
        }

        if not name or not email or not phone_input or (not google_registration and not password) or role not in {'landlord', 'tenant'}:
            flash('Complete all required account details.')
            return render_template(
                'register.html', landlords=landlords, google_registration=bool(google_registration),
                form_values=form_values,
            )
        if not normalized_phone:
            flash('Enter a valid Kenyan phone number, such as 07XXXXXXXX or 01XXXXXXXX.')
            return render_template(
                'register.html', landlords=landlords, google_registration=bool(google_registration),
                form_values=form_values,
            )
        if not google_registration and not password_is_strong(password):
            flash('Password must contain at least 8 characters, including uppercase, lowercase, and a number.')
            return render_template(
                'register.html', landlords=landlords, google_registration=False,
                form_values=form_values,
            )
        if not google_registration and password != request.form.get('confirm_password', ''):
            flash('Passwords do not match.')
            return render_template(
                'register.html', landlords=landlords, google_registration=bool(google_registration),
                form_values=form_values,
            )
        if role == 'tenant':
            try:
                landlord_id = int(landlord_id)
            except (TypeError, ValueError):
                landlord_id = None
            if landlord_id is not None and not 1 <= landlord_id <= 2147483647:
                landlord_id = None
            landlord = User.query.filter_by(
                id=landlord_id,
                role='landlord',
                archived_at=None,
            ).first() if landlord_id else None
            if not landlord:
                flash('Select a valid landlord.')
                return render_template(
                    'register.html', landlords=landlords, google_registration=bool(google_registration),
                    form_values=form_values,
                )
        if User.query.filter_by(email=email).first():
            flash('Email already exists.')
            return render_template(
                'register.html', landlords=landlords, google_registration=bool(google_registration),
                form_values=form_values,
            )

        password_to_hash = secrets.token_urlsafe(32) if google_registration else password
        hashed_pw = bcrypt.generate_password_hash(password_to_hash).decode('utf-8')
        user = User(
            email=email,
            password=hashed_pw,
            role=role,
            is_landlord=(role == 'landlord'),
            landlord_id=landlord_id if landlord_id else None,
            name=name,
            contact_number=normalized_phone,
        )
        db.session.add(user)
        db.session.commit()
        session.pop('pending_google_registration', None)
        session.pop('is_super_admin', None)
        session.pop('role', None)
        session.pop('admin_email', None)
        login_user(user)
        flash('Account created successfully!')
        return redirect(url_for('dashboard'))
    form_values = google_registration or {}
    return render_template(
        'register.html',
        landlords=landlords,
        google_registration=bool(google_registration),
        form_values=form_values,
    )


@app.route("/google_login")
def google_login():
    if request.args.get('register') == 'true':
        session['google_registration_intent'] = True
    if not google.authorized:
        return redirect(url_for("google.login"))
    resp = google.get("/oauth2/v2/userinfo")
    if not resp.ok:
        flash("Google login failed")
        return redirect(url_for("login"))

    user_info = resp.json()
    email = user_info.get("email", "").strip().lower()
    name = user_info.get("name", "User")

    user = User.query.filter_by(email=email).first() if email else None

    if not user:
        if not email or not user_info.get('verified_email', False):
            flash('Google could not confirm this email address.')
            return redirect(url_for('login'))
        session['pending_google_registration'] = {'email': email, 'name': name}
        session.pop('google_registration_intent', None)
        return redirect(url_for('register'))

    session.pop('google_registration_intent', None)
    session.pop('pending_google_registration', None)

    session.pop('is_super_admin', None)
    session.pop('role', None)
    session.pop('admin_email', None)
    login_user(user)
    if user.role == 'pending':
        return redirect(url_for('choose_role'))

    flash('Logged in with Google!')
    return redirect(url_for('dashboard'))

@app.route('/reset_password', methods=['GET', 'POST'])
@login_required
def reset_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')

        if current_user.must_change_password and not bcrypt.check_password_hash(current_user.password, current_password):
            flash('The temporary password is incorrect. Please use the password provided by your landlord.')
            return render_template('reset_password.html')

        if not password_is_strong(new_password):
            flash('New password must contain at least 8 characters, including uppercase, lowercase, and a number.')
            return render_template('reset_password.html')

        if new_password != confirm_password:
            flash('Passwords do not match.')
            return render_template('reset_password.html')

        current_user.password = bcrypt.generate_password_hash(new_password).decode('utf-8')
        current_user.must_change_password = False
        db.session.commit()
        flash('Password updated successfully!')
        return redirect(url_for('dashboard'))

    return render_template('reset_password.html')

@app.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if is_rate_limited(f'reset:{request.remote_addr}:{email}', limit=5):
            flash('Too many password reset requests. Try again later.')
            return render_template('forgot_password.html')
        user = User.query.filter_by(email=email).first()
        if user:
            token_value = secrets.token_urlsafe(32)
            user.password_reset_token = sha256_token(token_value)
            user.password_reset_expires = utcnow() + timedelta(hours=1)
            db.session.commit()
            reset_url = url_for('reset_password_token', token=token_value, _external=True)
            send_email(
                user.email,
                'BomaManager password reset',
                f'Use this password reset link. It expires in one hour:\n{reset_url}',
            )
            flash('If an account exists for that email, reset instructions have been sent.')
        else:
            flash('If an account exists for that email, reset instructions have been sent.')
    return render_template('forgot_password.html')

@app.route('/reset_password_token', methods=['GET', 'POST'])
def reset_password_token():
    token = request.args.get('token') or request.form.get('token', '').strip()
    if request.method == 'POST':
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')
        if not token:
            flash('A reset token is required.')
            return render_template('reset_password_token.html', token=token)
        if not password_is_strong(new_password):
            flash('New password must contain at least 8 characters, including uppercase, lowercase, and a number.')
            return render_template('reset_password_token.html', token=token)
        if new_password != confirm_password:
            flash('Passwords do not match.')
            return render_template('reset_password_token.html', token=token)

        user = User.query.filter_by(password_reset_token=sha256_token(token)).first()
        if not user or not user.password_reset_expires or user.password_reset_expires < utcnow():
            flash('This reset token is invalid or expired.')
            return render_template('reset_password_token.html', token=token)

        user.password = bcrypt.generate_password_hash(new_password).decode('utf-8')
        user.password_reset_token = None
        user.password_reset_expires = None
        user.must_change_password = False
        db.session.commit()
        flash('Password reset successful. Please login with your new password.')
        return redirect(url_for('login'))

    return render_template('reset_password_token.html', token=token)

@app.route('/settings', methods=['GET','POST'])
@login_required
def settings():
    if current_user.role != 'landlord':
        return "Access Denied"
    if request.method == 'POST':
        mpesa_till = request.form.get('mpesa_till', '').strip()
        mpesa_type = request.form.get('mpesa_type', '').strip()
        bank_name = request.form.get('bank_name', '').strip()
        account_number = request.form.get('account_number', '').strip()
        if not mpesa_till and not account_number:
            flash('Add an M-Pesa destination or a bank account.')
            return render_template('settings.html')
        if mpesa_till and (mpesa_type not in {'till', 'paybill', 'send_money', 'pochi'} or not mpesa_till.isdigit()):
            flash('Choose a valid M-Pesa option and enter its number.')
            return render_template('settings.html')
        if account_number and not bank_name:
            flash('Enter the bank name for the bank account.')
            return render_template('settings.html')
        current_user.mpesa_till = mpesa_till or None
        current_user.mpesa_type = mpesa_type if mpesa_till else None
        current_user.bank_name = bank_name or None
        current_user.account_number = account_number or None
        db.session.commit()
        flash('Payout settings saved!')
        return redirect(url_for('dashboard'))
    return render_template('settings.html')

@app.route("/choose_role")
@login_required
def choose_role():
    if current_user.role!= 'pending':
        return redirect(url_for('dashboard'))
    return render_template('choose_role.html')

@app.route("/set_role/<role>", methods=['POST'])
@login_required
def set_role(role):
    if role not in ['landlord', 'tenant']:
        flash('Invalid role')
        return redirect(url_for('choose_role'))
    landlord = None
    if role == 'tenant':
        landlords = User.query.filter_by(
            role='landlord',
            archived_at=None,
        ).order_by(User.email).all()
        if request.method == 'GET':
            return render_template('choose_role.html', choosing_tenant=True, landlords=landlords)
        landlord_id = request.form.get('landlord_id')
        landlord = User.query.filter_by(
            id=landlord_id,
            role='landlord',
            archived_at=None,
        ).first() if landlord_id else None
        if not landlord:
            flash('Select a valid landlord to continue.')
            return render_template('choose_role.html', choosing_tenant=True, landlords=landlords)
    current_user.role = role
    current_user.is_landlord = (role == 'landlord')
    current_user.landlord_id = landlord.id if landlord else None
    db.session.commit()
    flash(f'Account setup complete! You are now a {role}.')
    return redirect(url_for('dashboard'))

# ==================== LANDLORD / TENANT LOGIC ====================
@app.route('/dashboard')
@login_required
@subscription_required
def dashboard():
    if current_user.role == 'pending':
        return redirect(url_for('choose_role'))
    if current_user.role == 'landlord':
        properties = Property.query.filter_by(
            landlord_id=current_user.id,
            archived_at=None,
        ).order_by(Property.name).all()
        rooms_by_property = {
            prop.id: sorted(
                (room for room in prop.rooms if room.archived_at is None),
                key=lambda room: (not bool(room.tenant), (room.room_number or '').casefold()),
            )
            for prop in properties
        }
        landlord_rooms = [
            room
            for prop in properties
            for room in rooms_by_property[prop.id]
        ]
        archived_properties = Property.query.filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_not(None),
        ).order_by(Property.name).all()
        archived_rooms = Room.query.join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_not(None),
        ).order_by(Property.name, Room.room_number).all()
        room_counts_by_property = {
            prop.id: {
                'occupied': sum(1 for room in rooms_by_property[prop.id] if room.tenant),
                'vacant': sum(1 for room in rooms_by_property[prop.id] if not room.tenant),
            }
            for prop in properties
        }
        tenants = User.query.filter_by(role='tenant', landlord_id=current_user.id).all()
        pending_payment_proofs = PaymentProof.query.join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
            PaymentProof.status == 'pending',
        ).order_by(PaymentProof.created_at.asc()).all()
        room_requests = RoomRequest.query.join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
            RoomRequest.status == 'pending',
        ).order_by(RoomRequest.requested_at.asc()).all()
        maintenance_attention_count = MaintenanceRequest.query.join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
            MaintenanceRequest.status.in_(('open', 'in_progress')),
        ).count()
        current_period_by_room = {room.id: get_billing_period(room) for room in landlord_rooms}
        period_keys = [period['key'] for period in current_period_by_room.values() if period]
        water_bills = {bill.room_id: bill for bill in WaterBill.query.filter(WaterBill.month.in_(period_keys)).all()} if period_keys else {}
        pending_bills_by_room = {bill.room_id: bill for bill in PendingBill.query.filter(PendingBill.month.in_(period_keys)).all()} if period_keys else {}
        payments_by_room = {
            room.id: get_payment_summary(room, current_period_by_room[room.id]['key'])
            for room in landlord_rooms
            if current_period_by_room[room.id]
        }
        room_ids = [room.id for room in landlord_rooms]
        recent_reminders = PaymentReminder.query.filter(
            PaymentReminder.room_id.in_(room_ids),
        ).order_by(PaymentReminder.created_at.desc()).limit(500).all() if room_ids else []
        latest_reminder_by_room = {}
        for reminder in recent_reminders:
            latest_reminder_by_room.setdefault((reminder.room_id, reminder.month), reminder)
        now = datetime.utcnow()
        month_start = datetime(now.year, now.month, 1)
        next_month = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1)
        total_month_collection = db.session.query(db.func.sum(Payment.amount)).join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            ~Payment.reversal.has(),
            Payment.date_paid >= month_start,
            Payment.date_paid < next_month,
        ).scalar() or 0
        total_rooms = len(landlord_rooms)
        occupied_rooms = sum(room.is_occupied for room in landlord_rooms)
        vacant_rooms = sum(1 for room in landlord_rooms if not room.tenant)
        rent_due_rooms = sum(
            1
            for room in landlord_rooms
            if room.tenant and (
                not payments_by_room.get(room.id)
                or payments_by_room[room.id]['balance'] > 0
            )
        )
        rent_followups = []
        for room in landlord_rooms:
            period = current_period_by_room.get(room.id)
            summary = payments_by_room.get(room.id)
            if room.tenant and period and summary and summary['balance'] > 0:
                rent_followups.append({
                    'room': room,
                    'period': period,
                    'balance': summary['balance'],
                    'is_due': period['due_at'] <= now,
                    'reminder': latest_reminder_by_room.get((room.id, period['key'])),
                    'message': (
                        f"Hello {room.tenant.name or room.tenant.email}, a friendly reminder "
                        f"that Ksh {summary['balance']:.2f} is outstanding for Room "
                        f"{room.room_number} at {room.property.name} "
                        f"({period['label']}). Please let me know when payment is complete. "
                        "Thank you."
                    ),
                })
        rent_followups.sort(key=lambda item: item['balance'], reverse=True)
        maintenance_followups = MaintenanceRequest.query.join(Room).join(Property).filter(
            Property.landlord_id == current_user.id,
            Property.archived_at.is_(None),
            Room.archived_at.is_(None),
            MaintenanceRequest.status.in_(('open', 'in_progress')),
        ).order_by(MaintenanceRequest.created_at.asc()).all()
        priority_order = {'urgent': 0, 'high': 1, 'normal': 2, 'low': 3}
        maintenance_followups.sort(
            key=lambda item: (
                priority_order.get(item.priority, 2),
                item.created_at,
            )
        )
        attention_by_room = {}
        for room in landlord_rooms:
            room_attention = []
            period = current_period_by_room.get(room.id)
            summary = payments_by_room.get(room.id)
            if (
                room.tenant
                and period
                and summary
                and summary['balance'] > 0
            ):
                room_attention.append({
                    'kind': 'rent',
                    'label': 'Rent payment overdue' if period['due_at'] <= now else 'Rent balance outstanding',
                    'detail': f"Ksh {summary['balance']:.2f} remains for {period['label']}",
                })
            room_attention.extend(
                {
                    'kind': 'payment-proof',
                    'label': 'Payment proof needs review',
                    'detail': f"Ksh {proof.amount:.2f} submitted for {proof.month}",
                }
                for proof in pending_payment_proofs
                if proof.room_id == room.id
            )
            room_attention.extend(
                {
                    'kind': 'maintenance',
                    'label': f'{item.priority.title()} maintenance request',
                    'detail': item.title,
                }
                for item in maintenance_followups
                if item.room_id == room.id
            )
            if room_attention:
                attention_by_room[room.id] = room_attention
        attention_items = []
        for item in maintenance_followups:
            priority = priority_order.get(item.priority, 2)
            attention_items.append({
                'kind': 'maintenance',
                'priority': 0 if priority == 0 else 2 if priority == 1 else 4 if priority == 2 else 5,
                'sort_at': item.created_at,
                'request': item,
            })
        for proof in pending_payment_proofs:
            attention_items.append({
                'kind': 'payment_proof',
                'priority': 0,
                'sort_at': proof.created_at,
                'proof': proof,
            })
        for item in rent_followups:
            attention_items.append({
                'kind': 'rent',
                'priority': 1 if item['is_due'] else 3,
                'sort_at': item['period']['due_at'],
                'followup': item,
            })
        for room_request in room_requests:
            attention_items.append({
                'kind': 'application',
                'priority': 3,
                'sort_at': room_request.requested_at,
                'request': room_request,
            })
        for room in landlord_rooms:
            if not room.tenant:
                attention_items.append({
                    'kind': 'vacancy',
                    'priority': 6,
                    'sort_at': datetime.max,
                    'room': room,
                })
        attention_items.sort(key=lambda item: (
            item['priority'],
            item['sort_at'],
            item.get('room').property.name.lower() if item.get('room') else '',
        ))
        paid_rooms = sum(
            1
            for room in landlord_rooms
            if room.tenant
            and payments_by_room.get(room.id)
            and payments_by_room[room.id]['balance'] == 0
        )
        subscription_deadline = current_user.subscription_deadline()
        subscription_countdown = get_countdown_parts(subscription_deadline)
        attention_count = len(attention_items)
        return render_template(
            'dashboard.html',
            properties=properties,
            archived_properties=archived_properties,
            archived_rooms=archived_rooms,
            rooms_by_property=rooms_by_property,
            room_counts_by_property=room_counts_by_property,
            attention_by_room=attention_by_room,
            tenants=tenants,
            room_requests=room_requests,
            pending_payment_proofs=pending_payment_proofs,
            maintenance_attention_count=maintenance_attention_count,
            maintenance_followups=maintenance_followups,
            attention_items=attention_items,
            rent_followups=rent_followups,
            attention_count=attention_count,
            vacant_rooms=vacant_rooms,
            rent_due_rooms=rent_due_rooms,
            paid_rooms=paid_rooms,
            room=None,
            payment_status=None,
            water_bills=water_bills,
            pending_bills_by_room=pending_bills_by_room,
            payments_by_room=payments_by_room,
            current_period_by_room=current_period_by_room,
            total_month_collection=total_month_collection,
            total_rooms=total_rooms,
            occupied_rooms=occupied_rooms,
            current_month_label=datetime.now().strftime('%B %Y'),
            subscription_deadline=subscription_deadline,
            subscription_countdown=subscription_countdown,
        )
    else:
        properties = None
        room = None
        payment_progress = 0
        payment_status = "No room assigned yet"
        water_bill = None
        total_amount = 0
        total_paid = 0
        balance = 0
        paid = False
        current_period = None
        rent_due_countdown = None
        rent_due_target = None
        room = Room.query.join(Property).filter(
            Room.tenant_id == current_user.id,
            Room.archived_at.is_(None),
            Property.archived_at.is_(None),
        ).first()
        if room:
            current_period = get_billing_period(room)
            period_key = current_period['key'] if current_period else None
            summary = get_payment_summary(room, period_key) if period_key else {'water_bill': None, 'total_amount': 0, 'total_paid': 0, 'balance': 0}
            paid = summary['total_paid'] >= summary['total_amount'] if period_key else False
            water_bill = summary['water_bill']
            total_amount = summary['total_amount']
            total_paid = summary['total_paid']
            balance = summary['balance']
            payment_progress = (
                min(100, max(0, int(total_paid / total_amount * 100)))
                if total_amount > 0 else 0
            )
            payment_status = f"Room: {room.room_number} | Property: {room.property.name}"
            rent_due_target = current_period['due_at'] if current_period else None
            rent_due_countdown = get_countdown_parts(rent_due_target) if rent_due_target else None
    tenant_notifications = []
    if current_user.role == 'tenant':
        tenant_notifications = TenantNotification.query.filter_by(
            tenant_id=current_user.id,
            read_at=None,
        ).order_by(TenantNotification.created_at.desc()).all()
    landlord = current_user.landlord if current_user.role == 'tenant' else None
    if landlord and landlord.archived_at is not None:
        landlord = None
    available_rooms = []
    room_request_by_room = {}
    room_request_counts = {}
    my_room_requests = []
    if landlord:
        my_room_requests = RoomRequest.query.filter_by(tenant_id=current_user.id).order_by(
            RoomRequest.requested_at.desc()
        ).all()
        if not room:
            available_rooms = Room.query.join(Property).filter(
                Property.landlord_id == landlord.id,
                Property.archived_at.is_(None),
                Room.archived_at.is_(None),
                Room.is_occupied.is_(False),
                Room.tenant_id.is_(None),
            ).order_by(Property.name, Room.room_number).all()
            room_request_by_room = {
                room_request.room_id: room_request
                for room_request in my_room_requests
                if room_request.status == 'pending'
            }
            room_request_counts = dict(
                db.session.query(RoomRequest.room_id, db.func.count(RoomRequest.id))
                .join(Room)
                .join(Property)
                .filter(
                    Property.landlord_id == landlord.id,
                    RoomRequest.status == 'pending',
                )
                .group_by(RoomRequest.room_id)
                .all()
            )
    return render_template(
        'dashboard.html',
        properties=properties,
        room=room,
        payment_status=payment_status,
        water_bill=water_bill,
        total_amount=total_amount,
        total_paid=total_paid,
        balance=balance,
        paid=paid,
        current_period=current_period,
        landlord=landlord,
        rent_due_target=rent_due_target,
        rent_due_countdown=rent_due_countdown,
        available_rooms=available_rooms,
        room_request_by_room=room_request_by_room,
        room_request_counts=room_request_counts,
        my_room_requests=my_room_requests,
        tenant_notifications=tenant_notifications,
        payment_progress=payment_progress,
    )


@app.route('/rooms/<int:room_id>/workspace')
@login_required
@subscription_required
def room_workspace(room_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Property.landlord_id == current_user.id,
        Property.archived_at.is_(None),
        Room.archived_at.is_(None),
    ).first_or_404()
    current_period = get_billing_period(room)
    summary = get_payment_summary(room, current_period['key']) if current_period else None
    payments = Payment.query.filter_by(room_id=room.id).order_by(
        Payment.date_paid.desc()
    ).limit(100).all()
    payment_proofs = PaymentProof.query.filter_by(room_id=room.id).order_by(
        PaymentProof.created_at.desc()
    ).all()
    water_bills = WaterBill.query.filter_by(room_id=room.id).order_by(
        WaterBill.month.desc()
    ).all()
    pending_bills = PendingBill.query.filter_by(room_id=room.id).order_by(
        PendingBill.month.desc(),
        PendingBill.created_at.desc(),
    ).all()
    maintenance_requests = MaintenanceRequest.query.filter_by(
        room_id=room.id,
    ).order_by(MaintenanceRequest.created_at.desc()).all()
    reminders = PaymentReminder.query.filter_by(room_id=room.id).order_by(
        PaymentReminder.created_at.desc()
    ).limit(50).all()
    room_requests = RoomRequest.query.filter_by(room_id=room.id).order_by(
        RoomRequest.requested_at.desc()
    ).all()
    room_attention = []
    if current_period and summary and summary['balance'] > 0:
        if current_period['due_at'] <= datetime.utcnow():
            room_attention.append('Rent is past due for the current billing period.')
        else:
            room_attention.append('A rent balance remains for the current billing period.')
    if any(proof.status == 'pending' for proof in payment_proofs):
        room_attention.append('A tenant payment proof is waiting for review.')
    if any(item.status in {'open', 'in_progress'} for item in maintenance_requests):
        room_attention.append('There are maintenance requests that still need follow-up.')
    return render_template(
        'room_workspace.html',
        room=room,
        current_period=current_period,
        summary=summary,
        room_attention=room_attention,
        payments=payments,
        payment_proofs=payment_proofs,
        water_bills=water_bills,
        pending_bills=pending_bills,
        maintenance_requests=maintenance_requests,
        reminders=reminders,
        room_requests=room_requests,
    )

@app.route('/my-properties')
@login_required
@subscription_required
def my_properties():
    if current_user.role != 'landlord':
        return "Access Denied", 403

    properties = Property.query.filter_by(
        landlord_id=current_user.id,
    ).order_by(Property.location.asc(), Property.name.asc()).all()
    has_location = 'location' in request.args
    selected_location = request.args.get('location', '')
    location_groups = {}
    room_details = {}

    for prop in properties:
        location_key = prop.location or ''
        group = location_groups.setdefault(location_key, {
            'location': location_key,
            'label': location_key or 'Location not set',
            'property_count': 0,
            'room_count': 0,
            'occupied_count': 0,
            'vacant_count': 0,
            'paid_count': 0,
            'outstanding_total': 0,
        })
        group['property_count'] += 1
        for room in prop.rooms:
            if room.archived_at is not None:
                continue
            period = get_billing_period(room) if room.tenant else None
            summary = get_payment_summary(room, period['key']) if period else None
            is_occupied = bool(room.tenant)
            is_paid = bool(summary and summary['balance'] <= 0)
            group['room_count'] += 1
            if is_occupied:
                group['occupied_count'] += 1
                if is_paid:
                    group['paid_count'] += 1
                elif summary:
                    group['outstanding_total'] += summary['balance']
            else:
                group['vacant_count'] += 1
            room_details[room.id] = {
                'period': period,
                'summary': summary,
                'is_paid': is_paid,
                'water_bill': summary['water_bill'] if summary else None,
            }

    if has_location:
        selected_properties = [
            prop for prop in properties
            if (prop.location or '') == selected_location
        ]
        if not selected_properties:
            abort(404)
        active_group = location_groups[selected_location]
    else:
        selected_properties = []
        active_group = None

    return render_template(
        'my_properties.html',
        location_groups=sorted(
            location_groups.values(),
            key=lambda group: group['label'].casefold(),
        ),
        selected_location=selected_location,
        active_group=active_group,
        selected_properties=selected_properties,
        room_details=room_details,
    )

@app.route('/maintenance-requests', methods=['GET', 'POST'])
@login_required
def maintenance_requests():
    statuses = [
        ('open', 'Open'),
        ('in_progress', 'In progress'),
        ('resolved', 'Resolved'),
    ]
    if current_user.role == 'tenant':
        if request.method == 'POST' and 'request_id' in request.form:
            return "Access Denied", 403
        room = Room.query.filter_by(tenant_id=current_user.id).first()
        if request.method == 'POST':
            title = request.form.get('title', '').strip()
            description = request.form.get('description', '').strip()
            priority = request.form.get('priority', 'normal')
            photo = request.files.get('photo')
            if not room:
                flash('You need an assigned room to report a maintenance issue.', 'warning')
            elif not title or len(title) > 120 or not description or len(description) > 2000:
                flash('Enter a title (up to 120 characters) and description (up to 2,000 characters).', 'warning')
            elif priority not in {'low', 'normal', 'high', 'urgent'}:
                flash('Choose a valid maintenance priority.', 'warning')
            else:
                photo_path = None
                if photo and photo.filename:
                    extension = os.path.splitext(photo.filename)[1].lower()
                    image_bytes = photo.stream.read(5 * 1024 * 1024 + 1)
                    signatures = {
                        '.png': image_bytes.startswith(b'\x89PNG\r\n\x1a\n'),
                        '.jpg': image_bytes.startswith(b'\xff\xd8\xff'),
                        '.jpeg': image_bytes.startswith(b'\xff\xd8\xff'),
                        '.webp': (
                            len(image_bytes) >= 12
                            and image_bytes[:4] == b'RIFF'
                            and image_bytes[8:12] == b'WEBP'
                        ),
                    }
                    if len(image_bytes) > 5 * 1024 * 1024 or not signatures.get(extension, False):
                        flash('Attach a valid PNG, JPEG, or WebP image up to 5 MB.', 'warning')
                        requests_list = MaintenanceRequest.query.filter_by(
                            tenant_id=current_user.id,
                        ).order_by(MaintenanceRequest.created_at.desc()).all()
                        return render_template(
                            'maintenance_requests.html',
                            room=room,
                            maintenance_requests=requests_list,
                            statuses=statuses,
                            status_filter='all',
                        )
                    upload_directory = app.config['MAINTENANCE_UPLOAD_FOLDER']
                    filename = f'{secrets.token_hex(16)}{extension}'
                    try:
                        os.makedirs(upload_directory, exist_ok=True)
                        with open(os.path.join(upload_directory, filename), 'wb') as image_file:
                            image_file.write(image_bytes)
                    except OSError:
                        app.logger.exception('Could not save maintenance photo for tenant %s.', current_user.id)
                        flash('The photo could not be saved. Please try again.', 'warning')
                        requests_list = MaintenanceRequest.query.filter_by(
                            tenant_id=current_user.id,
                        ).order_by(MaintenanceRequest.created_at.desc()).all()
                        return render_template(
                            'maintenance_requests.html',
                            room=room,
                            maintenance_requests=requests_list,
                            statuses=statuses,
                            status_filter='all',
                        )
                    photo_path = filename
                maintenance_request = MaintenanceRequest(
                    title=title,
                    description=description,
                    priority=priority,
                    photo_path=photo_path,
                    room_id=room.id,
                    tenant_id=current_user.id,
                )
                db.session.add(maintenance_request)
                db.session.commit()
                flash('Your maintenance request has been sent to your landlord.', 'success')
                return redirect(url_for('maintenance_requests'))
        status_filter = request.args.get('status', 'all')
        query = MaintenanceRequest.query.filter_by(
            tenant_id=current_user.id,
        )
        if status_filter not in {'all', *(value for value, _ in statuses)}:
            status_filter = 'all'
        if status_filter != 'all':
            query = query.filter_by(status=status_filter)
        requests_list = query.order_by(MaintenanceRequest.created_at.desc()).all()
        return render_template(
            'maintenance_requests.html',
            room=room,
            maintenance_requests=requests_list,
            statuses=statuses,
            status_filter=status_filter,
        )

    if current_user.role != 'landlord':
        return "Access Denied", 403

    if request.method == 'POST':
        try:
            request_id = int(request.form.get('request_id', ''))
        except (TypeError, ValueError):
            flash('Invalid maintenance request.', 'warning')
            return redirect(url_for('maintenance_requests'))
        maintenance_request = MaintenanceRequest.query.join(Room).join(Property).filter(
            MaintenanceRequest.id == request_id,
            Property.landlord_id == current_user.id,
        ).first_or_404()
        status = request.form.get('status', '')
        if status not in {'open', 'in_progress', 'resolved'}:
            flash('Choose a valid maintenance status.', 'warning')
        else:
            maintenance_request.status = status
            db.session.commit()
            flash('Maintenance request status updated.', 'success')
        return redirect(url_for('maintenance_requests'))

    status_filter = request.args.get('status', 'all')
    if status_filter not in {'all', *(value for value, _ in statuses)}:
        status_filter = 'all'
    query = MaintenanceRequest.query.join(Room).join(Property).filter(
        Property.landlord_id == current_user.id,
    )
    if status_filter != 'all':
        query = query.filter(MaintenanceRequest.status == status_filter)
    requests_list = query.order_by(MaintenanceRequest.created_at.desc()).all()
    return render_template(
        'maintenance_requests.html',
        room=None,
        maintenance_requests=requests_list,
        statuses=statuses,
        status_filter=status_filter,
    )

@app.route('/payment-reminders/<int:room_id>', methods=['POST'])
@login_required
@subscription_required
def log_payment_reminder(room_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Property.landlord_id == current_user.id,
        Property.archived_at.is_(None),
        Room.archived_at.is_(None),
    ).first_or_404()
    period = get_billing_period(room)
    if not room.tenant or not period:
        flash('This room does not have a tenant with a current billing period.', 'warning')
        return redirect(url_for('dashboard'))
    summary = get_payment_summary(room, period['key'])
    if summary['balance'] <= 0:
        flash('There is no outstanding balance to remind this tenant about.', 'warning')
        return redirect(url_for('dashboard'))
    message = (
        f"Your rent balance for {period['label']} is Ksh {summary['balance']:.2f} "
        f"for Room {room.room_number} at {room.property.name}. "
        "Please submit your payment or contact your landlord if you have already paid."
    )
    db.session.add(PaymentReminder(
        room_id=room.id,
        tenant_id=room.tenant.id,
        month=period['key'],
        amount=summary['balance'],
        channel='in_app',
    ))
    create_tenant_notification(
        tenant_id=room.tenant.id,
        category='rent_reminder',
        title=f'Rent payment reminder · {period["label"]}',
        message=message,
    )
    db.session.commit()
    flash('Rent payment reminder sent to the tenant in BomaManager.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/reports')
@login_required
@subscription_required
def landlord_reports():
    if current_user.role != 'landlord':
        return "Access Denied", 403
    properties = Property.query.filter_by(
        landlord_id=current_user.id,
        archived_at=None,
    ).all()
    rooms = [
        room
        for prop in properties
        for room in prop.rooms
        if room.archived_at is None
    ]
    month_start = date.today().replace(day=1)
    first_month = add_months(month_start, -5)
    date_start = datetime.combine(first_month, datetime.min.time())
    date_end = datetime.combine(add_months(month_start, 1), datetime.min.time())
    payments = Payment.query.join(Room).join(Property).filter(
        Property.landlord_id == current_user.id,
        Payment.date_paid >= date_start,
        Payment.date_paid < date_end,
    ).order_by(Payment.date_paid.desc()).all()
    monthly_totals = {}
    for offset in range(6):
        month_date = add_months(first_month, offset)
        monthly_totals[month_date.strftime('%Y-%m')] = Decimal('0')
    for payment in payments:
        if not payment.reversal:
            key = payment.date_paid.strftime('%Y-%m')
            monthly_totals[key] = monthly_totals.get(key, Decimal('0')) + decimal_money(payment.amount)

    outstanding_rows = []
    outstanding_total = Decimal('0')
    for room in rooms:
        period = get_billing_period(room)
        if not room.tenant or not period:
            continue
        summary = get_payment_summary(room, period['key'])
        if summary['balance'] > 0:
            outstanding_total += summary['balance']
            outstanding_rows.append({
                'room': room,
                'period': period,
                'balance': summary['balance'],
            })
    outstanding_rows.sort(key=lambda row: row['balance'], reverse=True)

    occupied_rooms = sum(1 for room in rooms if room.tenant)
    open_maintenance = MaintenanceRequest.query.join(Room).join(Property).filter(
        Property.landlord_id == current_user.id,
        MaintenanceRequest.status.in_(('open', 'in_progress')),
    ).count()
    resolved_maintenance = MaintenanceRequest.query.join(Room).join(Property).filter(
        Property.landlord_id == current_user.id,
        MaintenanceRequest.status == 'resolved',
    ).count()
    summary = {
        'collected_this_month': monthly_totals.get(month_start.strftime('%Y-%m'), 0),
        'outstanding_total': outstanding_total,
        'occupied_rooms': occupied_rooms,
        'total_rooms': len(rooms),
        'occupancy_rate': round(occupied_rooms / len(rooms) * 100) if rooms else 0,
        'open_maintenance': open_maintenance,
        'resolved_maintenance': resolved_maintenance,
    }

    tenant_ledger_rows = []
    for room in sorted(
        (room for room in rooms if room.tenant),
        key=lambda room: (
            (room.property.name or '').casefold(),
            (room.room_number or '').casefold(),
        ),
    ):
        period = get_billing_period(room)
        if not period:
            tenant_ledger_rows.append({
                'room': room,
                'period': None,
                'rent': room.rent_amount,
                'water': None,
                'other_bills': None,
                'total_due': None,
                'paid': None,
                'balance': None,
                'status': 'No billing period',
                'last_payment': None,
            })
            continue
        room_summary = get_payment_summary(room, period['key'])
        last_payment = Payment.query.filter_by(
            room_id=room.id,
            month=period['key'],
        ).filter(~Payment.reversal.has()).order_by(Payment.date_paid.desc()).first()
        tenant_ledger_rows.append({
            'room': room,
            'period': period,
            'rent': room.rent_amount,
            'water': room_summary['water_bill'].amount if room_summary['water_bill'] else 0,
            'other_bills': room_summary['pending_total'],
            'total_due': room_summary['total_amount'],
            'paid': room_summary['total_paid'],
            'balance': room_summary['balance'],
            'status': 'Paid' if room_summary['balance'] == 0 else 'Balance due',
            'last_payment': last_payment.date_paid if last_payment else None,
        })

    if request.args.get('export') == 'xlsx':
        workbook = Workbook()
        summary_sheet = workbook.active
        summary_sheet.title = 'Portfolio Summary'
        ledger_sheet = workbook.create_sheet('Tenant Ledger')
        payments_sheet = workbook.create_sheet('Payment History')
        green = '155B4A'
        dark_green = '123A34'
        gold = 'D8B45A'
        pale_green = 'EAF3EF'
        pale_gold = 'FBF4E4'
        pale_red = 'FCE9E6'
        white = 'FFFFFF'
        muted = '60736D'
        thin_border = Border(bottom=Side(style='thin', color='E1E9E5'))
        money_format = '#,##0.00;[Red](#,##0.00);-'

        def add_title(sheet, title, subtitle, last_column):
            sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
            title_cell = sheet.cell(1, 1, title)
            title_cell.font = Font(name='Aptos Display', size=19, bold=True, color=white)
            title_cell.fill = PatternFill('solid', fgColor=dark_green)
            title_cell.alignment = Alignment(vertical='center')
            sheet.row_dimensions[1].height = 36
            for column in range(1, last_column + 1):
                sheet.cell(1, column).fill = PatternFill('solid', fgColor=dark_green)
            sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_column)
            subtitle_cell = sheet.cell(2, 1, subtitle)
            subtitle_cell.font = Font(name='Aptos', size=10, italic=True, color=muted)
            subtitle_cell.alignment = Alignment(vertical='center')
            sheet.row_dimensions[2].height = 23
            sheet.sheet_view.showGridLines = False

        def add_headers(sheet, row_number, headers):
            for column, value in enumerate(headers, 1):
                cell = sheet.cell(row_number, column, value)
                cell.font = Font(name='Aptos', bold=True, color=white)
                cell.fill = PatternFill('solid', fgColor=green)
                cell.alignment = Alignment(vertical='center', wrap_text=True)
            sheet.row_dimensions[row_number].height = 30

        def add_data_row(sheet, row_number, values):
            for column, value in enumerate(values, 1):
                cell = sheet.cell(row_number, column, value)
                if isinstance(value, str):
                    cell.data_type = 's'
                cell.font = Font(name='Aptos', size=10, color='23332E')
                cell.alignment = Alignment(vertical='top', wrap_text=True)
                cell.border = thin_border
                if row_number % 2:
                    cell.fill = PatternFill('solid', fgColor='F6F9F7')

        def add_table(sheet, name, header_row, last_row, last_column):
            if last_row <= header_row:
                return
            table = Table(
                displayName=name,
                ref=f'A{header_row}:{get_column_letter(last_column)}{last_row}',
            )
            table.tableStyleInfo = TableStyleInfo(
                name='TableStyleMedium4',
                showFirstColumn=False,
                showLastColumn=False,
                showRowStripes=True,
                showColumnStripes=False,
            )
            sheet.add_table(table)
            sheet.auto_filter.ref = table.ref

        add_title(
            summary_sheet,
            'BomaManager | Landlord Portfolio Report',
            f'Generated {date.today().strftime("%d %b %Y")} · Current tenant balances and recent collections',
            5,
        )
        summary_sheet['A4'] = 'Portfolio snapshot'
        summary_sheet['A4'].font = Font(name='Aptos Display', size=13, bold=True, color=green)
        add_headers(summary_sheet, 5, ['Metric', 'Value', 'Metric', 'Value', 'Notes'])
        snapshot_rows = [
            ('Collected this month (Ksh)', summary['collected_this_month'], 'Outstanding now (Ksh)', summary['outstanding_total'], 'Current billing periods'),
            ('Occupancy', summary['occupancy_rate'] / 100, 'Occupied rooms', summary['occupied_rooms'], f"of {summary['total_rooms']} total rooms"),
            ('Open maintenance', summary['open_maintenance'], 'Resolved maintenance', summary['resolved_maintenance'], 'All recorded requests'),
            ('Current tenant accounts', len(tenant_ledger_rows), 'Accounts with balances', sum(1 for row in tenant_ledger_rows if row['balance'] is not None and row['balance'] > 0), 'See Tenant Ledger for details'),
        ]
        for row_number, values in enumerate(snapshot_rows, 6):
            add_data_row(summary_sheet, row_number, values)
            for column in (2, 4):
                summary_sheet.cell(row_number, column).font = Font(name='Aptos', size=10, bold=True, color=green)
            summary_sheet.cell(row_number, 2).number_format = money_format if row_number == 6 else '0%'
            if row_number == 6:
                summary_sheet.cell(row_number, 4).number_format = money_format
            if row_number == 7:
                summary_sheet.cell(row_number, 2).number_format = '0%'

        summary_sheet['A12'] = 'Monthly collections · last six months'
        summary_sheet['A12'].font = Font(name='Aptos Display', size=13, bold=True, color=green)
        add_headers(summary_sheet, 13, ['Month', 'Collected (Ksh)'])
        for row_number, (month, total) in enumerate(monthly_totals.items(), 14):
            add_data_row(summary_sheet, row_number, [datetime.strptime(month, '%Y-%m').strftime('%b %Y'), total])
            summary_sheet.cell(row_number, 2).number_format = money_format
        summary_sheet.column_dimensions['A'].width = 30
        summary_sheet.column_dimensions['B'].width = 20
        summary_sheet.column_dimensions['C'].width = 27
        summary_sheet.column_dimensions['D'].width = 20
        summary_sheet.column_dimensions['E'].width = 31
        summary_sheet.freeze_panes = 'A6'
        summary_sheet.sheet_properties.tabColor = gold

        ledger_headers = [
            'Property', 'Room number', 'Tenant', 'Phone', 'Billing period',
            'Rent (Ksh)', 'Water bill (Ksh)', 'Other bills (Ksh)',
            'Total due (Ksh)', 'Paid this period (Ksh)', 'Balance (Ksh)',
            'Payment status', 'Last payment date',
        ]
        add_title(
            ledger_sheet,
            'Tenant Balance Ledger',
            'One row per occupied room · Amounts are for the current billing period',
            len(ledger_headers),
        )
        add_headers(ledger_sheet, 4, ledger_headers)
        for row_number, row in enumerate(tenant_ledger_rows, 5):
            room = row['room']
            add_data_row(ledger_sheet, row_number, [
                room.property.name,
                room.room_number,
                room.tenant.name or room.tenant.email,
                room.tenant.contact_number or '',
                row['period']['label'] if row['period'] else 'Not set',
                row['rent'],
                row['water'],
                row['other_bills'],
                row['total_due'],
                row['paid'],
                row['balance'],
                row['status'],
                row['last_payment'],
            ])
            for column in range(6, 12):
                ledger_sheet.cell(row_number, column).number_format = money_format
            ledger_sheet.cell(row_number, 13).number_format = 'dd mmm yyyy'
            if row['balance'] is not None and row['balance'] > 0:
                ledger_sheet.cell(row_number, 11).fill = PatternFill('solid', fgColor=pale_red)
                ledger_sheet.cell(row_number, 11).font = Font(name='Aptos', bold=True, color='9C342B')
            elif row['balance'] == 0:
                ledger_sheet.cell(row_number, 12).fill = PatternFill('solid', fgColor=pale_green)
                ledger_sheet.cell(row_number, 12).font = Font(name='Aptos', bold=True, color=green)
        if not tenant_ledger_rows:
            add_data_row(ledger_sheet, 5, ['No tenants are currently assigned to rooms.'])
        add_table(ledger_sheet, 'TenantBalanceLedger', 4, 4 + len(tenant_ledger_rows), len(ledger_headers))
        ledger_sheet.freeze_panes = 'A5'
        ledger_sheet.sheet_properties.tabColor = green
        ledger_widths = [24, 15, 26, 18, 27, 16, 18, 19, 17, 23, 18, 20, 20]
        for column, width in enumerate(ledger_widths, 1):
            ledger_sheet.column_dimensions[get_column_letter(column)].width = width
        if tenant_ledger_rows:
            balance_range = f'K5:K{4 + len(tenant_ledger_rows)}'
            ledger_sheet.conditional_formatting.add(
                balance_range,
                CellIsRule(
                    operator='greaterThan',
                    formula=['0'],
                    fill=PatternFill('solid', fgColor=pale_red),
                ),
            )

        payment_headers = [
            'Date paid', 'Property', 'Room number', 'Tenant', 'Phone',
            'Billing month', 'Amount paid (Ksh)', 'Payment method', 'Receipt / reference',
            'Status', 'Reversal reason',
        ]
        add_title(
            payments_sheet,
            'Recent Payment Transactions',
            'Recorded payments from the last six months',
            len(payment_headers),
        )
        add_headers(payments_sheet, 4, payment_headers)
        for row_number, payment in enumerate(payments, 5):
            add_data_row(payments_sheet, row_number, [
                payment.date_paid,
                payment.room.property.name,
                payment.room.room_number,
                payment.tenant.name or payment.tenant.email,
                payment.tenant.contact_number or '',
                payment.month,
                payment.amount,
                'Cash' if payment.mpesa_code == 'CASH' else 'M-Pesa',
                payment.mpesa_code or '',
                'Reversed' if payment.reversal else 'Posted',
                payment.reversal.reason if payment.reversal else '',
            ])
            payments_sheet.cell(row_number, 1).number_format = 'dd mmm yyyy hh:mm'
            payments_sheet.cell(row_number, 7).number_format = money_format
        if not payments:
            add_data_row(payments_sheet, 5, ['No payments recorded in the last six months.'])
        add_table(payments_sheet, 'RecentPaymentTransactions', 4, 4 + len(payments), len(payment_headers))
        payments_sheet.freeze_panes = 'A5'
        payments_sheet.sheet_properties.tabColor = '72A99A'
        payment_widths = [22, 24, 15, 26, 18, 18, 22, 18, 24, 14, 32]
        for column, width in enumerate(payment_widths, 1):
            payments_sheet.column_dimensions[get_column_letter(column)].width = width

        workbook_buffer = io.BytesIO()
        workbook.save(workbook_buffer)
        workbook_buffer.seek(0)
        response = app.response_class(
            workbook_buffer.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response.headers['Content-Disposition'] = 'attachment; filename=bomamanager-landlord-report.xlsx'
        return response

    if request.args.get('export') == 'csv':
        output = io.StringIO()
        writer = csv.writer(output)
        def csv_text(value):
            text = str(value or '')
            if text.startswith(('=', '+', '-', '@', '\t', '\r')):
                return "'" + text
            return text

        writer.writerow(['BomaManager landlord report', date.today().isoformat()])
        writer.writerow(['Metric', 'Value'])
        writer.writerow(['Collected this month (Ksh)', f"{summary['collected_this_month']:.2f}"])
        writer.writerow(['Outstanding balance (Ksh)', f"{summary['outstanding_total']:.2f}"])
        writer.writerow(['Occupancy (%)', summary['occupancy_rate']])
        writer.writerow(['Occupied rooms', summary['occupied_rooms']])
        writer.writerow(['Total rooms', summary['total_rooms']])
        writer.writerow(['Open maintenance requests', summary['open_maintenance']])
        writer.writerow(['Resolved maintenance requests', summary['resolved_maintenance']])
        writer.writerow([])
        writer.writerow(['Outstanding balances'])
        writer.writerow(['Property', 'Room', 'Tenant', 'Billing period', 'Balance (Ksh)'])
        for row in outstanding_rows:
            writer.writerow([
                csv_text(row['room'].property.name),
                csv_text(row['room'].room_number),
                csv_text(row['room'].tenant.name or row['room'].tenant.email),
                csv_text(row['period']['key']),
                f"{row['balance']:.2f}",
            ])
        writer.writerow([])
        writer.writerow(['Monthly collections'])
        writer.writerow(['Month', 'Collected (Ksh)'])
        for month, total in monthly_totals.items():
            writer.writerow([month, f'{total:.2f}'])
        response = app.response_class(output.getvalue(), mimetype='text/csv')
        response.headers['Content-Disposition'] = 'attachment; filename=bomamanager-report.csv'
        return response

    monthly_rows = [
        {'month': month, 'label': datetime.strptime(month, '%Y-%m').strftime('%b %Y'), 'total': total}
        for month, total in monthly_totals.items()
    ]
    return render_template(
        'reports.html',
        summary=summary,
        monthly_rows=monthly_rows,
        outstanding_rows=outstanding_rows,
    )

@app.route('/maintenance-photos/<int:request_id>')
@login_required
def maintenance_photo(request_id):
    item = MaintenanceRequest.query.join(Room).join(Property).filter(
        MaintenanceRequest.id == request_id,
    ).first_or_404()
    if current_user.role == 'tenant':
        if item.tenant_id != current_user.id:
            return "Access Denied", 403
    elif current_user.role == 'landlord':
        if item.room.property.landlord_id != current_user.id:
            return "Access Denied", 403
    else:
        return "Access Denied", 403
    if not item.photo_path:
        return "Photo Not Found", 404
    photo_path = os.path.join(app.config['MAINTENANCE_UPLOAD_FOLDER'], item.photo_path)
    if not os.path.isfile(photo_path):
        app.logger.warning(
            'Maintenance photo file is missing for request %s. Check that MAINTENANCE_UPLOAD_FOLDER points to persistent storage.',
            item.id,
        )
        abort(
            404,
            description='This maintenance photo is missing from server storage. Configure persistent upload storage to prevent this.',
        )
    response = send_from_directory(
        app.config['MAINTENANCE_UPLOAD_FOLDER'],
        item.photo_path,
        conditional=True,
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/rooms/<int:room_id>/request', methods=['POST'])
@login_required
def request_room(room_id):
    if current_user.role != 'tenant':
        return "Access Denied", 403
    if current_user.room:
        flash('You already have a room assigned.')
        return redirect(url_for('dashboard'))
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Property.landlord_id == current_user.landlord_id,
        Property.archived_at.is_(None),
        Room.archived_at.is_(None),
        Room.is_occupied.is_(False),
        Room.tenant_id.is_(None),
    ).first()
    if not room:
        flash('That room is no longer available.')
        return redirect(url_for('dashboard'))

    room_request = RoomRequest.query.filter_by(room_id=room.id, tenant_id=current_user.id).first()
    if room_request and room_request.status == 'pending':
        flash('You already have a pending request for this room.')
        return redirect(url_for('dashboard'))
    if room_request:
        room_request.status = 'pending'
        room_request.requested_at = datetime.utcnow()
    else:
        room_request = RoomRequest(room_id=room.id, tenant_id=current_user.id)
        db.session.add(room_request)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing_request = RoomRequest.query.filter_by(room_id=room.id, tenant_id=current_user.id).first()
        if not existing_request or existing_request.status != 'pending':
            raise
        flash('You already have a pending request for this room.')
        return redirect(url_for('dashboard'))
    flash(f'Your request for Room {room.room_number} has been sent to the landlord.')
    return redirect(url_for('dashboard'))

@app.route('/room-requests/<int:request_id>/approve', methods=['POST'])
@login_required
@subscription_required
def approve_room_request(request_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room_request = RoomRequest.query.join(Room).join(Property).filter(
        RoomRequest.id == request_id,
        Property.landlord_id == current_user.id,
        Property.archived_at.is_(None),
        Room.archived_at.is_(None),
    ).first_or_404()
    if room_request.status != 'pending':
        flash('This room request has already been handled.')
        return redirect(url_for('dashboard'))
    room = room_request.room
    if room.is_occupied or room.tenant_id is not None:
        reject_pending_room_requests(room_id=room.id)
        db.session.commit()
        flash('This room is no longer vacant. The pending requests were closed.')
        return redirect(url_for('dashboard'))
    if Room.query.filter_by(tenant_id=room_request.tenant_id).first():
        reject_pending_room_requests(tenant_id=room_request.tenant_id)
        db.session.commit()
        flash('This tenant already has an assigned room. Their pending requests were closed.')
        return redirect(url_for('dashboard'))

    room.tenant_id = room_request.tenant_id
    room.is_occupied = True
    room.assigned_date = date.today()
    room_request.status = 'approved'
    reject_pending_room_requests(
        room_id=room.id,
        tenant_id=room_request.tenant_id,
        except_request_id=room_request.id,
    )
    db.session.commit()
    flash(f'Room {room.room_number} has been assigned to {room_request.tenant.name or room_request.tenant.email}.')
    return redirect(url_for('dashboard'))

@app.route('/room-requests/<int:request_id>/reject', methods=['POST'])
@login_required
@subscription_required
def reject_room_request(request_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room_request = RoomRequest.query.join(Room).join(Property).filter(
        RoomRequest.id == request_id,
        Property.landlord_id == current_user.id,
    ).first_or_404()
    if room_request.status != 'pending':
        flash('This room request has already been handled.')
    else:
        room_request.status = 'rejected'
        db.session.commit()
        flash(f'Request for Room {room_request.room.room_number} rejected.')
    return redirect(url_for('dashboard'))

@app.route('/update_contact', methods=['GET', 'POST'])
@login_required
def update_contact():
    if current_user.role not in ['landlord', 'tenant']:
        return "Access Denied"
    if request.method == 'POST':
        contact_number = request.form['contact_number'].strip()
        normalized_contact = normalize_kenyan_phone(contact_number) if contact_number else None
        if current_user.role == 'tenant' and not contact_number:
            flash('Tenant contact number is required.')
            return render_template('update_contact.html')
        if contact_number and not normalized_contact:
            flash('Enter a valid Kenyan contact number, such as 07XXXXXXXX or 01XXXXXXXX.')
            return render_template('update_contact.html')
        current_user.contact_number = normalized_contact or contact_number or None
        db.session.commit()
        flash('Contact number updated!')
        return redirect(url_for('dashboard'))
    return render_template('update_contact.html')

@app.route('/add_tenant', methods=['GET', 'POST'])
@login_required
def add_tenant():
    if current_user.role != 'landlord':
        flash('Only landlords can add tenants')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        name = request.form.get('name', '').strip()
        contact_number = request.form.get('contact_number', '').strip() or None

        if not email or not name:
            flash('Name and email are required.')
            return render_template('add_tenant.html')

        normalized_contact = normalize_kenyan_phone(contact_number) if contact_number else None
        if contact_number and not normalized_contact:
            flash('Enter a valid Kenyan tenant contact number, such as 07XXXXXXXX or 01XXXXXXXX.')
            return render_template('add_tenant.html')

        if User.query.filter_by(email=email).first():
            flash('Email already exists.')
            return render_template('add_tenant.html')

        temporary_password = secrets.token_urlsafe(12)
        tenant = User(
            email=email,
            name=name,
            contact_number=normalized_contact or contact_number,
            password=bcrypt.generate_password_hash(temporary_password).decode('utf-8'),
            role='tenant',
            landlord_id=current_user.id,
            is_landlord=False,
            must_change_password=True,
        )
        db.session.add(tenant)
        db.session.commit()
        send_email(
            email,
            'Your BomaManager tenant account',
            f'Your temporary password is: {temporary_password}\nChange it after your first login.',
        )
        flash(f'Tenant {name} added! A temporary password was generated; use the secure reset or contact workflow.')
        return redirect(url_for('dashboard'))

    return render_template('add_tenant.html')

def property_page_return_url(room):
    return_to = request.values.get('return_to')
    expected_return = url_for('my_properties', location=room.property.location or '')
    return expected_return if return_to == expected_return else url_for('dashboard')

def redirect_after_property_payment(room):
    return redirect(property_page_return_url(room))

@app.route('/mark_rent_paid/<int:room_id>', methods=['POST'])
@login_required
@subscription_required
def mark_rent_paid(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    if not room.tenant_id:
        flash('Assign a tenant before marking rent as paid.')
        return redirect(url_for('dashboard'))

    current_period = get_billing_period(room)
    if not current_period:
        flash('Set an assignment date before marking rent as paid.')
        return redirect(url_for('dashboard'))
    period_key = current_period['key']
    summary = get_payment_summary(room, period_key)
    if summary['balance'] > 0:
        payment = Payment(
            amount=summary['balance'],
            month=period_key,
            room_id=room.id,
            tenant_id=room.tenant_id,
            mpesa_code='CASH'
        )
        db.session.add(payment)
        db.session.commit()
        flash(f'Room {room.room_number} marked as paid for {current_period["label"]}.')
    else:
        flash(f'Room {room.room_number} is already marked as paid for {current_period["label"]}.')
    return redirect_after_property_payment(room)

@app.route('/payments/<int:payment_id>/reverse', methods=['POST'])
@login_required
@subscription_required
def reverse_payment(payment_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    payment = Payment.query.join(Room).join(Property).filter(
        Payment.id == payment_id,
        Property.landlord_id == current_user.id,
    ).first_or_404()
    if payment.reversal:
        flash('This payment has already been reversed.', 'warning')
        return redirect(url_for('payment_history'))
    reason = request.form.get('reason', '').strip()
    if len(reason) < 3:
        flash('Enter a reason for reversing this payment.', 'warning')
        return redirect(url_for('payment_history'))
    reversal = PaymentReversal(
        payment_id=payment.id,
        reversed_by_id=current_user.id,
        reason=reason,
    )
    db.session.add(reversal)
    create_tenant_notification(
        tenant_id=payment.tenant_id,
        category='payment_reversed',
        title='Payment reversed',
        message=f'A payment of Ksh {payment.amount:.2f} for {payment.month} was reversed.',
    )
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception('Could not reverse payment %s.', payment.id)
        flash('The payment could not be reversed. No ledger changes were saved.', 'error')
        return redirect(url_for('payment_history'))
    flash('Payment reversed. The original transaction remains in payment history.', 'success')
    return redirect(url_for('payment_history'))


@app.route('/mark_rent_unpaid/<int:room_id>', methods=['POST'])
@login_required
@subscription_required
def mark_rent_unpaid(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    current_period = get_billing_period(room)
    if not current_period:
        flash('This room has no assignment date.')
        return redirect(url_for('dashboard'))
    payments = Payment.query.filter_by(room_id=room.id, month=current_period['key']).all()
    PaymentAttempt.query.filter_by(
        room_id=room.id,
        month=current_period['key'],
        cancelled=False,
    ).update({'cancelled': True}, synchronize_session=False)
    for payment in payments:
        if not payment.reversal:
            db.session.add(PaymentReversal(
                payment_id=payment.id,
                reversed_by_id=current_user.id,
                reason='Marked unpaid by landlord',
            ))
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception('Could not mark rent unpaid for room %s.', room.id)
        flash('Rent could not be marked unpaid. No ledger changes were saved.', 'error')
        return redirect_after_property_payment(room)
    flash(f'Room {room.room_number} marked as not yet paid for {current_period["label"]}.')
    return redirect_after_property_payment(room)


@app.route('/properties/<int:prop_id>/restore', methods=['POST'])
@login_required
def restore_property(prop_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    prop = Property.query.filter_by(
        id=prop_id,
        landlord_id=current_user.id,
    ).filter(Property.archived_at.is_not(None)).first_or_404()
    prop.archived_at = None
    db.session.commit()
    flash('Property restored to your active portfolio.', 'success')
    return redirect(url_for('dashboard'))


@app.route('/rooms/<int:room_id>/restore', methods=['POST'])
@login_required
def restore_room(room_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Room.archived_at.is_not(None),
        Property.landlord_id == current_user.id,
        Property.archived_at.is_(None),
    ).first_or_404()
    room.archived_at = None
    db.session.commit()
    flash('Room restored to its property.', 'success')
    return redirect(url_for('dashboard'))


#... rest of your property / room / mpesa routes stay same...
@app.route('/add_property', methods=['GET', 'POST'])
@login_required
@subscription_required
def add_property():
    if current_user.role != 'landlord':
        return "Access Denied"

    property_types = ['Apartment', 'Bedsitter', 'Single Room', 'One Bedroom', 'Two Bedroom', 'Three Bedroom', 'Studio', 'Hostel', 'Townhouse', 'Commercial Space']
    room_types = ['Single Room', 'Bedsitter', 'One Bedroom', 'Two Bedroom', 'Three Bedroom', 'Studio', 'Apartment', 'Hostel', 'Townhouse', 'Commercial Space']

    if not current_user.can_add_more_rooms():
        flash('Basic allows up to 20 rooms. Choose Pro to add more rooms and properties.', 'warning')
        return redirect(url_for('subscription_page', upgrade='pro'))

    if request.method == 'POST':
        property_name = request.form.get('name', '').strip()
        location = request.form.get('location', '').strip()
        property_type = request.form.get('property_type', '').strip() or 'Apartment'
        room_type = request.form.get('room_type', '').strip() or property_type
        room_count = request.form.get('room_count', '1')
        room_prefix = request.form.get('room_prefix', '').strip()
        room_start = request.form.get('room_start', '1')
        rent_amount = request.form.get('rent_amount', '0')

        try:
            room_count = int(room_count)
        except (TypeError, ValueError):
            room_count = 0

        try:
            room_start = int(room_start)
        except (TypeError, ValueError):
            room_start = 1

        try:
            rent_amount = Decimal(rent_amount)
        except (TypeError, ValueError):
            rent_amount = Decimal('0')
        except InvalidOperation:
            rent_amount = Decimal('0')

        if not property_name or not location:
            flash('Property name and location are required.')
            return render_template('add_property.html', property_types=property_types, room_types=room_types)

        if not 1 <= room_count <= 200:
            flash('Choose a valid number of rooms between 1 and 200.')
            return render_template('add_property.html', property_types=property_types, room_types=room_types)

        if not current_user.can_add_more_rooms(room_count):
            flash('Basic allows a maximum of 20 rooms. Choose Pro to add more rooms and properties.', 'warning')
            return redirect(url_for('subscription_page', upgrade='pro'))

        if rent_amount <= 0:
            flash('Enter a valid rent amount for the rooms.')
            return render_template('add_property.html', property_types=property_types, room_types=room_types)

        prop = Property(name=property_name, location=location, property_type=property_type, landlord_id=current_user.id)
        db.session.add(prop)
        db.session.flush()

        room_numbers = generate_room_numbers(room_type, room_count, prefix=room_prefix, start_number=room_start)
        for room_number in room_numbers:
            room = Room(
                room_number=room_number,
                room_type=room_type,
                rent_amount=rent_amount,
                property_id=prop.id,
            )
            db.session.add(room)

        db.session.commit()
        flash(f'{room_count} {room_type} rooms added to {property_name}.')
        return redirect(url_for('dashboard'))

    return render_template('add_property.html', property_types=property_types, room_types=room_types)

@app.route('/edit_property/<int:prop_id>', methods=['GET', 'POST'])
@login_required
@subscription_required
def edit_property(prop_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    prop = Property.query.filter_by(
        id=prop_id,
        landlord_id=current_user.id,
        archived_at=None,
    ).first_or_404()
    if request.method == 'POST':
        prop.name = request.form['name']
        db.session.commit()
        flash('Property name updated!')
        return redirect(url_for('dashboard'))
    return render_template('add_property.html', prop=prop)

@app.route('/edit_room/<int:room_id>', methods=['GET', 'POST'])
@login_required
def edit_room(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id or room.archived_at is not None or room.property.archived_at is not None:
        return "Access Denied"
    if request.method == 'POST':
        try:
            rent_amount = Decimal(request.form.get('rent', ''))
        except (InvalidOperation, TypeError, ValueError):
            flash('Enter a valid rent amount.')
            return render_template('add_room.html', prop=room.property, room=room)
        if rent_amount <= 0:
            flash('Rent amount must be greater than zero.')
            return render_template('add_room.html', prop=room.property, room=room)
        room.rent_amount = rent_amount
        db.session.commit()
        flash(f'Rent for Room {room.room_number} updated!')
        return redirect(url_for('dashboard'))
    return render_template('add_room.html', prop=room.property, room=room)

@app.route('/delete_property/<int:prop_id>', methods=['POST'])
@login_required
@subscription_required
def delete_property(prop_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    prop = Property.query.filter_by(
        id=prop_id,
        landlord_id=current_user.id,
        archived_at=None,
    ).first_or_404()
    if any(
        room.is_occupied or room.tenant_id is not None
        for room in prop.rooms
        if room.archived_at is None
    ):
        flash('Vacate all rooms before archiving this property.', 'warning')
        return redirect(url_for('dashboard'))
    prop.archived_at = utcnow()
    db.session.commit()
    flash('Property archived. Its payment and tenancy history has been retained.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/add_room/<int:prop_id>', methods=['GET', 'POST'])
@login_required
@subscription_required
def add_room(prop_id):
    if current_user.role!= 'landlord': return "Access Denied"
    prop = Property.query.filter_by(
        id=prop_id,
        landlord_id=current_user.id,
        archived_at=None,
    ).first_or_404()
    if not current_user.can_add_more_rooms():
        flash('Basic allows up to 20 rooms. Choose Pro to add more rooms and properties.', 'warning')
        return redirect(url_for('subscription_page', upgrade='pro'))
    if request.method == 'POST':
        room_number = request.form.get('room_number', '').strip()
        try:
            rent_amount = Decimal(request.form.get('rent', ''))
        except (InvalidOperation, TypeError, ValueError):
            rent_amount = Decimal('0')
        if not room_number or rent_amount <= 0:
            flash('Enter a room number and a valid rent amount.')
            return render_template(
                'add_room.html',
                prop=prop,
                suggested_room_number=room_number or suggest_next_room_number(prop_id),
            )
        if not current_user.can_add_more_rooms():
            flash('Basic allows a maximum of 20 rooms. Choose Pro to add more rooms and properties.', 'warning')
            return redirect(url_for('subscription_page', upgrade='pro'))
        room = Room(room_number=room_number, rent_amount=rent_amount, property_id=prop_id)
        db.session.add(room)
        db.session.commit()
        flash('Room Added!')
        return redirect(url_for('dashboard'))
    return render_template(
        'add_room.html',
        prop=prop,
        suggested_room_number=suggest_next_room_number(prop_id),
    )

@app.route('/delete_room/<int:room_id>', methods=['POST'])
@login_required
@subscription_required
def delete_room(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id or room.archived_at is not None or room.property.archived_at is not None:
        return "Access Denied"
    if room.tenant_id is not None or room.is_occupied:
        flash('Vacate this room before archiving it.', 'warning')
        return redirect(url_for('dashboard'))
    room.archived_at = utcnow()
    db.session.commit()
    flash('Room archived. Its payment and tenancy history has been retained.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/water_bill/<int:room_id>', methods=['GET', 'POST'])
@login_required
def water_bill(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    if not room.tenant:
        flash('Assign a tenant before adding a water bill.')
        return redirect(url_for('dashboard'))

    current_period = get_billing_period(room)
    if not current_period:
        flash('Set an assignment date before adding a water bill.')
        return redirect(url_for('dashboard'))
    period_key = current_period['key']
    bill = WaterBill.query.filter_by(room_id=room.id, month=period_key).first()
    if request.method == 'POST':
        try:
            units_used = Decimal(request.form['units_used'])
            rate_per_unit = Decimal(request.form['rate_per_unit'])
        except (InvalidOperation, KeyError, TypeError, ValueError):
            flash('Enter valid water units and rate.')
            return render_template(
                'water_bill.html',
                room=room,
                bill=bill,
                current_period=current_period,
                return_url=property_page_return_url(room),
            )
        if units_used < 0 or rate_per_unit < 0:
            flash('Water units and rate cannot be negative.')
            return render_template(
                'water_bill.html',
                room=room,
                bill=bill,
                current_period=current_period,
                return_url=property_page_return_url(room),
            )
        if bill:
            bill.units_used = units_used
            bill.rate_per_unit = rate_per_unit
            bill.amount = units_used * rate_per_unit
            bill.tenant_id = room.tenant_id
        else:
            bill = WaterBill(
                units_used=units_used,
                rate_per_unit=rate_per_unit,
                amount=units_used * rate_per_unit,
                month=period_key,
                room_id=room.id,
                tenant_id=room.tenant_id
            )
            db.session.add(bill)
        db.session.commit()
        flash('Water bill saved!')
        return redirect_after_property_payment(room)
    return render_template(
        'water_bill.html',
        room=room,
        bill=bill,
        current_period=current_period,
        return_url=property_page_return_url(room),
    )

@app.route('/pending_bill/<int:room_id>', methods=['GET', 'POST'])
@login_required
@subscription_required
def pending_bill(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    if not room.tenant:
        flash('Assign a tenant before adding a pending bill.')
        return redirect(url_for('dashboard'))

    current_period = get_billing_period(room)
    if not current_period:
        flash('Set an assignment date before adding a pending bill.')
        return redirect(url_for('dashboard'))

    period_key = current_period['key']
    bill = PendingBill.query.filter_by(room_id=room.id, month=period_key).first()

    if request.method == 'POST':
        title = request.form.get('title', '').strip() or 'Miscellaneous bill'
        amount = request.form.get('amount', '0').strip()
        note = request.form.get('note', '').strip()
        try:
            amount_value = Decimal(amount)
        except (InvalidOperation, TypeError, ValueError):
            flash('Enter a valid amount for the pending bill.')
            return render_template(
                'pending_bill.html',
                room=room,
                bill=bill,
                current_period=current_period,
                return_url=property_page_return_url(room),
            )
        if amount_value < 0:
            flash('Pending bills cannot be negative.')
            return render_template(
                'pending_bill.html',
                room=room,
                bill=bill,
                current_period=current_period,
                return_url=property_page_return_url(room),
            )

        if bill:
            bill.title = title
            bill.amount = amount_value
            bill.note = note or None
            bill.tenant_id = room.tenant_id
        else:
            bill = PendingBill(
                title=title,
                amount=amount_value,
                note=note or None,
                month=period_key,
                room_id=room.id,
                tenant_id=room.tenant_id
            )
            db.session.add(bill)
        db.session.commit()
        flash('Pending bill saved successfully.')
        return redirect_after_property_payment(room)

    return render_template(
        'pending_bill.html',
        room=room,
        bill=bill,
        current_period=current_period,
        return_url=property_page_return_url(room),
    )

@app.route('/assign_tenant/<int:room_id>', methods=['GET', 'POST'])
@login_required
@subscription_required
def assign_tenant(room_id):
    if current_user.role!= 'landlord': return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    if room.is_occupied or room.tenant_id is not None:
        flash('This room is already occupied.')
        return redirect(url_for('dashboard'))
    # Only show tenants linked to this landlord.
    tenants = User.query.filter_by(role='tenant', landlord_id=current_user.id).all()
    if request.method == 'POST':
        tenant = User.query.filter_by(
            id=request.form.get('tenant_id'),
            role='tenant',
            landlord_id=current_user.id,
        ).first()
        if not tenant:
            flash('Select a tenant linked to your account.')
            return render_template('assign_tenant.html', room=room, tenants=tenants, today=date.today().isoformat())
        if Room.query.filter_by(tenant_id=tenant.id).first():
            flash('This tenant already has an assigned room.')
            return render_template('assign_tenant.html', room=room, tenants=tenants, today=date.today().isoformat())
        try:
            assigned_date = datetime.strptime(request.form.get('assigned_date', ''), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            flash('Enter a valid assignment date.')
            return render_template('assign_tenant.html', room=room, tenants=tenants, today=date.today().isoformat())
        room.tenant_id = tenant.id
        room.is_occupied = True
        room.assigned_date = assigned_date
        reject_pending_room_requests(room_id=room.id, tenant_id=tenant.id)
        db.session.commit()
        flash('Tenant Assigned!')
        return redirect(url_for('dashboard'))
    return render_template('assign_tenant.html', room=room, tenants=tenants, today=date.today().isoformat())

@app.route('/update_assignment_date/<int:room_id>', methods=['GET', 'POST'])
@login_required
@subscription_required
def update_assignment_date(room_id):
    if current_user.role != 'landlord':
        return "Access Denied"
    room = get_active_room(room_id)
    if room.property.landlord_id != current_user.id:
        return "Access Denied"
    if not room.tenant_id:
        flash('Assign a tenant before setting an assignment date.')
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        try:
            room.assigned_date = datetime.strptime(request.form['assigned_date'], '%Y-%m-%d').date()
        except (KeyError, ValueError):
            flash('Enter a valid assignment date.')
            return render_template('update_assignment_date.html', room=room)
        db.session.commit()
        flash(f'Assignment date for Room {room.room_number} updated.')
        return redirect(url_for('dashboard'))
    return render_template('update_assignment_date.html', room=room)

@app.route('/vacate_room/<int:room_id>', methods=['POST'])
@login_required
@subscription_required
def vacate_room(room_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Property.landlord_id == current_user.id,
    ).first_or_404()
    vacated_tenant_id = room.tenant_id
    pending_proofs = PaymentProof.query.filter_by(
        room_id=room.id,
        tenant_id=vacated_tenant_id,
        status='pending',
    ).all()
    for proof in pending_proofs:
        proof.status = 'rejected'
        proof.reviewed_at = datetime.utcnow()
        proof.reviewed_by_id = current_user.id
        create_tenant_notification(
            tenant_id=proof.tenant_id,
            category='payment_proof_rejected',
            title='Payment proof declined',
            message=(
                f'Your payment proof of Ksh {proof.amount:.2f} for '
                f'{proof.month} was declined because you are no longer assigned '
                f'to Room {room.room_number} at {room.property.name}.'
            ),
        )
    room.tenant_id = None
    room.is_occupied = False
    room.assigned_date = None
    approved_request = RoomRequest.query.filter_by(
        room_id=room.id,
        tenant_id=vacated_tenant_id,
        status='approved',
    ).first()
    if approved_request:
        approved_request.status = 'cancelled'
    db.session.commit()
    flash('Room has been vacated!')
    return redirect(url_for('dashboard'))

@app.route('/stk_push/<int:room_id>', methods=['POST'])
@login_required
def stk_push(room_id):
    room = get_active_room(room_id)
    if room.tenant_id != current_user.id:
        return "Access Denied"

    landlord = room.property.landlord
    if not landlord:
        flash('This room is not linked to a landlord.')
        return redirect(url_for('pay_rent', room_id=room_id))

    # STK uses the platform Daraja shortcode; landlord payout details are separate.
    current_period = get_billing_period(room)
    if not current_period:
        flash('This room has no assignment date.')
        return redirect(url_for('dashboard'))
    
    summary = get_payment_summary(room, current_period['key'])
    
    try:
        requested_amount = Decimal(request.form['amount'])
    except (KeyError, TypeError, InvalidOperation, ValueError):
        flash('Enter a valid payment amount.')
        return redirect(url_for('pay_rent', room_id=room_id))
    if (
        not requested_amount.is_finite()
        or requested_amount <= 0
        or requested_amount != requested_amount.to_integral_value()
        or requested_amount > Decimal(str(summary['balance']))
    ):
        flash(f'Enter an amount between Ksh 1 and Ksh {summary["balance"]:.2f}.')
        return redirect(url_for('pay_rent', room_id=room_id))
    requested_amount = int(requested_amount)

    raw_phone = request.form.get('phone', '')
    phone = format_phone(raw_phone)
    if not phone or not re.fullmatch(r'254(?:7|1)\d{8}', phone):
        flash("Invalid phone number. Use 07XXXXXXXX or 01XXXXXXXX")
        return redirect(url_for('pay_rent', room_id=room_id))

    if not all((PASSKEY, CONSUMER_KEY, CONSUMER_SECRET, BUSINESS_SHORTCODE)):
        flash('M-Pesa is not configured yet. Set the Daraja credentials in the environment.')
        return redirect(url_for('pay_rent', room_id=room_id))

    if not valid_callback_url(CALLBACK_URL):
        flash('M-Pesa is not configured yet. Set MPESA_CALLBACK_URL to a public HTTPS callback URL.')
        return redirect(url_for('pay_rent', room_id=room_id))

    try:
        data = stk_push2(
            phone,
            requested_amount,
            account_reference=f"Room{room.room_number}_Landlord{landlord.id}",
            description=f"Rent {room.property.name} for {landlord.name}",
            consumer_key=CONSUMER_KEY,
            consumer_secret=CONSUMER_SECRET,
            business_shortcode=BUSINESS_SHORTCODE,
            passkey=PASSKEY,
            callback_url=CALLBACK_URL,
        )
    except (requests.RequestException, ValueError):
        app.logger.exception(
            'Rent STK request failed for tenant %s and room %s',
            current_user.id,
            room.id,
        )
        flash('M-Pesa is temporarily unavailable. Please try again later.')
        return redirect(url_for('pay_rent', room_id=room_id))

    if str(data.get('ResponseCode')) == '0':
        checkout_request_id = data.get('CheckoutRequestID')
        if not isinstance(checkout_request_id, str) or not checkout_request_id.strip():
            app.logger.error('Daraja accepted STK request without CheckoutRequestID: %s', data)
            flash('M-Pesa did not return a valid checkout reference. Please try again.')
            return redirect(url_for('pay_rent', room_id=room_id))
        try:
            db.session.add(PaymentAttempt(
                checkout_request_id=checkout_request_id,
                room_id=room.id,
                tenant_id=room.tenant_id,
                month=current_period['key'],
                amount=requested_amount,
            ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception(
                'Could not track rent STK attempt %s for tenant %s and room %s',
                checkout_request_id,
                current_user.id,
                room.id,
            )
            flash('M-Pesa accepted the prompt, but confirmation tracking failed. Contact support before retrying.')
            return redirect(url_for('dashboard'))
        flash(f'STK Push sent to {phone} for Ksh {requested_amount}. Once M-Pesa confirms it, the payment will be recorded for this billing period.')
    else:
        message = data.get('errorMessage') or data.get('ResponseDescription') or 'M-Pesa rejected the request.'
        flash(f"STK failed: {message}")
    
    return redirect(url_for('dashboard'))

@app.route('/api/mpesa/callback', methods=['POST'])
def mpesa_callback():
    if not mpesa_callback_source_allowed():
        app.logger.warning('Rejected M-Pesa callback from unapproved source %s', request.remote_addr)
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})
    accepted = {"ResultCode": 0, "ResultDesc": "Accepted"}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        app.logger.warning('Ignoring malformed M-Pesa rent callback payload.')
        return jsonify(accepted)

    body = data.get('Body')
    stk_callback = body.get('stkCallback') if isinstance(body, dict) else None
    if not isinstance(stk_callback, dict) or 'ResultCode' not in stk_callback:
        app.logger.warning('Ignoring M-Pesa callback without a valid STK result.')
        return jsonify(accepted)

    checkout_request_id = stk_callback.get('CheckoutRequestID')
    if not isinstance(checkout_request_id, str) or not checkout_request_id.strip():
        app.logger.warning('Ignoring M-Pesa callback without a CheckoutRequestID.')
        return jsonify(accepted)

    attempt = PaymentAttempt.query.filter_by(
        checkout_request_id=checkout_request_id
    ).first()
    if not attempt:
        app.logger.warning('Ignoring M-Pesa callback for unknown STK attempt %s.', checkout_request_id)
        return jsonify(accepted)

    if attempt.cancelled:
        app.logger.info('Ignoring callback for cancelled STK attempt %s.', checkout_request_id)
        return jsonify(accepted)

    if str(stk_callback['ResultCode']) != '0':
        app.logger.info(
            'STK payment failed for %s: %s',
            checkout_request_id,
            stk_callback.get('ResultDesc', ''),
        )
        return jsonify(accepted)

    callback_metadata = stk_callback.get('CallbackMetadata')
    items = callback_metadata.get('Item') if isinstance(callback_metadata, dict) else None
    if not isinstance(items, list):
        app.logger.warning('Ignoring successful STK callback without metadata for %s.', checkout_request_id)
        return jsonify(accepted)

    metadata = {
        item['Name']: item.get('Value')
        for item in items
        if isinstance(item, dict) and isinstance(item.get('Name'), str)
    }
    amount = metadata.get('Amount')
    mpesa_code = metadata.get('MpesaReceiptNumber')
    try:
        payment_amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        app.logger.warning('Ignoring STK callback with invalid amount for %s.', checkout_request_id)
        return jsonify(accepted)

    if (
        not payment_amount.is_finite()
        or payment_amount <= 0
        or payment_amount != Decimal(str(attempt.amount))
        or not isinstance(mpesa_code, str)
        or not mpesa_code.strip()
    ):
        app.logger.warning('Ignoring STK callback with invalid payment details for %s.', checkout_request_id)
        return jsonify(accepted)
    mpesa_code = mpesa_code.strip()

    existing = Payment.query.filter_by(mpesa_code=mpesa_code).first()
    if existing:
        app.logger.info('Ignoring duplicate M-Pesa receipt %s.', mpesa_code)
        return jsonify(accepted)

    payment = Payment(
        amount=payment_amount,
        month=attempt.month,
        room_id=attempt.room_id,
        tenant_id=attempt.tenant_id,
        mpesa_code=mpesa_code,
    )
    try:
        db.session.add(payment)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception('Could not save M-Pesa payment for STK attempt %s.', checkout_request_id)
        return jsonify({"ResultCode": 1, "ResultDesc": "Payment processing failed"}), 500
    else:
        app.logger.info(
            'Saved M-Pesa payment %s for STK attempt %s.',
            mpesa_code,
            checkout_request_id,
        )

    return jsonify(accepted)
@app.route('/pay_rent/<int:room_id>', methods=['GET'])
@login_required
def pay_rent(room_id):
    if current_user.role != 'tenant':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Room.tenant_id == current_user.id,
        Room.archived_at.is_(None),
        Property.archived_at.is_(None),
    ).first_or_404()
    current_period = get_billing_period(room)
    if not current_period:
        flash('This room has no assignment date.')
        return redirect(url_for('dashboard'))
    period_key = current_period['key']
    summary = get_payment_summary(room, period_key)
    payment_proofs = PaymentProof.query.filter_by(
        room_id=room.id,
        tenant_id=current_user.id,
    ).order_by(PaymentProof.created_at.desc()).limit(10).all()
    has_pending_payment_proof = any(proof.status == 'pending' for proof in payment_proofs)
    return render_template(
        'pay_rent.html',
        room=room,
        landlord=room.property.landlord,
        water_bill=summary['water_bill'],
        total_amount=summary['total_amount'],
        total_paid=summary['total_paid'],
        balance=summary['balance'],
        paid=summary['balance'] == 0,
        current_period=current_period,
        payment_proofs=payment_proofs,
        has_pending_payment_proof=has_pending_payment_proof,
    )


@app.route('/payment-proofs/<int:room_id>', methods=['POST'])
@login_required
def submit_payment_proof(room_id):
    if current_user.role != 'tenant':
        return "Access Denied", 403
    room = Room.query.join(Property).filter(
        Room.id == room_id,
        Room.tenant_id == current_user.id,
        Room.archived_at.is_(None),
        Property.archived_at.is_(None),
    ).first_or_404()
    current_period = get_billing_period(room)
    if not current_period:
        flash('This room has no assignment date.')
        return redirect(url_for('dashboard'))

    summary = get_payment_summary(room, current_period['key'])
    if summary['balance'] <= 0:
        flash('This billing period is already fully paid.')
        return redirect(url_for('pay_rent', room_id=room.id))

    try:
        amount = Decimal(request.form.get('amount', '').strip())
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal('0')
    balance = Decimal(str(summary['balance']))
    if not amount.is_finite() or amount <= 0 or amount > balance:
        flash('Enter an amount greater than zero and no more than the current balance.')
        return redirect(url_for('pay_rent', room_id=room.id))

    reference = request.form.get('reference', '').strip()
    message = request.form.get('message', '').strip()
    if len(reference) > 100 or len(message) > 2000:
        flash('The reference must be 100 characters or fewer and the message 2,000 or fewer.')
        return redirect(url_for('pay_rent', room_id=room.id))

    pending_proof = PaymentProof.query.filter_by(
        room_id=room.id,
        tenant_id=current_user.id,
        month=current_period['key'],
        status='pending',
    ).first()
    if pending_proof:
        flash('You already have a payment proof waiting for landlord review.')
        return redirect(url_for('pay_rent', room_id=room.id))

    proof_image = request.files.get('proof_image')
    image_path = None
    if proof_image and proof_image.filename:
        extension = os.path.splitext(proof_image.filename)[1].lower()
        image_bytes = proof_image.stream.read(5 * 1024 * 1024 + 1)
        signatures = {
            '.png': image_bytes.startswith(b'\x89PNG\r\n\x1a\n'),
            '.jpg': image_bytes.startswith(b'\xff\xd8\xff'),
            '.jpeg': image_bytes.startswith(b'\xff\xd8\xff'),
            '.webp': (
                len(image_bytes) >= 12
                and image_bytes[:4] == b'RIFF'
                and image_bytes[8:12] == b'WEBP'
            ),
        }
        if len(image_bytes) > 5 * 1024 * 1024 or not signatures.get(extension, False):
            flash('Attach a valid PNG, JPEG, or WebP image up to 5 MB.')
            return redirect(url_for('pay_rent', room_id=room.id))
        upload_directory = app.config['PAYMENT_PROOF_UPLOAD_FOLDER']
        filename = f'{secrets.token_hex(16)}{extension}'
        try:
            os.makedirs(upload_directory, exist_ok=True)
            with open(os.path.join(upload_directory, filename), 'wb') as image_file:
                image_file.write(image_bytes)
        except OSError:
            app.logger.exception('Could not save payment proof for tenant %s.', current_user.id)
            flash('The payment proof could not be saved. Please try again.')
            return redirect(url_for('pay_rent', room_id=room.id))
        image_path = filename

    if not reference and not message and not image_path:
        flash('Enter the payment message or reference, or attach a screenshot.')
        return redirect(url_for('pay_rent', room_id=room.id))

    proof = PaymentProof(
        amount=amount,
        month=current_period['key'],
        reference=reference or None,
        message=message or None,
        image_path=image_path,
        room_id=room.id,
        tenant_id=current_user.id,
    )
    db.session.add(proof)
    db.session.commit()
    flash('Your payment proof was sent to your landlord for review.')
    return redirect(url_for('pay_rent', room_id=room.id))


def landlord_payment_proof_or_404(proof_id):
    return PaymentProof.query.join(Room).join(Property).filter(
        PaymentProof.id == proof_id,
        Property.landlord_id == current_user.id,
    ).first_or_404()


@app.route('/payment-proofs/<int:proof_id>/approve', methods=['POST'])
@login_required
@subscription_required
def approve_payment_proof(proof_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    proof = landlord_payment_proof_or_404(proof_id)
    if proof.status != 'pending':
        flash('This payment proof has already been reviewed.')
        return redirect(url_for('dashboard'))
    if proof.room.tenant_id != proof.tenant_id:
        proof.status = 'rejected'
        proof.reviewed_at = datetime.utcnow()
        proof.reviewed_by_id = current_user.id
        create_tenant_notification(
            tenant_id=proof.tenant_id,
            category='payment_proof_rejected',
            title='Payment proof declined',
            message=(
                f'Your payment proof of Ksh {proof.amount:.2f} for {proof.month} '
                f'was declined because you are no longer assigned to Room '
                f'{proof.room.room_number} at {proof.room.property.name}.'
            ),
        )
        db.session.commit()
        flash('The tenant is no longer assigned to this room. The proof was closed without recording a payment.')
        return redirect(url_for('dashboard'))

    summary = get_payment_summary(proof.room, proof.month)
    amount = Decimal(str(proof.amount))
    balance = Decimal(str(summary['balance']))
    if amount <= 0 or amount > balance:
        flash('The outstanding balance changed. Review the current balance before approving this proof.')
        return redirect(url_for('dashboard'))
    if proof.reference and Payment.query.filter_by(mpesa_code=proof.reference).first():
        flash('A payment with this transaction reference is already recorded.')
        return redirect(url_for('dashboard'))

    db.session.add(Payment(
        amount=amount,
        month=proof.month,
        room_id=proof.room_id,
        tenant_id=proof.tenant_id,
        mpesa_code=proof.reference or f'OFFLINE-{proof.id}',
    ))
    proof.status = 'approved'
    proof.reviewed_at = datetime.utcnow()
    proof.reviewed_by_id = current_user.id
    create_tenant_notification(
        tenant_id=proof.tenant_id,
        category='payment_proof_approved',
        title='Payment proof approved',
        message=(
            f'Your payment proof of Ksh {proof.amount:.2f} for {proof.month} '
            f'was approved for Room {proof.room.room_number} at '
            f'{proof.room.property.name}. The payment has been added to your account.'
        ),
    )
    db.session.commit()
    flash(f'Payment proof approved for Room {proof.room.room_number}.')
    return redirect(url_for('dashboard'))


@app.route('/payment-proofs/<int:proof_id>/reject', methods=['POST'])
@login_required
@subscription_required
def reject_payment_proof(proof_id):
    if current_user.role != 'landlord':
        return "Access Denied", 403
    proof = landlord_payment_proof_or_404(proof_id)
    if proof.status != 'pending':
        flash('This payment proof has already been reviewed.')
        return redirect(url_for('dashboard'))
    proof.status = 'rejected'
    proof.reviewed_at = datetime.utcnow()
    proof.reviewed_by_id = current_user.id
    create_tenant_notification(
        tenant_id=proof.tenant_id,
        category='payment_proof_rejected',
        title='Payment proof declined',
        message=(
            f'Your payment proof of Ksh {proof.amount:.2f} for {proof.month} '
            f'was declined for Room {proof.room.room_number} at '
            f'{proof.room.property.name}. Contact your landlord if you have questions.'
        ),
    )
    db.session.commit()
    flash(f'Payment proof for Room {proof.room.room_number} was rejected.')
    return redirect(url_for('dashboard'))


@app.route('/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
def mark_tenant_notification_read(notification_id):
    if current_user.role != 'tenant':
        return "Access Denied", 403
    notification = TenantNotification.query.filter_by(
        id=notification_id,
        tenant_id=current_user.id,
    ).first_or_404()
    if notification.read_at is None:
        notification.read_at = datetime.utcnow()
        db.session.commit()
    return redirect(url_for('dashboard', _anchor='notifications'))


@app.route('/payment-proof-images/<int:proof_id>')
@login_required
def payment_proof_image(proof_id):
    proof = PaymentProof.query.join(Room).join(Property).filter(
        PaymentProof.id == proof_id,
    ).first_or_404()
    if current_user.role == 'tenant':
        if proof.tenant_id != current_user.id:
            return "Access Denied", 403
    elif current_user.role == 'landlord':
        if proof.room.property.landlord_id != current_user.id:
            return "Access Denied", 403
    else:
        return "Access Denied", 403
    if not proof.image_path:
        return "Image Not Found", 404
    upload_directory = app.config['PAYMENT_PROOF_UPLOAD_FOLDER']
    if not os.path.isfile(os.path.join(upload_directory, proof.image_path)):
        app.logger.warning(
            'Payment proof image is missing for proof %s. Check that PAYMENT_PROOF_UPLOAD_FOLDER points to persistent storage.',
            proof.id,
        )
        abort(
            404,
            description='This payment proof image is missing from server storage. Configure persistent upload storage to prevent this.',
        )
    response = send_from_directory(
        upload_directory,
        proof.image_path,
        conditional=True,
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/verify-phone', methods=['GET', 'POST'])
@login_required
def verify_phone():
    if request.method == 'POST':
        if 'send_code' in request.form:
            if not current_user.contact_number:
                flash('Add a phone number in your profile first.', 'warning')
                return redirect(url_for('update_contact'))
            code = f'{secrets.randbelow(900000) + 100000}'
            challenge = RegistrationPhoneChallenge(
                challenge_id=secrets.token_urlsafe(32),
                email=current_user.email,
                phone=current_user.contact_number,
                code_digest=sha256_token(code),
                expires_at=utcnow() + timedelta(minutes=10),
            )
            db.session.add(challenge)
            db.session.commit()
            send_sms(
                current_user.contact_number,
                f'Your BomaManager verification code is {code}. It expires in 10 minutes.',
            )
            session['phone_challenge_id'] = challenge.challenge_id
            flash('A verification code was sent if SMS delivery is configured.', 'success')
        else:
            challenge_id = session.get('phone_challenge_id')
            challenge = RegistrationPhoneChallenge.query.filter_by(
                challenge_id=challenge_id,
                consumed_at=None,
            ).first()
            code = request.form.get('code', '').strip()
            if (
                not challenge
                or challenge.attempts >= 5
                or challenge.expires_at < utcnow()
                or not hmac.compare_digest(challenge.code_digest, sha256_token(code))
            ):
                if challenge:
                    challenge.attempts += 1
                    db.session.commit()
                flash('The verification code is invalid or expired.', 'error')
            else:
                challenge.consumed_at = utcnow()
                current_user.phone_verified = True
                db.session.commit()
                session.pop('phone_challenge_id', None)
                flash('Phone number verified.', 'success')
                return redirect(url_for('dashboard'))
    return render_template('verify_phone.html')


@app.route('/payment_history')
@login_required
def payment_history():
    if current_user.role == 'landlord':
        properties = Property.query.filter_by(landlord_id=current_user.id).all()
        room_ids = [r.id for p in properties for r in p.rooms]
        payments = Payment.query.filter(Payment.room_id.in_(room_ids)).order_by(Payment.date_paid.desc()).all() if room_ids else []
        reminders = PaymentReminder.query.filter(
            PaymentReminder.room_id.in_(room_ids),
        ).order_by(PaymentReminder.created_at.desc()).limit(100).all() if room_ids else []
        payment_rows = []
        monthly_collections = {}
        for payment in payments:
            water_bill = WaterBill.query.filter_by(room_id=payment.room_id, month=payment.month).first()
            rent_amount = payment.room.rent_amount
            water_amount = decimal_money(water_bill.amount if water_bill else 0)
            row = {
                'payment': payment,
                'rent_amount': rent_amount,
                'water_amount': water_amount,
                'total_amount': payment.amount,
                'payment_method': 'Cash' if payment.mpesa_code == 'CASH' else 'M-Pesa',
                'reversal': payment.reversal,
            }
            payment_rows.append(row)
            if not payment.reversal:
                monthly_collections[payment.month] = (
                    monthly_collections.get(payment.month, Decimal('0'))
                    + decimal_money(payment.amount)
                )
        return render_template(
            'payment_history.html',
            payments=payments,
            payment_rows=payment_rows,
            monthly_collections=monthly_collections,
            reminders=reminders,
        )
    else:
        payments = Payment.query.filter_by(tenant_id=current_user.id).order_by(Payment.date_paid.desc()).all()
    return render_template('payment_history.html', payments=payments)
@app.route('/subscription')
@login_required
def subscription_page():
    room_count = current_user.room_count() if current_user.role == 'landlord' else 0
    requires_pro = current_user.role == 'landlord' and (
        room_count > 20 or (request.args.get('upgrade') == 'pro' and room_count >= 20)
    )
    return render_template('subscription.html',
                           user=current_user,
                           days_left=current_user.days_remaining(),
                           room_count=room_count,
                           requires_pro=requires_pro)

@app.route('/pay-subscription', methods=['POST'])
@login_required
def pay_subscription():
    if current_user.role != 'landlord':
        flash('Only landlord accounts can purchase a subscription.', 'danger')
        return redirect(url_for('subscription_page'))
    plan = request.form.get('plan', 'basic')
    if plan not in {'basic', 'pro'}:
        flash('Choose a valid subscription plan.', 'danger')
        return redirect(url_for('subscription_page'))
    room_count = current_user.room_count() if current_user.role == 'landlord' else 0
    requires_pro = current_user.role == 'landlord' and room_count > 20
    if requires_pro and plan == 'basic':
        flash('Your landlord account has more than 20 rooms. Choose Pro to continue.', 'danger')
        return redirect(url_for('subscription_page'))
    phone = format_phone(request.form.get('phone'))

    if not phone:
        flash('Enter your phone number to pay for the subscription.', 'danger')
        return redirect(url_for('subscription_page'))
    if not re.fullmatch(r'254(?:7|1)\d{8}', phone):
        flash('Use a valid phone number in the format 07XXXXXXXX or 01XXXXXXXX.', 'danger')
        return redirect(url_for('subscription_page'))

    amount = 500 if plan == 'basic' else 1000

    if not all((PASSKEY, CONSUMER_KEY, CONSUMER_SECRET, BUSINESS_SHORTCODE)):
        flash('M-Pesa is not configured yet. Set the Daraja credentials in the environment.', 'danger')
        return redirect(url_for('subscription_page'))

    if not valid_callback_url(SUBSCRIPTION_CALLBACK_URL):
        flash('M-Pesa is not configured yet. Set MPESA_SUBSCRIPTION_CALLBACK_URL to a public HTTPS callback URL.', 'danger')
        return redirect(url_for('subscription_page'))
    requested_at = datetime.utcnow()
    try:
        response_data = stk_push2(
            phone,
            amount,
            account_reference=f'SUB_Landlord{current_user.id}_{plan}',
            description=f'BomaManager {plan} Subscription',
            consumer_key=CONSUMER_KEY,
            consumer_secret=CONSUMER_SECRET,
            business_shortcode=BUSINESS_SHORTCODE,
            passkey=PASSKEY,
            callback_url=SUBSCRIPTION_CALLBACK_URL,
        )
    except (requests.RequestException, ValueError):
        app.logger.exception(
            'Subscription STK request failed for landlord %s',
            current_user.id,
        )
        flash('M-Pesa is temporarily unavailable. Please try again or use bank transfer.', 'danger')
        return redirect(url_for('subscription_page'))
    if str(response_data.get('ResponseCode')) == '0':
        checkout_request_id = response_data.get('CheckoutRequestID')
        if not isinstance(checkout_request_id, str) or not checkout_request_id.strip():
            app.logger.error(
                'Daraja accepted subscription payment for landlord %s without a CheckoutRequestID',
                current_user.id,
            )
            flash('M-Pesa accepted the request, but we could not track its confirmation. Contact support before retrying.', 'danger')
            return redirect(url_for('subscription_page'))

        payment_attempt = SubscriptionPaymentAttempt(
            checkout_request_id=checkout_request_id,
            merchant_request_id=response_data.get('MerchantRequestID'),
            user_id=current_user.id,
            plan=plan,
            requested_at=requested_at,
        )
        try:
            db.session.add(payment_attempt)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception(
                'Could not record subscription payment attempt %s for landlord %s',
                checkout_request_id,
                current_user.id,
            )
            flash('M-Pesa accepted the request, but confirmation tracking failed. Contact support before retrying.', 'danger')
            return redirect(url_for('subscription_page'))
        flash(f'STK Push sent to {phone} for Ksh {amount}. Enter your M-Pesa PIN.', 'success')
    else:
        message = response_data.get('errorMessage') or response_data.get('ResponseDescription') or 'M-Pesa rejected the request.'
        flash(f'M-Pesa payment could not start: {message}', 'danger')
    return redirect(url_for('subscription_page'))

@app.route('/bank-subscription-payment', methods=['POST'])
@login_required
def bank_subscription_payment():
    plan = request.form.get('plan', 'basic')
    if plan not in {'basic', 'pro'}:
        flash('Choose a valid subscription plan.', 'danger')
        return redirect(url_for('subscription_page'))
    room_count = current_user.room_count() if current_user.role == 'landlord' else 0
    requires_pro = current_user.role == 'landlord' and room_count > 20
    if requires_pro and plan == 'basic':
        flash('Your landlord account has more than 20 rooms. Choose Pro to continue.', 'danger')
        return redirect(url_for('subscription_page'))
    reference = (request.form.get('reference') or '').strip()
    if not reference:
        flash('Enter the bank transfer reference so we can confirm your payment.', 'danger')
        return redirect(url_for('subscription_page'))

    amount = Decimal('500' if plan == 'basic' else '1000')
    payment = BankSubscriptionPayment(
        user_id=current_user.id,
        plan=plan,
        amount=amount,
        reference=reference,
    )
    db.session.add(payment)
    db.session.commit()
    flash('Bank payment submitted for administrator confirmation.', 'success')
    return redirect(url_for('subscription_page'))

@app.route('/api/mpesa/callback/subscription', methods=['POST'])
def subscription_callback():
    if not mpesa_callback_source_allowed():
        app.logger.warning('Rejected subscription callback from unapproved source %s', request.remote_addr)
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})
    try:
        data = request.get_json(silent=True) or {}
        cb = data['Body']['stkCallback']
        if str(cb['ResultCode']) != '0':
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        checkout_request_id = cb.get('CheckoutRequestID')
        if not checkout_request_id:
            app.logger.error('Subscription callback did not include a CheckoutRequestID')
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        attempt = SubscriptionPaymentAttempt.query.filter_by(
            checkout_request_id=checkout_request_id
        ).first()
        if not attempt:
            app.logger.error(
                'Ignoring unrecognized subscription callback for checkout %s',
                checkout_request_id,
            )
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})
        if attempt.processed_at:
            app.logger.info(
                'Ignoring duplicate subscription callback for checkout %s',
                checkout_request_id,
            )
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        landlord = db.session.get(User, attempt.user_id)
        if (
            not landlord
            or landlord.role != 'landlord'
            or attempt.plan not in {'basic', 'pro'}
            or (
                attempt.merchant_request_id
                and cb.get('MerchantRequestID') != attempt.merchant_request_id
            )
        ):
            attempt.outcome = 'rejected'
            attempt.processed_at = datetime.utcnow()
            db.session.commit()
            app.logger.error(
                'Rejected invalid subscription payment attempt %s for landlord %s',
                checkout_request_id,
                attempt.user_id,
            )
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        callback_metadata = cb.get('CallbackMetadata')
        items = callback_metadata.get('Item') if isinstance(callback_metadata, dict) else None
        if not isinstance(items, list):
            app.logger.error(
                'Subscription callback for checkout %s did not include payment metadata',
                checkout_request_id,
            )
            attempt.outcome = 'rejected'
            attempt.processed_at = datetime.utcnow()
            db.session.commit()
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})
        metadata = {
            item['Name']: item.get('Value')
            for item in items
            if isinstance(item, dict) and isinstance(item.get('Name'), str)
        }
        try:
            paid_amount = Decimal(str(metadata.get('Amount')))
        except (InvalidOperation, TypeError, ValueError):
            paid_amount = Decimal('NaN')
        expected_amount = Decimal('500' if attempt.plan == 'basic' else '1000')
        receipt = metadata.get('MpesaReceiptNumber')
        if (
            not paid_amount.is_finite()
            or paid_amount != expected_amount
            or not isinstance(receipt, str)
            or not receipt.strip()
        ):
            app.logger.error(
                'Rejected subscription callback with invalid payment details for checkout %s',
                checkout_request_id,
            )
            attempt.outcome = 'rejected'
            attempt.processed_at = datetime.utcnow()
            db.session.commit()
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        if (
            landlord.subscription_admin_updated_at
            and attempt.requested_at <= landlord.subscription_admin_updated_at
        ):
            attempt.outcome = 'superseded'
            attempt.processed_at = datetime.utcnow()
            db.session.commit()
            app.logger.info(
                'Ignored subscription callback %s because a later admin action updated landlord %s',
                checkout_request_id,
                landlord.id,
            )
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        if attempt.plan == 'basic' and landlord.room_count() > 20:
            attempt.outcome = 'rejected'
            attempt.processed_at = datetime.utcnow()
            db.session.commit()
            app.logger.error(
                'Rejected Basic subscription callback for landlord %s with more than 20 rooms',
                landlord.id,
            )
            return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

        landlord.subscription_status = 'active'
        landlord.subscription_plan = attempt.plan
        landlord.subscription_expiry = datetime.utcnow() + timedelta(days=30)
        attempt.outcome = 'activated'
        attempt.processed_at = datetime.utcnow()
        db.session.commit()
        app.logger.info(
            'Subscription activated: landlord %s, plan %s, 30 days',
            landlord.id,
            attempt.plan,
        )
    except (KeyError, TypeError, ValueError) as error:
        db.session.rollback()
        app.logger.error('Invalid subscription callback payload: %s', error)
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception('Database error processing subscription callback')
        return jsonify({"ResultCode": 1, "ResultDesc": "Payment processing failed"}), 500
    except Exception:
        db.session.rollback()
        app.logger.exception('Unexpected error processing subscription callback')
        return jsonify({"ResultCode": 1, "ResultDesc": "Payment processing failed"}), 500
    return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})
@app.route('/logout', methods=['POST'])
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))
if __name__ == '__main__':
    app.run(debug=APP_ENV == 'development')
