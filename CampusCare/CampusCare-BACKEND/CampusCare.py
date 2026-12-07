"""Main entry point for the CampusCare Flask backend."""
import os
import secrets
from flask import Flask
from flask_cors import CORS
from database import db, initialize_database
from authentication import auth_bp
from admin_dashboard import admin_bp
from student_dashboard import student_bp
from complaint_submission import complaint_bp


def create_app():
    app = Flask(__name__)
    app.config['SECRET_KEY'] = os.environ.get('CAMPUSCARE_SECRET_KEY') or secrets.token_hex(32)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///campuscare.db'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024

    db.init_app(app)
    CORS(app)
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(student_bp)
    app.register_blueprint(complaint_bp)
    initialize_database(app)
    return app


app = create_app()

if __name__ == '__main__':
    app.run(debug=True, port=5000)
