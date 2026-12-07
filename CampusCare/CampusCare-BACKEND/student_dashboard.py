"""Student dashboard: my complaints and dismissing closed complaints."""
from flask import Blueprint, request, jsonify, g
import base64
import binascii
from datetime import datetime
from database import db
from models import Complaint, AllowedStudent, serialize_complaint, maintain_retired_categories
from authentication import require_student_profile

student_bp = Blueprint('student_dashboard', __name__)

def profile_data(student):
    official = AllowedStudent.query.filter(
        db.func.lower(AllowedStudent.usn) == student.usn.lower()
    ).first()
    return {
        'name': student.name,
        'usn': student.usn,
        'branch': student.branch,
        'semester': student.semester,
        'email': student.email,
        'profilePhoto': student.profile_photo,
        'admissionYear': official.batch.year if official and official.batch else None,
        'verified': True
    }

def valid_photo(photo):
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

@student_bp.route('/api/student-profile', methods=['GET'])
@require_student_profile
def get_student_profile():
    return jsonify(success=True, student=profile_data(g.profile_student))

@student_bp.route('/api/student-profile', methods=['PATCH'])
@require_student_profile
def update_student_profile():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify(success=False, message='No profile changes provided.'), 400
    if set(data) != {'profilePhoto'}:
        return jsonify(success=False, message='Only the profile photo can be changed. Academic details are managed by the administration.'), 400
    student = g.profile_student
    if 'profilePhoto' in data and data['profilePhoto'] is not None and not valid_photo(data['profilePhoto']):
        return jsonify(success=False, message='Select a PNG, JPEG or WebP image up to 2 MB.'), 400
    if 'profilePhoto' in data:
        student.profile_photo = data['profilePhoto']
    db.session.commit()
    return jsonify(success=True, message='Profile updated successfully.', student=profile_data(student))

@student_bp.route('/api/student-complaints', methods=['GET'])
@require_student_profile
def get_student_complaints():
    student = g.profile_student
    query = Complaint.query.filter(db.func.lower(Complaint.email) == student.email.lower(), db.func.lower(Complaint.usn) == student.usn.lower())

    complaints = query.filter(Complaint.student_dismissed.is_(False)).all()
    result = [serialize_complaint(c, include_admin_fields=False) for c in complaints]
    return jsonify({'success': True, 'complaints': result})

@student_bp.route('/api/student-complaints/<complaint_id>/dismiss', methods=['POST'])
@require_student_profile
def dismiss_student_complaint(complaint_id):
    student = g.profile_student

    complaint = Complaint.query.filter_by(complaint_id=complaint_id).first()
    if not complaint:
        return jsonify({'success': False, 'message': 'Complaint not found.'}), 404

    owns_complaint = (complaint.email.lower() == student.email.lower() and complaint.usn.lower() == student.usn.lower())
    if not owns_complaint:
        return jsonify({"success": False, "message": "You cannot dismiss another student's complaint."}), 403

    if complaint.status not in ('Resolved-Closed', 'Closed (Confidential)'):
        return jsonify({'success': False, 'message': 'Only closed complaints can be dismissed.'}), 400

    complaint.student_dismissed = True
    db.session.commit()
    return jsonify({'success': True, 'message': 'Complaint hidden from your complaint list. The official record is retained.'})

@student_bp.route('/api/student-complaints/<complaint_id>/resolution-response', methods=['PATCH'])
@require_student_profile
def respond_to_resolution(complaint_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('answer') not in ('yes', 'no'):
        return jsonify(success=False, message='Choose Yes, Solved or No, Reopen.'), 400
    student = g.profile_student
    owned = Complaint.query.filter(
        Complaint.complaint_id == complaint_id,
        db.func.lower(Complaint.email) == student.email.lower(),
        db.func.lower(Complaint.usn) == student.usn.lower()
    )
    if owned.first() is None:
        return jsonify(success=False, message='Complaint not found in your complaint list.'), 404

    # Only the owner can respond to an administrator's current resolution.
    # The conditional update also prevents stale/double clicks from changing
    # a complaint that was closed or reopened by another request.
    yes = data['answer'] == 'yes'
    new_status = 'Resolved-Closed' if yes else 'Pending'
    new_date = db.func.coalesce(Complaint.resolved_date, datetime.utcnow().isoformat()) if yes else None
    changed = owned.filter(
        Complaint.status.in_(('Resolved', 'Solved')),
        Complaint.admin_archived.is_(False),
        Complaint.student_dismissed.is_(False)
    ).update({
        Complaint.status: new_status,
        Complaint.resolved_date: new_date
    }, synchronize_session=False)
    if changed != 1:
        db.session.rollback()
        return jsonify(success=False, message='This complaint is no longer awaiting your response. Refresh your list.'), 409
    maintain_retired_categories()
    db.session.commit()
    return jsonify(success=True, status=new_status, message=(
        'Thank you! Complaint record closed.' if yes
        else 'Complaint reopened and set back to Pending.'
    ))
