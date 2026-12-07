"""Admin complaints, history, status updates and official student CSV batches."""
from flask import Blueprint, request, jsonify, g
from datetime import datetime
import csv
import io
import hashlib
import json
import base64
import binascii
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from database import db
from models import AllowedStudent, StudentBatch, Student, Admin, Complaint, ComplaintCategory, RetiredComplaintCategory, serialize_complaint, infer_admin_role, category_catalog, is_management_admin, assigned_categories, active_assigned_categories, maintain_retired_categories, open_category_complaints, historical_admin_key, FINAL_STATUSES, BUILTIN_CATEGORIES
from werkzeug.security import generate_password_hash
import re
from authentication import require_batch_admin, BRANCHES, branch_key

admin_bp = Blueprint('admin_dashboard', __name__)

def serialize_admin(admin):
    # Never expose password hashes or authentication tokens in profile data.
    return {
        'id': admin.id, 'name': admin.name or '', 'email': admin.email,
        'role': admin.role or infer_admin_role(admin.email),
        'profilePhoto': admin.profile_photo, 'assignedCategories': active_assigned_categories(admin),
        'canManage': is_management_admin(admin)
    }

def valid_admin_photo(photo):
    if not isinstance(photo, str) or len(photo) > 2_800_000:
        return False
    header, separator, encoded = photo.partition(',')
    if not separator:
        return False
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return False
    if not raw or len(raw) > 2 * 1024 * 1024:
        return False
    return (
        (header == 'data:image/jpeg;base64' and raw.startswith(b'\xff\xd8\xff')) or
        (header == 'data:image/png;base64' and raw.startswith(b'\x89PNG\r\n\x1a\n')) or
        (header == 'data:image/webp;base64' and raw.startswith(b'RIFF') and raw[8:12] == b'WEBP')
    )

@admin_bp.route('/api/admin-profile', methods=['GET'])
@require_batch_admin
def get_admin_profile():
    return jsonify(success=True, admin=serialize_admin(g.current_admin))

@admin_bp.route('/api/admin-profile', methods=['PATCH'])
@require_batch_admin
def update_admin_profile():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data or set(data) - {'name', 'profilePhoto'}:
        return jsonify(success=False, message='Only your name and profile photo can be changed. Login email and role are protected.'), 400
    admin = g.current_admin
    if 'name' in data:
        name = data['name']
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            return jsonify(success=False, message='Enter a valid name of up to 100 characters.'), 400
    if 'profilePhoto' in data and data['profilePhoto'] is not None and not valid_admin_photo(data['profilePhoto']):
        return jsonify(success=False, message='Select a PNG, JPEG or WebP image up to 2 MB.'), 400
    if 'name' in data:
        admin.name = ' '.join(data['name'].split())
    if 'profilePhoto' in data:
        admin.profile_photo = data['profilePhoto']
    db.session.commit()
    return jsonify(success=True, message='Profile updated successfully.', admin=serialize_admin(admin))

@admin_bp.route('/api/admin-details', methods=['GET'])
@require_batch_admin
def list_admin_details():
    admins = Admin.query.order_by(Admin.role, Admin.name, Admin.email).all()
    directory = []
    for admin in admins:
        record = serialize_admin(admin)
        if is_management_admin(admin):
            record['email'] = None
        directory.append(record)
    return jsonify(success=True, admins=directory,
                   currentAdminId=g.current_admin.id, canManage=is_management_admin(g.current_admin),
                   categories=category_catalog())

def management_denied():
    return jsonify(success=False, message='Only the management administrator can perform this action.'), 403

def validate_assignments(values):
    names = {c['name'] for c in category_catalog()}
    if not isinstance(values, list) or any(not isinstance(v, str) or v not in names for v in values):
        raise ValueError('Choose valid complaint categories.')
    return sorted(set(values))

@admin_bp.route('/api/admin-details', methods=['POST'])
@require_batch_admin
def create_admin():
    if not is_management_admin(g.current_admin):
        return management_denied()
    data = request.get_json(silent=True) or {}
    try:
        name = data.get('name', '').strip()
        email = data.get('email', '').strip().lower()
        role = data.get('role', '').strip()
        password = data.get('password', '')
        categories = validate_assignments(data.get('categories'))
        if not name or len(name)>100 or not re.fullmatch(r'[^\s@]+@gmail\.com', email) or len(email)>120:
            raise ValueError('Enter a valid name and Gmail address.')
        if not role or len(role)>50 or role.casefold() in ('admin','main admin','management admin','management administrator'):
            raise ValueError('Enter a custom role of up to 50 characters. The main management role is reserved.')
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError('Use a password of 8–128 characters.')
        if Admin.query.filter_by(email=email).first() or email == 'admin@gmail.com':
            raise ValueError('This Gmail address is already registered.')
        db.session.add(Admin(name=name, email=email, role=role, password=generate_password_hash(password), assigned_categories=json.dumps(categories)))
        maintain_retired_categories()
        db.session.commit()
    except (ValueError, AttributeError, TypeError) as exc:
        db.session.rollback()
        return jsonify(success=False, message=str(exc)), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify(success=False, message='Admin already exists.'), 409
    return jsonify(success=True, message='Administrator created.'), 201

@admin_bp.route('/api/admin-details/<int:admin_id>', methods=['DELETE'])
@require_batch_admin
def delete_admin(admin_id):
    if not is_management_admin(g.current_admin):
        return management_denied()
    admin = db.session.get(Admin, admin_id)
    if not admin:
        return jsonify(success=False, message='Administrator not found.'), 404
    if admin.email.lower() == 'admin@gmail.com':
        return jsonify(success=False, message='The main management account cannot be deleted.'), 403
    remaining_staff = [a for a in Admin.query.all() if not is_management_admin(a) and a.id != admin.id]
    if not remaining_staff and any(open_category_complaints(r.name) for r in RetiredComplaintCategory.query.all()):
        return jsonify(success=False, message='Add another administrator before removing the last staff member; deleted categories still have unfinished complaints.'), 409
    db.session.delete(admin)
    maintain_retired_categories()
    db.session.commit()
    return jsonify(success=True, message='Administrator removed. Complaint records are preserved.')

@admin_bp.route('/api/admin-details/<int:admin_id>/categories', methods=['PATCH'])
@require_batch_admin
def update_admin_assignments(admin_id):
    if not is_management_admin(g.current_admin):
        return management_denied()
    admin = db.session.get(Admin, admin_id)
    if not admin or is_management_admin(admin):
        return jsonify(success=False, message='Select a regular administrator.'), 400
    try:
        admin.assigned_categories = json.dumps(validate_assignments((request.get_json(silent=True) or {}).get('categories')))
        db.session.commit()
    except ValueError as exc:
        return jsonify(success=False, message=str(exc)), 400
    return jsonify(success=True, message='Category assignments updated.')

@admin_bp.route('/api/complaint-categories', methods=['POST'])
@require_batch_admin
def create_category():
    if not is_management_admin(g.current_admin):
        return management_denied()
    data = request.get_json(silent=True) or {}
    try:
        name = data.get('name', '').strip()
        fields = data.get('fields', [])
        if (not name or len(name)>50 or any(c['name'].casefold()==name.casefold() for c in category_catalog(include_retired=True))
                or name.casefold() in {value.casefold() for value in BUILTIN_CATEGORIES}
                or Complaint.query.filter(db.func.lower(Complaint.category)==name.lower()).first()):
            raise ValueError('Enter a unique category name (up to 50 characters).')
        if not isinstance(fields, list) or not 1 <= len(fields) <= 15:
            raise ValueError('Add 1–15 requirement fields.')
        clean = []
        labels = set()
        for field in fields:
            label = field.get('label', '').strip()
            kind = field.get('type')
            if not label or len(label)>60 or label.casefold() in labels or kind not in ('text', 'textarea', 'number', 'select', 'checkbox'):
                raise ValueError('Each requirement needs a unique label and valid field type.')
            labels.add(label.casefold())
            options = field.get('options', []) if kind in ('select','checkbox') else []
            if kind in ('select','checkbox'):
                if not isinstance(options, list) or len(options)>30 or any(not isinstance(v,str) or not v.strip() or len(v)>100 for v in options):
                    raise ValueError('Enter valid field options.')
                options = [v.strip() for v in options]
                if kind == 'checkbox' and not options:
                    options = ['Yes']
                if not options or len(set(options)) != len(options):
                    raise ValueError('Options must be nonempty and unique.')
            clean.append({'label':label,'type':kind,'required':field.get('required') is True,'options':options})
        ids = data.get('adminIds', [])
        if not isinstance(ids, list) or any(type(i) is not int for i in ids):
            raise ValueError('Invalid administrator selection.')
        for admin_id in set(ids):
            admin = db.session.get(Admin, admin_id)
            if not admin or is_management_admin(admin):
                raise ValueError('Invalid administrator selection.')
            admin.assigned_categories = json.dumps(sorted(set(active_assigned_categories(admin)+[name])))
        db.session.add(ComplaintCategory(name=name, fields=json.dumps(clean)))
        db.session.commit()
    except (ValueError, AttributeError, TypeError) as exc:
        db.session.rollback()
        return jsonify(success=False, message=str(exc)), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify(success=False, message='Category already exists.'), 409
    return jsonify(success=True, message='Complaint category created.'), 201

@admin_bp.route('/api/complaint-categories', methods=['DELETE'])
@require_batch_admin
def delete_complaint_category():
    if not is_management_admin(g.current_admin):
        return management_denied()
    db.session.rollback()
    try:
        db.session.execute(text('BEGIN IMMEDIATE'))
    except OperationalError:
        db.session.rollback()
        return jsonify(success=False, message='The database is busy. Please try again.'), 409
    data = request.get_json(silent=True)
    name = data.get('name') if isinstance(data, dict) else None
    if not isinstance(name, str) or not any(c['name'] == name for c in category_catalog()):
        return jsonify(success=False, message='Active complaint category not found.'), 404
    if open_category_complaints(name) and not any(not is_management_admin(a) for a in Admin.query.all()):
        return jsonify(success=False, message='Add a staff administrator before deleting a category with unfinished complaints.'), 409
    # Snapshot assigned administrators before removing the category from
    # management. Unassigned legacy cases fall back to an existing staff member.
    db.session.add(RetiredComplaintCategory(name=name))
    try:
        maintain_retired_categories()
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify(success=False, message='This category has already been deleted.'), 409
    return jsonify(success=True, message='Category removed. Unfinished complaints remain with their responsible administrator until closure.')

@admin_bp.route('/api/admin-complaints', methods=['GET'])
@require_batch_admin
def get_assigned_complaints():
    if is_management_admin(g.current_admin):
        return jsonify(success=False, message='Main Admin manages administrators and categories only.'), 403
    assigned = assigned_categories(g.current_admin)
    history_key = historical_admin_key(g.current_admin)
    candidates = Complaint.query.filter(db.or_(
        Complaint.category.in_(assigned), Complaint.retired_admin_ids.isnot(None)
    )).all()
    complaints = [c for c in candidates if c.category in assigned or (
        c.status in FINAL_STATUSES and history_key in json.loads(c.retired_admin_ids or '[]')
    )]
    return jsonify(success=True, complaints=[serialize_complaint(c, include_admin_fields=True) for c in complaints])

def sync_plan(current, incoming):
    """Both dictionaries are keyed by the permanent, normalized USN."""
    return {
        'added': len(incoming.keys() - current.keys()),
        'removed': len(current.keys() - incoming.keys()),
        'updated': sum(current[usn] != incoming[usn] for usn in current.keys() & incoming.keys()),
        'unchanged': sum(current[usn] == incoming[usn] for usn in current.keys() & incoming.keys())
    }

def sync_fingerprint(batch, current, incoming):
    payload = json.dumps([batch.id, batch.branch, batch.year, current, incoming],
                         sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()

@admin_bp.route('/api/student-batches', methods=['GET'])
@require_batch_admin
def list_student_batches():
    if not is_management_admin(g.current_admin):
        return jsonify(success=False, message='Only Main Admin can manage student batches.'), 403
    batches = StudentBatch.query.all()
    batches.sort(key=lambda b: (BRANCHES.get(branch_key(b.branch), b.branch), -b.year))
    return jsonify(success=True, batches=[{
        'id': batch.id, 'branch': BRANCHES.get(branch_key(batch.branch), batch.branch), 'year': batch.year,
        'students': [{'name': s.name, 'usn': s.usn, 'semester': s.semester} for s in sorted(batch.students, key=lambda s: s.usn)]
    } for batch in batches])

@admin_bp.route('/api/student-batches', methods=['POST'])
@admin_bp.route('/api/student-batches/<int:batch_id>/update', methods=['POST'])
@require_batch_admin
def upload_student_batch(batch_id=None):
    if not is_management_admin(g.current_admin):
        return jsonify(success=False, message='Only Main Admin can manage student batches.'), 403
    # For a confirmed sync, lock SQLite writes before reading the current
    # roster, so another update cannot change it between preview validation
    # and commit. The authentication decorator only performed reads.
    if batch_id is not None and request.form.get('preview') != 'true':
        db.session.rollback()
        try:
            db.session.execute(text('BEGIN IMMEDIATE'))
        except OperationalError:
            db.session.rollback()
            return jsonify(success=False, message='The database is busy. Preview and try again.'), 409
    batch = None
    if batch_id is not None:
        batch = db.session.get(StudentBatch, batch_id)
        if not batch:
            return jsonify(success=False, message='Batch not found.'), 404
        branch, year = batch.branch, batch.year
    else:
        branch = request.form.get('branch', '').strip()
        try:
            year = int(request.form.get('year', ''))
        except ValueError:
            return jsonify(success=False, message='Enter a valid batch year.'), 400
    selected_branch = branch_key(branch)
    if selected_branch is None or not 1900 <= year <= datetime.now().year:
        return jsonify(success=False, message='Enter a valid branch and admission year.'), 400
    branch = BRANCHES[selected_branch]
    upload = request.files.get('file')
    if not upload or not upload.filename.lower().endswith('.csv'):
        return jsonify(success=False, message='Select a CSV file.'), 400
    if batch is None and any(branch_key(b.branch) == selected_branch for b in StudentBatch.query.filter_by(year=year).all()):
        return jsonify(success=False, message='This branch and batch year already exist.'), 409
    try:
        reader = csv.DictReader(io.StringIO(upload.read().decode('utf-8-sig'), newline=''), strict=True)
        headers = {h.strip().lower().replace(' ', '_'): h for h in (reader.fieldnames or [])}
        if not {'name', 'usn', 'admission_year', 'branch', 'semester'} <= headers.keys():
            raise ValueError('CSV must have name, usn, admission_year, branch and semester columns.')
        rows = []
        seen = set()
        for line, row in enumerate(reader, start=2):
            name = ' '.join((row.get(headers['name']) or '').split())
            usn = (row.get(headers['usn']) or '').strip().upper()
            admission = (row.get(headers['admission_year']) or '').strip()
            row_branch = (row.get(headers['branch']) or '').strip()
            semester_text = (row.get(headers['semester']) or '').strip()
            if not name and not usn and not admission and not row_branch and not semester_text:
                continue
            if not name or len(name) > 100 or not usn or len(usn) > 50 or not usn.isalnum():
                raise ValueError(f'Row {line}: invalid name or USN.')
            if admission != str(year):
                raise ValueError(f'Row {line}: admission year must match the selected batch year.')
            if branch_key(row_branch) != selected_branch:
                raise ValueError(f'Row {line}: branch must match the selected batch branch.')
            if semester_text not in tuple(str(n) for n in range(1, 9)):
                raise ValueError(f'Row {line}: semester must be a number from 1 to 8.')
            semester = int(semester_text)
            if usn in seen:
                raise ValueError(f'Row {line}: duplicate USN in CSV.')
            seen.add(usn)
            existing = AllowedStudent.query.filter(db.func.lower(AllowedStudent.usn) == usn.lower()).first()
            if existing and existing.batch_id is not None:
                if batch is None or existing.batch_id != batch.id:
                    raise ValueError(f'Row {line}: USN is already in another batch.')
            rows.append((name, usn, semester, existing))
        if not rows:
            raise ValueError('CSV has no student records. To remove an entire batch, use Delete instead.')
    except (UnicodeError, csv.Error, ValueError) as exc:
        return jsonify(success=False, message=str(exc)), 400
    incoming = {usn: (name, semester) for name, usn, semester, _ in rows}
    previous_students = list(batch.students) if batch is not None else []
    current = {s.usn.upper(): (s.name, s.semester) for s in previous_students}
    if len(current) != len(previous_students):
        return jsonify(success=False, message='Duplicate USNs already exist in this batch. Contact the administrator before synchronizing.'), 409
    plan = sync_plan(current, incoming)
    if batch is not None:
        fingerprint = sync_fingerprint(batch, current, incoming)
        if request.form.get('preview') == 'true':
            return jsonify(success=True, previewToken=fingerprint, **plan)
        if request.form.get('previewToken') != fingerprint:
            return jsonify(success=False, message='Preview and confirm this exact CSV before synchronizing. The file or batch may have changed.'), 409
        # Do not delete registered accounts, photos or any complaint history.
        # Missing USNs lose access because their official roster record is removed.
    try:
        with db.session.no_autoflush:
            if batch is None:
                batch = StudentBatch(branch=branch, year=year)
                db.session.add(batch)
            else:
                for record in previous_students:
                    if record.usn.upper() not in incoming:
                        db.session.delete(record)
            for name, usn, semester, existing in rows:
                if existing:
                    existing.name = name
                    existing.semester = semester
                    existing.batch = batch
                else:
                    batch.students.append(AllowedStudent(name=name, usn=usn, semester=semester))
                # Correct the registered account too, without changing its
                # USN, credentials, photo, or historical complaint snapshots.
                student = Student.query.filter(db.func.lower(Student.usn) == usn.lower()).first()
                if student:
                    student.name = name
                    student.branch = branch
                    student.semester = semester
        db.session.commit()
    except (IntegrityError, OperationalError):
        db.session.rollback()
        return jsonify(success=False, message='Batch or USN already exists. Refresh and try again.'), 409
    if batch_id is not None:
        return jsonify(success=True, **plan, message=(
            f"Batch synchronized: {plan['added']} added, {plan['updated']} student details updated, "
            f"{plan['removed']} removed, {plan['unchanged']} unchanged."
        )), 200
    return jsonify(success=True, message=f'{len(rows)} students uploaded successfully.'), 201

@admin_bp.route('/api/student-batches/<int:batch_id>', methods=['DELETE'])
@require_batch_admin
def delete_student_batch(batch_id):
    if not is_management_admin(g.current_admin):
        return jsonify(success=False, message='Only Main Admin can manage student batches.'), 403
    batch = db.session.get(StudentBatch, batch_id)
    if not batch:
        return jsonify(success=False, message='Batch not found.'), 404
    db.session.delete(batch)
    db.session.commit()
    return jsonify(success=True, message='Batch deleted. Student registration and access are revoked for this batch. Existing accounts and complaint history are retained.')

@admin_bp.route('/api/complaints', methods=['GET'])
def get_all_complaints():
    complaints = Complaint.query.all()
    result = [serialize_complaint(c, include_admin_fields=True) for c in complaints]
    return jsonify({'success': True, 'complaints': result})

@admin_bp.route('/api/complaints/<complaint_id>/status', methods=['PATCH', 'POST'])
@require_batch_admin
def update_complaint_status(complaint_id):
    db.session.rollback()
    try:
        db.session.execute(text('BEGIN IMMEDIATE'))
    except OperationalError:
        db.session.rollback()
        return jsonify(success=False, message='The database is busy. Please try again.'), 409
    data = request.json or {}
    status = data.get('status')

    complaint = Complaint.query.filter_by(complaint_id=complaint_id).first()
    if not complaint:
        try:
            complaint = Complaint.query.get(int(complaint_id))
        except ValueError:
            pass

    if not complaint:
        return jsonify({'success': False, 'message': 'Complaint not found'}), 404
    if complaint.category not in assigned_categories(g.current_admin):
        return jsonify(success=False, message='This complaint is not assigned to you.'), 403
    if db.session.get(RetiredComplaintCategory, complaint.category) and (
        complaint.status in FINAL_STATUSES or complaint.admin_archived
    ):
        return jsonify(success=False, message='A closed complaint from a deleted category cannot be reopened.'), 409

    # Legacy DELETE now archives the complaint instead of permanently deleting it.
    if status == 'DELETE' or data.get('adminArchive') is True:
        note = (data.get('note') or '').strip()
        if not note:
            return jsonify({'success': False, 'message': 'A brief closure note is required.'}), 400
        complaint.admin_archived = True
        complaint.status = 'Closed (Confidential)'
        complaint.admin_note = note[:2000]
        complaint.resolved_date = complaint.resolved_date or datetime.utcnow().isoformat()
    else:
        if not status:
            return jsonify({'success': False, 'message': 'Status is required.'}), 400
        complaint.status = status
        if status in ('Resolved', 'Solved', 'Resolved-Closed') and not complaint.resolved_date:
            complaint.resolved_date = datetime.utcnow().isoformat()
        elif status == 'Pending':
            complaint.resolved_date = None

    maintain_retired_categories()
    db.session.commit()
    return jsonify({'success': True, 'message': 'Complaint updated successfully'})
