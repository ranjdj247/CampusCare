"""Student registration, sign-in, admin sign-in and shared access checks."""
from flask import Blueprint, request, jsonify, current_app, g
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import re
import hashlib
import os
import secrets
import time
from threading import Lock
from sqlalchemy.exc import IntegrityError
from itsdangerous import URLSafeTimedSerializer, BadSignature
from database import db
from models import AllowedStudent, Student, Admin, is_management_admin

auth_bp = Blueprint('authentication', __name__)

# Local demonstration only. Disable before deploying; real email delivery is not yet configured.
pending_registrations = {}
registration_lock = Lock()
OTP_TTL = 300

def demo_otp_enabled():
    return os.environ.get('CAMPUSCARE_DEMO_OTP', '1') == '1' and request.remote_addr in ('127.0.0.1', '::1')

def normalize_name(name):
    return ' '.join(name.split()).casefold()

BRANCHES = {
    'CSE': 'Computer Science and Engineering',
    'ISE': 'Information Science and Engineering',
    'ECE': 'Electronics and Communication Engineering',
    'ME': 'Mechanical Engineering',
    'CE': 'Civil Engineering',
    'AIML': 'Artificial Intelligence and Machine Learning'
}

def branch_key(value):
    if not isinstance(value, str):
        return None
    def compact(value):
        return re.sub(r'[^a-z0-9]', '', value.casefold().replace('&', ' and '))
    aliases = {
        'cs': 'CSE', 'computerscience': 'CSE', 'computerscienceengineering': 'CSE',
        'is': 'ISE', 'informationscience': 'ISE', 'informationscienceengineering': 'ISE',
        'ec': 'ECE', 'electronics': 'ECE', 'electronicsandcommunication': 'ECE',
        'electronicscommunicationengineering': 'ECE', 'mechanical': 'ME',
        'cv': 'CE', 'civil': 'CE', 'ai': 'AIML', 'aiandml': 'AIML',
        'artificialintelligencemachinelearning': 'AIML', 'artificialintelligenceandmachinelearning': 'AIML'
    }
    for key, label in BRANCHES.items():
        aliases[compact(key)] = key
        aliases[compact(label)] = key
    return aliases.get(compact(value))

def academic_match(record, name, branch, semester):
    return bool(record and record.batch and record.semester is not None
                and normalize_name(record.name) == normalize_name(name)
                and branch_key(branch) is not None
                and branch_key(record.batch.branch) == branch_key(branch)
                and record.semester == semester)

def student_is_eligible(student):
    """Check the current official roster, not the cached browser login."""
    if not student:
        return False
    record = AllowedStudent.query.filter(
        db.func.lower(AllowedStudent.usn) == student.usn.lower(),
        AllowedStudent.batch_id.isnot(None)
    ).first()
    if not record or normalize_name(record.name) != normalize_name(student.name):
        return False
    # Older batches need a CSV sync to verify semester. Retain already
    # registered accounts until then; new registrations require all four fields.
    if record.semester is None:
        return True
    return academic_match(record, student.name, student.branch, student.semester)

def inactive_student_response():
    return jsonify(success=False, message='Your student account is inactive because your official student record is no longer valid. Contact the administration.'), 403

def find_student_identity(email, usn):
    query = Student.query
    if email:
        query = query.filter(db.func.lower(Student.email) == email.lower())
    if usn:
        query = query.filter(db.func.lower(Student.usn) == usn.lower())
    return query.first() if email or usn else None

def admin_serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='student-batches')

def student_serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='student-profile')

def require_student_profile(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        authorization = request.headers.get('Authorization', '')
        try:
            if not authorization.startswith('Bearer '):
                raise BadSignature('Missing token')
            identity = student_serializer().loads(authorization[7:], max_age=86400)
            student = db.session.get(Student, identity['student_id'])
            if not student or student.usn != identity['usn']:
                raise BadSignature('Unknown student')
        except (BadSignature, KeyError, TypeError):
            return jsonify(success=False, message='Please sign in again to access your profile.'), 401
        if not student_is_eligible(student):
            return inactive_student_response()
        g.profile_student = student
        return view(*args, **kwargs)
    return wrapped

def require_batch_admin(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        authorization = request.headers.get('Authorization', '')
        try:
            if not authorization.startswith('Bearer '):
                raise BadSignature('Missing token')
            identity = admin_serializer().loads(authorization[7:], max_age=3600)
            admin = db.session.get(Admin, identity['admin_id'])
            if not admin or identity.get('email') != admin.email or identity.get('version') != hashlib.sha256(admin.password.encode()).hexdigest():
                raise BadSignature('Unknown administrator')
        except (BadSignature, KeyError, TypeError):
            return jsonify(success=False, message='Please verify your admin credentials again.'), 401
        g.current_admin = admin
        return view(*args, **kwargs)
    return wrapped

@auth_bp.route('/api/register', methods=['POST'])
def register_student():
    if not demo_otp_enabled():
        return jsonify(success=False, message='Demo OTP is disabled. Email delivery is not configured.'), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or any(not isinstance(data.get(key), str) for key in ('name', 'usn', 'branch', 'email', 'password')):
        return jsonify(success=False, message='Complete all registration fields.'), 400
    name = data.get('name', '').strip()
    usn = data.get('usn', '').strip()
    branch = data.get('branch', '').strip()
    semester = data.get('semester')
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')

    if str(semester).strip() not in {str(n) for n in range(1, 9)}:
        return jsonify(success=False, message='Enter a valid semester.'), 400
    semester = int(semester)
    if not name or not usn or not branch or not re.fullmatch(r'[a-z0-9][a-z0-9.+_-]*@gmail\.com', email) or len(email) > 120 or not password or not 1 <= semester <= 8:
        return jsonify(success=False, message='Complete all registration fields with a valid Gmail address and semester.'), 400

    allowed_record = AllowedStudent.query.filter(
        db.func.lower(AllowedStudent.usn) == usn.lower(),
        AllowedStudent.batch_id.isnot(None)
    ).first()

    if not academic_match(allowed_record, name, branch, semester):
        return jsonify({
            'success': False, 
            'message': 'Details do not match official college records. Recheck your name, USN, branch and semester. Contact the administration if they are correct.'
        }), 400

    if Student.query.filter(db.func.lower(Student.usn) == usn.lower()).first():
        return jsonify({'success': False, 'message': 'This USN is already registered. Please sign in.'}), 400
    
    if Student.query.filter_by(email=email).first():
        return jsonify({'success': False, 'message': 'This Gmail address is already registered.'}), 400

    challenge = secrets.token_urlsafe(32)
    otp = f'{secrets.randbelow(1000000):06d}'
    pending = dict(usn=usn.upper(), name=allowed_record.name,
                   branch=BRANCHES[branch_key(allowed_record.batch.branch)],
                   semester=allowed_record.semester, email=email,
                   password=generate_password_hash(password), otp=otp,
                   expires=time.monotonic() + OTP_TTL, attempts=0)
    with registration_lock:
        for key, old in list(pending_registrations.items()):
            if old['expires'] <= time.monotonic() or old['usn'] == pending['usn'] or old['email'] == email:
                del pending_registrations[key]
        if len(pending_registrations) >= 1000:
            return jsonify(success=False, message='Please try again later.'), 503
        pending_registrations[challenge] = pending
    return jsonify(success=True, challenge=challenge, demo_otp=otp, expires_in=OTP_TTL,
                   message='Academic details verified. Complete OTP verification.')

@auth_bp.route('/api/register/verify-otp', methods=['POST'])
def verify_registration_otp():
    if not demo_otp_enabled():
        return jsonify(success=False, message='Demo OTP is disabled.'), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or not isinstance(data.get('challenge'), str) or not isinstance(data.get('otp'), str) or not re.fullmatch(r'[0-9]{6}', data['otp']):
        return jsonify(success=False, message='Enter your verification code.'), 400
    challenge = data['challenge']
    with registration_lock:
        pending = pending_registrations.get(challenge)
        if not pending or pending['expires'] <= time.monotonic():
            pending_registrations.pop(challenge, None)
            return jsonify(success=False, restart=True, message='Verification expired. Please register again.'), 400
        pending['attempts'] += 1
        if not secrets.compare_digest(pending['otp'], data['otp']):
            if pending['attempts'] >= 5:
                del pending_registrations[challenge]
                return jsonify(success=False, restart=True, message='Too many incorrect attempts. Please register again.'), 400
            return jsonify(success=False, message='Incorrect OTP. Please try again.'), 400
        # Recheck official records in case the CSV was updated during verification.
        record = AllowedStudent.query.filter(db.func.lower(AllowedStudent.usn) == pending['usn'].lower(),
                                            AllowedStudent.batch_id.isnot(None)).first()
        if not academic_match(record, pending['name'], pending['branch'], pending['semester']):
            del pending_registrations[challenge]
            return jsonify(success=False, restart=True, message='Official details changed. Please register again.'), 400
        student = Student(usn=pending['usn'], name=record.name, branch=pending['branch'],
                          semester=pending['semester'], email=pending['email'], password=pending['password'])
        try:
            db.session.add(student)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            del pending_registrations[challenge]
            return jsonify(success=False, restart=True, message='USN or Gmail already registered. Please sign in.'), 409
        del pending_registrations[challenge]
        return jsonify(success=True, message='Registration verified!',
                       token=student_serializer().dumps({'student_id': student.id, 'usn': student.usn}),
                       student=dict(name=student.name, usn=student.usn, branch=student.branch,
                                    semester=student.semester, email=student.email))

@auth_bp.route('/api/student-signin', methods=['POST'])
def student_signin():
    data = request.json or {}
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')

    student = Student.query.filter_by(email=email).first()
    if student and check_password_hash(student.password, password):
        if not student_is_eligible(student):
            return inactive_student_response()
        return jsonify({
            'success': True,
            'message': 'Sign in successful',
            'token': student_serializer().dumps({'student_id': student.id, 'usn': student.usn}),
            'student': {
                'name': student.name,
                'usn': student.usn,
                'branch': student.branch,
                'semester': student.semester,
                'email': student.email
            }
        })
    
    return jsonify({'success': False, 'message': 'Invalid Gmail or password.'}), 401

@auth_bp.route('/api/admin-signin', methods=['POST'])
@auth_bp.route('/api/management-signin', methods=['POST'])
def admin_signin():
    data = request.get_json(silent=True) or {}
    management_portal = request.path == '/api/management-signin'
    if not isinstance(data, dict):
        return jsonify(success=False, message='Invalid login request.'), 400
    email = 'admin@gmail.com' if management_portal else str(data.get('email', '')).strip().lower()
    password = data.get('password', '')
    if not isinstance(password, str):
        return jsonify(success=False, message='Invalid admin credentials.'), 401

    admin = Admin.query.filter_by(email=email).first()
    if admin and check_password_hash(admin.password, password):
        if management_portal != is_management_admin(admin):
            return jsonify(success=False, message='Use the Main Admin portal for the management account, or the Admin Portal for regular administrators.'), 403
        token = admin_serializer().dumps({'admin_id': admin.id, 'email': admin.email,
                                          'version': hashlib.sha256(admin.password.encode()).hexdigest()})
        return jsonify({'success': True, 'message': 'Admin sign in successful', 'token': token,
                        'canManage': management_portal})

    return jsonify({'success': False, 'message': 'Invalid admin credentials.'}), 401
