# app/api_routes.py
"""
Public API routes for external projects.

All endpoints under /api/ are defined here.
"""

from flask import (
    Blueprint,
    request,
    jsonify,
    current_app,
)
import os
import hmac
from datetime import datetime

from app.db import get_connection
from app.candidate_routes import (
    validate_phone,
    validate_email,
    rows_as_dicts,
    save_upload,
    get_upload_root,
)


# ============================================================
# API CV EXTRACTION HELPERS
# ============================================================

import io
import json
import re
import requests

from PIL import Image
import pytesseract
import pymupdf

from pdf2image import convert_from_bytes
from docx import Document

import shutil

# Tesseract OCR executable path
if os.name == "nt":
    # Windows Local Development
    pytesseract.pytesseract.tesseract_cmd = (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    )
else:
    # Linux Production Server
    pytesseract.pytesseract.tesseract_cmd = (
        shutil.which("tesseract") or "/usr/bin/tesseract"
    )

# Tesseract language data directory
if os.name != "nt":
    os.environ["TESSDATA_PREFIX"] = (
        "/usr/share/tesseract-ocr/5/tessdata"
    )

MAX_API_CV_SIZE = 10 * 1024 * 1024


def _api_ocr_language():
    """
    Use Burmese OCR language if Tesseract has mya traineddata.
    """
    try:
        languages = pytesseract.get_languages(config="")
        if "mya" in languages:
            return "eng+mya"
    except Exception:
        pass

    return "eng"


def _api_extract_pdf_text(file_bytes):
    """
    Extract PDF text.
    1. Try PDF text layer.
    2. If text is empty, use OCR.
    """

    text_parts = []

    try:
        pdf = pymupdf.open(
            stream=file_bytes,
            filetype="pdf"
        )

        for page in pdf:
            page_text = page.get_text("text")
            if page_text:
                text_parts.append(page_text)

        pdf.close()

    except Exception:
        current_app.logger.exception(
            "API PDF text extraction failed"
        )

    extracted_text = "\n".join(text_parts).strip()

    if len(extracted_text) >= 30:
        return extracted_text

    # OCR fallback for scanned PDF
    try:
        images = convert_from_bytes(
            file_bytes,
            dpi=250
        )

        ocr_parts = []

        for image in images:
            page_text = pytesseract.image_to_string(
                image,
                lang=_api_ocr_language()
            )

            if page_text:
                ocr_parts.append(page_text)

        return "\n".join(ocr_parts).strip()

    except Exception:
        current_app.logger.exception(
            "API PDF OCR failed"
        )
        return extracted_text


def _api_extract_docx_text(file_bytes):
    """
    Extract paragraphs and tables from DOCX.
    """

    document = Document(
        io.BytesIO(file_bytes)
    )

    text_parts = []

    for paragraph in document.paragraphs:
        value = paragraph.text.strip()

        if value:
            text_parts.append(value)

    for table in document.tables:
        for row in table.rows:
            values = []

            for cell in row.cells:
                value = cell.text.strip()

                if value:
                    values.append(value)

            if values:
                text_parts.append(" | ".join(values))

    return "\n".join(text_parts).strip()


def _api_extract_image_text(file_bytes):
    """
    Extract text from JPG, JPEG, PNG and WEBP images.
    """

    image = Image.open(
        io.BytesIO(file_bytes)
    )

    image = image.convert("RGB")

    return pytesseract.image_to_string(
        image,
        lang=_api_ocr_language()
    ).strip()


def _api_extract_cv_text(file_bytes, filename):
    """
    Detect file extension and extract text.
    """

    extension = (
        filename.rsplit(".", 1)[-1].lower()
        if "." in filename
        else ""
    )

    if extension == "pdf":
        return _api_extract_pdf_text(file_bytes)

    if extension == "docx":
        return _api_extract_docx_text(file_bytes)

    if extension in ("jpg", "jpeg", "png", "webp"):
        return _api_extract_image_text(file_bytes)

    raise ValueError(
        "Unsupported CV file. Use PDF, DOCX, JPG, JPEG, PNG or WEBP."
    )


def _api_clean_ai_json(raw):
    """
    Clean AI response and parse JSON.
    """

    raw = (raw or "").strip()

    raw = re.sub(
        r"^```(?:json)?\s*",
        "",
        raw,
        flags=re.IGNORECASE
    )

    raw = re.sub(
        r"\s*```$",
        "",
        raw
    )

    try:
        return json.loads(raw)
    except Exception:
        pass

    start = raw.find("{")
    end = raw.rfind("}")

    if start >= 0 and end > start:
        try:
            return json.loads(
                raw[start:end + 1]
            )
        except Exception:
            pass

    raise ValueError(
        "AI returned invalid JSON."
    )



def _api_extract_candidate_from_cv(cv_text):
    """
    Extract candidate information using OpenRouter.
    Return extracted candidate data as a dictionary.
    """

    if not cv_text or len(cv_text.strip()) < 10:
        raise ValueError(
            "Could not extract readable text from CV."
        )

    api_key = (
        current_app.config.get("OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
    )

    model = (
        current_app.config.get("OPENROUTER_MODEL")
        or os.getenv("OPENROUTER_MODEL")
        or "google/gemma-4-31b-it"
    )

    api_url = (
        current_app.config.get("OPENROUTER_URL")
        or os.getenv("OPENROUTER_URL")
        or "https://openrouter.ai/api/v1/chat/completions"
    )

    if not api_key:
        raise ValueError(
            "OPENROUTER_API_KEY is not configured."
        )

    prompt = f"""
You are an expert recruitment CV information extraction system.

Extract candidate information from the CV text below.

Return ONLY valid JSON.
Do not include markdown.
Do not add explanations.
Use null when information is not available.
Do not invent information.

Required JSON structure:

{{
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
    "position": null
}}

Rules:
- date_of_birth must be YYYY-MM-DD when identifiable.
- phone must be the candidate's phone number.
- name must be the candidate's full name.
- education should summarize educational qualifications.
- work_experience should summarize employment history.
- other_trainings should summarize certificates and training.
- position should identify the candidate's desired or applied job position.
- Do not confuse employer phone numbers with candidate phone numbers.
- Do not guess missing values.
- Extract all available information from the CV.

CV TEXT:
{cv_text[:30000]}
"""

    response = requests.post(
        api_url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": request.url_root,
            "X-Title": "PRO1 Recruitment Candidate Tracking System",
        },
        json={
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            "temperature": 0.1,
        },
        timeout=120
    )

    if response.status_code != 200:

        current_app.logger.error(
            "OpenRouter API error: status=%s response=%s",
            response.status_code,
            response.text[:2000]
        )

        raise ValueError(
            "CV information extraction failed. Please check AI API configuration."
        )

    result = response.json()

    try:
        raw_content = (
            result["choices"][0]["message"]["content"]
        )

    except (KeyError, IndexError, TypeError):

        raise ValueError(
            "Invalid AI response."
        )

    if isinstance(raw_content, list):

        raw_content = "".join(
            item.get("text", "")
            for item in raw_content
            if isinstance(item, dict)
        )

    fields = _api_clean_ai_json(
        raw_content
    )

    if not isinstance(fields, dict):

        raise ValueError(
            "AI extraction result must be a JSON object."
        )

    # Make sure all expected fields exist.
    expected_fields = [
        "name",
        "phone",
        "email",
        "nrc",
        "address",
        "father_name",
        "date_of_birth",
        "marital_status",
        "religion",
        "ethnicity",
        "height_weight",
        "expected_salary",
        "education",
        "work_experience",
        "other_trainings",
        "position",
    ]

    normalized_fields = {}

    for key in expected_fields:

        value = fields.get(key)

        if value is None:
            normalized_fields[key] = None

        elif isinstance(value, (dict, list)):
            normalized_fields[key] = json.dumps(
                value,
                ensure_ascii=False
            )

        else:
            value = str(value).strip()

            if value.lower() in ("", "null", "none", "n/a"):
                value = None

            normalized_fields[key] = value

    return normalized_fields


def _api_cv_value(fields, key, max_len=None):
    """
    Convert extracted AI values to nullable strings.
    """

    value = fields.get(key)

    if value is None:
        return None

    if isinstance(value, (dict, list)):
        value = json.dumps(
            value,
            ensure_ascii=False
        )

    value = str(value).strip()

    if not value or value.lower() in (
        "null",
        "none",
        "n/a",
        "not available",
        "not specified"
    ):
        return None

    if max_len:
        value = value[:max_len]

    return value


def _api_parse_date(value):
    """
    Convert AI date to Python date.
    """

    if not value:
        return None

    value = str(value).strip()

    for date_format in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(
                value,
                date_format
            ).date()
        except ValueError:
            continue

    return None


# ============================================================
# CONSTANTS
# ============================================================
# API ကနေ ဝင်လာတဲ့ candidate တိုင်းအတွက် channel
API_CHANNEL_NAME = "Candidate Survey"


# ============================================================
# BLUEPRINT — url_prefix မထည့်
# ============================================================
api_bp = Blueprint("api", __name__)


# ============================================================
# HELPER: API KEY VERIFICATION
# ============================================================
def _verify_api_key():
    """
    Validate X-API-Key header against CANDIDATE_API_KEY in .env.

    Returns (True, None) if valid,
    or (False, (json_response, status_code)) if not.
    """
    raw_key = (request.headers.get("X-API-Key") or "").strip()

    if not raw_key:
        return False, (
            jsonify({
                "success": False,
                "error": "Missing X-API-Key header.",
            }),
            401,
        )

    env_keys_raw = os.getenv("CANDIDATE_API_KEY", "").strip()

    if not env_keys_raw:
        current_app.logger.error(
            "CANDIDATE_API_KEY is not set in environment."
        )
        return False, (
            jsonify({
                "success": False,
                "error": "API is not configured.",
            }),
            500,
        )

    valid_keys = [
        k.strip() for k in env_keys_raw.split(",") if k.strip()
    ]

    is_valid = any(
        hmac.compare_digest(raw_key, valid_key)
        for valid_key in valid_keys
    )

    if not is_valid:
        current_app.logger.warning(
            "API auth failed: invalid key (ip=%s)",
            request.remote_addr,
        )
        return False, (
            jsonify({
                "success": False,
                "error": "Invalid API key.",
            }),
            401,
        )

    return True, None



# ============================================================
# POST /api/candidates/add
# ============================================================


@api_bp.route("/api/candidates/add", methods=["POST"])
def api_add_candidate():

    """
    External API to create a candidate.

    JSON:
        Content-Type: application/json

    CV:
        Content-Type: multipart/form-data
        File field: cv_file (also accepts cv or file)

    Header:
        X-API-Key: <key>

    JSON mode:
        Channel = Candidate Survey

    CV mode:
        Channel = CV from Survey

    CV extraction failure:
        Candidate can still be inserted using submitted fields.
    """

    # --------------------------------------------------
    # 1. API key
    # --------------------------------------------------

    ok, error_response = _verify_api_key()

    if not ok:
        return error_response

    # --------------------------------------------------
    # 2. Request mode
    # --------------------------------------------------

    is_multipart = (
        request.mimetype == "multipart/form-data"
    )

    is_cv_mode = False
    cv_file = None

    if is_multipart:

        data = request.form.to_dict()

        cv_file = (
            request.files.get("cv_file")
            or request.files.get("cv")
            or request.files.get("file")
        )

        is_cv_mode = bool(
            cv_file and cv_file.filename
        )

    elif request.is_json:

        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):

            return jsonify({
                "success": False,
                "message": "Candidate registered failed.",
                "error": "JSON body must be an object."
            }), 400

    else:

        return jsonify({
            "success": False,
            "message": "Candidate registered failed.",
            "error": (
                "Content-Type must be application/json "
                "or multipart/form-data."
            )
        }), 400

    # --------------------------------------------------
    # 3. Common field helpers
    # --------------------------------------------------

    def _s(key, max_len=None):

        value = data.get(key)

        if value is None:
            return None

        value = str(value).strip()

        if not value:
            return None

        if max_len and len(value) > max_len:
            value = value[:max_len]

        return value

    def _int_or_none(key):

        value = data.get(key)

        if value is None or value == "":
            return None

        try:
            return int(value)

        except (TypeError, ValueError):
            return "INVALID"

    # --------------------------------------------------
    # 4. CV extraction
    # --------------------------------------------------

    extracted_fields = {}

    cv_extraction_success = False

    cv_extraction_error = None

    cv_text = None

    saved_cv_path = None

    if is_cv_mode:

        original_filename = cv_file.filename

        extension = (
            original_filename.rsplit(".", 1)[-1].lower()
            if "." in original_filename
            else ""
        )

        allowed_extensions = (
            "pdf",
            "docx",
            "jpg",
            "jpeg",
            "png",
            "webp",
        )

        # Invalid file type must be rejected.
        if extension not in allowed_extensions:

            return jsonify({
                "success": False,
                "message": "Candidate registered failed.",
                "error": (
                    "PDF, DOCX, JPG, JPEG, PNG "
                    "and WEBP files only."
                )
            }), 400

        # File size validation.
        cv_file.stream.seek(0, 2)

        file_size = cv_file.stream.tell()

        cv_file.stream.seek(0)

        if file_size <= 0:

            return jsonify({
                "success": False,
                "message": "Candidate registered failed.",
                "error": "CV file is empty."
            }), 400

        if file_size > MAX_API_CV_SIZE:

            return jsonify({
                "success": False,
                "message": "Candidate registered failed.",
                "error": "CV file size must be 10 MB or less."
            }), 400

        # ----------------------------------------------
        # Try to extract CV information.
        # Extraction failure will NOT stop insertion.
        # ----------------------------------------------

        try:

            file_bytes = cv_file.read()

            cv_text = _api_extract_cv_text(
                file_bytes,
                original_filename
            )

            if not cv_text or len(cv_text.strip()) < 10:

                raise ValueError(
                    "Could not read text from uploaded CV."
                )

            extracted_fields = (
                _api_extract_candidate_from_cv(cv_text)
            )

            if not isinstance(extracted_fields, dict):

                raise ValueError(
                    "Invalid CV extraction result."
                )

            # Check if AI extracted at least one usable value.
            usable_values = [
                value
                for value in extracted_fields.values()
                if value is not None
                and str(value).strip().lower()
                not in ("", "null", "none", "n/a")
            ]

            if not usable_values:

                raise ValueError(
                    "AI could not identify candidate information."
                )

            cv_extraction_success = True

            current_app.logger.info(
                "CV extraction successful. Fields: %s",
                [
                    key
                    for key, value in extracted_fields.items()
                    if value is not None and str(value).strip()
                ]
            )

        except Exception as exc:

            # Do not return error here.
            # Continue candidate insertion.

            extracted_fields = {}

            cv_extraction_success = False

            cv_extraction_error = str(exc)

            current_app.logger.exception(
                "API CV extraction failed. "
                "Continuing candidate insertion."
            )

    # --------------------------------------------------
    # 5. Candidate fields
    # --------------------------------------------------

    if is_cv_mode:

        # Submitted form values take priority.
        # Otherwise use AI extracted values.

        def _cv_or_form(key, max_len=None):

            form_value = _s(
                key,
                max_len
            )

            if form_value is not None:
                return form_value

            return _api_cv_value(
                extracted_fields,
                key,
                max_len
            )

        name = _cv_or_form("name", 150)

        phone = _cv_or_form("phone", 30)

        email = _cv_or_form("email", 255)

        address = _cv_or_form("address", 5000)

        nrc = _cv_or_form("nrc", 50)

        father_name = _cv_or_form("father_name", 150)

        expected_salary = _cv_or_form("expected_salary", 100)

        work_experience = _cv_or_form(
            "work_experience",
            10000
        )

        other_trainings = _cv_or_form(
            "other_trainings",
            10000
        )

        education = _cv_or_form(
            "education",
            255
        )

        height_weight = _cv_or_form(
            "height_weight",
            100
        )

        marital_status = _cv_or_form(
            "marital_status",
            30
        )

        religion = _cv_or_form(
            "religion",
            100
        )

        ethnicity = _cv_or_form(
            "ethnicity",
            100
        )

        additional_data = _s(
            "additional_data",
            10000
        )

        date_of_birth_raw = _cv_or_form(
            "date_of_birth",
            30
        )

    else:

        name = _s("name", 150)

        phone = _s("phone", 30)

        email = _s("email", 255)

        address = _s("address", 5000)

        nrc = _s("nrc", 50)

        father_name = _s("father_name", 150)

        expected_salary = _s("expected_salary", 100)

        work_experience = _s("work_experience", 10000)

        other_trainings = _s("other_trainings", 10000)

        education = _s("education", 255)

        height_weight = _s("height_weight", 100)

        marital_status = _s("marital_status", 30)

        religion = _s("religion", 100)

        ethnicity = _s("ethnicity", 100)

        additional_data = _s(
            "additional_data",
            10000
        )

        date_of_birth_raw = _s(
            "date_of_birth",
            30
        )

    profile_image_path = _s(
        "profile_image_path",
        500
    )

    other_attachment_path = _s(
        "other_attachment_path",
        500
    )

    department_id = _int_or_none(
        "department_id"
    )

    branch_id = _int_or_none(
        "branch_id"
    )

    position_id = _int_or_none(
        "position_id"
    )

    # --------------------------------------------------
    # 6. Channel
    # --------------------------------------------------

    if is_cv_mode:
        channel = "CV from Survey"

    else:
        channel = API_CHANNEL_NAME

    # --------------------------------------------------
    # 7. Position
    # --------------------------------------------------

    position_name_raw = (
        _s("position", 150)
        or _s("position_name", 150)
    )

    if is_cv_mode and not position_name_raw:

        position_name_raw = _api_cv_value(
            extracted_fields,
            "position",
            150
        )

    final_position_name = (
        position_name_raw or None
    )

    # Keep existing API behavior.
    # Position is saved as text.
    final_position_id = None

    # --------------------------------------------------
    # 8. Validation
    # --------------------------------------------------

    errors = []

    if not name:
        errors.append("name is required.")

    if not phone:
        errors.append("phone is required.")

    elif not validate_phone(phone):

        errors.append(
            "phone must contain 7-15 digits."
        )

    if email and not validate_email(email):
        errors.append("email is invalid.")

    if department_id == "INVALID":

        errors.append(
            "department_id must be an integer."
        )

        department_id = None

    if branch_id == "INVALID":

        errors.append(
            "branch_id must be an integer."
        )

        branch_id = None

    if position_id == "INVALID":

        errors.append(
            "position_id must be an integer."
        )

        position_id = None

    # Date parsing.
    date_of_birth = None

    if date_of_birth_raw:

        if is_cv_mode:

            date_of_birth = _api_parse_date(
                date_of_birth_raw
            )

            if date_of_birth is None:

                current_app.logger.warning(
                    "Could not parse extracted DOB: %s",
                    date_of_birth_raw
                )

        else:

            try:

                date_of_birth = datetime.strptime(
                    date_of_birth_raw,
                    "%Y-%m-%d"
                ).date()

            except ValueError:

                errors.append(
                    "date_of_birth must be YYYY-MM-DD."
                )

    if errors:

        return jsonify({
            "success": False,
            "message": "Candidate registered failed.",
            "error": "; ".join(errors)
        }), 400

    # --------------------------------------------------
    # 9. Prepare response data
    # --------------------------------------------------

    def _json_value(value):

        if value is None:
            return None

        if hasattr(value, "isoformat"):
            return value.isoformat()

        return value

    # AI extracted data only.
    # This does not include manually submitted overrides.

    extracted_data_response = {
        key: value
        for key, value in extracted_fields.items()
    }

    # --------------------------------------------------
    # 10. Database
    # --------------------------------------------------

    conn = get_connection()

    try:

        with conn.cursor() as cur:

            # --------------------------------------------
            # Branch validation
            # --------------------------------------------

            if branch_id is not None:

                cur.execute(
                    """
                    SELECT id
                    FROM public.branches
                    WHERE id = %s
                      AND is_active = TRUE
                    """,
                    (branch_id,)
                )

                if cur.fetchone() is None:

                    errors.append(
                        "Branch not found or inactive."
                    )

            # --------------------------------------------
            # Department validation
            # --------------------------------------------

            if department_id is not None:

                if branch_id is not None:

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
                            branch_id
                        )
                    )

                else:

                    cur.execute(
                        """
                        SELECT id
                        FROM public.departments
                        WHERE id = %s
                          AND is_active = TRUE
                        """,
                        (department_id,)
                    )

                if cur.fetchone() is None:

                    errors.append(
                        "Department not found, inactive, "
                        "or not in the given branch."
                    )

            if errors:

                conn.rollback()

                return jsonify({
                    "success": False,
                    "message": "Candidate registered failed.",
                    "error": "; ".join(errors)
                }), 400

            # --------------------------------------------
            # Duplicate check
            # --------------------------------------------

            phone_digits = "".join(
                c for c in phone
                if c.isdigit()
            )

            normalized_email = (
                email.strip().lower()
                if email
                else None
            )

            cur.execute(
                """
                SELECT
                    BOOL_OR(
                        regexp_replace(
                            phone,
                            '[^0-9]',
                            '',
                            'g'
                        ) = %s
                    ) AS phone_exists,

                    BOOL_OR(
                        LOWER(TRIM(email)) = %s
                    ) AS email_exists

                FROM public.candidates

                WHERE deleted_at IS NULL

                  AND (
                    regexp_replace(
                        phone,
                        '[^0-9]',
                        '',
                        'g'
                    ) = %s

                    OR LOWER(TRIM(email)) = %s
                  )
                """,
                (
                    phone_digits,
                    normalized_email,
                    phone_digits,
                    normalized_email
                )
            )

            dup_row = cur.fetchone()

            phone_exists = (
                bool(dup_row[0])
                if dup_row else False
            )

            email_exists = (
                bool(dup_row[1])
                if dup_row else False
            )

            if phone_exists or email_exists:

                cur.execute(
                    """
                    SELECT
                        id,
                        name,
                        phone,
                        email,
                        status

                    FROM public.candidates

                    WHERE deleted_at IS NULL

                      AND (
                        regexp_replace(
                            phone,
                            '[^0-9]',
                            '',
                            'g'
                        ) = %s

                        OR LOWER(TRIM(email)) = %s
                      )

                    ORDER BY id DESC
                    LIMIT 5
                    """,
                    (
                        phone_digits,
                        normalized_email
                    )
                )

                dup_rows = rows_as_dicts(cur)

                duplicate_messages = []

                if phone_exists:

                    duplicate_messages.append(
                        "phone already registered"
                    )

                if email_exists:

                    duplicate_messages.append(
                        "email already registered"
                    )

                conn.rollback()

                return jsonify({
                    "success": False,
                    "message": "Candidate registered failed.",
                    "error": (
                        "Candidate already exists ("
                        + "; ".join(duplicate_messages)
                        + ")."
                    ),
                    "duplicate": True,
                    "duplicate_candidates": dup_rows
                }), 409

            # --------------------------------------------
            # Save original CV file
            # --------------------------------------------

            cv_file_path = _s(
                "cv_file_path",
                500
            )

            if is_cv_mode:

                saved_cv_path = save_upload(
                    cv_file,
                    "cv"
                )

                cv_file_path = saved_cv_path

            # --------------------------------------------
            # Insert candidate
            # --------------------------------------------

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

                    position,
                    position_id,
                    channel,

                    additional_data,

                    department_id,
                    branch_id,

                    cv_file_path,
                    other_attachment_path,
                    profile_image_path,

                    status,
                    created_by,
                    updated_by
                )

                VALUES (

                    %s, %s, %s, %s, %s,

                    %s, %s, %s, %s, %s, %s,

                    %s, %s, %s,

                    %s,

                    %s, %s, %s,

                    %s,

                    %s, %s,

                    %s, %s, %s,

                    'applied', NULL, NULL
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

                    final_position_name,
                    final_position_id,
                    channel,

                    additional_data,

                    department_id,
                    branch_id,

                    cv_file_path,
                    other_attachment_path,
                    profile_image_path
                )
            )

            new_id = cur.fetchone()[0]

            # --------------------------------------------
            # Status history
            # --------------------------------------------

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
                    NULL,
                    'applied',

                    'status_change',
                    NULL,

                    %s,
                    'api',
                    %s
                )
                """,
                (
                    new_id,
                    "API Client",
                    (
                        "Created From Candidate Survey "
                        f"(channel={channel})"
                    )
                )
            )

        conn.commit()

    except ValueError as exc:

        conn.rollback()

        if saved_cv_path:

            try:

                upload_root = get_upload_root()

                saved_file = upload_root / saved_cv_path

                if saved_file.exists():
                    saved_file.unlink()

            except Exception:

                current_app.logger.exception(
                    "Could not remove saved CV after failure"
                )

        return jsonify({
            "success": False,
            "message": "Candidate registered failed.",
            "error": str(exc)
        }), 400

    except Exception:

        conn.rollback()

        if saved_cv_path:

            try:

                upload_root = get_upload_root()

                saved_file = upload_root / saved_cv_path

                if saved_file.exists():
                    saved_file.unlink()

            except Exception:

                current_app.logger.exception(
                    "Could not remove saved CV after DB failure"
                )

        current_app.logger.exception(
            "API candidate insert failed"
        )

        return jsonify({
            "success": False,
            "message": "Candidate registered failed.",
            "error": "Could not save candidate. Check server log."
        }), 500

    finally:

        conn.close()

    # --------------------------------------------------
    # 11. Log
    # --------------------------------------------------

    current_app.logger.info(
        "API candidate created: "
        "id=%s dept=%s branch=%s pos=%s "
        "channel=%s cv_mode=%s extraction=%s ip=%s",

        new_id,
        department_id,
        branch_id,
        final_position_id,
        channel,
        is_cv_mode,
        cv_extraction_success,
        request.remote_addr
    )

    # --------------------------------------------------
    # 12. Final saved data
    # --------------------------------------------------

    saved_data = {

        "candidate_id": new_id,

        "name": name,
        "phone": phone,
        "email": email,

        "address": address,
        "nrc": nrc,
        "father_name": father_name,

        "date_of_birth": _json_value(date_of_birth),

        "marital_status": marital_status,
        "religion": religion,
        "ethnicity": ethnicity,

        "height_weight": height_weight,
        "expected_salary": expected_salary,

        "education": education,
        "work_experience": work_experience,
        "other_trainings": other_trainings,

        "position": final_position_name,
        "position_id": final_position_id,

        "department_id": department_id,
        "branch_id": branch_id,

        "channel": channel,

        "additional_data": additional_data,

        "cv_file_path": cv_file_path,

        "other_attachment_path": other_attachment_path,

        "profile_image_path": profile_image_path,

        "status": "applied"
    }

    # --------------------------------------------------
    # 13. Success response
    # --------------------------------------------------

    return jsonify({

        "success": True,

        "message": "Candidate registered successfully",

        "data": {

            "candidate_id": new_id,

            "channel": channel,

            "department_id": department_id,

            "branch_id": branch_id,

            "position_id": final_position_id,

            "position_name": final_position_name
        },

        "cv_extraction": {

            "attempted": is_cv_mode,

            "success": cv_extraction_success,

            "message": (
                "CV information extracted successfully."
                if cv_extraction_success
                else (
                    cv_extraction_error
                    if cv_extraction_error
                    else "CV extraction was not performed."
                )
            ),

            "extracted_data": extracted_data_response
        },

        "saved_data": saved_data

    }), 201


