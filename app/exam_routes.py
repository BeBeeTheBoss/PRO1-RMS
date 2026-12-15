import os
import json
import hashlib
import secrets
import random
from datetime import datetime, timedelta, date
from decimal import Decimal
from app.routes import login_required
from werkzeug.exceptions import HTTPException
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    session, flash, abort, jsonify, current_app
)
from werkzeug.utils import secure_filename
from psycopg2.extras import RealDictCursor, Json

from functools import wraps
from app.db import get_connection

exam_bp = Blueprint("exam", __name__)


ALLOWED_ROLES = {"super_admin", "department_head"}


def _db():
    return get_connection()


def _dict_cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def _logged_in():
    return bool(session.get("user_id"))

def super_admin_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("main.login"))

        if session.get("role") != "super_admin":
            abort(403)

        return view(*args, **kwargs)

    return wrapped_view


def _require_login():
    if not _logged_in():
        return redirect(url_for("main.login"))
    return None


def _require_exam_role():
    if not _logged_in():
        return redirect(url_for("main.login"))
    if session.get("role") not in ALLOWED_ROLES:
        abort(403)
    return None


def _scope_department():
    """Department heads can only use their own department."""
    if session.get("role") == "department_head":
        return session.get("department_id")
    return None


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _get_assignment_by_token(cur, token):
    cur.execute("""
        SELECT ea.*, c.name AS candidate_name, c.email AS candidate_email,
               c.position, d.name AS department_name,
               es.exam_title, es.sub_department
        FROM exam_assignments ea
        JOIN candidates c ON c.id = ea.candidate_id
        JOIN departments d ON d.id = c.department_id
        JOIN exam_sets es ON es.id = ea.exam_set_id
        WHERE ea.token_hash = %s
        LIMIT 1
    """, (_hash_token(token),))
    return cur.fetchone()


def _get_assignment(cur, assignment_id):
    cur.execute("""
        SELECT ea.*, c.name AS candidate_name, c.email AS candidate_email,
               c.position, d.name AS department_name,
               es.exam_title, es.sub_department
        FROM exam_assignments ea
        JOIN candidates c ON c.id = ea.candidate_id
        JOIN departments d ON d.id = c.department_id
        JOIN exam_sets es ON es.id = ea.exam_set_id
        WHERE ea.id = %s
    """, (assignment_id,))
    return cur.fetchone()


def _as_utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        # PostgreSQL TIMESTAMPTZ should be aware; tolerate legacy naive values as UTC.
        from datetime import timezone
        return value.replace(tzinfo=timezone.utc)
    return value


def _now():
    from datetime import timezone
    return datetime.now(timezone.utc)


def _assignment_expired(assignment):
    expiry = _as_utc(assignment.get("exam_expires_at"))
    return expiry is not None and _now() >= expiry


def _finalize_assignment(conn, cur, assignment):

    snapshot = _json_value(
        assignment["question_snapshot"]
    ) or []

    answers = _json_value(
        assignment.get("answers")
    ) or {}

    final_status = (
        "expired"
        if _assignment_expired(assignment)
        else "submitted"
    )

    correct = 0
    wrong = 0

    total_mcq_points = Decimal("0")
    earned_points = Decimal("0")

    # =========================================
    # MCQ ONLY SCORING
    # =========================================

    for index, question in enumerate(snapshot):

        q_type = (
            question.get("question_type")
            or "multiple_choice"
        )

        # Written questions are not scored
        if q_type == "written":
            continue

        # Only MCQ questions are counted
        if q_type != "multiple_choice":
            continue

        try:
            points = Decimal(
                str(question.get("points", 0))
            )
        except Exception:
            points = Decimal("0")

        if points < 0:
            points = Decimal("0")

        total_mcq_points += points

        chosen = answers.get(str(index))
        correct_option = question.get("correct_option")

        is_correct = False

        if (
            chosen is not None
            and correct_option is not None
        ):
            try:
                is_correct = (
                    int(chosen) == int(correct_option)
                    and not isinstance(chosen, bool)
                )
            except (ValueError, TypeError):
                is_correct = False

        if is_correct:
            correct += 1
            earned_points += points
        else:
            wrong += 1

    # =========================================
    # CALCULATE SCORE
    # =========================================

    if total_mcq_points > 0:

        score = (
            earned_points / total_mcq_points
        ) * Decimal("100")

    else:
        score = Decimal("0")

    score = score.quantize(Decimal("0.01"))

    # =========================================
    # SAVE FINAL RESULT
    # =========================================

    cur.execute("""
        UPDATE exam_assignments

        SET
            status = %s,
            submitted_at = NOW(),

            correct_answers = %s,
            wrong_answers = %s,

            score = %s,
            total_points = %s,

            updated_at = NOW()

        WHERE id = %s
          AND status = 'in_progress'

        RETURNING *

    """, (
        final_status,
        correct,
        wrong,
        score,
        total_mcq_points,
        assignment["id"]
    ))

    return cur.fetchone()

def _get_interview_start(cur, assignment_id):
    """
    Get the assigned interview datetime in Yangon timezone.
    Returns None if the interview schedule is unavailable.
    """
    cur.execute("""
        SELECT
            (
                ci.interview_date + ci.interview_time
            ) AT TIME ZONE 'Asia/Yangon' AS interview_start_at,

            (
                (
                    ci.interview_date + ci.interview_time
                ) AT TIME ZONE 'Asia/Yangon'
            ) <= NOW() AS can_start

        FROM exam_assignments ea

        JOIN candidate_interviews ci
            ON ci.id = ea.interview_id

        WHERE ea.id = %s

        LIMIT 1
    """, (assignment_id,))

    return cur.fetchone()


def _get_assignment_start_status(cur, assignment_id):
    """
    Check whether the candidate can start the assigned exam.
    """
    schedule = _get_interview_start(cur, assignment_id)

    if not schedule:
        return False, None

    return bool(schedule["can_start"]), schedule["interview_start_at"]



def _load_exam_sets(cur, department_id=None):

    # =========================================
    # GET DEPARTMENT NAME FROM ID
    # =========================================

    department_name = None

    if department_id is not None:

        cur.execute("""
            SELECT name
            FROM departments
            WHERE id = %s
            LIMIT 1
        """, (department_id,))

        department = cur.fetchone()

        if not department:
            return []

        department_name = department["name"]

    # =========================================
    # LOAD EXAM SETS
    # Department Name based matching
    # =========================================

    cur.execute("""
        SELECT
            es.*,

            d.name AS department_name,

            sd.sub_department_name,

            COUNT(eq.id)::int AS question_count

        FROM exam_sets es

        JOIN departments d
            ON d.id = es.department_id

        JOIN sub_departments sd
            ON sd.id = es.sub_department_id
           AND sd.department_id = es.department_id

        LEFT JOIN exam_questions eq
            ON eq.exam_set_id = es.id

        WHERE es.deleted_at IS NULL
          AND es.is_active = TRUE

          AND sd.is_active = TRUE
          AND sd.deleted_at IS NULL

          AND (
              %s IS NULL
              OR LOWER(TRIM(d.name)) =
                 LOWER(TRIM(%s))
          )

        GROUP BY
            es.id,
            d.name,
            sd.sub_department_name

        ORDER BY
            es.created_at DESC

    """, (
        department_name,
        department_name
    ))

    return cur.fetchall()


@exam_bp.route("/exams")
def exam_list():
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        dept_scope = _scope_department()
        search = (request.args.get("search") or "").strip()

        # --------------------------------------------------
        # PAGINATION SETTINGS
        # --------------------------------------------------
        PER_PAGE = 5

        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1

        page = max(1, page)

        # --------------------------------------------------
        # SEARCH CONDITIONS
        # --------------------------------------------------
        where_conditions = """
            WHERE es.deleted_at IS NULL
              AND (
                  %s IS NULL
                  OR EXISTS (
                      SELECT 1
                      FROM departments scope_dept
                      WHERE scope_dept.id = %s
                        AND scope_dept.is_active = TRUE
                        AND LOWER(TRIM(scope_dept.name))
                            = LOWER(TRIM(d.name))
                  )
              )
              AND (
                  %s = ''
                  OR es.exam_title ILIKE %s
                  OR es.sub_department ILIKE %s
                  OR d.name ILIKE %s
              )
        """

        query_params = (
            dept_scope,
            dept_scope,
            search,
            f"%{search}%",
            f"%{search}%",
            f"%{search}%"
        )

        # --------------------------------------------------
        # 1. COUNT TOTAL RECORDS
        # --------------------------------------------------
        cur.execute(f"""
            SELECT COUNT(DISTINCT es.id)::int AS total
            FROM exam_sets es
            JOIN departments d
                ON d.id = es.department_id
            {where_conditions}
        """, query_params)

        count_row = cur.fetchone()

        total_records = count_row["total"] if count_row else 0

        # --------------------------------------------------
        # 2. CALCULATE TOTAL PAGES
        # --------------------------------------------------
        total_pages = max(
            1,
            (total_records + PER_PAGE - 1) // PER_PAGE
        )

        page = min(page, total_pages)
        offset = (page - 1) * PER_PAGE

        # --------------------------------------------------
        # 3. GET PAGINATED EXAM SETS
        # --------------------------------------------------
        cur.execute(f"""
            SELECT
                es.*,
                d.name AS department_name,
                COUNT(eq.id)::int AS question_count
            FROM exam_sets es
            JOIN departments d
                ON d.id = es.department_id
            LEFT JOIN exam_questions eq
                ON eq.exam_set_id = es.id
            {where_conditions}
            GROUP BY es.id, d.name
            ORDER BY es.created_at DESC
            LIMIT %s OFFSET %s
        """, query_params + (PER_PAGE, offset))

        sets = cur.fetchall()

        # --------------------------------------------------
        # 4. PAGINATION DISPLAY INFORMATION
        # --------------------------------------------------
        start_record = (
            (page - 1) * PER_PAGE + 1
            if total_records > 0
            else 0
        )

        end_record = min(
            page * PER_PAGE,
            total_records
        )

        return render_template(
            "exams/manage_questions.html",
            exam_sets=sets,
            search=search,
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

    finally:
        conn.close()

        
@exam_bp.route("/exams/create", methods=["GET", "POST"])
@super_admin_required
def exam_create():
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        # -------------------------------------------------
        # 1. LOAD UNIQUE DEPARTMENT NAMES
        # -------------------------------------------------
        if dept_scope:
            cur.execute("""
                SELECT
                    MIN(d.id) AS id,
                    MIN(d.name) AS name
                FROM departments d
                JOIN departments own
                    ON LOWER(TRIM(d.name)) = LOWER(TRIM(own.name))
                WHERE d.is_active = TRUE
                  AND own.id = %s
                  AND own.is_active = TRUE
                GROUP BY LOWER(TRIM(d.name))
                ORDER BY MIN(d.name)
            """, (dept_scope,))
        else:
            cur.execute("""
                SELECT
                    MIN(id) AS id,
                    MIN(name) AS name
                FROM departments
                WHERE is_active = TRUE
                GROUP BY LOWER(TRIM(name))
                ORDER BY MIN(name)
            """)

        departments = cur.fetchall()

        # -------------------------------------------------
        # 2. LOAD ACTIVE SUB DEPARTMENTS
        # -------------------------------------------------
        department_names = [
            (d["name"] or "").strip().casefold()
            for d in departments
            if d.get("name")
        ]

        if department_names:
            cur.execute("""
                WITH canonical_departments AS (
                    SELECT
                        MIN(d.id) AS id,
                        LOWER(TRIM(d.name)) AS department_key
                    FROM public.departments d
                    WHERE d.is_active = TRUE
                      AND LOWER(TRIM(d.name)) = ANY(%s)
                    GROUP BY LOWER(TRIM(d.name))
                )
                SELECT
                    sd.id,
                    sd.department_id,
                    cd.department_key,
                    sd.sub_department_name
                FROM canonical_departments cd
                JOIN public.sub_departments sd
                    ON sd.department_id = cd.id
                WHERE sd.is_active = TRUE
                  AND sd.deleted_at IS NULL
                ORDER BY
                    cd.department_key,
                    sd.sub_department_name
            """, (department_names,))

            sub_departments = cur.fetchall()
        else:
            sub_departments = []

        # -------------------------------------------------
        # 3. POST REQUEST
        # -------------------------------------------------
        if request.method == "POST":

            selected_department_id = request.form.get(
                "department_id",
                type=int
            )

            sub_department_id = request.form.get(
                "sub_department",
                type=int
            )

            title = (
                request.form.get("exam_title") or ""
            ).strip()

            description = (
                request.form.get("description") or ""
            ).strip()

            questions_raw = request.form.get(
                "questions_json",
                "[]"
            )

            try:
                questions = json.loads(questions_raw)
            except (ValueError, TypeError):
                questions = None

            # -------------------------------------------------
            # 4. GET SELECTED DEPARTMENT
            # -------------------------------------------------
            selected_department = None

            if selected_department_id:
                cur.execute("""
                    SELECT id, name
                    FROM departments
                    WHERE id = %s
                      AND is_active = TRUE
                """, (selected_department_id,))

                selected_department = cur.fetchone()

            # -------------------------------------------------
            # 5. BASIC VALIDATION
            # -------------------------------------------------
            if (
                not selected_department_id
                or not sub_department_id
                or not title
            ):
                flash(
                    "Department, sub department and exam title are required.",
                    "error"
                )

            elif not selected_department:
                flash(
                    "Invalid department selected.",
                    "error"
                )

            elif sub_department_id <= 0:
                flash(
                    "Invalid Sub Department selected.",
                    "error"
                )

            elif len(title) > 150:
                flash(
                    "Exam title must not exceed 150 characters.",
                    "error"
                )

            elif not isinstance(questions, list) or not questions:
                flash(
                    "Please add at least one valid question.",
                    "error"
                )

            else:

                # -------------------------------------------------
                # 6. RESOLVE CANONICAL DEPARTMENT
                # -------------------------------------------------
                cur.execute("""
                    SELECT
                        MIN(d.id) AS id,
                        MIN(d.name) AS name
                    FROM departments d
                    WHERE d.is_active = TRUE
                      AND LOWER(TRIM(d.name)) = (
                          SELECT LOWER(TRIM(name))
                          FROM departments
                          WHERE id = %s
                            AND is_active = TRUE
                      )
                    GROUP BY LOWER(TRIM(d.name))
                """, (selected_department_id,))

                department = cur.fetchone()

                if not department:
                    flash(
                        "Invalid department selected.",
                        "error"
                    )

                else:

                    # -------------------------------------------------
                    # 7. DEPARTMENT HEAD PERMISSION VALIDATION
                    # -------------------------------------------------
                    if dept_scope:
                        cur.execute("""
                            SELECT name
                            FROM departments
                            WHERE id = %s
                              AND is_active = TRUE
                        """, (dept_scope,))

                        own_department = cur.fetchone()

                        if (
                            not own_department
                            or (
                                own_department["name"] or ""
                            ).strip().casefold()
                            != (
                                department["name"] or ""
                            ).strip().casefold()
                        ):
                            abort(403)

                    # -------------------------------------------------
                    # 8. VALIDATE SUB DEPARTMENT
                    # -------------------------------------------------
                    cur.execute("""
                        SELECT
                            sd.id,
                            sd.department_id,
                            sd.sub_department_name
                        FROM public.sub_departments sd
                        WHERE sd.id = %s
                          AND sd.department_id = %s
                          AND sd.is_active = TRUE
                          AND sd.deleted_at IS NULL
                        LIMIT 1
                    """, (
                        sub_department_id,
                        department["id"]
                    ))

                    selected_sub_department = cur.fetchone()

                    if not selected_sub_department:

                        flash(
                            "Invalid Sub Department for the selected Department.",
                            "error"
                        )

                    else:

                        sub_department_name = (
                            selected_sub_department[
                                "sub_department_name"
                            ]
                        )

                        # -------------------------------------------------
                        # 9. DUPLICATE EXAM TITLE VALIDATION
                        # Same title + same department + same sub department
                        # -------------------------------------------------

                        cur.execute("""
                            SELECT EXISTS (
                                SELECT 1
                                FROM exam_sets es
                                WHERE es.deleted_at IS NULL
                                AND LOWER(TRIM(es.exam_title))
                                    = LOWER(TRIM(%s))
                                AND es.department_id = %s
                                AND es.sub_department_id = %s
                            ) AS already_exists
                        """, (
                            title,
                            department["id"],
                            sub_department_id
                        ))

                        duplicate = cur.fetchone()

                        if duplicate and duplicate["already_exists"]:

                            flash(
                                f'Exam Title "{title}" already exists in this Department and Sub Department. '
                                f'Please use another title.',
                                "error"
                            )

                        else:
                            
                            # -------------------------------------------------
                            # 10. QUESTION VALIDATION
                            # First 3 options required, Option D optional
                            # -------------------------------------------------

                            cleaned = []
                            invalid = False

                            for q in questions:

                                if not isinstance(q, dict):
                                    invalid = True
                                    break

                                question_text = (q.get("question") or "").strip()
                                q_type = q.get("question_type") or "multiple_choice"

                                if not question_text:
                                    invalid = True
                                    break

                                if q_type == "multiple_choice":

                                    options = q.get("options")
                                    correct = q.get("correct_option")

                                    if not isinstance(options, list) or len(options) != 4:
                                        invalid = True
                                        break

                                    normalized_options = []

                                    for option in options:
                                        if option is None:
                                            normalized_options.append(None)

                                        elif isinstance(option, str):
                                            value = option.strip()
                                            normalized_options.append(value if value else None)

                                        else:
                                            invalid = True
                                            break

                                    if invalid:
                                        break

                                    # A, B, C are required
                                    if any(not normalized_options[i] for i in range(3)):
                                        invalid = True
                                        break

                                    # Correct answer must be a valid option index
                                    if (
                                        not isinstance(correct, int)
                                        or isinstance(correct, bool)
                                        or correct not in range(4)
                                    ):
                                        invalid = True
                                        break

                                    # Cannot select an empty option as the correct answer
                                    if not normalized_options[correct]:
                                        invalid = True
                                        break

                                    cleaned.append({
                                        "question_type": "multiple_choice",
                                        "question": question_text,
                                        "options": [
                                            {
                                                "label": "ABCD"[i],
                                                "text": normalized_options[i]
                                            }
                                            for i in range(4)
                                        ],
                                        "correct_option": correct,
                                        "points": 1
                                    })

                                elif q_type == "written":

                                    cleaned.append({
                                        "question_type": "written",
                                        "question": question_text,
                                        "options": None,
                                        "correct_option": None,
                                        "points": 1
                                    })

                                else:
                                    invalid = True
                                    break


                            if invalid or not cleaned:

                                flash(
                                    "Please check your questions. MCQ Options A, B and C are required. Option D is optional.",
                                    "error"
                                )

                            else:

                                # -------------------------------------------------
                                # 11. CREATE EXAM SET (ONLY ONCE)
                                # -------------------------------------------------

                                cur.execute("""
                                    INSERT INTO exam_sets
                                        (
                                            department_id,
                                            sub_department_id,
                                            sub_department,
                                            exam_title,
                                            description,
                                            created_by
                                        )
                                    VALUES (%s, %s, %s, %s, %s, %s)
                                    RETURNING id
                                """, (
                                    department["id"],
                                    sub_department_id,
                                    sub_department_name,
                                    title,
                                    description,
                                    session.get("user_id")
                                ))

                                exam_set_id = cur.fetchone()["id"]

                                # -------------------------------------------------
                                # 12. INSERT ALL QUESTIONS
                                # -------------------------------------------------

                                for q in cleaned:

                                    cur.execute("""
                                        INSERT INTO exam_questions
                                            (
                                                exam_set_id,
                                                question_type,
                                                question_text,
                                                options,
                                                correct_option,
                                                points
                                            )
                                        VALUES (%s, %s, %s, %s, %s, %s)
                                    """, (
                                        exam_set_id,
                                        q["question_type"],
                                        q["question"],
                                        Json(q["options"]) if q["options"] is not None else None,
                                        q["correct_option"],
                                        q["points"]
                                    ))

                                # -------------------------------------------------
                                # 13. COMMIT
                                # -------------------------------------------------

                                conn.commit()

                                flash(
                                    "Exam and questions created successfully.",
                                    "success"
                                )

                                return redirect(url_for("exam.exam_list"))

        # -------------------------------------------------
        # 14. RENDER TEMPLATE
        # -------------------------------------------------
        return render_template(
            "exams/create_questions.html",
            departments=departments,
            sub_departments=sub_departments
        )

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Exam creation failed"
        )

        flash(
            "Unable to create exam. Please check the entered information.",
            "error"
        )

        return redirect(
            url_for("exam.exam_create")
        )

    finally:
        conn.close()

@exam_bp.route('/exams/<int:exam_set_id>/view')
@super_admin_required  # သို့မဟုတ် သင့် role အလိုက် @login_required ထားပါ
def exam_view(exam_set_id):
    # Permission စစ်ဆေးခြင်း (အခြား Route တွေလိုပဲ)
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        # ==================================================
        # 1. LOAD EXAM SET (Department Name ပါ တွဲယူမယ်)
        # ==================================================
        cur.execute("""
            SELECT 
                es.*,
                d.name AS department_name
            FROM exam_sets es
            JOIN departments d ON d.id = es.department_id
            WHERE es.id = %s
              AND es.deleted_at IS NULL
              AND (%s IS NULL OR es.department_id = %s)
        """, (exam_set_id, dept_scope, dept_scope))

        exam_set = cur.fetchone()

        if not exam_set:
            abort(404)

        # ==================================================
        # 2. LOAD QUESTIONS
        # ==================================================
        cur.execute("""
            SELECT 
                id,
                question_text,
                question_type,  -- Database မှာ ဒီ column ထည့်ထားဖို့ လိုပါတယ်
                options,
                correct_option,
                points
            FROM exam_questions
            WHERE exam_set_id = %s
            ORDER BY id ASC
        """, (exam_set_id,))

        questions = cur.fetchall()

        # ==================================================
        # 3. PROCESS JSON OPTIONS
        # ==================================================
        processed_questions = []
        for q in questions:
            # question_type column မရှိသေးရင် default 'multiple_choice' ယူမယ်
            q_type = q.get('question_type') or 'multiple_choice'
            
            # options က JSON string ဖြစ်နေရင် list/dict ပြောင်းမယ်
            options = q.get('options')
            if isinstance(options, str):
                try:
                    options = json.loads(options)
                except (ValueError, TypeError):
                    options = []
            elif options is None:
                options = []

            # options က [{label: 'A', text: '...'}, ...] ပုံစံဖြစ်နေရင် text ကို ဆွဲထုတ်မယ်
            # (Database ထဲမှာ ဘယ်လိုသိမ်းထားလဲဆိုတာပေါ်မူတည်ပြီး ပြင်ညှိပါ)
            option_texts = []
            if q_type == 'multiple_choice':
                for opt in options:
                    if isinstance(opt, dict):
                        option_texts.append(opt.get('text', ''))
                    else:
                        option_texts.append(str(opt))

            processed_questions.append({
                'id': q['id'],
                'question_text': q['question_text'],
                'question_type': q_type,
                'options': option_texts,
                'correct_option': q['correct_option'] if q_type == 'multiple_choice' else None,
                'points': q['points']
            })

        # ==================================================
        # 4. RENDER VIEW TEMPLATE
        # ==================================================
        return render_template(
            'exams/view_questions.html',  # သင့် folder လမ်းကြောင်းအလိုက် ပြင်ပါ
            exam_set=exam_set,
            questions=processed_questions,
            department_name=exam_set['department_name']
        )

    except HTTPException:
        raise
    except Exception:
        current_app.logger.exception("Exam view failed")
        flash("Unable to load question bank view.", "error")
        return redirect(url_for("exam.exam_list"))
    finally:
        conn.close()



@exam_bp.route("/exams/title-suggestions", methods=["GET"])
@super_admin_required
def exam_title_suggestions():

    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        search = (
            request.args.get("q") or ""
        ).strip()

        department_id = request.args.get(
            "department_id",
            type=int
        )

        sub_department_id = request.args.get(
            "sub_department_id",
            type=int
        )

        if len(search) < 2:
            return jsonify({
                "ok": True,
                "results": [],
                "duplicate": False
            })

        cur.execute("""
            SELECT
                es.id,
                es.exam_title,
                d.name AS department_name,
                es.sub_department,

                CASE
                    WHEN LOWER(TRIM(es.exam_title))
                         = LOWER(TRIM(%s))
                     AND es.department_id = %s
                     AND es.sub_department_id = %s
                    THEN TRUE
                    ELSE FALSE
                END AS is_duplicate

            FROM exam_sets es

            LEFT JOIN departments d
                ON d.id = es.department_id

            WHERE es.deleted_at IS NULL
              AND es.exam_title ILIKE %s

            ORDER BY
                CASE
                    WHEN LOWER(TRIM(es.exam_title))
                         = LOWER(TRIM(%s))
                    THEN 0
                    WHEN LOWER(TRIM(es.exam_title))
                         LIKE LOWER(TRIM(%s)) || '%%'
                    THEN 1
                    ELSE 2
                END,
                es.exam_title

            LIMIT 8
        """, (
            search,
            department_id,
            sub_department_id,
            f"%{search}%",
            search,
            search
        ))

        rows = cur.fetchall()

        results = []
        duplicate = False

        for row in rows:

            is_duplicate = bool(
                row["is_duplicate"]
            )

            if is_duplicate:
                duplicate = True

            results.append({
                "id": row["id"],
                "exam_title": row["exam_title"],
                "department": row["department_name"] or "",
                "sub_department": row["sub_department"] or "",
                "is_duplicate": is_duplicate
            })

        return jsonify({
            "ok": True,
            "duplicate": duplicate,
            "results": results
        })

    except Exception:

        current_app.logger.exception(
            "Exam title suggestion failed"
        )

        return jsonify({
            "ok": False,
            "results": [],
            "duplicate": False
        }), 500

    finally:
        conn.close()


@exam_bp.route("/exams/<int:exam_set_id>/edit", methods=["GET", "POST"])
@super_admin_required
def exam_edit(exam_set_id):
    user_id = session.get("user_id")

    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        # ==================================================
        # 1. LOAD EXAM SET
        # ==================================================
        cur.execute("""
            SELECT *
            FROM exam_sets
            WHERE id = %s
              AND deleted_at IS NULL
              AND (%s IS NULL OR department_id = %s)
        """, (
            exam_set_id,
            dept_scope,
            dept_scope
        ))

        exam_set = cur.fetchone()

        if not exam_set:
            abort(404)

        # ==================================================
        # 2. LOAD DEPARTMENTS
        # ==================================================
        if dept_scope:
            cur.execute("""
                SELECT
                    MIN(d.id) AS id,
                    MIN(d.name) AS name
                FROM departments d
                JOIN departments own
                    ON LOWER(TRIM(d.name)) = LOWER(TRIM(own.name))
                WHERE d.is_active = TRUE
                  AND own.id = %s
                  AND own.is_active = TRUE
                GROUP BY LOWER(TRIM(d.name))
                ORDER BY MIN(d.name)
            """, (dept_scope,))

        else:
            cur.execute("""
                SELECT
                    MIN(id) AS id,
                    MIN(name) AS name
                FROM departments
                WHERE is_active = TRUE
                GROUP BY LOWER(TRIM(name))
                ORDER BY MIN(name)
            """)

        departments = cur.fetchall()

        # ==================================================
        # 3. LOAD SUB DEPARTMENTS
        # ==================================================
        department_names = [
            (d["name"] or "").strip().casefold()
            for d in departments
            if d.get("name")
        ]

        if department_names:
            cur.execute("""
                SELECT DISTINCT
                    LOWER(TRIM(d.name)) AS department_key,
                    sd.sub_department_name
                FROM public.sub_departments sd
                JOIN public.departments d
                    ON d.id = sd.department_id
                WHERE sd.is_active = TRUE
                  AND sd.deleted_at IS NULL
                  AND d.is_active = TRUE
                  AND LOWER(TRIM(d.name)) = ANY(%s)
                ORDER BY
                    department_key,
                    sd.sub_department_name
            """, (department_names,))

            sub_departments = cur.fetchall()

        else:
            sub_departments = []

        # ==================================================
        # 4. POST - UPDATE QUESTION BANK
        # ==================================================
        if request.method == "POST":

            title = (
                request.form.get("exam_title") or ""
            ).strip()

            # Sub Department ကို hidden input ကနေ ယူမယ်
            # (Select box က disabled ဖြစ်နေလို့ တန်ဖိုး မပို့ပါဘူး)
            sub_department = (
                request.form.get("sub_department") or ""
            ).strip()

            description = (
                request.form.get("description") or ""
            ).strip()

            try:
                questions = json.loads(
                    request.form.get("questions_json", "[]")
                )
            except (ValueError, TypeError):
                questions = None

            # ----------------------------------------------
            # Validate required fields
            # ----------------------------------------------
            if not title:
                flash(
                    "Exam title is required.",
                    "error"
                )
                return redirect(
                    url_for("exam.exam_edit", exam_set_id=exam_set_id)
                )

            # ----------------------------------------------
            # DUPLICATE EXAM TITLE VALIDATION (NEW)
            # ----------------------------------------------
            cur.execute("""
                SELECT EXISTS (
                    SELECT 1
                    FROM exam_sets es
                    WHERE es.deleted_at IS NULL
                      AND es.id != %s
                      AND LOWER(TRIM(es.exam_title)) = LOWER(TRIM(%s))
                ) AS already_exists
            """, (exam_set_id, title))

            duplicate = cur.fetchone()

            if duplicate and duplicate["already_exists"]:
                flash(
                    f'Exam Title "{title}" already exists. Please use another title.',
                    "error"
                )
                return redirect(
                    url_for("exam.exam_edit", exam_set_id=exam_set_id)
                )

            # ----------------------------------------------
            # Validate Sub Department (only if provided)
            # ----------------------------------------------
            # ဒီနေရာမှာ sub_department က empty ဖြစ်နေရင် 
            # လက်ရှိ exam_set ရဲ့ တန်ဖိုးကို ပြန်သုံးမယ်
            if not sub_department:
                sub_department = exam_set["sub_department"] or ""

            if sub_department:
                cur.execute("""
                    SELECT 1
                    FROM public.sub_departments sd
                    JOIN public.departments d
                        ON d.id = sd.department_id
                    WHERE LOWER(TRIM(d.name)) = LOWER(TRIM((
                        SELECT name
                        FROM departments
                        WHERE id = %s
                    )))
                      AND LOWER(TRIM(sd.sub_department_name))
                          = LOWER(TRIM(%s))
                      AND sd.is_active = TRUE
                      AND sd.deleted_at IS NULL
                      AND d.is_active = TRUE
                    LIMIT 1
                """, (
                    exam_set["department_id"],
                    sub_department
                ))

                if not cur.fetchone():
                    flash(
                        "Invalid Sub Department for this Department.",
                        "error"
                    )
                    return redirect(
                        url_for("exam.exam_edit", exam_set_id=exam_set_id)
                    )

            # ----------------------------------------------
            # Validate questions
            # ----------------------------------------------
            if not isinstance(questions, list) or not questions:
                flash(
                    "Please add at least one question.",
                    "error"
                )
                return redirect(
                    url_for("exam.exam_edit", exam_set_id=exam_set_id)
                )

            cleaned = []

            for q in questions:

                if not isinstance(q, dict):
                    abort(400)

                question_text = (
                    q.get("question") or ""
                ).strip()

                q_type = q.get("question_type") or "multiple_choice"

                if not question_text:
                    flash(
                        "Question text is required for all questions.",
                        "error"
                    )
                    return redirect(
                        url_for("exam.exam_edit", exam_set_id=exam_set_id)
                    )


                if q_type == "multiple_choice":

                    options = q.get("options")
                    correct = q.get("correct_option")

                    if not isinstance(options, list) or len(options) != 4:
                        flash(
                            "Each MCQ must have four option positions.",
                            "error"
                        )
                        return redirect(
                            url_for("exam.exam_edit", exam_set_id=exam_set_id)
                        )

                    normalized_options = []

                    for option in options:

                        if isinstance(option, dict):
                            value = (option.get("text") or "").strip()

                        elif isinstance(option, str):
                            value = option.strip()

                        else:
                            value = ""

                        normalized_options.append(value if value else None)

                    # A, B, C required
                    if any(not normalized_options[i] for i in range(3)):
                        flash(
                            "Options A, B and C are required. Option D is optional.",
                            "error"
                        )
                        return redirect(
                            url_for("exam.exam_edit", exam_set_id=exam_set_id)
                        )

                    # Validate correct answer
                    if (
                        isinstance(correct, bool)
                        or not isinstance(correct, int)
                        or correct not in range(4)
                        or not normalized_options[correct]
                    ):
                        flash(
                            "Please select a valid correct answer. Empty options cannot be selected.",
                            "error"
                        )
                        return redirect(
                            url_for("exam.exam_edit", exam_set_id=exam_set_id)
                        )

                    cleaned.append({
                        "question_type": "multiple_choice",
                        "question": question_text,
                        "options": [
                            {
                                "label": "ABCD"[i],
                                "text": normalized_options[i]
                            }
                            for i in range(4)
                        ],
                        "correct_option": correct,
                        "points": 1
                    })

                elif q_type == "written":
                    cleaned.append({
                        "question_type": "written",
                        "question": question_text,
                        "options": None,
                        "correct_option": None,
                        "points": 1
                    })

                else:
                    flash(
                        "Invalid question type detected.",
                        "error"
                    )
                    return redirect(
                        url_for("exam.exam_edit", exam_set_id=exam_set_id)
                    )

            # ----------------------------------------------
            # Update exam set
            # ----------------------------------------------
            cur.execute("""
                UPDATE exam_sets
                SET exam_title = %s,
                    sub_department = %s,
                    description = %s,
                    updated_by = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND deleted_at IS NULL
            """, (
                title,
                sub_department,
                description,
                user_id,
                exam_set_id
            ))

            # ----------------------------------------------
            # Replace question bank questions.
            # ----------------------------------------------
            cur.execute("""
                DELETE FROM exam_questions
                WHERE exam_set_id = %s
            """, (exam_set_id,))

            for q in cleaned:
                cur.execute("""
                    INSERT INTO exam_questions
                        (
                            exam_set_id,
                            question_type,
                            question_text,
                            options,
                            correct_option,
                            points
                        )
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (
                    exam_set_id,
                    q["question_type"],
                    q["question"],
                    Json(q["options"]) if q["options"] is not None else None,
                    q["correct_option"],
                    q["points"]
                ))

            conn.commit()

            flash(
                "Question bank updated successfully.",
                "success"
            )

            return redirect(
                url_for("exam.exam_list")
            )

        # ==================================================
        # 5. GET - LOAD EXISTING QUESTIONS
        # ==================================================
        cur.execute("""
            SELECT
                id,
                question_type,
                question_text,
                options,
                correct_option,
                points
            FROM exam_questions
            WHERE exam_set_id = %s
            ORDER BY id
        """, (exam_set_id,))

        questions = cur.fetchall()

        for q in questions:
            q["options"] = _json_value(q["options"])
            if not q.get("question_type"):
                q["question_type"] = "multiple_choice"

        # ==================================================
        # 6. RENDER EDIT PAGE
        # ==================================================
        return render_template(
            "exams/edit_questions.html",
            exam_set=exam_set,
            questions=questions,
            departments=departments,
            sub_departments=sub_departments
        )

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "Question bank update failed"
        )

        flash(
            "Unable to update question bank.",
            "error"
        )

        return redirect(
            url_for("exam.exam_list")
        )

    finally:
        conn.close()    


@exam_bp.route("/exams/<int:exam_set_id>/delete", methods=["POST"])
@super_admin_required
def exam_delete(exam_set_id):
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        cur.execute("""
            SELECT id
            FROM public.exam_sets
            WHERE id = %s
              AND deleted_at IS NULL
              AND (%s IS NULL OR department_id = %s)
            FOR UPDATE
        """, (exam_set_id, dept_scope, dept_scope))

        if not cur.fetchone():
            abort(404)

        cur.execute("""
            SELECT COUNT(*) AS total
            FROM public.exam_assignments
            WHERE exam_set_id = %s
        """, (exam_set_id,))

        if cur.fetchone()["total"] > 0:
            conn.rollback()
            flash(
                "This question bank cannot be deleted because it has exam assignments.",
                "error"
            )
            return redirect(url_for("exam.exam_list"))

        # Soft delete exam set and record deleted user.
        # Keep exam_questions in the database.
        cur.execute("""
            UPDATE public.exam_sets
            SET
                deleted_at = NOW(),
                deleted_by = %s,
                updated_at = NOW()
            WHERE id = %s
              AND deleted_at IS NULL
              AND (%s IS NULL OR department_id = %s)
        """, (
            session.get("user_id"),
            exam_set_id,
            dept_scope,
            dept_scope
        ))

        if cur.rowcount == 0:
            conn.rollback()
            abort(404)

        conn.commit()

        flash("Question bank deleted successfully.", "success")

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()
        current_app.logger.exception(
            "Question bank soft deletion failed"
        )
        flash("Unable to delete question bank.", "error")

    finally:
        conn.close()

    return redirect(url_for("exam.exam_list"))


@exam_bp.route("/exams/<int:exam_set_id>/toggle", methods=["POST"])
def exam_toggle(exam_set_id):
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        cur.execute("""
            UPDATE exam_sets
            SET is_active = NOT is_active,
                updated_at = NOW()
            WHERE id = %s
              AND deleted_at IS NULL
              AND (%s IS NULL OR department_id = %s)
        """, (exam_set_id, dept_scope, dept_scope))

        if cur.rowcount == 0:
            abort(404)

        conn.commit()
        flash("Exam status updated.", "success")

    except Exception:
        conn.rollback()
        current_app.logger.exception("Exam status update failed")
        flash("Unable to update exam status.", "error")

    finally:
        conn.close()

    return redirect(url_for("exam.exam_list"))



@exam_bp.route("/exams/assign", methods=["GET", "POST"])
def exam_assign():
    denied = _require_exam_role()
    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)
        dept_scope = _scope_department()

        # =========================================
        # LOAD SCHEDULED INTERVIEW CANDIDATES
        # Department Name based scope
        # =========================================

        cur.execute("""
            SELECT
                ci.id AS interview_id,
                ci.candidate_id,
                ci.interview_date,
                ci.interview_time,
                ci.interview_stage,

                c.name,
                c.email,
                c.phone,
                c.position,
                c.department_id,
                c.branch_id,

                d.name AS department_name

            FROM candidate_interviews ci

            JOIN candidates c
                ON c.id = ci.candidate_id

            JOIN departments d
                ON d.id = c.department_id

            WHERE c.deleted_at IS NULL
              AND ci.status = 'scheduled'
              AND ci.interview_date IS NOT NULL
              AND ci.interview_time IS NOT NULL

              AND (
                  %s IS NULL
                  OR EXISTS (
                      SELECT 1
                      FROM departments scope_d
                      WHERE scope_d.id = %s
                        AND LOWER(TRIM(scope_d.name)) =
                            LOWER(TRIM(d.name))
                  )
              )

              AND NOT EXISTS (
                  SELECT 1
                  FROM exam_assignments ea
                  WHERE ea.interview_id = ci.id
                    AND ea.status IN (
                        'ready',
                        'in_progress',
                        'submitted'
                    )
              )

            ORDER BY
                ci.interview_date ASC,
                ci.interview_time ASC,
                c.name ASC

        """, (dept_scope, dept_scope))

        candidates = cur.fetchall()

        # =========================================
        # POST
        # =========================================

        if request.method == "POST":

            interview_id = request.form.get(
                "interview_id", type=int
            )

            exam_set_id = request.form.get(
                "exam_set_id", type=int
            )

            sub_department_id = request.form.get(
                "sub_department_id", type=int
            )

            count = request.form.get(
                "question_count", type=int
            )

            duration = request.form.get(
                "exam_duration_minutes", type=int
            )

            selection = (
                request.form.get("selection_method") or ""
            ).strip().lower()

            selected_ids = request.form.getlist(
                "question_ids", type=int
            )

            # -----------------------------------------
            # BASIC VALIDATION
            # -----------------------------------------

            if (
                not interview_id
                or not exam_set_id
                or not sub_department_id
                or not count
                or count < 1
                or not duration
                or duration < 1
            ):
                flash(
                    "Please complete all exam assignment fields, including a valid exam duration.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            if selection not in {"random", "manual"}:
                flash(
                    "Invalid question selection method.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # VALIDATE INTERVIEW
            # Department Name based scope
            # -----------------------------------------

            cur.execute("""
                SELECT
                    ci.id,
                    ci.candidate_id,
                    ci.interview_date,
                    ci.interview_time,

                    c.department_id,
                    d.name AS department_name

                FROM candidate_interviews ci

                JOIN candidates c
                    ON c.id = ci.candidate_id

                JOIN departments d
                    ON d.id = c.department_id

                WHERE ci.id = %s
                  AND c.deleted_at IS NULL
                  AND ci.interview_date IS NOT NULL
                  AND ci.interview_time IS NOT NULL
                  AND ci.status = 'scheduled'

                  AND (
                      %s IS NULL
                      OR EXISTS (
                          SELECT 1
                          FROM departments scope_d
                          WHERE scope_d.id = %s
                            AND LOWER(TRIM(scope_d.name)) =
                                LOWER(TRIM(d.name))
                      )
                  )

                FOR UPDATE OF ci

            """, (
                interview_id,
                dept_scope,
                dept_scope
            ))

            interview = cur.fetchone()

            if not interview:
                flash(
                    "Selected interview is unavailable or no longer valid.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # PREVENT DUPLICATE ASSIGNMENT
            # -----------------------------------------

            cur.execute("""
                SELECT id
                FROM exam_assignments
                WHERE interview_id = %s
                  AND status IN (
                      'ready',
                      'in_progress',
                      'submitted'
                  )
                LIMIT 1
            """, (interview_id,))

            if cur.fetchone():
                flash(
                    "An exam has already been assigned to this interview.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # VALIDATE SUB DEPARTMENT
            # Department Name based matching
            # -----------------------------------------

            cur.execute("""
                SELECT
                    sd.id,
                    sd.department_id,
                    sd.sub_department_name,

                    sd_dept.name AS department_name

                FROM sub_departments sd

                JOIN departments sd_dept
                    ON sd_dept.id = sd.department_id

                JOIN departments candidate_dept
                    ON candidate_dept.id = %s

                WHERE sd.id = %s

                  AND LOWER(TRIM(sd_dept.name)) =
                      LOWER(TRIM(candidate_dept.name))

                  AND sd.is_active = TRUE
                  AND sd.deleted_at IS NULL

                LIMIT 1

            """, (
                interview["department_id"],
                sub_department_id
            ))

            selected_sub_department = cur.fetchone()

            if not selected_sub_department:
                flash(
                    "Selected sub department does not belong to this candidate's department or is no longer available.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # VALIDATE EXAM SET
            # Department Name + Sub Department Name
            # based matching
            # -----------------------------------------

            cur.execute("""
                SELECT
                    es.*,

                    bank_dept.name AS department_name,

                    bank_sd.sub_department_name

                FROM exam_sets es

                JOIN sub_departments bank_sd
                    ON bank_sd.id = es.sub_department_id
                   AND bank_sd.department_id = es.department_id

                JOIN departments bank_dept
                    ON bank_dept.id = es.department_id

                JOIN departments candidate_dept
                    ON candidate_dept.id = %s

                WHERE es.id = %s

                  AND es.deleted_at IS NULL
                  AND es.is_active = TRUE

                  AND bank_sd.is_active = TRUE
                  AND bank_sd.deleted_at IS NULL

                  AND LOWER(TRIM(bank_dept.name)) =
                      LOWER(TRIM(candidate_dept.name))

                  AND LOWER(TRIM(bank_sd.sub_department_name)) =
                      LOWER(TRIM(%s))

                  AND (
                      %s IS NULL
                      OR EXISTS (
                          SELECT 1
                          FROM departments scope_d
                          WHERE scope_d.id = %s
                            AND LOWER(TRIM(scope_d.name)) =
                                LOWER(TRIM(bank_dept.name))
                      )
                  )

                LIMIT 1

            """, (
                interview["department_id"],
                exam_set_id,
                selected_sub_department["sub_department_name"],
                dept_scope,
                dept_scope
            ))

            exam_set = cur.fetchone()

            if not exam_set:
                flash(
                    "Selected exam does not belong to this candidate's department and sub department, or is no longer available.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # LOAD QUESTION BANK
            # -----------------------------------------

            cur.execute("""
                SELECT
                    id,
                    question_type,
                    question_text,
                    options,
                    correct_option,
                    points

                FROM exam_questions

                WHERE exam_set_id = %s

                ORDER BY id

            """, (exam_set_id,))

            bank = cur.fetchall()

            available_count = len(bank)

            if available_count == 0:
                flash(
                    "There are no questions available in the selected exam.",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            if count > available_count:
                flash(
                    f"Question count exceeds the available question bank. Available questions: {available_count}",
                    "error"
                )
                return redirect(url_for("exam.exam_assign"))

            # -----------------------------------------
            # SELECT QUESTIONS
            # RANDOM OR MANUAL
            # -----------------------------------------

            if selection == "random":
                if (
                    len(selected_ids) != count
                    or len(set(selected_ids)) != count
                ):
                    flash(
                        "Please preview the random questions again.",
                        "error"
                    )
                    return redirect(url_for("exam.exam_assign"))

                by_id = {
                    q["id"]: q
                    for q in bank
                }

                if any(qid not in by_id for qid in selected_ids):
                    flash(
                        "Invalid random question selection. Please try again.",
                        "error"
                    )
                    return redirect(url_for("exam.exam_assign"))

                chosen = [
                    by_id[qid]
                    for qid in selected_ids
                ]

            else:

                # Manual mode requires exactly the requested IDs.
                if (
                    len(selected_ids) != count
                    or len(set(selected_ids)) != count
                ):
                    flash(
                        "Please select exactly the requested number of questions.",
                        "error"
                    )
                    return redirect(url_for("exam.exam_assign"))

                by_id = {
                    q["id"]: q
                    for q in bank
                }

                if any(qid not in by_id for qid in selected_ids):
                    flash(
                        "Invalid question selection. Please try again.",
                        "error"
                    )
                    return redirect(url_for("exam.exam_assign"))

                # Keep the order selected by the user.
                chosen = [
                    by_id[qid]
                    for qid in selected_ids
                ]

            # -----------------------------------------
            # QUESTION SNAPSHOT
            # MCQ = normal points
            # Written = 0 points
            # -----------------------------------------

            snapshot = []

            for q in chosen:

                q_type = (
                    q.get("question_type")
                    or "multiple_choice"
                )

                if q_type not in {
                    "multiple_choice",
                    "written"
                }:
                    flash(
                        "The selected question bank contains an unsupported question type.",
                        "error"
                    )
                    return redirect(url_for("exam.exam_assign"))

                snapshot_item = {
                    "question_id": q["id"],
                    "question": q["question_text"],
                    "question_type": q_type,

                    "points": (
                        float(q["points"])
                        if q_type == "multiple_choice"
                        else 0
                    )
                }

                if q_type == "multiple_choice":

                    snapshot_item["options"] = (
                        _json_value(q["options"]) or []
                    )

                    snapshot_item["correct_option"] = (
                        q["correct_option"]
                    )

                elif q_type == "written":

                    snapshot_item["options"] = []
                    snapshot_item["correct_option"] = None

                snapshot.append(snapshot_item)

            # -----------------------------------------
            # GENERATE QR TOKEN
            # No expiration
            # -----------------------------------------

            raw_token = secrets.token_urlsafe(32)
            token_hash = _hash_token(raw_token)

            public_url = url_for(
                "exam.public_exam",
                token=raw_token,
                _external=True
            )

            # -----------------------------------------
            # SAVE ASSIGNMENT
            # link_expires_at = NULL
            # -----------------------------------------

            cur.execute("""
                INSERT INTO exam_assignments
                (
                    interview_id,
                    candidate_id,
                    exam_set_id,
                    selection_method,
                    exam_method,
                    question_snapshot,
                    token_hash,
                    link_expires_at,
                    total_questions,
                    exam_duration_minutes,
                    public_url,
                    created_by
                )

                VALUES (
                    %s, %s, %s, %s, 'qr',
                    %s, %s, NULL, %s, %s, %s, %s
                )

                RETURNING id

            """, (
                interview_id,
                interview["candidate_id"],
                exam_set_id,
                selection,
                Json(snapshot),
                token_hash,
                len(snapshot),
                duration,
                public_url,
                session.get("user_id")
            ))

            assignment_id = cur.fetchone()["id"]

            conn.commit()

            return redirect(
                url_for(
                    "exam.exam_qr",
                    assignment_id=assignment_id,
                    token=raw_token
                )
            )

        
        # =========================================
        # GET SUB DEPARTMENTS
        # DISTINCT BY DEPARTMENT NAME + SUB DEPARTMENT NAME
        # Same department names are treated as one.
        # =========================================

        cur.execute("""
            SELECT DISTINCT ON (
                LOWER(TRIM(d.name)),
                LOWER(TRIM(sd.sub_department_name))
            )
                sd.id,
                sd.department_id,
                sd.sub_department_name,
                d.name AS department_name

            FROM sub_departments sd

            JOIN departments d
                ON d.id = sd.department_id

            WHERE sd.is_active = TRUE
              AND sd.deleted_at IS NULL

              AND (
                  %s IS NULL
                  OR EXISTS (
                      SELECT 1
                      FROM departments scope_d
                      WHERE scope_d.id = %s
                        AND LOWER(TRIM(scope_d.name)) =
                            LOWER(TRIM(d.name))
                  )
              )

            ORDER BY
                LOWER(TRIM(d.name)),
                LOWER(TRIM(sd.sub_department_name)),
                sd.id ASC

        """, (dept_scope, dept_scope))

        sub_departments = cur.fetchall()


        # =========================================
        # GET EXAM SETS
        # Department Name based scope
        # =========================================

        cur.execute("""
            SELECT
                es.*,

                d.name AS department_name,

                sd.sub_department_name,

                COUNT(eq.id)::int AS question_count

            FROM exam_sets es

            JOIN departments d
                ON d.id = es.department_id

            JOIN sub_departments sd
                ON sd.id = es.sub_department_id
               AND sd.department_id = es.department_id

            LEFT JOIN exam_questions eq
                ON eq.exam_set_id = es.id

            WHERE es.deleted_at IS NULL
              AND es.is_active = TRUE
              AND sd.is_active = TRUE
              AND sd.deleted_at IS NULL

              AND (
                  %s IS NULL
                  OR EXISTS (
                      SELECT 1
                      FROM departments scope_d
                      WHERE scope_d.id = %s
                        AND LOWER(TRIM(scope_d.name)) =
                            LOWER(TRIM(d.name))
                  )
              )

            GROUP BY
                es.id,
                d.name,
                sd.sub_department_name

            ORDER BY
                es.exam_title ASC

        """, (dept_scope, dept_scope))

        exam_sets = cur.fetchall()

        return render_template(
            "exams/assign_exam.html",
            candidates=candidates,
            exam_sets=exam_sets,
            sub_departments=sub_departments
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Exam assignment failed"
        )

        flash(
            "Unable to assign exam. Please try again.",
            "error"
        )

        return redirect(url_for("exam.exam_assign"))

    finally:
        conn.close()


@exam_bp.route("/exams/questions")
def exam_questions_api():
    denied = _require_exam_role()
    if denied:
        return jsonify({"error": "Unauthorized"}), 401
    exam_set_id = request.args.get("exam_set_id", type=int)
    if not exam_set_id:
        return jsonify({"error": "Missing exam_set_id"}), 400
    conn = _db()
    try:
        cur = _dict_cursor(conn)
        cur.execute("""
            SELECT es.department_id FROM exam_sets es
            WHERE es.id=%s
                AND es.deleted_at IS NULL
                AND (%s IS NULL OR es.department_id=%s)
        """, (exam_set_id, _scope_department(), _scope_department()))
        if not cur.fetchone():
            return jsonify({"error": "Exam not found"}), 404
        cur.execute("""
            SELECT id, question_text FROM exam_questions
            WHERE exam_set_id=%s ORDER BY id
        """, (exam_set_id,))
        return jsonify({"questions": cur.fetchall()})
    finally:
        conn.close()


@exam_bp.route("/exams/assignments/<int:assignment_id>/preview")
def exam_preview(assignment_id):
    denied = _require_exam_role()
    if denied:
        return denied
    conn = _db()
    try:
        cur = _dict_cursor(conn)
        assignment = _get_assignment(cur, assignment_id)
        if not assignment:
            abort(404)
        if _scope_department():
            cur.execute("SELECT department_id FROM candidates WHERE id=%s",
                        (assignment["candidate_id"],))
            row = cur.fetchone()
            if not row or row["department_id"] != _scope_department():
                abort(403)
        snapshot = _json_value(assignment["question_snapshot"])
        return render_template("exams/exam_preview.html",
                               assignment=assignment, questions=snapshot)
    finally:
        conn.close()



@exam_bp.route("/exams/assignments/<int:assignment_id>/qr")
def exam_qr(assignment_id):
    denied = _require_exam_role()
    if denied:
        return denied

    token = request.args.get("token", "")

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        assignment = _get_assignment(cur, assignment_id)

        if not assignment or assignment["exam_method"] != "qr":
            abort(404)

        # Department Head Permission
        if _scope_department():
            cur.execute("""
                SELECT department_id
                FROM candidates
                WHERE id = %s
            """, (assignment["candidate_id"],))

            row = cur.fetchone()

            if not row or row["department_id"] != _scope_department():
                abort(403)

        # Verify token
        if not token or not secrets.compare_digest(
            _hash_token(token),
            assignment["token_hash"] or ""
        ):
            abort(403)

        public_url = assignment.get("public_url")

        if not public_url:
            public_url = url_for(
                "exam.public_exam",
                token=token,
                _external=True
            )

        qr_filename = f"exam_{assignment_id}.png"

        qr_path = os.path.join(
            current_app.root_path,
            "static",
            "exam_qr",
            qr_filename
        )

        os.makedirs(
            os.path.dirname(qr_path),
            exist_ok=True
        )

        try:
            import qrcode

            qrcode.make(public_url).save(qr_path)

            qr_url = url_for(
                "static",
                filename=f"exam_qr/{qr_filename}"
            )

        except ImportError:
            qr_url = None

            flash(
                "Install qrcode[pil] to generate QR images. The public link is available.",
                "warning"
            )

        return render_template(
            "exams/assign_exam.html",
            assignment=assignment,
            qr_url=qr_url,
            public_url=public_url,
            expires_at=None,
            page_mode="qr"
        )

    finally:
        conn.close()



@exam_bp.route("/exam/<token>", methods=["GET", "POST"])
def public_exam(token):
    conn = _db()

    try:
        cur = _dict_cursor(conn)

        assignment = _get_assignment_by_token(cur, token)

        if not assignment or assignment["exam_method"] != "qr":
            abort(404)

        # Already completed
        if assignment["status"] in ("submitted", "expired"):
            return render_template(
                "public_exam/exam_finished.html",
                assignment=assignment
            )

        # Already started
        if assignment["status"] == "in_progress":
            return redirect(
                url_for(
                    "exam.public_exam_take",
                    token=token
                )
            )

        # Only ready assignments can start
        if assignment["status"] != "ready":
            abort(403)

        # Validate duration
        duration = assignment.get("exam_duration_minutes")

        if not duration or duration < 1:
            current_app.logger.error(
                "Exam assignment %s has no valid duration",
                assignment["id"]
            )
            abort(400)

        # Check interview date and time
        can_start, interview_start_at = (
            _get_assignment_start_status(
                cur,
                assignment["id"]
            )
        )

        if request.method == "POST":

            if not can_start:
                flash(
                    "The examination can only be started at or after the scheduled interview date and time.",
                    "warning"
                )

                return redirect(
                    url_for(
                        "exam.public_exam",
                        token=token
                    )
                )

            # Atomic start: only one request can change ready -> in_progress.
            cur.execute("""
                UPDATE exam_assignments ea

                SET
                    status = 'in_progress',
                    started_at = NOW(),
                    exam_expires_at = (
                        NOW() +
                        make_interval(
                            mins => ea.exam_duration_minutes
                        )
                    ),
                    updated_at = NOW()

                WHERE ea.id = %s
                  AND ea.status = 'ready'
                  AND ea.exam_duration_minutes > 0

                  AND EXISTS (
                      SELECT 1
                      FROM candidate_interviews ci
                      WHERE ci.id = ea.interview_id
                        AND ci.interview_date IS NOT NULL
                        AND ci.interview_time IS NOT NULL
                        AND (
                            (
                                ci.interview_date + ci.interview_time
                            ) AT TIME ZONE 'Asia/Yangon'
                        ) <= NOW()
                  )

                RETURNING ea.id

            """, (assignment["id"],))

            started = cur.fetchone()

            if not started:
                conn.rollback()

                return redirect(
                    url_for(
                        "exam.public_exam",
                        token=token
                    )
                )

            conn.commit()

            return redirect(
                url_for(
                    "exam.public_exam_take",
                    token=token
                )
            )

        # ==================================================
        # QUESTION TYPE COUNTS (NEW)
        # ==================================================
        snapshot = _json_value(assignment.get("question_snapshot")) or []

        mcq_count = sum(
            1 for q in snapshot
            if (q.get("question_type") or "multiple_choice") == "multiple_choice"
        )
        written_count = sum(
            1 for q in snapshot
            if q.get("question_type") == "written"
        )

        # GET: show entry page with start availability
        return render_template(
            "public_exam/exam_entry.html",
            assignment=assignment,
            can_start=can_start,
            interview_start_at=interview_start_at,
            exam_duration_minutes=duration,
            mcq_count=mcq_count,           # NEW
            written_count=written_count    # NEW
        )

    finally:
        conn.close()


@exam_bp.route("/exam/<token>/take")
def public_exam_take(token):
    conn = _db()

    try:
        cur = _dict_cursor(conn)

        assignment = _get_assignment_by_token(cur, token)

        if not assignment:
            abort(404)

        if assignment["status"] == "ready":
            return redirect(url_for("exam.public_exam", token=token))

        if assignment["status"] in ("submitted", "expired"):
            return render_template(
                "public_exam/exam_finished.html",
                assignment=assignment
            )

        if assignment["status"] != "in_progress":
            abort(403)

        if _assignment_expired(assignment):
            _finalize_assignment(conn, cur, assignment)
            conn.commit()
            return render_template(
                "public_exam/exam_finished.html",
                assignment=_get_assignment_by_token(cur, token)
            )

        questions = _json_value(assignment["question_snapshot"]) or []

        
        # ==================================================
        # SAFE QUESTIONS
        # Hide empty options but preserve original indexes
        # ==================================================

        safe_questions = []

        for q in questions:

            q_type = q.get("question_type") or "multiple_choice"

            safe_q = {
                "question": q.get("question", ""),
                "question_type": q_type,
                "points": q.get("points", 1)
            }

            if q_type == "multiple_choice":

                options = q.get("options")

                if not isinstance(options, list):
                    options = []

                visible_options = []

                for option_index, option in enumerate(options):

                    if isinstance(option, dict):
                        option_text = (option.get("text") or "").strip()
                        option_label = option.get("label") or "ABCD"[option_index]

                    elif isinstance(option, str):
                        option_text = option.strip()
                        option_label = "ABCD"[option_index]

                    else:
                        option_text = ""
                        option_label = "ABCD"[option_index]

                    # Empty options are not shown to candidates
                    if not option_text:
                        continue

                    visible_options.append({
                        "index": option_index,
                        "label": option_label,
                        "text": option_text
                    })

                safe_q["options"] = visible_options

            else:
                safe_q["options"] = []

            safe_questions.append(safe_q)

        answers = _json_value(assignment["answers"]) or {}

        return render_template(
            "public_exam/exam_take.html",
            assignment=assignment,
            questions=safe_questions,
            answers=answers,
            token=token,
            expires_at=_as_utc(assignment["exam_expires_at"]).isoformat()
        )

    finally:
        conn.close()

@exam_bp.route("/exam/<token>/answer", methods=["POST"])
def public_exam_save_answer(token):

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        assignment = _get_assignment_by_token(
            cur,
            token
        )

        if (
            not assignment
            or assignment["status"] != "in_progress"
        ):
            return jsonify({
                "ok": False,
                "error": "Exam is not active."
            }), 403

        if _assignment_expired(assignment):

            _finalize_assignment(
                conn,
                cur,
                assignment
            )

            conn.commit()

            return jsonify({
                "ok": False,
                "error": "Time is over."
            }), 410

        payload = request.get_json(silent=True) or {}

        index = payload.get("question_index")
        selected = payload.get("selected_option")

        snapshot = _json_value(
            assignment["question_snapshot"]
        ) or []

        # =====================================
        # VALIDATE QUESTION INDEX
        # =====================================

        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or index >= len(snapshot)
        ):
            return jsonify({
                "ok": False,
                "error": "Invalid question."
            }), 400

        question = snapshot[index]

        q_type = (
            question.get("question_type")
            or "multiple_choice"
        )

        # =====================================
        # VALIDATE ANSWER
        # =====================================

        
        if q_type == "multiple_choice":

            options = question.get("options")

            if not isinstance(options, list):
                return jsonify({
                    "ok": False,
                    "error": "Invalid question options."
                }), 400

            if (
                not isinstance(selected, int)
                or isinstance(selected, bool)
                or selected not in range(len(options))
                or selected not in range(4)
            ):
                return jsonify({
                    "ok": False,
                    "error": "Invalid option."
                }), 400

            # Prevent selecting an empty option
            selected_option = options[selected]

            if isinstance(selected_option, dict):
                option_text = (
                    selected_option.get("text") or ""
                ).strip()

            elif isinstance(selected_option, str):
                option_text = selected_option.strip()

            else:
                option_text = ""

            if not option_text:
                return jsonify({
                    "ok": False,
                    "error": "This option is not available."
                }), 400

            answer_value = selected


        elif q_type == "written":

            if selected is None:
                selected = ""

            if not isinstance(selected, str):
                return jsonify({
                    "ok": False,
                    "error": "Invalid written answer."
                }), 400

            answer_value = selected[:5000]

        else:

            return jsonify({
                "ok": False,
                "error": "Unknown question type."
            }), 400

        # =====================================
        # SAVE ANSWER USING JSONB MERGE
        # =====================================

        answer_update = {
            str(index): answer_value
        }

        cur.execute("""
            UPDATE exam_assignments

            SET
                answers =
                    COALESCE(answers, '{}'::jsonb)
                    || %s::jsonb,

                updated_at = NOW()

            WHERE id = %s
              AND status = 'in_progress'
              AND exam_expires_at > NOW()

            RETURNING id

        """, (
            Json(answer_update),
            assignment["id"]
        ))

        saved = cur.fetchone()

        if not saved:

            conn.rollback()

            return jsonify({
                "ok": False,
                "error": "Time is over."
            }), 410

        conn.commit()

        return jsonify({
            "ok": True,
            "question_index": index
        })

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "Unable to save examination answer"
        )

        return jsonify({
            "ok": False,
            "error": "Unable to save answer."
        }), 500

    finally:
        conn.close()

@exam_bp.route("/exam/<token>/submit", methods=["POST"])
def public_exam_submit(token):
    conn = _db()

    try:
        cur = _dict_cursor(conn)

        assignment = _get_assignment_by_token(cur, token)

        if not assignment:
            abort(404)

        if assignment["status"] == "in_progress":
            _finalize_assignment(
                conn,
                cur,
                assignment
            )
            conn.commit()

        updated_assignment = _get_assignment_by_token(
            cur,
            token
        )

        return render_template(
            "public_exam/exam_finished.html",
            assignment=updated_assignment
        )

    finally:
        conn.close()

@exam_bp.route("/exams/results")
def exam_results():

    denied = _require_exam_role()
    if denied:
        return denied

    search = request.args.get("search", "").strip()
    selected_status = request.args.get("status", "").strip()

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1

    per_page = 10

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        dept_scope = _scope_department()

        # -------------------------------------------------
        # COMMON FILTER
        # -------------------------------------------------

        where_sql = """
            WHERE (%s IS NULL OR c.department_id = %s)

              AND (
                    %s = ''
                    OR CONCAT_WS(
                        ' ',
                        ea.id::text,
                        c.name,
                        COALESCE(c.position, ''),
                        COALESCE(b.name, ''),
                        COALESCE(d.name, ''),
                        COALESCE(es.exam_title, ''),
                        COALESCE(es.sub_department, ''),
                        COALESCE(ea.exam_method, ''),
                        COALESCE(ea.status, ''),
                        COALESCE(ci.interview_stage, '')
                    ) ILIKE %s
              )

              AND (
                    %s = ''
                    OR ea.status = %s
              )
        """

        filter_params = (
            dept_scope,
            dept_scope,
            search,
            f"%{search}%",
            selected_status,
            selected_status
        )

        # -------------------------------------------------
        # TOTAL RECORDS + STATISTICS
        # -------------------------------------------------

        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total_records,

                COUNT(*) FILTER (
                    WHERE ea.status = 'submitted'
                ) AS completed,

                COUNT(*) FILTER (
                    WHERE ea.status = 'in_progress'
                ) AS in_progress,

                COUNT(*) FILTER (
                    WHERE ea.status = 'ready'
                ) AS ready,

                COUNT(*) FILTER (
                    WHERE ea.status = 'expired'
                ) AS expired

            FROM public.exam_assignments ea

            INNER JOIN public.candidates c
                ON c.id = ea.candidate_id

            INNER JOIN public.departments d
                ON d.id = c.department_id

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            INNER JOIN public.exam_sets es
                ON es.id = ea.exam_set_id

            LEFT JOIN public.candidate_interviews ci
                ON ci.id = ea.interview_id

            {where_sql}
            """,
            filter_params
        )

        stats = cur.fetchone()

        total_records = stats["total_records"] or 0

        total_pages = max(
            1,
            (total_records + per_page - 1) // per_page
        )

        page = min(page, total_pages)

        offset = (page - 1) * per_page

        # -------------------------------------------------
        # FETCH PAGINATED RESULTS
        # -------------------------------------------------

        cur.execute(
            f"""
            SELECT
                ea.*,

                -- Extract token from saved public URL for QR preview route
                NULLIF(
                    substring(
                        COALESCE(ea.public_url, '')
                        FROM '/exam/([^/?]+)'
                    ),
                    ''
                ) AS public_token,

                c.name AS candidate_name,
                c.position,

                d.name AS department_name,

                b.name AS branch_name,

                es.exam_title,
                es.sub_department,

                ci.interview_stage AS interview_stage

            FROM public.exam_assignments ea

            INNER JOIN public.candidates c
                ON c.id = ea.candidate_id

            INNER JOIN public.departments d
                ON d.id = c.department_id

            LEFT JOIN public.branches b
                ON b.id = c.branch_id

            INNER JOIN public.exam_sets es
                ON es.id = ea.exam_set_id

            LEFT JOIN public.candidate_interviews ci
                ON ci.id = ea.interview_id

            {where_sql}

            ORDER BY ea.created_at DESC, ea.id DESC

            LIMIT %s OFFSET %s
            """,
            filter_params + (per_page, offset)
        )

        results = cur.fetchall()

        # =================================================
        # JSON FIELD PROCESSING (NEW - IMPORTANT!)
        # =================================================
        # question_snapshot နဲ့ answers တွေကို JSON string ကနေ
        # Python object (list/dict) အဖြစ် ပြောင်းပေးရမယ်
        for row in results:
            # Question Snapshot ကို ပြောင်းမယ်
            snapshot = row.get("question_snapshot")
            if isinstance(snapshot, str):
                try:
                    row["question_snapshot"] = json.loads(snapshot)
                except (ValueError, TypeError):
                    row["question_snapshot"] = []
            elif snapshot is None:
                row["question_snapshot"] = []

            # Answers ကို ပြောင်းမယ်
            answers = row.get("answers")
            if isinstance(answers, str):
                try:
                    row["answers"] = json.loads(answers)
                except (ValueError, TypeError):
                    row["answers"] = {}
            elif answers is None:
                row["answers"] = {}

        return render_template(
            "exams/exam_results.html",
            results=results,
            search=search,
            selected_status=selected_status,
            page=page,
            per_page=per_page,
            total_pages=total_pages,
            total_records=total_records,
            stats=stats
        )

    finally:
        conn.close()

