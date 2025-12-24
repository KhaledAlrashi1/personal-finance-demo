from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import os
from typing import List, Dict, Any, Tuple

from flask import Flask, render_template, request, redirect, url_for, jsonify, flash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.sql import func
from sqlalchemy import or_
import click
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text

import sqlite3, re, shutil, tempfile
from pathlib import Path

from dotenv import load_dotenv

import hashlib

# Optional: pandas for CSV/Excel import
try:
    import pandas as pd  # type: ignore
except Exception:  # pragma: no cover
    pd = None  # guarded at runtime


# -----------------------------------------------------------------------------
# App factory & configuration
# -----------------------------------------------------------------------------
load_dotenv()  # loads .env if present

APP_DISPLAY_NAME = "Dinar Track"

def create_app():
    app = Flask(__name__)
    app.config["APP_DISPLAY_NAME"] = APP_DISPLAY_NAME

    # SQLite by default; change DATABASE_URL env var if needed
    # app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", "sqlite:///expenses.db")
    uri = os.getenv("DATABASE_URL", "sqlite:///expenses.db")
    if uri.startswith("postgres://"):
        uri = uri.replace("postgres://", "postgresql://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024  # 12 MB uploads

    db.init_app(app)

    # Ensure tables exist
    with app.app_context():
        db.create_all()

    register_routes(app)
    register_cli(app)
    return app


db = SQLAlchemy()


# -----------------------------------------------------------------------------
# Database models
# -----------------------------------------------------------------------------
class Category(db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True, index=True)

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name}

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Category {self.id} {self.name}>"


class Transaction(db.Model):
    __tablename__ = "transactions"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, index=True)
    category = db.Column(db.String(64), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    amount_kd = db.Column(db.Numeric(10, 3), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('date', 'name', 'amount_kd', name='uq_txn_triplet'),
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "date": self.date.isoformat(),
            "category": self.category,
            "name": self.name,
            "amount_kd": float(self.amount_kd),
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Txn {self.id} {self.date} {self.category} {self.amount_kd} KD>"

class IngestedMessage(db.Model):
    __tablename__ = "ingested_messages"
    id = db.Column(db.Integer, primary_key=True)
    sender = db.Column(db.String(64), nullable=False, index=True)
    text_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    raw_text = db.Column(db.Text, nullable=False)
    uts = db.Column(db.Integer, nullable=True)  # unix seconds when message was sent (if available)
    is_expense = db.Column(db.Boolean, default=False)

class Budget(db.Model):
    __tablename__ = "budgets"

    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.String(7), nullable=False, index=True)  # 'YYYY-MM'
    category = db.Column(db.String(64), nullable=False)
    amount_kd = db.Column(db.Numeric(10, 3), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('month', 'category', name='uq_budget_month_category'),
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "month": self.month,
            "category": self.category,
            "amount_kd": float(self.amount_kd),
        }

# --- Remembers repeated descriptions (and a likely category) ---
class DescriptionMemory(db.Model):
    __tablename__ = "description_memory"

    id         = db.Column(db.Integer, primary_key=True)
    canonical  = db.Column(db.String(255), nullable=False)              # original text as you typed it
    norm       = db.Column(db.String(255), nullable=False, unique=True, index=True)  # normalized key
    category   = db.Column(db.String(64))                                # most common / last known category
    count      = db.Column(db.Integer, nullable=False, default=1)
    last_seen  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.canonical, "category": self.category, "count": self.count}
    

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------
ALLOWED_EXTS = {".csv", ".xlsx", ".xls"}


def _ext(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def _norm(s: str) -> str:
    """Normalize header names (case/space/underscore-insensitive)."""
    return " ".join((s or "").strip().lower().replace("_", " ").split())


def _parse_date(s: str | None) -> date:
    if not s:
        return date.today()
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()


def _parse_amount(s: str | None) -> Decimal:
    return Decimal((s or "").replace(",", "").strip() or "0")

def _norm_name(n: str | None) -> str:
    # collapse whitespace; case-insensitive compare
    return " ".join((n or "").split()).lower()

# ---- Description memory helpers ----
_desc_nonword = re.compile(r"[^a-z0-9\u0621-\u064A]+", re.U)  # keep Arabic letters, Latin letters, digits

def _desc_norm(s: str | None) -> str:
    """Lowercase, strip punctuation, remove long numbers, collapse spaces."""
    s = (s or "").lower().strip()
    s = _desc_nonword.sub(" ", s)
    s = re.sub(r"\b(\d{3,})\b", " ", s)    # drop long numeric blobs (store ids, refs)
    s = " ".join(s.split())
    return s[:255]

def learn_description(name: str, category: str | None = None) -> None:
    """Upsert description memory in the current session (no commit here)."""
    nrm = _desc_norm(name)
    if not nrm:
        return
    row = DescriptionMemory.query.filter_by(norm=nrm).first()
    now = datetime.utcnow()
    if row:
        row.count = int(row.count or 0) + 1
        row.last_seen = now
        if category and not row.category:
            row.category = category
    else:
        db.session.add(DescriptionMemory(
            canonical=(name or "").strip()[:255],
            norm=nrm,
            category=(category or None),
            count=1,
            last_seen=now
        ))

def suggest_descriptions(q: str, limit: int = 10) -> List[Dict[str, Any]]:
    qn = _desc_norm(q)
    if not qn:
        return []
    # quick token prefix for the norm, plus substring on canonical
    token = qn.split(" ", 1)[0]
    like_norm = f"%{token}%"
    like_can  = f"%{q}%"
    rows = (DescriptionMemory.query
            .filter(or_(DescriptionMemory.norm.like(like_norm),
                        DescriptionMemory.canonical.ilike(like_can)))
            .order_by(DescriptionMemory.count.desc(), DescriptionMemory.last_seen.desc())
            .limit(limit).all())
    return [r.to_dict() for r in rows]


# --- Mac Messages (iMessage/SMS) ingestion helpers ---

# Default path to the Messages database on macOS
DEFAULT_MESSAGES_DB = str(Path.home() / "Library" / "Messages" / "chat.db")

# Arabic-Indic digits → ASCII
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

def _normalize_digits(s: str) -> str:
    return (s or "").translate(ARABIC_DIGITS)

# Example KFH debit message:
# "دفع نقاط بيع Talabat ... - خصم 3.600 د.ك حسابك xx243 رصيدك 249.849 د.ك"
_amount_re = re.compile(r"خصم\s+([0-9\u0660-\u0669\.,]+)\s*د\.?\s*ك", re.U)
_desc_re = re.compile(
    r"(?:دفع\s+نقاط\s+بيع|شراء|سداد|تحويل(?:\s+\S+)?)\s*(.*?)(?:\s*[-–]\s*|\s+خصم|$)",
    re.U
)

# ---- Expense vs Not-Expense classification ----
# Allowlist (expense)
_ALLOW_PATTERNS = [
    r"دفع\s+نقاط\s+بيع",          # POS payments
    r"\bشراء\b",                   # purchase
    r"\bسداد\b",                   # repayment/payment
    r"\bسحب\s+نقدي\b",             # cash withdrawal
    r"\bإرسال\s+أموال\b",          # send money (treat as expense)
    r"تحويل\s+ومض",            # specific KFH Pay "WAMD" transfer (fee)
    r"You\s+Purchased\s+USD\b",    # English USD purchase
    r"You\s+Purchased\s+(?:KWD|KD)\b",
]

# Blocklist (not expense)
_BLOCK_PATTERNS = [
    r"\bOTP\b",                    # one-time passwords
    r"\bإيداع\b",                  # deposits
    r"\bراتب\b",                  # salary
    r"\bأرباح\b",                  # profits
    r"دفع\s+لبطاقة\s+عملة\s+أجنبية", # fund FX card (treat as not-expense per your examples)
    r"تحويل(?!\s*ومض)",          # plain "transfer" (but NOT 'تحويل ومض')
]

_allow_re = re.compile("|".join(_ALLOW_PATTERNS), re.I | re.U)
_block_re = re.compile("|".join(_BLOCK_PATTERNS), re.I | re.U)

# English USD purchase example:
_usd_purchase_re = re.compile(
    r"You\s+Purchased\s+USD\s+([0-9\.,]+)\b.*?(?:at|@)\s+(.+?)\s+(?:in|on)\b",
    re.I | re.U,
)

# English KWD purchase example
_kwd_purchase_en_re = re.compile(
    r"You\s+Purchased\s+(?:KWD|KD)\s+([0-9\.,]+)\b.*?(?:at|@)\s+(.+?)\s+(?:in|on)\b",
    re.I | re.U,
)

def _usd_to_kwd_rate() -> float:
    # Let you override at runtime; falls back to a safe default.
    # Set env USD_TO_KWD like 0.3065
    try:
        return float(os.getenv("USD_TO_KWD", "0.306"))
    except Exception:
        return 0.306

def classify_kfh_text(text: str) -> Dict[str, Any]:
    """
    Returns:
      {
        'is_expense': bool,
        'reason': str,
        'name': str|None,        # description/merchant
        'amount_kd': str|None,   # '12.345'
        'currency': 'KWD'|'USD'|None
      }
    """
    t = (text or "")
    # 1) hard block
    if _block_re.search(t):
        return {"is_expense": False, "reason": "blocked", "name": None, "amount_kd": None, "currency": None}

    # 2) KWD/KD purchase (English; amount already KWD)
    m_kwd = _kwd_purchase_en_re.search(t)
    if m_kwd:
        kwd_raw = m_kwd.group(1).replace(",", "")
        try:
            kwd = float(kwd_raw)
            merchant = re.sub(r"\s+", " ", m_kwd.group(2)).strip()
            return {
                "is_expense": True,
                "reason": "kwd_purchase_en",
                "name": merchant or "Card purchase",
                "amount_kd": f"{kwd:.3f}",
                "currency": "KWD",
            }
        except Exception:
            pass  # fall through to other parsers

    # 3) USD purchase (English)
    m_usd = _usd_purchase_re.search(t)
    if m_usd:
        usd_raw = m_usd.group(1).replace(",", "")
        try:
            usd = float(usd_raw)
            kwd = usd * _usd_to_kwd_rate()
            merchant = re.sub(r"\s+", " ", m_usd.group(2)).strip()
            return {
                "is_expense": True,
                "reason": "usd_purchase",
                "name": merchant or "USD purchase",
                "amount_kd": f"{kwd:.3f}",
                "currency": "USD",
            }
        except Exception:
            # fall through to Arabic parser if USD parse fails
            pass

    # 4) Arabic KWD expenses
    desc, amt_kd = parse_kfh_sms(t)

    # Fallback name for WAMD transfers (no merchant text present)
    if (not desc) and re.search(r"تحويل\s+ومض", t, re.U):
        desc = "تحويل ومض"

    if amt_kd and (_allow_re.search(t) or desc):
        return {
            "is_expense": True,
            "reason": "kwd_expense",
            "name": desc or "Arabic expense",
            "amount_kd": amt_kd,
            "currency": "KWD",
        }

    # 5) not-expense by default
    return {"is_expense": False, "reason": "no-match", "name": None, "amount_kd": None, "currency": None}


def parse_kfh_sms(text: str) -> tuple[str|None, str|None]:
    """
    Returns (description, amount_kd) when found; otherwise (None, None or amount).
    """
    t = _normalize_digits(text or "").replace("\u200f","").replace("\u200e","")
    # amount
    amt = None
    m = _amount_re.search(t)
    if m:
        raw = m.group(1).replace(",", "")
        try:
            amt = f"{float(raw):.3f}"
        except Exception:
            amt = None
    # description (merchant)
    desc = None
    m2 = _desc_re.search(t)
    if m2:
        # clean backslashes & extra spaces
        desc = re.sub(r"\s+", " ", m2.group(1).replace("\\", " / ")).strip()
    return desc, amt

def _backup_messages_db(src: str) -> str:
    """
    Copy the Messages DB (and -wal/-shm if present) to a temp snapshot
    so we can read it safely even if Messages is open.
    """
    src_path = Path(src)
    if not src_path.exists():
        raise FileNotFoundError(f"Messages DB not found at {src}")
    tmpdir = Path(tempfile.mkdtemp(prefix="msgdb_"))
    dst = tmpdir / "chat.db"
    shutil.copy2(src_path, dst)
    for suffix in ("-wal", "-shm"):
        p = Path(str(src_path) + suffix)
        if p.exists():
            shutil.copy2(p, tmpdir / (dst.name + suffix))
    return str(dst)

def fetch_kfh_rows(
    sender: str = "KFH",
    since: str | None = None,   # "YYYY-MM-DD"
    until: str | None = None,   # "YYYY-MM-DD"
    db_path: str | None = None,
    limit: int | None = None
):
    """
    Yields dicts: {date, category, name, amount_kd, raw}
    - date: YYYY-MM-DD (localtime)
    - category: default 'Uncategorized'
    - name: merchant/description parsed from SMS (you can edit in the modal)
    - amount_kd: string with 3 decimals
    - raw: original SMS text (useful for auditing)
    """
    dbp = db_path or DEFAULT_MESSAGES_DB
    snap = _backup_messages_db(dbp)
    conn = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        params = []
        where = ["message.is_from_me = 0", "message.text IS NOT NULL"]
        # 'handle.id' is the address (for bank short codes, it's often literally 'KFH')
        where.append("LOWER(handle.id) = LOWER(?)")
        params.append(sender)

        # Apple "absolute" time (nanoseconds since 2001-01-01) → Unix seconds:
        # (message.date/1e9) + 978307200
        if since:
            where.append("((message.date/1000000000) + 978307200) >= strftime('%s', ?)")
            params.append(since)
        if until:
            where.append("((message.date/1000000000) + 978307200) <= strftime('%s', ?)")
            params.append(until)

        wh = " AND ".join(where)
        lim = f" LIMIT {int(limit)}" if limit else ""
        sql = f"""
            SELECT (message.date / (CASE WHEN message.date > 100000000000 THEN 1000000000 ELSE 1 END)) + 978307200 AS uts, message.text
            FROM message
            JOIN handle ON message.handle_id = handle.ROWID
            WHERE {wh}
            ORDER BY uts DESC
            {lim}
        """
        cur.execute(sql, params)
        rows = cur.fetchall()
        for uts, text in rows:
            # uts is Unix seconds (float/int)
            d = datetime.fromtimestamp(uts).date()
            desc, amt = parse_kfh_sms(text or "")
            if amt:
                yield {
                    "date": d.isoformat(),
                    "category": "Uncategorized",
                    "name": desc or "KFH transaction",
                    "amount_kd": amt,
                    "raw": text,
                }
    finally:
        conn.close()


# --- shared mapping for uploads ---
REQUIRED_NAMES: Dict[str, List[str]] = {
    "date": ["date"],
    "category": ["category"],
    "description": ["transaction description", "description", "name"],
    "amount": ["amount (kwd)", "amount", "amount kd", "amount_kd"],
}


def _read_tabular_file_to_df(file) -> Tuple[pd.DataFrame, Dict[str, str]]:
    """Read CSV/Excel into a DataFrame and return the detected column mapping."""
    if pd is None:
        raise RuntimeError("File import requires pandas. Install with: pip install pandas openpyxl")
    ext = _ext(file.filename)
    if ext not in ALLOWED_EXTS:
        raise RuntimeError("Unsupported file type. Please upload .csv, .xlsx, or .xls.")

    # Read
    if ext == ".csv":
        df = pd.read_csv(file)
    else:
        file.stream.seek(0)
        df = pd.read_excel(file)  # requires openpyxl

    # Build column map (incoming -> canonical)
    colmap: Dict[str, str] = {}
    for col in df.columns:
        n = _norm(str(col))
        for key, alts in REQUIRED_NAMES.items():
            if n in alts and key not in colmap:
                colmap[key] = col

    missing = [k for k in REQUIRED_NAMES if k not in colmap]
    if missing:
        want = "Date, Category, Transaction Description, Amount (KWD)"
        raise RuntimeError(
            f"Missing required column(s): {', '.join(missing)}. Your header row should include: {want}."
        )

    # Normalize columns to: date, category, name, amount_kd
    df = df.rename(
        columns={
            colmap["date"]: "date",
            colmap["category"]: "category",
            colmap["description"]: "name",
            colmap["amount"]: "amount_kd",
        }
    )
    return df, {
        "date": colmap["date"],
        "category": colmap["category"],
        "name": colmap["description"],
        "amount_kd": colmap["amount"],
    }


def _df_to_preview_rows(df: "pd.DataFrame") -> Tuple[List[Dict[str, Any]], int]:
    """Coerce types; return list of rows ready for client preview (no DB writes)."""
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
    before = len(df)
    df = df.dropna(subset=["date", "category", "name", "amount_kd"])  # type: ignore[arg-type]
    skipped = before - len(df)

    rows: List[Dict[str, Any]] = []
    for _, r in df.iterrows():
        try:
            d: date = r["date"]  # type: ignore[assignment]
            cat = str(r["category"]).strip()
            nm = str(r["name"]).strip()
            amt = _parse_amount(str(r["amount_kd"]))
            rows.append(
                {
                    "date": d.isoformat(),
                    "category": cat,
                    "name": nm,
                    "amount_kd": f"{amt:.3f}",
                }
            )
        except Exception:
            skipped += 1
    return rows, skipped

def _extract_text_from_attributed(abody) -> str:
    """Best-effort plain-text from attributedBody BLOB."""
    if not abody:
        return ""
    try:
        if isinstance(abody, bytes):
            s = abody.decode("utf-8", "ignore")
        else:
            s = str(abody)
        # Strip control chars; grab longest non-tag chunk if XML-ish
        s = re.sub(r"[\x00-\x08\x0B-\x1F\x7F]", " ", s)
        m = re.findall(r">([^<>]{3,})<", s)
        cand = max((c.strip() for c in m), key=len, default="").strip()
        return cand or s.strip()
    except Exception:
        return ""
    

def _msg_hash(text: str) -> str:
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()

# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------
def register_routes(app: Flask) -> None:
    @app.route("/")
    def dashboard():
        # expects templates/dashboard.html
        return render_template("dashboard.html")

    @app.route("/transactions", methods=["GET", "POST"])
    def transactions():
        # Add a transaction
        if request.method == "POST":
            try:
                txn_date = _parse_date(request.form.get("date"))
                category = (request.form.get("category") or "").strip()
                name = (request.form.get("name") or "").strip()
                amount = _parse_amount(request.form.get("amount_kd"))
                force = request.form.get("force") == "1"   # hidden input set by modal confirm

                if not category or not name:
                    raise ValueError("Please provide category and description.")

                # soft duplicate check
                dup_count = (
                    Transaction.query
                    .filter(Transaction.date == txn_date)
                    .filter(func.lower(Transaction.name) == name.lower())
                    .filter(Transaction.amount_kd == amount)
                    .count()
                )
                if dup_count > 0 and not force:
                    # bounce back to form; front-end will show custom confirm modal and resubmit with force=1
                    flash("Potential duplicate found. Please confirm to add anyway.", "danger")
                    raise ValueError("DUPLICATE_GUARD")

                # OPTIONAL: If you *do* want visible disambiguation when forcing duplicates:
                if dup_count > 0 and force:
                    name = f"{name} ({dup_count+1})"  # auto-suffix only on user-confirmed dup

            except ValueError as ve:
                if str(ve) != "DUPLICATE_GUARD":
                    flash(str(ve), "danger")
            except Exception as e:
                flash(f"Invalid input: {e}", "danger")
            else:
                try:
                    db.session.add(Transaction(date=txn_date, category=category, name=name, amount_kd=amount))
                    learn_description(name, category)
                    db.session.commit()
                    flash("Transaction added!", "success")
                    return redirect(url_for("transactions"))

                except IntegrityError as ie:
                    db.session.rollback()
                    # Unique triplet hit — decide based on 'force'
                    if force:
                        # Add a suffix and retry once
                        cnt = (
                            Transaction.query
                            .filter(Transaction.date == txn_date)
                            .filter(func.lower(Transaction.name) == name.lower())
                            .filter(Transaction.amount_kd == amount)
                            .count()
                        )
                        try:
                            final_name = f"{name} ({cnt+1})"
                            db.session.add(Transaction(
                                date=txn_date, category=category,
                                name=final_name, amount_kd=amount
                            ))
                            learn_description(final_name, category)
                            db.session.commit()
                            flash("Transaction added (duplicate acknowledged).", "success")
                            return redirect(url_for("transactions"))
                        except IntegrityError:
                            db.session.rollback()
                            flash("Still looks like a duplicate and couldn’t be saved.", "danger")
                            return redirect(url_for("transactions"))
                    else:
                        # No force → show soft warning; the JS should catch next time
                        flash("Potential duplicate found. Please confirm to add anyway.", "danger")
                        return redirect(url_for("transactions"))

                except Exception as e:
                    db.session.rollback()
                    flash(f"Unexpected error: {e}", "danger")




        # Page data
        items: List[Transaction] = []

        categories: List[Category] = Category.query.order_by(Category.name.asc()).all()
        return render_template("transactions.html", items=items, categories=categories)

    # -------- Delete a transaction --------
    @app.route("/transactions/<int:txn_id>/delete", methods=["POST"])
    def delete_transaction(txn_id: int):
        txn = Transaction.query.get_or_404(txn_id)
        db.session.delete(txn)
        db.session.commit()
        flash("Transaction deleted.", "success")
        return redirect(url_for("transactions"))

    # -------- Update a transaction (JSON or form) --------
    @app.route("/transactions/<int:txn_id>/update", methods=["POST"])
    def update_transaction(txn_id: int):
        txn = Transaction.query.get_or_404(txn_id)

        # accept JSON or form
        payload = request.get_json(silent=True) or request.form
        try:
            d = _parse_date(payload.get("date"))
            cat = (payload.get("category") or "").strip()
            nm  = (payload.get("name") or "").strip()
            amt = _parse_amount(payload.get("amount_kd"))
            if not (d and cat and nm):
                raise ValueError("All fields are required.")

            # apply changes
            txn.date = d
            txn.category = cat
            txn.name = nm
            txn.amount_kd = amt

            learn_description(nm, cat)
            db.session.commit()
            return jsonify({"ok": True, "item": txn.to_dict()})
        except IntegrityError:
            db.session.rollback()
            return jsonify({"ok": False, "error": "This would duplicate an existing transaction."}), 400
        except Exception as e:
            db.session.rollback()
            return jsonify({"ok": False, "error": str(e)}), 400



    # ----------------- Upload (legacy, immediate import) -----------------
    @app.route("/transactions/upload", methods=["POST"])
    def upload_transactions():
        file = request.files.get("file")
        if not file or not file.filename:
            flash("Please choose a CSV or Excel file.", "danger")
            return redirect(url_for("transactions"))

        try:
            df, _ = _read_tabular_file_to_df(file)
            rows, skipped = _df_to_preview_rows(df)
        except Exception as e:  # noqa: BLE001
            flash(str(e), "danger")
            return redirect(url_for("transactions"))

        # Immediate commit (legacy behavior)
        imported = 0
        new_cats = set()
        try:
            txns: List[Transaction] = []
            for r in rows:
                txns.append(
                    Transaction(
                        date=_parse_date(r["date"]),
                        category=r["category"],
                        name=r["name"],
                        amount_kd=_parse_amount(r["amount_kd"]),
                    )
                )
                new_cats.add(r["category"])

            if txns:
                db.session.bulk_save_objects(txns)
                # teach memory (use the original rows list you built)
                for r in rows:
                    learn_description(r["name"], r["category"])
            if new_cats:
                existing = {c.name.lower() for c in Category.query.all()}
                for c in new_cats:
                    if c.lower() not in existing:
                        db.session.add(Category(name=c))
            db.session.commit()
            imported = len(txns)
            flash(f"Imported {imported} transaction(s). Skipped {skipped}.", "success")
        except Exception as e:  # noqa: BLE001
            db.session.rollback()
            flash(f"Import failed: {e}", "danger")

        return redirect(url_for("transactions"))

    # ----------------- New: Preview upload (no DB write) -----------------
    @app.route("/transactions/upload-preview", methods=["POST"])
    def upload_preview():
        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify({"ok": False, "error": "Please choose a CSV or Excel file."}), 400
        try:
            df, original_cols = _read_tabular_file_to_df(file)
            rows, skipped = _df_to_preview_rows(df)
            # Limit very large previews to protect browser; still tell full counts
            preview_cap = 2000
            preview_rows = rows[:preview_cap]
            capped = len(rows) > preview_cap
            return jsonify(
                {
                    "ok": True,
                    "count": len(rows),
                    "skipped": skipped,
                    "capped": capped,
                    "preview_rows": preview_rows,
                    "original_columns": original_cols,  # what we matched
                    "schema": ["date", "category", "name", "amount_kd"],
                    "note": "Edit rows client-side, then POST to /transactions/import-commit.",
                }
            )
        except Exception as e:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(e)}), 400

    # ----------------- New: Commit edited preview -----------------
    @app.route("/transactions/import-commit", methods=["POST"])
    def import_commit():
        payload = request.get_json(silent=True) or {}
        rows = payload.get("rows") or []
        src_msgs = payload.get("source_messages") or []   # optional: [{msg_hash, sender, raw, uts, is_expense}]
        allow_dups = bool(payload.get("allow_duplicates"))  # client may toggle this

        if not isinstance(rows, list) or not rows:
            return jsonify({"ok": False, "error": "No rows provided."}), 400

        txns: List[Transaction] = []
        new_cats = set()
        imported = 0
        skipped = 0
        skipped_duplicate = 0

        # 1) In-batch de-dup (exact triplet)
        seen_keys = set()

        def _triplet_key(d_str: str, nm: str, amt_str: str) -> tuple:
            try:
                amt = _parse_amount(amt_str)
            except Exception:
                amt = Decimal("0")
            return (d_str, nm.strip().lower(), str(amt))

        # 2) Prepare / filter rows
        for r in rows:
            try:
                d_str = (r.get("date") or "").strip()
                nm = (r.get("name") or "").strip()
                cat = (r.get("category") or "").strip() or "Uncategorized"
                amt_str = (r.get("amount_kd") or "").strip()
                if not d_str or not nm or not amt_str:
                    raise ValueError("Missing fields")

                # in-batch de-dup
                key = _triplet_key(d_str, nm, amt_str)
                if key in seen_keys and not allow_dups:
                    skipped_duplicate += 1
                    continue
                seen_keys.add(key)

                d = _parse_date(d_str)
                amt = _parse_amount(amt_str)

                # against-DB de-dup
                exists = (
                    Transaction.query
                    .filter(Transaction.date == d)
                    .filter(func.lower(Transaction.name) == nm.lower())
                    .filter(Transaction.amount_kd == amt)
                    .count()
                ) > 0

                if exists and not allow_dups:
                    skipped_duplicate += 1
                    continue

                # Optional: if we allow duplicates, auto-suffix to help you spot them
                final_name = nm
                if exists and allow_dups:
                    # How many already exist? suffix as (count+1)
                    cnt = (
                        Transaction.query
                        .filter(Transaction.date == d)
                        .filter(func.lower(Transaction.name) == nm.lower())
                        .filter(Transaction.amount_kd == amt)
                        .count()
                    )
                    final_name = f"{nm} ({cnt+1})"

                txns.append(Transaction(date=d, category=cat, name=final_name, amount_kd=amt))
                new_cats.add(cat)
                imported += 1
            except Exception:
                skipped += 1

        # 3) DB write
        try:
            if txns:
                db.session.bulk_save_objects(txns)
                # teach memory for each accepted row
                for t in txns:
                    learn_description(t.name, t.category)

            # Also mark source messages as ingested (if you pass them from the modal)
            for m in src_msgs:
                try:
                    h = m.get("msg_hash")
                    if not h: 
                        continue
                    # upsert-ish: skip if already present
                    if IngestedMessage.query.filter_by(text_hash=h).first():
                        continue
                    db.session.add(IngestedMessage(
                        sender = m.get("sender") or "KFH",
                        text_hash = h,
                        raw_text = m.get("raw") or "",
                        uts = int(m.get("uts") or 0) or None,
                        is_expense = True
                    ))
                except Exception:
                    pass  # don't fail the whole import on a metadata row

            if new_cats:
                existing = {c.name.lower() for c in Category.query.all()}
                for c in new_cats:
                    if c.lower() not in existing:
                        db.session.add(Category(name=c))

            db.session.commit()
            return jsonify({
                "ok": True,
                "imported": imported,
                "skipped": skipped,
                "skipped_duplicate": skipped_duplicate
            })
        except Exception as e:
            db.session.rollback()
            return jsonify({"ok": False, "error": f"Commit failed: {e}"}), 500


    # ----------------- Categories API + delete -----------------
    @app.route("/api/categories", methods=["GET", "POST"])
    def api_categories():
        if request.method == "GET":
            cats = Category.query.order_by(Category.name.asc()).all()
            return jsonify([c.to_dict() for c in cats])

        payload = request.get_json(silent=True) or {}
        name = (payload.get("name") or request.form.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Name is required."}), 400

        existing = Category.query.filter(func.lower(Category.name) == name.lower()).first()
        if existing:
            return jsonify(existing.to_dict()), 200

        cat = Category(name=name)
        db.session.add(cat)
        db.session.commit()
        return jsonify(cat.to_dict()), 201

    @app.route("/categories/<int:cat_id>/delete", methods=["POST"])
    def delete_category(cat_id: int):
        cat = Category.query.get_or_404(cat_id)
        db.session.delete(cat)
        db.session.commit()
        flash("Category deleted.", "success")
        return redirect(url_for("transactions"))

    # ----------------- Charts / API -----------------
    @app.route("/api/spend-by-category")
    def api_spend_by_category():
        rows = (
            db.session.query(Transaction.category, func.sum(Transaction.amount_kd))
            .group_by(Transaction.category)
            .order_by(func.sum(Transaction.amount_kd).desc())
            .all()
        )
        return jsonify({cat: float(total) for cat, total in rows})

    @app.route("/api/spend-by-month")
    def api_spend_by_month():
        ym = func.strftime("%Y-%m", Transaction.date)
        rows = db.session.query(ym.label("ym"), func.sum(Transaction.amount_kd)).group_by("ym").order_by("ym").all()
        return jsonify([{"month": ym_val, "total_kd": float(total)} for ym_val, total in rows])

    # Legacy: keep for dashboard (returns an array)
    @app.route("/api/transactions")
    def api_transactions():
        items = Transaction.query.order_by(Transaction.date.desc(), Transaction.id.desc()).all()
        return jsonify([t.to_dict() for t in items])

    # New: paginated + searchable (used by the Transactions page)
    @app.route("/api/transactions/search")
    def api_transactions_search():
        q = (request.args.get("q") or "").strip()
        cat = (request.args.get("category") or "").strip()
        limit = request.args.get("limit", default=20, type=int)
        offset = request.args.get("offset", default=0, type=int)

        query = Transaction.query
        if q:
            like = f"%{q}%"
            query = query.filter(or_(Transaction.name.ilike(like),
                                    Transaction.category.ilike(like)))
        if cat:
            query = query.filter(Transaction.category == cat)

        query = query.order_by(Transaction.date.desc(), Transaction.id.desc())
        total = query.count()
        items = query.offset(offset).limit(limit).all()

        return jsonify({
            "items": [t.to_dict() for t in items],
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(items) < total)
        })

    @app.route("/api/transactions/by-category")
    def api_transactions_by_category():
        """
        Query params:
        - category (required)
        - month=YYYY-MM (optional)
        - q (optional, search in description/name)
        - offset (default 0), limit (default 20)
        """
        category = (request.args.get("category") or "").strip()
        if not category:
            return jsonify({"error": "category is required"}), 400

        limit = max(1, min(100, request.args.get("limit", default=20, type=int)))
        offset = max(0, request.args.get("offset", default=0, type=int))
        q = (request.args.get("q") or "").strip()
        month = (request.args.get("month") or "").strip()  # YYYY-MM

        query = Transaction.query.filter(Transaction.category == category)

        if month:
            ym = func.strftime("%Y-%m", Transaction.date)
            query = query.filter(ym == month)

        if q:
            like = f"%{q}%"
            query = query.filter(Transaction.name.ilike(like))

        total = query.count()
        items = (
            query.order_by(Transaction.date.desc(), Transaction.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        return jsonify({
            "ok": True,
            "category": category,
            "month": month or None,
            "items": [t.to_dict() for t in items],
            "has_more": (offset + len(items)) < total,
            "total": total
        })

    if os.getenv("ENABLE_MESSAGES_INGEST", "false").lower() == "true":
        @app.route("/messages/preview")
        def messages_preview():
            """
            Preview messages from Mac Messages DB (always include all messages from sender).
            Each row: {date, category:'Uncategorized', name, amount_kd, raw}
            """
            sender = request.args.get("sender", "KFH")
            since = request.args.get("since")
            until = request.args.get("until")
            limit = request.args.get("limit", type=int)
            max_fetch = request.args.get("max_fetch", type=int)
            db_path = request.args.get("db_path")

            try:
                snap = _backup_messages_db(db_path or DEFAULT_MESSAGES_DB)
                conn = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
                try:
                    cur = conn.cursor()

                    # robust timestamp conversion (ns or s since 2001-01-01)
                    ts_expr = "(message.date / (CASE WHEN message.date > 100000000000 THEN 1000000000 ELSE 1 END)) + 978307200"

                    where = [
                        "message.is_from_me = 0",
                        # NOTE: removed: "message.text IS NOT NULL"
                        "LOWER(handle.id) = LOWER(?)"
                    ]
                    params = [sender]

                    if since:
                        where.append(f"{ts_expr} >= strftime('%s', ?)")
                        params.append(since)
                    if until:
                        where.append(f"{ts_expr} <= strftime('%s', ?)")
                        params.append(until)

                    # If user did NOT specify since/until/limit/max_fetch → no LIMIT (fetch all)
                    apply_sql_limit = not (not since and not until and limit is None and max_fetch is None)
                    if apply_sql_limit:
                        scan = max_fetch if max_fetch is not None else max((limit or 200) * 5, 500)
                        lim_sql = f" LIMIT {int(scan)}"
                    else:
                        lim_sql = ""

                    sql = f"""
                        SELECT {ts_expr} AS uts, message.text, message.attributedBody
                        FROM message
                        JOIN handle ON message.handle_id = handle.ROWID
                        WHERE {' AND '.join(where)}
                        ORDER BY uts DESC
                        {lim_sql}
                    """
                    cur.execute(sql, params)

                    scanned = 0
                    out = []
                    for uts, text, abody in cur.fetchall():   # ← unpack 3 columns
                        scanned += 1

                        # If 'text' is NULL (iMessage rich text), extract plain text from attributedBody
                        if not text:
                            text = _extract_text_from_attributed(abody)
                        text = (text or "").strip()
                        if not text:
                            continue  # nothing to classify

                        # Dedup by hash
                        h = _msg_hash(text)
                        if IngestedMessage.query.filter_by(text_hash=h).first():
                            continue

                        cls = classify_kfh_text(text)
                        if not cls["is_expense"]:
                            continue

                        d_iso = datetime.fromtimestamp(uts).date().isoformat()
                        out.append({
                            "date": d_iso,
                            "category": "Uncategorized",
                            "name": cls["name"] or (text[:80].replace("\n", " ").strip() or "KFH message"),
                            "amount_kd": cls["amount_kd"] or "",
                            "raw": text,
                            "msg_hash": h,
                            "sender": sender,
                            "uts": int(uts),
                        })


                    if limit and limit > 0:
                        out = out[:limit]

                    return jsonify({
                        "ok": True,
                        "count": len(out),
                        "rows": out,
                        "scanned": scanned
                    })
                finally:
                    conn.close()
            except Exception as e:
                return jsonify({"ok": False, "error": str(e)}), 400


    @app.route("/api/transactions/dup-check")
    def api_txn_dup_check():
        d = request.args.get("date", type=str)
        n = (request.args.get("name") or "").strip()
        a = request.args.get("amount_kd", type=str)

        if not d or not n or not a:
            return jsonify({"ok": False, "error": "date, name, amount_kd are required"}), 400

        try:
            amt = _parse_amount(a)
            count = (
                Transaction.query
                .filter(Transaction.date == _parse_date(d))
                .filter(func.lower(Transaction.name) == n.lower())
                .filter(Transaction.amount_kd == amt)
                .count()
            )
            return jsonify({"ok": True, "count": count})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        
    @app.route("/expenses")
    def expenses():
        categories = Category.query.order_by(Category.name.asc()).all()
        return render_template("expenses.html", categories=categories)

    @app.route("/income")
    def income():
        return render_template("income.html")

    @app.route("/budget")
    def budget():
        return render_template("budget.html")

    @app.route("/api/transactions/create", methods=["POST"])
    def api_transactions_create():
        payload = request.get_json(silent=True) or request.form
        try:
            txn_date = _parse_date(payload.get("date"))
            category = (payload.get("category") or "").strip()
            name = (payload.get("name") or "").strip()
            amount = _parse_amount(payload.get("amount_kd"))
            force = (str(payload.get("force") or "0") == "1")

            if not category or not name:
                return jsonify({"ok": False, "error": "Please provide category and description."}), 400

            dup_count = (
                Transaction.query
                .filter(Transaction.date == txn_date)
                .filter(func.lower(Transaction.name) == name.lower())
                .filter(Transaction.amount_kd == amount)
                .count()
            )
            if dup_count > 0 and not force:
                return jsonify({"ok": False, "duplicate": True, "error": "Potential duplicate."}), 409
            if dup_count > 0 and force:
                name = f"{name} ({dup_count+1})"

            existing = Category.query.filter(func.lower(Category.name) == category.lower()).first()
            if not existing:
                db.session.add(Category(name=category))
                db.session.flush()

            txn = Transaction(date=txn_date, category=category, name=name, amount_kd=amount)
            db.session.add(txn)
            learn_description(name, category)
            db.session.commit()
            return jsonify({"ok": True, "item": txn.to_dict()})
        except Exception as e:
            db.session.rollback()
            return jsonify({"ok": False, "error": str(e)}), 400

    @app.route("/api/budgets", methods=["GET", "POST"])
    def api_budgets():
        # GET /api/budgets?month=YYYY-MM  -> {ok, month, items:[{id,month,category,amount_kd}]}
        if request.method == "GET":
            month = (request.args.get("month") or "").strip()
            if not month:
                return jsonify({"ok": False, "error": "month is required (YYYY-MM)"}), 400
            rows = (
                Budget.query
                .filter(Budget.month == month)
                .order_by(Budget.category.asc())
                .all()
            )
            return jsonify({"ok": True, "month": month, "items": [b.to_dict() for b in rows]})

        # POST /api/budgets  {month, items:[{category, amount_kd}]}
        payload = request.get_json(silent=True) or {}
        month = (payload.get("month") or "").strip()
        items = payload.get("items") or []
        if not month or not isinstance(items, list):
            return jsonify({"ok": False, "error": "month and items[] are required"}), 400

        try:
            # Replace semantics for that month (mirrors your previous localStorage behavior)
            Budget.query.filter(Budget.month == month).delete(synchronize_session=False)

            to_add: list[Budget] = []
            for it in items:
                cat = (it.get("category") or "").strip()
                if not cat:
                    continue
                amt = _parse_amount(str(it.get("amount_kd")))
                to_add.append(Budget(month=month, category=cat, amount_kd=amt))

            if to_add:
                db.session.bulk_save_objects(to_add)
            db.session.commit()

            # Return fresh rows (with ids)
            rows = (
                Budget.query
                .filter(Budget.month == month)
                .order_by(Budget.category.asc())
                .all()
            )
            return jsonify({"ok": True, "month": month, "items": [b.to_dict() for b in rows]})
        except Exception as e:
            db.session.rollback()
            return jsonify({"ok": False, "error": str(e)}), 500
        
    @app.route("/api/descriptions")
    def api_descriptions():
        q = (request.args.get("q") or "").strip()
        limit = request.args.get("limit", default=10, type=int)
        items = suggest_descriptions(q, limit=limit) if q else []
        return jsonify({"ok": True, "items": items})
        


# -----------------------------------------------------------------------------
# CLI helpers (init DB, seed sample data)
# -----------------------------------------------------------------------------
def register_cli(app: Flask) -> None:
    @app.cli.command("init-db")
    def init_db_cmd():
        db.create_all()
        print("✅ Database initialized.")

    @app.cli.command("seed")
    def seed_cmd():
        defaults = ["Food", "Transport", "Rent", "Utilities", "Fun", "Misc", "Coffee", "Car Expenses"]
        for nm in defaults:
            if not Category.query.filter(func.lower(Category.name) == nm.lower()).first():
                db.session.add(Category(name=nm))
        db.session.commit()

        sample = [
            ("2025-06-01", "Food", "Shawarma lunch", "2.750"),
            ("2025-06-02", "Transport", "Taxi", "4.000"),
            ("2025-06-03", "Rent", "June rent", "300.000"),
            ("2025-06-05", "Utilities", "Electricity bill", "18.200"),
            ("2025-06-07", "Fun", "Cinema", "3.500"),
            ("2025-07-01", "Food", "Groceries", "12.350"),
            ("2025-07-02", "Transport", "Bus card", "5.000"),
            ("2025-07-03", "Rent", "July rent", "300.000"),
            ("2025-07-10", "Misc", "Gift", "9.900"),
            ("2025-08-01", "Food", "Breakfast", "1.800"),
            ("2025-08-03", "Utilities", "Water bill", "6.750"),
            ("2025-08-03", "Fun", "Bowling", "7.000"),
            ("2025-08-03", "Transport", "Fuel", "8.250"),
            ("2025-09-01", "Rent", "September rent", "300.000"),
            ("2025-09-05", "Food", "Dinner", "6.200"),
            ("2025-09-18", "Coffee", "Americano", "1.000"),
            ("2025-09-18", "Car Expenses", "Car gas", "5.350"),
        ]
        for d, cat, name, amt in sample:
            db.session.add(
                Transaction(
                    date=datetime.strptime(d, "%Y-%m-%d").date(),
                    category=cat,
                    name=name,
                    amount_kd=Decimal(amt),
                )
            )
        db.session.commit()
        print("✅ Seed data inserted.")

    @app.cli.command("add-unique-triplet")
    def add_unique_triplet_cmd():
        # Works for SQLite; harmless if already present
        db.session.execute(
            db.text("CREATE UNIQUE INDEX IF NOT EXISTS uq_txn_triplet ON transactions (date, name, amount_kd)")
        )
        db.session.commit()
        print("✅ Unique index uq_txn_triplet ensured.")

    @app.cli.command("find-duplicates")
    def find_duplicates():
        """Print groups that collide on (date, name, amount_kd)."""
        dups = (
            db.session.query(
                Transaction.date,
                Transaction.name,
                Transaction.amount_kd,
                func.count(Transaction.id).label("c"),
            )
            .group_by(Transaction.date, Transaction.name, Transaction.amount_kd)
            .having(func.count(Transaction.id) > 1)
            .order_by(func.count(Transaction.id).desc())
            .all()
        )
        if not dups:
            print("✅ No duplicates found.")
            return
        print("⚠️  Duplicate groups:")
        for d, n, a, c in dups:
            print(f"- {d.isoformat()} | {n!r} | {a}  -> count={c}")
        print("\nTip: run `flask dedupe-transactions` to clean them.")

    @app.cli.command("dedupe-transactions")
    @click.option("--keep", type=click.Choice(["oldest", "newest"]), default="oldest", help="Which row to keep per duplicate group")
    def dedupe_transactions(keep):
        """
        Delete duplicates for (date, name, amount_kd), keeping one per group.
        Default keeps the oldest (smallest id). Use --keep newest to keep the most recent.
        """
        # Find groups with count > 1
        groups = (
            db.session.query(
                Transaction.date,
                Transaction.name,
                Transaction.amount_kd,
                func.count(Transaction.id).label("c"),
            )
            .group_by(Transaction.date, Transaction.name, Transaction.amount_kd)
            .having(func.count(Transaction.id) > 1)
            .all()
        )
        if not groups:
            print("✅ No duplicates to remove.")
            return

        total_deleted = 0
        for d, n, a, _ in groups:
            order = Transaction.id.asc() if keep == "oldest" else Transaction.id.desc()
            rows = (
                Transaction.query
                .filter_by(date=d, name=n, amount_kd=a)
                .order_by(order)
                .all()
            )
            if len(rows) <= 1:
                continue
            keep_id = rows[0].id
            ids_to_delete = [r.id for r in rows[1:]]
            if ids_to_delete:
                Transaction.query.filter(Transaction.id.in_(ids_to_delete)).delete(synchronize_session=False)
                total_deleted += len(ids_to_delete)

        db.session.commit()
        print(f"🧹 Deleted {total_deleted} duplicate row(s).")

    @app.cli.command("drop-unique-triplet")
    def drop_unique_triplet():
        """Drop the unique index if it exists and create a non-unique index for speed."""
        try:
            db.session.execute(text("DROP INDEX IF EXISTS uq_txn_triplet"))
            # Create a non-unique composite index (safe if it already exists)
            db.session.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_txn_date_amt_name ON transactions (date, amount_kd, name)"
            ))
            db.session.commit()
            print("✅ Dropped unique index (if present) and ensured non-unique index exists.")
        except Exception as e:
            db.session.rollback()
            print("❌ Failed:", e)

    @app.cli.command("seed-desc-memory")
    def seed_desc_memory():
        """Backfill description suggestions from existing transactions."""
        added = 0
        for t in Transaction.query.yield_per(1000):
            learn_description(t.name, t.category)
            added += 1
            if added % 1000 == 0:
                db.session.flush()
        db.session.commit()
        print(f"✅ Learned from {added} transactions.")

# -----------------------------------------------------------------------------
# Entrypoint
# -----------------------------------------------------------------------------
app = create_app()

if __name__ == "__main__":
    # For dev; production should use a WSGI server
    app.run(debug=True, host="127.0.0.1", port=5001)  # nosec B104