from flask import Blueprint, render_template, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from datetime import datetime, timedelta
import secrets
import os
from urllib.parse import urlsplit
from sqlalchemy import or_

admin_bp = Blueprint('admin', __name__)

ADMIN_EMAIL = os.getenv('ADMIN_EMAIL', '').strip().lower()
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', '')
ADMIN_PASSWORD_HASH = generate_password_hash(ADMIN_PASSWORD) if ADMIN_PASSWORD else None

def admin_credentials_valid(email, password):
    return bool(ADMIN_PASSWORD_HASH) and email.strip().lower() == ADMIN_EMAIL and check_password_hash(ADMIN_PASSWORD_HASH, password)

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'is_super_admin' not in session:
            return redirect(url_for('admin.admin_login'))
        return f(*args, **kwargs)
    return decorated_function

def record_admin_action(db, AuditLog, action, target_email):
    db.session.add(AuditLog(
        admin_email=session.get('admin_email', 'super admin'),
        action=action,
        target_email=target_email,
    ))

def effective_subscription_status(landlord, now=None):
    now = now or datetime.now()
    if landlord.subscription_status == 'active':
        if not landlord.subscription_expiry or landlord.subscription_expiry <= now:
            return 'expired'
    elif landlord.subscription_status == 'trial':
        if not landlord.trial_ends_at or landlord.trial_ends_at <= now:
            return 'expired'
    return landlord.subscription_status

def activation_details(default_plan='basic'):
    plan = request.form.get('plan', default_plan).strip().lower()
    if plan not in {'basic', 'pro'}:
        flash('Choose a valid subscription plan.', 'error')
        return None

    try:
        days = int(request.form.get('days', 30))
    except (TypeError, ValueError):
        flash('Enter a valid subscription duration between 1 and 366 days.', 'error')
        return None
    if not 1 <= days <= 366:
        flash('Enter a valid subscription duration between 1 and 366 days.', 'error')
        return None

    return plan, days

def admin_redirect(default):
    target = request.form.get('next', '')
    parsed = urlsplit(target)
    is_local_path = (
        target.startswith('/')
        and not target.startswith('//')
        and '\\' not in target
        and not parsed.scheme
        and not parsed.netloc
    )
    if is_local_path:
        return redirect(target)
    return redirect(default)

@admin_bp.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        if admin_credentials_valid(email, password):
            session['is_super_admin'] = True
            session['role'] = 'super_admin'
            session['admin_email'] = email
            return redirect(url_for('admin.admin_dashboard'))
        else:
            flash('Wrong admin email or password', 'error')
    return render_template('admin_login.html')

@admin_bp.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    from app import AuditLog, BankSubscriptionPayment, Payment, Property, Room, User, db
    from maintenance import is_maintenance_on

    search = request.args.get('q', '').strip()
    status = request.args.get('status', 'all').strip().lower()
    landlord_query = User.query.filter_by(role='landlord')
    if search:
        landlord_query = landlord_query.filter(or_(User.name.ilike(f'%{search}%'), User.email.ilike(f'%{search}%')))
    landlords = landlord_query.order_by(User.id.desc()).all()
    landlord_rows = []
    now = datetime.utcnow()
    for landlord in landlords:
        properties = Property.query.filter_by(landlord_id=landlord.id).all()
        active_properties = [
            property
            for property in properties
            if landlord.archived_at is None and property.archived_at is None
        ]
        rooms = [
            room
            for property in active_properties
            for room in property.rooms
            if room.archived_at is None
        ]
        landlord_rows.append({
            'user': landlord,
            'archived': landlord.archived_at is not None,
            'subscription_status': effective_subscription_status(landlord, now),
            'property_count': len(active_properties),
            'room_count': len(rooms),
            'occupied_count': sum(
                room.is_occupied
                and room.archived_at is None
                and room.property.archived_at is None
                for room in rooms
            ),
            'tenant_count': User.query.filter_by(landlord_id=landlord.id, role='tenant').count(),
        })
    if status in {'active', 'expired', 'trial'}:
        landlord_rows = [row for row in landlord_rows if row['subscription_status'] == status]

    total_properties = Property.query.count()
    total_rooms = Room.query.count()
    total_tenants = User.query.filter_by(role='tenant').count()
    occupied_rooms = Room.query.filter_by(is_occupied=True).count()
    recent_payments = Payment.query.order_by(Payment.date_paid.desc()).limit(20).all()
    audit_logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(12).all()
    maintenance_state = is_maintenance_on()
    bank_payments = BankSubscriptionPayment.query.filter_by(status='pending').order_by(
        BankSubscriptionPayment.submitted_at.asc()
    ).all()

    return render_template('admin_dashboard.html',
                         total_landlords=len(landlord_rows),
                         total_properties=total_properties,
                         total_rooms=total_rooms,
                         total_tenants=total_tenants,
                         occupied_rooms=occupied_rooms,
                         landlord_rows=landlord_rows,
                         recent_payments=recent_payments,
                         audit_logs=audit_logs,
                         search=search,
                         status=status,
                         maintenance=maintenance_state,
                         bank_payments=bank_payments)

@admin_bp.route('/admin/landlord/<int:user_id>')
@admin_required
def landlord_detail(user_id):
    from app import Payment, Property, Room, User

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    properties = Property.query.filter_by(landlord_id=landlord.id).order_by(Property.name).all()
    rooms = Room.query.join(Property).filter(Property.landlord_id == landlord.id).order_by(Room.room_number).all()
    tenants = User.query.filter_by(landlord_id=landlord.id, role='tenant').order_by(User.name, User.email).all()
    payments = Payment.query.join(Room).join(Property).filter(
        Property.landlord_id == landlord.id
    ).order_by(Payment.date_paid.desc()).limit(30).all()

    return render_template(
        'admin_landlord.html',
        landlord=landlord,
        properties=properties,
        rooms=rooms,
        tenants=tenants,
        payments=payments,
        occupied_rooms=sum(room.is_occupied for room in rooms),
        room_count=len(rooms),
    )

@admin_bp.route('/admin/logout', methods=['POST'])
def admin_logout():
    session.pop('is_super_admin', None)
    session.pop('role', None)
    session.pop('admin_email', None)
    return redirect(url_for('admin.admin_login'))

@admin_bp.route('/admin/landlord/<int:user_id>/activate', methods=['POST'])
@admin_required
def activate_landlord(user_id):
    from app import AuditLog, User, db

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    details = activation_details()
    if details is None:
        return admin_redirect(url_for('admin.landlord_detail', user_id=landlord.id))
    plan, days = details
    if plan == 'basic' and landlord.room_count() > 20:
        flash('This landlord has more than 20 rooms and requires the Pro plan.', 'error')
        return admin_redirect(url_for('admin.landlord_detail', user_id=landlord.id))

    updated_at = datetime.utcnow()
    landlord.subscription_status = 'active'
    landlord.subscription_plan = plan
    landlord.subscription_expiry = updated_at + timedelta(days=days)
    landlord.subscription_admin_updated_at = updated_at
    record_admin_action(db, AuditLog, f'Activated {plan} plan for {days} days', landlord.email)
    db.session.commit()
    flash(f'{landlord.email} activated on the {plan} plan for {days} days.', 'success')
    return admin_redirect(url_for('admin.landlord_detail', user_id=landlord.id))

@admin_bp.route('/admin/landlord/<int:user_id>/deactivate', methods=['POST'])
@admin_required
def deactivate_landlord(user_id):
    from app import AuditLog, User, db

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    updated_at = datetime.utcnow()
    landlord.subscription_status = 'expired'
    landlord.subscription_expiry = updated_at
    landlord.subscription_admin_updated_at = updated_at
    record_admin_action(db, AuditLog, 'Deactivated subscription', landlord.email)
    db.session.commit()
    flash(f'{landlord.email} subscription deactivated.', 'success')
    return admin_redirect(url_for('admin.landlord_detail', user_id=landlord.id))

@admin_bp.route('/admin/toggle-landlord/<int:user_id>', methods=['POST'])
@admin_required
def toggle_landlord(user_id):
    from app import AuditLog, User, db

    user = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    if user.subscription_status == 'active':
        updated_at = datetime.utcnow()
        user.subscription_status = 'expired'
        user.subscription_expiry = updated_at
        user.subscription_admin_updated_at = updated_at
        message = f'{user.email} subscription deactivated.'
        action = 'Deactivated subscription'
    else:
        current_plan = user.subscription_plan if user.subscription_plan in {'basic', 'pro'} else 'basic'
        details = activation_details(current_plan)
        if details is None:
            return admin_redirect(url_for('admin.admin_dashboard'))
        plan, days = details
        if plan == 'basic' and user.room_count() > 20:
            flash('This landlord has more than 20 rooms and requires the Pro plan.', 'error')
            return admin_redirect(url_for('admin.admin_dashboard'))
        updated_at = datetime.utcnow()
        user.subscription_status = 'active'
        user.subscription_plan = plan
        user.subscription_expiry = updated_at + timedelta(days=days)
        user.subscription_admin_updated_at = updated_at
        message = f'{user.email} activated on the {plan} plan for {days} days.'
        action = f'Activated {plan} plan for {days} days'
    record_admin_action(db, AuditLog, action, user.email)
    db.session.commit()
    flash(message, 'success')
    return admin_redirect(url_for('admin.admin_dashboard'))

@admin_bp.route('/admin/landlord/<int:user_id>/reset-password', methods=['POST'])
@admin_required
def reset_landlord_password(user_id):
    from app import AuditLog, User, bcrypt, db

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    temporary_password = secrets.token_urlsafe(9)
    landlord.password = bcrypt.generate_password_hash(temporary_password).decode('utf-8')
    landlord.must_change_password = True
    record_admin_action(db, AuditLog, 'Generated temporary password', landlord.email)
    db.session.commit()
    flash(f'Temporary password for {landlord.email}: {temporary_password}', 'warning')
    return redirect(url_for('admin.admin_dashboard'))

@admin_bp.route('/admin/bank-payment/<int:payment_id>/approve', methods=['POST'])
@admin_required
def approve_bank_subscription(payment_id):
    from app import BankSubscriptionPayment, AuditLog, User, db

    payment = db.session.get(BankSubscriptionPayment, payment_id)
    if not payment or payment.status != 'pending':
        flash('This bank payment has already been reviewed.', 'error')
        return redirect(url_for('admin.admin_dashboard'))
    landlord = db.session.get(User, payment.user_id)
    if not landlord or landlord.role != 'landlord':
        flash('The landlord account is no longer available.', 'error')
        return redirect(url_for('admin.admin_dashboard'))
    landlord.subscription_status = 'active'
    landlord.subscription_plan = payment.plan
    landlord.subscription_expiry = datetime.utcnow() + timedelta(days=30)
    landlord.subscription_admin_updated_at = datetime.utcnow()
    payment.status = 'approved'
    payment.reviewed_at = datetime.utcnow()
    payment.reviewed_by = session.get('admin_email', 'super admin')
    record_admin_action(db, AuditLog, f'Approved bank {payment.plan} subscription payment', landlord.email)
    db.session.commit()
    flash('Bank subscription payment approved.', 'success')
    return redirect(url_for('admin.admin_dashboard'))


@admin_bp.route('/admin/bank-payment/<int:payment_id>/reject', methods=['POST'])
@admin_required
def reject_bank_subscription(payment_id):
    from app import BankSubscriptionPayment, AuditLog, User, db

    payment = db.session.get(BankSubscriptionPayment, payment_id)
    if not payment or payment.status != 'pending':
        flash('This bank payment has already been reviewed.', 'error')
        return redirect(url_for('admin.admin_dashboard'))
    landlord = db.session.get(User, payment.user_id)
    payment.status = 'rejected'
    payment.reviewed_at = datetime.utcnow()
    payment.reviewed_by = session.get('admin_email', 'super admin')
    if landlord:
        record_admin_action(db, AuditLog, 'Rejected bank subscription payment', landlord.email)
    db.session.commit()
    flash('Bank subscription payment rejected.', 'warning')
    return redirect(url_for('admin.admin_dashboard'))


@admin_bp.route('/admin/landlord/<int:user_id>/delete', methods=['POST'])
@admin_required
def delete_landlord(user_id):
    from app import (
        AuditLog,
        Property,
        Room,
        User,
        db,
        utcnow,
    )

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    if landlord.archived_at is not None:
        flash(f'{landlord.email} is already archived.', 'warning')
        return redirect(url_for('admin.admin_dashboard'))
    occupied_rooms = Room.query.join(Property).filter(
        Property.landlord_id == landlord.id,
        Property.archived_at.is_(None),
        Room.archived_at.is_(None),
        or_(Room.tenant_id.is_not(None), Room.is_occupied.is_(True)),
    ).count()
    if occupied_rooms:
        flash(
            f'Vacate all {occupied_rooms} occupied room(s) before archiving this landlord.',
            'warning',
        )
        return redirect(url_for('admin.admin_dashboard'))
    archived_at = utcnow()
    landlord.archived_at = archived_at
    record_admin_action(db, AuditLog, 'Archived landlord account', landlord.email)
    db.session.commit()

    flash(f'{landlord.email} was archived. Property and payment history was retained.', 'success')
    return redirect(url_for('admin.admin_dashboard'))


@admin_bp.route('/admin/landlord/<int:user_id>/restore', methods=['POST'])
@admin_required
def restore_landlord(user_id):
    from app import AuditLog, User, db

    landlord = User.query.filter_by(id=user_id, role='landlord').first_or_404()
    if landlord.archived_at is None:
        flash(f'{landlord.email} is already active.', 'warning')
        return redirect(url_for('admin.admin_dashboard'))
    landlord.archived_at = None
    record_admin_action(db, AuditLog, 'Restored landlord account', landlord.email)
    db.session.commit()

    flash(f'{landlord.email} was restored.', 'success')
    return redirect(url_for('admin.admin_dashboard'))