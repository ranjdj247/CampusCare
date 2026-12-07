"""Shared SQLAlchemy instance and SQLite initialization."""
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from werkzeug.security import generate_password_hash
import os

db = SQLAlchemy()


def initialize_database(app):
    # Import locally to avoid circular imports and register all model classes.
    from models import Admin, AdminSeedState, ComplaintCategory, BUILTIN_CATEGORIES, infer_admin_role, maintain_retired_categories
    with app.app_context():
        db.create_all()
        category_cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(complaint_category)'))]
        if 'builtin' not in category_cols:
            db.session.execute(text('ALTER TABLE complaint_category ADD COLUMN builtin BOOLEAN NOT NULL DEFAULT 0'))
        retired_cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(retired_complaint_category)'))]
        if 'handler_ids' not in retired_cols:
            db.session.execute(text('ALTER TABLE retired_complaint_category ADD COLUMN handler_ids TEXT'))
        admin_cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(admin)'))]
        if 'name' not in admin_cols:
            db.session.execute(text('ALTER TABLE admin ADD COLUMN name VARCHAR(100)'))
        if 'role' not in admin_cols:
            db.session.execute(text('ALTER TABLE admin ADD COLUMN role VARCHAR(50)'))
        if 'profile_photo' not in admin_cols:
            db.session.execute(text('ALTER TABLE admin ADD COLUMN profile_photo TEXT'))
        if 'assigned_categories' not in admin_cols:
            db.session.execute(text('ALTER TABLE admin ADD COLUMN assigned_categories TEXT'))
        student_cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(student)'))]
        if 'profile_photo' not in student_cols:
            db.session.execute(text('ALTER TABLE student ADD COLUMN profile_photo TEXT'))
        allowed_cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(allowed_student)'))]
        if 'batch_id' not in allowed_cols:
            db.session.execute(text('ALTER TABLE allowed_student ADD COLUMN batch_id INTEGER REFERENCES student_batch(id)'))
        if 'semester' not in allowed_cols:
            db.session.execute(text('ALTER TABLE allowed_student ADD COLUMN semester INTEGER'))

        # Ensure resolved_date exists on pre-existing SQLite tables
        existing_cols = [
            row[1] for row in db.session.execute(text("PRAGMA table_info(complaint)")).fetchall()
        ]
        if 'resolved_date' not in existing_cols:
            db.session.execute(text("ALTER TABLE complaint ADD COLUMN resolved_date VARCHAR(50)"))
        # Safe additive migrations for existing SQLite databases.
        if 'admin_archived' not in existing_cols:
            db.session.execute(text("ALTER TABLE complaint ADD COLUMN admin_archived BOOLEAN NOT NULL DEFAULT 0"))
        if 'admin_note' not in existing_cols:
            db.session.execute(text("ALTER TABLE complaint ADD COLUMN admin_note TEXT"))
        if 'student_dismissed' not in existing_cols:
            db.session.execute(text("ALTER TABLE complaint ADD COLUMN student_dismissed BOOLEAN NOT NULL DEFAULT 0"))
        if 'custom_details' not in existing_cols:
            db.session.execute(text('ALTER TABLE complaint ADD COLUMN custom_details TEXT'))
        if 'retired_admin_ids' not in existing_cols:
            db.session.execute(text('ALTER TABLE complaint ADD COLUMN retired_admin_ids TEXT'))

        # Main account is protected. The two demo staff accounts are seeded
        # once only, so deleting them does not restore them on restart.
        first_staff_seed = db.session.get(AdminSeedState, 'initial-staff') is None
        admins_data = [
            {"email": "admin@gmail.com", "password": os.environ.get("CAMPUSCARE_ADMIN_PASSWORD", "admin123")},
        ]
        if first_staff_seed:
            admins_data.extend([
                {"email": "principle@gmail.com", "password": "principle123"},
                {"email": "studentwelfare@gmail.com", "password": "student123"}
            ])
            db.session.add(AdminSeedState(key='initial-staff'))
        for admin_info in admins_data:
            existing_admin = Admin.query.filter_by(email=admin_info["email"]).first()
            if not existing_admin:
                hashed_pw = generate_password_hash(admin_info["password"])
                new_admin = Admin(email=admin_info["email"], password=hashed_pw, role=infer_admin_role(admin_info["email"]))
                db.session.add(new_admin)

        for admin in Admin.query.all():
            if not admin.role or admin.email.lower() == 'admin@gmail.com':
                admin.role = infer_admin_role(admin.email)
        # Built-in categories are now real database records, initialized once.
        # After removal they will never reappear automatically on restart.
        if db.session.get(AdminSeedState, 'initial-categories') is None:
            for name in BUILTIN_CATEGORIES:
                category = ComplaintCategory.query.filter_by(name=name).first()
                if category is None:
                    db.session.add(ComplaintCategory(name=name, fields='[]', builtin=True))
                else:
                    category.builtin = True
            db.session.add(AdminSeedState(key='initial-categories'))
        maintain_retired_categories()
        db.session.commit()
