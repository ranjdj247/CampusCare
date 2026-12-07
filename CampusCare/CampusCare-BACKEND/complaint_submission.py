"""Submitting new complaints, duplicate detection and supporting complaints."""
from flask import Blueprint, request, jsonify, g
from datetime import datetime, timedelta
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from database import db
from models import Complaint, SupportComment, category_catalog
import json
import math
from authentication import require_student_profile

complaint_bp = Blueprint('complaint_submission', __name__)

@complaint_bp.route('/api/complaint-categories', methods=['GET'])
@require_student_profile
def list_complaint_categories():
    return jsonify(success=True, categories=category_catalog())

def owns_complaint(student, complaint):
    return (student.usn.strip().casefold() == complaint.usn.strip().casefold()
            or student.email.strip().casefold() == complaint.email.strip().casefold())

def already_supported(student, complaint):
    return SupportComment.query.filter(
        SupportComment.complaint_db_id == complaint.id,
        db.or_(db.func.lower(SupportComment.usn) == student.usn.lower(),
               db.func.lower(SupportComment.email) == student.email.lower())
    ).first() is not None

def is_open(complaint):
    return not complaint.admin_archived and complaint.status not in (
        'Resolved', 'Solved', 'Resolved-Closed', 'Closed (Confidential)'
    )

@complaint_bp.route('/api/complaints', methods=['POST'])
@require_student_profile
def create_complaint():
    # Serialize submission against category removal so a request cannot slip
    # into a category after its definition has been deleted.
    db.session.rollback()
    try:
        db.session.execute(text('BEGIN IMMEDIATE'))
    except OperationalError:
        db.session.rollback()
        return jsonify(success=False, message='The database is busy. Please try again.'), 409
    data = request.json or {}
    category = data.get('category')
    definition = next((c for c in category_catalog() if c['name'] == category), None)
    if definition is None:
        return jsonify(success=False, message='Select a valid complaint category.'), 400
    custom_details = {}
    if not definition['builtin']:
        values = data.get('customDetails')
        if not isinstance(values, dict) or set(values) - {f['label'] for f in definition['fields']}:
            return jsonify(success=False, message='Invalid complaint requirements.'), 400
        for field in definition['fields']:
            if field['type'] == 'checkbox':
                chosen = values.get(field['label'], [])
                options = field['options'] or ['Yes']
                if not isinstance(chosen,list) or any(not isinstance(v,str) or v not in options for v in chosen):
                    return jsonify(success=False, message='Select valid options for '+field['label']+'.'), 400
                if field['required'] and not chosen:
                    return jsonify(success=False, message=field['label']+' is required.'), 400
                # Stable ordering also makes duplicate complaint comparisons consistent.
                custom_details[field['label']] = [v for v in options if v in chosen]
                continue
            value = values.get(field['label'], '')
            if not isinstance(value, str) or len(value)>2000:
                return jsonify(success=False, message='Invalid requirement value.'), 400
            value = value.strip()
            if field['required'] and not value:
                return jsonify(success=False, message=field['label']+' is required.'), 400
            if value and field['type']=='select' and value not in field['options']:
                return jsonify(success=False, message='Select a valid '+field['label']+'.'), 400
            if value and field['type']=='number':
                try:
                    if not math.isfinite(float(value)):
                        raise ValueError()
                except ValueError:
                    return jsonify(success=False, message=field['label']+' must be a number.'), 400
            custom_details[field['label']] = value

    student = g.profile_student

    issue = data.get('issue')
    location = data.get('location')
    building = data.get('building')
    room_no = data.get('roomNo')
    warden_name = data.get('wardenName')
    food_issue = data.get('foodIssue')
    sub_category = data.get('subCategory')
    phone = data.get('phone')
    driver_name = data.get('driverName')
    bus_no = data.get('busNo')
    comment = data.get('comment', '')
    if not isinstance(comment, str):
        return jsonify(success=False, message='Invalid comment.'), 400

    # 24-hour duplicate check
    twenty_four_hours_ago = datetime.utcnow() - timedelta(hours=24)
    recent_complaints = Complaint.query.filter(
        Complaint.category == category
    ).order_by(Complaint.id.desc()).all()

    matching = []
    for c in recent_complaints:
        try:
            c_time = datetime.fromisoformat(c.date.replace('Z', '+00:00'))
            if c_time.tzinfo:
                c_time = c_time.replace(tzinfo=None)
            if c_time < twenty_four_hours_ago:
                continue
        except Exception:
            pass

        is_match = False
        if category == 'Classroom':
            if c.issue == issue and c.location == location:
                is_match = True
        elif category == 'Hostel':
            if c.issue == issue:
                if issue == 'Warden' and c.building == building and c.warden_name == warden_name:
                    is_match = True
                elif issue == 'Room' and c.building == building and c.room_no == room_no:
                    is_match = True
                elif issue == 'Food' and c.food_issue == food_issue:
                    is_match = True
        elif category == 'Transport':
            if c.issue == issue:
                if issue == 'Driver' and c.driver_name == driver_name:
                    is_match = True
                elif issue == 'Bus' and c.bus_no == bus_no:
                    is_match = True
        elif category in ['Illegal Activities', 'Safety and Security']:
            if c.sub_category == sub_category:
                is_match = True
        elif not definition['builtin']:
            previous = json.loads(c.custom_details) if c.custom_details else {}
            is_match = previous == custom_details and (any(custom_details.values()) or (c.comment or '').strip() == comment.strip())

        if is_match and (is_open(c) or owns_complaint(student, c)):
            matching.append(c)

    if matching:
        # Prefer the student's own duplicate, then a complaint already supported.
        target = next((c for c in matching if owns_complaint(student, c)), None)
        if target is not None:
            return jsonify(success=False, isDuplicate=True, supportOption=False,
                           message='You already submitted this complaint. You cannot support your own complaint.'), 400
        target = next((c for c in matching if already_supported(student, c)), matching[0])
        if already_supported(student, target):
            return jsonify(success=False, isDuplicate=True, supportOption=False,
                           message='You have already supported this complaint. Only one support is allowed.'), 400
        return jsonify(success=False, isDuplicate=True, supportOption=True,
                       linkedComplaintId=target.complaint_id,
                       message='A matching complaint already exists. You can support it instead.'), 400

    new_complaint = Complaint(
        complaint_id='CMP-' + str(int(datetime.utcnow().timestamp() * 1000)),
        category=category,
        issue=issue,
        location=location,
        building=building,
        room_no=room_no,
        warden_name=warden_name,
        food_issue=food_issue,
        sub_category=sub_category,
        phone=phone,
        driver_name=driver_name,
        bus_no=bus_no,
        comment=comment,
        custom_details=json.dumps(custom_details) if not definition['builtin'] else None,
        user_name=student.name,
        usn=student.usn,
        email=student.email,
        date=datetime.utcnow().isoformat(),
        status='Pending',
        support_count=1
    )

    db.session.add(new_complaint)
    db.session.commit()

    return jsonify({
        'success': True,
        'message': 'Complaint successfully submitted and stored in the database!'
    })

@complaint_bp.route('/api/support-complaint', methods=['POST'])
@require_student_profile
def support_complaint():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(success=False, message='Invalid request.'), 400
    complaint_id = data.get('complaintId')
    comment_val = data.get('comment')
    if not isinstance(complaint_id, str) or not complaint_id or not isinstance(comment_val, str) or not comment_val.strip():
        return jsonify(success=False, message='Select a complaint and enter a comment.'), 400
    student = g.profile_student
    target = Complaint.query.filter_by(complaint_id=complaint_id).first()
    if not target:
        return jsonify(success=False, message='Complaint not found.'), 404
    if owns_complaint(student, target):
        return jsonify(success=False, message='You cannot support your own complaint.'), 403
    if already_supported(student, target):
        return jsonify(success=False, message='You have already supported this complaint. Only one support is allowed.'), 409
    if not is_open(target):
        return jsonify(success=False, message='This complaint is closed and cannot be supported.'), 400

    # A single conditional SQLite write prevents two simultaneous requests
    # from inserting duplicate votes. It also re-checks ownership and status.
    inserted = db.session.execute(text("""
        INSERT INTO support_comment (complaint_db_id, comment, user_name, usn, email, date)
        SELECT c.id, :comment, :name, :usn, :email, :date
        FROM complaint AS c
        WHERE c.id = :target_id
          AND c.admin_archived = 0
          AND c.status NOT IN ('Resolved', 'Solved', 'Resolved-Closed', 'Closed (Confidential)')
          AND lower(c.usn) != lower(:usn)
          AND lower(c.email) != lower(:email)
          AND NOT EXISTS (
              SELECT 1 FROM support_comment AS s
              WHERE s.complaint_db_id = c.id
                AND (lower(s.usn) = lower(:usn) OR lower(s.email) = lower(:email))
          )
    """), {
        'target_id': target.id, 'comment': comment_val.strip(), 'name': student.name,
        'usn': student.usn, 'email': student.email, 'date': datetime.utcnow().isoformat()
    })
    if inserted.rowcount != 1:
        db.session.rollback()
        return jsonify(success=False, message='This complaint is no longer eligible for support, or you already supported it.'), 409

    # Add one only when a support note was actually inserted.
    db.session.execute(text("""
        UPDATE complaint SET support_count = COALESCE(support_count, 1) + 1
        WHERE id = :target_id
    """), {'target_id': target.id})
    db.session.commit()
    return jsonify(success=True, message='Support successfully recorded!')
