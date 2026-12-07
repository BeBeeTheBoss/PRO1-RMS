
from flask import Flask


import os
import logging
from logging.handlers import RotatingFileHandler


def setup_app_logging(app):

    log_dir = os.path.abspath(
        os.path.join(app.root_path, "..", "logs")
    )

    os.makedirs(log_dir, exist_ok=True)

    log_file = os.path.join(log_dir, "app.log")

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s "
        "[%(name)s] %(message)s"
    )

    # ==========================================
    # FILE HANDLER
    # ==========================================

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,
        backupCount=10,
        encoding="utf-8"
    )

    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    # ==========================================
    # CONSOLE HANDLER
    # ==========================================

    console_handler = logging.StreamHandler()

    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    # ==========================================
    # ROOT LOGGER
    # ==========================================

    root_logger = logging.getLogger()

    root_logger.setLevel(logging.INFO)

    # Avoid adding duplicate handlers
    if not any(
        isinstance(handler, RotatingFileHandler)
        and getattr(handler, "baseFilename", None) == file_handler.baseFilename
        for handler in root_logger.handlers
    ):
        root_logger.addHandler(file_handler)

    if not any(
        isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, RotatingFileHandler)
        for handler in root_logger.handlers
    ):
        root_logger.addHandler(console_handler)

    # ==========================================
    # FLASK APP LOGGER
    # ==========================================

    app.logger.setLevel(logging.INFO)

    # Allow Flask app logger to propagate to root
    app.logger.propagate = True


def create_app():

    app = Flask(__name__)
    setup_app_logging(app)
    app.config["SECRET_KEY"] = "change-this-to-a-random-secret"

    from app.routes import main
    from app.candidate_routes import candidate_bp
    from app.api_routes import api_bp

    app.register_blueprint(main)
    app.register_blueprint(candidate_bp)

    # Notification Routes
    from app.notification_routes import notification_bp
    app.register_blueprint(notification_bp)

    # Exam Management Routes
    from app.exam_routes import exam_bp
    app.register_blueprint(exam_bp)

    # Start Interview Reminder Scheduler
    from app.interview_reminders import start_interview_scheduler
    start_interview_scheduler(app)

    app.register_blueprint(api_bp)

    app.json.sort_keys = False
    
    return app
