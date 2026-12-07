CampusCare — modular Flask backend

#######################################################
copy complete folder into your destination than run below codes
#######################################################

Install dependencies: 			 python -m pip install -r requirements.txt
Start backend:				 python CampusCare.py

All original /api/... paths, HTTP methods, model names, tables and response keys have been retained. Keep the seven Python files together. Do not run the other modules separately. Existing HTML files use the same URLs on http://localhost:5000.

Module mapping:
CampusCare.py — Flask setup and Blueprint registration
database.py — shared SQLAlchemy instance and startup migrations
models.py — database table definitions and complaint serialization
authentication.py — registration, student and admin sign-in
admin_dashboard.py — admin complaint management, history, CSV batch upload/update/delete
student_dashboard.py — my complaints and closed complaint dismissal
complaint_submission.py — add complaint, duplicate detection, support complaint

This is a local academic prototype; the existing authentication design and demo credentials are not suitable for public deployment. Use proper authenticated sessions, access control, secure deployment configuration and non-default admin credentials before exposing the service publicly.
