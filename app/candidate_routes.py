import re
import uuid
from pathlib import Path
import os
from io import BytesIO
from flask import send_file
import smtplib
import ssl
from email.message import EmailMessage
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    abort,
    send_from_directory,
    current_app,
    session,
    jsonify,
)
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException

from app.db import get_connection
from app.routes import login_required
from psycopg2.extras import RealDictCursor
from datetime import datetime
import pytz

import pytesseract

from docx import Document

TIMEZONE = pytz.timezone("Asia/Yangon")
import json, requests
# import fitz  # pymupdf
import pymupdf
from PIL import Image
import pytesseract
from pdf2image import convert_from_bytes

from dotenv import load_dotenv

load_dotenv()


candidate_bp = Blueprint("candidate", __name__)


# --------------------------------------------------
# REFRESH USER PERMISSIONS
# --------------------------------------------------
@candidate_bp.before_request
def refresh_candidate_user_permissions():
    """Refresh role and department from the database."""
    user_id = session.get("user_id")

    if not user_id:
        return None

    conn = get_connection()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT role, department_id, is_active
                FROM users
                WHERE id = %s
                """,
                (user_id,),
            )
            user = cur.fetchone()
    finally:
        conn.close()

    if user is None or not user[2]:
        session.clear()
        return redirect(url_for("main.login"))

    if user[0] not in ("super_admin", "department_head"):
        abort(403)

    session["role"] = user[0]
    session["department_id"] = user[1]

    return None

# --------------------------------------------------
# CANDIDATE STATUSES
# Must match the PostgreSQL CHECK constraints.
# --------------------------------------------------
CANDIDATE_STATUSES = [
    "applied",
    "interview_requested",
    "candidate_reject",
    "first_interview",
    "second_interview",
    "interview_request_reject",
    "interview_request_cancel",
    "first_interview_reject",
    "first_interview_cancel",
    "second_interview_reject",
    "second_interview_cancel",
    "offer",
    "offer_reject",
    "offer_cancel",
    "joined",
    "resign",
]


# --------------------------------------------------
# RECRUITMENT PIPELINE
# --------------------------------------------------
PIPELINE_TABS = {
    "candidates": {
        "title": "Candidates",
        "subtitle": "New applications waiting for review.",
        "statuses": ("applied",),
        "next_status": "interview_requested",
        "reject_status": "candidate_reject",
        "cancel_status": None,
        "skip_status": None,
    },
    "interview_request": {
        "title": "Interview Request",
        "subtitle": "Candidates accepted for an interview request.",
        "statuses": ("interview_requested",),
        "next_status": "first_interview",
        "reject_status": "interview_request_reject",
        "cancel_status": "interview_request_cancel",
        # Skip → Second Interview (First Interview ကို ကျော်)
        "skip_status": "second_interview",
    },
    "first_interview": {
        "title": "First Interview",
        "subtitle": "Candidates accepted for the first interview.",
        "statuses": ("first_interview",),
        "next_status": "second_interview",
        "reject_status": "first_interview_reject",
        "cancel_status": "first_interview_cancel",
        "skip_status": "offer",  # Skip → Offer (Second Interview ကို ကျော်)
    },
    "second_interview": {
        "title": "Second Interview",
        "subtitle": "Candidates accepted for the second interview.",
        "statuses": ("second_interview",),
        "next_status": "offer",
        "reject_status": "second_interview_reject",
        "cancel_status": "second_interview_cancel",
        # Skip → Joined (Offer ကို ကျော်)
        "skip_status": "joined",
    },
    "offer": {
        "title": "Offer",
        "subtitle": "Candidates who have received an offer.",
        "statuses": ("offer",),
        "next_status": "joined",
        "reject_status": "offer_reject",
        "cancel_status": "offer_cancel",
        "skip_status": None,
    },
    "joined": {
        "title": "Joined",
        "subtitle": "Candidates who have successfully joined.",
        "statuses": ("joined",),
        "next_status": None,
        "reject_status": None,
        "cancel_status": None,
        "skip_status": None,
    },
    "resign": {
        "title": "Resign",
        "subtitle": "Candidates who joined and later resign.",
        "statuses": ("resign",),
        "next_status": None,
        "reject_status": None,
        "cancel_status": None,
        "skip_status": None,
    },
}

# --------------------------------------------------
# FILE UPLOAD SETTINGS
# --------------------------------------------------
ALLOWED_EXTENSIONS = {
    "pdf",
    "doc",
    "docx",
    "jpg",
    "jpeg",
    "png",
    "webp",
}

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB per file


def get_upload_root():
    """app/uploads/ ကို အသုံးပြုသည်။"""
    root = Path(current_app.root_path) / "uploads"

    (root / "cv").mkdir(parents=True, exist_ok=True)
    (root / "attachments").mkdir(parents=True, exist_ok=True)
    (root / "profile_images").mkdir(parents=True, exist_ok=True)   # ← အသစ်

    return root

def allowed_file(filename):
    return (
        bool(filename)
        and "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def save_upload(file_storage, file_type):
    if not file_storage or not file_storage.filename:
        return None

    original_name = secure_filename(file_storage.filename)

    if not original_name or not allowed_file(original_name):
        raise ValueError(
            "PDF, DOC, DOCX, JPG, JPEG, PNG, WEBP files only."
        )

    file_storage.stream.seek(0, 2)
    file_size = file_storage.stream.tell()
    file_storage.stream.seek(0)

    if file_size > MAX_FILE_SIZE:
        raise ValueError("File size must be 10 MB or less.")

    extension = original_name.rsplit(".", 1)[1].lower()
    stored_name = f"{uuid.uuid4().hex}.{extension}"

    # file_type အလိုက် folder ရွေးချယ်
    if file_type == "cv":
        folder = "cv"
    elif file_type == "profile_image":
        folder = "profile_images"        # ← အသစ်ထည့်
    else:
        folder = "attachments"

    relative_path = f"{folder}/{stored_name}"

    file_storage.save(get_upload_root() / relative_path)

    return relative_path

def remove_uploaded_file(relative_path):
    if not relative_path:
        return

    root = get_upload_root().resolve()
    file_path = (root / relative_path).resolve()

    if file_path.is_relative_to(root) and file_path.is_file():
        file_path.unlink()


# --------------------------------------------------
# DATABASE HELPERS
# --------------------------------------------------
def rows_as_dicts(cursor):
    columns = [column[0] for column in cursor.description]

    return [
        dict(zip(columns, row))
        for row in cursor.fetchall()
    ]


def row_as_dict(cursor):
    row = cursor.fetchone()

    if row is None:
        return None

    columns = [column[0] for column in cursor.description]

    return dict(zip(columns, row))


def validate_phone(phone):
    """Allow digits only and require 7-15 digits."""

    if not phone or not re.fullmatch(r"[0-9]{7,11}", phone):
        return False

    return True


def validate_email(email):
    """Practical email format validation."""
    if not email or len(email) > 255:
        return False

    pattern = (
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
        r"@"
        r"[A-Za-z0-9]"
        r"(?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        r"(?:\.[A-Za-z0-9]"
        r"(?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    )

    return re.fullmatch(pattern, email) is not None


def _candidate_list_redirect(tab="candidates"):
    if tab not in PIPELINE_TABS:
        tab = "candidates"

    return redirect(
        url_for("candidate.candidates", tab=tab)
    )


# --------------------------------------------------
# ROLE / DEPARTMENT ACCESS HELPERS
# --------------------------------------------------
def current_role():
    role = session.get("role")

    if role not in ("super_admin", "department_head"):
        abort(403)

    return role

def current_department_id():
    """Return the assigned department ID for department heads."""
    role = current_role()

    if role == "super_admin":
        return None

    try:
        department_id = int(session.get("department_id"))
    except (TypeError, ValueError):
        abort(403)

    if department_id <= 0:
        abort(403)

    return department_id




def candidate_is_accessible(cur, candidate_id, lock=False, permission="can_view"):
    """
    Check whether the current user has permission to access a candidate.

    Super Admin:
        Can access all candidates.

    Department Head:
        Can access candidates only when the exact
        branch_id + department_id pair has the requested permission.
    """

    allowed_permissions = {
        "can_view",
        "can_add",
        "can_edit",
        "can_delete",
        "can_export",
    }

    if permission not in allowed_permissions:
        raise ValueError("Invalid candidate permission.")

    role = (current_role() or "").strip().lower()
    user_id = session.get("user_id")

    sql = """
        SELECT
            c.id,
            c.branch_id,
            c.department_id,
            c.status,
            c.email
        FROM public.candidates c
        WHERE c.id = %s
        AND c.deleted_at IS NULL
    """

    params = [candidate_id]

    if role == "department_head":
        sql += f"""
            AND (
                (
                    c.department_id IS NOT NULL
                    AND EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions udp
                        WHERE udp.user_id = %s
                          AND udp.branch_id = c.branch_id
                          AND udp.department_id = c.department_id
                          AND udp.{permission} = TRUE
                    )
                )
            )
        """

        params.append(user_id)

    if lock:
        sql += " FOR UPDATE OF c"

    cur.execute(sql, tuple(params))

    row = cur.fetchone()

    if row is None:
        abort(404)

    return {
        "id": row[0],
        "branch_id": row[1],
        "department_id": row[2],
        "status": row[3],
        "email": row[4],
    }


def record_status_history(
    cur,
    candidate_id,
    from_status,
    to_status,
    action,
    remarks=None,
):
    """Record a status transition and return its history ID."""

    cur.execute(
        """
        INSERT INTO public.candidate_status_history (
            candidate_id,
            from_status,
            to_status,
            action,
            performed_by_user_id,
            performed_by_name,
            performed_role,
            remarks
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            candidate_id,
            from_status,
            to_status,
            action,
            session.get("user_id"),
            session.get("user_name", "Unknown user"),
            session.get("role", "unknown"),
            remarks,
        ),
    )

    result = cur.fetchone()

    return result[0] if result else None


def _truncate_value(value, limit=200):
    """Trim long values for JSON diff storage."""
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "…"


def record_edit_history(cur, candidate_id, changed_fields):
    """Record candidate field edits in the current transaction."""
    if not changed_fields:
        return

    import json

    # Truncate long values before storing.
    safe_fields = {}

    for field, change in changed_fields.items():
        safe_fields[field] = {
            "old": _truncate_value(change.get("old")),
            "new": _truncate_value(change.get("new")),
        }

    cur.execute(
        """
        INSERT INTO candidate_edit_history (
            candidate_id,
            changed_fields,
            performed_by_user_id,
            performed_by_name,
            performed_role
        )
        VALUES (%s, %s::jsonb, %s, %s, %s)
        """,
        (
            candidate_id,
            json.dumps(safe_fields),
            session.get("user_id"),
            session.get("user_name", "Unknown user"),
            session.get("role", "unknown"),
        ),
    )


# --------------------------------------------------
# GLOBAL SEARCH AUTOCOMPLETE
# URL: /candidates/search-suggestions?q=...
# --------------------------------------------------
@candidate_bp.route(
    "/candidates/search-suggestions",
    methods=["GET"],
)
@login_required
def candidate_search_suggestions():
    role = current_role()
    department_id = current_department_id()

    query = (request.args.get("q") or "").strip()

    if not query:
        return jsonify(results=[])

    like = f"%{query}%"
    conn = get_connection()

    try:
        with conn.cursor() as cur:
            sql = """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.status,
                    d.name AS department_name
                FROM candidates c
                JOIN departments d
                    ON d.id = c.department_id
                WHERE c.deleted_at IS NULL
                    AND (
                        c.name ILIKE %s
                        OR c.phone ILIKE %s
                        OR c.email ILIKE %s
                        OR COALESCE(c.nrc, '') ILIKE %s
                        OR d.name ILIKE %s
                        OR CAST(c.id AS TEXT) ILIKE %s
                    )
            """

            params = [like] * 6

            if role == "department_head":
                sql += " AND c.department_id = %s"
                params.append(department_id)

            sql += """
                ORDER BY c.created_at DESC NULLS LAST, c.id DESC
                LIMIT 10
            """

            cur.execute(sql, tuple(params))
            results = rows_as_dicts(cur)

        return jsonify(
            results=[
                {
                    "id": row["id"],
                    "name": row["name"],
                    "phone": row["phone"],
                    "email": row["email"],
                    "status": row["status"],
                    "department": row["department_name"],
                }
                for row in results
            ]
        )

    finally:
        conn.close()


# --------------------------------------------------
# CHECK CANDIDATE DUPLICATE
# URL: /candidates/check-duplicate (POST)
# --------------------------------------------------
@candidate_bp.route("/candidates/check-duplicate", methods=["POST"])
@login_required
def check_candidate_duplicate():

    from flask import request, jsonify, session, current_app

    phone = (request.form.get("phone") or "").strip()
    email = (request.form.get("email") or "").strip().lower()

    phone_digits = "".join(
        ch for ch in phone if ch.isdigit()
    )

    if not phone_digits and not email:
        return jsonify({
            "ok": True,
            "duplicates": []
        })

    role = current_role()
    department_id = current_department_id()
    user_id = session.get("user_id")

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            departments = get_available_candidate_departments(
                role,
                department_id,
                user_id
            )

            allowed_department_ids = [
                int(dept["id"])
                for dept in departments
            ]

            if role != "super_admin" and not allowed_department_ids:
                return jsonify({
                    "ok": True,
                    "duplicates": []
                })

            sql = """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.position,
                    c.status,
                    b.name AS branch_name,
                    d.name AS department_name
                FROM public.candidates c
                LEFT JOIN public.branches b
                    ON b.id = c.branch_id
                LEFT JOIN public.departments d
                    ON d.id = c.department_id
                WHERE c.deleted_at IS NULL
                    AND(
                            %s <> ''
                            AND regexp_replace(
                                COALESCE(c.phone, ''),
                                '[^0-9]',
                                '',
                                'g'
                            ) = %s
                        )
                        OR
                        (
                            %s <> ''
                            AND LOWER(TRIM(COALESCE(c.email, ''))) = %s
                        )
            """

            params = [
                phone_digits,
                phone_digits,
                email,
                email
            ]

            if role != "super_admin":
                sql += """
                    AND c.department_id = ANY(%s)
                """
                params.append(allowed_department_ids)

            sql += """
                ORDER BY c.id DESC
                LIMIT 5
            """

            cur.execute(sql, params)

            rows = rows_as_dicts(cur)

            duplicates = []

            for row in rows:

                existing_phone = "".join(
                    ch for ch in (row.get("phone") or "")
                    if ch.isdigit()
                )

                existing_email = (
                    row.get("email") or ""
                ).strip().lower()

                duplicates.append({
                    "id": row["id"],
                    "name": row["name"],
                    "phone": row["phone"],
                    "email": row["email"],
                    "position": row["position"],
                    "status": row["status"],
                    "branch": row["branch_name"],
                    "department": row["department_name"],
                    "phone_match": (
                        bool(phone_digits)
                        and existing_phone == phone_digits
                    ),
                    "email_match": (
                        bool(email)
                        and existing_email == email
                    )
                })

        return jsonify({
            "ok": True,
            "duplicates": duplicates
        })

    except Exception:

        current_app.logger.exception(
            "Candidate duplicate check failed"
        )

        return jsonify({
            "ok": False,
            "error": "Unable to check duplicate candidate."
        }), 500

    finally:
        conn.close()


# --------------------------------------------------
# RENDER ADD CANDIDATE FORM
# --------------------------------------------------

def render_add_candidate_form(
    form_mode,
    form_data=None,
    form_errors=None,
    duplicate_candidates=None,
    departments=None,
):

    if form_mode not in ("auto", "manual"):
        form_mode = "auto"

    return render_template(
        "add_candidate.html",
        departments=departments or [],
        branches=get_available_branches(),

        auto_form_data=(
            form_data if form_mode == "auto" else {}
        ),

        manual_form_data=(
            form_data if form_mode == "manual" else {}
        ),

        form_mode=form_mode,
        form_errors=form_errors or [],
        duplicate_candidates=duplicate_candidates or [],
    )

# ======================================================
# POST: ADD CANDIDATE
# ======================================================

@candidate_bp.route("/candidates/add", methods=["POST"])
@login_required
def add_candidate():

    from flask import request, session, current_app, jsonify

    # --------------------------------------------------
    # 1. Identify submitted form
    # --------------------------------------------------

    form_mode = (
        request.form.get("form_mode") or "auto"
    ).strip().lower()

    if form_mode not in ("auto", "manual"):
        form_mode = "auto"

    is_ajax = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )

    submitted_data = request.form.to_dict()

    auto_form_data = submitted_data if form_mode == "auto" else {}
    manual_form_data = submitted_data if form_mode == "manual" else {}

    role = current_role()
    session_department_id = current_department_id()
    user_id = session.get("user_id")

    # --------------------------------------------------
    # 2. Read submitted information
    # --------------------------------------------------

    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    email = (request.form.get("email") or "").strip() or None

    address = (
        request.form.get("address") or ""
    ).strip() or None

    nrc = (
        request.form.get("nrc") or ""
    ).strip() or None

    # Additional candidate profile fields
    father_name = (request.form.get("father_name") or "").strip() or None
    expected_salary = (request.form.get("expected_salary") or "").strip() or None
    work_experience = (request.form.get("work_experience") or "").strip() or None
    other_trainings = (request.form.get("other_trainings") or "").strip() or None
    education = (request.form.get("education") or "").strip() or None
    height_weight = (request.form.get("height_weight") or "").strip() or None
    marital_status = (request.form.get("marital_status") or "").strip() or None
    religion = (request.form.get("religion") or "").strip() or None
    ethnicity = (request.form.get("ethnicity") or "").strip() or None
    date_of_birth_raw = (request.form.get("date_of_birth") or "").strip()
    date_of_birth = date_of_birth_raw or None

    profile_image_file = request.files.get("profile_image")

    position_id_raw = (
        request.form.get("position_id") or ""
    ).strip()

    channel = (request.form.get("channel") or "").strip()

    additional_data = (
        request.form.get("additional_data") or ""
    ).strip() or None

    department_id_raw = (
        request.form.get("department_id") or ""
    ).strip()

    branch_id_raw = (
        request.form.get("branch_id") or ""
    ).strip()

    cv_file = request.files.get("cv_file")

    attachment_files = [
        file for file in request.files.getlist("other_attachment")
        if file and file.filename
    ]

    errors = []
    duplicate_candidates = []
    duplicate_detected = False

    department_id = None
    branch_id = None
    position_id = None
    position_name = None

    if not department_id_raw.isdigit() or int(department_id_raw) <= 0:
        errors.append("Please select a valid department.")
    else:
        department_id = int(department_id_raw)

    if not branch_id_raw.isdigit() or int(branch_id_raw) <= 0:
        errors.append("Please select a valid branch.")
    else:
        branch_id = int(branch_id_raw)

    if not position_id_raw.isdigit() or int(position_id_raw) <= 0:
        errors.append("Please select a valid position.")
    else:
        position_id = int(position_id_raw)

    # --------------------------------------------------
    # Helper: JSON response
    # --------------------------------------------------

    def json_error(
        message,
        status=400,
        errors=None,
        duplicate=False,
        duplicates=None,
        permission_denied=False
    ):
        return jsonify({
            "ok": False,
            "message": message,
            "errors": errors or [],
            "duplicate": duplicate,
            "duplicate_candidates": duplicates or [],
            "permission_denied": permission_denied,
        }), status

    # --------------------------------------------------
    # Helper: Load form data for normal re-render
    # --------------------------------------------------

    def render_form(
        errors=None,
        duplicates=None,
        permission_denied=False,
        permission_message=""
    ):

        conn = get_connection()

        try:

            with conn.cursor() as cur:

                departments = get_available_candidate_departments(
                    role,
                    session_department_id,
                    user_id
                )

                department_ids = [
                    int(department["id"])
                    for department in departments
                ]

                department_branch_map = {}

                if department_ids:

                    cur.execute(
                        """
                        SELECT id, branch_id
                        FROM public.departments
                        WHERE id = ANY(%s)
                        """,
                        (department_ids,)
                    )

                    department_branch_map = {
                        row[0]: row[1]
                        for row in cur.fetchall()
                    }

                    for department in departments:
                        department["branch_id"] = (
                            department_branch_map.get(
                                int(department["id"])
                            )
                        )

                    # Load positions for available departments
                    cur.execute(
                        """
                        SELECT
                            id,
                            department_id,
                            position_name
                        FROM public.positions
                        WHERE department_id = ANY(%s)
                          AND is_active = TRUE
                          AND deleted_at IS NULL
                        ORDER BY position_name ASC
                        """,
                        (department_ids,)
                    )

                    positions = rows_as_dicts(cur)

                else:
                    positions = []

                # Branches

                if role == "super_admin":

                    cur.execute(
                        """
                        SELECT id, name
                        FROM public.branches
                        WHERE is_active = TRUE
                        ORDER BY name
                        """
                    )

                    branches = rows_as_dicts(cur)

                else:

                    allowed_branch_ids = sorted({
                        int(department["branch_id"])
                        for department in departments
                        if department.get("branch_id") is not None
                    })

                    if allowed_branch_ids:

                        cur.execute(
                            """
                            SELECT id, name
                            FROM public.branches
                            WHERE is_active = TRUE
                              AND id = ANY(%s)
                            ORDER BY name
                            """,
                            (allowed_branch_ids,)
                        )

                        branches = rows_as_dicts(cur)

                    else:
                        branches = []

            return render_template(
                "add_candidate.html",
                departments=departments,
                branches=branches,
                positions=positions,
                role=role,
                form_mode=form_mode,
                auto_form_data=auto_form_data,
                manual_form_data=manual_form_data,
                form_errors=errors or [],
                duplicate_candidates=duplicates or [],
                permission_denied=permission_denied,
                permission_message=permission_message,
            )

        finally:
            conn.close()

    # --------------------------------------------------
    # 3. EARLY ADD PERMISSION CHECK
    # --------------------------------------------------

    if role != "super_admin":

        permission_conn = None

        try:

            permission_conn = get_connection()

            with permission_conn.cursor() as cur:

                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions
                        WHERE user_id = %s
                          AND can_add = TRUE
                    )
                    """,
                    (user_id,)
                )

                has_any_add_permission = cur.fetchone()[0]

                if not has_any_add_permission:

                    message = (
                        "You don't have permission to add candidates. "
                        "Please contact your administrator."
                    )

                    current_app.logger.warning(
                        "Add candidate denied: user has no add permission. "
                        "user_id=%s",
                        user_id
                    )

                    if is_ajax:
                        return json_error(
                            message,
                            status=403,
                            permission_denied=True
                        )

                    return render_form(
                        permission_denied=True,
                        permission_message=message
                    ), 403

                if department_id is not None and branch_id is not None:

                    cur.execute(
                        """
                        SELECT 1
                        FROM public.user_department_permissions
                        WHERE user_id = %s
                          AND branch_id = %s
                          AND department_id = %s
                          AND can_add = TRUE
                        LIMIT 1
                        """,
                        (
                            user_id,
                            branch_id,
                            department_id,
                        )
                    )

                    if cur.fetchone() is None:

                        message = (
                            "You don't have permission to add candidates "
                            "in this department."
                        )

                        current_app.logger.warning(
                            "Add candidate denied: "
                            "user_id=%s department_id=%s branch_id=%s",
                            user_id,
                            department_id,
                            branch_id
                        )

                        if is_ajax:
                            return json_error(
                                message,
                                status=403,
                                permission_denied=True
                            )

                        return render_form(
                            permission_denied=True,
                            permission_message=message
                        ), 403

        finally:
            if permission_conn:
                permission_conn.close()

    # --------------------------------------------------
    # 4. Validate candidate information
    # --------------------------------------------------

    if not name or len(name) > 150:
        errors.append(
            "Full name is required and must be 150 characters or fewer."
        )

    if not validate_phone(phone):
        errors.append(
            "Enter a valid phone number containing 7-15 digits."
        )

    if email and not validate_email(email):
        errors.append("Enter a valid email address.")

    if nrc and len(nrc) > 50:
        errors.append("NRC must be 50 characters or fewer.")

    if address and len(address) > 5000:
        errors.append("Address must be 5,000 characters or fewer.")

    if additional_data and len(additional_data) > 10000:
        errors.append(
            "Additional information must be 10,000 characters or fewer."
        )

    if father_name and len(father_name) > 150:
        errors.append("Father name must be 150 characters or fewer.")
    if expected_salary and len(expected_salary) > 100:
        errors.append("Expected salary must be 100 characters or fewer.")
    if work_experience and len(work_experience) > 10000:
        errors.append("Work experience must be 10,000 characters or fewer.")
    if other_trainings and len(other_trainings) > 10000:
        errors.append("Other trainings must be 10,000 characters or fewer.")
    if education and len(education) > 255:
        errors.append("Education must be 255 characters or fewer.")
    if height_weight and len(height_weight) > 100:
        errors.append("Height / weight must be 100 characters or fewer.")
    if ethnicity and len(ethnicity) > 100:
        errors.append("Ethnicity must be 100 characters or fewer.")
    if marital_status and marital_status not in ("ရှိ", "မရှိ"):
        errors.append("Please select a valid marital status.")
    if religion and religion not in ("ဗုဒ္ဓဘာသာ", "ခရစ်ယာန်", "အစ္စလာမ်", "ဟိန္ဒူ", "အခြား"):
        errors.append("Please select a valid religion.")

    if date_of_birth:
        from datetime import datetime
        try:
            date_of_birth = datetime.strptime(date_of_birth, "%Y-%m-%d").date()
        except ValueError:
            errors.append("Please enter a valid date of birth.")

    if not channel:
        errors.append("Channel is required.")
    elif len(channel) > 100:
        errors.append("Channel must be 100 characters or fewer.")

    if position_id is None:
        errors.append("Please select a position.")

    # --------------------------------------------------
    # 5. Validate assigned department
    # --------------------------------------------------

    available_departments = get_available_candidate_departments(
        role,
        session_department_id,
        user_id
    )

    available_department_ids = {
        int(department["id"])
        for department in available_departments
    }

    if department_id is not None:

        if department_id not in available_department_ids:

            errors.append(
                "You can only add candidates to departments assigned to you."
                if role == "department_head"
                else "You do not have permission to select this department."
            )

    # --------------------------------------------------
    # 6. Validate CV and other attachment files
    # --------------------------------------------------

    allowed_cv_extensions = {
        "pdf", "doc", "docx", "jpeg", "jpg", "png"
    }

    allowed_attachment_extensions = {
        "pdf", "doc", "docx", "jpeg", "jpg", "png"
    }

    max_file_size = 10 * 1024 * 1024  # 10 MB

    # ------------------------------------------
    # Validate Profile Image (optional)
    # ------------------------------------------

    allowed_profile_extensions = {"jpg", "jpeg", "png", "webp"}

    if profile_image_file and profile_image_file.filename:
        profile_filename = profile_image_file.filename.strip()
        if "." not in profile_filename:
            errors.append("Profile image only supports JPG, JPEG, PNG and WEBP.")
        else:
            profile_extension = profile_filename.rsplit(".", 1)[-1].lower()
            if profile_extension not in allowed_profile_extensions:
                errors.append("Profile image only supports JPG, JPEG, PNG and WEBP.")
            else:
                profile_image_file.stream.seek(0, 2)
                profile_size = profile_image_file.stream.tell()
                profile_image_file.stream.seek(0)
                if profile_size > max_file_size:
                    errors.append("Profile image must not exceed 10 MB.")

    # ------------------------------------------
    # Validate CV / Resume
    # ------------------------------------------

    if not cv_file or not cv_file.filename:

        errors.append("Please select a CV / resume file.")

    else:

        cv_filename = cv_file.filename.strip()

        if "." not in cv_filename:

            errors.append(
                "CV only supports PDF, DOC, DOCX, JPEG, JPG and PNG."
            )

        else:

            cv_extension = cv_filename.rsplit(".", 1)[-1].lower()

            if cv_extension not in allowed_cv_extensions:

                errors.append(
                    "CV only supports PDF, DOC, DOCX, JPEG, JPG and PNG."
                )

            else:

                cv_file.stream.seek(0, 2)
                cv_size = cv_file.stream.tell()
                cv_file.stream.seek(0)

                if cv_size > max_file_size:

                    errors.append(
                        "CV file must not exceed 10 MB."
                    )

    # ------------------------------------------
    # Validate Other Attachments
    # ------------------------------------------

    for attachment_file in attachment_files:

        filename = attachment_file.filename.strip()

        if "." not in filename:

            errors.append(
                "Other attachment only supports PDF, DOC, DOCX, JPEG, JPG and PNG."
            )
            break

        extension = filename.rsplit(".", 1)[-1].lower()

        if extension not in allowed_attachment_extensions:

            errors.append(
                "Other attachment only supports PDF, DOC, DOCX, JPEG, JPG and PNG."
            )
            break

        attachment_file.stream.seek(0, 2)
        file_size = attachment_file.stream.tell()
        attachment_file.stream.seek(0)

        if file_size > max_file_size:

            errors.append(
                "Each other attachment must not exceed 10 MB."
            )
            break

    # --------------------------------------------------
    # 7. Return validation errors
    # --------------------------------------------------

    if errors:

        if is_ajax:
            return json_error(
                errors[0],
                status=400,
                errors=errors
            )

        return render_form(errors=errors)

    # --------------------------------------------------
    # 8. Prepare upload and database variables
    # --------------------------------------------------

    uploaded_paths = []
    conn = None
    committed = False

    cv_path = None
    profile_image_path = None
    attachment_paths = []

    phone_digits = "".join(
        character
        for character in phone
        if character.isdigit()
    )

    normalized_email = email.strip().lower() if email else None

    # --------------------------------------------------
    # Helper: Fetch duplicate candidate previews
    # --------------------------------------------------

    def fetch_duplicate_previews(cur):

        preview_sql = """
            SELECT
                c.id,
                c.name,
                c.phone,
                c.email,
                c.position,
                c.status,
                c.branch_id,
                c.department_id,

                b.name AS branch_name,
                d.name AS department_name,

                CASE
                    WHEN %s = 'super_admin' THEN TRUE

                    WHEN EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions udp
                        WHERE udp.user_id = %s
                          AND udp.branch_id = c.branch_id
                          AND udp.department_id = c.department_id
                          AND udp.can_view = TRUE
                    ) THEN TRUE

                    ELSE FALSE
                END AS can_view

            FROM public.candidates c

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            LEFT JOIN public.departments d
                ON d.id = c.department_id

            WHERE
                c.deleted_at IS NULL
                AND (
                    regexp_replace(c.phone, '[^0-9]', '', 'g') = %s
                    OR LOWER(TRIM(c.email)) = %s
                )

            ORDER BY c.id DESC
            LIMIT 5
        """

        cur.execute(
            preview_sql,
            (
                role,
                user_id,
                phone_digits,
                normalized_email,
            )
        )

        duplicate_rows = rows_as_dicts(cur)

        previews = []

        for row in duplicate_rows:

            existing_phone = "".join(
                character
                for character in (row.get("phone") or "")
                if character.isdigit()
            )

            existing_email = (
                row.get("email") or ""
            ).strip().lower()

            previews.append({
                "id": row["id"],
                "name": row["name"],
                "phone": row["phone"],
                "email": row["email"],
                "position": row["position"],
                "status": row["status"],
                "branch": row["branch_name"],
                "department": row["department_name"],

                "phone_match": (
                    bool(phone_digits)
                    and existing_phone == phone_digits
                ),

                "email_match": (
                    bool(normalized_email)
                    and existing_email == normalized_email
                ),

                "can_view": bool(row["can_view"]),
            })

        return previews

    # --------------------------------------------------
    # Helper: Check duplicate phone and email
    # --------------------------------------------------

    def check_duplicate_candidates(cur):

        cur.execute(
            """
            SELECT
                BOOL_OR(
                    regexp_replace(phone, '[^0-9]', '', 'g') = %s
                ) AS phone_exists,

                BOOL_OR(
                    LOWER(TRIM(email)) = %s
                ) AS email_exists

            FROM public.candidates

            WHERE deleted_at IS NULL
            AND (
                regexp_replace(phone, '[^0-9]', '', 'g') = %s
                OR LOWER(TRIM(email)) = %s
            )
            """,
            (
                phone_digits,
                normalized_email,
                phone_digits,
                normalized_email,
            ),
        )

        duplicate_row = cur.fetchone()

        phone_exists = bool(duplicate_row[0])
        email_exists = bool(duplicate_row[1])

        return phone_exists, email_exists

    # --------------------------------------------------
    # 9. Validate and insert candidate
    # --------------------------------------------------

    try:

        conn = get_connection()

        with conn.cursor() as cur:

            # ------------------------------------------
            # 9.1 Confirm selected department and branch
            # ------------------------------------------

            cur.execute(
                """
                SELECT id
                FROM public.departments
                WHERE id = %s
                  AND branch_id = %s
                  AND is_active = TRUE
                """,
                (
                    department_id,
                    branch_id,
                ),
            )

            if cur.fetchone() is None:
                raise ValueError(
                    "Selected department does not belong to the selected branch "
                    "or the department is inactive."
                )

            # ------------------------------------------
            # 9.2 Confirm branch is active
            # ------------------------------------------

            cur.execute(
                """
                SELECT id
                FROM public.branches
                WHERE id = %s
                  AND is_active = TRUE
                """,
                (branch_id,),
            )

            if cur.fetchone() is None:
                raise ValueError(
                    "Selected branch does not exist or is inactive."
                )

            # ------------------------------------------
            # 9.3 Final Add Permission Check
            # ------------------------------------------

            if role != "super_admin":

                cur.execute(
                    """
                    SELECT 1
                    FROM public.user_department_permissions
                    WHERE user_id = %s
                      AND branch_id = %s
                      AND department_id = %s
                      AND can_add = TRUE
                    LIMIT 1
                    """,
                    (
                        user_id,
                        branch_id,
                        department_id,
                    ),
                )

                if cur.fetchone() is None:
                    raise PermissionError(
                        "You don't have permission to add candidates "
                        "in this department."
                    )

            # ------------------------------------------
            # 9.4 Validate selected position
            # ------------------------------------------

            cur.execute(
                """
                SELECT
                    id,
                    position_name
                FROM public.positions
                WHERE id = %s
                  AND department_id = %s
                  AND is_active = TRUE
                  AND deleted_at IS NULL
                LIMIT 1
                """,
                (
                    position_id,
                    department_id,
                )
            )

            position_row = cur.fetchone()

            if position_row is None:
                raise ValueError(
                    "Selected position does not belong to the selected department "
                    "or the position is inactive."
                )

            position_name = position_row[1]

            # ------------------------------------------
            # 9.5 Check duplicate phone and email
            # ------------------------------------------

            phone_exists, email_exists = (
                check_duplicate_candidates(cur)
            )

            if phone_exists or email_exists:

                duplicate_candidates = (
                    fetch_duplicate_previews(cur)
                )

                duplicate_detected = True

                if phone_exists and email_exists:
                    raise ValueError(
                        "This phone number and email address are both already registered."
                    )

                elif phone_exists:
                    raise ValueError(
                        "This phone number is already registered."
                    )

                else:
                    raise ValueError(
                        "This email address is already registered."
                    )

            # ------------------------------------------
            # 9.6 Save files AFTER duplicate check
            # ------------------------------------------

            if profile_image_file and profile_image_file.filename:
                profile_image_path = save_upload(
                    profile_image_file,
                    "profile_image"
                )
                uploaded_paths.append(profile_image_path)

            cv_path = save_upload(cv_file, "cv")
            uploaded_paths.append(cv_path)

            for attachment_file in attachment_files:
                attachment_path = save_upload(
                    attachment_file,
                    "attachment"
                )

                attachment_paths.append(attachment_path)
                uploaded_paths.append(attachment_path)

            # ------------------------------------------
            # 9.7 Insert candidate
            # ------------------------------------------

            cur.execute(
                """
                INSERT INTO public.candidates (
                    name,
                    phone,
                    email,
                    address,
                    nrc,
                    father_name,
                    expected_salary,
                    work_experience,
                    other_trainings,
                    education,
                    height_weight,
                    marital_status,
                    religion,
                    ethnicity,
                    date_of_birth,
                    profile_image_path,
                    position,
                    position_id,
                    channel,
                    additional_data,
                    department_id,
                    branch_id,
                    cv_file_path,
                    other_attachment_path,
                    status,
                    created_by,
                    updated_by
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    'applied', %s, %s
                )
                RETURNING id
                """,
                (
                    name,
                    phone,
                    email,
                    address,
                    nrc,
                    father_name,
                    expected_salary,
                    work_experience,
                    other_trainings,
                    education,
                    height_weight,
                    marital_status,
                    religion,
                    ethnicity,
                    date_of_birth,
                    profile_image_path,
                    position_name,
                    position_id,
                    channel,
                    additional_data,
                    department_id,
                    branch_id,
                    cv_path,
                    json.dumps(attachment_paths) if attachment_paths else None,
                    user_id,
                    user_id,
                ),
            )

            new_id = cur.fetchone()[0]

            # ------------------------------------------
            # 9.8 Save initial status history
            # ------------------------------------------

            record_status_history(
                cur,
                new_id,
                None,
                "applied",
                "status_change",
                remarks="Candidate created",
            )

        conn.commit()
        committed = True

        success_message = "Candidate added successfully."

        # ----------------------------------------------
        # AJAX success response
        # ----------------------------------------------

        if is_ajax:
            return jsonify({
                "ok": True,
                "message": success_message,
                "candidate_id": new_id,
                "redirect_url": url_for(
                    "candidate.view_candidates",
                    toast="success"
                )
            }), 200

        flash(success_message, "success")

        return redirect(
            url_for(
                "candidate.view_candidates",
                toast="success",
            )
        )

    # --------------------------------------------------
    # 10. Handle permission denied
    # --------------------------------------------------

    except PermissionError as exc:

        if conn:
            conn.rollback()

        current_app.logger.warning(
            "Add candidate permission denied: "
            "user_id=%s department_id=%s branch_id=%s",
            user_id,
            department_id,
            branch_id
        )

        if is_ajax:
            return json_error(
                str(exc),
                status=403,
                permission_denied=True
            )

        return render_form(
            permission_denied=True,
            permission_message=str(exc)
        ), 403

    # --------------------------------------------------
    # 11. Handle validation / business errors
    # --------------------------------------------------

    except ValueError as exc:

        if conn:
            conn.rollback()

        errors.append(str(exc))

    # --------------------------------------------------
    # 12. Handle database and unexpected errors
    # --------------------------------------------------

    except Exception as exc:

        if conn:
            conn.rollback()

        if getattr(exc, "pgcode", None) == "23505":

            constraint_name = getattr(
                getattr(exc, "diag", None),
                "constraint_name",
                "",
            )

            duplicate_constraints = (
                "uq_candidates_phone_normalized",
                "uq_candidates_email_lower",
            )

            if constraint_name in duplicate_constraints:

                duplicate_detected = True

                try:

                    with conn.cursor() as cur:

                        phone_exists, email_exists = (
                            check_duplicate_candidates(cur)
                        )

                        duplicate_candidates = (
                            fetch_duplicate_previews(cur)
                        )

                    if phone_exists and email_exists:
                        errors.append(
                            "This phone number and email address are both already registered."
                        )

                    elif phone_exists:
                        errors.append(
                            "This phone number is already registered."
                        )

                    elif email_exists:
                        errors.append(
                            "This email address is already registered."
                        )

                    else:
                        errors.append(
                            "Duplicate candidate information detected. "
                            "Please check the phone and email."
                        )

                except Exception:

                    current_app.logger.exception(
                        "Failed to retrieve duplicate candidate information"
                    )

                    errors.append(
                        "Duplicate phone number or email address detected."
                    )

            else:

                current_app.logger.exception(
                    "Failed to add candidate due to a database constraint"
                )

                errors.append(
                    "Could not save candidate because of a database constraint."
                )

        else:

            current_app.logger.exception(
                "Failed to add candidate"
            )

            errors.append(
                "Could not save candidate. "
                "Please check the database and server log."
            )

    # --------------------------------------------------
    # 13. Close database and clean up uploaded files
    # --------------------------------------------------

    finally:

        if conn:
            conn.close()

        if not committed:

            for relative_path in uploaded_paths:

                try:
                    remove_uploaded_file(relative_path)

                except OSError:

                    current_app.logger.exception(
                        "Failed to clean up uploaded candidate file"
                    )

    # --------------------------------------------------
    # 14. Return AJAX duplicate / error response
    # --------------------------------------------------

    if is_ajax:

        message = (
            errors[0]
            if errors
            else "Could not save candidate."
        )

        return json_error(
            message,
            status=409 if duplicate_detected else 400,
            errors=errors,
            duplicate=duplicate_detected,
            duplicates=duplicate_candidates
        )

    # --------------------------------------------------
    # 15. Normal non-AJAX form response
    # --------------------------------------------------

    return render_form(
        errors=errors,
        duplicates=duplicate_candidates
    )


# ======================================================
# GET: ADD CANDIDATE PAGE
# ======================================================

@candidate_bp.route("/candidates/add", methods=["GET"])
@login_required
def add_candidate_page():

    role = current_role()
    department_id = current_department_id()
    user_id = session.get("user_id")

    conn = get_connection()

    try:

        with conn.cursor() as cur:

            # ------------------------------------------
            # 1. Get available departments
            # ------------------------------------------

            departments = get_available_candidate_departments(
                role,
                department_id,
                user_id
            )

            department_ids = [
                int(department["id"])
                for department in departments
            ]

            # ------------------------------------------
            # 2. Attach branch_id to departments
            # ------------------------------------------

            if department_ids:

                cur.execute(
                    """
                    SELECT id, branch_id
                    FROM public.departments
                    WHERE id = ANY(%s)
                    """,
                    (department_ids,)
                )

                department_branch_map = {
                    row[0]: row[1]
                    for row in cur.fetchall()
                }

                for department in departments:
                    department["branch_id"] = (
                        department_branch_map.get(
                            int(department["id"])
                        )
                    )

                # --------------------------------------
                # 3. Get positions for available departments
                # --------------------------------------

                cur.execute(
                    """
                    SELECT
                        id,
                        department_id,
                        position_name
                    FROM public.positions
                    WHERE department_id = ANY(%s)
                      AND is_active = TRUE
                      AND deleted_at IS NULL
                    ORDER BY position_name ASC
                    """,
                    (department_ids,)
                )

                positions = rows_as_dicts(cur)

            else:
                positions = []

            # ------------------------------------------
            # 4. Get branches
            # ------------------------------------------

            if role == "super_admin":

                cur.execute(
                    """
                    SELECT id, name
                    FROM public.branches
                    WHERE is_active = TRUE
                    ORDER BY name
                    """
                )

                branches = rows_as_dicts(cur)

            else:

                allowed_branch_ids = sorted({
                    int(department["branch_id"])
                    for department in departments
                    if department.get("branch_id") is not None
                })

                if allowed_branch_ids:

                    cur.execute(
                        """
                        SELECT id, name
                        FROM public.branches
                        WHERE is_active = TRUE
                          AND id = ANY(%s)
                        ORDER BY name
                        """,
                        (allowed_branch_ids,)
                    )

                    branches = rows_as_dicts(cur)

                else:
                    branches = []

            # ------------------------------------------
            # 5. Check Add Candidate Permission
            # ------------------------------------------

            permission_denied = False
            permission_message = ""

            if role != "super_admin":

                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions
                        WHERE user_id = %s
                          AND can_add = TRUE
                    )
                    """,
                    (user_id,)
                )

                has_add_permission = cur.fetchone()[0]

                if not has_add_permission:

                    permission_denied = True

                    permission_message = (
                        "You don't have permission to add candidates. "
                        "Please contact your administrator."
                    )

        return render_template(
            "add_candidate.html",
            departments=departments,
            branches=branches,
            positions=positions,
            role=role,
            form_mode="auto",
            auto_form_data={},
            manual_form_data={},
            form_errors=[],
            duplicate_candidates=[],
            permission_denied=permission_denied,
            permission_message=permission_message,
        )

    finally:
        conn.close()


def get_available_candidate_departments(
    role,
    department_id=None,
    user_id=None
):
    """
    Super Admin:
        Return all active departments.

    Department Head:
        Return only assigned active departments.
        If no user_departments mapping exists,
        use legacy users.department_id.
    """

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # Super Admin can access all active departments
            if role == "super_admin":

                cur.execute(
                    """
                    SELECT
                        id,
                        name,
                        short_name,
                        branch_id
                    FROM public.departments
                    WHERE is_active = TRUE
                    ORDER BY name
                    """
                )

                return rows_as_dicts(cur)

            # Department Head can access assigned departments
            elif role == "department_head" and user_id:

                cur.execute(
                    """
                    SELECT
                        d.id,
                        d.name,
                        d.short_name,
                        d.branch_id
                    FROM public.user_departments ud
                    JOIN public.departments d
                        ON d.id = ud.department_id
                    WHERE ud.user_id = %s
                      AND d.is_active = TRUE
                    ORDER BY d.name
                    """,
                    (user_id,)
                )

                departments = rows_as_dicts(cur)

                # Backward compatibility:
                # Use the old users.department_id
                # if no active assigned department is found.
                if not departments:

                    cur.execute(
                        """
                        SELECT
                            d.id,
                            d.name,
                            d.short_name,
                            d.branch_id
                        FROM public.users u
                        JOIN public.departments d
                            ON d.id = u.department_id
                        WHERE u.id = %s
                          AND u.role = 'department_head'
                          AND d.is_active = TRUE
                        ORDER BY d.name
                        """,
                        (user_id,)
                    )

                    departments = rows_as_dicts(cur)

                return departments

            # No permission
            return []

    finally:
        conn.close()

def get_available_branches():
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name
                FROM branches
                WHERE is_active = TRUE
                ORDER BY name
                """
            )
            return rows_as_dicts(cur)
    finally:
        conn.close()

# --------------------------------------------------
# CANDIDATE DECISION EMAIL HELPER
# --------------------------------------------------


def _send_candidate_decision_email(
    recipient,
    subject,
    body,
    attachment=None,
):
    """
    Send candidate decision email through SMTP.

    attachment:
        Optional tuple:
        (filename, content_type, file_data)
    """

    recipient = (recipient or "").strip()
    subject = (subject or "").strip()
    body = (body or "").strip()

    if not recipient or not subject or not body:
        raise ValueError(
            "Email recipient, subject and message are required."
        )

    smtp_host = os.getenv(
        "SMTP_HOST",
        "smtp.gmail.com",
    ).strip()

    smtp_port = int(os.getenv("SMTP_PORT", "587"))

    smtp_username = os.getenv(
        "SMTP_USERNAME",
        "",
    ).strip()

    smtp_password = os.getenv(
        "SMTP_PASSWORD",
        "",
    )

    smtp_sender = (
        os.getenv("SMTP_SENDER", "").strip()
        or smtp_username
    )

    use_ssl = (
        os.getenv("SMTP_USE_SSL", "False")
        .strip()
        .lower()
        in ("1", "true", "yes", "on")
    )

    use_tls = (
        os.getenv("SMTP_USE_TLS", "True")
        .strip()
        .lower()
        in ("1", "true", "yes", "on")
    )

    if (
        not smtp_host
        or not smtp_username
        or not smtp_password
        or not smtp_sender
    ):
        raise ValueError(
            "SMTP configuration is incomplete."
        )

    if use_ssl and use_tls:
        raise ValueError(
            "SMTP_USE_SSL and SMTP_USE_TLS cannot both be enabled."
        )

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = smtp_sender
    message["To"] = recipient
    message.set_content(body)

    if attachment:
        filename, content_type, file_data = attachment

        maintype, subtype = (
            (content_type or "application/octet-stream").split("/", 1)
            if "/" in (content_type or "")
            else ("application", "octet-stream")
        )

        message.add_attachment(
            file_data,
            maintype=maintype,
            subtype=subtype,
            filename=filename,
        )

    def send_and_check(server):
        refused = server.send_message(message)

        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)

    if use_ssl:
        with smtplib.SMTP_SSL(
            smtp_host,
            smtp_port,
            timeout=20,
            context=ssl.create_default_context(),
        ) as server:

            server.login(
                smtp_username,
                smtp_password,
            )

            send_and_check(server)

    else:
        with smtplib.SMTP(
            smtp_host,
            smtp_port,
            timeout=20,
        ) as server:

            server.ehlo()

            if use_tls:
                server.starttls(
                    context=ssl.create_default_context()
                )
                server.ehlo()

            server.login(
                smtp_username,
                smtp_password,
            )

            send_and_check(server)


# --------------------------------------------------
# CANDIDATE PIPELINE
# URL: /candidates
# --------------------------------------------------
@candidate_bp.route("/candidates", methods=["GET"])
@login_required
def candidates():

    role = current_role()
    department_id = current_department_id()
    user_id = session.get("user_id")

    active_tab = (
        request.args.get("tab") or "candidates"
    ).strip()

    if active_tab not in PIPELINE_TABS:
        active_tab = "candidates"

    tab_config = PIPELINE_TABS[active_tab]

    global_search = (
        request.args.get("global_search") or ""
    ).strip()

    stage_search = (
        request.args.get("stage_search") or ""
    ).strip()

    selected_status = (
        request.args.get("status") or ""
    ).strip()

    if selected_status not in tab_config["statuses"]:
        selected_status = ""

    if global_search:
        stage_search = ""
        selected_status = ""

    # --------------------------------------------------
    # USER DEPARTMENT ACCESS
    # --------------------------------------------------

    available_departments = get_available_candidate_departments(
        role,
        department_id,
        user_id
    )

    allowed_department_ids = [
        int(department["id"])
        for department in available_departments
    ]

    # Super Admin: all departments
    # Department Head: assigned departments only
    if role == "super_admin":
        department_scope_sql = ""
        department_scope_params = []

    elif role == "department_head" and allowed_department_ids:
        department_scope_sql = " AND c.department_id = ANY(%s)"
        department_scope_params = [allowed_department_ids]

    else:
        # No valid department access
        department_scope_sql = " AND 1 = 0"
        department_scope_params = []

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # --------------------------------------------------
            # DEPARTMENT DROPDOWN DATA
            # --------------------------------------------------

            departments = available_departments

            # --------------------------------------------------
            # MAIN CANDIDATE QUERY
            # --------------------------------------------------

            sql = """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.address,
                    c.nrc,
                    c.department_id,
                    c.branch_id,
                    c.position,
                    -- CANDIDATE VIEW PERMISSION
                    CASE
                        WHEN %s = 'super_admin' THEN TRUE
                        ELSE EXISTS (
                            SELECT 1
                            FROM public.user_department_permissions udp
                            WHERE udp.user_id = %s
                              AND udp.branch_id = c.branch_id
                              AND udp.department_id = c.department_id
                              AND udp.can_view = TRUE
                        )
                    END AS can_view,
                    c.channel,
                    c.cv_file_path,
                    c.other_attachment_path,
                    c.status,
                    c.created_at,
                    c.updated_at,
                    (
                        SELECT h.created_at
                        FROM public.candidate_status_history h
                        WHERE h.candidate_id = c.id
                        AND h.to_status = 'joined'
                        ORDER BY h.created_at ASC
                        LIMIT 1
                    ) AS joined_date,
                    d.name AS department_name,
                    b.name AS branch_name,

                    -- FIRST INTERVIEW
                    fi.interview_date AS first_interview_date,
                    fi.interview_time AS first_interview_time,
                    fi.interviewer AS first_interviewer,
                    fi.status AS first_interview_status,

                    (
                        fi.interview_date + fi.interview_time
                        < (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Yangon')
                        AND fi.status <> 'cancelled'
                    ) AS first_interview_passed,

                    -- SECOND INTERVIEW
                    si.interview_date AS second_interview_date,
                    si.interview_time AS second_interview_time,
                    si.interviewer AS second_interviewer,
                    si.status AS second_interview_status,

                    (
                        si.interview_date + si.interview_time
                        < (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Yangon')
                        AND si.status <> 'cancelled'
                    ) AS second_interview_passed

                FROM public.candidates c

                JOIN public.departments d
                    ON d.id = c.department_id

                LEFT JOIN public.branches b
                    ON b.id = c.branch_id

                LEFT JOIN public.candidate_interviews fi
                    ON fi.candidate_id = c.id
                    AND fi.interview_stage = 'first_interview'

                LEFT JOIN public.candidate_interviews si
                    ON si.candidate_id = c.id
                    AND si.interview_stage = 'second_interview'

                WHERE c.deleted_at IS NULL
            """
                        
            params = [role, user_id]

            # Apply user department permission
            sql += department_scope_sql
            params.extend(department_scope_params)

            # --------------------------------------------------
            # GLOBAL SEARCH
            # --------------------------------------------------

            if global_search:

                sql += """
                    AND (
                        c.name ILIKE %s
                        OR c.phone ILIKE %s
                        OR c.email ILIKE %s
                        OR COALESCE(c.nrc, '') ILIKE %s
                        OR d.name ILIKE %s
                        OR c.id::text ILIKE %s
                    )
                """

                keyword = f"%{global_search}%"
                params.extend([keyword] * 6)

            else:

                # --------------------------------------------------
                # PIPELINE STATUS FILTER
                # --------------------------------------------------

                sql += " AND c.status = ANY(%s)"
                params.append(list(tab_config["statuses"]))

                # --------------------------------------------------
                # STAGE SEARCH
                # --------------------------------------------------

                if stage_search:

                    sql += """
                        AND (
                            c.name ILIKE %s
                            OR c.phone ILIKE %s
                            OR c.email ILIKE %s
                            OR COALESCE(c.nrc, '') ILIKE %s
                            OR d.name ILIKE %s
                            OR b.name ILIKE %s
                            OR c.id::text ILIKE %s
                        )
                    """

                    keyword = f"%{stage_search}%"

                    # Seven search conditions
                    params.extend([keyword] * 7)

                # --------------------------------------------------
                # SELECTED STATUS FILTER
                # --------------------------------------------------

                if selected_status:

                    sql += " AND c.status = %s"
                    params.append(selected_status)

            sql += """
                ORDER BY
                    c.created_at DESC NULLS LAST,
                    c.id DESC
            """

            cur.execute(sql, tuple(params))

            candidate_list = rows_as_dicts(cur)

            # --------------------------------------------------
            # TOTAL CANDIDATE COUNT
            # --------------------------------------------------

            scope_sql = """
                FROM public.candidates
                WHERE deleted_at IS NULL
            """

            scope_params = []

            if role == "department_head":

                if allowed_department_ids:

                    scope_sql += """
                        AND department_id = ANY(%s)
                    """

                    scope_params.append(allowed_department_ids)

                else:

                    scope_sql += " AND 1 = 0"

            cur.execute(
                "SELECT COUNT(*) " + scope_sql,
                tuple(scope_params)
            )

            total_count = cur.fetchone()[0]

            # --------------------------------------------------
            # JOINED COUNT
            # --------------------------------------------------

            joined_sql = (
                "SELECT COUNT(*) "
                + scope_sql
                + " AND status = 'joined'"
            )

            cur.execute(
                joined_sql,
                tuple(scope_params)
            )

            joined_count = cur.fetchone()[0]

            # --------------------------------------------------
            # NEW CANDIDATE COUNT
            # --------------------------------------------------

            new_sql = (
                "SELECT COUNT(*) "
                + scope_sql
                + " AND status = 'applied'"
            )

            cur.execute(
                new_sql,
                tuple(scope_params)
            )

            new_count = cur.fetchone()[0]

            # --------------------------------------------------
            # PIPELINE TAB COUNTS
            # --------------------------------------------------

            tab_counts = {}

            for key, config in PIPELINE_TABS.items():

                count_sql = """
                    SELECT COUNT(*)
                    FROM public.candidates
                    WHERE deleted_at IS NULL
                        AND status = ANY(%s)
                """

                count_params = [
                    list(config["statuses"])
                ]

                if role == "department_head":

                    if allowed_department_ids:

                        count_sql += """
                            AND department_id = ANY(%s)
                        """

                        count_params.append(
                            allowed_department_ids
                        )

                    else:

                        count_sql += " AND 1 = 0"

                cur.execute(
                    count_sql,
                    tuple(count_params)
                )

                tab_counts[key] = cur.fetchone()[0]

        # --------------------------------------------------
        # RENDER PAGE
        # --------------------------------------------------

        return render_template(
            "candidate.html",
            candidates=candidate_list,
            departments=departments,
            statuses=CANDIDATE_STATUSES,
            search=global_search,
            global_search=global_search,
            stage_search=stage_search,
            selected_status=selected_status,
            active_tab=active_tab,
            tab_config=tab_config,
            pipeline_tabs=PIPELINE_TABS,
            total_count=total_count,
            joined_count=joined_count,
            new_count=new_count,
            tab_counts=tab_counts,
            current_role=role,
        )

    finally:
        conn.close()

# --------------------------------------------------
# INTERVIEW DECISION VALIDATION HELPER
# --------------------------------------------------
def _check_interview_decision_allowed(cur, candidate_id, active_tab):
    """
    Check whether Accept / Reject is allowed for a candidate.

    First Interview and Second Interview stages:
    The scheduled interview date + time must be in the past
    (using Asia/Yangon timezone).
    """

    interview_stage = None

    if active_tab == "first_interview":
        interview_stage = "first_interview"

    elif active_tab == "second_interview":
        interview_stage = "second_interview"

    else:
        return True, None

    cur.execute(
        """
        SELECT
            interview_date,
            interview_time,
            interviewer,
            status,
            (
                interview_date + interview_time
                < (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Yangon')
            ) AS interview_passed

        FROM public.candidate_interviews

        WHERE candidate_id = %s
          AND interview_stage = %s

        FOR UPDATE
        """,
        (candidate_id, interview_stage),
    )

    interview = cur.fetchone()

    if not interview:
        return (
            False,
            "Interview schedule not found. "
            "Accept and Reject are unavailable.",
        )

    # Handle tuple vs dict
    if isinstance(interview, dict):
        interview_date = interview["interview_date"]
        interview_time = interview["interview_time"]
        interview_passed = interview["interview_passed"]
    else:
        interview_date = interview[0]
        interview_time = interview[1]
        interview_passed = interview[4]

    if not interview_passed:
        formatted_date = interview_date.strftime("%d %b %Y")
        formatted_time = interview_time.strftime("%I:%M %p")
        
        return (
            False,
            f"You can only Accept or Reject after the scheduled "
            f"interview time has passed. Scheduled: {formatted_date} at {formatted_time}.",
        )

    return True, None

# --------------------------------------------------
# ACCEPT CANDIDATE
# URL: /candidates/<id>/accept (POST)
# --------------------------------------------------
@candidate_bp.route(
    "/candidates/<int:candidate_id>/accept",
    methods=["POST"],
)
@login_required
def accept_candidate(candidate_id):

    import os
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo

    active_tab = (
        request.form.get("tab") or "candidates"
    ).strip()

    if active_tab not in PIPELINE_TABS:
        abort(400)

    config = PIPELINE_TABS[active_tab]
    next_status = config.get("next_status")

    if not next_status:
        abort(400)

    recipient = (request.form.get("email_to") or "").strip()
    subject = (request.form.get("email_subject") or "").strip()
    body = (request.form.get("email_body") or "").strip()

    remarks = (
        request.form.get("remarks") or ""
    ).strip() or None

    # --------------------------------------------------
    # OFFER ATTACHMENT: ONLY SECOND INTERVIEW -> OFFER
    # --------------------------------------------------

    is_second_interview_to_offer = (
        active_tab == "second_interview"
        and next_status == "offer"
    )

    uploaded_file = request.files.get("email_attachment")

    attachment = None

    if uploaded_file and uploaded_file.filename:

        # Reject attachments from all other Accept flows.
        if not is_second_interview_to_offer:
            flash(
                "Attachment is not allowed for this acceptance stage.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        filename = os.path.basename(
            uploaded_file.filename
        ).strip()

        allowed_extensions = {
            "pdf",
            "doc",
            "docx",
            "jpeg",
            "jpg",
            "png",
        }

        extension = (
            filename.rsplit(".", 1)[1].lower()
            if "." in filename
            else ""
        )

        if extension not in allowed_extensions:
            flash(
                "Offer attachment only supports PDF, DOC, DOCX, JPEG, JPG and PNG.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        if len(filename) > 255:
            flash(
                "Attachment filename cannot exceed 255 characters.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        file_data = uploaded_file.read()

        if not file_data:
            flash(
                "The selected attachment is empty.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        if len(file_data) > 10 * 1024 * 1024:
            flash(
                "Offer attachment cannot exceed 10 MB.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        content_type = (
            uploaded_file.mimetype
            or "application/octet-stream"
        )

        attachment = (
            filename,
            content_type,
            file_data,
        )

    # --------------------------------------------------
    # INTERVIEW SCHEDULE INPUT
    # --------------------------------------------------

    interview_stage = None
    interview_date = None
    interview_time = None
    interviewer = None

    if active_tab == "interview_request":
        interview_stage = "first_interview"

    elif active_tab == "first_interview":
        interview_stage = "second_interview"

    if interview_stage:

        interview_date_input = (
            request.form.get("interview_date") or ""
        ).strip()

        interview_time_input = (
            request.form.get("interview_time") or ""
        ).strip()

        interviewer = (
            request.form.get("interviewer") or ""
        ).strip()

        if (
            not interview_date_input
            or not interview_time_input
            or not interviewer
        ):
            flash(
                "Interview date, time and interviewer are required. "
                "Candidate status was not changed.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        if len(interviewer) > 150:
            flash(
                "Interviewer name cannot exceed 150 characters.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        try:
            interview_date = datetime.strptime(
                interview_date_input,
                "%Y-%m-%d",
            ).date()

            interview_time = datetime.strptime(
                interview_time_input,
                "%H:%M",
            ).time()

        except ValueError:
            flash(
                "Invalid interview date or time. "
                "Candidate status was not changed.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        now_yangon = datetime.now(
            ZoneInfo("Asia/Yangon")
        )

        scheduled_datetime = datetime.combine(
            interview_date,
            interview_time,
        )

        if scheduled_datetime <= now_yangon.replace(
            tzinfo=None
        ):
            flash(
                "Interview date and time must be in the future.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        body = (
            body
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )

        body = re.sub(
            r"(?im)"
            r"^[ \t]*Interview Schedule[ \t]*\n"
            r"(?:"
            r"^[ \t]*(?:Date|Time|Interviewer)[ \t]*:.*\n?"
            r"){1,3}",
            "",
            body,
        )

        body = re.sub(
            r"\n[ \t]*\n(?:[ \t]*\n)+",
            "\n\n",
            body,
        ).strip()

        formatted_date = interview_date.strftime(
            "%d %B %Y"
        )

        formatted_time = interview_time.strftime(
            "%I:%M %p"
        )

        schedule_text = (
            "Interview Schedule\n"
            f"Date: {formatted_date}\n"
            f"Time: {formatted_time}\n"
            f"Interviewer: {interviewer}"
        )

        if body:
            body = body + "\n\n" + schedule_text
        else:
            body = schedule_text

    # --------------------------------------------------
    # DATABASE
    # --------------------------------------------------

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            candidate = candidate_is_accessible(
                cur,
                candidate_id,
                lock=True,
            )

            # --------------------------------------------------
            # VALIDATE EMPLOYEE CODE WHEN MOVING TO JOINED
            # --------------------------------------------------

            if candidate["status"] not in config["statuses"]:
                conn.rollback()
                flash(
                    "Candidate status has changed or is not in this stage.",
                    "error",
                )
                return _candidate_list_redirect(active_tab)

            employee_code, employee_code_error = (
                validate_joined_employee_code(
                    cur,
                    candidate_id,
                    next_status,
                )
            )

            if employee_code_error:
                conn.rollback()

                flash(
                    employee_code_error
                    + " Candidate status was not changed.",
                    "error",
                )

                return _candidate_list_redirect(active_tab)


            candidate_email = (
                candidate.get("email") or ""
            ).strip()

            has_email = bool(candidate_email)

            if has_email and not recipient:
                recipient = candidate_email

            # Email is required only when candidate has email.
            if has_email and (
                not recipient or not subject or not body
            ):
                conn.rollback()
                flash(
                    "Email recipient, subject and message are required. "
                    "Candidate status was not changed.",
                    "error",
                )
                return _candidate_list_redirect(active_tab)

            # Check interview decision time.
            allowed, error_message = (
                _check_interview_decision_allowed(
                    cur,
                    candidate_id,
                    active_tab,
                )
            )

            if not allowed:
                conn.rollback()
                flash(error_message, "error")
                return _candidate_list_redirect(active_tab)

            # --------------------------------------------------
            # SEND EMAIL WITH OPTIONAL OFFER ATTACHMENT
            # --------------------------------------------------

            if has_email:

                try:
                    _send_candidate_decision_email(
                        recipient,
                        subject,
                        body,
                        attachment=attachment,
                    )

                except Exception:
                    conn.rollback()

                    current_app.logger.exception(
                        "Candidate acceptance email failed."
                    )

                    flash(
                        "Email could not be sent. Candidate status "
                        "and history were not changed.",
                        "error",
                    )
                    return _candidate_list_redirect(active_tab)

            # --------------------------------------------------
            # SAVE INTERVIEW SCHEDULE
            # --------------------------------------------------

            if interview_stage:

                cur.execute(
                    """
                    INSERT INTO public.candidate_interviews
                    (
                        candidate_id,
                        interview_stage,
                        interview_date,
                        interview_time,
                        interviewer,
                        status,
                        created_by
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, 'scheduled', %s
                    )
                    ON CONFLICT (
                        candidate_id,
                        interview_stage
                    )
                    DO UPDATE SET
                        interview_date = EXCLUDED.interview_date,
                        interview_time = EXCLUDED.interview_time,
                        interviewer = EXCLUDED.interviewer,
                        status = 'scheduled',
                        reminder_sent_at = NULL,
                        overdue_reminder_sent_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        candidate_id,
                        interview_stage,
                        interview_date,
                        interview_time,
                        interviewer,
                        session.get("user_id"),
                    ),
                )

            # --------------------------------------------------
            # UPDATE CANDIDATE STATUS
            # --------------------------------------------------

            cur.execute(
                """
                UPDATE public.candidates
                SET status = %s,
                    employee_code = CASE
                        WHEN %s = 'joined' THEN %s
                        ELSE employee_code
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (
                    next_status,
                    next_status,
                    employee_code,
                    candidate_id,
                ),
            )

            # --------------------------------------------------
            # SAVE STATUS HISTORY
            # --------------------------------------------------

            history_id = record_status_history(
                cur,
                candidate_id,
                candidate["status"],
                next_status,
                "accept",
                remarks=remarks,
            )

            # --------------------------------------------------
            # SAVE OFFER ATTACHMENT IN SAME HISTORY ROW
            # --------------------------------------------------

            if attachment:

                filename, content_type, file_data = attachment

                cur.execute(
                    """
                    UPDATE public.candidate_status_history
                    SET
                        attachment_file_name = %s,
                        attachment_content_type = %s,
                        attachment_file_size = %s,
                        attachment_file_data = %s
                    WHERE id = %s
                    """,
                    (
                        filename,
                        content_type,
                        len(file_data),
                        file_data,
                        history_id,
                    ),
                )

        conn.commit()

        if has_email:
            message = "Email sent and candidate moved to "
        else:
            message = "Candidate moved to "

        flash(
            message
            + next_status.replace("_", " ").title()
            + (
                ". Interview schedule and interviewer saved."
                if interview_stage
                else "."
            )
            + (
                " Offer attachment saved successfully."
                if attachment
                else ""
            )
            + (
                ""
                if has_email
                else " Please notify the candidate manually."
            ),
            "success",
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to accept candidate."
        )

        flash(
            "Could not complete candidate acceptance. "
            "Please check the server log.",
            "error",
        )

    finally:
        conn.close()

    return _candidate_list_redirect(active_tab)

@candidate_bp.route("/interview-schedules", methods=["GET"])
@login_required
def interview_schedules():

    from flask import request, session, render_template, flash, redirect, url_for
    from datetime import datetime
    from werkzeug.exceptions import HTTPException

    conn = get_connection()

    try:
        # --------------------------------------------------
        # 1. GET FILTER PARAMETERS
        # --------------------------------------------------

        stage_filter = (request.args.get("stage") or "").strip()
        search_query = (request.args.get("search") or "").strip()

        from_date_filter = (request.args.get("from_date") or "").strip()
        to_date_filter = (request.args.get("to_date") or "").strip()

        status_filter = (request.args.get("status") or "").strip()

        branch_filter = (request.args.get("branch_id") or "").strip()
        department_filter = (request.args.get("department_id") or "").strip()

        # --------------------------------------------------
        # 1.1 PAGINATION PARAMETERS
        # --------------------------------------------------

        PER_PAGE = 10

        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1

        page = max(page, 1)

        # --------------------------------------------------
        # 2. VALIDATE DATE FILTERS
        # --------------------------------------------------

        if from_date_filter:
            try:
                datetime.strptime(from_date_filter, "%Y-%m-%d")
            except ValueError:
                from_date_filter = ""

        if to_date_filter:
            try:
                datetime.strptime(to_date_filter, "%Y-%m-%d")
            except ValueError:
                to_date_filter = ""

        if (
            from_date_filter
            and to_date_filter
            and from_date_filter > to_date_filter
        ):
            flash("From Date cannot be later than To Date.", "warning")
            from_date_filter = ""
            to_date_filter = ""

        # --------------------------------------------------
        # 3. VALIDATE BRANCH / DEPARTMENT IDs
        # --------------------------------------------------

        try:
            branch_filter = int(branch_filter) if branch_filter else None
        except (TypeError, ValueError):
            branch_filter = None

        try:
            department_filter = (
                int(department_filter)
                if department_filter
                else None
            )
        except (TypeError, ValueError):
            department_filter = None

        user_role = session.get("role")
        user_id = session.get("user_id")
        session_department_id = session.get("department_id")

        is_super_admin = user_role == "super_admin"

        # --------------------------------------------------
        # 4. GET ACCESSIBLE DEPARTMENTS
        # --------------------------------------------------

        available_department_ids = []

        if not is_super_admin:

            available_departments = get_available_candidate_departments(
                user_role,
                session_department_id,
                user_id
            )

            for department in available_departments:

                if isinstance(department, dict):
                    department_id = (
                        department.get("id")
                        or department.get("department_id")
                    )

                elif isinstance(department, (tuple, list)):
                    department_id = department[0]

                else:
                    department_id = department

                try:
                    department_id = int(department_id)

                    if department_id not in available_department_ids:
                        available_department_ids.append(department_id)

                except (TypeError, ValueError):
                    continue

        # --------------------------------------------------
        # 5. LOAD AVAILABLE BRANCHES
        # --------------------------------------------------

        with conn.cursor() as cur:

            if is_super_admin:

                cur.execute("""
                    SELECT
                        id,
                        name
                    FROM branches
                    WHERE is_active = TRUE
                    ORDER BY name
                """)

            else:

                if available_department_ids:

                    cur.execute("""
                        SELECT DISTINCT
                            b.id,
                            b.name
                        FROM branches b
                        INNER JOIN departments d
                            ON d.branch_id = b.id
                        WHERE
                            b.is_active = TRUE
                            AND d.id = ANY(%s)
                            AND d.is_active = TRUE
                        ORDER BY b.name
                    """, (available_department_ids,))

                else:

                    cur.execute("""
                        SELECT
                            id,
                            name
                        FROM branches
                        WHERE 1 = 0
                    """)

            branches = rows_as_dicts(cur)

        available_branch_ids = []

        for branch in branches:
            try:
                available_branch_ids.append(int(branch["id"]))
            except (TypeError, ValueError):
                continue

        # --------------------------------------------------
        # 6. VALIDATE SELECTED BRANCH
        # --------------------------------------------------

        if branch_filter and branch_filter not in available_branch_ids:

            branch_filter = None
            department_filter = None

            flash(
                "You do not have permission to access this branch.",
                "warning"
            )

        # --------------------------------------------------
        # 7. LOAD DEPARTMENTS FOR SELECTED BRANCH
        # --------------------------------------------------

        departments = []

        if branch_filter:

            with conn.cursor() as cur:

                if is_super_admin:

                    cur.execute("""
                        SELECT
                            id,
                            name,
                            short_name,
                            branch_id
                        FROM departments
                        WHERE
                            branch_id = %s
                            AND is_active = TRUE
                        ORDER BY name
                    """, (branch_filter,))

                elif available_department_ids:

                    cur.execute("""
                        SELECT
                            id,
                            name,
                            short_name,
                            branch_id
                        FROM departments
                        WHERE
                            branch_id = %s
                            AND is_active = TRUE
                            AND id = ANY(%s)
                        ORDER BY name
                    """, (
                        branch_filter,
                        available_department_ids
                    ))

                else:

                    cur.execute("""
                        SELECT
                            id,
                            name,
                            short_name,
                            branch_id
                        FROM departments
                        WHERE 1 = 0
                    """)

                departments = rows_as_dicts(cur)

        # --------------------------------------------------
        # 8. VALIDATE SELECTED DEPARTMENT
        # --------------------------------------------------

        available_selected_department_ids = []

        for department in departments:
            try:
                available_selected_department_ids.append(
                    int(department["id"])
                )
            except (TypeError, ValueError):
                continue

        if department_filter:

            if not branch_filter:
                department_filter = None

            elif department_filter not in available_selected_department_ids:

                department_filter = None

                flash(
                    "Selected department is not available for this branch.",
                    "warning"
                )

        # --------------------------------------------------
        # 9. COMMON SQL CONDITIONS
        # --------------------------------------------------

        common_conditions = [
            "c.deleted_at IS NULL"
        ]

        common_params = []

        # Department permission
        if not is_super_admin:

            if available_department_ids:

                common_conditions.append(
                    "c.department_id = ANY(%s)"
                )

                common_params.append(available_department_ids)

            else:
                common_conditions.append("1 = 0")

        # Branch filter
        if branch_filter:

            common_conditions.append(
                "c.branch_id = %s"
            )

            common_params.append(branch_filter)

        # Department filter
        if department_filter:

            common_conditions.append(
                "c.department_id = %s"
            )

            common_params.append(department_filter)

        # Interview stage
        if stage_filter:

            common_conditions.append(
                "ci.interview_stage = %s"
            )

            common_params.append(stage_filter)

        # Search filter
        if search_query:

            search_value = f"%{search_query}%"

            common_conditions.append("""
                (
                    c.name ILIKE %s
                    OR c.email ILIKE %s
                    OR c.phone ILIKE %s
                    OR c.position ILIKE %s
                    OR b.name ILIKE %s
                    OR d.name ILIKE %s
                    OR ci.interviewer ILIKE %s
                )
            """)

            common_params.extend([
                search_value,
                search_value,
                search_value,
                search_value,
                search_value,
                search_value,
                search_value
            ])

        # From Date
        if from_date_filter:

            common_conditions.append(
                "ci.interview_date >= %s::date"
            )

            common_params.append(from_date_filter)

        # To Date
        if to_date_filter:

            common_conditions.append(
                "ci.interview_date <= %s::date"
            )

            common_params.append(to_date_filter)

        common_where = (
            "WHERE " + " AND ".join(common_conditions)
            if common_conditions
            else ""
        )

        # --------------------------------------------------
        # 10. LOAD INTERVIEW STATISTICS
        # --------------------------------------------------

        stats = {
            "total": 0,
            "upcoming": 0,
            "completed": 0,
            "cancelled": 0
        }

        with conn.cursor() as cur:

            cur.execute(f"""
                SELECT
                    COUNT(*) AS total,

                    COUNT(*) FILTER (
                        WHERE ci.status = 'scheduled'
                    ) AS upcoming,

                    COUNT(*) FILTER (
                        WHERE ci.status = 'completed'
                    ) AS completed,

                    COUNT(*) FILTER (
                        WHERE ci.status = 'cancelled'
                    ) AS cancelled

                FROM candidate_interviews ci

                INNER JOIN candidates c
                    ON c.id = ci.candidate_id

                LEFT JOIN branches b
                    ON b.id = c.branch_id

                LEFT JOIN departments d
                    ON d.id = c.department_id

                {common_where}
            """, tuple(common_params))

            stats_row = cur.fetchone()

            if stats_row:

                if isinstance(stats_row, dict):

                    stats = {
                        "total": stats_row.get("total", 0),
                        "upcoming": stats_row.get("upcoming", 0),
                        "completed": stats_row.get("completed", 0),
                        "cancelled": stats_row.get("cancelled", 0)
                    }

                else:

                    stats = {
                        "total": stats_row[0] or 0,
                        "upcoming": stats_row[1] or 0,
                        "completed": stats_row[2] or 0,
                        "cancelled": stats_row[3] or 0
                    }

        # --------------------------------------------------
        # 11. INTERVIEW STATUS FILTER
        # --------------------------------------------------

        list_conditions = list(common_conditions)
        list_params = list(common_params)

        if status_filter == "scheduled":

            list_conditions.append("""
                ci.status = 'scheduled'
            """)

        elif status_filter in ("completed", "cancelled"):

            list_conditions.append(
                "ci.status = %s"
            )

            list_params.append(status_filter)

        elif status_filter == "overdue":

            list_conditions.append("""
                ci.status = 'scheduled'
                AND (
                    ci.interview_date,
                    COALESCE(ci.interview_time, TIME '00:00')
                ) < (
                    CURRENT_DATE,
                    CURRENT_TIME
                )
            """)

        elif status_filter == "postpone":

            list_conditions.append("""
                COALESCE(ci.postpone, FALSE) = TRUE
            """)

        list_where = (
            "WHERE " + " AND ".join(list_conditions)
            if list_conditions
            else ""
        )

        # --------------------------------------------------
        # 12. COUNT FILTERED INTERVIEW SCHEDULES
        # --------------------------------------------------

        with conn.cursor() as cur:

            cur.execute(f"""
                SELECT COUNT(*) AS total

                FROM candidate_interviews ci

                INNER JOIN candidates c
                    ON c.id = ci.candidate_id

                LEFT JOIN branches b
                    ON b.id = c.branch_id

                LEFT JOIN departments d
                    ON d.id = c.department_id

                {list_where}
            """, tuple(list_params))

            count_row = cur.fetchone()

            if isinstance(count_row, dict):
                total_records = count_row.get("total", 0) or 0
            else:
                total_records = count_row[0] if count_row else 0

        # --------------------------------------------------
        # 12.1 CALCULATE PAGINATION
        # --------------------------------------------------

        total_pages = max(
            1,
            (total_records + PER_PAGE - 1) // PER_PAGE
        )

        # Prevent invalid page numbers
        page = min(page, total_pages)

        offset = (page - 1) * PER_PAGE

        start_record = (
            offset + 1 if total_records > 0 else 0
        )

        end_record = min(
            offset + PER_PAGE,
            total_records
        )

        # --------------------------------------------------
        # 13. LOAD PAGINATED INTERVIEW SCHEDULES
        # --------------------------------------------------

        with conn.cursor() as cur:

            cur.execute(f"""
                SELECT
                    ci.id AS interview_id,
                    ci.candidate_id,
                    ci.interview_stage,
                    ci.interview_date,
                    ci.interview_time,
                    ci.interviewer,
                    ci.meeting_link,
                    ci.created_at,
                    ci.postpone,
                    ci.postpone_reason,

                    c.name AS candidate_name,
                    c.email AS email,
                    c.phone AS phone,
                    c.position AS position,
                    ci.status AS status,
                    c.department_id,
                    c.branch_id,
                
                    b.name AS branch_name,
                    d.name AS department_name

                FROM candidate_interviews ci

                INNER JOIN candidates c
                    ON c.id = ci.candidate_id

                LEFT JOIN branches b
                    ON b.id = c.branch_id

                LEFT JOIN departments d
                    ON d.id = c.department_id

                {list_where}

                ORDER BY
                    -- ci.interview_date ASC,
                    -- ci.interview_time ASC,
                    ci.id DESC

                LIMIT %s
                OFFSET %s

            """, tuple(list_params) + (PER_PAGE, offset))

            interviews = rows_as_dicts(cur)

        # --------------------------------------------------
        # 14. RENDER PAGE
        # --------------------------------------------------

        return render_template(
            "interview_schedules.html",

            # Interview records
            schedules=interviews,
            interviews=interviews,

            # Statistics
            total_interviews=stats.get("total", 0),
            upcoming_interviews=stats.get("upcoming", 0),
            completed_interviews=stats.get("completed", 0),
            cancelled_interviews=stats.get("cancelled", 0),
            stats=stats,

            # Branch / Department
            branches=branches,
            departments=departments,

            # Filters
            selected_stage=stage_filter,
            stage_filter=stage_filter,

            search=search_query,
            search_query=search_query,

            from_date_filter=from_date_filter,
            to_date_filter=to_date_filter,

            status_filter=status_filter,

            branch_filter=branch_filter,
            department_filter=department_filter,

            # Pagination
            page=page,
            per_page=PER_PAGE,
            total_records=total_records,
            total_pages=total_pages,
            start_record=start_record,
            end_record=end_record,
            has_prev=page > 1,
            has_next=page < total_pages,
            prev_page=page - 1,
            next_page=page + 1

        )

    except HTTPException:
        raise

    except Exception as e:

        current_app.logger.exception(
            "Error loading interview schedules"
        )

        flash(
            "Unable to load interview schedules. Please try again.",
            "danger"
        )

        return redirect(
            url_for("candidate.interview_schedules")
        )

    finally:
        conn.close()



@candidate_bp.route(
    "/interview-schedules/<int:interview_id>/postpone",
    methods=["POST"]
)
@login_required
def postpone_interview(interview_id):

    from flask import request, session, flash, redirect, url_for, current_app
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from werkzeug.exceptions import HTTPException

    conn = get_connection()

    # -----------------------------------------
    # HELPER: PRESERVE FILTERS AND PAGINATION
    # -----------------------------------------

    def redirect_to_schedules():

        return redirect(url_for(
            "candidate.interview_schedules",
            stage=request.form.get("stage") or None,
            search=request.form.get("search") or None,
            branch_id=request.form.get("branch_id") or None,
            department_id=request.form.get("department_id") or None,
            from_date=request.form.get("from_date") or None,
            to_date=request.form.get("to_date") or None,
            status=request.form.get("status_filter") or None,
            page=request.form.get("page") or 1
        ))

    try:

        # -----------------------------------------
        # 1. FORM DATA
        # -----------------------------------------

        new_date_raw = (
            request.form.get("new_date") or ""
        ).strip()

        new_time_raw = (
            request.form.get("new_time") or ""
        ).strip()

        new_interviewer = (
            request.form.get("new_interviewer") or ""
        ).strip()

        recipient = (
            request.form.get("email_to") or ""
        ).strip()

        subject = (
            request.form.get("email_subject") or ""
        ).strip()

        body = (
            request.form.get("email_body") or ""
        ).strip()

        reason = (
            request.form.get("postpone_reason") or ""
        ).strip()


        # -----------------------------------------
        # 2. REQUIRED SCHEDULE VALIDATION
        # -----------------------------------------

        if not all([
            new_date_raw,
            new_time_raw,
            new_interviewer,
            reason
        ]):

            flash(
                "Please complete all required postpone fields.",
                "danger"
            )

            return redirect_to_schedules()


        if len(new_interviewer) > 150:

            flash(
                "Interviewer name must not exceed 150 characters.",
                "danger"
            )

            return redirect_to_schedules()


        # -----------------------------------------
        # 3. VALIDATE DATE AND TIME
        # -----------------------------------------

        try:

            new_date = datetime.strptime(
                new_date_raw,
                "%Y-%m-%d"
            ).date()

            new_time = datetime.strptime(
                new_time_raw,
                "%H:%M"
            ).time()

        except ValueError:

            flash(
                "Invalid interview date or time.",
                "danger"
            )

            return redirect_to_schedules()


        yangon_tz = ZoneInfo("Asia/Yangon")

        new_datetime = datetime.combine(
            new_date,
            new_time
        ).replace(tzinfo=yangon_tz)


        if new_datetime <= datetime.now(yangon_tz):

            flash(
                "New interview date and time must be in the future.",
                "danger"
            )

            return redirect_to_schedules()


        # -----------------------------------------
        # 4. USER INFORMATION
        # -----------------------------------------

        user_role = session.get("role")

        user_id = session.get("user_id")

        session_department_id = session.get("department_id")

        is_super_admin = user_role == "super_admin"


        with conn.cursor() as cur:

            # -------------------------------------
            # 5. CHECK ACCESS AND LOCK INTERVIEW
            # -------------------------------------

            cur.execute("""
                SELECT
                    ci.id AS interview_id,
                    ci.candidate_id,
                    ci.interview_stage,
                    ci.interview_date,
                    ci.interview_time,
                    ci.interviewer,
                    ci.status,
                    ci.postpone,

                    c.name AS candidate_name,
                    c.email AS candidate_email,
                    c.department_id

                FROM candidate_interviews ci

                INNER JOIN candidates c
                    ON c.id = ci.candidate_id

                WHERE
                    ci.id = %s
                    AND c.deleted_at IS NULL

                FOR UPDATE OF ci
            """, (interview_id,))


            rows = rows_as_dicts(cur)


            if not rows:

                conn.rollback()

                flash(
                    "Interview schedule not found.",
                    "danger"
                )

                return redirect_to_schedules()


            interview = rows[0]


            # -------------------------------------
            # 6. PREVENT POSTPONING COMPLETED/CANCELLED
            # -------------------------------------

            current_status = (
                interview.get("status") or ""
            ).strip().lower()


            if current_status != "scheduled":

                conn.rollback()

                flash(
                    "This interview is no longer scheduled. "
                    "Postponement is not allowed.",
                    "warning"
                )

                return redirect_to_schedules()


            # -------------------------------------
            # 7. DEPARTMENT PERMISSION
            # -------------------------------------

            if not is_super_admin:

                available_departments = get_available_candidate_departments(
                    user_role,
                    session_department_id,
                    user_id
                )


                available_department_ids = []


                for department in available_departments:

                    if isinstance(department, dict):

                        department_id = (
                            department.get("id")
                            or department.get("department_id")
                        )

                    elif isinstance(department, (tuple, list)):

                        department_id = department[0]

                    else:

                        department_id = department


                    try:

                        available_department_ids.append(
                            int(department_id)
                        )

                    except (TypeError, ValueError):

                        continue


                try:

                    candidate_department_id = int(
                        interview["department_id"]
                    )

                except (TypeError, ValueError):

                    candidate_department_id = None


                if candidate_department_id not in available_department_ids:

                    conn.rollback()

                    flash(
                        "You do not have permission to postpone this interview.",
                        "danger"
                    )

                    return redirect_to_schedules()


            # -------------------------------------
            # 8. CHECK CANDIDATE EMAIL
            # -------------------------------------

            candidate_email = (
                interview.get("candidate_email") or ""
            ).strip()


            has_candidate_email = bool(candidate_email)


            # -------------------------------------
            # 9. SEND EMAIL ONLY IF EMAIL EXISTS
            # -------------------------------------

            if has_candidate_email:

                # Email fields are required only
                # when candidate has an email address.

                if not all([
                    recipient,
                    subject,
                    body
                ]):

                    conn.rollback()

                    flash(
                        "Please complete all email notification fields.",
                        "danger"
                    )

                    return redirect_to_schedules()


                # Send notification email
                _send_candidate_decision_email(
                    recipient,
                    subject,
                    body
                )


            # If candidate has no email:
            # Skip email sending completely.
            # Continue with schedule update.


            # -------------------------------------
            # 10. UPDATE INTERVIEW SCHEDULE
            # -------------------------------------

            cur.execute("""
                UPDATE candidate_interviews

                SET
                    interview_date = %s,
                    interview_time = %s,
                    interviewer = %s,

                    postpone = TRUE,
                    postpone_reason = %s,

                    reminder_sent_at = NULL,
                    overdue_reminder_sent_at = NULL,

                    updated_at = CURRENT_TIMESTAMP

                WHERE
                    id = %s
                    AND status = 'scheduled'

            """, (
                new_date,
                new_time,
                new_interviewer,
                reason,
                interview_id
            ))


            if cur.rowcount != 1:

                raise Exception(
                    "Interview is no longer scheduled or update failed."
                )


        # -----------------------------------------
        # 11. COMMIT DATABASE
        # -----------------------------------------

        conn.commit()


        # -----------------------------------------
        # 12. SUCCESS MESSAGE
        # -----------------------------------------

        if has_candidate_email:

            flash(
                "Postpone email sent successfully and interview schedule updated.",
                "success"
            )

        else:

            flash(
                "Interview schedule updated successfully. "
                "No email was sent because the candidate has no email address. "
                "Please contact the candidate manually.",
                "success"
            )


    except HTTPException:

        conn.rollback()

        raise


    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Failed to postpone interview ID %s",
            interview_id
        )

        flash(
            "Unable to postpone interview. Email or database update failed.",
            "danger"
        )


    finally:

        conn.close()


    # -----------------------------------------
    # 13. PRESERVE FILTERS AND PAGINATION
    # -----------------------------------------

    return redirect_to_schedules()



@candidate_bp.route(
    "/interview-schedules/<int:interview_id>/status",
    methods=["POST"]
)
@login_required
def update_interview_status(interview_id):

    from flask import request, session, flash, redirect, url_for
    from werkzeug.exceptions import HTTPException
    from datetime import datetime
    from zoneinfo import ZoneInfo

    conn = get_connection()

    try:
        # -----------------------------------------
        # 1. GET NEW STATUS
        # -----------------------------------------

        new_status = (
            request.form.get("status") or ""
        ).strip().lower()

        # Only allow Scheduled -> Completed.
        allowed_statuses = {
            "completed"
        }

        if new_status not in allowed_statuses:

            flash(
                "Invalid interview status. Only Completed is allowed.",
                "danger"
            )

            return redirect(url_for(
                "candidate.interview_schedules",
                stage=request.form.get("stage") or None,
                search=request.form.get("search") or None,
                branch_id=request.form.get("branch_id") or None,
                department_id=request.form.get("department_id") or None,
                from_date=request.form.get("from_date") or None,
                to_date=request.form.get("to_date") or None,
                status=request.form.get("status_filter") or None,
                page=request.form.get("page") or 1
            ))

        # -----------------------------------------
        # 2. USER INFORMATION
        # -----------------------------------------

        user_role = session.get("role")
        user_id = session.get("user_id")
        session_department_id = session.get("department_id")

        is_super_admin = user_role == "super_admin"

        # Myanmar timezone
        myanmar_tz = ZoneInfo("Asia/Yangon")

        with conn.cursor() as cur:

            # -------------------------------------
            # 3. GET INTERVIEW AND LOCK ROW
            # -------------------------------------

            cur.execute("""
                SELECT
                    ci.id,
                    ci.candidate_id,
                    ci.status,
                    c.department_id,
                    ci.interview_date,
                    ci.interview_time

                FROM candidate_interviews ci

                INNER JOIN candidates c
                    ON c.id = ci.candidate_id

                WHERE
                    ci.id = %s
                    AND c.deleted_at IS NULL

                FOR UPDATE OF ci
            """, (interview_id,))

            interview = cur.fetchone()

            if not interview:

                conn.rollback()

                flash(
                    "Interview schedule not found.",
                    "danger"
                )

                return redirect(url_for(
                    "candidate.interview_schedules",
                    stage=request.form.get("stage") or None,
                    search=request.form.get("search") or None,
                    branch_id=request.form.get("branch_id") or None,
                    department_id=request.form.get("department_id") or None,
                    from_date=request.form.get("from_date") or None,
                    to_date=request.form.get("to_date") or None,
                    status=request.form.get("status_filter") or None,
                    page=request.form.get("page") or 1
                ))

            # -------------------------------------
            # 4. READ INTERVIEW DATA
            # -------------------------------------

            if isinstance(interview, dict):

                current_status = interview["status"]
                candidate_department_id = interview["department_id"]
                interview_date = interview["interview_date"]
                interview_time = interview["interview_time"]

            else:

                current_status = interview[2]
                candidate_department_id = interview[3]
                interview_date = interview[4]
                interview_time = interview[5]

            current_status = (
                current_status or ""
            ).strip().lower()

            # -------------------------------------
            # 5. CHECK DEPARTMENT PERMISSION
            # -------------------------------------

            if not is_super_admin:

                available_departments = get_available_candidate_departments(
                    user_role,
                    session_department_id,
                    user_id
                )

                available_department_ids = []

                for department in available_departments:

                    if isinstance(department, dict):

                        department_id = (
                            department.get("id")
                            or department.get("department_id")
                        )

                    elif isinstance(department, (tuple, list)):

                        department_id = department[0]

                    else:

                        department_id = department

                    try:
                        available_department_ids.append(
                            int(department_id)
                        )
                    except (TypeError, ValueError):
                        continue

                try:
                    candidate_department_id = int(
                        candidate_department_id
                    )
                except (TypeError, ValueError):
                    candidate_department_id = None

                if candidate_department_id not in available_department_ids:

                    conn.rollback()

                    flash(
                        "You do not have permission to update this interview.",
                        "danger"
                    )

                    return redirect(url_for(
                        "candidate.interview_schedules",
                        stage=request.form.get("stage") or None,
                        search=request.form.get("search") or None,
                        branch_id=request.form.get("branch_id") or None,
                        department_id=request.form.get("department_id") or None,
                        from_date=request.form.get("from_date") or None,
                        to_date=request.form.get("to_date") or None,
                        status=request.form.get("status_filter") or None,
                        page=request.form.get("page") or 1
                    ))

            # -------------------------------------
            # 6. PREVENT SECOND STATUS CHANGE
            # -------------------------------------

            if current_status != "scheduled":

                conn.rollback()

                flash(
                    "This interview status has already been changed. Further status changes are not allowed.",
                    "warning"
                )

                return redirect(url_for(
                    "candidate.interview_schedules",
                    stage=request.form.get("stage") or None,
                    search=request.form.get("search") or None,
                    branch_id=request.form.get("branch_id") or None,
                    department_id=request.form.get("department_id") or None,
                    from_date=request.form.get("from_date") or None,
                    to_date=request.form.get("to_date") or None,
                    status=request.form.get("status_filter") or None,
                    page=request.form.get("page") or 1
                ))

            # -------------------------------------
            # 7. CHECK INTERVIEW DATE AND TIME
            # -------------------------------------

            if not interview_date:

                conn.rollback()

                flash(
                    "Interview date is missing. Please check the interview schedule.",
                    "warning"
                )

                return redirect(url_for(
                    "candidate.interview_schedules",
                    stage=request.form.get("stage") or None,
                    search=request.form.get("search") or None,
                    branch_id=request.form.get("branch_id") or None,
                    department_id=request.form.get("department_id") or None,
                    from_date=request.form.get("from_date") or None,
                    to_date=request.form.get("to_date") or None,
                    status=request.form.get("status_filter") or None,
                    page=request.form.get("page") or 1
                ))

            # If interview_time is NULL, treat it as 00:00.
            scheduled_time = (
                interview_time
                if interview_time is not None
                else datetime.min.time()
            )

            interview_datetime = datetime.combine(
                interview_date,
                scheduled_time
            ).replace(tzinfo=myanmar_tz)

            current_datetime = datetime.now(myanmar_tz)

            if current_datetime < interview_datetime:

                conn.rollback()

                flash(
                    "You cannot mark this interview as completed before the scheduled interview date and time.",
                    "warning"
                )

                return redirect(url_for(
                    "candidate.interview_schedules",
                    stage=request.form.get("stage") or None,
                    search=request.form.get("search") or None,
                    branch_id=request.form.get("branch_id") or None,
                    department_id=request.form.get("department_id") or None,
                    from_date=request.form.get("from_date") or None,
                    to_date=request.form.get("to_date") or None,
                    status=request.form.get("status_filter") or None,
                    page=request.form.get("page") or 1
                ))

            # -------------------------------------
            # 8. UPDATE STATUS ONCE
            # -------------------------------------

            cur.execute("""
                UPDATE candidate_interviews
                SET
                    status = %s,
                    updated_at = CURRENT_TIMESTAMP

                WHERE
                    id = %s
                    AND status = 'scheduled'
            """, (
                new_status,
                interview_id
            ))

            if cur.rowcount != 1:

                conn.rollback()

                flash(
                    "Interview status could not be updated. Please refresh the page.",
                    "warning"
                )

                return redirect(url_for(
                    "candidate.interview_schedules",
                    stage=request.form.get("stage") or None,
                    search=request.form.get("search") or None,
                    branch_id=request.form.get("branch_id") or None,
                    department_id=request.form.get("department_id") or None,
                    from_date=request.form.get("from_date") or None,
                    to_date=request.form.get("to_date") or None,
                    status=request.form.get("status_filter") or None,
                    page=request.form.get("page") or 1
                ))

        # -----------------------------------------
        # 9. COMMIT
        # -----------------------------------------

        conn.commit()

        flash(
            "Interview status updated successfully.",
            "success"
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Error updating interview status for interview ID %s",
            interview_id
        )

        flash(
            "Unable to update interview status.",
            "danger"
        )

    finally:
        conn.close()

    # -----------------------------------------
    # 10. PRESERVE FILTERS AND PAGINATION
    # -----------------------------------------

    return redirect(url_for(
        "candidate.interview_schedules",
        stage=request.form.get("stage") or None,
        search=request.form.get("search") or None,
        branch_id=request.form.get("branch_id") or None,
        department_id=request.form.get("department_id") or None,
        from_date=request.form.get("from_date") or None,
        to_date=request.form.get("to_date") or None,
        status=request.form.get("status_filter") or None,
        page=request.form.get("page") or 1
    ))

# --------------------------------------------------
# REJECT CANDIDATE
# URL: /candidates/<id>/reject (POST)
# --------------------------------------------------
@candidate_bp.route(
    "/candidates/<int:candidate_id>/reject",
    methods=["POST"],
)
@login_required
def reject_candidate(candidate_id):

    active_tab = (
        request.form.get("tab") or "candidates"
    ).strip()

    if active_tab not in PIPELINE_TABS:
        abort(400)

    config = PIPELINE_TABS[active_tab]
    reject_status = config.get("reject_status")

    if not reject_status:
        abort(400)

    recipient = (request.form.get("email_to") or "").strip()
    subject = (request.form.get("email_subject") or "").strip()
    body = (request.form.get("email_body") or "").strip()
    remarks = (request.form.get("remarks") or "").strip()

    if not remarks:
        flash(
            "Please enter a rejection reason. Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    if len(remarks) > 1000:
        flash(
            "Reason cannot exceed 1000 characters. Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            candidate = candidate_is_accessible(
                cur,
                candidate_id,
                lock=True,
            )

            if candidate["status"] not in config["statuses"]:
                conn.rollback()
                flash(
                    "Candidate could not be rejected from this stage.",
                    "error",
                )
                return _candidate_list_redirect(active_tab)

            # Check whether the candidate has an email address.
            candidate_email = (
                candidate.get("email") or ""
            ).strip()

            has_email = bool(candidate_email)

            # Email fields are required only when candidate has an email.
            if has_email and not recipient:
                recipient = candidate_email

            if has_email and (
                not recipient or not subject or not body
            ):
                conn.rollback()
                flash(
                    "Email recipient, subject and message are required. "
                    "Candidate status was not changed.",
                    "error",
                )
                return _candidate_list_redirect(active_tab)

            allowed, error_message = (
                _check_interview_decision_allowed(
                    cur,
                    candidate_id,
                    active_tab,
                )
            )

            if not allowed:
                conn.rollback()
                flash(error_message, "error")
                return _candidate_list_redirect(active_tab)

            # Send email only when the candidate has an email address.
            if has_email:
                try:
                    _send_candidate_decision_email(
                        recipient,
                        subject,
                        body,
                    )

                except Exception:
                    conn.rollback()

                    current_app.logger.exception(
                        "Candidate rejection email failed. "
                        "Candidate status was not updated."
                    )

                    flash(
                        "Rejection email could not be sent. "
                        "Candidate status and history were not changed. "
                        "Please check SMTP settings and try again.",
                        "error",
                    )
                    return _candidate_list_redirect(active_tab)

            # Update candidate status.
            cur.execute(
                """
                UPDATE candidates
                SET status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (reject_status, candidate_id),
            )

            # Save reason in database only.
            record_status_history(
                cur,
                candidate_id,
                candidate["status"],
                reject_status,
                "reject",
                remarks=remarks,
            )

        conn.commit()

        if has_email:
            flash(
                "Rejection email sent and candidate status changed to "
                + reject_status.replace("_", " ").title()
                + ".",
                "success",
            )
        else:
            flash(
                "Candidate status changed to "
                + reject_status.replace("_", " ").title()
                + ". Please notify the candidate manually.",
                "success",
            )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to reject candidate."
        )

        flash(
            "Could not complete candidate rejection. "
            "Please check the server log.",
            "error",
        )

    finally:
        conn.close()

    return _candidate_list_redirect(active_tab)

# --------------------------------------------------
# SKIP CANDIDATE
# URL: /candidates/<id>/skip (POST)
# --------------------------------------------------



@candidate_bp.route(
    "/candidates/<int:candidate_id>/skip",
    methods=["POST"],
)
@login_required
def skip_candidate(candidate_id):

    active_tab = (
        request.form.get("tab") or ""
    ).strip()

    if active_tab not in PIPELINE_TABS:
        abort(400)

    config = PIPELINE_TABS[active_tab]
    skip_status = config.get("skip_status")

    if not skip_status:
        abort(400)

    recipient = (request.form.get("email_to") or "").strip()
    subject = (request.form.get("email_subject") or "").strip()
    body = (request.form.get("email_body") or "").strip()
    remarks = (request.form.get("remarks") or "").strip()

    # --------------------------------------------------
    # OPTIONAL EMAIL ATTACHMENT
    # --------------------------------------------------

    attachment_file = request.files.get("email_attachment")

    attachment_data = None
    attachment_filename = None
    attachment_content_type = None
    attachment_size = 0

    allowed_extensions = {
        "pdf",
        "doc",
        "docx",
        "jpeg",
        "jpg",
        "png",
    }

    MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024

    # --------------------------------------------------
    # VALIDATE SKIP REASON
    # --------------------------------------------------

    if not remarks:
        flash(
            "Please enter a skip reason. Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    if len(remarks) > 1000:
        flash(
            "Reason cannot exceed 1000 characters. Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    # --------------------------------------------------
    # SECOND INTERVIEW SCHEDULE
    # --------------------------------------------------

    interview_date = None
    interview_time = None
    interviewer_name = None

    if active_tab == "interview_request":

        raw_interview_date = (
            request.form.get("interview_date") or ""
        ).strip()

        raw_interview_time = (
            request.form.get("interview_time") or ""
        ).strip()

        interviewer_name = (
            request.form.get("interviewer") or ""
        ).strip()

        if (
            not raw_interview_date
            or not raw_interview_time
            or not interviewer_name
        ):
            flash(
                "Second Interview date, time and interviewer "
                "are required. Candidate status was not changed.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        if len(interviewer_name) > 150:
            flash(
                "Interviewer name cannot exceed 150 characters.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        try:
            interview_date = datetime.strptime(
                raw_interview_date,
                "%Y-%m-%d",
            ).date()

            interview_time = datetime.strptime(
                raw_interview_time,
                "%H:%M",
            ).time()

        except ValueError:
            flash(
                "Invalid interview date or time.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

        today = datetime.now(TIMEZONE).date()

        if interview_date < today:
            flash(
                "Interview date cannot be in the past.",
                "error",
            )
            return _candidate_list_redirect(active_tab)

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # --------------------------------------------------
            # LOAD AND LOCK CANDIDATE
            # --------------------------------------------------

            candidate = candidate_is_accessible(
                cur,
                candidate_id,
                lock=True,
            )

            if candidate["status"] not in config["statuses"]:
                conn.rollback()

                flash(
                    "Candidate could not be skipped from this stage.",
                    "error",
                )

                return _candidate_list_redirect(active_tab)

            current_status = (
                candidate.get("status") or ""
            ).strip().lower()

            # --------------------------------------------------
            # VALIDATE EMPLOYEE CODE WHEN MOVING TO JOINED
            # --------------------------------------------------

            employee_code, employee_code_error = (
                validate_joined_employee_code(
                    cur,
                    candidate_id,
                    skip_status,
                )
            )

            if employee_code_error:
                conn.rollback()

                flash(
                    employee_code_error
                    + " Candidate status was not changed.",
                    "error",
                )

                return _candidate_list_redirect(active_tab)

            # --------------------------------------------------
            # ATTACHMENT ALLOWED ONLY:
            # FIRST INTERVIEW -> OFFER
            # --------------------------------------------------

            is_first_interview_to_offer = (
                active_tab == "first_interview"
                and current_status == "first_interview"
                and skip_status == "offer"
            )

            if attachment_file and attachment_file.filename:

                # Reject attachments from every other Skip action.
                if not is_first_interview_to_offer:
                    conn.rollback()

                    flash(
                        "Attachment is only allowed when skipping "
                        "from First Interview to Offer. "
                        "Candidate status was not changed.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                attachment_filename = os.path.basename(
                    attachment_file.filename.strip()
                )

                if "." not in attachment_filename:
                    conn.rollback()

                    flash(
                        "Invalid attachment file. "
                        "Candidate status was not changed.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                extension = (
                    attachment_filename.rsplit(".", 1)[-1].lower()
                )

                if extension not in allowed_extensions:
                    conn.rollback()

                    flash(
                        "Attachment only supports PDF, DOC, DOCX, "
                        "JPEG, JPG and PNG.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                if len(attachment_filename) > 255:
                    conn.rollback()

                    flash(
                        "Attachment filename cannot exceed 255 characters.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                # Read maximum 10 MB + 1 byte to detect oversized files.
                attachment_data = attachment_file.stream.read(
                    MAX_ATTACHMENT_SIZE + 1
                )

                attachment_size = len(attachment_data)

                if attachment_size == 0:
                    conn.rollback()

                    flash(
                        "The selected attachment is empty.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                if attachment_size > MAX_ATTACHMENT_SIZE:
                    conn.rollback()

                    flash(
                        "Attachment cannot exceed 10 MB.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

                attachment_content_type = (
                    attachment_file.content_type
                    or "application/octet-stream"
                )

            # --------------------------------------------------
            # CHECK CANDIDATE EMAIL
            # --------------------------------------------------

            candidate_email = (
                candidate.get("email") or ""
            ).strip()

            has_email = bool(candidate_email)

            if has_email and not recipient:
                recipient = candidate_email

            if has_email and (
                not recipient or not subject or not body
            ):
                conn.rollback()

                flash(
                    "Email recipient, subject and message are required. "
                    "Candidate status was not changed.",
                    "error",
                )

                return _candidate_list_redirect(active_tab)

            # --------------------------------------------------
            # CHECK INTERVIEW TIME FOR SECOND INTERVIEW
            # --------------------------------------------------

            if active_tab == "second_interview":

                allowed, error_message = (
                    _check_interview_decision_allowed(
                        cur,
                        candidate_id,
                        active_tab,
                    )
                )

                if not allowed:
                    conn.rollback()
                    flash(error_message, "error")
                    return _candidate_list_redirect(active_tab)

            # --------------------------------------------------
            # SAVE SECOND INTERVIEW SCHEDULE
            # --------------------------------------------------

            if active_tab == "interview_request":

                cur.execute(
                    """
                    INSERT INTO public.candidate_interviews (
                        candidate_id,
                        interview_stage,
                        interview_date,
                        interview_time,
                        interviewer,
                        status,
                        created_by,
                        created_at,
                        updated_at,
                        reminder_sent_at
                    )
                    VALUES (
                        %s,
                        'second_interview',
                        %s,
                        %s,
                        %s,
                        'scheduled',
                        %s,
                        CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP,
                        NULL
                    )
                    ON CONFLICT (
                        candidate_id,
                        interview_stage
                    )
                    DO UPDATE SET
                        interview_date = EXCLUDED.interview_date,
                        interview_time = EXCLUDED.interview_time,
                        interviewer = EXCLUDED.interviewer,
                        status = 'scheduled',
                        reminder_sent_at = NULL,
                        overdue_reminder_sent_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        candidate_id,
                        interview_date,
                        interview_time,
                        interviewer_name,
                        session.get("user_id"),
                    ),
                )

            # --------------------------------------------------
            # UPDATE CANDIDATE STATUS
            # --------------------------------------------------

            cur.execute(
                """
                UPDATE public.candidates
                SET status = %s,
                    employee_code = CASE
                        WHEN %s = 'joined' THEN %s
                        ELSE employee_code
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (
                    skip_status,
                    skip_status,
                    employee_code,
                    candidate_id,
                ),
            )

            # --------------------------------------------------
            # SAVE STATUS HISTORY AND GET HISTORY ID
            # --------------------------------------------------

            history_id = record_status_history(
                cur,
                candidate_id,
                current_status,
                skip_status,
                "skip",
                remarks=remarks,
            )

            if not history_id:
                raise Exception(
                    "Could not create candidate status history."
                )

            # --------------------------------------------------
            # SAVE ATTACHMENT IN candidate_status_history
            # --------------------------------------------------

            if attachment_data is not None:

                cur.execute(
                    """
                    UPDATE public.candidate_status_history
                    SET attachment_file_name = %s,
                        attachment_content_type = %s,
                        attachment_file_size = %s,
                        attachment_file_data = %s
                    WHERE id = %s
                      AND candidate_id = %s
                    """,
                    (
                        attachment_filename,
                        attachment_content_type,
                        attachment_size,
                        attachment_data,
                        history_id,
                        candidate_id,
                    ),
                )

            # --------------------------------------------------
            # SEND EMAIL WITH OPTIONAL ATTACHMENT
            # --------------------------------------------------

            if has_email:

                try:
                    email_attachment = None

                    if attachment_data is not None:
                        email_attachment = (
                            attachment_filename,
                            attachment_content_type,
                            attachment_data,
                        )

                    _send_candidate_decision_email(
                        recipient,
                        subject,
                        body,
                        attachment=email_attachment,
                    )

                except Exception:

                    conn.rollback()

                    current_app.logger.exception(
                        "Candidate skip email failed. "
                        "Candidate status was not updated."
                    )

                    flash(
                        "Skip email could not be sent. Candidate status "
                        "and history were not changed. Please check "
                        "SMTP settings and try again.",
                        "error",
                    )

                    return _candidate_list_redirect(active_tab)

        # --------------------------------------------------
        # COMMIT
        # --------------------------------------------------

        conn.commit()

        if has_email:

            if attachment_data is not None:
                message = "Skip email sent with attachment"
            else:
                message = "Skip email sent"

        else:

            if attachment_data is not None:
                message = (
                    "Candidate skipped. Attachment saved in status history. "
                    "Please notify the candidate manually"
                )
            else:
                message = (
                    "Candidate skipped. Please notify the candidate manually"
                )

        if active_tab == "interview_request":

            flash(
                message
                + ", Second Interview schedule saved and candidate moved to "
                + skip_status.replace("_", " ").title()
                + ".",
                "success",
            )

        else:

            flash(
                message
                + " and candidate moved to "
                + skip_status.replace("_", " ").title()
                + ".",
                "success",
            )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Failed to skip candidate stage."
        )

        flash(
            "Could not complete candidate skip. "
            "Please check the server log.",
            "error",
        )

    finally:
        conn.close()

    return _candidate_list_redirect(active_tab)

def validate_joined_employee_code(
    cur,
    candidate_id,
    target_status,
):
    """
    Employee Code is mandatory only when target status is joined.
    """

    if target_status != "joined":
        return None, None

    employee_code = (
        request.form.get("employee_code") or ""
    ).strip()

    if not employee_code:
        return None, "Employee Code is required."

    if len(employee_code) > 50:
        return None, "Employee Code cannot exceed 50 characters."

    cur.execute(
        """
        SELECT id
        FROM public.candidates
        WHERE employee_code = %s
          AND id <> %s
        LIMIT 1
        """,
        (
            employee_code,
            candidate_id,
        ),
    )

    existing = cur.fetchone()

    if existing:
        return None, (
            f"Employee Code '{employee_code}' is already assigned "
            "to another candidate."
        )

    return employee_code, None

# --------------------------------------------------
# CANCEL CANDIDATE FROM A PIPELINE STAGE
# URL: /candidates/<id>/cancel (POST)
# --------------------------------------------------

@candidate_bp.route(
    "/candidates/<int:candidate_id>/cancel",
    methods=["POST"],
)
@login_required
def cancel_candidate(candidate_id):

    active_tab = (
        request.form.get("tab") or "candidates"
    ).strip()

    if active_tab not in PIPELINE_TABS:
        abort(400)

    config = PIPELINE_TABS[active_tab]
    cancel_status = config["cancel_status"]

    if not cancel_status:
        abort(400)

    # Required cancellation reason.
    remarks = (
        request.form.get("remarks") or ""
    ).strip()

    if not remarks:
        flash(
            "Please enter a cancellation reason. "
            "Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    if len(remarks) > 1000:
        flash(
            "Reason cannot exceed 1000 characters. "
            "Candidate status was not changed.",
            "error",
        )
        return _candidate_list_redirect(active_tab)

    schedule_stage_map = {
        "first_interview": "first_interview",
        "second_interview": "second_interview",
    }

    schedule_stage = schedule_stage_map.get(active_tab)

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            candidate = candidate_is_accessible(
                cur,
                candidate_id,
                lock=True,
            )

            if candidate["status"] not in config["statuses"]:
                conn.rollback()
                flash(
                    "Candidate could not be cancelled from this stage.",
                    "error",
                )
                return _candidate_list_redirect(active_tab)

            old_status = candidate["status"]

            # Update candidate status.
            cur.execute(
                """
                UPDATE public.candidates
                SET
                    status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (
                    cancel_status,
                    candidate_id,
                ),
            )

            # Automatically cancel matching interview schedule.
            schedule_cancelled = 0

            current_app.logger.info(
                "[CANCEL DEBUG] candidate_id=%s, active_tab=%s, schedule_stage=%s",
                candidate_id,
                active_tab,
                schedule_stage,
            )

            if schedule_stage:

                cur.execute(
                    """
                    UPDATE public.candidate_interviews
                    SET
                        status = 'cancelled',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE
                        candidate_id = %s
                        AND interview_stage = %s
                        AND status = 'scheduled'
                    """,
                    (
                        candidate_id,
                        schedule_stage,
                    ),
                )

                schedule_cancelled = cur.rowcount

                current_app.logger.info(
                    "[CANCEL DEBUG] Updated schedule rows: %s",
                    schedule_cancelled,
                )

                cur.execute(
                    """
                    SELECT
                        id,
                        candidate_id,
                        interview_stage,
                        status
                    FROM public.candidate_interviews
                    WHERE
                        candidate_id = %s
                        AND interview_stage = %s
                    """,
                    (
                        candidate_id,
                        schedule_stage,
                    ),
                )

                schedule_record = cur.fetchone()

                current_app.logger.info(
                    "[CANCEL DEBUG] Schedule after update: %s",
                    schedule_record,
                )

            # Save cancellation reason in status history.
            record_status_history(
                cur,
                candidate_id,
                old_status,
                cancel_status,
                "cancel",
                remarks=remarks,
            )

        conn.commit()

        if schedule_stage and schedule_cancelled > 0:
            flash(
                "Candidate cancelled successfully. "
                "The related interview schedule was also cancelled.",
                "success",
            )

        elif schedule_stage:
            flash(
                "Candidate cancelled successfully. "
                "No scheduled interview record was found to cancel.",
                "success",
            )

        else:
            flash(
                "Candidate status changed to "
                + cancel_status.replace("_", " ").title()
                + ".",
                "success",
            )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to cancel candidate ID %s",
            candidate_id,
        )

        flash(
            "Could not cancel candidate. Please check the server log.",
            "error",
        )

    finally:
        conn.close()

    return _candidate_list_redirect(active_tab)


# --------------------------------------------------
# MARK CANDIDATE AS RESIGNED
# URL: /candidates/<id>/resign (POST)
# --------------------------------------------------
@candidate_bp.route(
    "/candidates/<int:candidate_id>/resign",
    methods=["POST"],
)
@login_required
def resign_candidate(candidate_id):
    import os

    active_tab = (request.form.get("tab") or "joined").strip()

    if active_tab != "joined":
        abort(400)

    # --------------------------------------------------
    # 1. Validate required reason
    # --------------------------------------------------
    remarks = (
        request.form.get("remarks") or ""
    ).strip()

    if not remarks:
        flash(
            "Please enter a reason before marking this candidate as resign.",
            "error",
        )
        return _candidate_list_redirect("joined")

    if len(remarks) > 1000:
        flash(
            "Reason cannot exceed 1000 characters.",
            "error",
        )
        return _candidate_list_redirect("joined")

    # --------------------------------------------------
    # 2. Validate optional attachment
    # --------------------------------------------------
    attachment = request.files.get("resign_attachment")

    attachment_data = None
    attachment_filename = None
    attachment_content_type = None
    attachment_size = None

    if attachment and attachment.filename:
        attachment_filename = os.path.basename(
            attachment.filename.strip()
        )

        allowed_extensions = {
            "pdf",
            "doc",
            "docx",
            "jpeg",
            "jpg",
            "png",
        }

        extension = (
            attachment_filename.rsplit(".", 1)[-1].lower()
            if "." in attachment_filename
            else ""
        )

        if extension not in allowed_extensions:
            flash(
                "Attachment only supports PDF, DOC, DOCX, JPEG, JPG and PNG.",
                "error",
            )
            return _candidate_list_redirect("joined")

        if len(attachment_filename) > 255:
            flash(
                "Attachment filename cannot exceed 255 characters.",
                "error",
            )
            return _candidate_list_redirect("joined")

        attachment_data = attachment.read(10 * 1024 * 1024 + 1)

        if not attachment_data:
            flash(
                "The selected attachment is empty.",
                "error",
            )
            return _candidate_list_redirect("joined")

        if len(attachment_data) > 10 * 1024 * 1024:
            flash(
                "Attachment cannot exceed 10 MB.",
                "error",
            )
            return _candidate_list_redirect("joined")

        attachment_size = len(attachment_data)

        attachment_content_type = (
            attachment.mimetype or "application/octet-stream"
        )[:150]

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # --------------------------------------------------
            # 3. Check candidate access and current status
            # --------------------------------------------------
            candidate = candidate_is_accessible(
                cur,
                candidate_id,
                lock=True,
            )

            if candidate["status"] != "joined":
                conn.rollback()
                flash(
                    "Only joined candidates can be marked as resign.",
                    "error",
                )
                return _candidate_list_redirect("joined")

            # --------------------------------------------------
            # 4. Update candidate status
            # --------------------------------------------------
            cur.execute(
                """
                UPDATE candidates
                SET status = 'resign',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (candidate_id,),
            )

            # --------------------------------------------------
            # 5. Record status history
            # --------------------------------------------------
            history_id = record_status_history(
                cur,
                candidate_id,
                "joined",
                "resign",
                "resign",
                remarks=remarks,
            )

            # --------------------------------------------------
            # 6. Save attachment in history record
            # --------------------------------------------------
            if attachment_data:

                if not history_id:
                    raise Exception(
                        "Could not retrieve resignation history ID."
                    )

                cur.execute(
                    """
                    UPDATE public.candidate_status_history
                    SET
                        attachment_file_name = %s,
                        attachment_content_type = %s,
                        attachment_file_size = %s,
                        attachment_file_data = %s
                    WHERE id = %s
                    """,
                    (
                        attachment_filename,
                        attachment_content_type,
                        attachment_size,
                        attachment_data,
                        history_id,
                    ),
                )

        conn.commit()

        flash(
            "Candidate status changed to Resign.",
            "success",
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to mark candidate as resign"
        )

        flash(
            "Could not mark candidate as resign. "
            "Please check the server log.",
            "error",
        )

    finally:
        conn.close()

    return _candidate_list_redirect("resign")

def parse_candidate_attachments(value):
    if not value:
        return []

    try:
        paths = json.loads(value)

        if isinstance(paths, list):
            return [
                path for path in paths
                if isinstance(path, str) and path.strip()
            ]

        if isinstance(paths, str) and paths.strip():
            return [paths]

    except (TypeError, ValueError):
        # Support old records containing a single plain file path
        return [value] if isinstance(value, str) and value.strip() else []

    return []

# --------------------------------------------------
# EDIT CANDIDATE
# URL: /candidates/<id>/edit (GET / POST)
# --------------------------------------------------


@candidate_bp.route(
    "/candidates/<int:candidate_id>/edit",
    methods=["GET", "POST"],
)
@login_required
def edit_candidate(candidate_id):

    role = current_role()
    department_id = current_department_id()
    user_id = session.get("user_id")

    available_departments = get_available_candidate_departments(
        role,
        department_id,
        user_id,
    )

    allowed_department_ids = [
        int(department["id"])
        for department in available_departments
    ]

    conn = get_connection()
    uploaded_paths = []
    old_paths_to_remove = []
    committed = False

    try:
        with conn.cursor() as cur:

            # ------------------------------------------
            # Check candidate edit permission
            # ------------------------------------------
            if role == "department_head":

                cur.execute(
                    """
                    SELECT c.id
                    FROM public.candidates c
                    WHERE c.id = %s
                    AND c.deleted_at IS NULL

                    -- Department Head cannot edit API candidates
                    AND COALESCE(c.channel, '') <> 'Candidate Survey'

                    AND EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions udp
                        WHERE udp.user_id = %s
                            AND udp.branch_id = c.branch_id
                            AND udp.department_id = c.department_id
                            AND udp.can_edit = TRUE
                    )
                    """ + (
                        " FOR UPDATE OF c"
                        if request.method == "POST"
                        else ""
                    ),
                    (candidate_id, user_id),
                )
                edit_permission = cur.fetchone()

                if edit_permission is None:

                    cur.execute(
                        """
                        SELECT
                            c.id,
                            c.name,
                            c.phone,
                            c.email,
                            c.position,
                            c.address,
                            c.nrc,
                            c.department_id,
                            c.branch_id,
                            c.cv_file_path,
                            c.other_attachment_path,
                            c.status,
                            c.created_at,
                            c.updated_at,
                            d.name AS department_name,
                            b.name AS branch_name
                        FROM public.candidates c
                        LEFT JOIN public.departments d
                            ON d.id = c.department_id
                        LEFT JOIN public.branches b
                            ON b.id = c.branch_id
                        WHERE c.id = %s
                        """,
                        (candidate_id,),
                    )

                    denied_candidate = row_as_dict(cur)

                    if denied_candidate is None:
                        abort(404)

                    conn.rollback()

                    return render_template(
                        "edit_candidate.html",
                        candidate=denied_candidate,
                        departments=[],
                        branches=[],
                        positions=[],
                        permission_denied=True,
                    )

            else:

                candidate_is_accessible(
                    cur,
                    candidate_id,
                    lock=(request.method == "POST"),
                    permission="can_edit",
                )

            # ------------------------------------------
            # GET: Display edit form
            # ------------------------------------------
            if request.method == "GET":

                cur.execute(
                    """
                    SELECT
                        c.id,
                        c.name,
                        c.phone,
                        c.email,
                        c.position,
                        c.position_id,
                        c.address,
                        c.nrc,
                        c.department_id,
                        c.branch_id,
                        c.cv_file_path,
                        c.other_attachment_path,
                        c.profile_image_path,
                        c.status,
                        c.created_at,
                        c.updated_at,
                        c.father_name,
                        c.date_of_birth,
                        c.marital_status,
                        c.religion,
                        c.ethnicity,
                        c.height_weight,
                        c.expected_salary,
                        c.work_experience,
                        c.other_trainings,
                        c.education,
                        c.channel,
                        c.additional_data,
                        d.name AS department_name,
                        b.name AS branch_name
                    FROM public.candidates c
                    LEFT JOIN public.departments d
                        ON d.id = c.department_id
                    LEFT JOIN public.branches b
                        ON b.id = c.branch_id
                    WHERE c.id = %s
                        AND c.deleted_at IS NULL
                    """,
                    (candidate_id,),
                )

                candidate = row_as_dict(cur)

                if candidate is None:
                    abort(404)

                current_attachments = parse_candidate_attachments(
                    candidate.get("other_attachment_path")
                )

                # --------------------------------------
                # Load departments by branch
                # --------------------------------------
                if role == "department_head":

                    cur.execute(
                        """
                        SELECT DISTINCT
                            d.id,
                            d.name,
                            d.short_name,
                            d.branch_id
                        FROM public.departments d
                        JOIN public.user_department_permissions udp
                            ON udp.department_id = d.id
                           AND udp.branch_id = d.branch_id
                        WHERE udp.user_id = %s
                          AND udp.can_edit = TRUE
                          AND d.is_active = TRUE
                        ORDER BY d.name
                        """,
                        (user_id,),
                    )

                else:

                    cur.execute(
                        """
                        SELECT
                            d.id,
                            d.name,
                            d.short_name,
                            d.branch_id
                        FROM public.departments d
                        WHERE d.is_active = TRUE
                        ORDER BY d.name
                        """
                    )

                departments = rows_as_dicts(cur)

                # --------------------------------------
                # Load available branches
                # --------------------------------------
                if role == "department_head":

                    cur.execute(
                        """
                        SELECT DISTINCT
                            b.id,
                            b.name
                        FROM public.branches b
                        JOIN public.user_department_permissions udp
                            ON udp.branch_id = b.id
                        WHERE udp.user_id = %s
                          AND udp.can_edit = TRUE
                          AND b.is_active = TRUE
                        ORDER BY b.name
                        """,
                        (user_id,),
                    )

                else:

                    cur.execute(
                        """
                        SELECT id, name
                        FROM public.branches
                        WHERE is_active = TRUE
                        ORDER BY name
                        """
                    )

                branches = rows_as_dicts(cur)

                # --------------------------------------
                # Load active positions
                # --------------------------------------
                cur.execute(
                    """
                    SELECT
                        p.id,
                        p.department_id,
                        p.position_name
                    FROM public.positions p
                    WHERE p.is_active = TRUE
                    AND p.deleted_at IS NULL
                    ORDER BY p.position_name
                    """
                )

                positions = rows_as_dicts(cur)

                return render_template(
                    "edit_candidate.html",
                    candidate=candidate,
                    departments=departments,
                    branches=branches,
                    positions=positions,
                    permission_denied=False,
                    current_attachments=current_attachments,
                )

            # ------------------------------------------
            # POST: Read submitted form
            # ------------------------------------------
            name = (
                request.form.get("name") or ""
            ).strip()

            phone = (
                request.form.get("phone") or ""
            ).strip()

            email = (
                request.form.get("email") or ""
            ).strip() or None

            position_id_raw = (
                request.form.get("position_id") or ""
            ).strip()

            address = (
                request.form.get("address") or ""
            ).strip() or None

            nrc = (
                request.form.get("nrc") or ""
            ).strip() or None

            department_raw = (
                request.form.get("department_id") or ""
            ).strip()

            branch_raw = (
                request.form.get("branch_id") or ""
            ).strip()

            father_name = (
                request.form.get("father_name") or ""
            ).strip() or None

            date_of_birth_raw = (
                request.form.get("date_of_birth") or ""
            ).strip() or None

            marital_status = (
                request.form.get("marital_status") or ""
            ).strip() or None

            religion = (
                request.form.get("religion") or ""
            ).strip() or None

            ethnicity = (
                request.form.get("ethnicity") or ""
            ).strip() or None

            height_weight = (
                request.form.get("height_weight") or ""
            ).strip() or None

            expected_salary = (
                request.form.get("expected_salary") or ""
            ).strip() or None

            work_experience = (
                request.form.get("work_experience") or ""
            ).strip() or None

            other_trainings = (
                request.form.get("other_trainings") or ""
            ).strip() or None

            education = (
                request.form.get("education") or ""
            ).strip() or None

            channel = (
                request.form.get("channel") or ""
            ).strip()

            additional_data = (
                request.form.get("additional_data") or ""
            ).strip() or None

            cv_file = request.files.get("cv_file")
            profile_image = request.files.get("profile_image")
            attachment_files = [
                file
                for file in request.files.getlist("other_attachment")
                if file and file.filename
            ]

            # ------------------------------------------
            # Validate submitted data
            # ------------------------------------------
            errors = []

            if not name or len(name) > 150:
                errors.append(
                    "Full name is required and must be "
                    "150 characters or fewer."
                )

            if not validate_phone(phone):
                errors.append(
                    "Enter a valid phone number containing "
                    "7-15 digits."
                )

            if email and not validate_email(email):
                errors.append(
                    "Enter a valid email address."
                )

            if father_name and len(father_name) > 150:
                errors.append(
                    "Father's name must be 150 characters or fewer."
                )

            if marital_status and len(marital_status) > 30:
                errors.append(
                    "Marital status must be 30 characters or fewer."
                )

            if religion and len(religion) > 100:
                errors.append(
                    "Religion must be 100 characters or fewer."
                )

            if ethnicity and len(ethnicity) > 100:
                errors.append(
                    "Ethnicity must be 100 characters or fewer."
                )

            if height_weight and len(height_weight) > 100:
                errors.append(
                    "Height/Weight must be 100 characters or fewer."
                )

            if expected_salary and len(expected_salary) > 100:
                errors.append(
                    "Expected salary must be 100 characters or fewer."
                )

            if education and len(education) > 255:
                errors.append(
                    "Education must be 255 characters or fewer."
                )

            if not channel:
                errors.append("Channel is required.")

            elif len(channel) > 100:
                errors.append(
                    "Channel must be 100 characters or fewer."
                )

            if nrc and len(nrc) > 50:
                errors.append(
                    "NRC must be 50 characters or fewer."
                )

            if address and len(address) > 5000:
                errors.append(
                    "Address must be 5,000 characters or fewer."
                )

            if work_experience and len(work_experience) > 10000:
                errors.append(
                    "Work experience must be 10,000 characters or fewer."
                )

            if other_trainings and len(other_trainings) > 10000:
                errors.append(
                    "Other trainings must be 10,000 characters or fewer."
                )

            if additional_data and len(additional_data) > 10000:
                errors.append(
                    "Additional information must be 10,000 characters or fewer."
                )

            # Date of birth parsing
            date_of_birth = None
            if date_of_birth_raw:
                try:
                    from datetime import datetime as _dt
                    date_of_birth = _dt.strptime(
                        date_of_birth_raw, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    errors.append(
                        "Date of birth must be in a valid date format."
                    )

            allowed_attachment_extensions = {
                "pdf", "doc", "docx", "jpg", "jpeg", "png"
            }

            for attachment_file in attachment_files:

                filename = attachment_file.filename

                if (
                    "." not in filename
                    or filename.rsplit(".", 1)[-1].lower()
                    not in allowed_attachment_extensions
                ):
                    errors.append(
                        "Other attachments only support PDF, DOC, DOCX, "
                        "JPG, JPEG and PNG."
                    )
                    break

                attachment_file.stream.seek(0, 2)
                file_size = attachment_file.stream.tell()
                attachment_file.stream.seek(0)

                if file_size > 10 * 1024 * 1024:
                    errors.append(
                        "Each other attachment must not exceed 10 MB."
                    )
                    break

            # Profile image validation
            if profile_image and profile_image.filename:
                allowed_image_extensions = {
                    "jpg", "jpeg", "png", "webp"
                }
                img_filename = profile_image.filename
                if (
                    "." not in img_filename
                    or img_filename.rsplit(".", 1)[-1].lower()
                    not in allowed_image_extensions
                ):
                    errors.append(
                        "Profile image only supports JPG, JPEG, PNG, WEBP."
                    )
                else:
                    profile_image.stream.seek(0, 2)
                    img_size = profile_image.stream.tell()
                    profile_image.stream.seek(0)
                    if img_size > 10 * 1024 * 1024:
                        errors.append(
                            "Profile image must not exceed 10 MB."
                        )

            # ------------------------------------------
            # Validate position
            # ------------------------------------------

            position_id = None
            position_name = None

            if not position_id_raw.isdigit() or int(position_id_raw) <= 0:

                errors.append("Please select a valid position.")

            else:

                position_id = int(position_id_raw)

                cur.execute(
                    """
                    SELECT
                        p.position_name,
                        p.department_id
                    FROM public.positions p
                    WHERE p.id = %s
                    AND p.is_active = TRUE
                    AND p.deleted_at IS NULL
                    """,
                    (position_id,),
                )

                position_row = cur.fetchone()

                if position_row is None:

                    errors.append(
                        "Selected position is not valid or inactive."
                    )

                else:

                    position_name = position_row[0]
                    position_department_id = position_row[1]

                    if (
                        department_raw.isdigit()
                        and position_department_id is not None
                        and int(position_department_id) != int(department_raw)
                    ):

                        errors.append(
                            "The selected position does not belong "
                            "to the selected department."
                        )

            # ------------------------------------------
            # Validate department
            # ------------------------------------------
            if (
                not department_raw.isdigit()
                or int(department_raw or "0") <= 0
            ):
                errors.append(
                    "Please select a valid department."
                )

            elif (
                role == "department_head"
                and int(department_raw) not in allowed_department_ids
            ):
                errors.append(
                    "You can only assign candidates "
                    "to your assigned departments."
                )

            # ------------------------------------------
            # Validate branch
            # ------------------------------------------
            if (
                not branch_raw.isdigit()
                or int(branch_raw or "0") <= 0
            ):
                errors.append(
                    "Please select a valid branch."
                )

            # ------------------------------------------
            # Validate branch + department relationship
            # ------------------------------------------
            if branch_raw.isdigit() and department_raw.isdigit():

                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.departments d
                        WHERE d.id = %s
                          AND d.branch_id = %s
                          AND d.is_active = TRUE
                    )
                    """,
                    (
                        int(department_raw),
                        int(branch_raw),
                    ),
                )

                branch_department_exists = cur.fetchone()[0]

                if not branch_department_exists:
                    errors.append(
                        "The selected department does not belong "
                        "to the selected branch."
                    )

                elif role == "department_head":

                    cur.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM public.user_department_permissions udp
                            WHERE udp.user_id = %s
                              AND udp.branch_id = %s
                              AND udp.department_id = %s
                              AND udp.can_edit = TRUE
                        )
                        """,
                        (
                            user_id,
                            int(branch_raw),
                            int(department_raw),
                        ),
                    )

                    if not cur.fetchone()[0]:
                        errors.append(
                            "You can only select branches and departments "
                            "assigned to you with edit permission."
                        )

            if errors:

                conn.rollback()

                for message in errors:
                    flash(message, "error")

                return redirect(
                    url_for(
                        "candidate.edit_candidate",
                        candidate_id=candidate_id,
                    )
                )

            # ------------------------------------------
            # Read existing file paths
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    cv_file_path,
                    other_attachment_path,
                    profile_image_path
                FROM public.candidates
                WHERE id = %s
                """,
                (candidate_id,),
            )

            existing_files = cur.fetchone()

            if existing_files is None:
                abort(404)

            old_cv_path, old_attachment_path, old_profile_image_path = existing_files

            old_attachment_paths = parse_candidate_attachments(
                old_attachment_path
            )

            new_cv_path = old_cv_path
            new_attachment_paths = old_attachment_paths.copy()
            new_profile_image_path = old_profile_image_path

            # ------------------------------------------
            # Replace CV
            # ------------------------------------------
            if cv_file and cv_file.filename:

                new_cv_path = save_upload(
                    cv_file,
                    "cv",
                )

                uploaded_paths.append(new_cv_path)

                if old_cv_path:
                    old_paths_to_remove.append(old_cv_path)

            # ------------------------------------------
            # Replace profile image
            # ------------------------------------------
            if profile_image and profile_image.filename:

                new_profile_image_path = save_upload(
                    profile_image,
                    "profile",
                )

                uploaded_paths.append(new_profile_image_path)

                if old_profile_image_path:
                    old_paths_to_remove.append(old_profile_image_path)

            # ------------------------------------------
            # Replace multiple attachments
            # ------------------------------------------
            if attachment_files:

                new_attachment_paths = []

                for attachment_file in attachment_files:

                    attachment_path = save_upload(
                        attachment_file,
                        "attachment",
                    )

                    new_attachment_paths.append(attachment_path)
                    uploaded_paths.append(attachment_path)

                old_paths_to_remove.extend(old_attachment_paths)

            # ------------------------------------------
            # Verify active department and branch
            # ------------------------------------------
            cur.execute(
                """
                SELECT id
                FROM public.departments
                WHERE id = %s
                  AND branch_id = %s
                  AND is_active = TRUE
                """,
                (
                    int(department_raw),
                    int(branch_raw),
                ),
            )

            if cur.fetchone() is None:
                raise ValueError(
                    "Selected department does not belong to "
                    "the selected branch or is inactive."
                )

            cur.execute(
                """
                SELECT id
                FROM public.branches
                WHERE id = %s
                  AND is_active = TRUE
                """,
                (int(branch_raw),),
            )

            if cur.fetchone() is None:
                raise ValueError(
                    "Selected branch does not exist or is inactive."
                )

            # ------------------------------------------
            # Read current values BEFORE update
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    name,
                    phone,
                    email,
                    position,
                    position_id,
                    address,
                    nrc,
                    department_id,
                    branch_id,
                    cv_file_path,
                    other_attachment_path,
                    profile_image_path,
                    father_name,
                    date_of_birth,
                    marital_status,
                    religion,
                    ethnicity,
                    height_weight,
                    expected_salary,
                    work_experience,
                    other_trainings,
                    education,
                    channel,
                    additional_data,
                    status
                FROM public.candidates
                WHERE id = %s
                """,
                (candidate_id,),
            )

            old_values = cur.fetchone()

            if old_values is None:
                abort(404)

            (
                old_name,
                old_phone,
                old_email,
                old_position,
                old_position_id,
                old_address,
                old_nrc,
                old_department_id,
                old_branch_id,
                old_cv_file_path,
                old_other_attachment_path,
                old_profile_image_path_value,
                old_father_name,
                old_date_of_birth,
                old_marital_status,
                old_religion,
                old_ethnicity,
                old_height_weight,
                old_expected_salary,
                old_work_experience,
                old_other_trainings,
                old_education,
                old_channel,
                old_additional_data,
                old_status
            ) = old_values

            # ------------------------------------------
            # Update candidate
            # ------------------------------------------

            new_department_id = int(department_raw)
            new_branch_id = int(branch_raw)

            cur.execute(
                """
                UPDATE public.candidates
                SET
                    name = %s,
                    phone = %s,
                    email = %s,
                    position = %s,
                    position_id = %s,
                    address = %s,
                    nrc = %s,
                    department_id = %s,
                    branch_id = %s,
                    cv_file_path = %s,
                    other_attachment_path = %s,
                    profile_image_path = %s,
                    father_name = %s,
                    date_of_birth = %s,
                    marital_status = %s,
                    religion = %s,
                    ethnicity = %s,
                    height_weight = %s,
                    expected_salary = %s,
                    work_experience = %s,
                    other_trainings = %s,
                    education = %s,
                    channel = %s,
                    additional_data = %s,
                    updated_by = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                AND deleted_at IS NULL
                """,
                (
                    name,
                    phone,
                    email,
                    position_name,
                    position_id,
                    address,
                    nrc,
                    new_department_id,
                    new_branch_id,
                    new_cv_path,
                    json.dumps(new_attachment_paths) if new_attachment_paths else None,
                    new_profile_image_path,
                    father_name,
                    date_of_birth,
                    marital_status,
                    religion,
                    ethnicity,
                    height_weight,
                    expected_salary,
                    work_experience,
                    other_trainings,
                    education,
                    channel,
                    additional_data,
                    user_id,
                    candidate_id,
                ),
            )

            # ------------------------------------------
            # Draft -> Applied after successful edit
            # ------------------------------------------
            if old_status == "draft":

                cur.execute(
                    """
                    UPDATE public.candidates
                    SET
                        status = 'applied',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                      AND status = 'draft'
                      AND deleted_at IS NULL
                    """,
                    (candidate_id,),
                )

                if cur.rowcount == 1:

                    cur.execute(
                        """
                        INSERT INTO public.candidate_status_history (
                            candidate_id,
                            from_status,
                            to_status,
                            action,
                            performed_by_user_id,
                            performed_by_name,
                            performed_role,
                            remarks
                        )
                        VALUES (
                            %s,
                            'draft',
                            'applied',
                            'status_change',
                            %s,
                            %s,
                            %s,
                            %s
                        )
                        """,
                        (
                            candidate_id,
                            user_id,
                            session.get("user_name") or "System User",
                            role,
                            "Draft candidate completed through edit form."
                        ),
                    )

            # ------------------------------------------
            # Build changed fields
            # ------------------------------------------
            changed_fields = {}
            # Include Draft -> Applied in edit history
            if old_status == "draft":
                changed_fields["status"] = {
                    "old": "draft",
                    "new": "applied"
                }

            def _cmp(key, old_val, new_val):
                if (old_val or "") != (new_val or ""):
                    changed_fields[key] = {
                        "old": old_val,
                        "new": new_val,
                    }

            _cmp("name", old_name, name)
            _cmp("phone", old_phone, phone)
            _cmp("email", old_email, email)
            _cmp("position", old_position, position_name)
            _cmp("position_id", old_position_id, position_id)
            _cmp("address", old_address, address)
            _cmp("nrc", old_nrc, nrc)
            _cmp("father_name", old_father_name, father_name)
            _cmp("marital_status", old_marital_status, marital_status)
            _cmp("religion", old_religion, religion)
            _cmp("ethnicity", old_ethnicity, ethnicity)
            _cmp("height_weight", old_height_weight, height_weight)
            _cmp("expected_salary", old_expected_salary, expected_salary)
            _cmp("work_experience", old_work_experience, work_experience)
            _cmp("other_trainings", old_other_trainings, other_trainings)
            _cmp("education", old_education, education)
            _cmp("channel", old_channel, channel)
            _cmp("additional_data", old_additional_data, additional_data)

            old_dob_str = (
                old_date_of_birth.strftime("%Y-%m-%d")
                if old_date_of_birth else ""
            )
            new_dob_str = (
                date_of_birth.strftime("%Y-%m-%d")
                if date_of_birth else ""
            )
            if old_dob_str != new_dob_str:
                changed_fields["date_of_birth"] = {
                    "old": old_dob_str or None,
                    "new": new_dob_str or None,
                }

            if old_department_id != new_department_id:
                changed_fields["department_id"] = {
                    "old": old_department_id,
                    "new": new_department_id,
                }

            if old_branch_id != new_branch_id:
                changed_fields["branch_id"] = {
                    "old": old_branch_id,
                    "new": new_branch_id,
                }

            if (
                cv_file
                and cv_file.filename
                and new_cv_path != old_cv_file_path
            ):
                changed_fields["cv_file"] = {
                    "old": "replaced",
                    "new": "uploaded",
                }

            if (
                profile_image
                and profile_image.filename
                and new_profile_image_path != old_profile_image_path_value
            ):
                changed_fields["profile_image"] = {
                    "old": "replaced",
                    "new": "uploaded",
                }

            if attachment_files:
                changed_fields["other_attachment"] = {
                    "old": "replaced",
                    "new": "uploaded",
                }

            # ------------------------------------------
            # Record edit history
            # ------------------------------------------
            record_edit_history(
                cur,
                candidate_id,
                changed_fields,
            )

        # ------------------------------------------
        # Commit
        # ------------------------------------------
        conn.commit()
        committed = True

        # Remove old files after successful commit
        for old_path in old_paths_to_remove:
            try:
                remove_uploaded_file(old_path)
            except OSError:
                current_app.logger.exception(
                    "Failed to remove replaced candidate file"
                )

        flash(
            "Candidate details updated successfully.",
            "success",
        )

        return redirect(
            url_for("candidate.view_candidates")
        )

    except HTTPException:
        conn.rollback()
        raise

    except ValueError as exc:
        conn.rollback()

        flash(str(exc), "error")

        return redirect(
            url_for(
                "candidate.edit_candidate",
                candidate_id=candidate_id,
            )
        )

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to edit candidate"
        )

        flash(
            "Could not update candidate. "
            "Please check the database and server log.",
            "error",
        )

        return redirect(
            url_for(
                "candidate.edit_candidate",
                candidate_id=candidate_id,
            )
        )

    finally:
        conn.close()

        if not committed:
            for relative_path in uploaded_paths:
                try:
                    remove_uploaded_file(relative_path)
                except OSError:
                    current_app.logger.exception(
                        "Failed to clean up replaced candidate file"
                    )

@candidate_bp.route("/<int:candidate_id>/delete-permission", methods=["GET"])
@login_required
def check_delete_permission(candidate_id):

    from flask import jsonify, session

    role = current_role()

    # Super Admin can delete all accessible candidates
    if role == "super_admin":
        return jsonify({"can_delete": True})

    if role != "department_head":
        return jsonify({"can_delete": False})

    conn = get_connection()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM public.candidates c
                    JOIN public.user_department_permissions udp
                      ON udp.branch_id = c.branch_id
                     AND udp.department_id = c.department_id
                    WHERE c.id = %s
                      AND c.deleted_at IS NULL
                      AND udp.user_id = %s
                      AND udp.can_delete = TRUE
                )
                """,
                (candidate_id, session.get("user_id")),
            )

            can_delete = cur.fetchone()[0]

        return jsonify({"can_delete": bool(can_delete)})

    finally:
        conn.close()

# --------------------------------------------------
# DELETE CANDIDATE
# URL: /candidates/<id>/delete (POST)
# --------------------------------------------------


@candidate_bp.route(
    "/candidates/<int:candidate_id>/delete",
    methods=["POST"],
)
@login_required
def delete_candidate(candidate_id):
    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # Check delete permission for Department Head
            if current_role() == "department_head":
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.candidates c
                        JOIN public.user_department_permissions udp
                            ON udp.branch_id = c.branch_id
                           AND udp.department_id = c.department_id
                        WHERE c.id = %s
                          AND udp.user_id = %s
                          AND udp.can_delete = TRUE
                          AND c.deleted_at IS NULL
                    )
                    """,
                    (candidate_id, session.get("user_id")),
                )

                can_delete = cur.fetchone()[0]

                if not can_delete:
                    conn.rollback()
                    return redirect(
                        url_for(
                            "candidate.view_candidates",
                            permission_denied=1,
                        )
                    )

            else:
                candidate_is_accessible(
                    cur,
                    candidate_id,
                    lock=True,
                    permission="can_delete",
                )

            # Check candidate exists and is not already deleted.
            cur.execute(
                """
                SELECT id
                FROM public.candidates
                WHERE id = %s
                  AND deleted_at IS NULL
                FOR UPDATE
                """,
                (candidate_id,),
            )

            row = cur.fetchone()

            if row is None:
                abort(404)

            # Soft delete candidate and record who deleted it.
            # Keep CV, attachments and all related history.
            cur.execute(
                """
                UPDATE public.candidates
                SET
                    deleted_at = CURRENT_TIMESTAMP,
                    deleted_by = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                  AND deleted_at IS NULL
                """,
                (
                    session.get("user_id"),
                    candidate_id,
                ),
            )

        conn.commit()

        flash(
            "Candidate deleted successfully.",
            "success",
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Failed to soft delete candidate"
        )

        flash(
            "Could not delete candidate.",
            "error",
        )

    finally:
        conn.close()

    return redirect(url_for("candidate.view_candidates"))

# --------------------------------------------------
# VIEW CANDIDATES PAGE
# URL: /candidates/view
# Super Admin: All candidates including API candidates
# Department Head: Assigned manual candidates only
# --------------------------------------------------
@candidate_bp.route("/candidates/view", methods=["GET"])
@login_required
def view_candidates():
    conn = None

    try:
        role = (
            session.get("role") or current_role() or ""
        ).strip().lower()

        user_id = session.get("user_id")

        conn = get_connection()

        with conn.cursor() as cur:

            sql = """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.address,
                    c.nrc,
                    c.position,
                    c.channel,
                    c.department_id,
                    c.branch_id,
                    c.cv_file_path,
                    c.other_attachment_path,
                    c.status,
                    c.created_at,
                    c.updated_at,

                    d.name AS department_name,
                    b.name AS branch_name,

                    CASE
                        WHEN %s = 'super_admin' THEN TRUE
                        ELSE COALESCE(udp.can_view, FALSE)
                    END AS can_view,

                    CASE
                        WHEN %s = 'super_admin' THEN TRUE
                        ELSE COALESCE(udp.can_edit, FALSE)
                    END AS can_edit,

                    CASE
                        WHEN %s = 'super_admin' THEN TRUE
                        ELSE COALESCE(udp.can_delete, FALSE)
                    END AS can_delete

                FROM public.candidates c

                -- LEFT JOIN allows API candidates
                -- without department_id to appear.
                LEFT JOIN public.departments d
                    ON d.id = c.department_id

                LEFT JOIN public.branches b
                    ON b.id = c.branch_id

                LEFT JOIN LATERAL (
                    SELECT
                        BOOL_OR(p.can_view) AS can_view,
                        BOOL_OR(p.can_edit) AS can_edit,
                        BOOL_OR(p.can_delete) AS can_delete

                    FROM public.user_department_permissions p

                    WHERE p.user_id = %s
                      AND p.branch_id = c.branch_id
                      AND p.department_id = c.department_id

                ) udp ON TRUE

                WHERE
                    c.deleted_at IS NULL

                    AND (
                        -- Super Admin can see all candidates,
                        -- including API candidates.
                        %s = 'super_admin'

                        OR (

                            -- Department Head cannot see API
                            -- candidates from Candidate Survey.
                            COALESCE(c.channel, '') <> 'Candidate Survey'

                            AND EXISTS (
                                SELECT 1
                                FROM public.user_departments ud
                                WHERE ud.user_id = %s
                                  AND ud.department_id = c.department_id
                            )
                        )
                    )

                ORDER BY
                    c.created_at DESC NULLS LAST,
                    c.id DESC
            """

            cur.execute(
                sql,
                (
                    role,
                    role,
                    role,
                    user_id,
                    role,
                    user_id
                )
            )

            candidates = rows_as_dicts(cur)

        return render_template(
            "view_candidate.html",
            candidates=candidates,
        )

    except Exception:
        current_app.logger.exception(
            "View candidate page loading failed"
        )

        flash(
            "Unable to load candidate records. Please try again.",
            "error"
        )

        return redirect(url_for("main.dashboard"))

    finally:
        if conn:
            conn.close()


# --------------------------------------------------
# VIEW CANDIDATE DETAILS
# URL: /candidates/<id>
# View Only: can_view permission
# Super Admin: Full Access
# --------------------------------------------------

@candidate_bp.route(
    "/candidates/<int:candidate_id>",
    methods=["GET"],
)
@login_required
def view_candidate(candidate_id):
    conn = get_connection()

    try:
        with conn.cursor() as cur:

            # ------------------------------------------
            # CHECK CANDIDATE VIEW PERMISSION
            # SUPER ADMIN = FULL ACCESS
            # ------------------------------------------
            candidate_is_accessible(
                cur,
                candidate_id,
                permission="can_view",
            )

            # ------------------------------------------
            # FETCH CANDIDATE DETAILS
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.address,
                    c.nrc,
                    c.position,
                    c.position_id,
                    c.department_id,
                    c.branch_id,
                    c.cv_file_path,
                    c.other_attachment_path,
                    c.profile_image_path,
                    c.status,
                    c.created_at,
                    c.updated_at,

                    -- Extended profile fields
                    c.father_name,
                    c.date_of_birth,
                    c.marital_status,
                    c.religion,
                    c.ethnicity,
                    c.height_weight,
                    c.expected_salary,
                    c.work_experience,
                    c.other_trainings,
                    c.education,
                    c.channel,
                    c.additional_data,

                    -- Joined Date
                    (
                        SELECT h.created_at
                        FROM public.candidate_status_history h
                        WHERE h.candidate_id = c.id
                        AND h.to_status = 'joined'
                        ORDER BY h.created_at ASC
                        LIMIT 1
                    ) AS joined_date,

                    -- Resigned Date
                    (
                        SELECT h.created_at
                        FROM public.candidate_status_history h
                        WHERE h.candidate_id = c.id
                        AND h.to_status IN ('resigned', 'resign')
                        ORDER BY h.created_at DESC
                        LIMIT 1
                    ) AS resigned_date,

                    d.name AS department_name,
                    b.name AS branch_name

                FROM public.candidates c

                LEFT JOIN public.departments d
                    ON d.id = c.department_id

                LEFT JOIN public.branches b
                    ON b.id = c.branch_id

                WHERE c.id = %s
                """,
                (candidate_id,),
            )

            candidate = row_as_dict(cur)

            if candidate is None:
                abort(404)

            candidate["attachment_paths"] = parse_candidate_attachments(
                candidate.get("other_attachment_path")
            )

            # ------------------------------------------
            # FETCH INTERVIEW SCHEDULES
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    interview_stage,
                    interview_date,
                    interview_time,
                    (
                        interview_date + interview_time
                        < (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Yangon')
                        AND status <> 'cancelled'
                    ) AS interview_passed
                FROM public.candidate_interviews
                WHERE candidate_id = %s
                """,
                (candidate_id,),
            )

            interviews = cur.fetchall()

            candidate["first_interview_date"] = None
            candidate["first_interview_time"] = None
            candidate["first_interview_passed"] = False

            candidate["second_interview_date"] = None
            candidate["second_interview_time"] = None
            candidate["second_interview_passed"] = False

            for row in interviews:
                stage = row[0]

                if stage == "first_interview":
                    candidate["first_interview_date"] = row[1]
                    candidate["first_interview_time"] = row[2]
                    candidate["first_interview_passed"] = row[3]

                elif stage == "second_interview":
                    candidate["second_interview_date"] = row[1]
                    candidate["second_interview_time"] = row[2]
                    candidate["second_interview_passed"] = row[3]

            # ------------------------------------------
            # RETURN PAGE INFORMATION
            # ------------------------------------------
            return_to = request.args.get(
                "return_to",
                "candidates"
            )

            return_tab = request.args.get(
                "tab",
                "candidates"
            )

            return_global_search = request.args.get(
                "global_search",
                ""
            )

            return_stage_search = request.args.get(
                "stage_search",
                ""
            )

            return_status = request.args.get(
                "status",
                ""
            )

        # ----------------------------------------------
        # RENDER CANDIDATE DETAILS PAGE
        # ----------------------------------------------
        return render_template(
            "candidate_details.html",
            candidate=candidate,
            return_to=return_to,
            return_tab=return_tab,
            return_global_search=return_global_search,
            return_stage_search=return_stage_search,
            return_status=return_status,
        )

    finally:
        conn.close()

# --------------------------------------------------
# CANDIDATE STATUS HISTORY
# URL: /candidates/<id>/history
# --------------------------------------------------
EDIT_HISTORY_PER_PAGE = 5

# Human-readable field labels for edit history diff.
EDIT_FIELD_LABELS = {
    "name": "Full Name",
    "phone": "Phone Number",
    "email": "Email Address",
    "address": "Address",
    "nrc": "NRC Number",
    "branch_id": "Branch",
    "department_id": "Department",
    "cv_file": "CV / Resume",
    "other_attachment": "Other Attachment",
}

@candidate_bp.route(
    "/candidates/<int:candidate_id>/history",
    methods=["GET"],
)
@login_required
def candidate_history(candidate_id):
    conn = get_connection()

    # ------------------------------------------
    # RETURN PAGE INFORMATION
    # ------------------------------------------
    return_to = request.args.get("return_to", "candidates")
    return_tab = request.args.get("tab", "candidates")
    return_global_search = request.args.get("global_search", "")
    return_stage_search = request.args.get("stage_search", "")
    return_status = request.args.get("status", "")

    try:
        with conn.cursor() as cur:

            # ------------------------------------------
            # CANDIDATE INFORMATION
            # CHECK EXISTENCE FIRST
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    c.phone,
                    c.email,
                    c.status,
                    c.branch_id,
                    c.department_id,
                    d.name AS department_name
                FROM public.candidates c
                LEFT JOIN public.departments d
                    ON d.id = c.department_id
                WHERE c.id = %s
                """,
                (candidate_id,),
            )

            candidate = row_as_dict(cur)

            # Candidate does not exist → real 404
            if candidate is None:
                abort(404)

            # ------------------------------------------
            # CHECK CANDIDATE VIEW PERMISSION
            # ------------------------------------------
            permission_denied = False

            if current_role() == "department_head":

                user_id = session.get("user_id")

                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.user_department_permissions udp
                        WHERE udp.user_id = %s
                          AND udp.branch_id = %s
                          AND udp.department_id = %s
                          AND udp.can_view = TRUE
                    )
                    """,
                    (
                        user_id,
                        candidate["branch_id"],
                        candidate["department_id"],
                    ),
                )

                permission_allowed = cur.fetchone()[0]

                if not permission_allowed:
                    permission_denied = True

            # ------------------------------------------
            # PERMISSION DENIED → ABORT (No modal)
            # ------------------------------------------
            if permission_denied:
                abort(403)

            
            # ------------------------------------------
            # STATUS HISTORY + ATTACHMENT INFORMATION
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    h.id,
                    h.from_status,
                    h.to_status,
                    h.action,
                    h.performed_by_name,
                    h.performed_role,
                    h.remarks,
                    h.created_at,
                    h.attachment_file_name,
                    h.attachment_content_type,
                    h.attachment_file_size
                FROM public.candidate_status_history h
                WHERE h.candidate_id = %s
                ORDER BY h.created_at DESC, h.id DESC
                """,
                (candidate_id,),
            )

            status_history = rows_as_dicts(cur)


                        # ------------------------------------------
            # EXAM RESULTS — LINK BY INTERVIEW ID
            # Show latest submitted result per interview
            # ------------------------------------------
            cur.execute(
                """
                SELECT DISTINCT ON (ea.interview_id)
                    ea.interview_id,
                    ci.interview_stage,
                    ea.total_questions,
                    ea.correct_answers,
                    ea.score,
                    ea.submitted_at
                FROM public.exam_assignments ea
                INNER JOIN public.candidate_interviews ci
                    ON ci.id = ea.interview_id
                WHERE ea.candidate_id = %s
                  AND ea.status = 'submitted'
                ORDER BY
                    ea.interview_id,
                    ea.submitted_at DESC NULLS LAST,
                    ea.id DESC
                """,
                (candidate_id,),
            )

            exam_rows = rows_as_dicts(cur)

            # ------------------------------------------
            # MAP EXAM RESULT BY INTERVIEW STAGE
            # ------------------------------------------
            exam_result_map = {}

            def normalize_exam_stage(value):
                value = str(value or "").strip().lower()
                value = value.replace(" ", "_").replace("-", "_")

                if "first" in value:
                    return "first_interview"

                if "second" in value:
                    return "second_interview"

                return None

            for exam in exam_rows:
                stage = normalize_exam_stage(
                    exam.get("interview_stage")
                )

                if stage:
                    exam_result_map[stage] = exam

            # Attach exam result to matching status event
            for event in status_history:
                stage = normalize_exam_stage(
                    event.get("to_status")
                )

                event["exam_result"] = (
                    exam_result_map.get(stage)
                    if stage else None
                )

                        # ------------------------------------------
            # EQ RECORDS — CANDIDATE EQ ATTEMPTS
            # ------------------------------------------
            cur.execute(
                """
                SELECT
                    a.id AS attempt_id,
                    a.eq_test_id,
                    s.test_title,
                    a.interview_stage,
                    a.status,
                    a.question_count,
                    a.created_at,
                    a.submitted_at
                FROM public.eq_test_attempts a
                LEFT JOIN public.eq_test_sets s
                    ON s.id = a.eq_test_id
                WHERE a.candidate_id = %s
                ORDER BY
                    a.created_at DESC NULLS LAST,
                    a.id DESC
                """,
                (candidate_id,),
            )

            eq_records = rows_as_dicts(cur)    
            # ------------------------------------------
            # EDIT HISTORY — PAGINATION
            # ------------------------------------------
            try:
                edit_page = int(
                    request.args.get("edit_page", 1)
                )
            except (TypeError, ValueError):
                edit_page = 1

            edit_page = max(edit_page, 1)

            # Count total edit history
            cur.execute(
                """
                SELECT COUNT(*)
                FROM public.candidate_edit_history
                WHERE candidate_id = %s
                """,
                (candidate_id,),
            )

            edit_total = cur.fetchone()[0] or 0

            edit_total_pages = max(
                1,
                (
                    edit_total + EDIT_HISTORY_PER_PAGE - 1
                ) // EDIT_HISTORY_PER_PAGE,
            )

            if edit_page > edit_total_pages:
                edit_page = edit_total_pages

            edit_offset = (
                (edit_page - 1) * EDIT_HISTORY_PER_PAGE
            )

            # Fetch edit history
            cur.execute(
                """
                SELECT
                    eh.changed_fields,
                    eh.performed_by_name,
                    eh.performed_role,
                    eh.created_at
                FROM public.candidate_edit_history eh
                WHERE eh.candidate_id = %s
                ORDER BY eh.created_at DESC, eh.id DESC
                LIMIT %s OFFSET %s
                """,
                (
                    candidate_id,
                    EDIT_HISTORY_PER_PAGE,
                    edit_offset,
                ),
            )

            edit_history = rows_as_dicts(cur)

            # ------------------------------------------
            # ENRICH EDIT HISTORY
            # Resolve:
            # department_id → department name
            # branch_id     → branch name
            # ------------------------------------------
            dept_ids = set()
            branch_ids = set()

            for event in edit_history:
                fields = event.get("changed_fields") or {}

                if "department_id" in fields:
                    change = fields["department_id"]

                    for key in ("old", "new"):
                        val = change.get(key)

                        if val is not None:
                            try:
                                dept_ids.add(int(val))
                            except (TypeError, ValueError):
                                pass

                if "branch_id" in fields:
                    change = fields["branch_id"]

                    for key in ("old", "new"):
                        val = change.get(key)

                        if val is not None:
                            try:
                                branch_ids.add(int(val))
                            except (TypeError, ValueError):
                                pass

            # ------------------------------------------
            # DEPARTMENT NAME MAPPING
            # ------------------------------------------
            dept_map = {}

            if dept_ids:
                cur.execute(
                    """
                    SELECT id, name
                    FROM public.departments
                    WHERE id = ANY(%s)
                    """,
                    (list(dept_ids),),
                )

                for row in cur.fetchall():
                    dept_map[row[0]] = row[1]

            # ------------------------------------------
            # BRANCH NAME MAPPING
            # ------------------------------------------
            branch_map = {}

            if branch_ids:
                cur.execute(
                    """
                    SELECT id, name
                    FROM public.branches
                    WHERE id = ANY(%s)
                    """,
                    (list(branch_ids),),
                )

                for row in cur.fetchall():
                    branch_map[row[0]] = row[1]

            # ------------------------------------------
            # DISPLAY FIELD ENRICHMENT
            # ------------------------------------------
            for event in edit_history:
                raw_fields = event.get("changed_fields") or {}
                display_fields = []

                for field, change in raw_fields.items():

                    old_val = change.get("old")
                    new_val = change.get("new")

                    # Resolve department IDs
                    if field == "department_id":

                        try:
                            if old_val is not None:
                                old_val = dept_map.get(
                                    int(old_val),
                                    f"Department #{old_val}",
                                )
                        except (TypeError, ValueError):
                            pass

                        try:
                            if new_val is not None:
                                new_val = dept_map.get(
                                    int(new_val),
                                    f"Department #{new_val}",
                                )
                        except (TypeError, ValueError):
                            pass

                    # Resolve branch IDs
                    if field == "branch_id":

                        try:
                            if old_val is not None:
                                old_val = branch_map.get(
                                    int(old_val),
                                    f"Branch #{old_val}",
                                )
                        except (TypeError, ValueError):
                            pass

                        try:
                            if new_val is not None:
                                new_val = branch_map.get(
                                    int(new_val),
                                    f"Branch #{new_val}",
                                )
                        except (TypeError, ValueError):
                            pass

                    display_fields.append(
                        {
                            "key": field,
                            "label": EDIT_FIELD_LABELS.get(
                                field,
                                field.replace(
                                    "_", " "
                                ).title(),
                            ),
                            "old": old_val,
                            "new": new_val,
                        }
                    )

                event["display_fields"] = display_fields

        # ------------------------------------------
        # EDIT HISTORY PAGE NUMBERS
        # ------------------------------------------
        edit_page_numbers = []

        if edit_total_pages <= 7:
            edit_page_numbers = list(
                range(1, edit_total_pages + 1)
            )

        else:
            edit_page_numbers = [1, 2, 3]

            if edit_page > 5:
                edit_page_numbers.append(None)

            start_page = max(4, edit_page - 1)
            end_page = min(
                edit_total_pages - 2,
                edit_page + 1,
            )

            for p in range(start_page, end_page + 1):
                if p not in edit_page_numbers:
                    edit_page_numbers.append(p)

            if edit_page < edit_total_pages - 3:
                edit_page_numbers.append(None)

            edit_page_numbers.extend(
                [
                    edit_total_pages - 1,
                    edit_total_pages,
                ]
            )

        # ------------------------------------------
        # RENDER TEMPLATE
        # ------------------------------------------
        return render_template(
            "candidate_history.html",
            candidate=candidate,
            history=status_history,
            edit_history=edit_history,
            eq_records=eq_records,
            edit_page=edit_page,
            edit_total=edit_total,
            edit_total_pages=edit_total_pages,
            edit_page_numbers=edit_page_numbers,
            edit_per_page=EDIT_HISTORY_PER_PAGE,
            edit_offset=edit_offset,
            return_to=return_to,
            return_tab=return_tab,
            return_global_search=return_global_search,
            return_stage_search=return_stage_search,
            return_status=return_status,
        )

    finally:
        conn.close()


@candidate_bp.route(
    "/candidate-history/attachment/<int:history_id>",
    methods=["GET"],
)
@login_required
def download_candidate_history_attachment(history_id):

    from io import BytesIO
    import os
    from flask import send_file, request

    conn = get_connection()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    candidate_id,
                    attachment_file_name,
                    attachment_content_type,
                    attachment_file_data
                FROM public.candidate_status_history
                WHERE id = %s
                """,
                (history_id,),
            )

            row = cur.fetchone()

            if not row:
                abort(404)

            candidate_id = row[0]
            filename = row[1]
            content_type = row[2]
            file_data = row[3]

            if not filename or not file_data:
                abort(404)

            candidate_is_accessible(
                cur,
                candidate_id,
                permission="can_view",
            )

            safe_filename = os.path.basename(filename)

            # Preview mode = inline
            preview = request.args.get("preview") == "1"

            return send_file(
                BytesIO(bytes(file_data)),
                mimetype=(
                    content_type
                    or "application/octet-stream"
                ),
                as_attachment=not preview,
                download_name=safe_filename,
            )

    finally:
        conn.close()

# --------------------------------------------------
# OPEN CV / OTHER ATTACHMENT
# URL: /candidates/<id>/file/cv
# URL: /candidates/<id>/file/attachment
# --------------------------------------------------
@candidate_bp.route(
    "/candidates/<int:candidate_id>/files/<file_type>",
    methods=["GET"],
)
@login_required
def candidate_file(candidate_id, file_type):
    """Serve candidate files. Supports both local paths and external URLs."""

    from flask import redirect

    conn = get_connection()

    try:
        with conn.cursor() as cur:

            candidate_is_accessible(
                cur, candidate_id, permission="can_view",
            )

            # ------------------------------------------
            # CV
            # ------------------------------------------
            if file_type == "cv":
                cur.execute(
                    "SELECT cv_file_path FROM public.candidates "
                    "WHERE id = %s AND deleted_at IS NULL",
                    (candidate_id,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    abort(404)
                return _serve_or_redirect(row[0])

            # ------------------------------------------
            # PROFILE IMAGE
            # ------------------------------------------
            elif file_type == "profile_image":
                cur.execute(
                    "SELECT profile_image_path FROM public.candidates "
                    "WHERE id = %s AND deleted_at IS NULL",
                    (candidate_id,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    abort(404)
                return _serve_or_redirect(row[0])

            # ------------------------------------------
            # ATTACHMENT
            # ------------------------------------------
            elif file_type == "attachment":
                try:
                    attachment_index = int(
                        request.args.get("attachment_index", 0)
                    )
                except (TypeError, ValueError):
                    abort(400)

                cur.execute(
                    "SELECT other_attachment_path FROM public.candidates "
                    "WHERE id = %s AND deleted_at IS NULL",
                    (candidate_id,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    abort(404)

                try:
                    attachments = parse_candidate_attachments(row[0])
                except Exception:
                    abort(404)

                if (
                    attachment_index < 0
                    or attachment_index >= len(attachments)
                ):
                    abort(404)

                return _serve_or_redirect(
                    attachments[attachment_index]
                )

            else:
                abort(404)

    finally:
        conn.close()


def _serve_or_redirect(path_or_url):
    """
    Serve a local upload file OR redirect to an external URL.

    - If the value starts with http:// or https://, redirect.
    - Otherwise, treat it as a relative path under uploads/.
    """
    from flask import redirect
    import os

    if not path_or_url:
        abort(404)

    # External URL → redirect (browser loads it directly)
    if path_or_url.startswith(("http://", "https://")):
        return redirect(path_or_url, code=302)

    # Local relative path
    upload_root = get_upload_root().resolve()
    file_path = (upload_root / path_or_url).resolve()

    # Path traversal protection
    if not file_path.is_relative_to(upload_root):
        abort(404)

    if not file_path.is_file():
        abort(404)

    return send_from_directory(
        directory=str(upload_root),
        path=path_or_url,
        as_attachment=False,
    )

def _serve_candidate_upload(relative_path):
    """app/uploads folder ထဲက candidate file တစ်ခုကို ပြပေးသည်။"""
    if not relative_path:
        abort(404)

    upload_root = get_upload_root().resolve()
    file_path = (upload_root / relative_path).resolve()

    # Path traversal ကာကွယ်
    if not file_path.is_relative_to(upload_root):
        abort(404)

    if not file_path.is_file():
        abort(404)

    return send_from_directory(
        directory=str(upload_root),
        path=relative_path,
        as_attachment=False,
    )  

# ==================================================
# STAGE TIMELINE HELPERS
# ==================================================

STAGE_ORDER = [
    "applied",
    "interview_requested",
    "first_interview",
    "second_interview",
    "offer",
    "joined",
    "resign",
]

STAGE_LABELS = {
    "applied": "Applied",
    "interview_requested": "Interview Requested",
    "first_interview": "1st Interview",
    "second_interview": "2nd Interview",
    "offer": "Offer",
    "joined": "Joined",
    "resign": "Resign",
}

# Rejected / cancelled status → ဘယ် stage မှာ ရပ်သွားလဲ
REJECTED_STAGE_MAP = {
    "candidate_reject": "applied",
    "interview_request_reject": "interview_requested",
    "interview_request_cancel": "interview_requested",
    "first_interview_reject": "first_interview",
    "first_interview_cancel": "first_interview",
    "second_interview_reject": "second_interview",
    "second_interview_cancel": "second_interview",
    "offer_reject": "offer",
    "offer_cancel": "offer",
}


def build_stage_timeline(status, skipped_from=None):
    """
    status: current status
    skipped_from: list of stage keys that were skipped (from history)
    """
    status = (status or "").strip()
    skipped_from = set(skipped_from or [])

    # --- SKIPPED (candidate ကို skip လုပ်ခဲ့တယ်) ---
    if status == "skipped":
        stages = []
        for i, k in enumerate(STAGE_ORDER):
            stages.append({
                "key": k,
                "label": STAGE_LABELS[k],
                "state": "pending",
                "skipped": k in skipped_from,
            })
        return {
            "stages": stages,
            "skipped": True,
            "rejected": False,
            "current": None,
        }

    # --- REJECTED / CANCELLED ---
    if status in REJECTED_STAGE_MAP:
        stop_stage = REJECTED_STAGE_MAP[status]
        stop_idx = STAGE_ORDER.index(stop_stage)
        stages = []
        for i, k in enumerate(STAGE_ORDER):
            if i < stop_idx:
                state = "done"
            elif i == stop_idx:
                state = "rejected"
            else:
                state = "pending"
            stages.append({
                "key": k,
                "label": STAGE_LABELS[k],
                "state": state,
                "skipped": False,
            })
        return {
            "stages": stages,
            "skipped": False,
            "rejected": True,
            "current": stop_stage,
        }

    # --- NORMAL PROGRESSION ---
    current_idx = STAGE_ORDER.index(status) if status in STAGE_ORDER else 0
    stages = []
    for i, k in enumerate(STAGE_ORDER):
        if i < current_idx:
            state = "done"
        elif i == current_idx:
            state = "current"
        else:
            state = "pending"

        stages.append({
            "key": k,
            "label": STAGE_LABELS[k],
            "state": state,
            "skipped": k in skipped_from,
        })

    return {
        "stages": stages,
        "skipped": bool(skipped_from),
        "rejected": False,
        "current": status,
    }

# ==================================================
# ROUTE
# ==================================================

@candidate_bp.route("/records", methods=["GET"])
@login_required
def records():

    role = current_role()
    session_department_id = current_department_id()
    user_id = session.get("user_id")

    search = (request.args.get("search") or "").strip()
    status_filter = (request.args.get("status") or "").strip()
    department_filter = (request.args.get("department_id") or "").strip()
    branch_filter = (request.args.get("branch_id") or "").strip()

    per_page = 10

    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1

    page = max(page, 1)
    conn = None

    valid_statuses = [
        "draft",
        "applied",
        "interview_requested",
        "candidate_reject",
        "first_interview",
        "second_interview",
        "interview_request_reject",
        "interview_request_cancel",
        "first_interview_reject",
        "first_interview_cancel",
        "second_interview_reject",
        "second_interview_cancel",
        "offer",
        "offer_reject",
        "offer_cancel",
        "joined",
        "resign",
    ]

    reject_statuses = [
        "candidate_reject",
        "interview_request_reject",
        "interview_request_cancel",
        "first_interview_reject",
        "first_interview_cancel",
        "second_interview_reject",
        "second_interview_cancel",
        "offer_reject",
        "offer_cancel",
    ]

    in_progress_statuses = [
        "applied",
        "interview_requested",
        "first_interview",
        "second_interview",
        "offer",
    ]

    status_group = (
        request.args.get("status_group") or ""
    ).strip()

    try:
        from psycopg2.extras import RealDictCursor

        # --------------------------------------------------
        # GET AVAILABLE DEPARTMENTS
        # --------------------------------------------------
        available_departments = get_available_candidate_departments(
            role,
            session_department_id,
            user_id,
        )

        allowed_department_ids = [
            int(department["id"])
            for department in available_departments
        ]

        conn = get_connection()

                # ==================================================
        # EXPORT PERMISSION
        # ==================================================
        can_export_records = False

        if role == "super_admin":

            # Super Admin always has full access
            can_export_records = True

        elif role == "department_head" and allowed_department_ids:

            # Check export permission for assigned departments
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        p.department_id,
                        p.can_export
                    FROM public.user_department_permissions p
                    INNER JOIN public.departments d
                        ON d.id = p.department_id
                       AND d.branch_id = p.branch_id
                    WHERE p.user_id = %s
                      AND p.department_id = ANY(%s)
                      AND d.is_active = TRUE
                    """,
                    (
                        user_id,
                        allowed_department_ids,
                    ),
                )

                export_permissions = {
                    int(row[0]): bool(row[1])
                    for row in cur.fetchall()
                }

            # Only one assigned department:
            # Show button if that department has export permission
            if len(allowed_department_ids) == 1:

                only_department_id = allowed_department_ids[0]

                can_export_records = export_permissions.get(
                    only_department_id,
                    False,
                )

            # Multiple assigned departments:
            # Require selecting a department with export permission
            elif len(allowed_department_ids) > 1 and department_filter:

                try:
                    selected_department_id = int(department_filter)

                    can_export_records = (
                        selected_department_id in allowed_department_ids
                        and export_permissions.get(
                            selected_department_id,
                            False,
                        )
                    )

                except (TypeError, ValueError):
                    can_export_records = False

        # ==================================================
        # BRANCHES AND DEPARTMENTS
        # ==================================================
        branches = []

        if role == "super_admin":

            # Get active branches for Super Admin
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT id, name
                    FROM public.branches
                    WHERE is_active = TRUE
                    ORDER BY name ASC
                    """
                )
                branches = cur.fetchall()

            # Validate selected branch
            available_branch_ids = {
                int(branch["id"])
                for branch in branches
            }

            try:
                selected_branch_id = int(branch_filter)

                if (
                    selected_branch_id > 0
                    and selected_branch_id in available_branch_ids
                ):
                    branch_filter = str(selected_branch_id)
                else:
                    branch_filter = ""

            except (TypeError, ValueError):
                branch_filter = ""

            # Show departments only after selecting a valid branch
            departments = []

            if branch_filter:

                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        """
                        SELECT
                            id,
                            name,
                            short_name,
                            branch_id
                        FROM public.departments
                        WHERE is_active = TRUE
                          AND branch_id = %s
                        ORDER BY name ASC
                        """,
                        (int(branch_filter),),
                    )
                    departments = cur.fetchall()

        else:
            # Keep Department Head permissions unchanged
            departments = available_departments
            branch_filter = ""

        # ==================================================
        # BASE WHERE: ROLE ACCESS ONLY
        # ==================================================
        base_conditions = [
            "c.deleted_at IS NULL"
        ]
        base_params = []

        if role == "department_head":

            if allowed_department_ids:
                base_conditions.append(
                    "c.department_id = ANY(%s)"
                )
                base_params.append(allowed_department_ids)

            else:
                base_conditions.append("1 = 0")

        base_where_sql = (
            "WHERE " + " AND ".join(base_conditions)
            if base_conditions
            else ""
        )

        # ==================================================
        # LIST WHERE: ROLE ACCESS + CURRENT FILTERS
        # ==================================================
        where_conditions = list(base_conditions)
        params = list(base_params)

        # --------------------------------------------------
        # BRANCH FILTER
        # Super Admin only
        # --------------------------------------------------
        if role == "super_admin" and branch_filter:

            where_conditions.append(
                "c.branch_id = %s"
            )
            params.append(int(branch_filter))

        # --------------------------------------------------
        # DEPARTMENT FILTER
        # Super Admin: Departments from selected branch only
        # Department Head: Assigned departments only
        # --------------------------------------------------
        if department_filter:

            try:
                selected_department_id = int(department_filter)

                if selected_department_id > 0:

                    available_department_ids = {
                        int(department["id"])
                        for department in departments
                    }

                    if selected_department_id in available_department_ids:

                        where_conditions.append(
                            "c.department_id = %s"
                        )
                        params.append(selected_department_id)

                    else:
                        department_filter = ""

                else:
                    department_filter = ""

            except (TypeError, ValueError):
                department_filter = ""

        # ==================================================
        # SEARCH: NAME, PHONE, EMAIL AND BRANCH NAME
        # ==================================================
        if search:

            where_conditions.append(
                """
                (
                    c.name ILIKE %s
                    OR c.phone ILIKE %s
                    OR c.email ILIKE %s
                    OR b.name ILIKE %s
                )
                """
            )

            search_value = f"%{search}%"

            params.extend([
                search_value,
                search_value,
                search_value,
                search_value,
            ])

        # --------------------------------------------------
        # STATUS GROUP FILTER
        # --------------------------------------------------
        if status_group == "in_progress":

            where_conditions.append("c.status = ANY(%s)")
            params.append(in_progress_statuses)

        elif status_group == "rejected_cancel":

            where_conditions.append("c.status = ANY(%s)")
            params.append(reject_statuses)

        # --------------------------------------------------
        # EXACT STATUS FILTER
        # --------------------------------------------------
        if status_filter:

            if status_filter == "skipped":

                where_conditions.append(
                    """
                    EXISTS (
                        SELECT 1
                        FROM candidate_status_history h
                        WHERE h.candidate_id = c.id
                          AND h.action = 'skip'
                    )
                    """
                )

            elif status_filter in valid_statuses:

                where_conditions.append("c.status = %s")
                params.append(status_filter)

            else:
                status_filter = ""

        where_sql = (
            "WHERE " + " AND ".join(where_conditions)
            if where_conditions
            else ""
        )

        # ==================================================
        # SUMMARY COUNTS
        # Keep original role-based summary behavior
        # ==================================================
        summary_sql = """
            SELECT
                COUNT(*) AS total,

                COUNT(*) FILTER (
                    WHERE c.status IN (
                        'applied',
                        'interview_requested',
                        'first_interview',
                        'second_interview',
                        'offer'
                    )
                ) AS in_progress,

                COUNT(*) FILTER (
                    WHERE c.status IN (
                        'candidate_reject',
                        'interview_request_reject',
                        'interview_request_cancel',
                        'first_interview_reject',
                        'first_interview_cancel',
                        'second_interview_reject',
                        'second_interview_cancel',
                        'offer_reject',
                        'offer_cancel'
                    )
                ) AS rejected,

                COUNT(*) FILTER (
                    WHERE c.status = 'joined'
                ) AS joined

            FROM public.candidates c
            {base_where_sql}
        """.format(
            base_where_sql=base_where_sql
        )

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(summary_sql, tuple(base_params))
            summary = cur.fetchone()

        total_records = int(summary["total"] or 0)
        summary_total = total_records
        in_progress = int(summary["in_progress"] or 0)
        rejected = int(summary["rejected"] or 0)
        joined = int(summary["joined"] or 0)

        # ==================================================
        # MATCHING COUNT
        # ==================================================
        count_sql = """
            SELECT COUNT(*) AS total
            FROM public.candidates c

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            {where_sql}
        """.format(
            where_sql=where_sql
        )

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(count_sql, tuple(params))
            matching_result = cur.fetchone()

        matching_count = int(
            matching_result["total"] or 0
        )

        # ==================================================
        # PAGINATION
        # ==================================================
        total_pages = max(
            1,
            (matching_count + per_page - 1) // per_page
        )

        if page > total_pages:
            page = total_pages

        offset = (page - 1) * per_page

        # ==================================================
        # CANDIDATE LIST
        # ==================================================
        candidates_sql = """
            SELECT
                c.id,
                c.employee_code,
                c.name,
                c.phone,
                c.email,
                c.address,
                c.nrc,
                c.department_id,

                b.name AS branch_name,
                d.name AS department_name,

                c.cv_file_path,
                c.other_attachment_path,
                c.status,
                c.created_at,
                c.updated_at,

                EXISTS (
                    SELECT 1
                    FROM public.candidate_status_history h
                    WHERE h.candidate_id = c.id
                      AND h.action = 'skip'
                ) AS was_skipped,

                CASE
                    WHEN %s = 'super_admin' THEN TRUE
                    ELSE COALESCE(udp.can_view, FALSE)
                END AS can_view

            FROM public.candidates c

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            LEFT JOIN public.departments d
                ON d.id = c.department_id

            LEFT JOIN LATERAL (
                SELECT
                    BOOL_OR(p.can_view) AS can_view
                FROM public.user_department_permissions p
                WHERE p.user_id = %s
                  AND p.branch_id = c.branch_id
                  AND p.department_id = c.department_id
            ) udp ON TRUE

            {where_sql}

            ORDER BY
                c.created_at DESC,
                c.id DESC

            LIMIT %s
            OFFSET %s

        """.format(
            where_sql=where_sql
        )

        candidate_params = [role, user_id] + list(params) + [per_page, offset]

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                candidates_sql,
                tuple(candidate_params),
            )
            candidates = cur.fetchall()

        # ==================================================
        # FETCH SKIPPED STAGES FROM HISTORY
        # ==================================================
        candidate_ids = [
            candidate["id"]
            for candidate in candidates
        ]

        skipped_map = {}

        if candidate_ids:

            with conn.cursor(cursor_factory=RealDictCursor) as cur:

                cur.execute(
                    """
                    SELECT
                        candidate_id,
                        from_status,
                        to_status
                    FROM public.candidate_status_history
                    WHERE candidate_id = ANY(%s)
                      AND action = 'skip'
                    """,
                    (candidate_ids,),
                )

                for row in cur.fetchall():

                    cid = row["candidate_id"]
                    from_stage = row["from_status"]
                    to_stage = row["to_status"]

                    if (
                        from_stage in STAGE_ORDER
                        and to_stage in STAGE_ORDER
                    ):

                        from_idx = STAGE_ORDER.index(from_stage)
                        to_idx = STAGE_ORDER.index(to_stage)

                        skipped_set = skipped_map.setdefault(
                            cid,
                            set(),
                        )

                        for i in range(from_idx + 1, to_idx):
                            skipped_set.add(STAGE_ORDER[i])

        # ==================================================
        # ATTACH STAGE TIMELINE
        # ==================================================
        for candidate in candidates:

            cid = candidate["id"]
            candidate_status = candidate.get("status") or ""

            if (
                candidate.get("was_skipped")
                and candidate_status != "joined"
            ):

                if candidate_status not in REJECTED_STAGE_MAP:
                    candidate_status = "skipped"

            candidate["stage_timeline"] = build_stage_timeline(
                candidate_status,
                skipped_from=skipped_map.get(cid, set()),
            )

        # ==================================================
        # PAGE NUMBERS
        # ==================================================
        page_numbers = []

        if total_pages <= 7:

            page_numbers = list(
                range(1, total_pages + 1)
            )

        else:

            page_numbers = [1, 2, 3]

            if page > 5:
                page_numbers.append(None)

            start_page = max(4, page - 1)
            end_page = min(total_pages - 2, page + 1)

            for p in range(start_page, end_page + 1):

                if p not in page_numbers:
                    page_numbers.append(p)

            if page < total_pages - 3:
                page_numbers.append(None)

            page_numbers.extend([
                total_pages - 1,
                total_pages,
            ])

        # ==================================================
        # RENDER
        # ==================================================
        return render_template(
            "records.html",

            candidates=candidates,
            branches=branches,
            departments=departments,

            # Pagination
            page=page,
            per_page=per_page,
            total_records=total_records,
            total_count=matching_count,
            total_pages=total_pages,
            offset=offset,
            page_numbers=page_numbers,

            # Four fixed summary counts
            summary_total=summary_total,
            in_progress=in_progress,
            rejected=rejected,
            joined=joined,

            # Status lists
            valid_statuses=valid_statuses,
            reject_statuses=reject_statuses,
            in_progress_statuses=in_progress_statuses,

            # Current search and filters
            search=search,
            status_filter=status_filter,
            department_filter=department_filter,
            branch_filter=branch_filter,
            status_group=status_group,
            can_export_records=can_export_records,
        )

    except Exception:

        current_app.logger.exception(
            "Failed to load candidate records"
        )

        flash(
            "Could not load candidate records. "
            "Please check the database and server log.",
            "error",
        )

        return redirect(
            url_for("main.dashboard")
        )

    finally:

        if conn:
            conn.close()


# ============================================================
# EXPORT CANDIDATE RECORDS (CSV)
# URL: /records/export
#
# Applies the same filters as records() but exports ALL
# matching records (not just the current page).
# Includes a report header describing what was exported.
# ============================================================

@candidate_bp.route("/records/export", methods=["GET"])
@login_required
def export_records():

    import csv
    import io
    from datetime import datetime

    from flask import Response
    from psycopg2.extras import RealDictCursor

    role = current_role()
    session_department_id = current_department_id()
    user_id = session.get("user_id")

    search = (request.args.get("search") or "").strip()
    status_filter = (request.args.get("status") or "").strip()
    department_filter = (request.args.get("department_id") or "").strip()
    status_group = (request.args.get("status_group") or "").strip()

    valid_statuses = [
        "applied",
        "interview_requested",
        "candidate_reject",
        "first_interview",
        "second_interview",
        "interview_request_reject",
        "interview_request_cancel",
        "first_interview_reject",
        "first_interview_cancel",
        "second_interview_reject",
        "second_interview_cancel",
        "offer",
        "offer_reject",
        "offer_cancel",
        "joined",
        "resign",
    ]

    reject_statuses = [
        "candidate_reject",
        "interview_request_reject",
        "interview_request_cancel",
        "first_interview_reject",
        "first_interview_cancel",
        "second_interview_reject",
        "second_interview_cancel",
        "offer_reject",
        "offer_cancel",
    ]

    in_progress_statuses = [
        "applied",
        "interview_requested",
        "first_interview",
        "second_interview",
        "offer",
    ]

    conn = None

    try:

        # --------------------------------------------------
        # GET AVAILABLE DEPARTMENTS
        # --------------------------------------------------
        available_departments = get_available_candidate_departments(
            role,
            session_department_id,
            user_id,
        )

        allowed_department_ids = [
            int(department["id"])
            for department in available_departments
        ]

        conn = get_connection()

        where_conditions = [
            "c.deleted_at IS NULL"
        ]
        params = []
        
        # --------------------------------------------------
        # ROLE ACCESS
        # --------------------------------------------------
        if role == "department_head":

            if allowed_department_ids:
                where_conditions.append(
                    "c.department_id = ANY(%s)"
                )
                params.append(allowed_department_ids)

            else:
                where_conditions.append("1 = 0")

        # --------------------------------------------------
        # DEPARTMENT FILTER
        # Super Admin: All available departments
        # Department Head: Assigned departments only
        # --------------------------------------------------
        if department_filter:

            try:
                selected_department_id = int(department_filter)

                if selected_department_id > 0:

                    available_department_ids = {
                        int(department["id"])
                        for department in available_departments
                    }

                    if selected_department_id in available_department_ids:

                        where_conditions.append(
                            "c.department_id = %s"
                        )
                        params.append(selected_department_id)

                    else:
                        department_filter = ""

            except (TypeError, ValueError):
                department_filter = ""

        # --------------------------------------------------
        # SEARCH: NAME, PHONE, EMAIL, BRANCH NAME
        # --------------------------------------------------
        if search:

            where_conditions.append(
                """
                (
                    c.name ILIKE %s
                    OR c.phone ILIKE %s
                    OR c.email ILIKE %s
                    OR b.name ILIKE %s
                )
                """
            )

            search_value = f"%{search}%"

            params.extend([
                search_value,
                search_value,
                search_value,
                search_value,
            ])

        # --------------------------------------------------
        # STATUS GROUP
        # --------------------------------------------------
        if status_group == "in_progress":

            where_conditions.append(
                "c.status = ANY(%s)"
            )
            params.append(in_progress_statuses)

        elif status_group == "rejected_cancel":

            where_conditions.append(
                "c.status = ANY(%s)"
            )
            params.append(reject_statuses)

        # --------------------------------------------------
        # EXACT STATUS / SKIPPED
        # --------------------------------------------------
        if status_filter:

            if status_filter == "skipped":

                where_conditions.append(
                    """
                    EXISTS (
                        SELECT 1
                        FROM public.candidate_status_history h
                        WHERE h.candidate_id = c.id
                          AND h.action = 'skip'
                    )
                    """
                )

            elif status_filter in valid_statuses:

                where_conditions.append(
                    "c.status = %s"
                )
                params.append(status_filter)

            else:
                status_filter = ""

        where_sql = (
            "WHERE " + " AND ".join(where_conditions)
            if where_conditions
            else ""
        )

        # --------------------------------------------------
        # FETCH ALL MATCHING ROWS
        # --------------------------------------------------
        sql = """
            SELECT
                c.id,
                c.name,
                c.phone,
                c.email,
                c.address,
                c.nrc,
                c.position,
                c.channel,

                b.name AS branch_name,
                d.name AS department_name,

                c.status,
                c.created_at

            FROM public.candidates c

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            LEFT JOIN public.departments d
                ON d.id = c.department_id

            {where_sql}

            ORDER BY
                c.created_at DESC,
                c.id DESC

        """.format(
            where_sql=where_sql
        )

        with conn.cursor(cursor_factory=RealDictCursor) as cur:

            cur.execute(sql, tuple(params))
            rows = cur.fetchall()

        # --------------------------------------------------
        # DEPARTMENT LABEL
        # --------------------------------------------------
        department_label = ""

        if department_filter:

            try:
                selected_department_id = int(department_filter)

                with conn.cursor(cursor_factory=RealDictCursor) as cur:

                    cur.execute(
                        """
                        SELECT name
                        FROM public.departments
                        WHERE id = %s
                        """,
                        (selected_department_id,),
                    )

                    dept_row = cur.fetchone()

                    if dept_row:
                        department_label = dept_row["name"]

            except (TypeError, ValueError):
                pass

        # --------------------------------------------------
        # REPORT TITLE
        # --------------------------------------------------
        report_title = "Candidate Records Report"

        generated_at = datetime.now().strftime(
            "%d %b %Y, %I:%M %p"
        )

        # --------------------------------------------------
        # STATUS LABEL
        # --------------------------------------------------
        status_label = ""

        if status_filter == "skipped":
            status_label = "Skipped"

        elif status_filter == "resign":
            status_label = "Resign"

        elif status_filter:
            status_label = status_filter.replace(
                "_", " "
            ).title()

        elif status_group == "in_progress":
            status_label = "In Progress"

        elif status_group == "rejected_cancel":
            status_label = "Rejected / Cancelled"

        # --------------------------------------------------
        # DEPARTMENT DISPLAY
        # --------------------------------------------------
        if department_label:

            dept_display = department_label

        elif role == "department_head":

            if available_departments:

                dept_display = ", ".join(
                    department["name"]
                    for department in available_departments
                )

            else:
                dept_display = "My Department"

        else:

            dept_display = "All Departments"

        # --------------------------------------------------
        # FILTER DESCRIPTION
        # --------------------------------------------------
        filter_lines = [
            "Exported: " + generated_at,
            "Department: " + dept_display,
        ]

        if search:
            filter_lines.append(
                'Search: "' + search + '"'
            )

        if status_label:
            filter_lines.append(
                "Status: " + status_label
            )

        filter_lines.append(
            "Total records: " + str(len(rows))
        )

        # --------------------------------------------------
        # BUILD CSV
        # --------------------------------------------------
        output = io.StringIO()

        writer = csv.writer(
            output,
            quoting=csv.QUOTE_MINIMAL,
            lineterminator="\r\n",
        )

        writer.writerow([report_title])
        writer.writerow(["=" * len(report_title)])

        for line in filter_lines:
            writer.writerow([line])

        writer.writerow([])

        writer.writerow([
            "ID",
            "Name",
            "Phone",
            "Email",
            "Address",
            "NRC",
            "Position",
            "Channel",
            "Branch",
            "Department",
            "Status",
            "Applied Date",
        ])

        # --------------------------------------------------
        # DATA ROWS
        # --------------------------------------------------
        for row in rows:

            status = (
                row["status"] or ""
            ).replace("_", " ").title()

            applied_date = ""

            if row["created_at"]:

                applied_date = row["created_at"].strftime(
                    "%d %b %Y %I:%M %p"
                )

            writer.writerow([
                row["id"],
                row["name"] or "",
                row["phone"] or "",
                row["email"] or "",
                row["address"] or "",
                row["nrc"] or "",
                row["position"] or "",
                row["channel"] or "",
                row["branch_name"] or "",
                row["department_name"] or "",
                status,
                applied_date,
            ])

        csv_content = output.getvalue()
        output.close()

        # --------------------------------------------------
        # FILENAME
        # --------------------------------------------------
        timestamp = datetime.now().strftime(
            "%Y%m%d_%H%M%S"
        )

        filename_parts = [
            "candidate_records"
        ]

        if status_label:

            safe_status = (
                status_label.lower()
                .replace(" ", "_")
                .replace("/", "_")
                .replace("\\", "_")
            )

            filename_parts.append(safe_status)

        if search:

            safe_search = (
                search.lower()
                .replace(" ", "_")
                .replace("/", "_")
                .replace("\\", "_")
            )[:30]

            filename_parts.append(
                "q_" + safe_search
            )

        filename_parts.append(timestamp)

        filename = "_".join(
            filename_parts
        ) + ".csv"

        # --------------------------------------------------
        # RESPONSE
        # --------------------------------------------------
        return Response(
            "\ufeff" + csv_content,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{filename}"'
                ),
                "Cache-Control": "no-store",
            },
        )

    except Exception:

        current_app.logger.exception(
            "Failed to export candidate records"
        )

        flash(
            "Could not export candidate records. "
            "Please check the server log.",
            "error",
        )

        return redirect(
            url_for("candidate.records")
        )

    finally:

        if conn:
            conn.close()
                
# ============================================================
# OLLAMA SETTINGS
# ============================================================

# OLLAMA_URL = "http://127.0.0.1:11434/api/chat"

# Use the model that is actually installed in Ollama.
# 

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

OPENROUTER_API_KEY = os.getenv(
    "OPENROUTER_API_KEY", ""
).strip()

OPENROUTER_MODEL = "google/gemma-4-31b-it"

MAX_CV_BYTES = 10 * 1024 * 1024
MIN_TEXT_CHARS = 40
MAX_CV_BYTES = 10 * 1024 * 1024

# If PDF text is shorter than this, OCR will be attempted.
MIN_TEXT_CHARS = 40


# ============================================================
# PDF TEXT EXTRACTION
# ============================================================

def _extract_text_from_pdf(pdf_bytes):
    """
    Extract text from a PDF.

    1. Try normal PDF text extraction.
    2. If extracted text is too short, use OCR.
    """

    text_parts = []

    # --------------------------------------------------------
    # STEP 1: Normal PDF text layer
    # --------------------------------------------------------

    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:

            for page in doc:
                page_text = page.get_text("text") or ""

                if page_text.strip():
                    text_parts.append(page_text)

    except Exception:
        current_app.logger.exception(
            "PyMuPDF PDF text extraction failed"
        )

    text = "\n".join(text_parts).strip()

    # --------------------------------------------------------
    # If text layer is usable, return it
    # --------------------------------------------------------

    if len(text) >= MIN_TEXT_CHARS:
        return text, "text"

    # --------------------------------------------------------
    # STEP 2: OCR fallback
    # --------------------------------------------------------

    try:

        images = convert_from_bytes(
            pdf_bytes,
            dpi=200
        )

        ocr_parts = []

        for image in images:

            ocr_text = pytesseract.image_to_string(
                image
            )

            if ocr_text:
                ocr_parts.append(ocr_text)

        ocr_text = "\n".join(ocr_parts).strip()

        if len(ocr_text) >= 20:
            return ocr_text, "ocr"

    except Exception:
        current_app.logger.exception(
            "OCR fallback failed"
        )
    # --------------------------------------------------------
    # Nothing useful found
    # --------------------------------------------------------
    if text:
        return text, "text"

    return "", "none"

#prompt

EXTRACT_PROMPT = r"""
You are an expert CV and Resume Information Extraction System.

Your task is to extract candidate information from the supplied CV text.

Return ONLY ONE valid JSON object.

Do NOT return:
- Markdown
- Code fences
- Explanations
- Comments
- Extra text before or after JSON

The JSON MUST contain EXACTLY these keys:

{
    "name": null,
    "phone": null,
    "email": null,
    "nrc": null,
    "address": null,
    "father_name": null,
    "date_of_birth": null,
    "marital_status": null,
    "religion": null,
    "ethnicity": null,
    "height_weight": null,
    "expected_salary": null,
    "education": null,
    "work_experience": null,
    "other_trainings": null,
    "confidence": "medium"
}

EXTRACTION RULES:

1. name
   - Extract the candidate's full name.
   - Do not use company names or job titles.
   - If not found, return null.

2. phone
   - Extract the candidate's phone number.
   - Preserve the original format.
   - If multiple numbers exist, choose the candidate's primary number.
   - If not found, return null.

3. email
   - Extract the candidate's email address.
   - If not found, return null.

4. nrc
   - Extract NRC, National ID, or identification number.
   - Preserve the original format.
   - If not found, return null.

5. address
   - Extract the candidate's full residential address.
   - Do not invent an address.
   - If not found, return null.

6. father_name
   - Extract the candidate's father's name.
   - If not found, return null.

7. date_of_birth
   - Extract the candidate's date of birth.
   - Return in YYYY-MM-DD format.
   - Interpret ambiguous dates as DD/MM/YYYY.
   - If not found, return null.

8. marital_status
   - Extract marital status.
   - Use one of:
     Single, Married, Divorced, Widowed
   - Burmese equivalents are acceptable.
   - If not found, return null.

9. religion
   - Extract religion.
   - Use one of:
     Buddhist, Christian, Muslim, Hindu, Other
   - If not found, return null.

10. ethnicity
    - Extract the candidate's ethnicity or race.
    - If not found, return null.

11. height_weight
    - Extract height and weight.
    - Preserve original units.
    - Example: 5 ft 6 in / 60 kg.
    - If only one is available, extract that value.
    - If not found, return null.

12. expected_salary
    - Extract expected salary.
    - Preserve currency and amount.
    - If not found, return null.

13. education
    - Extract educational qualifications.
    - Include degrees, certificates, schools, universities
      and relevant education details when available.
    - Preserve useful details.
    - If not found, return null.

14. work_experience
    - Extract all available work experience.
    - Include company name, job title, employment period
      and responsibilities when available.
    - Preserve multiple employment records.
    - If not found, return null.

15. other_trainings
    - Extract training courses, certifications,
      workshops and professional development.
    - If not found, return null.

16. confidence
    - high: Most important information is clearly readable.
    - medium: Some information is missing or uncertain.
    - low: CV is difficult to read or contains very little information.

IMPORTANT RULES:

- Extract ONLY information clearly available in the CV.
- Never guess or invent missing information.
- Use null for missing values.
- Preserve meaningful line breaks in long text fields.
- Do not confuse company names with candidate names.
- Do not confuse previous job titles with the candidate's name.
- Return valid JSON that can be parsed using json.loads().
- Do not omit any of the required JSON keys.

CV TEXT:
----------------
{cv_text}
----------------

Return ONLY the JSON object.
"""


def _extract_text_from_pdf(pdf_bytes):
    """
    Extract text from PDF.
    1. Normal PDF text extraction.
    2. OCR fallback for scanned PDFs.
    """

    text_parts = []

    # STEP 1: Normal PDF text layer
    try:
        with pymupdf.open(
            stream=pdf_bytes,
            filetype="pdf"
        ) as doc:

            for page in doc:
                page_text = page.get_text("text") or ""

                if page_text.strip():
                    text_parts.append(page_text)

    except Exception:
        current_app.logger.exception(
            "PyMuPDF PDF text extraction failed"
        )

    text = "\n".join(text_parts).strip()

    if len(text) >= MIN_TEXT_CHARS:
        return text, "text"

    # STEP 2: OCR fallback
    try:
        images = convert_from_bytes(
            pdf_bytes,
            dpi=200
        )

        ocr_parts = []

        for image in images:
            try:
                ocr_text = pytesseract.image_to_string(
                    image,
                    lang="eng+mya"
                )
            except Exception:
                # Fallback if Burmese language data is unavailable
                ocr_text = pytesseract.image_to_string(
                    image,
                    lang="eng"
                )

            if ocr_text:
                ocr_parts.append(ocr_text)

        ocr_text = "\n".join(ocr_parts).strip()

        if len(ocr_text) >= 20:
            return ocr_text, "ocr"

    except Exception:
        current_app.logger.exception(
            "PDF OCR fallback failed"
        )

    if text:
        return text, "text"

    return "", "none"


# ============================================================
# IMAGE OCR
# ============================================================

def _extract_text_from_image(image_bytes):
    """
    Extract text from JPG, JPEG, PNG, WEBP using OCR.
    Supports English and Burmese when language data is installed.
    """

    try:
        image = Image.open(
            BytesIO(image_bytes)
        )

        # Normalize image format for OCR
        image = image.convert("RGB")

        try:
            text = pytesseract.image_to_string(
                image,
                lang="eng+mya"
            )
        except Exception:
            text = pytesseract.image_to_string(
                image,
                lang="eng"
            )

        return (text or "").strip(), "ocr"

    except Exception:
        current_app.logger.exception(
            "Image OCR extraction failed"
        )

        raise ValueError(
            "Could not read the uploaded image."
        )


# ============================================================
# DOCX TEXT EXTRACTION
# ============================================================

def _extract_text_from_docx(docx_bytes):
    """
    Extract text from DOCX paragraphs and tables.
    """

    try:
        document = Document(
            BytesIO(docx_bytes)
        )

        text_parts = []

        # Extract paragraphs
        for paragraph in document.paragraphs:
            value = (paragraph.text or "").strip()

            if value:
                text_parts.append(value)

        # Extract tables
        for table in document.tables:
            for row in table.rows:

                row_values = []

                for cell in row.cells:
                    value = (cell.text or "").strip()

                    if value:
                        row_values.append(value)

                if row_values:
                    text_parts.append(
                        " | ".join(row_values)
                    )

        text = "\n".join(text_parts).strip()

        return text, "docx"

    except Exception:
        current_app.logger.exception(
            "DOCX text extraction failed"
        )

        raise ValueError(
            "Could not read the uploaded DOCX file."
        )


# ============================================================
# UNIVERSAL FILE TEXT EXTRACTION
# ============================================================

def _extract_text_from_file(file_bytes, filename):
    """
    Automatically detect file type and extract text.

    Supported:
    - PDF
    - DOCX
    - JPG
    - JPEG
    - PNG
    - WEBP
    """

    if not file_bytes:
        raise ValueError(
            "Uploaded file is empty."
        )

    extension = Path(
        filename or ""
    ).suffix.lower()

    # PDF
    if extension == ".pdf":
        return _extract_text_from_pdf(
            file_bytes
        )

    # DOCX
    if extension == ".docx":
        return _extract_text_from_docx(
            file_bytes
        )

    # Images
    if extension in (
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
    ):
        return _extract_text_from_image(
            file_bytes
        )

    raise ValueError(
        "Unsupported file type. "
        "PDF, DOCX, JPG, JPEG, PNG and WEBP only."
    )

# ============================================================
# CLEAN LLM OUTPUT
# ============================================================

def _clean_llm_json(raw):
    """
    Safely convert Ollama's response into a Python dictionary.

    Handles:
    - normal JSON
    - ```json ... ```
    - ``` ... ```
    - extra text around JSON
    - whitespace
    """

    if raw is None:
        raise ValueError(
            "Ollama returned empty content"
        )

    if not isinstance(raw, str):
        raise ValueError(
            "Ollama content is not a string"
        )

    raw = raw.strip()

    if not raw:
        raise ValueError(
            "Ollama returned empty content"
        )

    # --------------------------------------------------------
    # Remove BOM if present
    # --------------------------------------------------------

    raw = raw.lstrip("\ufeff")

    # --------------------------------------------------------
    # Remove markdown code fences
    # --------------------------------------------------------

    # ```json
    raw = re.sub(
        r"^\s*```json\s*",
        "",
        raw,
        flags=re.IGNORECASE
    )

    # ```JSON
    raw = re.sub(
        r"^\s*```JSON\s*",
        "",
        raw
    )

    # generic ```
    raw = re.sub(
        r"^\s*```\s*",
        "",
        raw
    )

    # closing ```
    raw = re.sub(
        r"\s*```\s*$",
        "",
        raw
    )

    raw = raw.strip()

    # --------------------------------------------------------
    # FIRST ATTEMPT:
    # Parse entire response directly
    # --------------------------------------------------------

    try:

        parsed = json.loads(raw)

        if not isinstance(parsed, dict):
            raise ValueError(
                "JSON root is not an object"
            )

        return parsed

    except json.JSONDecodeError:
        pass

    # --------------------------------------------------------
    # SECOND ATTEMPT:
    # Find outermost JSON object
    # --------------------------------------------------------

    start = raw.find("{")
    end = raw.rfind("}")

    if start == -1 or end == -1 or end <= start:
        raise ValueError(
            "No JSON object found in model output"
        )

    json_text = raw[start:end + 1].strip()

    try:

        parsed = json.loads(json_text)

    except json.JSONDecodeError as exc:

        current_app.logger.error(
            "Invalid JSON returned by Ollama: %s",
            raw[:5000]
        )

        raise ValueError(
            f"Invalid JSON: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise ValueError(
            "JSON root is not an object"
        )

    return parsed


# ============================================================
# NORMALIZE EXTRACTED DATA
# ============================================================


def _normalize_extracted_data(data):
    """
    Validate and normalize all extracted CV information.
    """

    if not isinstance(data, dict):
        raise ValueError(
            "AI response is not a JSON object."
        )

    field_limits = {
        "name": 150,
        "phone": 30,
        "email": 255,
        "nrc": 50,
        "address": 5000,
        "father_name": 150,
        "date_of_birth": 20,
        "marital_status": 30,
        "religion": 100,
        "ethnicity": 100,
        "height_weight": 100,
        "expected_salary": 100,
        "education": 255,
        "work_experience": 10000,
        "other_trainings": 10000,
    }

    cleaned = {}

    # --------------------------------------------------
    # Clean extracted values
    # --------------------------------------------------

    for field, max_length in field_limits.items():

        value = data.get(field)

        if value is None or isinstance(value, (dict, list)):
            cleaned[field] = None
            continue

        value = str(value).strip()

        if value.lower() in (
            "",
            "null",
            "none",
            "n/a",
            "na",
            "-",
        ):
            cleaned[field] = None
            continue

        cleaned[field] = value[:max_length]

    # --------------------------------------------------
    # Normalize marital status
    # --------------------------------------------------

    value = cleaned["marital_status"]

    if value:
        v = value.lower()

        if v in ("single", "unmarried", "s", "မရှိ"):
            cleaned["marital_status"] = "မရှိ"

        elif v in ("married", "m", "ရှိ"):
            cleaned["marital_status"] = "ရှိ"

        elif v in ("divorced", "widowed", "d", "w"):
            cleaned["marital_status"] = "မရှိ"

        else:
            cleaned["marital_status"] = None

    # --------------------------------------------------
    # Normalize religion
    # --------------------------------------------------

    value = cleaned["religion"]

    if value:
        v = value.lower()

        if "budd" in v or "ဗုဒ္ဓ" in v:
            cleaned["religion"] = "ဗုဒ္ဓဘာသာ"

        elif "christ" in v or "ခရစ်" in v:
            cleaned["religion"] = "ခရစ်ယာန်"

        elif (
            "islam" in v
            or "muslim" in v
            or "အစ္စလာမ်" in v
        ):
            cleaned["religion"] = "အစ္စလာမ်"

        elif "hindu" in v or "ဟိန္ဒူ" in v:
            cleaned["religion"] = "ဟိန္ဒူ"

        elif v in ("other", "others", "အခြား"):
            cleaned["religion"] = "အခြား"

        else:
            cleaned["religion"] = None

    # --------------------------------------------------
    # Normalize date of birth
    # --------------------------------------------------

    value = cleaned["date_of_birth"]

    if value:
        try:
            from datetime import datetime

            parsed_date = None

            formats = (
                "%Y-%m-%d",
                "%d/%m/%Y",
                "%d-%m-%Y",
                "%d %B %Y",
                "%d %b %Y",
                "%B %d, %Y",
                "%b %d, %Y",
            )

            for fmt in formats:
                try:
                    parsed_date = datetime.strptime(
                        value,
                        fmt
                    )
                    break
                except ValueError:
                    continue

            cleaned["date_of_birth"] = (
                parsed_date.strftime("%Y-%m-%d")
                if parsed_date
                else None
            )

        except Exception:
            cleaned["date_of_birth"] = None

    # --------------------------------------------------
    # Confidence
    # --------------------------------------------------

    confidence = data.get("confidence", "medium")

    if not isinstance(confidence, str):
        confidence = "medium"

    confidence = confidence.strip().lower()

    if confidence not in ("high", "medium", "low"):
        confidence = "medium"

    cleaned["confidence"] = confidence

    return cleaned


# ============================================================
# EXTRACT CANDIDATE FROM  (ollama model)
# ============================================================

# @candidate_bp.route("/candidates/extract", methods=["POST"])
# @login_required
# def extract_candidate_from_cv():
#     """Extract candidate details from an uploaded PDF using Ollama."""

#     file = request.files.get("cv_file")

#     if not file or not file.filename:
#         return jsonify(ok=False, error="No file uploaded."), 400

#     if not file.filename.lower().endswith(".pdf"):
#         return jsonify(
#             ok=False,
#             error="Only PDF files are supported for auto-extract.",
#         ), 400

#     try:
#         pdf_bytes = file.read()
#     except Exception:
#         current_app.logger.exception("Failed to read uploaded CV")
#         return jsonify(ok=False, error="Could not read uploaded PDF."), 400

#     if not pdf_bytes:
#         return jsonify(ok=False, error="Uploaded PDF is empty."), 400

#     if len(pdf_bytes) > MAX_CV_BYTES:
#         return jsonify(ok=False, error="File exceeds 10 MB."), 400

#     try:
#         text, source = _extract_text_from_pdf(pdf_bytes)
#     except Exception:
#         current_app.logger.exception("CV text extraction failed")
#         return jsonify(ok=False, error="Could not read this PDF."), 422

#     if not text or len(text.strip()) < 20:
#         return jsonify(
#             ok=False,
#             error=(
#                 "Could not read enough text from this PDF. "
#                 "The PDF may be scanned, encrypted, or too low quality. "
#                 "Please fill the form manually."
#             ),
#         ), 422

#     trimmed = text[:12000]

#     current_app.logger.info(
#         "CV extraction started: model=%s source=%s text_length=%s",
#         OLLAMA_MODEL,
#         source,
#         len(text),
#     )

#     payload = {
#         "model": OLLAMA_MODEL,
#         "stream": False,
#         "format": "json",
#         "options": {"temperature": 0.0},
#         "messages": [
#             {
#                 "role": "system",
#                 "content": (
#                     "You are a CV data extraction system. "
#                     "Return only valid JSON. "
#                     "Never return markdown or explanations."
#                 ),
#             },
#             {
#                 "role": "user",
#                 "content": EXTRACT_PROMPT.format(cv_text=trimmed),
#             },
#         ],
#     }

#     try:
#         response = requests.post(
#             OLLAMA_URL,
#             json=payload,
#             timeout=120,
#         )

#         response.raise_for_status()

#         try:
#             ollama_data = response.json()
#         except ValueError as exc:
#             current_app.logger.error(
#                 "Ollama returned non-JSON HTTP response: %s",
#                 response.text[:1000],
#             )
#             raise ValueError(
#                 "Ollama HTTP response is not valid JSON."
#             ) from exc

#         message = ollama_data.get("message")

#         if not isinstance(message, dict):
#             current_app.logger.error(
#                 "Unexpected Ollama response: %s",
#                 ollama_data,
#             )
#             raise ValueError("Ollama response is missing the message object.")

#         content = message.get("content")

#         if not isinstance(content, str) or not content.strip():
#             raise ValueError("Ollama returned empty content.")

#         current_app.logger.info(
#             "Ollama response received: content_length=%s",
#             len(content),
#         )

#         data = _clean_llm_json(content)
#         cleaned = _normalize_extracted_data(data)

#     except requests.HTTPError as exc:
#         http_response = exc.response
#         status_code = (
#             http_response.status_code if http_response is not None else 502
#         )
#         response_text = (
#             http_response.text[:1000]
#             if http_response is not None
#             else str(exc)
#         )

#         current_app.logger.error(
#             "Ollama HTTP error: status=%s url=%s response=%s",
#             status_code,
#             OLLAMA_URL,
#             response_text,
#         )

#         return jsonify(
#             ok=False,
#             error=(
#                 f"Ollama returned HTTP {status_code}. "
#                 "Check OLLAMA_URL, the API endpoint, and the Ollama logs. "
#                 f"Details: {response_text[:300]}"
#             ),
#         ), 502

#     except requests.RequestException as exc:
#         current_app.logger.exception(
#             "Ollama connection/request failed: %s",
#             exc,
#         )

#         return jsonify(
#             ok=False,
#             error=(
#                 "Could not connect to Ollama. "
#                 "Check that Ollama is running at "
#                 "http://127.0.0.1:11434."
#             ),
#         ), 502

#     except ValueError as exc:
#         current_app.logger.exception("Failed to parse Ollama CV response")

#         return jsonify(
#             ok=False,
#             error=f"AI returned invalid data. Please try again. Details: {exc}",
#         ), 502

#     except Exception:
#         current_app.logger.exception("Unexpected CV extraction error")

#         return jsonify(
#             ok=False,
#             error=(
#                 "Unexpected error while extracting the CV. "
#                 "Please check the Flask terminal log."
#             ),
#         ), 500

#     current_app.logger.info(
#         "CV extraction successful: source=%s confidence=%s",
#         source,
#         cleaned.get("confidence"),
#     )

#     return jsonify(
#         ok=True,
#         fields={
#             "name": cleaned.get("name"),
#             "phone": cleaned.get("phone"),
#             "email": cleaned.get("email"),
#             "address": cleaned.get("address"),
#             "nrc": cleaned.get("nrc"),
#             "position": cleaned.get("position"),
#             "channel": "CV Upload",
#             "confidence": cleaned.get("confidence"),
#             "source": source,
#         },
#         preview=trimmed[:300],
#     ), 200



# ============================================================
# EXTRACT CANDIDATE FROM CV - OPENROUTER API
# ============================================================
# ============================================================
# EXTRACT CANDIDATE FROM CV - OPENROUTER API
# ============================================================


@candidate_bp.route("/candidates/extract-cv", methods=["POST"])
@login_required
def extract_candidate_from_cv():
    """
    Extract candidate information from PDF, DOCX and image CVs
    using OpenRouter.

    Supported files:
        PDF, DOCX, JPG, JPEG, PNG, WEBP

    Returns JSON:
        {
            "ok": true,
            "fields": {
                "name": null,
                "phone": null,
                "email": null,
                "nrc": null,
                "address": null,
                "father_name": null,
                "date_of_birth": null,
                "marital_status": null,
                "religion": null,
                "ethnicity": null,
                "height_weight": null,
                "expected_salary": null,
                "education": null,
                "work_experience": null,
                "other_trainings": null,
                "confidence": "high"
            }
        }
    """

    import json as _json
    import re as _re
    import os as _os
    from pathlib import Path as _Path
    from datetime import datetime as _datetime

    # --------------------------------------------------
    # 1. Validate upload
    # --------------------------------------------------

    cv_file = request.files.get("cv_file")

    if not cv_file or not cv_file.filename:
        return jsonify({
            "ok": False,
            "error": "Please upload a CV file."
        }), 400

    allowed_extensions = {
        ".pdf",
        ".docx",
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
    }

    extension = _Path(
        cv_file.filename
    ).suffix.lower()

    if extension not in allowed_extensions:
        return jsonify({
            "ok": False,
            "error": (
                "Unsupported file type. "
                "PDF, DOCX, JPG, JPEG, PNG and WEBP "
                "files are supported."
            )
        }), 400

    # --------------------------------------------------
    # 2. Read uploaded file
    # --------------------------------------------------

    try:
        file_bytes = cv_file.read()

    except Exception:
        current_app.logger.exception(
            "Failed to read uploaded CV"
        )

        return jsonify({
            "ok": False,
            "error": "Could not read the uploaded CV file."
        }), 400

    if not file_bytes:
        return jsonify({
            "ok": False,
            "error": "The uploaded CV file is empty."
        }), 400

    if len(file_bytes) > MAX_CV_BYTES:
        return jsonify({
            "ok": False,
            "error": "CV file must not exceed 10 MB."
        }), 400

    # --------------------------------------------------
    # 3. Extract text according to file type
    #
    # Requires existing helper:
    # _extract_text_from_file(file_bytes, filename)
    # --------------------------------------------------

    try:
        text, source = _extract_text_from_file(
            file_bytes,
            cv_file.filename
        )

    except Exception:
        current_app.logger.exception(
            "CV text extraction failed: file_type=%s",
            extension
        )

        return jsonify({
            "ok": False,
            "error": (
                "Could not extract text from this CV file. "
                "Please upload another file or enter details manually."
            )
        }), 422

    if not text or len(text.strip()) < 20:
        return jsonify({
            "ok": False,
            "error": (
                "Could not read enough text from this CV. "
                "The file may be scanned, encrypted, "
                "or too low quality. "
                "Please upload a clearer CV or fill the form manually."
            )
        }), 422

    # --------------------------------------------------
    # 4. Prepare extracted text
    # --------------------------------------------------

    trimmed = text[:20000]

    if len(text) > 20000:
        trimmed += "\n\n[...truncated...]"

    current_app.logger.info(
        "CV extraction started: "
        "provider=openrouter model=%s file_type=%s "
        "source=%s text_length=%s",
        OPENROUTER_MODEL,
        extension,
        source,
        len(text),
    )

    # --------------------------------------------------
    # 5. Build extraction prompt
    # --------------------------------------------------

    prompt = r"""
You are an expert CV and Resume Information Extraction System.

Your task is to extract candidate information from the CV text.

Return ONLY ONE valid JSON object.

Do NOT return:
- Markdown
- ```json
- ```
- Explanations
- Comments
- Extra text before or after JSON

The JSON MUST contain EXACTLY these keys:

{
    "name": null,
    "phone": null,
    "email": null,
    "nrc": null,
    "address": null,
    "father_name": null,
    "date_of_birth": null,
    "marital_status": null,
    "religion": null,
    "ethnicity": null,
    "height_weight": null,
    "expected_salary": null,
    "education": null,
    "work_experience": null,
    "other_trainings": null,
    "confidence": "medium"
}

EXTRACTION RULES:

1. name
   - Extract the candidate's full name.
   - Do not use company names or job titles.
   - If not found, return null.

2. phone
   - Extract the candidate's phone number.
   - Preserve the original format.
   - If multiple numbers exist, choose the candidate's primary number.
   - If not found, return null.

3. email
   - Extract the candidate's email address.
   - If not found, return null.

4. nrc
   - Extract NRC, National ID, or identification number.
   - Preserve the original format.
   - If not found, return null.

5. address
   - Extract the candidate's full residential address.
   - Do not invent an address.
   - If not found, return null.

6. father_name
   - Extract the candidate's father's name.
   - If not found, return null.

7. date_of_birth
   - Extract the candidate's date of birth.
   - Return in YYYY-MM-DD format.
   - Interpret ambiguous dates as DD/MM/YYYY.
   - If not found, return null.

8. marital_status
   - Extract marital status.
   - Use one of:
     Single, Married, Divorced, Widowed
   - Burmese equivalents are acceptable.
   - If not found, return null.

9. religion
   - Extract religion.
   - Use one of:
     Buddhist, Christian, Muslim, Hindu, Other
   - If not found, return null.

10. ethnicity
    - Extract the candidate's ethnicity or race.
    - If not found, return null.

11. height_weight
    - Extract height and weight.
    - Preserve original units.
    - Example: 5 ft 6 in / 60 kg.
    - If only one is available, extract that value.
    - If not found, return null.

12. expected_salary
    - Extract expected salary.
    - Preserve currency and amount.
    - If not found, return null.

13. education
    - Extract educational qualifications.
    - Include degrees, certificates, schools and universities
      when available.
    - If not found, return null.

14. work_experience
    - Extract all available work experience.
    - Include company name, job title, employment period
      and responsibilities when available.
    - Preserve multiple employment records.
    - If not found, return null.

15. other_trainings
    - Extract training courses, certifications,
      workshops and professional development.
    - If not found, return null.

16. confidence
    - high: Most important information is clearly readable.
    - medium: Some information is missing or uncertain.
    - low: CV is difficult to read or contains very little information.

IMPORTANT:
- Extract ONLY information clearly available in the CV.
- Never guess or invent missing information.
- Use null for missing values.
- Preserve meaningful line breaks in long text fields.
- Do not confuse company names with candidate names.
- Do not confuse previous job titles with candidate names.
- Do not omit any required JSON keys.
- Output must be valid JSON parseable by json.loads().

CV TEXT:
----------------
""" + trimmed + r"""
----------------

Return ONLY the JSON object.
"""

    # --------------------------------------------------
    # 6. Validate OpenRouter configuration
    # --------------------------------------------------

    openrouter_url = (
        OPENROUTER_URL or ""
    ).strip()

    openrouter_key = (
        OPENROUTER_API_KEY or ""
    ).strip()

    openrouter_model = (
        OPENROUTER_MODEL or ""
    ).strip()

    if not openrouter_url:
        return jsonify({
            "ok": False,
            "error": "OPENROUTER_URL is not configured."
        }), 500

    if not openrouter_key:
        return jsonify({
            "ok": False,
            "error": (
                "OPENROUTER_API_KEY is missing. "
                "Set it in your environment or .env file."
            )
        }), 500

    if not openrouter_model:
        return jsonify({
            "ok": False,
            "error": "OPENROUTER_MODEL is not configured."
        }), 500

    # --------------------------------------------------
    # 7. Build OpenRouter payload
    # --------------------------------------------------

    payload = {
        "model": openrouter_model,

        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an expert CV data extraction system. "
                    "Extract all requested candidate information. "
                    "Return only one valid JSON object. "
                    "Never return Markdown, code fences or explanations. "
                    "Never invent missing information."
                ),
            },
            {
                "role": "user",
                "content": prompt,
            },
        ],

        "temperature": 0.0,

        "max_tokens": 2500,

        "response_format": {
            "type": "json_object"
        },
    }

    headers = {
        "Authorization": f"Bearer {openrouter_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "HTTP-Referer": request.host_url.rstrip("/"),
        "X-Title": "Recruitment Candidate CV Extract",
    }

    openrouter_timeout = int(
        _os.getenv("OPENROUTER_TIMEOUT", "120")
    )

    # --------------------------------------------------
    # 8. Call OpenRouter
    # --------------------------------------------------

    try:
        response = requests.post(
            openrouter_url,
            headers=headers,
            json=payload,
            timeout=openrouter_timeout,
        )

        response.raise_for_status()

        result = response.json()

    except requests.exceptions.Timeout:
        current_app.logger.error(
            "OpenRouter request timed out after %ss",
            openrouter_timeout,
        )

        return jsonify({
            "ok": False,
            "error": (
                "The AI model took too long to respond. "
                "Try a shorter CV or try again later."
            )
        }), 504

    except requests.exceptions.HTTPError as exc:
        http_response = exc.response

        status_code = (
            http_response.status_code
            if http_response is not None
            else 502
        )

        response_text = (
            http_response.text[:500]
            if http_response is not None
            else str(exc)
        )

        current_app.logger.error(
            "OpenRouter HTTP error: status=%s response=%s",
            status_code,
            response_text,
        )

        return jsonify({
            "ok": False,
            "error": (
                f"OpenRouter returned HTTP {status_code}. "
                f"Details: {response_text}"
            )
        }), 502

    except requests.exceptions.RequestException as exc:
        current_app.logger.exception(
            "OpenRouter request failed: %s",
            exc
        )

        return jsonify({
            "ok": False,
            "error": (
                "Could not connect to OpenRouter. "
                "Check your network connection and API key."
            )
        }), 502

    except Exception:
        current_app.logger.exception(
            "Unexpected error calling OpenRouter"
        )

        return jsonify({
            "ok": False,
            "error": "AI service error. Check the server log."
        }), 500

    # --------------------------------------------------
    # 9. Extract content from OpenRouter response
    # --------------------------------------------------

    raw_text = ""

    try:
        choices = result.get("choices") or []

        if not choices:
            current_app.logger.warning(
                "OpenRouter returned no choices: %s",
                str(result)[:500],
            )

            return jsonify({
                "ok": False,
                "error": "The AI model returned an empty response."
            }), 500

        message = choices[0].get("message") or {}

        raw_text = (
            message.get("content") or ""
        ).strip()

    except Exception:
        current_app.logger.exception(
            "Failed to parse OpenRouter response structure"
        )

        return jsonify({
            "ok": False,
            "error": "Unexpected AI response format."
        }), 500

    if not raw_text:
        return jsonify({
            "ok": False,
            "error": "The AI model returned an empty response."
        }), 500

    # --------------------------------------------------
    # 10. Parse JSON response
    # --------------------------------------------------

    parsed = None

    try:
        parsed = _clean_llm_json(raw_text)

    except ValueError:
        json_match = _re.search(
            r"\{[\s\S]*\}",
            raw_text
        )

        if json_match:
            try:
                parsed = _json.loads(
                    json_match.group(0)
                )

            except _json.JSONDecodeError:
                parsed = None

        if not isinstance(parsed, dict):
            current_app.logger.warning(
                "OpenRouter returned non-JSON: %s",
                raw_text[:1000],
            )

            return jsonify({
                "ok": False,
                "error": (
                    "The AI model did not return valid JSON. "
                    "Try again or enter details manually."
                )
            }), 500

    if not isinstance(parsed, dict):
        return jsonify({
            "ok": False,
            "error": (
                "The AI model did not return valid JSON. "
                "Try again or enter details manually."
            )
        }), 500

    # --------------------------------------------------
    # 11. Clean extracted values
    # --------------------------------------------------

    def _clean(value, max_len=None):

        if value is None:
            return None

        if isinstance(value, (dict, list)):
            return None

        value = str(value).strip()

        if value.lower() in (
            "",
            "null",
            "none",
            "n/a",
            "na",
            "-",
        ):
            return None

        if max_len and len(value) > max_len:
            value = value[:max_len]

        return value

    # --------------------------------------------------
    # 12. Normalize marital status
    # --------------------------------------------------

    def _normalize_marital(value):

        if not value:
            return None

        value = str(value).strip().lower()

        if value in (
            "single",
            "unmarried",
            "s",
            "မရှိ",
        ):
            return "မရှိ"

        if value in (
            "married",
            "m",
            "ရှိ",
        ):
            return "ရှိ"

        if value in (
            "divorced",
            "d",
            "widowed",
            "w",
        ):
            return "မရှိ"

        return None

    # --------------------------------------------------
    # 13. Normalize religion
    # --------------------------------------------------

    def _normalize_religion(value):

        if not value:
            return None

        value = str(value).strip().lower()

        if "budd" in value or "ဗုဒ္ဓ" in value:
            return "ဗုဒ္ဓဘာသာ"

        if "christ" in value or "ခရစ်" in value:
            return "ခရစ်ယာန်"

        if (
            "islam" in value
            or "muslim" in value
            or "အစ္စလာမ်" in value
        ):
            return "အစ္စလာမ်"

        if "hindu" in value or "ဟိန္ဒူ" in value:
            return "ဟိန္ဒူ"

        if value in ("other", "others", "အခြား"):
            return "အခြား"

        return None

    # --------------------------------------------------
    # 14. Normalize date of birth
    # --------------------------------------------------

    def _normalize_date(value):

        if not value:
            return None

        value = str(value).strip()

        formats = (
            "%Y-%m-%d",
            "%d/%m/%Y",
            "%d-%m-%Y",
            "%d %B %Y",
            "%d %b %Y",
            "%B %d, %Y",
            "%b %d, %Y",
        )

        for date_format in formats:
            try:
                parsed_date = _datetime.strptime(
                    value,
                    date_format
                )

                return parsed_date.strftime(
                    "%Y-%m-%d"
                )

            except ValueError:
                continue

        return None

    # --------------------------------------------------
    # 15. Build normalized fields
    # --------------------------------------------------

    fields = {
        "name": _clean(
            parsed.get("name"),
            150
        ),

        "phone": _clean(
            parsed.get("phone"),
            30
        ),

        "email": _clean(
            parsed.get("email"),
            255
        ),

        "nrc": _clean(
            parsed.get("nrc"),
            50
        ),

        "address": _clean(
            parsed.get("address"),
            5000
        ),

        "father_name": _clean(
            parsed.get("father_name"),
            150
        ),

        "date_of_birth": _normalize_date(
            parsed.get("date_of_birth")
        ),

        "marital_status": _normalize_marital(
            parsed.get("marital_status")
        ),

        "religion": _normalize_religion(
            parsed.get("religion")
        ),

        "ethnicity": _clean(
            parsed.get("ethnicity"),
            100
        ),

        "height_weight": _clean(
            parsed.get("height_weight"),
            100
        ),

        "expected_salary": _clean(
            parsed.get("expected_salary"),
            100
        ),

        "education": _clean(
            parsed.get("education"),
            255
        ),

        "work_experience": _clean(
            parsed.get("work_experience"),
            10000
        ),

        "other_trainings": _clean(
            parsed.get("other_trainings"),
            10000
        ),

        "confidence": (
            str(
                parsed.get("confidence") or "medium"
            ).strip().lower()
        ),
    }

    # --------------------------------------------------
    # 16. Validate confidence
    # --------------------------------------------------

    if fields["confidence"] not in (
        "high",
        "medium",
        "low",
    ):
        fields["confidence"] = "medium"

    # --------------------------------------------------
    # 17. Log extraction result
    # --------------------------------------------------

    current_app.logger.info(
        "CV extraction complete: "
        "provider=openrouter user_id=%s "
        "file_type=%s source=%s fields=%s",
        session.get("user_id"),
        extension,
        source,
        {
            key: bool(value)
            for key, value in fields.items()
            if key != "confidence"
        },
    )

    # --------------------------------------------------
    # 18. Return JSON
    # --------------------------------------------------

    return jsonify({
        "ok": True,
        "fields": fields,
    }), 200
