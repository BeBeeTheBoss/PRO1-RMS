import os
import json
import hashlib
import secrets

from functools import wraps

from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    abort,
    current_app
)

from psycopg2.extras import RealDictCursor, Json

from app.db import get_connection


eq_bp = Blueprint(
    "eq",
    __name__,
    url_prefix="/eq-tests"
)

ALLOWED_ROLES = {"super_admin", "department_head"}

SCORE_OPTIONS = [0, 2, 4, 6, 8]

# =========================================================
# PDF EQ TEST ANSWER MAPPING & RULES
# Update question numbers in each list to match your PDF
# exactly if any OCR character differed.
# =========================================================
EQ_CATEGORY_DEFINITIONS = [
    {
        "key": "fast_doer",
        "title": "မြန်မြန်ဆန်ဆန် လုပ်တတ်သူ",
        "questions": [1, 6, 11, 16, 21]
    },
    {
        "key": "meticulous",
        "title": "ဇီဇာကြောင်သူ",
        "questions": [2, 7, 12, 17, 22]
    },
    {
        "key": "harmonious",
        "title": "လူတိုင်းနှင့် သင့်မြတ်သူ",
        "questions": [3, 8, 13, 18, 23]
    },
    {
        "key": "enthusiastic",
        "title": "စိတ်အားထက်သန်သူ",
        "questions": [4, 9, 14, 19, 24]
    },
    {
        "key": "responsible",
        "title": "တာဝန်ကျေပွန်သူ",
        "questions": [5, 10, 15, 20, 25]
    }
]


# =========================================================
# DATABASE HELPERS
# =========================================================

def _db():
    return get_connection()


def _dict_cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def _logged_in():
    return bool(session.get("user_id"))


def _require_eq_role():
    if not _logged_in():
        return redirect(url_for("main.login"))

    if session.get("role") not in ALLOWED_ROLES:
        abort(403)

    return None


def super_admin_required(view):

    @wraps(view)
    def wrapped_view(*args, **kwargs):

        if not session.get("user_id"):
            return redirect(url_for("main.login"))

        if session.get("role") != "super_admin":
            abort(403)

        return view(*args, **kwargs)

    return wrapped_view


def _clean_questions(raw_questions):

    questions = []

    for value in raw_questions:

        value = (value or "").strip()

        if value:
            questions.append(value)

    return questions


def _json_value(value):

    if value is None:
        return {}

    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return {}

    return value


def _hash_eq_token(token):

    return hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()


def _make_eq_token():

    token = secrets.token_urlsafe(32)

    return token, _hash_eq_token(token)


def _eq_question_snapshot(cur, test_id):

    cur.execute("""
        SELECT
            id,
            question_number,
            question_text
        FROM eq_test_questions
        WHERE eq_test_id = %s
          AND is_active = TRUE
        ORDER BY question_number, id
    """, (test_id,))

    rows = cur.fetchall()

    return [
        {
            "question_id": row["id"],
            "question_number": row["question_number"],
            "question_text": row["question_text"]
        }
        for row in rows
    ]


def _get_eq_qr_url(attempt_id, public_url=None):
    qr_folder = os.path.join(
        current_app.static_folder,
        "eq_qr"
    )
    filename = f"eq_attempt_{attempt_id}.png"
    file_path = os.path.join(qr_folder, filename)

    if os.path.exists(file_path):
        return url_for("static", filename=f"eq_qr/{filename}")

    if public_url:
        return _generate_eq_qr(attempt_id, public_url)

    return None


def _generate_eq_qr(attempt_id, public_url):

    try:
        import qrcode

        qr_folder = os.path.join(
            current_app.static_folder,
            "eq_qr"
        )

        os.makedirs(qr_folder, exist_ok=True)

        filename = f"eq_attempt_{attempt_id}.png"

        file_path = os.path.join(
            qr_folder,
            filename
        )

        qr = qrcode.QRCode(
            version=2,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4
        )

        qr.add_data(public_url)
        qr.make(fit=True)

        image = qr.make_image(
            fill_color="black",
            back_color="white"
        )

        image.save(file_path)

        return url_for(
            "static",
            filename=f"eq_qr/{filename}"
        )

    except Exception:

        current_app.logger.exception(
            "EQ QR generation failed"
        )

        return None


def _build_detailed_answers(snapshot, answers_map):
    snapshot_list = _json_value(snapshot)
    answers_dict = _json_value(answers_map)

    if not isinstance(snapshot_list, list):
        snapshot_list = []

    if not isinstance(answers_dict, dict):
        answers_dict = {}

    score_labels = {
        0: "လုံးဝမတူ",
        2: "မတူသလောက်",
        4: "တစ်ခါတစ်ရံတူ",
        6: "အတော်တူ",
        8: "လုံးဝတူ"
    }

    detailed = []
    for idx, q in enumerate(snapshot_list, start=1):
        qid = q.get("question_id")
        q_num = q.get("question_number") or idx
        q_text = q.get("question_text", "")
        raw_score = answers_dict.get(str(qid))

        try:
            score_val = int(raw_score) if raw_score is not None else None
        except (TypeError, ValueError):
            score_val = None

        detailed.append({
            "question_id": qid,
            "question_number": q_num,
            "question_text": q_text,
            "score": score_val,
            "score_label": score_labels.get(score_val, "မဖြေရသေး")
        })

    return detailed


def _evaluate_eq_suggestion(snapshot, answers_map):
    snapshot_list = _json_value(snapshot)
    answers_dict = _json_value(answers_map)

    if not isinstance(snapshot_list, list):
        snapshot_list = []

    if not isinstance(answers_dict, dict):
        answers_dict = {}

    score_by_q_number = {}
    for idx, q in enumerate(snapshot_list, start=1):
        q_num = q.get("question_number") or idx
        qid = q.get("question_id")
        raw_score = answers_dict.get(str(qid))
        try:
            score_val = int(raw_score) if raw_score is not None else 0
        except (TypeError, ValueError):
            score_val = 0
        score_by_q_number[int(q_num)] = score_val

    category_results = []
    for cat in EQ_CATEGORY_DEFINITIONS:
        q_nums = cat["questions"]
        cat_total = sum(score_by_q_number.get(num, 0) for num in q_nums)
        items = [
            {
                "question_number": num,
                "score": score_by_q_number.get(num, 0)
            }
            for num in q_nums
        ]
        category_results.append({
            "key": cat["key"],
            "title": cat["title"],
            "questions": items,
            "total": cat_total
        })

    over_30_cats = [c for c in category_results if c["total"] > 30]
    between_25_30_cats = [c for c in category_results if 25 <= c["total"] <= 30]
    max_score = max([c["total"] for c in category_results], default=0)

    if len(over_30_cats) >= 2:
        names = "၊ ".join(c["title"] for c in over_30_cats)
        summary_level = "လုပ်ငန်းခွင်တွင် အတော်အသင့် အဓိကကျသူ"
        suggestion = (
            f"ကော်လံနှစ်မျိုးနှင့်အထက် အမှတ် (၃၀) ကျော်ရရှိပါသောကြောင့် ({names}) "
            f"လုပ်ငန်းခွင်တွင် အတော်အသင့် အဓိကကျသူဟု ဆိုနိုင်ပါသည်။"
        )
    elif len(over_30_cats) == 1:
        top_cat = over_30_cats[0]
        summary_level = f"{top_cat['title']} အမူအကျင့်ရှိသူ"
        suggestion = (
            f"အမှတ် (၃၀) နှင့်အထက်ကျော်သော ကော်လံတွင် တည်ရှိပါသောကြောင့် "
            f"\"{top_cat['title']}\" အမူအကျင့်ရှိသူ ဖြစ်ပါသည်။"
        )
    elif between_25_30_cats:
        preferred_cats = [c for c in between_25_30_cats if c["total"] == max_score]
        names = "၊ ".join(c["title"] for c in preferred_cats)
        summary_level = f"{names} အမူအကျင့်ကို နှစ်သက်သူအဆင့်"
        suggestion = (
            f"အမြင့်ဆုံးအမှတ်မှာ အမှတ် (၂၅) နှင့် (၃၀) ကြားတွင်သာရှိပါသောကြောင့် "
            f"\"{names}\" အမူအကျင့်ကို နှစ်သက်သူအဆင့်ရှိသူဟု သတ်မှတ်နိုင်ပါသည်။"
        )
    else:
        summary_level = "မိမိအလုပ်/ကိစ္စကိုသာ အာရုံစိုက်သူ"
        suggestion = (
            "(၂၅) မှတ်အောက် အမှတ်များသာရသူဖြစ်ပါသောကြောင့် အာရုံစူးစိုက်မှုကောင်းပြီး၊ "
            "မိမိအလုပ်၊ မိမိကိစ္စကိုသာ စိတ်ဝင်စားတတ်သူဖြစ်ပါသည်။ "
            "အခြားသူများ၏ကိစ္စဆိုလျှင် စိတ်ဝင်စားတတ်သူ မဟုတ်ပါ။"
        )

    return {
        "categories": category_results,
        "summary_level": summary_level,
        "suggestion": suggestion
    }



def _get_eq_attempt_by_token(cur, token):

    token_hash = _hash_eq_token(token)

    cur.execute("""
        SELECT
            a.*,

            c.name AS candidate_name,
            c.id AS candidate_id,

            s.test_title,

            ci.interview_date,
            ci.interview_time,
            ci.interviewer,
            ci.status AS interview_status

        FROM eq_test_attempts a

        INNER JOIN candidates c
            ON c.id = a.candidate_id

        INNER JOIN eq_test_sets s
            ON s.id = a.eq_test_id

        INNER JOIN candidate_interviews ci
            ON ci.id = a.interview_id

        WHERE a.token_hash = %s

        LIMIT 1
    """, (token_hash,))

    return cur.fetchone()


def _interview_time_reached(attempt):

    """
    interview_date + interview_time are stored as local
    Yangon date/time without timezone.

    Compare against Yangon local database time.
    """

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        cur.execute("""
            SELECT
                (
                    %s::date + %s::time
                ) <= (
                    NOW() AT TIME ZONE 'Asia/Yangon'
                ) AS can_start
        """, (
            attempt["interview_date"],
            attempt["interview_time"]
        ))

        row = cur.fetchone()

        return bool(row and row["can_start"])

    finally:
        conn.close()


# =========================================================
# EQ TEST LIST
# =========================================================

@eq_bp.route("/", methods=["GET"])
@super_admin_required
def eq_list():

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        cur.execute("""
            SELECT
                s.id,
                s.test_title,
                s.description,
                s.status,
                s.created_at,
                s.updated_at,
                COUNT(q.id) AS question_count
            FROM eq_test_sets s
            LEFT JOIN eq_test_questions q
                ON q.eq_test_id = s.id
            GROUP BY s.id
            ORDER BY s.created_at DESC, s.id DESC
        """)

        tests = cur.fetchall()

        return render_template(
            "eq/list.html",
            tests=tests
        )

    finally:
        conn.close()


# =========================================================
# CREATE EQ TEST
# =========================================================

@eq_bp.route("/create", methods=["GET", "POST"])
@super_admin_required
def eq_create():

    denied = _require_eq_role()

    if denied:
        return denied

    if request.method == "POST":

        test_title = (
            request.form.get("test_title") or ""
        ).strip()

        description = (
            request.form.get("description") or ""
        ).strip()

        questions = _clean_questions(
            request.form.getlist("question_text[]")
        )

        if not test_title:
            flash(
                "Please enter EQ Test title.",
                "danger"
            )
            return redirect(url_for("eq.eq_create"))

        if not questions:
            flash(
                "Please add at least one question.",
                "danger"
            )
            return redirect(url_for("eq.eq_create"))

        conn = _db()

        try:
            cur = _dict_cursor(conn)

            cur.execute("""
                INSERT INTO eq_test_sets (
                    test_title,
                    description,
                    status
                )
                VALUES (%s, %s, 'active')
                RETURNING id
            """, (
                test_title,
                description
            ))

            test_id = cur.fetchone()["id"]

            for number, question in enumerate(
                questions,
                start=1
            ):

                cur.execute("""
                    INSERT INTO eq_test_questions (
                        eq_test_id,
                        question_number,
                        question_text,
                        is_active
                    )
                    VALUES (%s, %s, %s, TRUE)
                """, (
                    test_id,
                    number,
                    question
                ))

            conn.commit()

            flash(
                "EQ Test created successfully.",
                "success"
            )

            return redirect(
                url_for("eq.eq_view", test_id=test_id)
            )

        except Exception:

            conn.rollback()

            current_app.logger.exception(
                "EQ Test creation failed"
            )

            flash(
                "Unable to create EQ Test.",
                "danger"
            )

            return redirect(url_for("eq.eq_create"))

        finally:
            conn.close()

    return render_template("eq/create.html")


# =========================================================
# VIEW EQ TEST
# =========================================================

@eq_bp.route("/<int:test_id>", methods=["GET"])
@super_admin_required
def eq_view(test_id):

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    PER_PAGE = 10

    try:
        cur = _dict_cursor(conn)

        # ------------------------------------------
        # LOAD EQ TEST
        # ------------------------------------------
        cur.execute("""
            SELECT *
            FROM eq_test_sets
            WHERE id = %s
        """, (test_id,))

        test = cur.fetchone()

        if not test:
            abort(404)

        # ------------------------------------------
        # TOTAL QUESTION COUNT
        # ------------------------------------------
        cur.execute("""
            SELECT COUNT(*)
            FROM eq_test_questions
            WHERE eq_test_id = %s
        """, (test_id,))

        total_questions = cur.fetchone()["count"]

        total_pages = max(
            1,
            (total_questions + PER_PAGE - 1) // PER_PAGE
        )

        # ------------------------------------------
        # CURRENT PAGE
        # ------------------------------------------
        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1

        page = max(1, min(page, total_pages))

        offset = (page - 1) * PER_PAGE

        # ------------------------------------------
        # LOAD QUESTIONS — PAGINATION
        # ------------------------------------------
        cur.execute("""
            SELECT
                id,
                question_number,
                question_text,
                is_active
            FROM eq_test_questions
            WHERE eq_test_id = %s
            ORDER BY question_number, id
            LIMIT %s OFFSET %s
        """, (
            test_id,
            PER_PAGE,
            offset
        ))

        questions = cur.fetchall()

        # ------------------------------------------
        # PAGE NUMBERS
        # ------------------------------------------
        page_numbers = []

        if total_pages <= 7:
            page_numbers = list(range(1, total_pages + 1))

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
                total_pages
            ])

        return render_template(
            "eq/view.html",
            test=test,
            questions=questions,
            score_options=SCORE_OPTIONS,

            # PAGINATION
            page=page,
            per_page=PER_PAGE,
            total_questions=total_questions,
            total_pages=total_pages,
            page_numbers=page_numbers,
            offset=offset
        )

    finally:
        conn.close()

# =========================================================
# EDIT EQ TEST
# Preserve existing question IDs
# =========================================================

@eq_bp.route("/<int:test_id>/edit", methods=["GET", "POST"])
@super_admin_required
def eq_edit(test_id):

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        cur.execute("""
            SELECT *
            FROM eq_test_sets
            WHERE id = %s
            FOR UPDATE
        """, (test_id,))

        test = cur.fetchone()

        if not test:
            abort(404)

        if request.method == "POST":

            test_title = (
                request.form.get("test_title") or ""
            ).strip()

            description = (
                request.form.get("description") or ""
            ).strip()

            status = request.form.get(
                "status",
                "active"
            )

            raw_ids = request.form.getlist(
                "question_id[]"
            )

            raw_questions = request.form.getlist(
                "question_text[]"
            )

            if not test_title:
                flash(
                    "Please enter EQ Test title.",
                    "danger"
                )

                return redirect(
                    url_for("eq.eq_edit", test_id=test_id)
                )

            if status not in ("active", "inactive"):
                status = "active"

            if len(raw_ids) != len(raw_questions):
                flash(
                    "Invalid question data.",
                    "danger"
                )

                return redirect(
                    url_for("eq.eq_edit", test_id=test_id)
                )

            submitted_questions = []

            submitted_ids = set()

            for raw_id, raw_text in zip(
                raw_ids,
                raw_questions
            ):

                question_text = (
                    raw_text or ""
                ).strip()

                raw_id = (raw_id or "").strip()

                if not question_text:
                    continue

                question_id = None

                if raw_id:

                    try:
                        question_id = int(raw_id)
                    except ValueError:
                        raise ValueError(
                            "Invalid question ID."
                        )

                    if question_id <= 0:
                        raise ValueError(
                            "Invalid question ID."
                        )

                    if question_id in submitted_ids:
                        raise ValueError(
                            "Duplicate question ID."
                        )

                    submitted_ids.add(question_id)

                submitted_questions.append({
                    "id": question_id,
                    "text": question_text
                })

            if not submitted_questions:
                flash(
                    "Please add at least one question.",
                    "danger"
                )

                return redirect(
                    url_for("eq.eq_edit", test_id=test_id)
                )

            cur.execute("""
                SELECT id
                FROM eq_test_questions
                WHERE eq_test_id = %s
                FOR UPDATE
            """, (test_id,))

            existing_rows = cur.fetchall()

            existing_ids = {
                row["id"]
                for row in existing_rows
            }

            if not submitted_ids.issubset(existing_ids):
                flash(
                    "Invalid question reference.",
                    "danger"
                )

                return redirect(
                    url_for("eq.eq_edit", test_id=test_id)
                )

            cur.execute("""
                UPDATE eq_test_sets
                SET
                    test_title = %s,
                    description = %s,
                    status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (
                test_title,
                description,
                status,
                test_id
            ))

            cur.execute("""
                UPDATE eq_test_questions
                SET question_number = -id
                WHERE eq_test_id = %s
            """, (test_id,))

            kept_ids = []

            for number, item in enumerate(
                submitted_questions,
                start=1
            ):

                question_id = item["id"]
                question_text = item["text"]

                if question_id:

                    cur.execute("""
                        UPDATE eq_test_questions
                        SET
                            question_number = %s,
                            question_text = %s,
                            is_active = TRUE,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                          AND eq_test_id = %s
                    """, (
                        number,
                        question_text,
                        question_id,
                        test_id
                    ))

                    kept_ids.append(question_id)

                else:

                    cur.execute("""
                        INSERT INTO eq_test_questions (
                            eq_test_id,
                            question_number,
                            question_text,
                            is_active
                        )
                        VALUES (%s, %s, %s, TRUE)
                    """, (
                        test_id,
                        number,
                        question_text
                    ))

            removed_ids = existing_ids - set(kept_ids)

            if removed_ids:

                cur.execute("""
                    DELETE FROM eq_test_questions
                    WHERE eq_test_id = %s
                      AND id = ANY(%s)
                """, (
                    test_id,
                    list(removed_ids)
                ))

            conn.commit()

            flash(
                "EQ Test updated successfully. Previous candidate results are preserved.",
                "success"
            )

            return redirect(
                url_for("eq.eq_view", test_id=test_id)
            )

        cur.execute("""
            SELECT
                id,
                question_number,
                question_text,
                is_active
            FROM eq_test_questions
            WHERE eq_test_id = %s
            ORDER BY question_number, id
        """, (test_id,))

        questions = cur.fetchall()

        return render_template(
            "eq/edit.html",
            test=test,
            questions=questions
        )

    except ValueError as exc:

        conn.rollback()

        flash(
            str(exc),
            "danger"
        )

        return redirect(
            url_for("eq.eq_edit", test_id=test_id)
        )

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "EQ Test edit failed"
        )

        flash(
            "Unable to update EQ Test.",
            "danger"
        )

        return redirect(url_for("eq.eq_list"))

    finally:
        conn.close()


# =========================================================
# DELETE EQ TEST
# =========================================================

@eq_bp.route("/<int:test_id>/delete", methods=["POST"])
@super_admin_required
def eq_delete(test_id):

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        cur.execute("""
            SELECT COUNT(*) AS attempt_count
            FROM eq_test_attempts
            WHERE eq_test_id = %s
        """, (test_id,))

        attempt_count = cur.fetchone()["attempt_count"]

        if attempt_count:
            flash(
                "This EQ Test has candidate history and cannot be deleted. Please set it inactive instead.",
                "warning"
            )

            return redirect(url_for("eq.eq_list"))

        cur.execute("""
            DELETE FROM eq_test_sets
            WHERE id = %s
            RETURNING id
        """, (test_id,))

        deleted = cur.fetchone()

        if not deleted:
            flash(
                "EQ Test not found.",
                "warning"
            )
        else:
            conn.commit()

            flash(
                "EQ Test deleted successfully.",
                "success"
            )

        return redirect(url_for("eq.eq_list"))

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "EQ Test deletion failed"
        )

        flash(
            "Unable to delete EQ Test.",
            "danger"
        )

        return redirect(url_for("eq.eq_list"))

    finally:
        conn.close()


# =========================================================
# ASSIGN EQ TEST
# FIRST INTERVIEW ONLY
# =========================================================

@eq_bp.route("/assign", methods=["GET", "POST"])
@super_admin_required
def eq_assign():

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        if request.method == "POST":

            interview_id = request.form.get(
                "interview_id",
                type=int
            )

            test_id = request.form.get(
                "eq_test_id",
                type=int
            )

            current_app.logger.info(
                "EQ ASSIGN FORM DATA: %s",
                request.form.to_dict()
            )

            current_app.logger.info(
                "EQ INTERVIEW ID: %s | EQ TEST ID: %s",
                interview_id,
                test_id
            )

            if not interview_id or not test_id:
                flash(
                    "Please select a candidate and EQ Test.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            # =========================================
            # 1. GET SELECTED INTERVIEW
            # =========================================
            cur.execute("""
                SELECT
                    ci.id,
                    ci.candidate_id,
                    ci.interview_stage,
                    ci.interview_date,
                    ci.interview_time,
                    ci.interviewer,
                    ci.status AS interview_status
                FROM candidate_interviews ci
                WHERE ci.id = %s
                FOR UPDATE
            """, (interview_id,))

            interview = cur.fetchone()

            if not interview:
                flash(
                    "Interview schedule not found.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            # =========================================
            # 2. ALLOW FIRST AND SECOND INTERVIEW
            # =========================================
            allowed_stages = {
                "first_interview",
                "second_interview"
            }

            if interview["interview_stage"] not in allowed_stages:
                flash(
                    "EQ Test can only be assigned to First Interview "
                    "or Second Interview candidates.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            if interview["interview_status"] != "scheduled":
                flash(
                    "Only scheduled interviews can receive an EQ Test.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            candidate_id = interview["candidate_id"]

            # =========================================
            # 3. CHECK EXISTING EQ ATTEMPT
            # ONE ATTEMPT PER CANDIDATE
            # =========================================
            cur.execute("""
                SELECT
                    id,
                    eq_test_id,
                    status
                FROM eq_test_attempts
                WHERE candidate_id = %s
                FOR UPDATE
            """, (candidate_id,))

            existing = cur.fetchone()

            if existing:

                flash(
                    "This candidate already has an EQ Test record. "
                    "Each candidate can take the EQ Test only once.",
                    "warning"
                )

                return redirect(url_for("eq.eq_assign"))

            # =========================================
            # 4. GET ACTIVE EQ TEST
            # =========================================
            cur.execute("""
                SELECT
                    id,
                    test_title,
                    description
                FROM eq_test_sets
                WHERE id = %s
                  AND status = 'active'
            """, (test_id,))

            test = cur.fetchone()

            if not test:
                flash(
                    "Selected EQ Test is not active.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            # =========================================
            # 5. CREATE QUESTION SNAPSHOT
            # =========================================
            snapshot = _eq_question_snapshot(
                cur,
                test_id
            )

            if not snapshot:
                flash(
                    "This EQ Test has no active questions.",
                    "danger"
                )
                return redirect(url_for("eq.eq_assign"))

            # =========================================
            # 6. GENERATE PUBLIC TOKEN
            # =========================================
            token, token_hash = _make_eq_token()

            # =========================================
            # 7. CREATE EQ ATTEMPT
            # =========================================
            cur.execute("""
                INSERT INTO eq_test_attempts (
                    eq_test_id,
                    candidate_id,
                    interview_id,
                    interview_stage,
                    token_hash,
                    access_token,
                    status,
                    question_snapshot,
                    answers,
                    question_count
                )
                VALUES (
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    'assigned',
                    %s,
                    '{}'::jsonb,
                    %s
                )
                RETURNING id
            """, (
                test_id,
                candidate_id,
                interview_id,
                interview["interview_stage"],
                token_hash,
                token,
                Json(snapshot),
                len(snapshot)
            ))

            attempt_id = cur.fetchone()["id"]

            conn.commit()

            # =========================================
            # 8. GENERATE PUBLIC URL AND QR
            # =========================================
            public_url = url_for(
                "eq.eq_public_entry",
                token=token,
                _external=True
            )

            qr_url = _generate_eq_qr(
                attempt_id,
                public_url
            )

            return render_template(
                "eq/assign.html",
                attempt_id=attempt_id,
                candidate_id=candidate_id,
                interview=interview,
                test=test,
                public_url=public_url,
                qr_url=qr_url
            )

        # =============================================
        # GET: LOAD ELIGIBLE CANDIDATES
        #
        # 1. First Interview + Scheduled
        # 2. Second Interview + Scheduled
        # 3. No existing EQ attempt
        # 4. One candidate appears only once
        # =============================================
        cur.execute("""
            SELECT DISTINCT ON (ci.candidate_id)

                ci.id AS interview_id,
                ci.candidate_id,
                c.name AS candidate_name,

                ci.interview_stage,
                ci.interview_date,
                ci.interview_time,
                ci.interviewer,

                ci.status AS interview_status

            FROM candidate_interviews ci

            INNER JOIN candidates c
                ON c.id = ci.candidate_id

            LEFT JOIN eq_test_attempts a
                ON a.candidate_id = ci.candidate_id

            WHERE ci.interview_stage IN (
                    'first_interview',
                    'second_interview'
                )

              AND ci.status = 'scheduled'

              AND a.id IS NULL

            ORDER BY
                ci.candidate_id,

                CASE
                    WHEN ci.interview_stage = 'second_interview'
                    THEN 1
                    ELSE 0
                END DESC,

                ci.interview_date DESC NULLS LAST,
                ci.interview_time DESC NULLS LAST,
                ci.id DESC
        """)

        interviews = cur.fetchall()

        # =============================================
        # LOAD ACTIVE EQ TESTS
        # =============================================
        cur.execute("""
            SELECT
                id,
                test_title,
                description
            FROM eq_test_sets
            WHERE status = 'active'
            ORDER BY test_title ASC
        """)

        tests = cur.fetchall()

        return render_template(
            "eq/assign.html",
            interviews=interviews,
            tests=tests
        )

    except Exception:

        conn.rollback()

        current_app.logger.exception(
            "EQ Test assignment failed"
        )

        flash(
            "Unable to assign EQ Test. Please try again.",
            "danger"
        )

        return redirect(url_for("eq.eq_assign"))

    finally:
        conn.close()


# =====================================================
# EQ ASSIGNMENT RESULTS
# =====================================================

@eq_bp.route("/results", methods=["GET"])
@super_admin_required
def eq_results():

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        search = (
            request.args.get("search") or ""
        ).strip()

        status = (
            request.args.get("status") or ""
        ).strip().lower()

        allowed_statuses = {
            "assigned",
            "in_progress",
            "completed"
        }

        if status not in allowed_statuses:
            status = ""

        cur.execute("""
            SELECT
                a.id AS attempt_id,
                a.candidate_id,
                c.name AS candidate_name,

                a.eq_test_id,
                s.test_title,

                a.interview_id,
                ci.interview_stage,
                ci.interview_date,
                ci.interview_time,
                ci.interviewer,

                a.access_token,
                a.question_snapshot,
                a.answers,
                a.status,
                a.total_score,
                a.question_count,

                a.assigned_at,
                a.started_at,
                a.submitted_at

            FROM eq_test_attempts a

            INNER JOIN candidates c
                ON c.id = a.candidate_id

            INNER JOIN eq_test_sets s
                ON s.id = a.eq_test_id

            INNER JOIN candidate_interviews ci
                ON ci.id = a.interview_id

            WHERE
                (
                    %s = ''
                    OR c.name ILIKE %s
                    OR CAST(c.id AS TEXT) ILIKE %s
                    OR s.test_title ILIKE %s
                )

                AND (
                    %s = ''
                    OR a.status = %s
                )

            ORDER BY
                a.assigned_at DESC,
                a.id DESC
        """, (
            search,
            f"%{search}%",
            f"%{search}%",
            f"%{search}%",
            status,
            status
        ))

        raw_attempts = cur.fetchall()
        attempts = []

        for row in raw_attempts:
            item = dict(row)
            if item.get("access_token"):
                item["public_url"] = url_for(
                    "eq.eq_public_entry",
                    token=item["access_token"],
                    _external=True
                )
                item["qr_url"] = _get_eq_qr_url(
                    item["attempt_id"],
                    item["public_url"]
                )
            else:
                item["public_url"] = None
                item["qr_url"] = _get_eq_qr_url(item["attempt_id"])

            if item["status"] == "completed":
                eval_data = _evaluate_eq_suggestion(
                    item.get("question_snapshot"),
                    item.get("answers")
                )
                item["suggestion_summary"] = eval_data["summary_level"]
            else:
                item["suggestion_summary"] = None

            attempts.append(item)

            
        # =========================================
        # PAGINATION - 10 ROWS PER PAGE
        # =========================================
        per_page = 10

        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1

        total_attempts = len(attempts)

        total_pages = max(
            1,
            (total_attempts + per_page - 1) // per_page
        )

        page = max(1, min(page, total_pages))

        start_index = (page - 1) * per_page

        attempts = attempts[
            start_index:start_index + per_page
        ]

        cur.execute("""
            SELECT
                COUNT(*) AS total_assignments,

                COUNT(*) FILTER (
                    WHERE status = 'assigned'
                ) AS assigned_count,

                COUNT(*) FILTER (
                    WHERE status = 'in_progress'
                ) AS in_progress_count,

                COUNT(*) FILTER (
                    WHERE status = 'completed'
                ) AS completed_count

            FROM eq_test_attempts
        """)

        summary = cur.fetchone()

        
        return render_template(
            "eq/results.html",
            attempts=attempts,
            summary=summary,
            search=search,
            selected_status=status,
            page=page,
            per_page=per_page,
            total_pages=total_pages,
            total_attempts=total_attempts
        )


    except Exception:

        current_app.logger.exception(
            "EQ Results loading failed"
        )

        flash(
            "Unable to load EQ assignment results.",
            "danger"
        )

        return redirect(url_for("eq.eq_assign"))

    finally:
        conn.close()


# =====================================================
# VIEW SINGLE ATTEMPT RESULT + ANSWERS + SUGGESTION
# =====================================================

@eq_bp.route("/results/<int:attempt_id>", methods=["GET"])
@super_admin_required
def eq_view_result(attempt_id):

    denied = _require_eq_role()

    if denied:
        return denied

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        cur.execute("""
            SELECT
                a.*,
                c.name AS candidate_name,
                s.test_title,
                s.description AS test_description,
                ci.interview_stage,
                ci.interview_date,
                ci.interview_time,
                ci.interviewer,
                ci.status AS interview_status
            FROM eq_test_attempts a
            INNER JOIN candidates c
                ON c.id = a.candidate_id
            INNER JOIN eq_test_sets s
                ON s.id = a.eq_test_id
            INNER JOIN candidate_interviews ci
                ON ci.id = a.interview_id
            WHERE a.id = %s
        """, (attempt_id,))

        attempt = cur.fetchone()

        if not attempt:
            abort(404)

        detailed_answers = _build_detailed_answers(
            attempt.get("question_snapshot"),
            attempt.get("answers")
        )

        evaluation = _evaluate_eq_suggestion(
            attempt.get("question_snapshot"),
            attempt.get("answers")
        )

        public_url = None
        if attempt.get("access_token"):
            public_url = url_for(
                "eq.eq_public_entry",
                token=attempt["access_token"],
                _external=True
            )

        qr_url = _get_eq_qr_url(
            attempt["id"],
            public_url
        )

        return render_template(
            "eq/view_results.html",
            attempt=attempt,
            detailed_answers=detailed_answers,
            evaluation=evaluation,
            public_url=public_url,
            qr_url=qr_url
        )

    except Exception:

        current_app.logger.exception(
            "EQ View result failed"
        )

        flash(
            "Unable to load EQ result details.",
            "danger"
        )

        return redirect(url_for("eq.eq_results"))

    finally:
        conn.close()


# =========================================================
# PUBLIC EQ ENTRY
# Candidate opens QR / Link
# =========================================================



@eq_bp.route("/public/<token>", methods=["GET", "POST"])
def eq_public_entry(token):

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        attempt = _get_eq_attempt_by_token(cur, token)

        if not attempt:
            abort(404)

        if attempt["interview_status"] == "cancelled":
            return render_template(
                "eq/public_finished.html",
                message="This interview has been cancelled."
            )

        if attempt["status"] == "completed":
            return render_template(
                "eq/public_finished.html",
                message="You have already completed the EQ Test."
            )

        cur.execute("""
            SELECT
                (
                    ci.interview_date + ci.interview_time
                ) <= (
                    NOW() AT TIME ZONE 'Asia/Yangon'
                ) AS can_start
            FROM candidate_interviews ci
            WHERE ci.id = %s
        """, (attempt["interview_id"],))

        time_result = cur.fetchone()

        can_start = bool(
            time_result and time_result["can_start"]
        )

        if not can_start:
            return render_template(
                "eq/public_entry.html",
                attempt=attempt,
                can_start=False
            )

        if request.method == "POST":

            cur.execute("""
                UPDATE eq_test_attempts a
                SET
                    status = 'in_progress',
                    started_at = COALESCE(
                        a.started_at,
                        CURRENT_TIMESTAMP
                    ),
                    updated_at = CURRENT_TIMESTAMP
                FROM candidate_interviews ci
                WHERE a.id = %s
                  AND ci.id = a.interview_id
                  AND ci.status = 'scheduled'
                  AND ci.interview_stage = a.interview_stage
                  AND (
                        ci.interview_date + ci.interview_time
                    ) <= (
                        NOW() AT TIME ZONE 'Asia/Yangon'
                    )
                  AND a.status IN ('assigned', 'in_progress')
                RETURNING a.id
            """, (attempt["id"],))

            started = cur.fetchone()

            conn.commit()

            if not started:

                cur.execute("""
                    SELECT
                        a.status,
                        ci.status AS interview_status,
                        ci.interview_stage AS interview_stage
                    FROM eq_test_attempts a
                    INNER JOIN candidate_interviews ci
                        ON ci.id = a.interview_id
                    WHERE a.id = %s
                """, (attempt["id"],))

                current_attempt = cur.fetchone()

                if not current_attempt:
                    return render_template(
                        "eq/public_finished.html",
                        message="EQ Test attempt not found."
                    )

                if current_attempt["status"] == "completed":
                    return render_template(
                        "eq/public_finished.html",
                        message="You have already completed the EQ Test."
                    )

                if current_attempt["interview_status"] != "scheduled":
                    return render_template(
                        "eq/public_finished.html",
                        message="This interview is no longer available."
                    )

                return render_template(
                    "eq/public_finished.html",
                    message="Unable to start EQ Test. Please contact the recruitment team."
                )

            return redirect(
                url_for(
                    "eq.eq_public_take",
                    token=token
                )
            )

        return render_template(
            "eq/public_entry.html",
            attempt=attempt,
            can_start=True
        )

    except Exception:
        conn.rollback()

        current_app.logger.exception(
            "EQ public entry failed"
        )

        abort(500)

    finally:
        conn.close()


# =========================================================
# PUBLIC EQ TEST
# Candidate submits answers
# =========================================================

@eq_bp.route("/public/<token>/take", methods=["GET", "POST"])
def eq_public_take(token):

    conn = _db()

    try:
        cur = _dict_cursor(conn)

        attempt = _get_eq_attempt_by_token(
            cur,
            token
        )

        if not attempt:
            abort(404)

        if attempt["interview_status"] == "cancelled":

            return render_template(
                "eq/public_finished.html",
                message="This interview has been cancelled."
            )

        if attempt["status"] == "completed":

            return render_template(
                "eq/public_finished.html",
                message="You have already completed the EQ Test."
            )

        if attempt["status"] != "in_progress":
            return redirect(
                url_for(
                    "eq.eq_public_entry",
                    token=token
                )
            )

        snapshot = _json_value(
            attempt["question_snapshot"]
        )

        if not isinstance(snapshot, list) or not snapshot:
            abort(404)

        if request.method == "POST":

            answers = {}

            total_score = 0

            for question in snapshot:

                question_id = str(
                    question["question_id"]
                )

                raw_score = request.form.get(
                    f"answer_{question_id}"
                )

                if raw_score is None:
                    flash(
                        "Please answer all questions.",
                        "danger"
                    )

                    return render_template(
                        "eq/public_take.html",
                        attempt=attempt,
                        questions=snapshot,
                        score_options=SCORE_OPTIONS,
                        previous_answers=request.form
                    )

                try:
                    score = int(raw_score)
                except (TypeError, ValueError):
                    abort(400)

                if score not in SCORE_OPTIONS:
                    abort(400)

                answers[question_id] = score

                total_score += score

            cur.execute("""
                UPDATE eq_test_attempts
                SET
                    answers = %s,
                    total_score = %s,
                    question_count = %s,
                    status = 'completed',
                    submitted_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                  AND status = 'in_progress'
                RETURNING id
            """, (
                Json(answers),
                total_score,
                len(snapshot),
                attempt["id"]
            ))

            completed = cur.fetchone()

            if not completed:

                conn.rollback()

                return render_template(
                    "eq/public_finished.html",
                    message="This EQ Test has already been submitted."
                )

            conn.commit()

            return render_template(
                "eq/public_finished.html",
                message="Your EQ Test has been submitted successfully."
            )

        return render_template(
            "eq/public_take.html",
            attempt=attempt,
            questions=snapshot,
            score_options=SCORE_OPTIONS,
            previous_answers={}
        )

    finally:
        conn.close()