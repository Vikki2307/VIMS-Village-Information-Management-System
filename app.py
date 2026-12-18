
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, send_file
)

from dotenv import load_dotenv
load_dotenv()

import os
import uuid
from io import BytesIO
from pathlib import Path

import psycopg
from psycopg.rows import tuple_row

from openpyxl import Workbook

import qrcode

from itsdangerous import URLSafeSerializer, BadSignature

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle,
    Paragraph, Spacer
)
from reportlab.lib.styles import getSampleStyleSheet

from werkzeug.security import (
    generate_password_hash, check_password_hash
)
from werkzeug.utils import secure_filename

app = Flask(__name__)

app.secret_key = os.environ.get("VIMS_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("VIMS_SECRET_KEY is not configured")

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("APP_ENV") == "production"

DATABASE_URL = os.environ.get("DATABASE_URL")
UPLOAD_FOLDER = Path(__file__).resolve().parent / "private_uploads"
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

app.config["UPLOAD_FOLDER"] = str(UPLOAD_FOLDER)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


# ========================================
# DATABASE CONNECTION
# ========================================

class CursorAdapter:
    """Keep SQLite-style ? placeholders working with PostgreSQL."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, params=()):
        self._cursor.execute(query.replace("?", "%s"), params)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def rowcount(self):
        return self._cursor.rowcount


class ConnectionAdapter:
    def __init__(self, connection):
        self._connection = connection

    def cursor(self):
        return CursorAdapter(self._connection.cursor())

    def execute(self, query, params=()):
        return CursorAdapter(self._connection.cursor()).execute(query, params)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")

    connection = psycopg.connect(
        DATABASE_URL,
        row_factory=tuple_row
    )
    return ConnectionAdapter(connection)


# ========================================
# CITIZEN PHOTO FUNCTIONS
# ========================================

def allowed_photo(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def save_citizen_photo(file):
    if not file or not file.filename:
        return None

    if not allowed_photo(file.filename):
        raise ValueError("Only JPG, JPEG, PNG and WEBP photos are allowed")

    safe_original = secure_filename(file.filename)
    extension = safe_original.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{extension}"

    UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
    file.save(UPLOAD_FOLDER / filename)

    return filename


def delete_citizen_photo(filename):
    if filename:
        safe_filename = Path(filename).name
        photo_path = UPLOAD_FOLDER / safe_filename

        if photo_path.is_file():
            photo_path.unlink()


# ========================================
# DATABASE CHECK
# ========================================

def create_database():
    """Check that the existing migrated Supabase tables are available.
    This does not create, clear, or delete any tables or records.
    """

    conn = get_db()

    required_tables = [
        "citizens",
        "families",
        "family_members",
        "announcements",
        "complaints",
        "admins"
    ]

    missing = []

    try:
        for table in required_tables:
            result = conn.execute(
                "SELECT to_regclass(%s)",
                (f"public.{table}",)
            ).fetchone()

            if not result or result[0] is None:
                missing.append(table)
    finally:
        conn.close()

    if missing:
        raise RuntimeError(
            "Missing Supabase tables: " + ", ".join(missing)
        )


# ========================================
# ADMIN LOGIN PROTECTION
# ========================================

@app.before_request
def require_login():

    allowed_routes = [
        "login",
        "setup_admin",
        "static",
        "public_home",
        "public_complaint",
        "verify_citizen"
    ]

    if request.endpoint in allowed_routes:
        return

    conn = get_db()

    try:
        admin = conn.execute(
            "SELECT id FROM admins LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    if admin is None:
        return redirect(url_for("setup_admin"))

    if "admin_id" not in session:
        return redirect(url_for("login"))


# ========================================
# CITIZEN PHOTO ROUTE
# ========================================

@app.route("/admin/citizen-photo/<filename>")
def citizen_photo(filename):

    safe_filename = Path(filename).name

    if safe_filename != filename or not allowed_photo(safe_filename):
        return "Photo not found", 404

    photo_path = UPLOAD_FOLDER / safe_filename

    if not photo_path.is_file():
        return "Photo not found", 404

    return send_file(photo_path)


# ========================================
# FIRST ADMIN SETUP
# ========================================

@app.route("/setup", methods=["GET", "POST"])
def setup_admin():

    conn = get_db()

    try:
        admin = conn.execute(
            "SELECT id FROM admins LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    if admin:
        return redirect(url_for("login"))

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:
            return "Username and password are required", 400

        if len(password) < 8:
            return "Password must contain at least 8 characters", 400

        password_hash = generate_password_hash(password)
        conn = get_db()

        try:
            conn.execute("""
                INSERT INTO admins (username, password_hash)
                VALUES (?, ?)
            """, (username, password_hash))

            conn.commit()

            admin_id = conn.execute(
                "SELECT id FROM admins WHERE username = ?",
                (username,)
            ).fetchone()[0]

        except psycopg.IntegrityError:
            conn.rollback()
            return "Username already exists", 400

        finally:
            conn.close()

        session.clear()
        session["admin_id"] = admin_id

        return redirect(url_for("home"))

    return render_template("setup_admin.html")


# ========================================
# ADMIN LOGIN
# ========================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if "admin_id" in session:
        return redirect(url_for("home"))

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        conn = get_db()

        try:
            admin = conn.execute("""
                SELECT id, password_hash
                FROM admins
                WHERE username = ?
            """, (username,)).fetchone()
        finally:
            conn.close()

        if admin and check_password_hash(admin[1], password):
            session.clear()
            session["admin_id"] = admin[0]
            return redirect(url_for("home"))

        return render_template(
            "login.html",
            error="Invalid username or password"
        )

    return render_template("login.html")


# ========================================
# ADMIN LOGOUT
# ========================================

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ========================================
# PUBLIC WEBSITE
# ========================================

@app.route("/public")
def public_home():

    conn = get_db()

    try:
        announcements = conn.execute(
            "SELECT title FROM announcements ORDER BY id DESC LIMIT 10"
        ).fetchall()

        family_count = conn.execute(
            "SELECT COUNT(*) FROM families"
        ).fetchone()[0]

        population = conn.execute("""
            SELECT
                (SELECT COUNT(*) FROM families) +
                (SELECT COUNT(*) FROM family_members)
        """).fetchone()[0]
    finally:
        conn.close()

    return render_template(
        "public_home.html",
        announcements=announcements,
        family_count=family_count,
        population=population
    )


# ========================================
# PUBLIC COMPLAINT SUBMISSION
# ========================================

@app.route("/public/complaint", methods=["GET", "POST"])
def public_complaint():

    conn = get_db()

    try:
        conn.execute("""
            ALTER TABLE complaints
            ADD COLUMN IF NOT EXISTS name TEXT
        """)
        conn.execute("""
            ALTER TABLE complaints
            ADD COLUMN IF NOT EXISTS phone TEXT
        """)
        conn.execute("""
            ALTER TABLE complaints
            ADD COLUMN IF NOT EXISTS description TEXT
        """)
        conn.commit()

        if request.method == "POST":

            name = request.form.get("name", "").strip()
            phone = request.form.get("phone", "").strip()
            subject = request.form.get("subject", "").strip()
            description = request.form.get("description", "").strip()

            if not all([name, phone, subject, description]):
                return render_template(
                    "public_complaint.html",
                    success=False
                )

            if len(name) > 100 or len(phone) > 20:
                return "Name or phone number is too long", 400

            if len(subject) > 200 or len(description) > 5000:
                return "Complaint details are too long", 400

            conn.execute("""
                INSERT INTO complaints
                (subject, name, phone, description)
                VALUES (?, ?, ?, ?)
            """, (subject, name, phone, description))

            conn.commit()

            return render_template(
                "public_complaint.html",
                success=True
            )

        return render_template(
            "public_complaint.html",
            success=False
        )

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


# ========================================
# ADMIN DASHBOARD
# ========================================


@app.route("/")
def home():

    conn = get_db()

    try:
        # --------------------------------
        # FAMILY-WISE POPULATION
        # --------------------------------

        family_list = conn.execute("""
            SELECT
                f.id,
                f.family_name,
                f.family_head,
                (
                    SELECT COUNT(*)
                    FROM family_members fm
                    WHERE fm.family_id = f.id
                ) + 1 AS total_members
            FROM families f
            ORDER BY f.id ASC
        """).fetchall()

        # --------------------------------
        # MAIN STATISTICS
        # --------------------------------

        citizens_count = conn.execute("""
            SELECT
                (SELECT COUNT(*) FROM families) +
                (SELECT COUNT(*) FROM family_members)
        """).fetchone()[0]

        families_count = len(family_list)

        announcements_count = conn.execute(
            "SELECT COUNT(*) FROM announcements"
        ).fetchone()[0]

        complaints_count = conn.execute(
            "SELECT COUNT(*) FROM complaints"
        ).fetchone()[0]

        # --------------------------------
        # GENDER ANALYTICS
        # Includes family heads and members
        # --------------------------------

        gender_rows = conn.execute("""
            SELECT head_gender AS gender
            FROM families

            UNION ALL

            SELECT gender
            FROM family_members
        """).fetchall()

        gender_counts = {
            "Male": 0,
            "Female": 0,
            "Other": 0
        }

        for row in gender_rows:
            gender = (row[0] or "").strip().lower()

            if gender in ("male", "m"):
                gender_counts["Male"] += 1
            elif gender in ("female", "f"):
                gender_counts["Female"] += 1
            elif gender:
                gender_counts["Other"] += 1

        # --------------------------------
        # AGE GROUP ANALYTICS
        # --------------------------------

        age_rows = conn.execute("""
            SELECT head_age AS age
            FROM families

            UNION ALL

            SELECT age
            FROM family_members
        """).fetchall()

        age_counts = {
            "Under 18": 0,
            "18–35": 0,
            "36–60": 0,
            "Above 60": 0,
            "Unknown": 0
        }

        for row in age_rows:
            age = row[0]

            if age is None:
                age_counts["Unknown"] += 1
            elif age < 18:
                age_counts["Under 18"] += 1
            elif age <= 35:
                age_counts["18–35"] += 1
            elif age <= 60:
                age_counts["36–60"] += 1
            else:
                age_counts["Above 60"] += 1

        # --------------------------------
        # RECENT ANNOUNCEMENTS
        # --------------------------------

        recent_announcements = conn.execute("""
            SELECT id, title
            FROM announcements
            ORDER BY id DESC
            LIMIT 5
        """).fetchall()

    finally:
        conn.close()

    return render_template(
        "index.html",

        citizens=citizens_count,
        families=families_count,
        announcements=announcements_count,
        complaints=complaints_count,

        family_list=family_list,

        gender_counts=gender_counts,
        age_counts=age_counts,

        recent_announcements=recent_announcements
    )


# ========================================
# ADD CITIZEN - LEGACY RECORDS
# ========================================

@app.route("/add_citizen", methods=["GET", "POST"])
def add_citizen():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        father_name = request.form.get("father_name", "").strip()
        age = request.form.get("age", type=int)
        gender = request.form.get("gender", "").strip()
        phone = request.form.get("phone", "").strip()
        house_number = request.form.get("house_number", "").strip()
        address = request.form.get("address", "").strip()
        family_id = request.form.get("family_id", type=int)

        if not name:
            return "Citizen name is required", 400

        if not family_id:
            return "Please select a family", 400

        conn = get_db()
        cursor = conn.cursor()

        try:
            family = cursor.execute(
                "SELECT id FROM families WHERE id = ?",
                (family_id,)
            ).fetchone()

            if not family:
                return "Selected family not found", 400

            photo = save_citizen_photo(request.files.get("photo"))

            cursor.execute("""
                INSERT INTO citizens
                (
                    name, father_name, age, gender, phone,
                    house_number, address, photo, family_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                name, father_name, age, gender, phone,
                house_number, address, photo, family_id
            ))

            conn.commit()

        except ValueError as error:
            conn.rollback()
            return str(error), 400

        finally:
            conn.close()

        return redirect(url_for("citizens"))

    conn = get_db()

    try:
        families_list = conn.execute("""
            SELECT id, family_name
            FROM families
            ORDER BY family_name ASC
        """).fetchall()
    finally:
        conn.close()

    return render_template(
        "add_citizen.html",
        families=families_list
    )


# ========================================
# CITIZENS LIST - FAMILY HEADS + MEMBERS
# ========================================

@app.route("/citizens")
def citizens():

    search = request.args.get("search", "").strip()
    conn = get_db()

    query = """
        SELECT * FROM (
            SELECT
                (2000000000 + f.id) AS display_id,
                f.family_head AS name,
                'Head' AS relationship,
                f.head_age AS age,
                f.head_gender AS gender,
                f.head_phone AS phone,
                f.family_name AS family_name,
                f.address AS address,
                NULL AS photo,
                'head' AS record_type,
                f.id AS family_id,
                f.id AS real_id
            FROM families f

            UNION ALL

            SELECT
                (1000000000 + fm.id) AS display_id,
                fm.member_name AS name,
                fm.relationship AS relationship,
                fm.age AS age,
                fm.gender AS gender,
                fm.phone AS phone,
                f.family_name AS family_name,
                f.address AS address,
                NULL AS photo,
                'member' AS record_type,
                f.id AS family_id,
                fm.id AS real_id
            FROM family_members fm
            JOIN families f ON f.id = fm.family_id
        ) AS combined_citizens
    """

    params = []

    if search:
        query += """
            WHERE name ILIKE ?
               OR phone ILIKE ?
               OR family_name ILIKE ?
               OR CAST(display_id AS TEXT) LIKE ?
        """
        params = [
            f"%{search}%",
            f"%{search}%",
            f"%{search}%",
            f"%{search}%"
        ]

    query += """
        ORDER BY family_id ASC, record_type DESC, name ASC
    """

    try:
        citizen_list = conn.execute(query, params).fetchall()
    finally:
        conn.close()

    return render_template(
        "citizens.html",
        citizens=citizen_list,
        search=search
    )


# ========================================
# DIGITAL CITIZEN ID CARD
# ========================================

def get_vims_citizen(display_id):
    """
    Find a family head or family member using the existing display ID.
    No database schema changes are required.
    """

    conn = get_db()

    try:
        citizen = conn.execute("""
            SELECT *
            FROM (
                SELECT
                    (2000000000 + f.id) AS display_id,
                    f.family_head AS name,
                    'Head' AS relationship,
                    f.head_age AS age,
                    f.head_gender AS gender,
                    f.head_phone AS phone,
                    f.family_name AS family_name,
                    f.address AS address
                FROM families f

                UNION ALL

                SELECT
                    (1000000000 + fm.id) AS display_id,
                    fm.member_name AS name,
                    fm.relationship AS relationship,
                    fm.age AS age,
                    fm.gender AS gender,
                    fm.phone AS phone,
                    f.family_name AS family_name,
                    f.address AS address
                FROM family_members fm
                JOIN families f ON f.id = fm.family_id
            ) AS all_citizens
            WHERE display_id = ?
            LIMIT 1
        """, (display_id,)).fetchone()

        return citizen

    finally:
        conn.close()


def get_citizen_verification_url(display_id):
    serializer = URLSafeSerializer(
        app.secret_key,
        salt="vims-citizen-verification-v1"
    )

    token = serializer.dumps({"citizen_id": display_id})

    return url_for(
        "verify_citizen",
        token=token,
        _external=True
    )


@app.route("/citizen_id/<int:citizen_id>")
def citizen_id_card(citizen_id):

    citizen = get_vims_citizen(citizen_id)

    if citizen is None:
        return "Citizen not found", 404

    verification_url = get_citizen_verification_url(citizen_id)

    return render_template(
        "citizen_id.html",
        citizen=citizen,
        verification_url=verification_url
    )


@app.route("/citizen_id/<int:citizen_id>/pdf")
def download_citizen_id(citizen_id):

    citizen = get_vims_citizen(citizen_id)

    if citizen is None:
        return "Citizen not found", 404

    verification_url = get_citizen_verification_url(citizen_id)

    output = BytesIO()

    card_width = 86 * mm
    card_height = 54 * mm

    pdf = canvas.Canvas(
        output,
        pagesize=(card_width, card_height)
    )

    # Card background and header.
    pdf.setFillColor(colors.HexColor("#f8fafc"))
    pdf.roundRect(
        2 * mm, 2 * mm,
        card_width - 4 * mm,
        card_height - 4 * mm,
        3 * mm,
        fill=1,
        stroke=0
    )

    pdf.setFillColor(colors.HexColor("#173b72"))
    pdf.roundRect(
        2 * mm,
        card_height - 15 * mm,
        card_width - 4 * mm,
        13 * mm,
        3 * mm,
        fill=1,
        stroke=0
    )
    pdf.rect(
        2 * mm,
        card_height - 15 * mm,
        card_width - 4 * mm,
        3 * mm,
        fill=1,
        stroke=0
    )

    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(6 * mm, card_height - 8 * mm, "YAMANUR VIMS")

    pdf.setFont("Helvetica", 6)
    pdf.drawRightString(
        card_width - 6 * mm,
        card_height - 8 * mm,
        "DIGITAL CITIZEN ID"
    )

    # Citizen information.
    name = str(citizen[1] or "Not provided")
    relationship = str(citizen[2] or "Citizen")
    age = str(citizen[3]) if citizen[3] is not None else "Not provided"
    gender = str(citizen[4] or "Not provided")
    family_name = str(citizen[6] or "Not provided")
    address = str(citizen[7] or "Not provided")
    display_id = str(citizen[0])

    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(6 * mm, card_height - 22 * mm, name[:30])

    pdf.setFont("Helvetica", 7)
    pdf.drawString(6 * mm, card_height - 28 * mm, f"VIMS ID: {display_id}")
    pdf.drawString(6 * mm, card_height - 34 * mm, f"Relation: {relationship[:20]}")
    pdf.drawString(6 * mm, card_height - 40 * mm, f"Age: {age}    Gender: {gender[:12]}")
    pdf.drawString(6 * mm, card_height - 46 * mm, f"Family: {family_name[:24]}")

    # QR code contains only a signed verification URL.
    qr_image = qrcode.make(verification_url)
    qr_buffer = BytesIO()
    qr_image.save(qr_buffer, format="PNG")
    qr_buffer.seek(0)

    pdf.drawImage(
        ImageReader(qr_buffer),
        card_width - 25 * mm,
        7 * mm,
        width=19 * mm,
        height=19 * mm,
        preserveAspectRatio=True,
        mask="auto"
    )

    pdf.setFillColor(colors.HexColor("#475569"))
    pdf.setFont("Helvetica", 5)
    pdf.drawRightString(
        card_width - 5 * mm,
        5 * mm,
        "Scan QR to verify"
    )

    pdf.save()
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name=f"VIMS_Citizen_ID_{display_id}.pdf",
        mimetype="application/pdf"
    )


@app.route("/verify-citizen")
def verify_citizen():

    token = request.args.get("token", "")

    if not token:
        return render_template(
            "verify_citizen.html",
            verified=False,
            citizen=None
        )

    serializer = URLSafeSerializer(
        app.secret_key,
        salt="vims-citizen-verification-v1"
    )

    try:
        payload = serializer.loads(token)
        citizen_id = int(payload["citizen_id"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return render_template(
            "verify_citizen.html",
            verified=False,
            citizen=None
        )

    citizen = get_vims_citizen(citizen_id)

    if citizen is None:
        return render_template(
            "verify_citizen.html",
            verified=False,
            citizen=None
        )

    # Public verification deliberately shows only the name and ID.
    public_citizen = {
        "name": citizen[1],
        "display_id": citizen[0]
    }

    return render_template(
        "verify_citizen.html",
        verified=True,
        citizen=public_citizen
    )


# ========================================
# EDIT FAMILY HEAD
# ========================================

@app.route("/edit_family_head/<int:family_id>", methods=["GET", "POST"])
def edit_family_head(family_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        family = cursor.execute("""
            SELECT id, family_name, family_head, address,
                   head_age, head_gender, head_phone
            FROM families
            WHERE id = ?
        """, (family_id,)).fetchone()

        if family is None:
            return "Family not found", 404

        if request.method == "POST":

            family_head = request.form.get("family_head", "").strip()
            address = request.form.get("address", "").strip()
            age_raw = request.form.get("head_age", "").strip()
            gender = request.form.get("head_gender", "").strip()
            phone = request.form.get("head_phone", "").strip()

            if not family_head:
                return "Family head name is required", 400

            try:
                age = int(age_raw) if age_raw else None
            except ValueError:
                return "Age must be a number", 400

            cursor.execute("""
                UPDATE families
                SET family_head = ?,
                    address = ?,
                    head_age = ?,
                    head_gender = ?,
                    head_phone = ?
                WHERE id = ?
            """, (
                family_head, address, age, gender, phone, family_id
            ))

            conn.commit()
            return redirect(url_for("citizens"))

    finally:
        conn.close()

    return render_template("edit_family_head.html", family=family)


# ========================================
# EDIT LEGACY CITIZEN
# ========================================

@app.route("/edit_citizen/<int:citizen_id>", methods=["GET", "POST"])
def edit_citizen(citizen_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        existing = cursor.execute(
            "SELECT photo FROM citizens WHERE id = ?",
            (citizen_id,)
        ).fetchone()

        if existing is None:
            return "Citizen not found", 404

        old_photo = existing[0]

        if request.method == "POST":

            name = request.form.get("name", "").strip()
            father_name = request.form.get("father_name", "").strip()
            age = request.form.get("age", type=int)
            gender = request.form.get("gender", "").strip()
            phone = request.form.get("phone", "").strip()
            house_number = request.form.get("house_number", "").strip()
            address = request.form.get("address", "").strip()

            if not name:
                return "Citizen name is required", 400

            try:
                new_photo = save_citizen_photo(request.files.get("photo"))
            except ValueError as error:
                return str(error), 400

            photo_to_save = new_photo if new_photo else old_photo

            cursor.execute("""
                UPDATE citizens
                SET name = ?, father_name = ?, age = ?,
                    gender = ?, phone = ?, house_number = ?,
                    address = ?, photo = ?
                WHERE id = ?
            """, (
                name, father_name, age, gender, phone,
                house_number, address, photo_to_save, citizen_id
            ))

            conn.commit()

            if new_photo and old_photo:
                delete_citizen_photo(old_photo)

            return redirect(url_for("citizens"))

        citizen = cursor.execute("""
            SELECT id, name, father_name, age, gender,
                   phone, house_number, address, photo
            FROM citizens
            WHERE id = ?
        """, (citizen_id,)).fetchone()

    finally:
        conn.close()

    return render_template("edit_citizen.html", citizen=citizen)


# ========================================
# DELETE LEGACY CITIZEN
# ========================================

@app.route("/delete_citizen/<int:citizen_id>", methods=["POST"])
def delete_citizen(citizen_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        citizen = cursor.execute(
            "SELECT photo FROM citizens WHERE id = ?",
            (citizen_id,)
        ).fetchone()

        if citizen is None:
            return "Citizen not found", 404

        cursor.execute(
            "DELETE FROM citizens WHERE id = ?",
            (citizen_id,)
        )

        conn.commit()

    finally:
        conn.close()

    if citizen[0]:
        delete_citizen_photo(citizen[0])

    return redirect(url_for("citizens"))


# ========================================
# FAMILY DETAILS
# ========================================

@app.route("/family_details/<int:family_id>")
def family_details(family_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        family = cursor.execute("""
            SELECT id, family_name, family_head, address,
                   head_age, head_gender, head_phone
            FROM families
            WHERE id = ?
        """, (family_id,)).fetchone()

        if family is None:
            return "Family not found", 404

        members = cursor.execute("""
            SELECT id, member_name, relationship, age, gender, phone
            FROM family_members
            WHERE family_id = ?
            ORDER BY id
        """, (family_id,)).fetchall()

    finally:
        conn.close()

    return render_template(
        "family_details.html",
        family=family,
        members=members
    )


# ========================================
# EDIT FAMILY MEMBER
# ========================================

@app.route("/edit_family_member/<int:member_id>", methods=["GET", "POST"])
def edit_family_member(member_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        if request.method == "POST":

            member_name = request.form.get("member_name", "").strip()
            relationship = request.form.get("relationship", "").strip()
            age_raw = request.form.get("age", "").strip()
            gender = request.form.get("gender", "").strip()
            phone = request.form.get("phone", "").strip()

            if not member_name or not relationship:
                return "Member name and relationship are required", 400

            try:
                age = int(age_raw) if age_raw else None
            except ValueError:
                return "Age must be a number", 400

            result = cursor.execute("""
                SELECT family_id
                FROM family_members
                WHERE id = ?
            """, (member_id,)).fetchone()

            if result is None:
                return "Family member not found", 404

            family_id = result[0]

            cursor.execute("""
                UPDATE family_members
                SET member_name = ?, relationship = ?,
                    age = ?, gender = ?, phone = ?
                WHERE id = ?
            """, (
                member_name, relationship, age,
                gender, phone, member_id
            ))

            conn.commit()

            return redirect(url_for("family_details", family_id=family_id))

        member = cursor.execute("""
            SELECT id, member_name, relationship, age,
                   gender, phone, family_id
            FROM family_members
            WHERE id = ?
        """, (member_id,)).fetchone()

    finally:
        conn.close()

    if member is None:
        return "Family member not found", 404

    return render_template("edit_family_member.html", member=member)


# ========================================
# DELETE FAMILY MEMBER
# ========================================

@app.route("/delete_family_member/<int:member_id>", methods=["POST"])
def delete_family_member(member_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        member = cursor.execute("""
            SELECT family_id
            FROM family_members
            WHERE id = ?
        """, (member_id,)).fetchone()

        if member is None:
            return "Family member not found", 404

        family_id = member[0]

        cursor.execute(
            "DELETE FROM family_members WHERE id = ?",
            (member_id,)
        )

        conn.commit()

    finally:
        conn.close()

    return redirect(url_for("family_details", family_id=family_id))


# ========================================
# FAMILIES LIST
# ========================================

@app.route("/families")
def families():

    conn = get_db()

    try:
        family_list = conn.execute("""
            SELECT
                f.id,
                f.family_name,
                f.family_head,
                f.address,
                (
                    SELECT COUNT(*)
                    FROM family_members fm
                    WHERE fm.family_id = f.id
                ) + 1 AS member_count
            FROM families f
            ORDER BY f.id DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template("families.html", families=family_list)


# ========================================
# ADD FAMILY
# ========================================

@app.route("/add_family", methods=["GET", "POST"])
def add_family():

    if request.method == "POST":

        family_name = request.form.get("family_name", "").strip()
        family_head = request.form.get("family_head", "").strip()
        address = request.form.get("address", "").strip()
        age_raw = request.form.get("head_age", "").strip()
        gender = request.form.get("head_gender", "").strip()
        phone = request.form.get("head_phone", "").strip()

        if not family_name or not family_head or not address:
            return "Family name, head name and address are required", 400

        try:
            head_age = int(age_raw) if age_raw else None
        except ValueError:
            return "Family head age must be a number", 400

        conn = get_db()

        try:
            conn.execute("""
                INSERT INTO families
                (
                    family_name, family_head, address,
                    head_age, head_gender, head_phone
                )
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                family_name, family_head, address,
                head_age, gender, phone
            ))
            conn.commit()
        finally:
            conn.close()

        return redirect(url_for("families"))

    return render_template("add_family.html")


# ========================================
# DELETE FULL FAMILY
# ========================================

@app.route("/delete_family/<int:family_id>", methods=["POST"])
def delete_family(family_id):

    conn = get_db()

    try:
        cursor = conn.cursor()

        family = cursor.execute(
            "SELECT id FROM families WHERE id = ?",
            (family_id,)
        ).fetchone()

        if family is None:
            return "Family not found", 404

        cursor.execute(
            "DELETE FROM family_members WHERE family_id = ?",
            (family_id,)
        )

        cursor.execute("""
            UPDATE citizens
            SET family_id = NULL
            WHERE family_id = ?
        """, (family_id,))

        cursor.execute(
            "DELETE FROM families WHERE id = ?",
            (family_id,)
        )

        conn.commit()

    finally:
        conn.close()

    return redirect(url_for("families"))


# ========================================
# ADD FAMILY MEMBER
# ========================================

@app.route("/add_family_member", methods=["GET", "POST"])
def add_family_member():

    conn = get_db()

    try:
        cursor = conn.cursor()

        if request.method == "POST":

            family_id = request.form.get("family_id", type=int)
            member_name = request.form.get("member_name", "").strip()
            relationship = request.form.get("relationship", "").strip()
            age_raw = request.form.get("age", "").strip()
            gender = request.form.get("gender", "").strip()
            phone = request.form.get("phone", "").strip()

            if not family_id or not member_name or not relationship:
                return "Family, member name and relationship are required", 400

            family = cursor.execute(
                "SELECT id FROM families WHERE id = ?",
                (family_id,)
            ).fetchone()

            if family is None:
                return "Selected family not found", 400

            try:
                age = int(age_raw) if age_raw else None
            except ValueError:
                return "Age must be a number", 400

            cursor.execute("""
                INSERT INTO family_members
                (family_id, member_name, relationship, age, gender, phone)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                family_id, member_name, relationship,
                age, gender, phone
            ))

            conn.commit()
            return redirect(url_for("families"))

        family_list = cursor.execute("""
            SELECT id, family_name, family_head
            FROM families
            ORDER BY family_name
        """).fetchall()

    finally:
        conn.close()

    return render_template("add_family_member.html", families=family_list)


# ========================================
# ANNOUNCEMENTS LIST
# ========================================

@app.route("/announcements")
def announcements():

    conn = get_db()

    try:
        announcement_list = conn.execute("""
            SELECT id, title
            FROM announcements
            ORDER BY id DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template(
        "announcements.html",
        announcements=announcement_list
    )


# ========================================
# ADD ANNOUNCEMENT
# ========================================

@app.route("/add_announcement", methods=["GET", "POST"])
def add_announcement():

    if request.method == "POST":

        title = request.form.get("title", "").strip()

        if not title:
            return "Announcement title is required", 400

        conn = get_db()

        try:
            conn.execute(
                "INSERT INTO announcements (title) VALUES (?)",
                (title,)
            )
            conn.commit()
        finally:
            conn.close()

        return redirect(url_for("announcements"))

    return render_template("add_announcement.html")


# ========================================
# DELETE ANNOUNCEMENT
# ========================================

@app.route("/delete_announcement/<int:announcement_id>", methods=["POST"])
def delete_announcement(announcement_id):

    conn = get_db()

    try:
        conn.execute(
            "DELETE FROM announcements WHERE id = ?",
            (announcement_id,)
        )
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("announcements"))


# ========================================
# COMPLAINTS LIST
# ========================================

@app.route("/complaints")
def complaints():

    conn = get_db()

    try:
        conn.execute(
            "ALTER TABLE complaints ADD COLUMN IF NOT EXISTS name TEXT"
        )
        conn.execute(
            "ALTER TABLE complaints ADD COLUMN IF NOT EXISTS phone TEXT"
        )
        conn.execute(
            "ALTER TABLE complaints ADD COLUMN IF NOT EXISTS description TEXT"
        )
        conn.commit()

        complaint_list = conn.execute("""
            SELECT id, subject, name, phone, description
            FROM complaints
            ORDER BY id DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template("complaints.html", complaints=complaint_list)


# ========================================
# ADD COMPLAINT
# ========================================

@app.route("/add_complaint", methods=["GET", "POST"])
def add_complaint():

    if request.method == "POST":

        subject = request.form.get("subject", "").strip()

        if not subject:
            return "Complaint subject is required", 400

        conn = get_db()

        try:
            conn.execute(
                "INSERT INTO complaints (subject) VALUES (?)",
                (subject,)
            )
            conn.commit()
        finally:
            conn.close()

        return redirect(url_for("complaints"))

    return render_template("add_complaint.html")


# ========================================
# DELETE COMPLAINT
# ========================================

@app.route("/delete_complaint/<int:complaint_id>", methods=["POST"])
def delete_complaint(complaint_id):

    conn = get_db()

    try:
        conn.execute(
            "DELETE FROM complaints WHERE id = ?",
            (complaint_id,)
        )
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("complaints"))


# ========================================
# EXPORT CITIZENS TO EXCEL
# ========================================

@app.route("/export_citizens")
def export_citizens():

    conn = get_db()

    try:
        citizens_data = conn.execute("""
            SELECT f.family_head, 'Head', f.head_age,
                   f.head_gender, f.head_phone,
                   f.family_name, f.address
            FROM families f

            UNION ALL

            SELECT fm.member_name, fm.relationship, fm.age,
                   fm.gender, fm.phone,
                   f.family_name, f.address
            FROM family_members fm
            JOIN families f ON f.id = fm.family_id

            ORDER BY 6, 1
        """).fetchall()
    finally:
        conn.close()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Village Citizens"

    sheet.append([
        "Name", "Relationship", "Age", "Gender",
        "Phone", "Family Name", "Address"
    ])

    for citizen in citizens_data:
        sheet.append(list(citizen))

    widths = [22, 18, 10, 14, 18, 22, 30]

    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="Yamanur_Village_Citizens.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


# ========================================
# EXPORT CITIZENS TO PDF
# ========================================

@app.route("/export_citizens_pdf")
def export_citizens_pdf():

    conn = get_db()

    try:
        citizens_data = conn.execute("""
            SELECT f.family_head, 'Head', f.head_age,
                   f.head_gender, f.head_phone,
                   f.family_name, f.address
            FROM families f

            UNION ALL

            SELECT fm.member_name, fm.relationship, fm.age,
                   fm.gender, fm.phone,
                   f.family_name, f.address
            FROM family_members fm
            JOIN families f ON f.id = fm.family_id

            ORDER BY 6, 1
        """).fetchall()
    finally:
        conn.close()

    output = BytesIO()

    pdf = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        rightMargin=25,
        leftMargin=25,
        topMargin=30,
        bottomMargin=30
    )

    styles = getSampleStyleSheet()
    elements = [
        Paragraph("Yamanur Village - Citizens List", styles["Title"]),
        Spacer(1, 20)
    ]

    data = [[
        "Name", "Relationship", "Age", "Gender",
        "Phone", "Family", "Address"
    ]]

    for citizen in citizens_data:
        data.append([
            str(value) if value is not None else ""
            for value in citizen
        ])

    table = Table(
        data,
        repeatRows=1,
        colWidths=[100, 75, 35, 55, 85, 85, 150]
    )

    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#eff6ff")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))

    elements.append(table)
    pdf.build(elements)
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="Yamanur_Village_Citizens.pdf",
        mimetype="application/pdf"
    )


# ========================================
# INITIALIZE AND RUN VIMS
# ========================================

# This runs for both local Python and Render/Gunicorn.
# It checks existing tables only; it does not erase or reset data.
UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
create_database()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
