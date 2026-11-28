"""Review-first tracker for handwritten purchase ledgers.

Run locally with: python app.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import shutil
import smtplib
import sqlite3
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
ARCHIVE = ROOT / "archive"
INPUT = ROOT / "input"
DB_PATH = DATA / "expenses.sqlite3"
ALLOWED_EXTENSIONS = {"pdf"}
JOBS: dict[str, dict] = {}
JOBS_LOCK = Lock()


def load_local_env() -> None:
    """Load simple KEY=value pairs without adding a runtime dependency."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_local_env()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "change-this-local-secret")
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024


def prepare_directories() -> None:
    for path in (DATA, ARCHIVE / "pdf", ARCHIVE / "json", ARCHIVE / "source_json", ARCHIVE / "pages", INPUT, ROOT / "tmp" / "uploads"):
        path.mkdir(parents=True, exist_ok=True)


@contextmanager
def db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                archive_key TEXT NOT NULL UNIQUE,
                pdf_relpath TEXT NOT NULL,
                page_count INTEGER NOT NULL DEFAULT 0,
                period_start TEXT,
                period_end TEXT,
                opening_balance REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'needs review',
                extraction_note TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS entries (
                id INTEGER PRIMARY KEY,
                scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                entry_date TEXT,
                description TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount >= 0),
                kind TEXT NOT NULL CHECK(kind IN ('expense', 'addition')),
                source_page INTEGER,
                confidence REAL,
                quantity REAL,
                unit TEXT,
                raw_text TEXT,
                needs_review INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_entries_scan_date ON entries(scan_id, entry_date, id);
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(scans)")}
        if "source_type" not in columns:
            conn.execute("ALTER TABLE scans ADD COLUMN source_type TEXT NOT NULL DEFAULT 'pdf'")
        if "source_relpath" not in columns:
            conn.execute("ALTER TABLE scans ADD COLUMN source_relpath TEXT")
            conn.execute("UPDATE scans SET source_relpath = pdf_relpath WHERE source_relpath IS NULL")
        entry_columns = {row[1] for row in conn.execute("PRAGMA table_info(entries)")}
        if "quantity" not in entry_columns:
            conn.execute("ALTER TABLE entries ADD COLUMN quantity REAL")
        if "unit" not in entry_columns:
            conn.execute("ALTER TABLE entries ADD COLUMN unit TEXT")
        if "reference_pdf_key" not in columns:
            conn.execute("ALTER TABLE scans ADD COLUMN reference_pdf_key TEXT")
        if "reference_pdf_filename" not in columns:
            conn.execute("ALTER TABLE scans ADD COLUMN reference_pdf_filename TEXT")
        if "reference_pdf_page_count" not in columns:
            conn.execute("ALTER TABLE scans ADD COLUMN reference_pdf_page_count INTEGER NOT NULL DEFAULT 0")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def as_amount(value: str | None) -> float:
    try:
        number = float((value or "").replace(",", "").strip())
    except ValueError as exc:
        raise ValueError("Amount must be a valid non-negative number.") from exc
    if number < 0:
        raise ValueError("Amount cannot be negative. Select Addition to add money.")
    return round(number, 2)


def validate_date(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError("Dates must use YYYY-MM-DD.") from exc


def canonical_description(entry: dict) -> str:
    """Keep known purchase labels consistent while retaining literal OCR in raw_text."""
    names = {
        "chicken": "Chicken",
        "boneless_chicken": "Boneless chicken",
        "mutton": "Mutton",
        "eggs": "Eggs",
        "keema": "Keema",
    }
    category = str(entry.get("category") or "").strip().lower()
    return names.get(category) or str(entry.get("description") or entry.get("items") or category).strip()


def optional_quantity(value) -> float | None:
    if value in (None, ""):
        return None
    quantity = as_amount(str(value))
    if quantity == 0:
        raise ValueError("Quantity must be greater than zero when provided.")
    return quantity


def optional_unit(value) -> str | None:
    unit = str(value or "").strip().lower()
    if not unit:
        return None
    if len(unit) > 20:
        raise ValueError("Unit is too long.")
    return unit


def display_description(entry) -> str:
    quantity, unit = entry["quantity"], entry["unit"]
    if quantity is not None and unit:
        return f"{entry['description']} ({quantity:g} {unit})"
    return entry["description"]


def scan_totals(scan_id: int) -> dict:
    with db() as conn:
        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if not scan:
            abort(404)
        totals = conn.execute(
            """SELECT
                COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount END), 0) AS expenses,
                COALESCE(SUM(CASE WHEN kind = 'addition' THEN amount END), 0) AS additions
               FROM entries WHERE scan_id = ?""",
            (scan_id,),
        ).fetchone()
    opening = float(scan["opening_balance"])
    expenses, additions = float(totals["expenses"]), float(totals["additions"])
    return {"scan": scan, "opening": opening, "expenses": expenses, "additions": additions,
            "closing": round(opening + additions - expenses, 2)}


def previous_closing_balance() -> float:
    """Use the newest completed ledger state as the starting point for a new scan."""
    with db() as conn:
        previous = conn.execute("""SELECT s.opening_balance,
            COALESCE(SUM(CASE WHEN e.kind='expense' THEN e.amount END), 0) expenses,
            COALESCE(SUM(CASE WHEN e.kind='addition' THEN e.amount END), 0) additions
            FROM scans s LEFT JOIN entries e ON e.scan_id=s.id
            GROUP BY s.id ORDER BY s.id DESC LIMIT 1""").fetchone()
    if not previous:
        return 0.0
    return round(float(previous["opening_balance"]) + float(previous["additions"]) - float(previous["expenses"]), 2)


def pages_for_pdf(pdf: Path, archive_key: str) -> list[Path]:
    output = ARCHIVE / "pages" / archive_key
    output.mkdir(parents=True, exist_ok=True)
    prefix = output / "page"
    poppler = Path(os.environ.get("PDFTOPPM_PATH", ""))
    candidates = [poppler] if str(poppler) not in {"", "."} else []
    candidates += [
        Path(r"C:\\Users\\ibaro\\.cache\\codex-runtimes\\codex-primary-runtime\\dependencies\\native\\poppler\\Library\\bin\\pdftoppm.exe"),
    ]
    command = None
    for candidate in candidates:
        if candidate.exists():
            command = str(candidate)
            break
    command = command or shutil.which("pdftoppm")
    if command is None:
        raise RuntimeError("pdftoppm is required to prepare the PDF pages for extraction.")
    try:
        subprocess.run([command, "-png", "-r", "180", str(pdf), str(prefix)], check=True,
                       capture_output=True, text=True, timeout=90)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not render PDF pages: {exc}") from exc
    pages = sorted(output.glob("page-*.png"))
    if not pages:
        raise RuntimeError("No rendered pages were created from the PDF.")
    return pages


EXTRACTION_INSTRUCTIONS = (ROOT / "prompt.txt").read_text(encoding="utf-8")


def extractor_ready() -> bool:
    return bool(os.environ.get("EXTRACTOR_BASE_URL") or os.environ.get("OPENAI_API_KEY"))


def extract_page(page: Path) -> dict:
    api_key = os.environ.get("EXTRACTOR_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not extractor_ready():
        return {"entries": [], "notes": "No extractor configured; add entries manually after reviewing the scan."}
    image_data = base64.b64encode(page.read_bytes()).decode("ascii")
    payload = {
        "model": os.environ.get("EXTRACTOR_MODEL") or os.environ.get("OPENAI_MODEL", "gpt-4o"),
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": EXTRACTION_INSTRUCTIONS},
            {"type": "input_image", "image_url": f"data:image/png;base64,{image_data}", "detail": "high"},
        ]}],
        "text": {"format": {"type": "json_object"}},
        "temperature": 0,
    }
    base_url = os.environ.get("EXTRACTOR_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(f"{base_url}/responses", data=json.dumps(payload).encode(), method="POST", headers=headers)
    try:
        with urlopen(req, timeout=90) as response:
            result = json.load(response)
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Vision extraction failed ({exc.code}): {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Vision extraction could not connect: {exc.reason}") from exc
    text = result.get("output_text", "")
    if not text:
        for item in result.get("output", []):
            for content in item.get("content", []):
                if content.get("type") == "output_text":
                    text += content.get("text", "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Vision extraction returned invalid JSON; no entries were saved.") from exc


def write_scan_json(scan_id: int) -> None:
    totals = scan_totals(scan_id)
    with db() as conn:
        entries = conn.execute("SELECT * FROM entries WHERE scan_id = ? ORDER BY entry_date, id", (scan_id,)).fetchall()
    scan = dict(totals["scan"])
    document = {"exported_at": now(), "scan": scan,
                "totals": {key: totals[key] for key in ("opening", "expenses", "additions", "closing")},
                "entries": [dict(row) for row in entries]}
    path = ARCHIVE / "json" / f"{scan['archive_key']}.json"
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")


def import_pdf(upload, progress=None) -> int:
    progress = progress or (lambda _message: None)
    filename = secure_filename(upload.filename or "")
    if not filename or filename.rsplit(".", 1)[-1].lower() not in ALLOWED_EXTENSIONS:
        raise ValueError("Please upload a PDF scan.")
    progress("Reading and fingerprinting the PDF")
    source_key = hashlib.sha256(upload.read()).hexdigest()
    upload.stream.seek(0)
    with db() as conn:
        duplicate = conn.execute("SELECT id FROM scans WHERE archive_key = ?", (source_key,)).fetchone()
    if duplicate:
        raise ValueError(f"This exact scan is already archived as scan #{duplicate['id']}.")
    archive_pdf = ARCHIVE / "pdf" / f"{source_key}.pdf"
    progress("Creating the permanent PDF archive")
    upload.save(archive_pdf)
    try:
        progress("Rendering PDF pages for handwriting analysis")
        pages = pages_for_pdf(archive_pdf, source_key)
        all_entries, notes = [], []
        for page_number, page in enumerate(pages, start=1):
            progress(f"Extracting handwritten entries from page {page_number} of {len(pages)}")
            page_result = extract_page(page)
            notes.append(f"Page {page_number}: {page_result.get('notes', '')}".strip())
            for entry in page_result.get("entries", []):
                try:
                    description = canonical_description(entry)
                    quantity, unit = optional_quantity(entry.get("quantity")), optional_unit(entry.get("unit"))
                    amount = as_amount(str(entry.get("amount", "")))
                    kind = str(entry.get("kind") or "expense").lower()
                    if not description or kind not in {"expense", "addition"}:
                        continue
                    all_entries.append({"entry_date": validate_date(entry.get("date") or entry.get("entry_date")), "description": description,
                                        "amount": amount, "kind": kind, "source_page": page_number,
                                        "confidence": min(1, max(0, float(entry.get("confidence", 0)))),
                                        "quantity": quantity, "unit": unit,
                                        "raw_text": str(entry.get("evidence") or entry.get("raw_text") or ""), "needs_review": 1})
                except (ValueError, TypeError):
                    notes.append(f"Page {page_number}: skipped one invalid generated entry.")
        detected_dates = [entry["entry_date"] for entry in all_entries if entry["entry_date"]]
        progress("Saving extracted entries for review")
        with db() as conn:
            cursor = conn.execute(
                """INSERT INTO scans(title, original_filename, archive_key, pdf_relpath, source_type, source_relpath, page_count, opening_balance, period_start, period_end, status, extraction_note, created_at)
                   VALUES (?, ?, ?, ?, 'pdf', ?, ?, ?, ?, ?, 'needs review', ?, ?)""",
                (Path(filename).stem, filename, source_key, f"pdf/{source_key}.pdf", f"pdf/{source_key}.pdf", len(pages), previous_closing_balance(),
                 min(detected_dates) if detected_dates else None, date.today().isoformat(), "\n".join(notes), now()),
            )
            scan_id = cursor.lastrowid
            conn.executemany(
                """INSERT INTO entries(scan_id, entry_date, description, amount, kind, source_page, confidence, quantity, unit, raw_text, needs_review, created_at)
                   VALUES (:scan_id, :entry_date, :description, :amount, :kind, :source_page, :confidence, :quantity, :unit, :raw_text, :needs_review, :created_at)""",
                [{**entry, "scan_id": scan_id, "created_at": now()} for entry in all_entries],
            )
        write_scan_json(scan_id)
        progress("Archive and review data are ready")
        return scan_id
    except Exception:
        # Preserve the source PDF in archive even if OCR/rasterization fails; it is evidence for recovery.
        raise


def set_job(job_id: str, message: str | None = None, **values) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        if message:
            job["logs"].append({"at": datetime.now().strftime("%H:%M:%S"), "message": message})
        job.update(values)


def run_pdf_job(job_id: str, temp_path: Path, filename: str) -> None:
    try:
        with temp_path.open("rb") as stream:
            scan_id = import_pdf(FileStorage(stream=stream, filename=filename, content_type="application/pdf"),
                                 progress=lambda message: set_job(job_id, message))
        set_job(job_id, "Finished. Opening the review screen.", state="complete", scan_id=scan_id)
    except Exception as exc:
        set_job(job_id, "Processing stopped. You can correct or retry the scan.", state="error", error=str(exc))
    finally:
        temp_path.unlink(missing_ok=True)


def import_input_folder() -> tuple[list[int], list[str]]:
    """Archive every new PDF placed in input/. Existing source files are retained."""
    imported, failures = [], []
    if not extractor_ready():
        return imported, ["PDF input flow requires an extractor. Configure OPENAI_API_KEY or LM Studio EXTRACTOR_BASE_URL."]
    for source in sorted(INPUT.glob("*.pdf")):
        try:
            with source.open("rb") as handle:
                imported.append(import_pdf(FileStorage(stream=handle, filename=source.name, content_type="application/pdf")))
        except (ValueError, RuntimeError) as exc:
            # Duplicate files are reported but never removed from input/.
            failures.append(f"{source.name}: {exc}")
    return imported, failures


def import_json_upload(upload) -> int:
    """Archive an external extraction JSON and start its review flow."""
    filename = secure_filename(upload.filename or "")
    if not filename or filename.rsplit(".", 1)[-1].lower() != "json":
        raise ValueError("Please upload an extraction JSON file.")
    return import_json_bytes(upload.read(), filename)


def import_pasted_json(text: str, reference_pdf=None) -> int:
    """Archive JSON pasted into the review form using the normal JSON flow."""
    if not text or not text.strip():
        raise ValueError("Paste an extraction JSON document or choose a JSON file.")
    return import_json_bytes(text.encode("utf-8"), "pasted-extraction.json", reference_pdf)


def archive_reference_pdf(upload) -> tuple[str, str, int]:
    """Archive a PDF supplied as visual evidence for an external JSON import."""
    filename = secure_filename(upload.filename or "")
    if not filename or filename.rsplit(".", 1)[-1].lower() not in ALLOWED_EXTENSIONS:
        raise ValueError("The optional reference scan must be a PDF file.")
    raw = upload.read()
    if not raw:
        raise ValueError("The optional reference scan is empty.")
    reference_key = hashlib.sha256(raw).hexdigest()
    archive_pdf = ARCHIVE / "pdf" / f"{reference_key}.pdf"
    if not archive_pdf.exists():
        archive_pdf.write_bytes(raw)
    page_directory = ARCHIVE / "pages" / reference_key
    pages = sorted(page_directory.glob("page-*.png")) if page_directory.exists() else []
    if not pages:
        pages = pages_for_pdf(archive_pdf, reference_key)
    return reference_key, filename, len(pages)


def import_json_bytes(raw: bytes, filename: str, reference_pdf=None) -> int:
    """Validate, archive, and load externally produced extraction JSON."""
    source_key = hashlib.sha256(raw).hexdigest()
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("The uploaded file is not valid UTF-8 JSON.") from exc
    if not isinstance(document, dict) or not isinstance(document.get("entries"), list):
        raise ValueError("JSON must be an object with an entries array.")
    with db() as conn:
        duplicate = conn.execute("SELECT id FROM scans WHERE archive_key = ?", (source_key,)).fetchone()
    if duplicate:
        raise ValueError(f"This exact JSON is already archived as scan #{duplicate['id']}.")
    reference = archive_reference_pdf(reference_pdf) if reference_pdf and reference_pdf.filename else (None, None, 0)
    source_path = ARCHIVE / "source_json" / f"{source_key}.json"
    source_path.write_bytes(raw)
    rows, notes, dates = [], [], []
    for index, entry in enumerate(document["entries"], start=1):
        if not isinstance(entry, dict):
            notes.append(f"Entry {index}: skipped because it is not an object.")
            continue
        try:
            item = canonical_description(entry)
            if not item:
                raise ValueError("missing description/items/category")
            quantity, unit = optional_quantity(entry.get("quantity")), optional_unit(entry.get("unit"))
            entry_date = validate_date(entry.get("date") or entry.get("entry_date"))
            if entry_date:
                dates.append(entry_date)
            kind = str(entry.get("kind") or "expense").lower()
            if kind not in {"expense", "addition"}:
                raise ValueError("invalid kind")
            rows.append({"entry_date": entry_date, "description": item,
                         "amount": as_amount(str(entry.get("amount", ""))), "kind": kind,
                         "source_page": entry.get("source_page"),
                         "confidence": min(1, max(0, float(entry.get("confidence", 0)))), "quantity": quantity, "unit": unit,
                         "raw_text": str(entry.get("evidence") or entry.get("raw_text") or "Imported JSON"),
                         "needs_review": 1})
        except (ValueError, TypeError):
            notes.append(f"Entry {index}: skipped because required fields were invalid.")
    if not rows:
        raise ValueError("No valid ledger entries were found in the JSON.")
    source_scan = document.get("scan") if isinstance(document.get("scan"), dict) else document
    title = str(source_scan.get("title") or Path(filename).stem).strip()
    with db() as conn:
        cursor = conn.execute(
            """INSERT INTO scans(title, original_filename, archive_key, pdf_relpath, source_type, source_relpath, page_count, opening_balance, period_start, period_end, status, extraction_note, created_at, reference_pdf_key, reference_pdf_filename, reference_pdf_page_count)
               VALUES (?, ?, ?, '', 'json', ?, 0, ?, ?, ?, 'needs review', ?, ?, ?, ?, ?)""",
            (title, filename, source_key, f"source_json/{source_key}.json", previous_closing_balance(), min(dates) if dates else None,
             date.today().isoformat(), "Imported external extraction JSON. " + " ".join(notes), now(), *reference),
        )
        scan_id = cursor.lastrowid
        conn.executemany(
            """INSERT INTO entries(scan_id, entry_date, description, amount, kind, source_page, confidence, quantity, unit, raw_text, needs_review, created_at)
               VALUES (:scan_id, :entry_date, :description, :amount, :kind, :source_page, :confidence, :quantity, :unit, :raw_text, :needs_review, :created_at)""",
            [{**row, "scan_id": scan_id, "created_at": now()} for row in rows],
        )
    write_scan_json(scan_id)
    return scan_id


def build_summary(scan_id: int) -> str:
    totals = scan_totals(scan_id)
    scan = totals["scan"]
    with db() as conn:
        entries = conn.execute("SELECT * FROM entries WHERE scan_id = ? ORDER BY COALESCE(entry_date, '9999-12-31'), id", (scan_id,)).fetchall()
    lines = [f"Purchase ledger: {scan['title']}", f"Period: {scan['period_start'] or 'Not set'} to {scan['period_end'] or 'Not set'}", "",
             f"Opening balance: {totals['opening']:.2f}", f"Additions: {totals['additions']:.2f}",
             f"Expenses: {totals['expenses']:.2f}", f"Closing balance: {totals['closing']:.2f}", "", "Date-wise entries:"]
    for entry in entries:
        marker = "[REVIEW] " if entry["needs_review"] else ""
        sign = "+" if entry["kind"] == "addition" else "-"
        lines.append(f"{entry['entry_date'] or 'Undated'} | {marker}{display_description(entry)} | {sign}{entry['amount']:.2f}")
    return "\n".join(lines)


@app.route("/")
def index():
    with db() as conn:
        scans = conn.execute("""SELECT s.*, COALESCE(SUM(CASE WHEN e.kind='expense' THEN e.amount END), 0) expenses,
            COALESCE(SUM(CASE WHEN e.kind='addition' THEN e.amount END), 0) additions
            FROM scans s LEFT JOIN entries e ON e.scan_id=s.id GROUP BY s.id ORDER BY s.id DESC""").fetchall()
    return render_template("index.html", scans=scans)


@app.post("/scans/import")
def upload_scan():
    # The browser sends an AJAX request so expensive image extraction does not leave the UI blank.
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        upload = request.files.get("pdf")
        filename = secure_filename(upload.filename or "") if upload else ""
        if not upload or not filename or filename.rsplit(".", 1)[-1].lower() not in ALLOWED_EXTENSIONS:
            return jsonify({"error": "Choose a PDF scan to import."}), 400
        job_id = uuid.uuid4().hex
        temp_path = ROOT / "tmp" / "uploads" / f"{job_id}.pdf"
        upload.save(temp_path)
        with JOBS_LOCK:
            JOBS[job_id] = {"state": "running", "logs": [{"at": datetime.now().strftime("%H:%M:%S"), "message": "Upload received. Preparing the PDF."}], "scan_id": None, "error": None}
        Thread(target=run_pdf_job, args=(job_id, temp_path, filename), daemon=True).start()
        return jsonify({"job_id": job_id}), 202
    try:
        scan_id = import_pdf(request.files.get("pdf")) if request.files.get("pdf") else None
        if scan_id is None:
            raise ValueError("Choose a PDF to import.")
        flash("Scan archived. Review every extracted row before using the totals.", "success")
        return redirect(url_for("scan_detail", scan_id=scan_id))
    except (ValueError, RuntimeError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))


@app.get("/jobs/<job_id>")
def job_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "This progress session is no longer available."}), 404
        return jsonify(dict(job))


@app.post("/scans/import-json")
def upload_json():
    try:
        upload = request.files.get("json")
        reference_pdf = request.files.get("reference_pdf")
        pasted_json = request.form.get("json_text", "")
        has_file = bool(upload and upload.filename)
        has_pasted_json = bool(pasted_json.strip())
        if has_file and has_pasted_json:
            raise ValueError("Choose a JSON file or paste JSON, not both.")
        if has_file:
            scan_id = import_json_bytes(upload.read(), secure_filename(upload.filename or ""), reference_pdf)
        else:
            scan_id = import_pasted_json(pasted_json, reference_pdf)
        flash("JSON archived and loaded for review. Confirm all entries before finalising.", "success")
        return redirect(url_for("scan_detail", scan_id=scan_id))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))


@app.route("/scans/<int:scan_id>", methods=["GET", "POST"])
def scan_detail(scan_id: int):
    if request.method == "POST":
        try:
            period_start = validate_date(request.form.get("period_start"))
            period_end = validate_date(request.form.get("period_end"))
            if period_start and period_end and period_start > period_end:
                raise ValueError("Period end cannot be before the period start.")
            with db() as conn:
                conn.execute("""UPDATE scans SET title=?, opening_balance=?, period_start=?, period_end=?, status=? WHERE id=?""",
                             (request.form.get("title", "").strip() or "Untitled scan", as_amount(request.form.get("opening_balance")),
                              period_start, period_end, request.form.get("status", "needs review"), scan_id))
            write_scan_json(scan_id)
            flash("Scan details saved.", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("scan_detail", scan_id=scan_id))
    totals = scan_totals(scan_id)
    with db() as conn:
        entries = conn.execute("SELECT * FROM entries WHERE scan_id=? ORDER BY COALESCE(entry_date, '9999-12-31'), id", (scan_id,)).fetchall()
        prior_scans = conn.execute("""SELECT s.*, COALESCE(SUM(CASE WHEN e.kind='expense' THEN e.amount END),0) expenses,
            COALESCE(SUM(CASE WHEN e.kind='addition' THEN e.amount END),0) additions
            FROM scans s LEFT JOIN entries e ON e.scan_id=s.id WHERE s.id < ?
            GROUP BY s.id ORDER BY s.id DESC""", (scan_id,)).fetchall()
        history = []
        for prior in prior_scans:
            preview = conn.execute("SELECT description, amount FROM entries WHERE scan_id=? ORDER BY id LIMIT 3", (prior["id"],)).fetchall()
            history.append({"scan": prior, "preview": preview,
                            "closing": float(prior["opening_balance"]) + float(prior["additions"]) - float(prior["expenses"])})
    source_json = None
    if totals["scan"]["source_type"] == "json":
        source_path = ARCHIVE / "source_json" / f"{totals['scan']['archive_key']}.json"
        try:
            source_json = json.dumps(json.loads(source_path.read_text(encoding="utf-8")), indent=2, ensure_ascii=False)
        except (OSError, json.JSONDecodeError):
            source_json = "The archived source JSON could not be displayed."
    return render_template("scan.html", totals=totals, entries=entries, history=history, source_json=source_json,
                           scan_summary=build_summary(scan_id) if totals["scan"]["status"] == "final" else None,
                           default_recipients=os.environ.get("SUMMARY_RECIPIENTS", ""))


@app.post("/scans/<int:scan_id>/entries")
def create_entry(scan_id: int):
    try:
        description = request.form.get("description", "").strip()
        if not description:
            raise ValueError("Item/description is required.")
        kind = request.form.get("kind", "expense")
        if kind not in {"expense", "addition"}:
            raise ValueError("Entry type must be an expense or addition.")
        entry_date = validate_date(request.form.get("entry_date"))
        quantity = optional_quantity(request.form.get("quantity"))
        unit = optional_unit(request.form.get("unit"))
        amount = as_amount(request.form.get("amount"))
        with db() as conn:
            cursor = conn.execute("""INSERT INTO entries(scan_id,entry_date,description,amount,kind,source_page,confidence,quantity,unit,raw_text,needs_review,created_at)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (scan_id, entry_date, description, amount, kind, None, None, quantity, unit, "Manually added", 0, now()))
            entry_id = cursor.lastrowid
        write_scan_json(scan_id)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True, "summary": build_summary(scan_id) if scan_totals(scan_id)["scan"]["status"] == "final" else None,
                            "entry": {"id": entry_id, "entry_date": entry_date, "description": description,
                                                     "quantity": quantity, "unit": unit, "amount": amount, "kind": kind}}), 201
        flash("Entry added.", "success")
    except ValueError as exc:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"error": str(exc)}), 400
        flash(str(exc), "error")
    return redirect(url_for("scan_detail", scan_id=scan_id))


@app.post("/scans/<int:scan_id>/reference-pdf")
def attach_reference_pdf(scan_id: int):
    scan = scan_totals(scan_id)["scan"]
    try:
        if scan["source_type"] == "pdf":
            raise ValueError("This record already has its original scanned PDF.")
        upload = request.files.get("reference_pdf")
        if not upload or not upload.filename:
            raise ValueError("Choose a scanned PDF to attach.")
        reference_key, filename, page_count = archive_reference_pdf(upload)
        with db() as conn:
            conn.execute("""UPDATE scans SET reference_pdf_key=?, reference_pdf_filename=?, reference_pdf_page_count=?
                            WHERE id=?""", (reference_key, filename, page_count, scan_id))
        write_scan_json(scan_id)
        flash("Scanned PDF attached for reference.", "success")
    except (RuntimeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("scan_detail", scan_id=scan_id))


@app.post("/entries/<int:entry_id>")
def update_entry(entry_id: int):
    with db() as conn:
        entry = conn.execute("SELECT scan_id FROM entries WHERE id=?", (entry_id,)).fetchone()
    if not entry:
        abort(404)
    scan_id = entry["scan_id"]
    try:
        description = request.form.get("description", "").strip()
        if not description:
            raise ValueError("Item/description is required.")
        with db() as conn:
            conn.execute("""UPDATE entries SET entry_date=?,description=?,amount=?,kind=?,quantity=?,unit=?,needs_review=? WHERE id=?""",
                         (validate_date(request.form.get("entry_date")), description, as_amount(request.form.get("amount")),
                          request.form.get("kind", "expense"), optional_quantity(request.form.get("quantity")), optional_unit(request.form.get("unit")),
                          int(bool(request.form.get("needs_review"))), entry_id))
        write_scan_json(scan_id)
        flash("Entry saved.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("scan_detail", scan_id=scan_id))


@app.post("/scans/<int:scan_id>/entries/bulk")
def bulk_update_entries(scan_id: int):
    payload = request.get_json(silent=True) or {}
    submitted = payload.get("entries")
    if not isinstance(submitted, list):
        return jsonify({"error": "No entries were submitted."}), 400
    try:
        updates = []
        for item in submitted:
            entry_id = int(item.get("id"))
            description = str(item.get("description") or "").strip()
            kind = str(item.get("kind") or "expense")
            if not description or kind not in {"expense", "addition"}:
                raise ValueError("Each entry needs a description and valid type.")
            updates.append((validate_date(item.get("entry_date")), description, as_amount(str(item.get("amount", ""))),
                            kind, optional_quantity(item.get("quantity")), optional_unit(item.get("unit")),
                            int(bool(item.get("needs_review"))), entry_id))
        with db() as conn:
            valid_ids = {row["id"] for row in conn.execute("SELECT id FROM entries WHERE scan_id=?", (scan_id,))}
            if {item[-1] for item in updates} != valid_ids:
                raise ValueError("The ledger changed; refresh the page and try saving again.")
            conn.executemany("UPDATE entries SET entry_date=?, description=?, amount=?, kind=?, quantity=?, unit=?, needs_review=? WHERE id=?", updates)
        write_scan_json(scan_id)
        return jsonify({"ok": True, "message": f"Saved {len(updates)} entries.",
                        "summary": build_summary(scan_id) if scan_totals(scan_id)["scan"]["status"] == "final" else None})
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/entries/<int:entry_id>/delete")
def delete_entry(entry_id: int):
    with db() as conn:
        entry = conn.execute("SELECT scan_id FROM entries WHERE id=?", (entry_id,)).fetchone()
        if not entry:
            abort(404)
        conn.execute("DELETE FROM entries WHERE id=?", (entry_id,))
    write_scan_json(entry["scan_id"])
    flash("Entry deleted.", "success")
    return redirect(url_for("scan_detail", scan_id=entry["scan_id"]))


@app.post("/scans/<int:scan_id>/delete")
def delete_scan(scan_id: int):
    totals = scan_totals(scan_id)
    scan = totals["scan"]
    if scan["status"] != "needs review":
        flash("Only scans still marked 'needs review' can be deleted. Change the status only when the record is ready to keep.", "error")
        return redirect(url_for("scan_detail", scan_id=scan_id))
    archive_key = scan["archive_key"]
    with db() as conn:
        conn.execute("DELETE FROM scans WHERE id=?", (scan_id,))
    for path in (ARCHIVE / "pdf" / f"{archive_key}.pdf", ARCHIVE / "json" / f"{archive_key}.json",
                 ARCHIVE / "source_json" / f"{archive_key}.json"):
        path.unlink(missing_ok=True)
    page_dir = ARCHIVE / "pages" / archive_key
    if page_dir.exists():
        shutil.rmtree(page_dir)
    flash("Review scan cancelled and its archive files were removed.", "success")
    return redirect(url_for("index"))


@app.get("/scans/<int:scan_id>/summary.txt")
def download_summary(scan_id: int):
    return app.response_class(build_summary(scan_id), mimetype="text/plain",
                              headers={"Content-Disposition": f"attachment; filename=scan-{scan_id}-summary.txt"})


@app.post("/scans/<int:scan_id>/email")
def email_summary(scan_id: int):
    recipients = [x.strip() for x in request.form.get("recipients", "").split(",") if x.strip()]
    required = ["SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM"]
    if not recipients or any(not os.environ.get(key) for key in required):
        flash("Configure SMTP_* variables and enter at least one recipient, or download the summary text instead.", "error")
        return redirect(url_for("scan_detail", scan_id=scan_id))
    scan = scan_totals(scan_id)["scan"]
    message = EmailMessage()
    message["Subject"] = f"Purchase ledger summary - {scan['title']}"
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = ", ".join(recipients)
    message.set_content(build_summary(scan_id))
    try:
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=20) as server:
            if os.environ.get("SMTP_USE_TLS", "true").lower() == "true":
                server.starttls()
            server.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
            server.send_message(message)
        flash("Summary emailed.", "success")
    except (OSError, smtplib.SMTPException) as exc:
        flash(f"Email was not sent: {exc}", "error")
    return redirect(url_for("scan_detail", scan_id=scan_id))


@app.get("/archive/<archive_key>/<path:filename>")
def archived_file(archive_key: str, filename: str):
    # Both lookup and directory are derived from a DB-backed key, never a client path.
    if not all(c in "0123456789abcdef" for c in archive_key) or len(archive_key) != 64:
        abort(404)
    directory = ARCHIVE / ("pages" if filename.endswith(".png") else "pdf") / archive_key
    if filename.endswith(".pdf"):
        directory = ARCHIVE / "pdf"
    return send_from_directory(directory, filename)


@app.get("/source/<int:scan_id>")
def download_source(scan_id: int):
    scan = scan_totals(scan_id)["scan"]
    if scan["source_type"] == "json":
        return send_from_directory(ARCHIVE / "source_json", f"{scan['archive_key']}.json", as_attachment=True)
    return send_from_directory(ARCHIVE / "pdf", f"{scan['archive_key']}.pdf", as_attachment=True)


@app.get("/scans/<int:scan_id>/archive.json")
def download_json(scan_id: int):
    info = scan_totals(scan_id)["scan"]
    return send_from_directory(ARCHIVE / "json", f"{info['archive_key']}.json", as_attachment=True)


if __name__ == "__main__":
    prepare_directories()
    init_db()
    if "--import-json" in sys.argv:
        index = sys.argv.index("--import-json")
        if len(sys.argv) <= index + 1:
            print("Usage: python app.py --import-json <path-to-extraction.json> --no-server")
            raise SystemExit(2)
        source = Path(sys.argv[index + 1]).expanduser().resolve()
        if not source.is_file():
            print(f"JSON file not found: {source}")
            raise SystemExit(2)
        try:
            with source.open("rb") as handle:
                scan_id = import_json_upload(FileStorage(stream=handle, filename=source.name, content_type="application/json"))
            print(f"Archived JSON as scan #{scan_id}")
        except ValueError as exc:
            print(f"JSON import failed: {exc}")
            raise SystemExit(1)
        if "--no-server" in sys.argv:
            raise SystemExit(0)
    if "--import-input" in sys.argv:
        imported, failures = import_input_folder()
        for scan_id in imported:
            print(f"Archived input PDF as scan #{scan_id}")
        for failure in failures:
            print(f"Skipped: {failure}")
        if "--no-server" in sys.argv:
            raise SystemExit(0 if not failures else 1)
    app.run(host="127.0.0.1", port=5050, debug=os.environ.get("FLASK_DEBUG") == "1")
