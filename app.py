"""instantPay - a SIMULATION banking app. All money is virtual. No real funds are ever moved."""
import base64
import calendar
import csv
import io
import math
import os
import random
import re
import secrets
import sqlite3
import time
import json
import logging
import urllib.request
import urllib.error
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_CEILING
from functools import wraps

from urllib.parse import unquote

from markupsafe import Markup
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from data import (ACCOUNT_TYPES, CATEGORIES, COUNTRIES, COUNTRY_TZ, CURRENCIES,
                  FEES, STATUSES)

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("INSTANTPAY_DB", os.path.join(BASE, "instantpay.db"))
UNAVAILABLE_MSG = "Service unavailable for this financial institution"
REJECTED_MSG = "Sorry, you currently cannot have an account with us. Thanks for trying instantPay."
SUSPENDED_MSG = "Your account has been suspended. Please contact instantPay support."

# Static files live in public/ so Vercel serves them from its CDN (Flask serves them locally).
app = Flask(__name__, static_folder="public/static", static_url_path="/static")


DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
IS_PG = bool(DATABASE_URL)
ON_VERCEL = bool(os.environ.get("VERCEL"))


def _secret():
    env = os.environ.get("SECRET_KEY") or os.environ.get("INSTANTPAY_SECRET")
    if env:
        return env
    if IS_PG or ON_VERCEL:
        raise RuntimeError("SECRET_KEY environment variable is required in production")
    path = os.path.join(BASE, ".secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    return open(path).read().strip()


app.secret_key = _secret()
logger = logging.getLogger(__name__)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=ON_VERCEL,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30), MAX_CONTENT_LENGTH=11_000_000)

# --------------------------------------------------------------------------- db
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  role TEXT NOT NULL DEFAULT 'user',
  surname TEXT NOT NULL, first_name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE,
  country TEXT, dial TEXT, phone TEXT,
  account_type TEXT, currency TEXT NOT NULL,
  account_number TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL, pin_hash TEXT,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending|active|restricted|suspended|rejected|deleted
  status_note TEXT,
  kyc_status TEXT NOT NULL DEFAULT 'none',   -- none|pending|verified|declined
  kyc_lobby_enabled INTEGER NOT NULL DEFAULT 1,
  balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0),  -- minor units (cents)
  created_at TEXT NOT NULL, decided_at TEXT, last_login TEXT
);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ref TEXT NOT NULL, user_id INTEGER NOT NULL,
  category TEXT NOT NULL, direction TEXT NOT NULL,  -- in|out
  amount INTEGER NOT NULL, fee INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL,
  status TEXT NOT NULL,                              -- Successful|Pending|Failed
  cp_name TEXT, cp_account TEXT, cp_bank TEXT, note TEXT,
  created_at TEXT NOT NULL,
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS tx_user ON transactions(user_id, created_at);
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, title TEXT NOT NULL, body TEXT,
  is_read INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS notif_user ON notifications(user_id, id);
CREATE TABLE IF NOT EXISTS kyc_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, ref TEXT NOT NULL, doc_type TEXT NOT NULL, note TEXT,
  front_path TEXT, back_path TEXT,
  status TEXT NOT NULL DEFAULT 'pending',            -- pending|approved|declined
  review_note TEXT, created_at TEXT NOT NULL, decided_at TEXT,
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS kyc_access_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id INTEGER NOT NULL, kyc_request_id INTEGER NOT NULL,
  action TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_recipients(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, kind TEXT NOT NULL,      -- internal|bank
  name TEXT NOT NULL, account_number TEXT NOT NULL, bank_name TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(user_id, kind, account_number, bank_name),
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS site_assets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE, content_type TEXT NOT NULL, data_b64 TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS banks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS banks_name_lower ON banks(lower(name));
CREATE TABLE IF NOT EXISTS bank_accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bank_name TEXT NOT NULL, account_number TEXT NOT NULL, account_name TEXT NOT NULL,
  currency TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
  UNIQUE(bank_name, account_number)
);
CREATE TABLE IF NOT EXISTS attempts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, k TEXT NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_k ON attempts(k, ts);
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT, action TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
);
"""


def to_pg(sql):
    """Translate the app's SQL (written with ? placeholders) for Postgres."""
    sql = sql.replace("?", "%s").replace(" LIKE ", " ILIKE ")
    return "BEGIN" if sql.strip() == "BEGIN IMMEDIATE" else sql


def to_sqlite(sql):
    return sql.replace(" FOR UPDATE", "")


class Result:
    """Cursor-like wrapper so the rest of the app is database-agnostic."""
    def __init__(self, cur, lastrowid=None):
        self._cur, self.lastrowid = cur, lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class DB:
    def __init__(self):
        if IS_PG:
            import psycopg
            from psycopg.rows import dict_row
            # autocommit + explicit BEGIN/COMMIT in the app; prepare_threshold=None is
            # required for Supabase's transaction pooler (port 6543).
            self.conn = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row,
                                        prepare_threshold=None, connect_timeout=10, sslmode="require")
        else:
            self.conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=15)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")

    def execute(self, sql, params=()):
        if not IS_PG:
            return self.conn.execute(to_sqlite(sql), params)
        sql = to_pg(sql)
        is_insert = sql.lstrip().upper().startswith("INSERT") and "RETURNING" not in sql.upper()
        if is_insert:
            sql += " RETURNING id"
        cur = self.conn.execute(sql, params)
        if is_insert:
            row = cur.fetchone()
            return Result(cur, row["id"] if row else None)
        return Result(cur)

    def close(self):
        self.conn.close()


def get_db():
    if "db" not in g:
        g.db = DB()
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def log(action, detail="", actor=None):
    if actor is None:
        u = getattr(g, "user", None)
        actor = f"{u['first_name']} {u['surname']}" if u else "system"
    get_db().execute("INSERT INTO activity(actor,action,detail,created_at) VALUES(?,?,?,?)",
                     (actor, action, detail, now()))


def new_account_number(db):
    while True:
        n = str(random.randint(10**9, 10**10 - 1))
        if not db.execute("SELECT 1 FROM users WHERE account_number=?", (n,)).fetchone() and \
           not db.execute("SELECT 1 FROM bank_accounts WHERE account_number=?", (n,)).fetchone():
            return n


def new_ref():
    return "IP" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(12))


def notify(db, user_id, title, body=""):
    """Add an in-app notification for a customer."""
    db.execute("INSERT INTO notifications(user_id,title,body,created_at) VALUES(?,?,?,?)",
               (user_id, title[:120], body[:500], now()))


IMG_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"),
             (b"GIF89a", "image/gif"), (b"\x00\x00\x01\x00", "image/x-icon"))


def sniff_image(b):
    """Identify an uploaded image by its first bytes (never trust the filename). SVG is refused on purpose."""
    for magic, ct in IMG_MAGIC:
        if b.startswith(magic):
            return ct
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


KYC_BUCKET = "kyc-documents"
KYC_MAX_FILE = 5 * 1024 * 1024
KYC_ALLOWED = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
    "application/pdf": (b"%PDF-",),
}


def kyc_storage_request(method, endpoint, payload=None, content_type=None):
    """Server-side Supabase Storage request. Service key never reaches the browser."""
    base = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not base or not key:
        raise RuntimeError("KYC storage is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.")
    data = payload
    headers = {"apikey": key, "Authorization": "Bearer " + key}
    if content_type:
        headers["Content-Type"] = content_type
    elif isinstance(payload, (dict, list)):
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + "/storage/v1/" + endpoint.lstrip("/"), data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as res:
            raw = res.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as e:
        # Log only the HTTP status and operation category; never response bodies, keys or paths.
        logger.error("KYC storage request failed: HTTP %s (%s)", e.code, method)
        raise RuntimeError(f"Supabase Storage returned HTTP {e.code}.") from None
    except (urllib.error.URLError, TimeoutError) as e:
        logger.error("KYC storage connection failed (%s)", type(e).__name__)
        raise RuntimeError("Supabase Storage connection failed.") from None


def validate_kyc_upload(file_storage, label):
    if not file_storage or not file_storage.filename:
        raise ValueError(f"Upload the {label} of your document.")
    data = file_storage.read(KYC_MAX_FILE + 1)
    file_storage.stream.seek(0)
    if not data or len(data) > KYC_MAX_FILE:
        raise ValueError(f"The {label} file must be between 1 byte and 5 MB.")
    claimed = (file_storage.mimetype or "").lower()
    if claimed not in KYC_ALLOWED:
        raise ValueError(f"The {label} must be a JPEG, PNG, WebP or PDF.")
    if claimed == "image/webp":
        valid = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    else:
        valid = data.startswith(KYC_ALLOWED[claimed])
    if not valid:
        raise ValueError(f"The {label} file content does not match its file type.")
    return data, claimed


def upload_kyc_file(path, data, content_type):
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))
    kyc_storage_request("POST", f"object/{KYC_BUCKET}/{encoded}", data,
                        content_type=content_type)


def delete_kyc_files(paths):
    paths = [x for x in paths if x]
    if not paths:
        return
    kyc_storage_request("DELETE", f"object/{KYC_BUCKET}", {"prefixes": paths})


def signed_kyc_url(path):
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))
    result = kyc_storage_request("POST", f"object/sign/{KYC_BUCKET}/{encoded}", {"expiresIn": 60})
    signed = result.get("signedURL") or result.get("signedUrl")
    if not signed:
        raise RuntimeError("Supabase did not return a signed document URL.")
    base = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    if signed.startswith("http://") or signed.startswith("https://"):
        return signed
    # Supabase Storage returns a path relative to /storage/v1, e.g.
    # /object/sign/<bucket>/<path>?token=... . The API prefix is required
    # when redirecting the browser to the signed document.
    if signed.startswith("/storage/v1/"):
        return base + signed
    return base + "/storage/v1" + (signed if signed.startswith("/") else "/" + signed)


def seed_owner(db):
    """Create the single owner account from the OWNER_EMAIL / OWNER_PASSWORD environment variables
    (set them in Vercel). Runs only while no owner exists. Locally, with no variables set, a random
    password is generated and written to owner_credentials.txt."""
    if db.execute("SELECT 1 FROM users WHERE role='owner'").fetchone():
        return
    email = (os.environ.get("OWNER_EMAIL") or os.environ.get("INSTANTPAY_OWNER_EMAIL") or "owner@instantpay.local").strip().lower()
    pw = os.environ.get("OWNER_PASSWORD") or os.environ.get("INSTANTPAY_OWNER_PASSWORD")
    local_generated = False
    if not pw:
        if IS_PG or ON_VERCEL:
            print("[instantpay] No owner exists. Set OWNER_EMAIL and OWNER_PASSWORD in the environment variables.")
            return
        pw, local_generated = secrets.token_urlsafe(10), True
    first = random.choice(["Adrian", "Selene", "Marcus", "Ingrid", "Tobias", "Amara", "Dario", "Lucia"])
    last = random.choice(["Holloway", "Okonkwo", "Verhoeven", "Castellan", "Brandt", "Mbeki", "Larsen", "Ferrer"])
    acct = new_account_number(db)
    db.execute("""INSERT INTO users(role,surname,first_name,email,currency,account_number,password_hash,
                  status,created_at) VALUES('owner',?,?,?,?,?,?, 'active',?)""",
               (last, first, email, "USD", acct, generate_password_hash(pw), now()))
    if local_generated:
        path = os.path.join(BASE, "owner_credentials.txt")
        with open(path, "w") as f:
            f.write(f"Owner login\nEmail: {email}\nPassword: {pw}\nAccount: {acct}  Name: {first} {last}\n")
        os.chmod(path, 0o600)
        print("[instantpay] Owner created. Credentials saved to owner_credentials.txt")
    else:
        print(f"[instantpay] Owner account created for {email}")


def init_db():
    if not IS_PG:  # on Supabase the schema comes from supabase/migrations/*.sql
        with sqlite3.connect(DB_PATH) as c:
            c.executescript(SCHEMA)
            user_cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
            if "kyc_lobby_enabled" not in user_cols:
                c.execute("ALTER TABLE users ADD COLUMN kyc_lobby_enabled INTEGER NOT NULL DEFAULT 1")
            kyc_cols = {r[1] for r in c.execute("PRAGMA table_info(kyc_requests)").fetchall()}
            if "front_path" not in kyc_cols:
                c.execute("ALTER TABLE kyc_requests ADD COLUMN front_path TEXT")
            if "back_path" not in kyc_cols:
                c.execute("ALTER TABLE kyc_requests ADD COLUMN back_path TEXT")
    db = DB()
    try:
        if not IS_PG:  # local only; on Supabase the migration does this
            db.execute("INSERT INTO banks(name,active,created_at) SELECT DISTINCT bank_name,1,? FROM bank_accounts "
                       "WHERE lower(bank_name) NOT IN (SELECT lower(name) FROM banks)", (now(),))
        seed_owner(db)
    finally:
        db.close()


# ------------------------------------------------------------------ money utils
def D(x):
    return Decimal(str(x))


def parse_amount(s):
    try:
        v = D(str(s).replace(",", "").strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None
    if v <= 0 or v > Decimal("1000000000"):
        return None
    return int(v * 100)


def convert(minor, frm, to):
    if frm == to:
        return minor
    rf, rt = D(CURRENCIES[frm][2]), D(CURRENCIES[to][2])
    return int((D(minor) * rt / rf).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calc_fee(minor, cur, kind):
    cfg = FEES[kind]
    rate = D(CURRENCIES[cur][2])
    usd = D(minor) / 100 / rate
    fee_usd = min(max(usd * D(cfg["pct"]), D(cfg["min_usd"])), D(cfg["max_usd"]))
    return int((fee_usd * rate * 100).quantize(Decimal("1"), rounding=ROUND_CEILING))


def money(minor, cur):
    sym = CURRENCIES.get(cur, ("", cur, 1))[1]
    return f"{sym}{minor / 100:,.2f}"


UTC = timezone.utc
TS_FMT = "%Y-%m-%dT%H:%M:%S"


def valid_tz(name):
    if not name or len(name) > 64 or not re.fullmatch(r"[A-Za-z0-9_+\-/]+", name):
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def pick_tz():
    """Time zone to show times in: where the person is accessing from (browser cookie `ip_tz`),
    else the time zone of the country chosen at signup, else UTC."""
    name = unquote(request.cookies.get("ip_tz", ""))
    tz = valid_tz(name)
    if tz:
        return name, tz
    if g.get("user"):
        name = COUNTRY_TZ.get(g.user["country"] or "", "")
        tz = valid_tz(name)
        if tz:
            return name, tz
    return "UTC", UTC


def current_tz():
    try:
        return g.tz
    except (AttributeError, RuntimeError):
        return UTC


def local_dt(s):
    return datetime.strptime(s, TS_FMT).replace(tzinfo=UTC).astimezone(current_tz())


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


@app.template_filter("money")
def _money(minor, cur):
    return money(minor, cur)


def plain_dt(s):
    if not s:
        return "—"
    d = local_dt(s)
    return f"{d.strftime('%b')} {ordinal(d.day)}, {d.strftime('%H:%M:%S')}"


def plain_dfull(s):
    return local_dt(s).strftime("%d %b %Y, %H:%M:%S") if s else "—"


@app.template_filter("dt")
def _dt(s):
    return Markup(f'<time class="lt">{plain_dt(s)}</time>')


@app.template_filter("dfull")
def _dfull(s):
    return Markup(f'<time class="lt">{plain_dfull(s)}</time>')


if IS_PG:
    import psycopg.errors
    INTEGRITY_ERRORS = (psycopg.errors.UniqueViolation,)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)


def full_name(u):
    return f"{u['first_name']} {u['surname']}".strip()


app.jinja_env.globals.update(full_name=full_name, money=money, CURRENCIES=CURRENCIES)

# ------------------------------------------------------------------ security
def client_ip():
    xff = request.headers.get("x-forwarded-for", "")
    return xff.split(",")[0].strip() or request.remote_addr or "?"


def throttled(key, limit=5, window=300):
    """Rate limit state lives in the database (serverless instances share nothing in memory)."""
    r = get_db().execute("SELECT COUNT(*) c FROM attempts WHERE k=? AND ts>?", (key, time.time() - window)).fetchone()
    return r["c"] >= limit


def hit(key):
    db = get_db()
    db.execute("INSERT INTO attempts(k,ts) VALUES(?,?)", (key, time.time()))
    if random.random() < 0.02:
        db.execute("DELETE FROM attempts WHERE ts<?", (time.time() - 3600,))


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def guard():
    if request.endpoint in ("static", "brand", "healthz", "favicon"):
        return
    if request.method == "POST":
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF")
        if not tok or not secrets.compare_digest(tok, session.get("_csrf", "")):
            abort(400, "Invalid form token. Reload the page and try again.")
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = get_db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if g.user and g.user["status"] in ("suspended", "deleted", "rejected"):
            msg = {"suspended": SUSPENDED_MSG, "rejected": REJECTED_MSG}.get(g.user["status"], "Please sign in again.")
            session.clear()
            flash(msg, "error")
            g.user = None
            return redirect(url_for("login"))
        if not g.user:
            session.clear()
    g.tz_name, g.tz = pick_tz()
    ep = request.endpoint or ""
    if g.user and g.user["role"] != "owner" and g.user["status"] == "pending" and \
            ep not in ("status", "logout", "static", "set_theme"):
        return redirect(url_for("status"))


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not g.user:
            return redirect(url_for("login"))
        if g.user["role"] == "owner":
            return redirect(url_for("owner_home"))
        return f(*a, **k)
    return w


def owner_required(f):
    @wraps(f)
    def w(*a, **k):
        if not g.user or g.user["role"] != "owner":
            return redirect(url_for("login"))
        return f(*a, **k)
    return w


def can_send(u):
    return u["status"] == "active"


def owner_row():
    return get_db().execute("SELECT * FROM users WHERE role='owner'").fetchone()


# --------------------------------------------------------------- public pages
@app.route("/")
def index():
    if g.user:
        return redirect(url_for("owner_home" if g.user["role"] == "owner" else "home"))
    return render_template("landing.html")  # first visit / not signed in


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        if g.user:
            return redirect(url_for("index"))
        return render_template("signup.html", countries=COUNTRIES, account_types=ACCOUNT_TYPES)
    f = request.get_json(silent=True) or {}
    get = lambda k: str(f.get(k, "")).strip()

    def err(msg, step, field=None):
        return jsonify(ok=False, error=msg, step=step, field=field), 400

    surname, first, email = get("surname"), get("first_name"), get("email").lower()
    country, phone = get("country"), re.sub(r"\D", "", get("phone"))
    if not surname or not first:
        return err("Enter your surname and first name.", 1)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return err("Enter a valid email address.", 1, "email")
    c = next((x for x in COUNTRIES if x["name"] == country), None)
    if not c:
        return err("Choose your country of residence.", 1, "country")
    if not 6 <= len(phone) <= 14:
        return err("Enter a valid phone number.", 1, "phone")
    if get("account_type") not in ACCOUNT_TYPES:
        return err("Choose an account type.", 2)
    cur = get("currency")
    if cur not in CURRENCIES:
        return err("Choose a primary currency.", 2)
    pw, pw2, pin = str(f.get("password", "")), str(f.get("confirm", "")), get("pin")
    if len(pw) < 8 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return err("Password must be at least 8 characters with letters and numbers.", 3)
    if pw != pw2:
        return err("Passwords do not match.", 3)
    if not re.fullmatch(r"\d{4}", pin):
        return err("Transaction PIN must be exactly 4 digits.", 3)
    if not f.get("terms"):
        return err("Please accept the Terms of Service and Privacy Policy.", 3)
    db = get_db()
    if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        return err("An account with this email already exists.", 1, "email")
    acct = new_account_number(db)
    try:
        cur_row = db.execute(
            """INSERT INTO users(surname,first_name,email,country,dial,phone,account_type,currency,account_number,
               password_hash,pin_hash,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?, 'pending', ?)""",
            (surname.title(), first.title(), email, country, c["dial"], phone, get("account_type"), cur, acct,
             generate_password_hash(pw), generate_password_hash(pin), now()))
    except INTEGRITY_ERRORS:
        return err("An account with this email already exists.", 1, "email")
    session.clear()
    session["uid"] = cur_row.lastrowid
    session.permanent = True
    g.user = db.execute("SELECT * FROM users WHERE id=?", (cur_row.lastrowid,)).fetchone()
    log("Signup", f"{email} ({country}, {cur}) awaiting verification")
    return jsonify(ok=True, next=url_for("status"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        key = f"login:{client_ip()}:{email}"
        if throttled(key):
            flash("Too many attempts. Try again in a few minutes.", "error")
            return redirect(url_for("login"))
        u = get_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if not u or u["status"] == "deleted" or not check_password_hash(u["password_hash"], request.form.get("password", "")):
            hit(key)
            flash("Invalid email or password.", "error")
            return redirect(url_for("login"))
        if u["status"] == "rejected":
            flash(REJECTED_MSG, "error")
            return redirect(url_for("login"))
        if u["status"] == "suspended":
            flash(SUSPENDED_MSG, "error")
            return redirect(url_for("login"))
        session.clear()
        session["uid"] = u["id"]
        session.permanent = bool(request.form.get("remember"))  # "Keep me signed in" = 30 days, else until the browser closes
        get_db().execute("UPDATE users SET last_login=? WHERE id=?", (now(), u["id"]))
        g.user = u
        log("Login", u["email"])
        return redirect(url_for("index"))
    if g.user:
        return redirect(url_for("index"))
    return render_template("login.html")


# ------------------------------------------------------------------ forgotten password
# The code email is sent by SUPABASE (its Auth email sender). We ask Supabase to email a 6-digit code to the
# address, then check the code with Supabase. Nothing about the account itself lives in Supabase Auth.
# Needs SUPABASE_URL and SUPABASE_ANON_KEY. Without them, local (SQLite) runs print the code in the console instead.
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL") or
                os.environ.get("VITE_SUPABASE_URL") or "").rstrip("/")
SUPABASE_KEY = (os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("NEXT_PUBLIC_SUPABASE_ANON_KEY") or
                os.environ.get("VITE_SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_PUBLISHABLE_KEY") or "")


def supabase_call(path, payload):
    """POST to Supabase Auth. Returns (http_status, parsed_json_or_{}). Status 0 = could not reach it."""
    req = urllib.request.Request(SUPABASE_URL + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "apikey": SUPABASE_KEY})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read()
            return r.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception:
        return 0, {}


def reset_mail_ready():
    return bool(SUPABASE_URL and SUPABASE_KEY) or not IS_PG


def send_reset_code(email):
    """Returns None on success, or a message to show the person."""
    if SUPABASE_URL and SUPABASE_KEY:
        st, body = supabase_call("/auth/v1/otp", {"email": email, "create_user": True})
        if st == 429 or (body.get("error_code") == "over_email_send_rate_limit") or "security purposes" in str(body.get("msg", "")):
            return "Please wait a minute before asking for another code."
        if st != 200:
            return "We couldn't send the email right now. Try again shortly."
        return None
    if IS_PG:
        return "Password reset by email is not set up yet."
    code = f"{secrets.randbelow(10**6):06d}"  # local development only
    session["fp_dev"] = generate_password_hash(code)
    print(f"[instantpay] DEV reset code for {email}: {code}")
    return None


def check_reset_code(email, code):
    if SUPABASE_URL and SUPABASE_KEY:
        for kind in ("email", "signup", "magiclink"):
            st, _ = supabase_call("/auth/v1/verify", {"type": kind, "email": email, "token": code})
            if st == 200:
                return True
        return False
    return bool(session.get("fp_dev")) and check_password_hash(session["fp_dev"], code)


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if g.user:
        return redirect(url_for("index"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Enter a valid email address.", "error")
            return redirect(url_for("forgot"))
        k1, k2 = f"fp:{client_ip()}", f"fpe:{email}"
        if throttled(k1, 8, 900) or throttled(k2, 3, 900):
            flash("Too many requests. Try again in a few minutes.", "error")
            return redirect(url_for("forgot"))
        hit(k1)
        hit(k2)
        u = get_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        session.pop("fp_ok", None)
        session["fp_email"] = email
        if u and u["role"] != "owner" and u["status"] not in ("deleted", "rejected"):
            err = send_reset_code(email)
            if err:
                flash(err, "error")
                return redirect(url_for("forgot"))
            log("Password reset requested", email)
        flash("If that email has an account, we've sent a 6-digit code. It expires in a few minutes.", "ok")
        return redirect(url_for("forgot_code"))
    return render_template("forgot.html")


@app.route("/forgot/code", methods=["GET", "POST"])
def forgot_code():
    email = session.get("fp_email")
    if not email:
        return redirect(url_for("forgot"))
    if request.method == "POST":
        code = re.sub(r"\D", "", request.form.get("code", ""))
        key = f"fpv:{email}"
        if throttled(key, 5, 900):
            flash("Too many wrong codes. Request a new code in a few minutes.", "error")
            return redirect(url_for("forgot"))
        u = get_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if len(code) == 6 and u and u["role"] != "owner" and u["status"] not in ("deleted", "rejected") \
                and check_reset_code(email, code):
            session["fp_ok"] = [email, int(time.time())]
            return redirect(url_for("forgot_new"))
        hit(key)
        flash("That code is wrong or has expired.", "error")
        return redirect(url_for("forgot_code"))
    return render_template("forgot_code.html", email=email)


@app.route("/forgot/new", methods=["GET", "POST"])
def forgot_new():
    ok = session.get("fp_ok")
    if not ok or time.time() - ok[1] > 900:
        session.pop("fp_ok", None)
        flash("Start again to reset your password.", "error")
        return redirect(url_for("forgot"))
    if request.method == "POST":
        new = request.form.get("new", "")
        if len(new) < 8 or not re.search(r"[A-Za-z]", new) or not re.search(r"\d", new) or new != request.form.get("confirm"):
            flash("Password must be at least 8 characters with letters and numbers, and match the confirmation.", "error")
            return redirect(url_for("forgot_new"))
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE email=?", (ok[0],)).fetchone()
        if u and u["role"] != "owner":
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
            notify(db, u["id"], "Password changed", "Your password was reset. If this wasn't you, contact instantPay management.")
            log("Password reset", u["email"])
        session.clear()
        flash("Password updated. Sign in with your new password.", "ok")
        return redirect(url_for("login"))
    return render_template("forgot_new.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/status")
def status():
    if not g.user:
        return redirect(url_for("login"))
    if g.user["role"] == "owner" or g.user["status"] != "pending":
        return redirect(url_for("index"))
    return render_template("status.html")


@app.route("/set-theme", methods=["POST"])
def set_theme():
    return ("", 204)


@app.route("/legal/<page>")
def legal(page):
    if page not in ("terms", "privacy"):
        abort(404)
    return render_template("legal.html", page=page)


# ---------------------------------------------------------------- user pages
def recent_tx(uid, n=5):
    return get_db().execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, n)).fetchall()


@app.route("/home")
@login_required
def home():
    return render_template("home.html", txs=recent_tx(g.user["id"]), nav="home")


@app.route("/send")
@login_required
def send_hub():
    recs = get_db().execute("SELECT * FROM saved_recipients WHERE user_id=? ORDER BY id DESC LIMIT 6",
                            (g.user["id"],)).fetchall()
    return render_template("send.html", recs=recs, nav="send")


@app.route("/spendings")
@login_required
def spendings():
    month, _cat, _st, rows = tx_filters(g.user["id"], {"month": request.args.get("month", "")})
    y, m = map(int, month.split("-"))
    nd = calendar.monthrange(y, m)[1]
    per_day, by_cat = [0] * nd, {}
    tin = tout = fees = 0
    for r in rows:
        if r["status"] != "Successful":
            continue
        if r["direction"] == "out":
            spent = r["amount"] + r["fee"]
            tout += spent
            fees += r["fee"]
            per_day[local_dt(r["created_at"]).day - 1] += spent
            label = "To instantPay accounts" if r["category"] == "Transfer to" else "To banks"
            by_cat[label] = by_cat.get(label, 0) + r["amount"]
        else:
            tin += r["amount"]
    if fees:
        by_cat["Fees"] = fees
    top = max(per_day) or 1
    bars = [{"day": i + 1, "amt": v, "pct": max(4, round(v * 100 / top)) if v else 0} for i, v in enumerate(per_day)]
    cats = sorted(by_cat.items(), key=lambda kv: -kv[1])
    return render_template("spendings.html", month=month, tin=tin, tout=tout, bars=bars, cats=cats,
                           total_cat=sum(by_cat.values()) or 1, nav="spend")


@app.route("/notifications")
@login_required
def notifications():
    db = get_db()
    rows = db.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100", (g.user["id"],)).fetchall()
    db.execute("UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0", (g.user["id"],))
    return render_template("notifications.html", rows=rows, nav="me")


# Identity document submission. Documents are stored in a private Supabase bucket.
KYC_DOCS = ["National ID", "Passport", "Driver's licence"]


@app.route("/kyc", methods=["GET", "POST"])
@login_required
def kyc():
    u, db = g.user, get_db()
    if not u["kyc_lobby_enabled"]:
        flash("The verification section is currently unavailable. Contact support if you need help.", "warn")
        return redirect(url_for("me"))
    if request.method == "POST":
        if u["kyc_status"] == "pending":
            flash("Your identity verification is already under review.", "ok")
            return redirect(url_for("kyc"))
        if u["kyc_status"] == "verified":
            flash("Your identity verification is complete.", "ok")
            return redirect(url_for("kyc"))
        doc = request.form.get("doc", "")
        if doc not in KYC_DOCS or not request.form.get("ack"):
            flash("Choose a document type and confirm the submission.", "error")
            return redirect(url_for("kyc"))
        front_path = back_path = None
        try:
            front_data, front_type = validate_kyc_upload(request.files.get("front"), "front")
            back_data = back_type = None
            if doc != "Passport":
                back_data, back_type = validate_kyc_upload(request.files.get("back"), "back")
            ref = "KYC-" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
            folder = f"{u['id']}/{uuid.uuid4().hex}"
            ext = {"image/jpeg":"jpg", "image/png":"png", "image/webp":"webp", "application/pdf":"pdf"}
            front_path = f"{folder}/front.{ext[front_type]}"
            upload_kyc_file(front_path, front_data, front_type)
            if back_data is not None:
                back_path = f"{folder}/back.{ext[back_type]}"
                upload_kyc_file(back_path, back_data, back_type)
            db.execute("INSERT INTO kyc_requests(user_id,ref,doc_type,note,front_path,back_path,created_at) VALUES(?,?,?,?,?,?,?)",
                       (u["id"], ref, doc, "", front_path, back_path, now()))
            db.execute("UPDATE users SET kyc_status='pending' WHERE id=?", (u["id"],))
            notify(db, u["id"], "Verification submitted", f"Reference {ref}. Your documents are awaiting review.")
            log("KYC submitted", f"{u['email']} {ref}")
            flash("Your documents have been submitted securely for review.", "ok")
        except (ValueError, RuntimeError, urllib.error.URLError) as e:
            try:
                delete_kyc_files([front_path, back_path])
            except Exception:
                pass
            flash(str(e) if isinstance(e, ValueError) else "We could not securely store your documents. Please try again later.", "error")
        except Exception:
            try:
                delete_kyc_files([front_path, back_path])
            except Exception:
                pass
            flash("We could not complete your submission. Please try again later.", "error")
        return redirect(url_for("kyc"))
    hist = db.execute("SELECT * FROM kyc_requests WHERE user_id=? ORDER BY id DESC LIMIT 5", (u["id"],)).fetchall()
    return render_template("kyc.html", hist=hist, docs=KYC_DOCS, nav="me")


@app.route("/recipients")
@login_required
def recipients():
    rows = get_db().execute("SELECT * FROM saved_recipients WHERE user_id=? ORDER BY id DESC", (g.user["id"],)).fetchall()
    return render_template("recipients.html", rows=rows, nav="me")


@app.route("/recipients/add", methods=["POST"])
@login_required
def recipient_add():
    db, u = get_db(), g.user
    t = db.execute("SELECT * FROM transactions WHERE ref=? AND user_id=? AND direction='out'",
                   (request.form.get("ref", ""), u["id"])).fetchone()
    if not t or t["category"] not in ("Transfer to", "Bank Transfer"):
        abort(404)
    kind = "bank" if t["category"] == "Bank Transfer" else "internal"
    try:
        db.execute("INSERT INTO saved_recipients(user_id,kind,name,account_number,bank_name,created_at) VALUES(?,?,?,?,?,?)",
                   (u["id"], kind, t["cp_name"], t["cp_account"], t["cp_bank"] or "", now()))
        flash("Recipient saved.", "ok")
    except INTEGRITY_ERRORS:
        flash("Already in your saved recipients.", "ok")
    return redirect(url_for("tx_detail", ref=t["ref"]))


@app.route("/recipients/<int:rid>/delete", methods=["POST"])
@login_required
def recipient_delete(rid):
    get_db().execute("DELETE FROM saved_recipients WHERE id=? AND user_id=?", (rid, g.user["id"]))
    flash("Recipient removed.", "ok")
    return redirect(url_for("recipients"))


@app.route("/api/lookup")
@login_required
def api_lookup():
    acct = re.sub(r"\D", "", request.args.get("acct", ""))
    r = get_db().execute("SELECT * FROM users WHERE account_number=? AND role='user' AND status IN ('active','restricted')",
                         (acct,)).fetchone()
    if not r or r["id"] == g.user["id"]:
        return jsonify(found=False)
    return jsonify(found=True, name=full_name(r).upper(), currency=r["currency"])


@app.route("/api/bank-lookup")
@login_required
def api_bank_lookup():
    """Name enquiry for owner-created bank accounts. Without `bank`: which banks have this account number.
    With `bank`: that account's details (so the sender can confirm who they are paying before the PIN)."""
    key = f"banklook:{g.user['id']}"
    if throttled(key, 40, 60):
        return jsonify(error="Too many lookups. Wait a minute and try again."), 429
    hit(key)
    acct = re.sub(r"\D", "", request.args.get("acct", ""))
    if not 6 <= len(acct) <= 20:
        return jsonify(banks=[])
    base = ("FROM bank_accounts a JOIN banks b ON lower(b.name)=lower(a.bank_name) "
            "WHERE a.active=1 AND b.active=1 AND a.account_number=?")
    bank = request.args.get("bank", "").strip()
    if bank:
        r = get_db().execute("SELECT a.* " + base + " AND lower(a.bank_name)=lower(?)", (acct, bank)).fetchone()
        if not r:
            return jsonify(found=False)
        return jsonify(found=True, bank=r["bank_name"], name=r["account_name"].upper(), number=r["account_number"],
                       currency=r["currency"])
    rows = get_db().execute("SELECT a.bank_name " + base + " ORDER BY a.bank_name", (acct,)).fetchall()
    return jsonify(banks=[r["bank_name"] for r in rows])


@app.route("/api/quote")
@login_required
def api_quote():
    amt = parse_amount(request.args.get("amount"))
    kind = "bank" if request.args.get("kind") == "bank" else "internal"
    to = request.args.get("to") or g.user["currency"]
    if not amt or to not in CURRENCIES:
        return jsonify(ok=False)
    cur = g.user["currency"]
    fee = calc_fee(amt, cur, kind)
    return jsonify(ok=True, fee=money(fee, cur), total=money(amt + fee, cur),
                   receives=money(convert(amt, cur, to), to), converted=(to != cur))


def verify_pin(u, pin):
    key = f"pin:{u['id']}"
    if throttled(key, 3, 600):
        return "Too many wrong PIN attempts. Try again in 10 minutes."
    if not re.fullmatch(r"\d{4}", pin or "") or not check_password_hash(u["pin_hash"], pin):
        hit(key)
        return "Incorrect transaction PIN."
    return None


@app.route("/transfer", methods=["GET", "POST"])
@login_required
def transfer():
    u, db = g.user, get_db()
    if request.method == "POST":
        if not can_send(u):
            flash("Your account is restricted. You cannot send money.", "error")
            return redirect(url_for("transfer"))
        acct = re.sub(r"\D", "", request.form.get("account", ""))
        amt = parse_amount(request.form.get("amount"))
        note = request.form.get("note", "").strip()[:80]
        rcv = db.execute("SELECT * FROM users WHERE account_number=? AND role='user'", (acct,)).fetchone()
        if not rcv:
            flash(UNAVAILABLE_MSG, "error")  # account not in our database => treated as external institution
            return redirect(url_for("transfer"))
        if rcv["id"] == u["id"]:
            flash("You cannot transfer to your own account.", "error")
            return redirect(url_for("transfer"))
        if rcv["status"] not in ("active", "restricted"):
            flash("This account cannot receive money right now.", "error")
            return redirect(url_for("transfer"))
        if not amt:
            flash("Enter a valid amount.", "error")
            return redirect(url_for("transfer"))
        e = verify_pin(u, request.form.get("pin", ""))
        if e:
            flash(e, "error")
            return redirect(url_for("transfer"))
        fee = calc_fee(amt, u["currency"], "internal")
        got = convert(amt, u["currency"], rcv["currency"])
        db.execute("BEGIN IMMEDIATE")
        db.execute("SELECT id FROM users WHERE id IN (?,?) ORDER BY id FOR UPDATE", (u["id"], rcv["id"]))
        cur = db.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()
        if cur["balance"] < amt + fee:
            db.execute("ROLLBACK")
            flash("Insufficient balance (amount + fee).", "error")
            return redirect(url_for("transfer"))
        ref, t = new_ref(), now()
        db.execute("UPDATE users SET balance=balance-? WHERE id=?", (amt + fee, u["id"]))
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (got, rcv["id"]))
        db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,fee,currency,status,cp_name,cp_account,note,created_at)
                      VALUES(?,?, 'Transfer to','out',?,?,?, 'Successful',?,?,?,?)""",
                   (ref, u["id"], amt, fee, u["currency"], full_name(rcv), rcv["account_number"], note, t))
        db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,fee,currency,status,cp_name,cp_account,note,created_at)
                      VALUES(?,?, 'Transfer from','in',?,0,?, 'Successful',?,?,?,?)""",
                   (ref, rcv["id"], got, rcv["currency"], full_name(u), u["account_number"], note, t))
        notify(db, rcv["id"], "Money received", f"{money(got, rcv['currency'])} from {full_name(u)}")
        log("Transfer", f"{money(amt, u['currency'])} {u['account_number']} -> {rcv['account_number']} fee {money(fee, u['currency'])}")
        db.execute("COMMIT")
        return redirect(url_for("tx_detail", ref=ref))
    return render_template("transfer.html", nav="home", fee=FEES["internal"])


@app.route("/transfer/bank", methods=["GET", "POST"])
@login_required
def transfer_bank():
    u, db = g.user, get_db()
    banks = db.execute("SELECT name FROM banks WHERE active=1 ORDER BY name").fetchall()
    if request.method == "POST":
        if not can_send(u):
            flash("Your account is restricted. You cannot send money.", "error")
            return redirect(url_for("transfer_bank"))
        bank = request.form.get("bank", "").strip()
        acct = re.sub(r"\D", "", request.form.get("account", ""))
        amt = parse_amount(request.form.get("amount"))
        note = request.form.get("note", "").strip()[:80]
        ba = db.execute("SELECT a.* FROM bank_accounts a JOIN banks b ON lower(b.name)=lower(a.bank_name) "
                        "WHERE a.active=1 AND b.active=1 AND lower(a.bank_name)=lower(?) AND a.account_number=?",
                        (bank, acct)).fetchone()
        if not ba:
            flash(UNAVAILABLE_MSG, "error")
            return redirect(url_for("transfer_bank"))
        if not amt:
            flash("Enter a valid amount.", "error")
            return redirect(url_for("transfer_bank"))
        e = verify_pin(u, request.form.get("pin", ""))
        if e:
            flash(e, "error")
            return redirect(url_for("transfer_bank"))
        fee = calc_fee(amt, u["currency"], "bank")
        got = convert(amt, u["currency"], ba["currency"])
        ow = owner_row()
        db.execute("BEGIN IMMEDIATE")
        db.execute("SELECT id FROM users WHERE id=? FOR UPDATE", (u["id"],))
        if db.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()["balance"] < amt + fee:
            db.execute("ROLLBACK")
            flash("Insufficient balance (amount + fee).", "error")
            return redirect(url_for("transfer_bank"))
        ref, t = new_ref(), now()
        db.execute("UPDATE users SET balance=balance-? WHERE id=?", (amt + fee, u["id"]))
        db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,fee,currency,status,cp_name,cp_account,cp_bank,note,created_at)
                      VALUES(?,?, 'Bank Transfer','out',?,?,?, 'Successful',?,?,?,?,?)""",
                   (ref, u["id"], amt, fee, u["currency"], ba["account_name"], ba["account_number"], ba["bank_name"], note, t))
        db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,fee,currency,status,cp_name,cp_account,cp_bank,note,created_at)
                      VALUES(?,?, 'Bank Transfer','in',?,0,?, 'Successful',?,?,?,?,?)""",
                   (ref, ow["id"], got, ba["currency"], full_name(u), u["account_number"], ba["bank_name"], note, t))
        log("Bank transfer", f"{money(amt, u['currency'])} {u['account_number']} -> {ba['bank_name']} {ba['account_number']}")
        db.execute("COMMIT")
        return redirect(url_for("tx_detail", ref=ref))
    return render_template("transfer_bank.html", banks=banks, nav="home", fee=FEES["bank"])


def tx_filters(uid, args):
    month = args.get("month") or local_dt(now()).strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        month = local_dt(now()).strftime("%Y-%m")
    y, m = map(int, month.split("-"))
    tz = current_tz()  # month boundaries are the viewer's local midnight
    start = datetime(y, m, 1, tzinfo=tz).astimezone(UTC)
    end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=tz).astimezone(UTC)
    q, p = "user_id=? AND created_at>=? AND created_at<?", [uid, start.strftime(TS_FMT), end.strftime(TS_FMT)]
    cat, st = args.get("category", ""), args.get("status", "")
    if cat in CATEGORIES:
        q += " AND category=?"; p.append(cat)
    if st in STATUSES:
        q += " AND status=?"; p.append(st)
    rows = get_db().execute(f"SELECT * FROM transactions WHERE {q} ORDER BY id DESC LIMIT 500", p).fetchall()
    return month, cat, st, rows


@app.route("/transactions")
@login_required
def transactions():
    month, cat, st, rows = tx_filters(g.user["id"], request.args)
    tin = sum(r["amount"] for r in rows if r["direction"] == "in" and r["status"] == "Successful")
    tout = sum(r["amount"] + r["fee"] for r in rows if r["direction"] == "out" and r["status"] == "Successful")
    return render_template("transactions.html", rows=rows, month=month, cat=cat, st=st, tin=tin, tout=tout,
                           categories=CATEGORIES, statuses=STATUSES, nav="tx")


@app.route("/transactions/download")
@login_required
def tx_download():
    month, cat, st, rows = tx_filters(g.user["id"], request.args)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["INSTANTPAY SIMULATION - virtual funds only. Not a bank statement."])
    w.writerow(["Account", g.user["account_number"], full_name(g.user), g.user["currency"], month, f"Times in {g.tz_name}"])
    w.writerow(["Date", "Reference", "Category", "Counterparty", "Account", "Direction", "Amount", "Fee", "Currency", "Status"])
    for r in rows:
        w.writerow([plain_dfull(r["created_at"]), r["ref"], r["category"], r["cp_name"], r["cp_account"],
                    r["direction"], f"{r['amount'] / 100:.2f}", f"{r['fee'] / 100:.2f}", r["currency"], r["status"]])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=instantpay-{month}.csv"})


@app.route("/tx/<ref>")
@login_required
def tx_detail(ref):
    db = get_db()
    t = db.execute("SELECT * FROM transactions WHERE ref=? AND user_id=?", (ref, g.user["id"])).fetchone()
    if not t:
        abort(404)
    can_save = saved = False
    if t["direction"] == "out" and t["category"] in ("Transfer to", "Bank Transfer"):
        can_save = True
        saved = bool(db.execute("SELECT 1 FROM saved_recipients WHERE user_id=? AND account_number=? AND bank_name=?",
                                (g.user["id"], t["cp_account"], t["cp_bank"] or "")).fetchone())
    return render_template("tx_detail.html", t=t, can_save=can_save, saved=saved, nav="tx")


@app.route("/me")
@login_required
def me():
    db, uid = get_db(), g.user["id"]
    stats = {
        "tx": db.execute("SELECT COUNT(*) c FROM transactions WHERE user_id=?", (uid,)).fetchone()["c"],
        "recipients": db.execute("SELECT COUNT(*) c FROM saved_recipients WHERE user_id=?", (uid,)).fetchone()["c"],
    }
    return render_template("me.html", stats=stats, nav="me")


@app.route("/settings")
@login_required
def settings():
    return render_template("settings.html", nav="me")


@app.route("/settings/profile")
@login_required
def profile():
    return render_template("profile.html", nav="me")


@app.route("/settings/edit", methods=["GET", "POST"])
@login_required
def edit_profile():
    if request.method == "POST":
        country = request.form.get("country", "")
        c = next((x for x in COUNTRIES if x["name"] == country), None)
        phone = re.sub(r"\D", "", request.form.get("phone", ""))
        if not c or not 6 <= len(phone) <= 14:
            flash("Choose your country and enter a valid phone number.", "error")
            return redirect(url_for("edit_profile"))
        get_db().execute("UPDATE users SET country=?, dial=?, phone=? WHERE id=?", (country, c["dial"], phone, g.user["id"]))
        log("Profile updated", g.user["email"])
        flash("Profile updated.", "ok")
        return redirect(url_for("profile"))
    return render_template("edit_profile.html", countries=COUNTRIES, nav="me")


@app.route("/settings/theme")
@login_required
def theme():
    return render_template("theme.html", nav="me")


@app.route("/settings/about")
@login_required
def about():
    return render_template("about.html", nav="me")


@app.route("/settings/password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        u = g.user
        new = request.form.get("new", "")
        if not check_password_hash(u["password_hash"], request.form.get("current", "")):
            flash("Current password is incorrect.", "error")
        elif len(new) < 8 or not re.search(r"[A-Za-z]", new) or not re.search(r"\d", new):
            flash("New password must be at least 8 characters with letters and numbers.", "error")
        elif new != request.form.get("confirm"):
            flash("Passwords do not match.", "error")
        else:
            get_db().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
            log("Password changed", u["email"])
            flash("Password updated.", "ok")
            return redirect(url_for("settings"))
        return redirect(url_for("change_password"))
    return render_template("password.html", nav="me")


@app.route("/settings/pin", methods=["GET", "POST"])
@login_required
def change_pin():
    if request.method == "POST":
        u = g.user
        new = request.form.get("new", "")
        if not check_password_hash(u["password_hash"], request.form.get("current", "")):
            flash("Account password is incorrect.", "error")
        elif not re.fullmatch(r"\d{4}", new):
            flash("PIN must be exactly 4 digits.", "error")
        else:
            get_db().execute("UPDATE users SET pin_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
            log("PIN changed", u["email"])
            flash("Transaction PIN updated.", "ok")
            return redirect(url_for("settings"))
        return redirect(url_for("change_pin"))
    return render_template("pin.html", nav="me")


# --------------------------------------------------------------------- owner
@app.route("/owner")
@owner_required
def owner_home():
    db = get_db()
    stats = {
        "customers": db.execute("SELECT COUNT(*) c FROM users WHERE role='user' AND status NOT IN ('deleted','rejected')").fetchone()["c"],
        "verify": db.execute("SELECT COUNT(*) c FROM users WHERE status='pending'").fetchone()["c"],
        "kyc": db.execute("SELECT COUNT(*) c FROM kyc_requests WHERE status='pending'").fetchone()["c"],
        "banks": db.execute("SELECT COUNT(*) c FROM bank_accounts WHERE active=1").fetchone()["c"],
    }
    fees = db.execute("SELECT currency, CAST(SUM(fee) AS BIGINT) f FROM transactions WHERE direction='out' AND status='Successful' AND fee>0 GROUP BY currency").fetchall()
    pend_users = db.execute("SELECT * FROM users WHERE status='pending' ORDER BY id").fetchall()
    return render_template("owner_home.html", stats=stats, fees=fees, pend_users=pend_users, onav="home")


@app.route("/owner/verify/<int:uid>", methods=["POST"])
@owner_required
def owner_verify(uid):
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE id=? AND status='pending'", (uid,)).fetchone()
    if not u:
        abort(404)
    if request.form.get("decision") == "approve":
        db.execute("UPDATE users SET status='active', decided_at=? WHERE id=?", (now(), uid))
        notify(db, uid, "Welcome to instantPay", "Your account has been approved. You can now send money to other instantPay accounts.")
        log("Account approved", u["email"])
        flash(f"{full_name(u)} approved.", "ok")
    else:
        db.execute("UPDATE users SET status='rejected', decided_at=? WHERE id=?", (now(), uid))
        log("Account rejected", u["email"])
        flash(f"{full_name(u)} declined.", "ok")
    return redirect(request.referrer or url_for("owner_home"))


@app.route("/owner/kyc")
@owner_required
def owner_kyc():
    rows = get_db().execute("""SELECT k.*, u.first_name, u.surname, u.email, u.account_number, u.country,
                                      u.kyc_lobby_enabled
                               FROM kyc_requests k JOIN users u ON u.id=k.user_id
                               ORDER BY CASE WHEN k.status='pending' THEN 0 ELSE 1 END, k.id DESC LIMIT 200""").fetchall()
    return render_template("owner_kyc.html", rows=rows, onav="kyc")


@app.route("/owner/kyc/<int:kid>/document/<side>", methods=["GET", "POST"])
@owner_required
def owner_kyc_document(kid, side):
    """Require the shared management KYC password for every individual document view."""
    if side not in ("front", "back"):
        abort(404)
    db = get_db()
    row = db.execute("SELECT * FROM kyc_requests WHERE id=?", (kid,)).fetchone()
    if not row:
        abort(404)
    path = row["front_path"] if side == "front" else row["back_path"]
    if not path:
        abort(404)
    if request.method == "GET":
        return render_template("owner_kyc_unlock.html", kid=kid, side=side,
                               customer_ref=row["ref"])

    password_hash = (os.environ.get("KYC_VIEW_PASSWORD_HASH") or "").strip()
    if not password_hash:
        logger.error("KYC document viewing is not configured: KYC_VIEW_PASSWORD_HASH is missing")
        abort(503, "Secure document viewing is not configured. Contact the system administrator.")
    if not check_password_hash(password_hash, request.form.get("view_password", "")):
        # Avoid recording the submitted password or any document metadata in logs.
        flash("The KYC viewing password is incorrect.", "bad")
        return render_template("owner_kyc_unlock.html", kid=kid, side=side,
                               customer_ref=row["ref"]), 403
    try:
        url = signed_kyc_url(path)
        db.execute("INSERT INTO kyc_access_logs(owner_id,kyc_request_id,action,created_at) VALUES(?,?,?,?)",
                   (g.user["id"], kid, "view_" + side, now()))
        response = redirect(url, code=302)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    except Exception as exc:
        logger.error("KYC document link generation failed (%s)", type(exc).__name__)
        abort(503, "Document viewing is temporarily unavailable. Check the server's safe KYC storage diagnostics.")


@app.route("/owner/kyc/<int:kid>", methods=["POST"])
@owner_required
def owner_kyc_decide(kid):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    k = db.execute("SELECT * FROM kyc_requests WHERE id=? AND status='pending' FOR UPDATE", (kid,)).fetchone()
    if not k:
        db.execute("ROLLBACK")
        abort(404)
    ok = request.form.get("decision") == "approve"
    msg = request.form.get("message", "").strip()[:300]
    db.execute("UPDATE kyc_requests SET status=?, review_note=?, decided_at=? WHERE id=?",
               ("approved" if ok else "declined", msg, now(), kid))
    db.execute("UPDATE users SET kyc_status=?, kyc_lobby_enabled=? WHERE id=?",
               ("verified" if ok else "declined", 0 if ok else 1, k["user_id"]))
    if ok:
        notify(db, k["user_id"], "Identity verification approved", msg or f"Reference {k['ref']} has been verified. Thank you.")
    else:
        notify(db, k["user_id"], "Identity verification declined", msg or f"Reference {k['ref']} could not be verified. You can submit again from Profile.")
    log("KYC approved" if ok else "KYC declined", k["ref"])
    db.execute("COMMIT")
    flash("Verification " + ("approved" if ok else "declined") + " and the customer was notified.", "ok")
    return redirect(request.referrer or url_for("owner_kyc"))


@app.route("/owner/notify", methods=["POST"])
@owner_required
def owner_notify():
    title = " ".join(request.form.get("title", "").split())[:120]
    body = request.form.get("body", "").strip()[:500]
    if not title:
        flash("Give the message a title.", "error")
    else:
        get_db().execute("INSERT INTO notifications(user_id,title,body,created_at) "
                         "SELECT id,?,?,? FROM users WHERE role='user' AND status IN ('active','restricted')", (title, body, now()))
        log("Broadcast message", title)
        flash("Message sent to all active customers.", "ok")
    return redirect(request.referrer or url_for("owner_home"))


@app.route("/owner/customers")
@owner_required
def owner_customers():
    q, st = request.args.get("q", "").strip(), request.args.get("status", "")
    sql, p = "SELECT * FROM users WHERE role='user'", []
    if st:
        sql += " AND status=?"; p.append(st)
    else:
        sql += " AND status!='deleted'"
    if q:
        sql += " AND (email LIKE ? OR account_number LIKE ? OR surname LIKE ? OR first_name LIKE ?)"
        p += [f"%{q}%"] * 4
    rows = get_db().execute(sql + " ORDER BY id DESC LIMIT 300", p).fetchall()
    return render_template("owner_customers.html", rows=rows, q=q, st=st, onav="cust")


@app.route("/owner/customers/<int:uid>")
@owner_required
def owner_customer(uid):
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE id=? AND role='user'", (uid,)).fetchone()
    if not u:
        abort(404)
    txs = db.execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 100", (uid,)).fetchall()
    acts = db.execute("SELECT * FROM activity WHERE detail LIKE ? ORDER BY id DESC LIMIT 30",
                      (f"%{u['email']}%",)).fetchall()
    kycs = db.execute("SELECT * FROM kyc_requests WHERE user_id=? ORDER BY id DESC LIMIT 5", (uid,)).fetchall()
    return render_template("owner_customer.html", u=u, txs=txs, acts=acts, kycs=kycs, onav="cust")


@app.route("/owner/customers/<int:uid>/kyc-lobby", methods=["POST"])
@owner_required
def owner_kyc_lobby_toggle(uid):
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE id=? AND role='user'", (uid,)).fetchone()
    if not u:
        abort(404)
    enabled = request.form.get("enabled") == "1"
    db.execute("UPDATE users SET kyc_lobby_enabled=? WHERE id=?", (enabled, uid))
    log("KYC lobby enabled" if enabled else "KYC lobby disabled", u["email"])
    flash("Verification lobby is now " + ("visible" if enabled else "hidden") + " for this customer.", "ok")
    return redirect(url_for("owner_customer", uid=uid))


@app.route("/owner/customers/<int:uid>/action", methods=["POST"])
@owner_required
def owner_customer_action(uid):
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE id=? AND role='user'", (uid,)).fetchone()
    if not u:
        abort(404)
    act = request.form.get("action")
    if act == "fund":
        amt = parse_amount(request.form.get("amount"))
        if not amt:
            flash("Enter a valid amount.", "error")
        elif u["status"] not in ("active", "restricted"):
            flash("Only active or restricted accounts can be funded.", "error")
        else:
            ow, t, ref = g.user, now(), new_ref()
            note = request.form.get("note", "").strip()[:80] or "Deposit"
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
            db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,currency,status,cp_name,cp_account,note,created_at)
                          VALUES(?,?, 'Deposit','in',?,?, 'Successful',?,?,?,?)""",
                       (ref, uid, amt, u["currency"], full_name(ow), ow["account_number"], note, t))
            db.execute("""INSERT INTO transactions(ref,user_id,category,direction,amount,currency,status,cp_name,cp_account,note,created_at)
                          VALUES(?,?, 'Deposit','out',?,?, 'Successful',?,?,?,?)""",
                       (ref, ow["id"], amt, u["currency"], full_name(u), u["account_number"], note, t))
            notify(db, uid, "Account credited", f"{money(amt, u['currency'])} was added to your account by instantPay management.")
            log("Funded account", f"{money(amt, u['currency'])} to {u['account_number']} ({u['email']})")
            db.execute("COMMIT")
            flash(f"Funded {money(amt, u['currency'])}.", "ok")
    elif act == "message":
        title = " ".join(request.form.get("title", "").split())[:120]
        if not title:
            flash("Give the message a title.", "error")
        else:
            notify(db, uid, title, request.form.get("body", "").strip())
            log("Message sent", f"{u['email']}: {title}")
            flash("Notification sent.", "ok")
    elif act in ("restrict", "unrestrict", "suspend", "unsuspend", "delete"):
        new = {"restrict": "restricted", "unrestrict": "active", "suspend": "suspended",
               "unsuspend": "active", "delete": "deleted"}[act]
        if u["status"] in ("pending", "rejected"):
            flash("Approve this account first.", "error")
        else:
            db.execute("UPDATE users SET status=? WHERE id=?", (new, uid))
            text = {"restricted": ("Account restricted", "Your account is restricted: you can view and receive money but not send. Please contact instantPay support."),
                    "active": ("Account active", "Your account is fully active."),
                    "suspended": ("Account suspended", "Your account has been suspended. Please contact instantPay support.")}.get(new)
            if text:
                notify(db, uid, *text)
            log(f"Account {new}", u["email"])
            flash(f"Account is now {new}.", "ok")
            if act == "delete":
                return redirect(url_for("owner_customers"))
    return redirect(url_for("owner_customer", uid=uid))


@app.route("/owner/banks", methods=["GET", "POST"])
@owner_required
def owner_banks():
    db = get_db()
    if request.method == "POST":
        act = request.form.get("action")
        if act == "add_bank":
            name = " ".join(request.form.get("name", "").split())[:60]
            if not name:
                flash("Enter a bank name.", "error")
            else:
                try:
                    db.execute("INSERT INTO banks(name,created_at) VALUES(?,?)", (name, now()))
                    log("Bank added", name)
                    flash(f"{name} added to the bank list.", "ok")
                except INTEGRITY_ERRORS:
                    flash("That bank is already in the list.", "error")
        elif act in ("toggle_bank", "remove_bank"):
            bk = db.execute("SELECT * FROM banks WHERE id=?", (int(request.form.get("id", 0) or 0),)).fetchone()
            if bk and act == "toggle_bank":
                db.execute("UPDATE banks SET active=1-active WHERE id=?", (bk["id"],))
                log("Bank toggled", bk["name"])
            elif bk:
                n = db.execute("SELECT COUNT(*) c FROM bank_accounts WHERE lower(bank_name)=lower(?)", (bk["name"],)).fetchone()["c"]
                if n:
                    flash(f"{bk['name']} still has {n} account(s). Remove those first, or just disable the bank.", "error")
                else:
                    db.execute("DELETE FROM banks WHERE id=?", (bk["id"],))
                    log("Bank removed", bk["name"])
                    flash("Bank removed.", "ok")
        elif act == "add":
            bk = db.execute("SELECT * FROM banks WHERE id=?", (int(request.form.get("bank_id", 0) or 0),)).fetchone()
            name = request.form.get("account_name", "").strip()[:80]
            acct = re.sub(r"\D", "", request.form.get("account_number", ""))
            cur = request.form.get("currency", "")
            if not bk:
                flash("Choose a bank. Add it to the bank list first if it isn't there.", "error")
            elif not name or not 6 <= len(acct) <= 20 or cur not in CURRENCIES:
                flash("Fill in account name, a 6-20 digit account number and a currency.", "error")
            else:
                try:
                    db.execute("INSERT INTO bank_accounts(bank_name,account_number,account_name,currency,created_at) VALUES(?,?,?,?,?)",
                               (bk["name"], acct, name, cur, now()))
                    log("Bank account added", f"{bk['name']} {acct}")
                    flash("Bank account added.", "ok")
                except INTEGRITY_ERRORS:
                    flash("That bank account already exists.", "error")
        elif act in ("toggle", "remove"):
            bid = int(request.form.get("id", 0) or 0)
            if act == "toggle":
                db.execute("UPDATE bank_accounts SET active=1-active WHERE id=?", (bid,))
            else:
                db.execute("DELETE FROM bank_accounts WHERE id=?", (bid,))
            log(f"Bank account {act}", str(bid))
        return redirect(url_for("owner_banks"))
    banks = db.execute("SELECT b.*, (SELECT COUNT(*) FROM bank_accounts a WHERE lower(a.bank_name)=lower(b.name)) AS n "
                       "FROM banks b ORDER BY b.name").fetchall()
    rows = db.execute("SELECT * FROM bank_accounts ORDER BY id DESC").fetchall()
    return render_template("owner_banks.html", rows=rows, banks=banks, onav="bank")


@app.route("/owner/transactions")
@owner_required
def owner_transactions():
    st = request.args.get("status", "")
    sql = """SELECT t.*, u.first_name, u.surname, u.account_number acct FROM transactions t
             JOIN users u ON u.id=t.user_id WHERE u.role='user'"""
    p = []
    if st in STATUSES:
        sql += " AND t.status=?"; p.append(st)
    rows = get_db().execute(sql + " ORDER BY t.id DESC LIMIT 300", p).fetchall()
    return render_template("owner_transactions.html", rows=rows, st=st, statuses=STATUSES, onav="tx")


@app.route("/owner/ledger")
@owner_required
def owner_ledger():
    rows = get_db().execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 300", (g.user["id"],)).fetchall()
    return render_template("owner_ledger.html", rows=rows, onav="tx")


@app.route("/owner/activity")
@owner_required
def owner_activity():
    rows = get_db().execute("SELECT * FROM activity ORDER BY id DESC LIMIT 300").fetchall()
    return render_template("owner_activity.html", rows=rows, onav="act")


def save_brand(kind, limit_kb):
    """Store an uploaded logo/favicon in the database (Vercel's disk is read-only). Returns an error string or None."""
    f = request.files.get("file")
    data = f.read(limit_kb * 1024 + 1) if f else b""
    if not data:
        return "Choose an image file first."
    if len(data) > limit_kb * 1024:
        return f"That file is too large (max {limit_kb} KB)."
    ct = sniff_image(data)
    if not ct:
        return "Use a PNG, JPG, WEBP, GIF or ICO image."
    db = get_db()
    db.execute("DELETE FROM site_assets WHERE name=?", (kind,))
    db.execute("INSERT INTO site_assets(name,content_type,data_b64,updated_at) VALUES(?,?,?,?)",
               (kind, ct, base64.b64encode(data).decode(), now()))
    return None


@app.route("/owner/settings", methods=["GET", "POST"])
@owner_required
def owner_settings():
    if request.method == "POST":
        act = request.form.get("action", "password")
        if act in ("logo", "favicon"):
            err = save_brand(act, 500 if act == "logo" else 150)
            if err:
                flash(err, "error")
            else:
                log(f"Branding: {act} updated")
                flash(("Logo" if act == "logo" else "Favicon") + " updated.", "ok")
        elif act in ("reset_logo", "reset_favicon"):
            get_db().execute("DELETE FROM site_assets WHERE name=?", (act.split("_", 1)[1],))
            log(f"Branding: {act}")
            flash("Back to the default.", "ok")
        else:
            u, new = g.user, request.form.get("new", "")
            if not check_password_hash(u["password_hash"], request.form.get("current", "")):
                flash("Current password is incorrect.", "error")
            elif len(new) < 8 or new != request.form.get("confirm"):
                flash("New password must be 8+ characters and match the confirmation.", "error")
            else:
                get_db().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
                log("Management password changed")
                flash("Password updated.", "ok")
        return redirect(url_for("owner_settings"))
    return render_template("owner_settings.html", onav="set")


ICONS = {
    "home": '<path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13"/><circle cx="3.5" cy="6" r="1"/><circle cx="3.5" cy="12" r="1"/><circle cx="3.5" cy="18" r="1"/>',
    "send": '<path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4z"/>',
    "chart": '<path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/>',
    "users": '<circle cx="9" cy="8" r="3.5"/><path d="M2 20c0-3.5 3-5.5 7-5.5s7 2 7 5.5"/><path d="M16 4.5a3.5 3.5 0 0 1 0 7M18 14.8c2.4.6 4 2.2 4 5.2"/>',
    "bell": '<path d="M18 8a6 6 0 1 0-12 0c0 7-3 8-3 8h18s-3-1-3-8"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/>',
    "eye": '<path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><circle cx="12" cy="12" r="3"/>',
    "eye-off": '<path d="M17.9 17.9A10.9 10.9 0 0 1 12 19c-7 0-11-7-11-7a19.8 19.8 0 0 1 5.1-5.9M9.9 5.1A10.7 10.7 0 0 1 12 5c7 0 11 7 11 7a19.7 19.7 0 0 1-3.2 4.2"/><path d="M1 1l22 22"/>',
    "copy": '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>',
    "bank": '<path d="M3 10 12 4l9 6"/><path d="M5 10v8M9.5 10v8M14.5 10v8M19 10v8M3 21h18"/>',
    "shield": '<path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/><path d="m9 12 2 2 4-4"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "up-right": '<path d="M7 17 17 7M8 7h9v9"/>',
    "down-left": '<path d="M17 7 7 17M16 17H7V8"/>',
    "id": '<rect x="2" y="5" width="20" height="14" rx="2"/><circle cx="8.5" cy="11" r="2"/><path d="M5.5 16c.5-1.5 1.7-2 3-2s2.5.5 3 2M14 10h5M14 14h4"/>',
    "edit": '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.9 4.9 7 7M17 17l2.1 2.1M2 12h3M19 12h3M4.9 19.1 7 17M17 7l2.1-2.1"/>',
    "logout": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5M21 12H9"/>',
    "lock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="m10.8 12.2 9.2-9.2M16 7l3 3"/>',
    "moon": '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    "chev": '<path d="m9 6 6 6-6 6"/>',
    "back": '<path d="m15 6-6 6 6 6"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "bolt": '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    "trash": '<path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2M19 6l-1 14a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1L5 6"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="1.5"/><path d="m21 15-5-5L5 21"/>',
}


def icon(name, size=20):
    return Markup(f'<svg class="ic i-{name}" viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" '
                  f'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
                  f'aria-hidden="true">{ICONS[name]}</svg>')


app.jinja_env.globals["icon"] = icon


@app.context_processor
def inject_common():
    """Per-page extras: custom logo/favicon timestamps and the unread notification count."""
    ctx = {"unread": 0, "brand": {"logo": None, "favicon": None}}
    try:
        db = get_db()
        for r in db.execute("SELECT name, updated_at FROM site_assets").fetchall():
            ctx["brand"][r["name"]] = r["updated_at"]
        u = g.get("user")
        if u and u["role"] != "owner":
            ctx["unread"] = db.execute("SELECT COUNT(*) c FROM notifications WHERE user_id=? AND is_read=0",
                                       (u["id"],)).fetchone()["c"]
    except Exception:
        pass
    return ctx


@app.route("/brand/<kind>")
def brand(kind):
    if kind not in ("logo", "favicon"):
        abort(404)
    r = get_db().execute("SELECT content_type, data_b64 FROM site_assets WHERE name=?", (kind,)).fetchone()
    if not r:
        abort(404)
    resp = Response(base64.b64decode(r["data_b64"]), mimetype=r["content_type"])
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


DEFAULT_FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="9" fill="#e11d48"/>'
                   '<path d="M18 5 8 18h7l-1 9 10-13h-7z" fill="#fff"/></svg>')


@app.route("/favicon.ico")
def favicon():
    try:
        if get_db().execute("SELECT 1 FROM site_assets WHERE name='favicon'").fetchone():
            return redirect(url_for("brand", kind="favicon"))
    except Exception:
        pass
    resp = Response(DEFAULT_FAVICON, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/healthz")
def healthz():
    """Open /healthz to check the database connection without exposing any detail."""
    try:
        get_db().execute("SELECT 1").fetchone()
        return jsonify(ok=True)
    except Exception:
        return jsonify(ok=False, error="database unreachable"), 503


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(500)
def err_page(e):
    code = getattr(e, "code", 500) or 500
    msg = {400: getattr(e, "description", "Bad request."), 404: "We couldn't find that page.",
           413: "That upload is too large. The total request limit is 11 MB.",
           500: "Something went wrong on our side. Please try again in a moment."}.get(code, "Something went wrong.")
    return render_template("error.html", code=code, msg=msg), code


try:
    init_db()
except Exception as exc:  # don't crash every request if the DB is briefly unreachable at cold start
    print(f"[instantpay] init_db failed: {exc}")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
