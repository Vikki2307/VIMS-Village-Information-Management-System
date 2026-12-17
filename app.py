from flask import Flask, render_template, request, redirect, url_for, session, send_file
from dotenv import load_dotenv
load_dotenv()

import os
import uuid
from io import BytesIO
from pathlib import Path

import psycopg
from psycopg.rows import tuple_row
from openpyxl import Workbook

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet

from werkzeug.security import generate_password_hash, check_password_hash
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
