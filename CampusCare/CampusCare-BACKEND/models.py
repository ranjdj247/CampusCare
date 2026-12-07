"""Database models and shared complaint JSON serialization."""
from database import db
import json
import hashlib

BUILTIN_CATEGORIES = ['Classroom', 'Hostel', 'Transport', 'Illegal Activities', 'Safety and Security']

class AllowedStudent(db.Model):
    usn = db.Column(db.String(50), primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey('student_batch.id'), nullable=True)
    semester = db.Column(db.Integer, nullable=True)

class StudentBatch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    branch = db.Column(db.String(50), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    students = db.relationship('AllowedStudent', backref='batch', cascade='all, delete-orphan')
    __table_args__ = (db.UniqueConstraint('branch', 'year'),)

class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    usn = db.Column(db.String(50), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    branch = db.Column(db.String(50), nullable=False)
    semester = db.Column(db.Integer, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    profile_photo = db.Column(db.Text, nullable=True)

class Admin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    name = db.Column(db.String(100), nullable=True)
    role = db.Column(db.String(50), nullable=True)
    profile_photo = db.Column(db.Text, nullable=True)
    assigned_categories = db.Column(db.Text, nullable=True)

class ComplaintCategory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    fields = db.Column(db.Text, nullable=False)
    builtin = db.Column(db.Boolean, nullable=False, default=False)

class AdminSeedState(db.Model):
    key = db.Column(db.String(50), primary_key=True)

class RetiredComplaintCategory(db.Model):
    name = db.Column(db.String(50), primary_key=True)
    handler_ids = db.Column(db.Text, nullable=True)

def category_catalog(include_retired=False):
    retired = {row.name for row in RetiredComplaintCategory.query.all()}
    catalog = [
        {'name': category.name, 'builtin': bool(category.builtin), 'fields': json.loads(category.fields)}
        for category in ComplaintCategory.query.order_by(ComplaintCategory.name).all()
    ]
    catalog.sort(key=lambda c: (BUILTIN_CATEGORIES.index(c['name']) if c['name'] in BUILTIN_CATEGORIES else len(BUILTIN_CATEGORIES), c['name'].casefold()))
    for category in catalog:
        category['retired'] = category['name'] in retired
    return catalog if include_retired else [category for category in catalog if not category['retired']]

def is_management_admin(admin):
    return admin.email.lower() == 'admin@gmail.com' and admin.role == 'Admin'

def configured_categories(admin):
    if is_management_admin(admin):
        return []
    if admin.assigned_categories is not None:
        return json.loads(admin.assigned_categories)
    if admin.email.lower() == 'studentwelfare@gmail.com':
        return ['Hostel', 'Illegal Activities', 'Safety and Security']
    if admin.email.lower() in ('principle@gmail.com', 'principal@gmail.com'):
        return ['Classroom', 'Transport', 'Illegal Activities', 'Safety and Security']
    return []

def active_assigned_categories(admin):
    active = {c['name'] for c in category_catalog()}
    return [name for name in configured_categories(admin) if name in active]

def assigned_categories(admin):
    if is_management_admin(admin):
        return []
    names = set(active_assigned_categories(admin))
    for retired in RetiredComplaintCategory.query.all():
        if admin.id in json.loads(retired.handler_ids or '[]'):
            names.add(retired.name)
    return sorted(names)

FINAL_STATUSES = ('Resolved-Closed', 'Closed (Confidential)')

def historical_admin_key(admin):
    # A recreated account cannot inherit the previous account's history
    # merely because SQLite reused an integer ID.
    return hashlib.sha256(f'{admin.id}:{admin.password}'.encode()).hexdigest()

def open_category_complaints(name):
    return Complaint.query.filter(
        Complaint.category == name,
        Complaint.admin_archived.is_(False),
        db.or_(Complaint.status.is_(None), Complaint.status.notin_(FINAL_STATUSES))
    ).first() is not None

def maintain_retired_categories():
    """Retain fixed handlers for pending retired-category complaints, then purge
    the category definition and temporary routing after the final closure.
    Complaint and support history are never deleted."""
    db.session.flush()
    staff = [a for a in Admin.query.order_by(Admin.id).all() if not is_management_admin(a)]
    staff_ids = {a.id for a in staff}
    preferred = next((a for a in staff if (a.role or '').casefold() == 'principal'), staff[0] if staff else None)
    for retired in RetiredComplaintCategory.query.all():
        if retired.handler_ids is None:
            handlers = {a.id for a in staff if retired.name in configured_categories(a)}
        else:
            handlers = set(json.loads(retired.handler_ids)) & staff_ids
        pending = open_category_complaints(retired.name)
        # Repair legacy orphaned categories or hand off cases if an earlier
        # administrator was removed.
        if pending and not handlers and preferred:
            handlers.add(preferred.id)
        retired.handler_ids = json.dumps(sorted(handlers))
        for admin in staff:
            configured = configured_categories(admin)
            if retired.name in configured:
                admin.assigned_categories = json.dumps([name for name in configured if name != retired.name])
        if not pending:
            # Store historical ownership on the complaint itself so admin
            # history still works without retaining the deleted category.
            for complaint in Complaint.query.filter_by(category=retired.name).all():
                if complaint.retired_admin_ids is None:
                    complaint.retired_admin_ids = json.dumps(sorted(historical_admin_key(a) for a in staff if a.id in handlers))
            category = ComplaintCategory.query.filter_by(name=retired.name).first()
            if category:
                db.session.delete(category)
            db.session.delete(retired)

def infer_admin_role(email):
    local = email.strip().casefold().split('@', 1)[0]
    if email.strip().casefold() == 'admin@gmail.com':
        return 'Admin'
    if local in ('principal', 'principle'):
        return 'Principal'
    if local in ('studentwelfare', 'welfare'):
        return 'Student Welfare Officer'
    if local.startswith('hod') or local.endswith('hod'):
        return 'HOD'
    return 'Administrator'

class Complaint(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    complaint_id = db.Column(db.String(50), unique=True, nullable=False)
    category = db.Column(db.String(50), nullable=False)
    issue = db.Column(db.String(100), nullable=True)
    location = db.Column(db.String(100), nullable=True)
    building = db.Column(db.String(100), nullable=True)
    room_no = db.Column(db.String(50), nullable=True)
    warden_name = db.Column(db.String(100), nullable=True)
    food_issue = db.Column(db.String(100), nullable=True)
    sub_category = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    driver_name = db.Column(db.String(100), nullable=True)
    bus_no = db.Column(db.String(50), nullable=True)
    comment = db.Column(db.Text, nullable=True)
    custom_details = db.Column(db.Text, nullable=True)
    retired_admin_ids = db.Column(db.Text, nullable=True)
    user_name = db.Column(db.String(100), nullable=False)
    usn = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    date = db.Column(db.String(50), nullable=False)
    resolved_date = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(50), default='Pending')
    support_count = db.Column(db.Integer, default=1)
    admin_archived = db.Column(db.Boolean, nullable=False, default=False)
    admin_note = db.Column(db.Text, nullable=True)
    student_dismissed = db.Column(db.Boolean, nullable=False, default=False)
    
    support_notes = db.relationship('SupportComment', backref='complaint', lazy=True, cascade='all, delete-orphan')

class SupportComment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    complaint_db_id = db.Column(db.Integer, db.ForeignKey('complaint.id'), nullable=False)
    comment = db.Column(db.Text, nullable=False)
    user_name = db.Column(db.String(100), nullable=False)
    usn = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    date = db.Column(db.String(50), nullable=False)

def serialize_complaint(c, include_admin_fields=False):
    support_notes_list = [{
        'comment': note.comment,
        'userName': note.user_name,
        'usn': note.usn,
        'email': note.email,
        'date': note.date
    } for note in c.support_notes]

    return {
        'id': c.complaint_id,
        'db_id': c.id,
        'category': c.category,
        'issue': c.issue,
        'location': c.location,
        'building': c.building,
        'roomNo': c.room_no,
        'wardenName': c.warden_name,
        'foodIssue': c.food_issue,
        'subCategory': c.sub_category,
        'phone': c.phone,
        'driverName': c.driver_name,
        'busNo': c.bus_no,
        'comment': c.comment,
        'customDetails': json.loads(c.custom_details) if c.custom_details else {},
        'userName': c.user_name,
        'usn': c.usn,
        'email': c.email,
        'date': c.date,
        'resolvedDate': c.resolved_date,
        'status': c.status,
        'supportCount': c.support_count,
        'supportNotes': support_notes_list,
        'adminArchived': bool(c.admin_archived),
        'studentDismissed': bool(c.student_dismissed),
        **({'adminNote': c.admin_note} if include_admin_fields else {})
    }
