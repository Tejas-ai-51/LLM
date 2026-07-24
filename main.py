import hashlib
import json
import math
import os
import random
import re
import secrets
import smtplib
import sqlite3
import time
import ssl
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

import jwt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from google import genai
from google.genai import types
from groq import Groq

# Load your API keys from the notepad.env file sitting next to this script.
load_dotenv(Path(__file__).parent / "notepad.env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# JWT_SECRET is used to sign login tokens. If it's not already in notepad.env,
# generate one now and save it there permanently, so tokens stay valid across restarts.
JWT_SECRET = os.getenv("JWT_SECRET")
ENV_PATH = Path(__file__).parent / "notepad.env"
if not JWT_SECRET:
    JWT_SECRET = secrets.token_hex(32)
    with open(ENV_PATH, "a") as f:
        f.write(f"\nJWT_SECRET={JWT_SECRET}\n")

DB_PATH = Path(__file__).parent / "gateway.db"

# ---------------------------------------------------------------------------
# Email (for OTP verification). If these aren't set in notepad.env, OTPs are
# verification emails cannot be delivered.
# ---------------------------------------------------------------------------
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME") or os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USERNAME)
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() in {"1", "true", "yes"}
SMTP_USE_STARTTLS = os.getenv("SMTP_USE_STARTTLS", "true").lower() in {"1", "true", "yes"}
EMAIL_SENDING_ENABLED = bool(SMTP_HOST and SMTP_USERNAME and SMTP_PASSWORD and SMTP_FROM)

OTP_LENGTH = 6
OTP_TTL_MINUTES = 10
OTP_RESEND_COOLDOWN_SECONDS = 45
OTP_MAX_ATTEMPTS = 5

# How similar a new message needs to be to a cached one to reuse the answer.
CACHE_SIMILARITY_THRESHOLD = 0.90

app = FastAPI(title="Hybrid LLM Gateway - Step 7")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

COST_PER_1K_TOKENS = {
    "gemini": {"input": 0.000075, "output": 0.0003},
    "groq": {"input": 0.00059, "output": 0.00079},
}


# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            message TEXT NOT NULL,
            provider TEXT NOT NULL,
            routing_reason TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            latency_ms INTEGER,
            estimated_cost_usd REAL,
            cache_hit INTEGER DEFAULT 0,
            cost_saved_usd REAL DEFAULT 0
        )
    """)
    for stmt in [
        "ALTER TABLE usage_logs ADD COLUMN cache_hit INTEGER DEFAULT 0",
        "ALTER TABLE usage_logs ADD COLUMN cost_saved_usd REAL DEFAULT 0",
        "ALTER TABLE usage_logs ADD COLUMN user_id INTEGER",
    ]:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            pass

    conn.execute("""
        CREATE TABLE IF NOT EXISTS semantic_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message TEXT NOT NULL,
            embedding TEXT NOT NULL,
            response TEXT NOT NULL,
            provider TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            username TEXT,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_otps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL,
            purpose TEXT NOT NULL,
            otp_hash TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            pinned INTEGER DEFAULT 0
        )
    """)
    try:
        conn.execute("ALTER TABLE conversations ADD COLUMN pinned INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            provider TEXT,
            timestamp TEXT NOT NULL,
            user_id INTEGER,
            conversation_id INTEGER
        )
    """)
    for stmt in [
        "ALTER TABLE chat_history ADD COLUMN user_id INTEGER",
        "ALTER TABLE chat_history ADD COLUMN conversation_id INTEGER",
    ]:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            pass

    conn.commit()
    conn.close()


init_db()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def average_cost_for_provider(provider: str) -> float:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT AVG(estimated_cost_usd) FROM usage_logs WHERE provider = ? AND cache_hit = 0",
        (provider,),
    ).fetchone()
    conn.close()
    return row[0] if row and row[0] else 0.0005


def log_request(message, provider, routing_reason, input_tokens, output_tokens,
                 latency_ms, cache_hit=False, user_id=None):
    if cache_hit:
        cost = 0.0
        cost_saved = average_cost_for_provider(provider)
    else:
        rates = COST_PER_1K_TOKENS.get(provider, {"input": 0, "output": 0})
        cost = (input_tokens / 1000 * rates["input"]) + (output_tokens / 1000 * rates["output"])
        cost_saved = 0.0

    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        INSERT INTO usage_logs
        (timestamp, message, provider, routing_reason, input_tokens, output_tokens,
         latency_ms, estimated_cost_usd, cache_hit, cost_saved_usd, user_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(),
            message, provider, routing_reason, input_tokens, output_tokens,
            latency_ms, round(cost, 8), int(cache_hit), round(cost_saved, 8), user_id,
        ),
    )
    conn.commit()
    conn.close()
    return round(cost, 8)


def save_message(role: str, content: str, conversation_id: int, provider: str = None, user_id: int = None):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO chat_history (role, content, provider, timestamp, user_id, conversation_id) VALUES (?, ?, ?, ?, ?, ?)",
        (role, content, provider, datetime.now(timezone.utc).isoformat(), user_id, conversation_id),
    )
    conn.execute(
        "UPDATE conversations SET updated_at = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), conversation_id),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def hash_password(password: str, salt: bytes = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_bytes(16)
    pwd_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000)
    return pwd_hash.hex(), salt.hex()


def verify_password(password: str, stored_hash: str, stored_salt: str) -> bool:
    salt = bytes.fromhex(stored_salt)
    pwd_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000)
    return pwd_hash.hex() == stored_hash


def create_token(user_id: int, email: str, username: str) -> str:
    payload = {
        "sub": str(user_id),
        "email": email,
        "username": username,
        "exp": datetime.now(timezone.utc) + timedelta(days=7),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


# ---------------------------------------------------------------------------
# Email OTP verification
# ---------------------------------------------------------------------------

def generate_otp() -> str:
    return "".join(str(random.randint(0, 9)) for _ in range(OTP_LENGTH))


def hash_otp(otp: str) -> str:
    return hashlib.sha256(otp.encode()).hexdigest()


def send_email(to_email: str, subject: str, body: str):
    if not EMAIL_SENDING_ENABLED:
        raise RuntimeError(
            "Email verification is not configured. Set SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD, and SMTP_FROM in notepad.env."
        )

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = to_email

    try:
        if SMTP_USE_SSL:
            server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)

        with server:
            server.ehlo()
            if SMTP_USE_STARTTLS and not SMTP_USE_SSL:
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, [to_email], msg.as_string())
    except Exception as exc:
        raise RuntimeError(f"Failed to send verification email: {exc}") from exc


def create_and_send_otp(email: str, purpose: str) -> Optional[str]:
    """Creates a fresh OTP for (email, purpose), invalidating older unused
    ones, and emails it. Returns an error message string, or None on success."""
    conn = sqlite3.connect(DB_PATH)
    last = conn.execute(
        "SELECT created_at FROM email_otps WHERE email = ? AND purpose = ? ORDER BY id DESC LIMIT 1",
        (email, purpose),
    ).fetchone()
    if last:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last[0])).total_seconds()
        if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
            conn.close()
            return f"Please wait {int(OTP_RESEND_COOLDOWN_SECONDS - elapsed)}s before requesting another code."

    otp = generate_otp()
    now = datetime.now(timezone.utc)
    conn.execute("DELETE FROM email_otps WHERE email = ? AND purpose = ?", (email, purpose))
    conn.execute(
        "INSERT INTO email_otps (email, purpose, otp_hash, attempts, created_at, expires_at) VALUES (?, ?, ?, 0, ?, ?)",
        (email, purpose, hash_otp(otp), now.isoformat(), (now + timedelta(minutes=OTP_TTL_MINUTES)).isoformat()),
    )
    conn.commit()
    conn.close()

    try:
        send_email(
            email,
            "Your Hybrid LLM Gateway verification code",
            f"Your verification code is {otp}\n\nIt expires in {OTP_TTL_MINUTES} minutes. "
            f"If you didn't request this, you can ignore this email.",
        )
    except Exception as exc:
        cleanup = sqlite3.connect(DB_PATH)
        cleanup.execute("DELETE FROM email_otps WHERE email = ? AND purpose = ?", (email, purpose))
        cleanup.commit()
        cleanup.close()
        return str(exc)

    return None


def check_otp(email: str, purpose: str, submitted_otp: str) -> Optional[str]:
    """Validates a submitted OTP. Returns an error message string on
    failure, or None on success (and consumes the OTP)."""
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT id, otp_hash, attempts, expires_at FROM email_otps WHERE email = ? AND purpose = ? ORDER BY id DESC LIMIT 1",
        (email, purpose),
    ).fetchone()

    if not row:
        conn.close()
        return "No verification code found for this email. Request a new one."

    otp_id, otp_hash, attempts, expires_at = row
    if attempts >= OTP_MAX_ATTEMPTS:
        conn.close()
        return "Too many incorrect attempts. Request a new code."
    if datetime.now(timezone.utc) > datetime.fromisoformat(expires_at):
        conn.close()
        return "That code has expired. Request a new one."

    if hash_otp(submitted_otp.strip()) != otp_hash:
        conn.execute("UPDATE email_otps SET attempts = attempts + 1 WHERE id = ?", (otp_id,))
        conn.commit()
        conn.close()
        return "Incorrect code. Please try again."

    conn.execute("DELETE FROM email_otps WHERE id = ?", (otp_id,))
    conn.commit()
    conn.close()
    return None


def get_current_user(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not logged in.")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Session expired, please log in again.")
    return {"id": int(payload["sub"]), "email": payload["email"], "username": payload.get("username")}


def get_current_user_optional(authorization: str = Header(None)):
    """Same as get_current_user, but returns None instead of raising when
    there's no/invalid token. Lets analytics endpoints work for a logged-out
    landing-page visitor (global stats) and scope down for a logged-in user."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    return {"id": int(payload["sub"]), "email": payload["email"], "username": payload.get("username")}


EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def validate_email(email: str) -> Optional[str]:
    if not email or not EMAIL_PATTERN.match(email.strip()):
        return "Please enter a valid email address."
    return None


def validate_password(password: str) -> Optional[str]:
    if not password or len(password) < 8:
        return "Password must be at least 8 characters."
    if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
        return "Password must contain at least one letter and one number."
    return None


class AuthRequest(BaseModel):
    email: str
    password: str
    username: Optional[str] = None


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------

def make_title(message: str) -> str:
    title = message.strip().replace("\n", " ")
    return (title[:40] + "…") if len(title) > 40 else title


def create_conversation(user_id: int, title: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.execute(
        "INSERT INTO conversations (user_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (user_id, title, now, now),
    )
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return new_id


def conversation_belongs_to(conversation_id: int, user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT user_id FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    conn.close()
    return bool(row) and row[0] == user_id


# ---------------------------------------------------------------------------
# Semantic cache
# ---------------------------------------------------------------------------

def get_embedding(text: str) -> list[float]:
    result = gemini_client.models.embed_content(
        model="gemini-embedding-001",
        contents=text,
        config=types.EmbedContentConfig(task_type="SEMANTIC_SIMILARITY"),
    )
    return result.embeddings[0].values


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def find_cache_match(embedding: list[float]):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT message, embedding, response, provider FROM semantic_cache").fetchall()
    conn.close()

    if not rows:
        return None

    best = None
    best_score = -1
    for _, emb_json, response, provider in rows:
        cached_embedding = json.loads(emb_json)
        score = cosine_similarity(embedding, cached_embedding)
        if score > best_score:
            best_score = score
            best = (response, provider, score)

    is_hit = best_score >= CACHE_SIMILARITY_THRESHOLD
    return (*best, is_hit)


def store_in_cache(message: str, embedding: list[float], response: str, provider: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO semantic_cache (message, embedding, response, provider, created_at) VALUES (?, ?, ?, ?, ?)",
        (message, json.dumps(embedding), response, provider, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Smart router
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    provider: str = "auto"
    conversation_id: Optional[int] = None


CODE_SIGNAL_WORDS = [
    "code", "python", "javascript", "function", "bug", "error",
    "debug", "script", "compile", "syntax", "class ", "def ", "```",
]


def route_message(message: str) -> tuple[str, str]:
    lower = message.lower()
    if any(word in lower for word in CODE_SIGNAL_WORDS):
        return "groq", "looks like a code-related question, Groq is fast and code-capable"
    if len(message) > 200:
        return "gemini", "long/complex message, Gemini handles extended context well"
    return "groq", "short general question, routed to the fastest option"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def read_root():
    return {"message": "Hello! Your backend is alive."}


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "gemini_key_loaded": bool(GEMINI_API_KEY),
        "groq_key_loaded": bool(GROQ_API_KEY),
        "email_sending_configured": EMAIL_SENDING_ENABLED,
    }


@app.post("/auth/register")
def register(request: AuthRequest):
    email = request.email.strip().lower()

    email_error = validate_email(email)
    if email_error:
        return {"error": email_error}

    password_error = validate_password(request.password)
    if password_error:
        return {"error": password_error}

    username = (request.username or "").strip() or email.split("@")[0]
    if len(username) < 3:
        return {"error": "Username must be at least 3 characters."}
    if not re.match(r"^[A-Za-z0-9_.\-]+$", username):
        return {"error": "Username can only contain letters, numbers, underscores, dots, and hyphens."}

    conn = sqlite3.connect(DB_PATH)
    existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if existing:
        conn.close()
        return {"error": "An account with that email already exists."}
    existing_username = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if existing_username:
        conn.close()
        return {"error": "That username is already taken."}

    pwd_hash, salt = hash_password(request.password)
    conn.execute(
        "INSERT INTO users (email, username, password_hash, salt, created_at, email_verified) VALUES (?, ?, ?, ?, ?, 0)",
        (email, username, pwd_hash, salt, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()

    otp_error = create_and_send_otp(email, "verify")
    if otp_error:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM users WHERE email = ?", (email,))
        conn.commit()
        conn.close()
        return {"error": otp_error}

    return {"requires_verification": True, "email": email, "username": username}


class OtpRequest(BaseModel):
    email: str
    otp: str


class ResendOtpRequest(BaseModel):
    email: str


@app.post("/auth/verify-otp")
def verify_otp(request: OtpRequest):
    email = request.email.strip().lower()
    error = check_otp(email, "verify", request.otp)
    if error:
        return {"error": error}

    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET email_verified = 1 WHERE email = ?", (email,))
    conn.commit()
    row = conn.execute("SELECT id, username FROM users WHERE email = ?", (email,)).fetchone()
    conn.close()

    if not row:
        return {"error": "Account not found."}

    user_id, username = row
    token = create_token(user_id, email, username)
    return {"token": token, "email": email, "username": username}


@app.post("/auth/resend-otp")
def resend_otp(request: ResendOtpRequest):
    email = request.email.strip().lower()
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT email_verified FROM users WHERE email = ?", (email,)).fetchone()
    conn.close()

    if not row:
        return {"error": "No account found with that email."}
    if row[0]:
        return {"error": "This email is already verified. Try logging in."}

    otp_error = create_and_send_otp(email, "verify")
    if otp_error:
        return {"error": otp_error}
    return {"status": "sent"}


@app.post("/auth/login")
def login(request: AuthRequest):
    email = request.email.strip().lower()
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT id, password_hash, salt, username, email_verified FROM users WHERE email = ?", (email,)
    ).fetchone()
    conn.close()

    if not row or not verify_password(request.password, row[1], row[2]):
        return {"error": "Invalid email or password."}

    if not row[4]:
        otp_error = create_and_send_otp(email, "verify")
        return {
            "error": "Please verify your email before logging in. We've sent a new code." if not otp_error
                     else f"Please verify your email before logging in. {otp_error}",
            "requires_verification": True,
            "email": email,
        }

    username = row[3] or email.split("@")[0]
    token = create_token(row[0], email, username)
    return {"token": token, "email": email, "username": username}


@app.get("/logs")
def get_logs(limit: int = 20, current_user: Optional[dict] = Depends(get_current_user_optional)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if current_user:
        rows = conn.execute(
            "SELECT * FROM usage_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (current_user["id"], limit),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM usage_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return {"logs": [dict(row) for row in rows], "scoped_to_user": bool(current_user)}


@app.get("/cache/stats")
def cache_stats(current_user: Optional[dict] = Depends(get_current_user_optional)):
    conn = sqlite3.connect(DB_PATH)
    user_filter = " AND user_id = ?" if current_user else ""
    params = (current_user["id"],) if current_user else ()

    total_cached = conn.execute("SELECT COUNT(*) FROM semantic_cache").fetchone()[0]
    hits = conn.execute(
        f"SELECT COUNT(*) FROM usage_logs WHERE cache_hit = 1{user_filter}", params
    ).fetchone()[0]
    misses = conn.execute(
        f"SELECT COUNT(*) FROM usage_logs WHERE cache_hit = 0{user_filter}", params
    ).fetchone()[0]
    saved = conn.execute(
        f"SELECT SUM(cost_saved_usd) FROM usage_logs WHERE cache_hit = 1{user_filter}", params
    ).fetchone()[0] or 0
    conn.close()
    total = hits + misses
    return {
        "cached_entries": total_cached,
        "cache_hits": hits,
        "cache_misses": misses,
        "hit_rate_percent": round((hits / total * 100), 1) if total else 0,
        "total_saved_usd": round(saved, 6),
        "scoped_to_user": bool(current_user),
    }


@app.get("/conversations")
def list_conversations(current_user: dict = Depends(get_current_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, title, updated_at, pinned FROM conversations WHERE user_id = ? ORDER BY pinned DESC, updated_at DESC",
        (current_user["id"],),
    ).fetchall()
    conn.close()
    return {"conversations": [dict(row) for row in rows]}


class ConversationUpdate(BaseModel):
    title: Optional[str] = None
    pinned: Optional[bool] = None


@app.put("/conversations/{conversation_id}")
def update_conversation(conversation_id: int, request: ConversationUpdate,
                         current_user: dict = Depends(get_current_user)):
    if not conversation_belongs_to(conversation_id, current_user["id"]):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conn = sqlite3.connect(DB_PATH)
    if request.title is not None:
        conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (request.title.strip()[:60], conversation_id))
    if request.pinned is not None:
        conn.execute("UPDATE conversations SET pinned = ? WHERE id = ?", (int(request.pinned), conversation_id))
    conn.commit()
    conn.close()
    return {"status": "updated"}


@app.post("/conversations")
def new_conversation(current_user: dict = Depends(get_current_user)):
    conv_id = create_conversation(current_user["id"], "New chat")
    return {"id": conv_id, "title": "New chat"}


@app.get("/conversations/{conversation_id}/messages")
def get_conversation_messages(conversation_id: int, current_user: dict = Depends(get_current_user)):
    if not conversation_belongs_to(conversation_id, current_user["id"]):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT role, content, provider, timestamp FROM chat_history WHERE conversation_id = ? ORDER BY id ASC",
        (conversation_id,),
    ).fetchall()
    conn.close()
    return {"messages": [dict(row) for row in rows]}


@app.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: int, current_user: dict = Depends(get_current_user)):
    if not conversation_belongs_to(conversation_id, current_user["id"]):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM chat_history WHERE conversation_id = ?", (conversation_id,))
    conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@app.post("/chat")
def chat(request: ChatRequest, current_user: dict = Depends(get_current_user)):
    start_time = time.time()

    # Figure out which conversation this message belongs to. If none was
    # given, this is the start of a brand new conversation.
    conversation_id = request.conversation_id
    is_new_conversation = False
    if not conversation_id or not conversation_belongs_to(conversation_id, current_user["id"]):
        conversation_id = create_conversation(current_user["id"], make_title(request.message))
        is_new_conversation = True

    save_message("user", request.message, conversation_id, user_id=current_user["id"])

    # --- Step 1: check the semantic cache first (needs Gemini for embeddings) ---
    closest_similarity = None
    embedding = None
    if gemini_client:
        embedding = get_embedding(request.message)
        cache_match = find_cache_match(embedding)
        if cache_match:
            reply, cached_provider, similarity, is_hit = cache_match
            closest_similarity = round(similarity, 3)
            if is_hit:
                latency_ms = int((time.time() - start_time) * 1000)
                log_request(request.message, cached_provider, "served from semantic cache",
                            0, 0, latency_ms, cache_hit=True, user_id=current_user["id"])
                save_message("assistant", reply, conversation_id, cached_provider, user_id=current_user["id"])
                return {
                    "reply": reply,
                    "provider": cached_provider,
                    "routing_reason": f"semantic cache hit ({closest_similarity} similarity)",
                    "cache_hit": True,
                    "latency_ms": latency_ms,
                    "estimated_cost_usd": 0,
                    "conversation_id": conversation_id,
                    "is_new_conversation": is_new_conversation,
                }

    # --- Step 2: no cache match, route to a real provider ---
    provider = request.provider
    reason = "manually selected"
    if provider == "auto":
        provider, reason = route_message(request.message)

    if provider == "groq":
        if not groq_client:
            return {"error": "No GROQ_API_KEY found in notepad.env."}
        completion = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": request.message}],
        )
        reply_text = completion.choices[0].message.content
        input_tokens = completion.usage.prompt_tokens
        output_tokens = completion.usage.completion_tokens
    else:
        provider = "gemini"
        if not gemini_client:
            return {"error": "No GEMINI_API_KEY found in notepad.env."}
        response = gemini_client.models.generate_content(
            model="gemini-3.5-flash",
            contents=request.message,
        )
        reply_text = response.text
        input_tokens = getattr(response.usage_metadata, "prompt_token_count", 0) or 0
        output_tokens = getattr(response.usage_metadata, "candidates_token_count", 0) or 0

    latency_ms = int((time.time() - start_time) * 1000)
    cost = log_request(request.message, provider, reason, input_tokens, output_tokens, latency_ms,
                        user_id=current_user["id"])
    save_message("assistant", reply_text, conversation_id, provider, user_id=current_user["id"])

    if embedding is not None:
        store_in_cache(request.message, embedding, reply_text, provider)

    return {
        "reply": reply_text,
        "provider": provider,
        "routing_reason": reason,
        "cache_hit": False,
        "closest_cache_similarity": closest_similarity,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "latency_ms": latency_ms,
        "estimated_cost_usd": cost,
        "conversation_id": conversation_id,
        "is_new_conversation": is_new_conversation,
    }
