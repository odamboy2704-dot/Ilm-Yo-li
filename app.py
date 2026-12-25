import hashlib
import io
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from functools import wraps

from flask import (
    Flask,
    jsonify,
    request,
    send_file,
    send_from_directory,
)
from google import genai
from google.genai import types
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(APP_DIR, "bilimsinov.db"))
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

ADMIN_PASS = os.environ.get("ADMIN_PASS", "Matematik20")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "bs_default_token_change_me")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "bilimsinov-secret-key")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db():
    db_path = os.environ.get("DB_PATH", DB_PATH)
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            is_open INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section_id INTEGER NOT NULL,
            prompt TEXT NOT NULL,
            correct_answer TEXT NOT NULL DEFAULT '',
            image_path TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (section_id) REFERENCES sections(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_name TEXT NOT NULL,
            norm_name TEXT NOT NULL,
            section_id INTEGER NOT NULL,
            score REAL NOT NULL DEFAULT 0,
            max_score REAL NOT NULL DEFAULT 0,
            comment TEXT NOT NULL DEFAULT '',
            answers_json TEXT NOT NULL DEFAULT '{}',
            solutions_json TEXT NOT NULL DEFAULT '{}',
            breakdown_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            FOREIGN KEY (section_id) REFERENCES sections(id) ON DELETE CASCADE
        )
        """
    )

    cols = {r["name"] for r in cur.execute("PRAGMA table_info(submissions)").fetchall()}
    if "max_score" not in cols:
        cur.execute("ALTER TABLE submissions ADD COLUMN max_score REAL NOT NULL DEFAULT 0")
    if "solutions_json" not in cols:
        cur.execute("ALTER TABLE submissions ADD COLUMN solutions_json TEXT NOT NULL DEFAULT '{}'")
    if "breakdown_json" not in cols:
        cur.execute("ALTER TABLE submissions ADD COLUMN breakdown_json TEXT NOT NULL DEFAULT '[]'")

    existing = cur.execute("SELECT COUNT(*) AS c FROM sections").fetchone()["c"]
    if existing == 0:
        cur.execute(
            "INSERT INTO sections (name, is_open, created_at) VALUES (?, 1, ?)",
            ("Tenglamalar sistemasi", utc_now_iso()),
        )
    conn.commit()
    conn.close()


init_db()


def normalize_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def clean_json_text(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def is_admin_request() -> bool:
    admin_token = os.environ.get("ADMIN_TOKEN", ADMIN_TOKEN).strip()
    admin_pass = os.environ.get("ADMIN_PASS", ADMIN_PASS).strip()
    token = request.headers.get("X-Admin-Token", "").strip()
    if token and admin_token and token == admin_token:
        return True
    auth_pass = request.headers.get("X-Admin-Pass", "").strip()
    if auth_pass and admin_pass and auth_pass == admin_pass:
        return True
    return False


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_admin_request():
            return jsonify({"error": "Admin ruxsati talab qilinadi"}), 401
        return fn(*args, **kwargs)

    return wrapper


def grade_with_gemini(section_name: str, items: list[dict]) -> tuple[float, float, str, list[dict]]:
    max_score = float(len(items) * 4)
    if not items:
        return 0.0, 0.0, "Bu bo'limda masala yo'q.", []

    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or GEMINI_API_KEY
    if not api_key:
        return 0.0, max_score, "GEMINI_API_KEY topilmadi (Render Environment ni tekshiring).", []

    try:
        client = genai.Client(api_key=api_key)
        prompt = (
            "Siz matematika o'qituvchisisiz. Har bir masalani QAT'IY quyidagi mezon bilan baholang:\n"
            "1. Yakuniy javob (student_answer) uchun: to'g'ri bo'lsa 1 ball, noto'g'ri yoki bo'sh bo'lsa 0 ball (answer_score: 0 yoki 1).\n"
            "2. Yechilish bosqichlari (student_solution) uchun: 0 dan 3 ballgacha (solution_score: 0, 1, 2 yoki 3).\n"
            "   - 3 ball: yechilish to'liq, mantiqiy va xatosiz.\n"
            "   - 2 ball: asosiy g'oya to'g'ri, kichik arifmetik yoki yozuv kamchiligi bor.\n"
            "   - 1 ball: faqat qisman to'g'ri qadamlar bor.\n"
            "   - 0 ball: yechilish yozilmagan yoki butunlay noto'g'ri.\n"
            "Har bir masala uchun maksimal 4 ball (1 + 3). Agar correct_answer bo'sh bo'lsa, masalani o'zingiz yechib solishtiring.\n"
            "BARCHA masalalarni items ro'yxatiga qaytaring.\n\n"
            "Javobni FAQAT JSON formatda qaytaring:\n"
            "{\n"
            '  "items": [\n'
            '    {"question_id": 1, "answer_score": 1, "solution_score": 3, "note": "qisqa izoh"}\n'
            "  ],\n"
            '  "comment": "o\'quvchi uchun umumiy qisqa o\'zbekcha izoh"\n'
            "}\n\n"
            f"Bo'lim: {section_name}\n"
            f"Masalalar: {json.dumps(items, ensure_ascii=False)}"
        )

        preferred_model = os.environ.get("GEMINI_MODEL", GEMINI_MODEL).strip() or GEMINI_MODEL
        models_to_try = []
        for m in [preferred_model, "gemini-3.5-flash", "gemini-2.5-flash"]:
            if m and m not in models_to_try:
                models_to_try.append(m)

        response = None
        last_err = None
        for model_name in models_to_try:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                break
            except Exception as e:
                last_err = e

        if response is None:
            raise last_err

        data = json.loads(clean_json_text(response.text))
        raw_items = data.get("items") or []

        by_qid = {}
        for row in raw_items:
            try:
                qid = int(row.get("question_id", 0))
            except (TypeError, ValueError):
                continue
            by_qid[qid] = row

        breakdown = []
        total_score = 0.0

        for it in items:
            qid = int(it["question_id"])
            row = by_qid.get(qid)
            if row is None:
                ans_s = 0
                sol_s = 0
                note = "AI bu masalani baholamadi."
            else:
                ans_s = 1 if float(row.get("answer_score", 0)) >= 0.5 else 0
                sol_s = int(round(max(0.0, min(3.0, float(row.get("solution_score", 0))))))
                note = str(row.get("note", "")).strip()

            q_total = ans_s + sol_s
            total_score += q_total
            breakdown.append(
                {
                    "question_id": qid,
                    "answer_score": ans_s,
                    "solution_score": sol_s,
                    "total": q_total,
                    "note": note,
                }
            )

        comment = str(data.get("comment", "Baholandi.")).strip()
        return total_score, max_score, comment, breakdown
    except Exception as e:
        msg = str(e).replace("\n", " ").strip()[:160]
        return 0.0, max_score, f"Gemini xatosi: {msg}", []


@app.route("/")
def index():
    return INDEX_HTML


@app.route("/favicon.ico")
def favicon():
    return ("", 204)


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    safe_name = os.path.basename(filename)
    return send_from_directory(UPLOAD_DIR, safe_name)


@app.post("/api/admin/login")
def admin_login():
    admin_pass = os.environ.get("ADMIN_PASS", ADMIN_PASS).strip()
    admin_token = os.environ.get("ADMIN_TOKEN", ADMIN_TOKEN).strip()
    data = request.get_json(silent=True) or {}
    password = (data.get("password") or "").strip()
    if not password or password != admin_pass:
        return jsonify({"error": "Parol noto'g'ri"}), 401
    return jsonify({"ok": True, "token": admin_token})


@app.get("/api/sections")
def list_sections():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, is_open, created_at FROM sections ORDER BY id ASC"
    ).fetchall()
    conn.close()
    return jsonify(
        [
            {
                "id": r["id"],
                "name": r["name"],
                "is_open": bool(r["is_open"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    )


@app.post("/api/sections")
@require_admin
def create_section():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Bo'lim nomini kiriting"}), 400

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO sections (name, is_open, created_at) VALUES (?, 1, ?)",
            (name, utc_now_iso()),
        )
        conn.commit()
        sec_id = cur.lastrowid
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Bunday bo'lim allaqachon mavjud"}), 409

    row = conn.execute(
        "SELECT id, name, is_open, created_at FROM sections WHERE id = ?",
        (sec_id,),
    ).fetchone()
    conn.close()
    return jsonify(
        {
            "id": row["id"],
            "name": row["name"],
            "is_open": bool(row["is_open"]),
            "created_at": row["created_at"],
        }
    ), 201


@app.post("/api/sections/toggle")
@require_admin
def toggle_section():
    data = request.get_json(silent=True) or {}
    section_id = data.get("section_id")
    if section_id is None:
        return jsonify({"error": "section_id majburiy"}), 400

    conn = get_db()
    row = conn.execute(
        "SELECT id, name, is_open FROM sections WHERE id = ?",
        (int(section_id),),
    ).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Bo'lim topilmadi"}), 404

    if "is_open" in data and data["is_open"] is not None:
        new_status = 1 if bool(data["is_open"]) else 0
    else:
        new_status = 0 if row["is_open"] else 1

    conn.execute(
        "UPDATE sections SET is_open = ? WHERE id = ?",
        (new_status, row["id"]),
    )
    conn.commit()
    conn.close()
    return jsonify(
        {
            "id": row["id"],
            "name": row["name"],
            "is_open": bool(new_status),
        }
    )


@app.get("/api/questions")
def list_questions():
    section_id = request.args.get("section_id", type=int)
    conn = get_db()
    if section_id:
        rows = conn.execute(
            "SELECT id, section_id, prompt, correct_answer, image_path FROM questions WHERE section_id = ? ORDER BY id ASC",
            (section_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, section_id, prompt, correct_answer, image_path FROM questions ORDER BY id ASC"
        ).fetchall()
    conn.close()

    include_answers = is_admin_request()
    result = []
    for r in rows:
        item = {
            "id": r["id"],
            "section_id": r["section_id"],
            "prompt": r["prompt"],
            "image_url": f"/uploads/{r['image_path']}" if r["image_path"] else None,
        }
        if include_answers:
            item["correct_answer"] = r["correct_answer"]
        result.append(item)
    return jsonify(result)


@app.post("/api/questions")
@require_admin
def create_question():
    section_id = request.form.get("section_id", type=int)
    prompt = (request.form.get("prompt") or "").strip()
    correct_answer = (request.form.get("correct_answer") or "").strip()

    if not section_id or not prompt:
        return jsonify({"error": "Bo'lim va masala matni majburiy"}), 400

    image_filename = None
    file = request.files.get("image")
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            return jsonify({"error": "Faqat PNG, JPG, JPEG, WEBP rasm yuklang"}), 400
        digest = hashlib.sha256(
            f"{utc_now_iso()}-{file.filename}".encode()
        ).hexdigest()[:16]
        image_filename = f"{digest}{ext}"
        file.save(os.path.join(UPLOAD_DIR, image_filename))

    conn = get_db()
    sec = conn.execute("SELECT id FROM sections WHERE id = ?", (section_id,)).fetchone()
    if not sec:
        conn.close()
        return jsonify({"error": "Bo'lim topilmadi"}), 404

    cur = conn.cursor()
    cur.execute(
        "INSERT INTO questions (section_id, prompt, correct_answer, image_path, created_at) VALUES (?, ?, ?, ?, ?)",
        (section_id, prompt, correct_answer, image_filename, utc_now_iso()),
    )
    conn.commit()
    qid = cur.lastrowid
    conn.close()
    return jsonify({"id": qid, "ok": True}), 201


@app.post("/api/submissions")
def create_submission():
    data = request.get_json(silent=True) or {}
    student_name = (data.get("student_name") or "").strip()
    section_id = data.get("section_id")
    answers = data.get("answers") or {}
    solutions = data.get("solutions") or {}

    if not student_name or not section_id:
        return jsonify({"error": "Ism Familiya va bo'lim tanlanishi shart"}), 400

    section_id = int(section_id)
    norm_name = normalize_name(student_name)

    conn = get_db()
    sec = conn.execute(
        "SELECT id, name, is_open FROM sections WHERE id = ?",
        (section_id,),
    ).fetchone()
    if not sec:
        conn.close()
        return jsonify({"error": "Bo'lim topilmadi"}), 404

    if not sec["is_open"]:
        conn.close()
        return jsonify({"error": f"'{sec['name']}' sinovi to'xtatilgan."}), 403

    dup = conn.execute(
        "SELECT id FROM submissions WHERE section_id = ? AND norm_name = ?",
        (section_id, norm_name),
    ).fetchone()
    if dup:
        conn.close()
        return jsonify({"error": "Bu o'quvchi ushbu bo'limda allaqachon javob yuborgan."}), 409

    q_rows = conn.execute(
        "SELECT id, prompt, correct_answer FROM questions WHERE section_id = ? ORDER BY id ASC",
        (section_id,),
    ).fetchall()

    if not q_rows:
        conn.close()
        return jsonify({"error": "Bu bo'limda hali masala yo'q."}), 400

    items = []
    for q in q_rows:
        qid_str = str(q["id"])
        items.append(
            {
                "question_id": q["id"],
                "prompt": q["prompt"],
                "correct_answer": q["correct_answer"],
                "student_answer": str(answers.get(qid_str, "")),
                "student_solution": str(solutions.get(qid_str, "")),
            }
        )

    score, max_score, comment, breakdown = grade_with_gemini(sec["name"], items)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO submissions (
            student_name, norm_name, section_id, score, max_score, comment,
            answers_json, solutions_json, breakdown_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            student_name,
            norm_name,
            section_id,
            score,
            max_score,
            comment,
            json.dumps(answers, ensure_ascii=False),
            json.dumps(solutions, ensure_ascii=False),
            json.dumps(breakdown, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    conn.commit()
    sub_id = cur.lastrowid
    conn.close()

    return jsonify(
        {
            "id": sub_id,
            "student_name": student_name,
            "section_name": sec["name"],
            "score": score,
            "max_score": max_score,
            "comment": comment,
            "breakdown": breakdown,
        }
    ), 201


@app.get("/api/submissions")
def list_submissions():
    conn = get_db()
    rows = conn.execute(
        """
        SELECT s.id, s.student_name, sec.name AS section_name, s.score, s.max_score,
               s.comment, s.breakdown_json, s.created_at
        FROM submissions s
        JOIN sections sec ON sec.id = s.section_id
        ORDER BY s.score DESC, s.id ASC
        """
    ).fetchall()
    conn.close()
    return jsonify(
        [
            {
                "id": r["id"],
                "student_name": r["student_name"],
                "section_name": r["section_name"],
                "score": r["score"],
                "max_score": r["max_score"],
                "comment": r["comment"],
                "breakdown": json.loads(r["breakdown_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    )


@app.get("/api/report.pdf")
@require_admin
def report_pdf():
    conn = get_db()
    rows = conn.execute(
        """
        SELECT s.student_name, sec.name AS section_name, s.score, s.max_score, s.comment
        FROM submissions s
        JOIN sections sec ON sec.id = s.section_id
        ORDER BY s.score DESC, s.id ASC
        """
    ).fetchall()
    conn.close()

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    y = height - 50

    c.setFont("Helvetica-Bold", 15)
    c.drawString(40, y, "BilimSinov AI - Natijalar hisoboti")
    y -= 28

    c.setFont("Helvetica", 10)
    for idx, r in enumerate(rows, start=1):
        max_s = int(r["max_score"]) if r["max_score"] else 0
        s_val = int(r["score"]) if float(r["score"]).is_integer() else r["score"]
        score_str = f"{s_val}/{max_s}" if max_s else str(s_val)
        line = f"{idx}. {r['student_name']} | {r['section_name']} | Ball: {score_str} | {r['comment'][:60]}"
        c.drawString(40, y, line)
        y -= 18
        if y < 50:
            c.showPage()
            y = height - 50
            c.setFont("Helvetica", 10)

    c.save()
    buf.seek(0)
    return send_file(
        buf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="bilimsinov-natijalar.pdf",
    )


INDEX_HTML = """<!DOCTYPE html>
<html lang="uz">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>BilimSinov AI</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #f4f6f9; margin: 0; color: #1f2937; }
    .wrap { max-width: 960px; margin: 28px auto; padding: 0 16px; }
    .card { background: #fff; border-radius: 12px; padding: 20px; margin-bottom: 16px; box-shadow: 0 1px 4px rgba(0,0,0,.06); }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    .space { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
    button { border: 0; border-radius: 8px; padding: 10px 14px; cursor: pointer; font-weight: 600; background: #2563eb; color: #fff; }
    button.secondary { background: #374151; }
    button.ghost { background: #e5e7eb; color: #111827; }
    input, select, textarea { border: 1px solid #d1d5db; border-radius: 8px; padding: 10px 12px; font-size: 14px; }
    input.grow, textarea.grow { flex: 1; min-width: 220px; }
    table { width: 100%; border-collapse: collapse; margin-top: 8px; }
    th, td { text-align: left; padding: 10px; border-bottom: 1px solid #e5e7eb; font-size: 14px; }
    .badge-open { color: #065f46; background: #d1fae5; padding: 2px 8px; border-radius: 999px; font-size: 12px; }
    .badge-closed { color: #991b1b; background: #fee2e2; padding: 2px 8px; border-radius: 999px; font-size: 12px; }
    .modal-backdrop { position: fixed; inset: 0; background: rgba(0,0,0,.45); display: none; align-items: center; justify-content: center; z-index: 50; }
    .modal { background: #fff; border-radius: 12px; padding: 22px; width: 100%; max-width: 440px; box-shadow: 0 10px 30px rgba(0,0,0,.2); }
    .msg { margin-top: 10px; font-size: 14px; font-weight: 500; }
    .label-mini { display: block; font-size: 12px; color: #4b5563; margin-top: 8px; margin-bottom: 4px; font-weight: 600; }
    .hint { font-size: 12px; color: #6b7280; margin-top: 4px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card space">
      <h2 style="margin:0;">BilimSinov AI</h2>
      <div class="row">
        <button id="studentModeBtn" class="secondary" type="button">O'quvchi</button>
        <button id="adminModeBtn" class="secondary" type="button">Admin</button>
      </div>
    </div>

    <div id="studentPanel">
      <div class="card">
        <div class="space">
          <div>Holat: <strong id="studentSectionStatus">Bo'lim tanlanmagan</strong></div>
          <select id="studentSectionSelect"></select>
        </div>
        <div class="hint">Baholash: har bir masala uchun javob — 1 ball, yechilish — 3 ballgacha (jami 4 ball).</div>
        <div class="row" style="margin-top:12px;">
          <input id="studentName" class="grow" placeholder="Ism Familiya" />
        </div>
      </div>

      <div class="card" id="questionsBox">Bo'lim yuklanmoqda...</div>

      <div class="card">
        <button id="submitBtn" type="button">Javoblarni yuborish</button>
        <div id="studentMsg" class="msg"></div>
      </div>
    </div>

    <div id="adminPanel" style="display:none;">
      <div class="card row">
        <button id="openExamToggleBtn" type="button">Sinovni to'xtatish / boshlash</button>
        <button id="downloadPdfBtn" class="secondary" type="button">PDF (Chop etish)</button>
        <input id="newSectionName" class="grow" placeholder="Yangi bo'lim nomi" />
        <button id="addSectionBtn" type="button">Bo'lim qo'shish</button>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">Bo'limlar holati</h3>
        <div id="sectionsStatusList" class="row"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">Masalalar</h3>
        <div class="row">
          <select id="adminSectionSelect"></select>
          <input id="qPrompt" class="grow" placeholder="Masala matni" />
          <input id="qAnswer" placeholder="To'g'ri javob" />
        </div>
        <div class="row" style="margin-top:10px;">
          <input id="qImage" type="file" accept="image/*" />
          <button id="addQuestionBtn" type="button">Qo'shish</button>
        </div>
        <div id="adminMsg" class="msg"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">Natijalar (ball bo'yicha)</h3>
        <table>
          <thead>
            <tr><th>#</th><th>Ism Familiya</th><th>Bo'lim</th><th>Ball</th><th>Izoh</th></tr>
          </thead>
          <tbody id="resultsBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="examToggleModal" class="modal-backdrop">
    <div class="modal">
      <h3 style="margin-top:0;">Qaysi sinovni to'xtatish yoki boshlash kerak?</h3>
      <select id="examToggleSelect" style="width:100%; margin-bottom:14px;"></select>
      <div class="row" style="justify-content:flex-end;">
        <button id="cancelExamToggleBtn" class="ghost" type="button">Bekor qilish</button>
        <button id="confirmExamToggleBtn" type="button">Tasdiqlash</button>
      </div>
    </div>
  </div>

  <div id="adminLoginModal" class="modal-backdrop">
    <div class="modal">
      <h3 style="margin-top:0;">Admin kirish</h3>
      <input id="adminPassInput" type="password" placeholder="Parol" style="width:100%; box-sizing:border-box; margin-bottom:12px;" />
      <div class="row" style="justify-content:flex-end;">
        <button id="cancelAdminLoginBtn" class="ghost" type="button">Bekor qilish</button>
        <button id="submitAdminLoginBtn" type="button">Kirish</button>
      </div>
    </div>
  </div>

  <script>
    let sections = [];
    let currentQuestions = [];
    let adminToken = localStorage.getItem('bs_admin_token') || '';

    function switchMode(mode) {
      document.getElementById('studentPanel').style.display = mode === 'student' ? 'block' : 'none';
      document.getElementById('adminPanel').style.display = mode === 'admin' ? 'block' : 'none';
      if (mode === 'admin') {
        refreshAll().then(renderAdmin);
      } else {
        refreshAll().then(onStudentSectionChange);
      }
    }

    function openAdminLogin() {
      if (adminToken) {
        switchMode('admin');
        return;
      }
      document.getElementById('adminPassInput').value = '';
      document.getElementById('adminLoginModal').style.display = 'flex';
    }

    function closeAdminLogin() {
      document.getElementById('adminLoginModal').style.display = 'none';
    }

    async function submitAdminLogin() {
      const password = document.getElementById('adminPassInput').value;
      try {
        const res = await fetch('/api/admin/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password })
        });
        const data = await res.json();
        if (!res.ok) {
          alert(data.error || 'Kirishda xato');
          return;
        }
        adminToken = data.token;
        localStorage.setItem('bs_admin_token', adminToken);
        closeAdminLogin();
        switchMode('admin');
      } catch (err) {
        alert("Server bilan aloqa yo'q: " + err.message);
      }
    }

    async function refreshAll() {
      try {
        const res = await fetch('/api/sections');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        sections = await res.json();

        const sSel = document.getElementById('studentSectionSelect');
        const aSel = document.getElementById('adminSectionSelect');
        const prevS = sSel.value;
        const prevA = aSel.value;

        sSel.innerHTML = sections.map(s => `<option value="${s.id}">${escapeHtml(s.name)}</option>`).join('');
        aSel.innerHTML = sections.map(s => `<option value="${s.id}">${escapeHtml(s.name)}</option>`).join('');

        if (prevS && sections.some(s => String(s.id) === String(prevS))) sSel.value = prevS;
        if (prevA && sections.some(s => String(s.id) === String(prevA))) aSel.value = prevA;
      } catch (err) {
        document.getElementById('questionsBox').textContent = "Bo'limlarni yuklab bo'lmadi: " + err.message;
      }
    }

    async function onStudentSectionChange() {
      const sSel = document.getElementById('studentSectionSelect');
      const box = document.getElementById('questionsBox');
      const statusEl = document.getElementById('studentSectionStatus');
      const submitBtn = document.getElementById('submitBtn');

      if (!sections.length) {
        statusEl.textContent = "Bo'lim yo'q";
        box.textContent = "Bo'lim yo'q.";
        submitBtn.disabled = true;
        return;
      }

      const secId = Number(sSel.value || sections[0].id);
      const sec = sections.find(s => s.id === secId) || sections[0];
      statusEl.innerHTML = sec.is_open
        ? `<span class="badge-open">Sinov ochiq</span>`
        : `<span class="badge-closed">Sinov to'xtatilgan</span>`;
      submitBtn.disabled = !sec.is_open;

      try {
        const res = await fetch(`/api/questions?section_id=${sec.id}`);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        currentQuestions = await res.json();

        if (!currentQuestions.length) {
          box.textContent = "Bu bo'limda hali masala yo'q.";
          return;
        }

        box.innerHTML = currentQuestions.map((q, idx) => `
          <div style="margin-bottom:18px; padding-bottom:14px; border-bottom:1px solid #f3f4f6;">
            <div><strong>${idx + 1}. ${escapeHtml(q.prompt)}</strong></div>
            ${q.image_url ? `<img src="${q.image_url}" style="max-width:320px; margin-top:8px; border-radius:8px;" />` : ''}
            <span class="label-mini">Yakuniy javob (1 ball)</span>
            <input class="grow ans-input" data-qid="${q.id}" placeholder="Javobingizni yozing..." style="width:100%; box-sizing:border-box;" ${sec.is_open ? '' : 'disabled'} />
            <span class="label-mini">Yechilish (3 ballgacha)</span>
            <textarea class="grow sol-input" data-qid="${q.id}" rows="3" placeholder="Yechish yo'lini bosqichma-bosqich yozing..." style="width:100%; box-sizing:border-box;" ${sec.is_open ? '' : 'disabled'}></textarea>
          </div>
        `).join('');
      } catch (err) {
        box.textContent = "Masalalarni yuklashda xato: " + err.message;
      }
    }

    async function submitAnswers() {
      const name = document.getElementById('studentName').value.trim();
      const secId = Number(document.getElementById('studentSectionSelect').value);
      const msgEl = document.getElementById('studentMsg');

      if (!name) {
        msgEl.textContent = "Iltimos, Ism Familiyangizni kiriting.";
        return;
      }
      if (!secId) {
        msgEl.textContent = "Bo'lim tanlanmagan.";
        return;
      }

      const answers = {};
      const solutions = {};
      document.querySelectorAll('.ans-input').forEach(el => {
        answers[el.dataset.qid] = el.value;
      });
      document.querySelectorAll('.sol-input').forEach(el => {
        solutions[el.dataset.qid] = el.value;
      });

      msgEl.textContent = "Yuborilmoqda va AI tekshirmoqda...";
      try {
        const res = await fetch('/api/submissions', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ student_name: name, section_id: secId, answers, solutions })
        });
        const data = await res.json();
        if (!res.ok) {
          msgEl.textContent = data.error || "Xato yuz berdi";
          return;
        }
        const details = (data.breakdown || []).map((b, i) =>
          `#${i + 1}: javob ${b.answer_score}/1 + yechilish ${b.solution_score}/3 = ${b.total}/4`
        ).join(' | ');
        msgEl.textContent = `Qabul qilindi! Ball: ${data.score}/${data.max_score} — ${data.comment}${details ? ' (' + details + ')' : ''}`;
      } catch (err) {
        msgEl.textContent = "Server bilan aloqa xatosi: " + err.message;
      }
    }

    async function renderAdmin() {
      const listEl = document.getElementById('sectionsStatusList');
      listEl.innerHTML = sections.map(s => `
        <div>
          <strong>${escapeHtml(s.name)}</strong>:
          <span class="${s.is_open ? 'badge-open' : 'badge-closed'}">${s.is_open ? 'Ochiq' : "To'xtatilgan"}</span>
        </div>
      `).join('');

      try {
        const rRes = await fetch('/api/submissions');
        if (!rRes.ok) throw new Error('HTTP ' + rRes.status);
        const rows = await rRes.json();
        const body = document.getElementById('resultsBody');
        body.innerHTML = rows.map((r, i) => `
          <tr>
            <td>${i + 1}</td>
            <td>${escapeHtml(r.student_name)}</td>
            <td>${escapeHtml(r.section_name)}</td>
            <td>${r.max_score ? `${r.score}/${r.max_score}` : r.score}</td>
            <td>${escapeHtml(r.comment)}</td>
          </tr>
        `).join('');
      } catch (err) {
        document.getElementById('adminMsg').textContent = "Natijalarni yuklashda xato: " + err.message;
      }
    }

    async function addSection() {
      const name = document.getElementById('newSectionName').value.trim();
      const msgEl = document.getElementById('adminMsg');
      if (!name) return;

      try {
        const res = await fetch('/api/sections', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Admin-Token': adminToken },
          body: JSON.stringify({ name })
        });
        const data = await res.json();
        if (!res.ok) {
          msgEl.textContent = data.error || 'Xato';
          return;
        }
        document.getElementById('newSectionName').value = '';
        msgEl.textContent = `Bo'lim qo'shildi: ${data.name} (Ochiq)`;
        await refreshAll();
        await renderAdmin();
      } catch (err) {
        msgEl.textContent = "Server bilan aloqa xatosi: " + err.message;
      }
    }

    async function addQuestion() {
      const secId = document.getElementById('adminSectionSelect').value;
      const prompt = document.getElementById('qPrompt').value.trim();
      const answer = document.getElementById('qAnswer').value.trim();
      const fileInput = document.getElementById('qImage');
      const msgEl = document.getElementById('adminMsg');

      if (!secId || !prompt) {
        msgEl.textContent = "Bo'lim va masala matnini kiriting.";
        return;
      }

      const fd = new FormData();
      fd.append('section_id', secId);
      fd.append('prompt', prompt);
      fd.append('correct_answer', answer);
      if (fileInput.files[0]) fd.append('image', fileInput.files[0]);

      try {
        const res = await fetch('/api/questions', {
          method: 'POST',
          headers: { 'X-Admin-Token': adminToken },
          body: fd
        });
        const data = await res.json();
        if (!res.ok) {
          msgEl.textContent = data.error || 'Xato';
          return;
        }
        document.getElementById('qPrompt').value = '';
        document.getElementById('qAnswer').value = '';
        fileInput.value = '';
        msgEl.textContent = "Masala qo'shildi.";
      } catch (err) {
        msgEl.textContent = "Server bilan aloqa xatosi: " + err.message;
      }
    }

    function openExamToggleModal() {
      if (!sections.length) {
        alert("Avval bo'lim qo'shing.");
        return;
      }
      const sel = document.getElementById('examToggleSelect');
      sel.innerHTML = sections.map(s =>
        `<option value="${s.id}">${escapeHtml(s.name)} — ${s.is_open ? 'Ochiq (yopish)' : "To'xtatilgan (ochish)"}</option>`
      ).join('');
      document.getElementById('examToggleModal').style.display = 'flex';
    }

    function closeExamToggleModal() {
      document.getElementById('examToggleModal').style.display = 'none';
    }

    async function confirmExamToggle() {
      const sectionId = Number(document.getElementById('examToggleSelect').value);
      try {
        const res = await fetch('/api/sections/toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Admin-Token': adminToken },
          body: JSON.stringify({ section_id: sectionId })
        });
        const data = await res.json();
        closeExamToggleModal();
        if (!res.ok) {
          alert(data.error || 'Xato');
          return;
        }
        document.getElementById('adminMsg').textContent =
          `"${data.name}" holati: ${data.is_open ? 'Ochiq' : "To'xtatilgan"}`;
        await refreshAll();
        await renderAdmin();
      } catch (err) {
        closeExamToggleModal();
        alert("Server bilan aloqa xatosi: " + err.message);
      }
    }

    async function downloadPdf() {
      try {
        const res = await fetch('/api/report.pdf', {
          headers: { 'X-Admin-Token': adminToken }
        });
        if (!res.ok) {
          alert('PDF yuklashda xato');
          return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'bilimsinov-natijalar.pdf';
        a.click();
        URL.revokeObjectURL(url);
      } catch (err) {
        alert("PDF yuklashda xato: " + err.message);
      }
    }

    function escapeHtml(str) {
      return String(str || '').replace(/[&<>"']/g, m => ({
        '&': '&', '<': '<', '>': '>', '"': '"', "'": '''
      }[m]));
    }

    document.getElementById('studentModeBtn').addEventListener('click', () => switchMode('student'));
    document.getElementById('adminModeBtn').addEventListener('click', openAdminLogin);
    document.getElementById('studentSectionSelect').addEventListener('change', onStudentSectionChange);
    document.getElementById('submitBtn').addEventListener('click', submitAnswers);
    document.getElementById('openExamToggleBtn').addEventListener('click', openExamToggleModal);
    document.getElementById('downloadPdfBtn').addEventListener('click', downloadPdf);
    document.getElementById('addSectionBtn').addEventListener('click', addSection);
    document.getElementById('addQuestionBtn').addEventListener('click', addQuestion);
    document.getElementById('cancelExamToggleBtn').addEventListener('click', closeExamToggleModal);
    document.getElementById('confirmExamToggleBtn').addEventListener('click', confirmExamToggle);
    document.getElementById('cancelAdminLoginBtn').addEventListener('click', closeAdminLogin);
    document.getElementById('submitAdminLoginBtn').addEventListener('click', submitAdminLogin);

    refreshAll().then(onStudentSectionChange);
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
