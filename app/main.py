from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
import json
import logging
import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode
from collections import defaultdict

import httpx
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import create_engine, String, Integer, DateTime, ForeignKey, Text, select, desc
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, Session
from starlette.middleware.sessions import SessionMiddleware
from pwdlib import PasswordHash

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Rate limiting: track last print submission time per user (user_id -> datetime)
user_print_last_submission = {}
PRINT_RATE_LIMIT_SECONDS = 2  # Minimum 2 seconds between print submissions

APP_SECRET = os.getenv("APP_SECRET", "")
if len(APP_SECRET) < 24:
    raise RuntimeError("APP_SECRET must be at least 24 characters. Set it in .env.")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:////data/printqueue.db")
STORAGE_DIR = Path(os.getenv("STORAGE_DIR", "/data/uploads"))
TEMP_DIR = Path(os.getenv("TEMP_DIR", "/data/tmp"))
PRINTER_NAME = os.getenv("PRINTER_NAME", "Brother_MFC_L2710DW")
PRINTER_HOST = os.getenv("PRINTER_HOST", "192.168.3.191")
PRINTER_PORT = int(os.getenv("PRINTER_PORT", "9100"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
HTTPS_ONLY = os.getenv("SESSION_HTTPS_ONLY", "false").lower() == "true"
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
APP_URL = os.getenv("APP_URL", "http://localhost:8000")

if not ADMIN_PASSWORD:
    raise RuntimeError("ADMIN_PASSWORD must be set.")

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
TEMP_DIR.mkdir(parents=True, exist_ok=True)

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
password_hash = PasswordHash.recommended()

class Base(DeclarativeBase):
    pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str] = mapped_column(String(255), default="User")
    password: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="user")
    can_upload: Mapped[bool] = mapped_column(default=False)
    can_print: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    def gravatar_url(self, size: int = 48) -> str:
        """Generate Gravatar URL from email"""
        if not self.email:
            return f"https://www.gravatar.com/avatar/00000000000000000000000000000000?d=mp&s={size}"
        email_hash = hashlib.md5(self.email.lower().encode()).hexdigest()
        return f"https://www.gravatar.com/avatar/{email_hash}?d=identicon&s={size}"

class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    original_name: Mapped[str] = mapped_column(String(255))
    stored_name: Mapped[str] = mapped_column(String(255), unique=True)
    content_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class PrintJob(Base):
    __tablename__ = "print_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"))
    document_name: Mapped[str] = mapped_column(String(255))
    cups_job_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    copies: Mapped[int] = mapped_column(Integer, default=1)
    paper_size: Mapped[str] = mapped_column(String(20), default="A4")
    orientation: Mapped[str] = mapped_column(String(20), default="portrait")
    duplex: Mapped[str] = mapped_column(String(20), default="")
    color_mode: Mapped[str] = mapped_column(String(20), default="monochrome")
    page_range: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(30), default="Pending", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def bootstrap_admin():
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.username == ADMIN_USERNAME))
        if not admin:
            db.add(User(username=ADMIN_USERNAME, password=password_hash.hash(ADMIN_PASSWORD), role="admin"))
            db.commit()
bootstrap_admin()

app = FastAPI(title="PrintQueue", version="1.0.0")
app.add_middleware(SessionMiddleware, secret_key=APP_SECRET, https_only=HTTPS_ONLY, same_site="lax")
templates = Jinja2Templates(directory="app/templates")
app.mount("/static", StaticFiles(directory="app/static"), name="static")

ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".docx", ".doc", ".odt"}

def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("user_id")
    if not uid:
        raise HTTPException(status_code=401)
    user = db.get(User, uid)
    if not user:
        request.session.clear()
        raise HTTPException(status_code=401)
    return user

def admin_user(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user

def page(request: Request, name: str, context: dict, status_code: int = 200):
    return templates.TemplateResponse(name, {"request": request, **context}, status_code=status_code)

def safe_name(name: str) -> str:
    name = Path(name or "upload").name
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")
    return (name or "upload")[:200]

def cups_run(args: list[str], timeout: int = 30):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)

def printer_status():
    try:
        result = cups_run(["lpstat", "-p", PRINTER_NAME, "-l"])
        q = cups_run(["lpstat", "-o", PRINTER_NAME])
        return {"online": result.returncode == 0 and "disabled" not in result.stdout.lower(),
                "details": (result.stdout or result.stderr).strip(),
                "jobs": q.stdout.strip()}
    except Exception as exc:
        return {"online": False, "details": str(exc), "jobs": ""}

def refresh_job_status(job: PrintJob):
    if not job.cups_job_id:
        return job.status
    try:
        out = cups_run(["lpstat", "-W", "not-completed", "-o", PRINTER_NAME])
        line = next((x for x in out.stdout.splitlines() if f"-{job.cups_job_id}" in x), None)
        if line:
            line_lower = line.lower()
            if "processing" in line_lower or "held" in line_lower:
                job.status = "Printing"
            else:
                job.status = "Pending"
        else:
            if job.status in ("Pending", "Printing"):
                job.status = "Printed"
    except Exception:
        pass
    return job.status

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    if not request.session.get("user_id"):
        return RedirectResponse("/login", status_code=303)
    user = db.get(User, request.session["user_id"])
    if not user:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # Recent documents (for display, limited to 5)
    if user.role == "admin":
        docs = db.scalars(select(Document).order_by(desc(Document.uploaded_at)).limit(5)).all()
    else:
        docs = db.scalars(select(Document).where(Document.owner_id == user.id).order_by(desc(Document.uploaded_at)).limit(5)).all()

    # Recent jobs (for display, limited to 8)
    if user.role == "admin":
        jobs = db.scalars(select(PrintJob).order_by(desc(PrintJob.created_at)).limit(8)).all()
    else:
        jobs = db.scalars(select(PrintJob).where(PrintJob.owner_id == user.id).order_by(desc(PrintJob.created_at)).limit(8)).all()

    for j in jobs:
        refresh_job_status(j)
    db.commit()

    # Count total documents
    if user.role == "admin":
        total_docs = db.scalar(select(Document).count())
    else:
        total_docs = db.scalar(select(Document).where(Document.owner_id == user.id).count())

    # Count total jobs with correct status
    if user.role == "admin":
        all_jobs = db.scalars(select(PrintJob)).all()
    else:
        all_jobs = db.scalars(select(PrintJob).where(PrintJob.owner_id == user.id)).all()

    stats = {
        "documents": total_docs,
        "total_jobs": len(all_jobs),
        "pending": sum(x.status in ("Pending", "Processing") for x in all_jobs),
        "completed": sum(x.status == "Completed" for x in all_jobs)
    }
    return page(request, "dashboard.html", {"user": user, "docs": docs, "jobs": jobs, "stats": stats, "printer": printer_status()})

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return page(request, "login.html", {"error": ""})

@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == username))
    if not user or not password_hash.verify(password, user.password):
        # AUDIT LOG: Failed login attempt
        logger.warning(f"LOGIN_FAILED: username={username}, ip={request.client.host}")
        return page(request, "login.html", {"error": "Invalid username or password"}, 401)
    request.session.clear()
    request.session["user_id"] = user.id
    # AUDIT LOG: Successful login
    logger.info(f"LOGIN_SUCCESS: username={user.username}, role={user.role}, ip={request.client.host}")
    return RedirectResponse("/", status_code=303)

@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)

@app.get("/auth/google")
def google_login(request: Request):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(400, "Google login not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET environment variables.")
    state = uuid.uuid4().hex
    request.session["oauth_state"] = state
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": f"{APP_URL}/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "state": state
    }
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}", status_code=303)

@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = None, state: str = None, db: Session = Depends(get_db)):
    if not code or not state:
        raise HTTPException(400, "Missing authorization code or state")
    if state != request.session.get("oauth_state"):
        raise HTTPException(400, "Invalid state parameter")
    try:
        token_resp = httpx.post("https://oauth2.googleapis.com/token", data={
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": f"{APP_URL}/auth/google/callback",
            "grant_type": "authorization_code"
        })
        token_resp.raise_for_status()
        tokens = token_resp.json()
        access_token = tokens["access_token"]
        user_resp = httpx.get("https://www.googleapis.com/oauth2/v1/userinfo", headers={"Authorization": f"Bearer {access_token}"})
        user_resp.raise_for_status()
        user_info = user_resp.json()
        email = user_info.get("email")
        name = user_info.get("name", email.split("@")[0])
        user = db.scalar(select(User).where(User.username == email))
        if not user:
            user = User(username=email, email=email, display_name=name, password=password_hash.hash(uuid.uuid4().hex), role="user")
            db.add(user)
            db.commit()
        else:
            # Update display name and email if they changed
            if user.display_name != name or user.email != email:
                user.display_name = name
                user.email = email
                db.commit()
        request.session.clear()
        request.session["user_id"] = user.id
        # AUDIT LOG: Google OAuth success
        logger.info(f"OAUTH_SUCCESS: provider=google, email={email}, name={name}, role={user.role}")
        return RedirectResponse("/", status_code=303)
    except Exception as exc:
        # AUDIT LOG: Google OAuth failed
        logger.warning(f"OAUTH_FAILED: provider=google, error={str(exc)[:100]}")
        return page(request, "login.html", {"error": f"Google login failed: {str(exc)}"}, 401)

@app.get("/documents", response_class=HTMLResponse)
def documents_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    # Admins can view all documents, regular users see only their own
    if user.role == "admin":
        docs = db.scalars(select(Document).order_by(desc(Document.uploaded_at))).all()
    else:
        docs = db.scalars(select(Document).where(Document.owner_id == user.id).order_by(desc(Document.uploaded_at))).all()
    return page(request, "documents.html", {"user": user, "docs": docs, "max_mb": MAX_UPLOAD_MB})

@app.post("/documents/upload")
async def upload_document(request: Request, file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    # SECURITY: Check if user has upload permission
    if not user.can_upload:
        logger.warning(f"Unauthorized upload attempt by user {user.username} (can_upload: {user.can_upload})")
        raise HTTPException(403, "You do not have permission to upload documents. Contact an administrator.")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, "Unsupported file type. Allowed: PDF, PNG, JPG, TXT, DOC/DOCX and ODT.")
    stored = f"{uuid.uuid4().hex}{ext}"
    target = STORAGE_DIR / stored
    size = 0
    try:
        with target.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_MB * 1024 * 1024:
                    raise HTTPException(413, f"Maximum upload size is {MAX_UPLOAD_MB} MB.")
                out.write(chunk)
        doc = Document(owner_id=user.id, original_name=safe_name(file.filename), stored_name=stored,
                       content_type=file.content_type or "application/octet-stream", size=size)
        db.add(doc); db.commit()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return RedirectResponse("/documents?uploaded=1", status_code=303)

@app.get("/documents/{doc_id}/download")
def download_document(doc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    doc = db.get(Document, doc_id)
    if not doc or (doc.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404)
    path = STORAGE_DIR / doc.stored_name
    if not path.is_file():
        raise HTTPException(404, "Stored file is missing. Check NAS mount.")
    return FileResponse(path, filename=doc.original_name)

@app.post("/documents/{doc_id}/rename")
def rename_document(doc_id: int, name: str = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    doc = db.get(Document, doc_id)
    if not doc or (doc.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404)
    clean = safe_name(name)
    if not Path(clean).suffix:
        clean += Path(doc.original_name).suffix
    doc.original_name = clean
    db.commit()
    return RedirectResponse("/documents", status_code=303)

@app.post("/documents/{doc_id}/delete")
def delete_document(doc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    doc = db.get(Document, doc_id)
    if not doc or (doc.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404)
    (STORAGE_DIR / doc.stored_name).unlink(missing_ok=True)
    db.delete(doc); db.commit()
    return RedirectResponse("/documents", status_code=303)

def convert_for_print(source: Path) -> Path:
    ext = source.suffix.lower()
    if ext in {".doc", ".docx", ".odt"}:
        outdir = TEMP_DIR / uuid.uuid4().hex
        outdir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["libreoffice", "-env:UserInstallation=file://" + str(outdir / "profile"),
                               "--headless", "--convert-to", "pdf", "--outdir", str(outdir), str(source)],
                              capture_output=True, text=True, timeout=120)
        converted = outdir / (source.stem + ".pdf")
        if proc.returncode != 0 or not converted.exists():
            raise RuntimeError("Office document conversion failed: " + (proc.stderr or proc.stdout)[-1000:])
        return converted
    return source

@app.post("/print/{doc_id}")
def submit_print(doc_id: int, copies: int = Form(1), paper_size: str = Form("A4"),
                 orientation: str = Form("portrait"), duplex: str = Form(""),
                 color_mode: str = Form("monochrome"), page_range: str = Form(""),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    # RATE LIMITING: Prevent rapid print submissions
    now = datetime.utcnow()
    last_submission = user_print_last_submission.get(user.id)
    if last_submission and (now - last_submission).total_seconds() < PRINT_RATE_LIMIT_SECONDS:
        seconds_until_next = PRINT_RATE_LIMIT_SECONDS - (now - last_submission).total_seconds()
        raise HTTPException(429, f"Please wait {seconds_until_next:.1f} seconds before submitting another print job.")
    user_print_last_submission[user.id] = now

    # SECURITY: Check if user has print permission
    if not user.can_print:
        logger.warning(f"Unauthorized print attempt by user {user.username} (can_print: {user.can_print})")
        raise HTTPException(403, "You do not have permission to submit print jobs. Contact an administrator.")

    # SECURITY: Validate document exists and belongs to authorized user
    doc = db.get(Document, doc_id)
    if not doc or (doc.owner_id != user.id and user.role != "admin"):
        logger.warning(f"Print attempt for non-existent or unauthorized document {doc_id} by user {user.username}")
        raise HTTPException(404)

    # SECURITY: Verify file exists on disk (prevent path traversal)
    source = STORAGE_DIR / doc.stored_name
    if not source.is_file() or not source.resolve().is_relative_to(STORAGE_DIR.resolve()):
        logger.warning(f"Print attempt with invalid file path for document {doc_id}")
        raise HTTPException(404, "Document file is missing or inaccessible.")

    # SECURITY: Validate all print parameters (strict allowlist)
    if not isinstance(copies, int) or not 1 <= copies <= 99:
        raise HTTPException(400, "Copies must be between 1 and 99.")
    if paper_size not in {"A4", "Letter", "Legal"}:
        raise HTTPException(400, "Unsupported paper size.")
    if orientation not in {"portrait", "landscape"}:
        raise HTTPException(400, "Invalid orientation.")
    if duplex not in {"", "long", "short"}:
        raise HTTPException(400, "Invalid duplex mode.")
    if color_mode not in {"monochrome", "color"}:
        raise HTTPException(400, "Invalid color mode.")
    if page_range and not re.fullmatch(r"[0-9,\- ]{1,100}", page_range):
        raise HTTPException(400, "Invalid page range.")
    job = PrintJob(owner_id=user.id, document_id=doc.id, document_name=doc.original_name,
                   copies=copies, paper_size=paper_size, orientation=orientation,
                   duplex=duplex, color_mode=color_mode, page_range=page_range)
    db.add(job); db.commit(); db.refresh(job)
    try:
        printable = convert_for_print(source)
        options = [f"copies={copies}", f"media={paper_size}", f"orientation-requested={'4' if orientation == 'landscape' else '3'}"]
        if duplex == "long":
            options.append("sides=two-sided-long-edge")
        elif duplex == "short":
            options.append("sides=two-sided-short-edge")
        else:
            options.append("sides=one-sided")
        options.append("print-color-mode=monochrome" if color_mode == "monochrome" else "print-color-mode=color")
        if page_range:
            options.append(f"page-ranges={page_range.replace(' ', '')}")
        cmd = ["lp", "-d", PRINTER_NAME]
        for opt in options:
            cmd += ["-o", opt]
        cmd.append(str(printable))
        result = cups_run(cmd, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "CUPS rejected the job")
        match = re.search(r"request id is \S+-(\d+)", result.stdout, re.I)
        job.cups_job_id = int(match.group(1)) if match else None
        job.status = "Pending"
        db.commit()
        # AUDIT LOG: Successfully submitted print job
        logger.info(f"PRINT_SUBMITTED: job_id={job.id}, user={user.username}, doc={doc.original_name}, copies={copies}, cups_id={job.cups_job_id}")
        return RedirectResponse("/queue?submitted=1", status_code=303)
    except Exception as exc:
        job.status = "Failed"
        job.error = str(exc)[:2000]
        db.commit()
        # AUDIT LOG: Print job failed
        logger.error(f"PRINT_FAILED: job_id={job.id}, user={user.username}, doc={doc.original_name}, error={str(exc)[:100]}")
        return RedirectResponse("/queue?submitted=0", status_code=303)

@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    query = select(PrintJob).order_by(desc(PrintJob.created_at))
    if user.role != "admin":
        query = query.where(PrintJob.owner_id == user.id)
    jobs = db.scalars(query.limit(200)).all()
    for job in jobs:
        refresh_job_status(job)
    db.commit()
    owners = {u.id: u.username for u in db.scalars(select(User)).all()} if user.role == "admin" else {}
    return page(request, "queue.html", {"user": user, "jobs": jobs, "owners": owners})

@app.post("/queue/{job_id}/cancel")
def cancel_job(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = db.get(PrintJob, job_id)
    if not job or (job.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404)
    if job.status not in ("Pending", "Processing"):
        return RedirectResponse("/queue", status_code=303)
    if job.cups_job_id:
        result = cups_run(["cancel", f"{PRINTER_NAME}-{job.cups_job_id}"])
        if result.returncode != 0:
            job.error = result.stderr[:1000]
    job.status = "Cancelled"
    db.commit()
    return RedirectResponse("/queue", status_code=303)

@app.post("/queue/clear")
def clear_queue(user: User = Depends(current_user), db: Session = Depends(get_db)):
    query = select(PrintJob)
    if user.role != "admin":
        query = query.where(PrintJob.owner_id == user.id)
    jobs = db.scalars(query).all()
    for job in jobs:
        if job.status in ("Pending", "Processing"):
            if job.cups_job_id:
                cups_run(["cancel", f"{PRINTER_NAME}-{job.cups_job_id}"])
        db.delete(job)
    db.commit()
    return RedirectResponse("/queue", status_code=303)

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(admin_user)):
    status = printer_status()
    return page(request, "settings.html", {"user": user, "printer_name": PRINTER_NAME,
                "host": PRINTER_HOST, "port": PRINTER_PORT, "status": status})

@app.post("/settings/test")
def test_printer(user: User = Depends(admin_user)):
    result = subprocess.run(["bash", "-lc", f"timeout 3 bash -c '</dev/tcp/{PRINTER_HOST}/{PRINTER_PORT}'"],
                            capture_output=True, text=True)
    return RedirectResponse("/settings?test=" + ("ok" if result.returncode == 0 else "failed"), status_code=303)

@app.get("/admin/users", response_class=HTMLResponse)
def users_page(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.username)).all()
    return page(request, "users.html", {"user": user, "users": users})

@app.post("/admin/users")
def create_user(username: str = Form(...), password: str = Form(...), role: str = Form("user"),
                user: User = Depends(admin_user), db: Session = Depends(get_db)):
    username = username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username) or len(password) < 10 or role not in {"user", "admin"}:
        raise HTTPException(400, "Username must be 3-80 safe characters; password must be at least 10 characters.")
    if db.scalar(select(User).where(User.username == username)):
        raise HTTPException(409, "Username already exists.")
    db.add(User(username=username, password=password_hash.hash(password), role=role)); db.commit()
    return RedirectResponse("/admin/users", status_code=303)

@app.post("/admin/users/{user_id}/delete")
def delete_user(user_id: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target or target.id == user.id:
        raise HTTPException(400, "Cannot delete this account.")
    if target.role == "admin" and len(db.scalars(select(User).where(User.role == "admin")).all()) <= 1:
        raise HTTPException(400, "At least one administrator must remain.")
    # Preserve job history but remove the account's documents and stored files.
    for doc in db.scalars(select(Document).where(Document.owner_id == target.id)).all():
        (STORAGE_DIR / doc.stored_name).unlink(missing_ok=True)
        db.delete(doc)
    db.delete(target); db.commit()
    return RedirectResponse("/admin/users", status_code=303)

@app.post("/admin/users/{user_id}/toggle-upload")
def toggle_user_upload_permission(user_id: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    target.can_upload = not target.can_upload
    db.commit()
    logger.info(f"UPLOAD_PERMISSION_CHANGED: user={target.username}, can_upload={target.can_upload}, changed_by={user.username}")
    return RedirectResponse("/admin/users", status_code=303)

@app.post("/admin/users/{user_id}/toggle-print")
def toggle_user_print_permission(user_id: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    target.can_print = not target.can_print
    db.commit()
    logger.info(f"PRINT_PERMISSION_CHANGED: user={target.username}, can_print={target.can_print}, changed_by={user.username}")
    return RedirectResponse("/admin/users", status_code=303)

@app.get("/settings/printer-status")
def printer_status_api(user: User = Depends(current_user)):
    return printer_status()

@app.get("/api/job/{job_id}/status")
def get_job_status(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = db.get(PrintJob, job_id)
    if not job or (job.owner_id != user.id and user.role != "admin"):
        raise HTTPException(404)
    refresh_job_status(job)
    db.commit()
    return {"id": job.id, "status": job.status, "error": job.error, "document_name": job.document_name, "created_at": job.created_at.isoformat()}
