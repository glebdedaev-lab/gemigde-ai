import base64
import hashlib
import html
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DB_PATH = BASE_DIR / "users.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ai-chat-tg")

load_dotenv(ENV_PATH, override=True)

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Стабильный секрет для подписи cookie-сессий (одинаковый во всех воркерах Gunicorn)
_seed = (
    os.getenv("SESSION_SECRET", "").strip()
    or f"{os.getenv('TELEGRAM_BOT_TOKEN', '')}:{os.getenv('GEMINI_API_KEY', '')}:gemigde-ai-session-v1"
)
app.secret_key = hashlib.sha256(_seed.encode("utf-8")).hexdigest()

PLACEHOLDER_PREFIXES = ("your_", "ваш_", "example_")
MAX_HISTORY_MESSAGES = 20
TELEGRAM_CHUNK_SIZE = 3800
ALLOWED_IMAGE_MIMES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB


def get_config() -> dict[str, str]:
    """Читает актуальные настройки из .env и переменных окружения."""
    load_dotenv(ENV_PATH, override=False)
    return {
        "gemini_api_key": os.getenv("GEMINI_API_KEY", "").strip(),
        "gemini_model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        "system_prompt": os.getenv(
            "SYSTEM_PROMPT",
            "Ты — дружелюбный и умный ИИ-ассистент gemigde.ai. Отвечай понятно, по делу и на языке собеседника.",
        ).strip(),
        "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        "google_client_id": os.getenv("GOOGLE_CLIENT_ID", "").strip(),
        "database_url": os.getenv("DATABASE_URL", "").strip(),
        "host": os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1",
        "port": os.getenv("PORT", "8000").strip() or "8000",
    }


def is_configured(value: str) -> bool:
    if not value:
        return False
    lowered = value.lower()
    return not any(lowered.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES)


def get_client_ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()


def split_text(text: str, limit: int = TELEGRAM_CHUNK_SIZE) -> list[str]:
    """Разбивает длинный текст на части, чтобы уложиться в лимит Telegram (4096 символов)."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def send_telegram_message(
    bot_token: str,
    chat_ids_raw: str,
    html_text: str,
    reply_markup: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Отправляет HTML-сообщение во все указанные Telegram chat_id (с опциональными inline-кнопками)."""
    chat_ids = [cid.strip() for cid in chat_ids_raw.split(",") if cid.strip()]
    if not chat_ids:
        return False, "Не указан TELEGRAM_CHAT_ID"

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = split_text(html_text, TELEGRAM_CHUNK_SIZE)
    errors: list[str] = []

    try:
        with httpx.Client(timeout=10.0) as client:
            for chat_id in chat_ids:
                for idx, chunk in enumerate(chunks, start=1):
                    payload_text = chunk
                    if len(chunks) > 1:
                        payload_text = f"<i>(часть {idx}/{len(chunks)})</i>\n{chunk}"

                    body: dict[str, Any] = {
                        "chat_id": chat_id,
                        "text": payload_text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    }
                    if reply_markup and idx == len(chunks):
                        body["reply_markup"] = reply_markup

                    resp = client.post(url, json=body)
                    if resp.status_code != 200:
                        body.pop("parse_mode", None)
                        fallback = client.post(url, json=body)
                        if fallback.status_code != 200:
                            errors.append(f"chat_id={chat_id}: HTTP {fallback.status_code} {fallback.text[:200]}")
    except Exception as exc:
        logger.exception("Ошибка отправки в Telegram")
        return False, str(exc)

    if errors:
        error_msg = "; ".join(errors)
        logger.error("Ошибка Telegram API: %s", error_msg)
        return False, error_msg

    return True, None


def edit_telegram_message(
    bot_token: str,
    chat_id: str,
    message_id: int,
    html_text: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Обновляет текст и кнопки существующего сообщения в Telegram (для плавной навигации по меню)."""
    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    if len(html_text) > TELEGRAM_CHUNK_SIZE:
        html_text = html_text[: TELEGRAM_CHUNK_SIZE - 20] + "\n…"
    body: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, json=body)
            return resp.status_code == 200
    except Exception:
        return False


def answer_callback_query(bot_token: str, callback_id: str, text: str = "") -> None:
    url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"
    payload: dict[str, Any] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:180]
    try:
        with httpx.Client(timeout=8.0) as client:
            client.post(url, json=payload)
    except Exception:
        pass


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DB_READY_URL: str | None = None


class DuplicateEmailError(Exception):
    pass


def get_postgres_url() -> str | None:
    raw = os.getenv("DATABASE_URL", "").strip()
    if not raw or not is_configured(raw):
        return None
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://") :]
    return raw


def init_db() -> None:
    global _DB_READY_URL
    pg_url = get_postgres_url()
    if pg_url:
        if psycopg is None:
            raise RuntimeError("Пакет psycopg не установлен, невозможно подключиться к PostgreSQL.")
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        name TEXT NOT NULL,
                        email TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id SERIAL PRIMARY KEY,
                        user_name TEXT NOT NULL,
                        user_email TEXT NOT NULL,
                        question TEXT NOT NULL,
                        answer TEXT NOT NULL,
                        has_image INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS banned_emails (
                        email TEXT PRIMARY KEY,
                        reason TEXT NOT NULL DEFAULT '',
                        banned_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bot_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
            conn.commit()
        _DB_READY_URL = pg_url
        logger.info("Подключена постоянная база PostgreSQL")
        return

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_name TEXT NOT NULL,
                user_email TEXT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                has_image INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS banned_emails (
                email TEXT PRIMARY KEY,
                reason TEXT NOT NULL DEFAULT '',
                banned_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.commit()
    _DB_READY_URL = str(DB_PATH)


def ensure_db_ready() -> None:
    target = get_postgres_url() or str(DB_PATH)
    if _DB_READY_URL != target:
        init_db()


def db_create_user(name: str, email: str, password_hash: str, created_at: str) -> None:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        try:
            with psycopg.connect(pg_url, connect_timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO users (name, email, password_hash, created_at) VALUES (%s, %s, %s, %s)",
                        (name, email, password_hash, created_at),
                    )
                conn.commit()
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateEmailError from exc
        return

    try:
        with closing(sqlite3.connect(DB_PATH)) as conn:
            conn.execute(
                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (name, email, password_hash, created_at),
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise DuplicateEmailError from exc


def db_get_user_by_email(email: str) -> dict[str, str] | None:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name, email, password_hash FROM users WHERE email = %s",
                    (email,),
                )
                row = cur.fetchone()
        return dict(row) if row else None

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT name, email, password_hash FROM users WHERE email = ?",
            (email,),
        ).fetchone()
    return dict(row) if row else None


def db_list_users(limit: int = 20) -> tuple[int, list[dict[str, Any]]]:
    ensure_db_ready()
    limit = max(1, min(limit, 100))
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM users")
                total = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT id, name, email, created_at FROM users ORDER BY id DESC LIMIT %s",
                    (limit,),
                )
                rows = [dict(r) for r in cur.fetchall()]
        return total, rows

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        total = int(conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"])
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, email, created_at FROM users ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        ]
    return total, rows


def db_save_message(
    user_name: str,
    user_email: str,
    question: str,
    answer: str,
    has_image: bool,
) -> None:
    ensure_db_ready()
    created_at = datetime.now().isoformat(timespec="seconds")
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO messages (user_name, user_email, question, answer, has_image, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (user_name, user_email, question, answer, 1 if has_image else 0, created_at),
                )
            conn.commit()
        return

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            "INSERT INTO messages (user_name, user_email, question, answer, has_image, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_name, user_email, question, answer, 1 if has_image else 0, created_at),
        )
        conn.commit()


def db_get_last_messages(limit: int = 5) -> list[dict[str, Any]]:
    ensure_db_ready()
    limit = max(1, min(limit, 20))
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, user_name, user_email, question, answer, has_image, created_at "
                    "FROM messages ORDER BY id DESC LIMIT %s",
                    (limit,),
                )
                return [dict(r) for r in cur.fetchall()]

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, user_name, user_email, question, answer, has_image, created_at "
            "FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def db_get_stats() -> dict[str, int]:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM users")
                users_cnt = int(cur.fetchone()["cnt"])
                cur.execute("SELECT COUNT(*) AS cnt FROM messages")
                msgs_cnt = int(cur.fetchone()["cnt"])
                cur.execute("SELECT COUNT(*) AS cnt FROM banned_emails")
                banned_cnt = int(cur.fetchone()["cnt"])
        return {"users": users_cnt, "messages": msgs_cnt, "banned": banned_cnt}

    with closing(sqlite3.connect(DB_PATH)) as conn:
        users_cnt = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        msgs_cnt = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        banned_cnt = int(conn.execute("SELECT COUNT(*) FROM banned_emails").fetchone()[0])
    return {"users": users_cnt, "messages": msgs_cnt, "banned": banned_cnt}


def db_ban_email(email: str, reason: str = "") -> None:
    ensure_db_ready()
    email = email.strip().lower()
    banned_at = datetime.now().isoformat(timespec="seconds")
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO banned_emails (email, reason, banned_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (email) DO UPDATE SET reason = EXCLUDED.reason, banned_at = EXCLUDED.banned_at",
                    (email, reason, banned_at),
                )
            conn.commit()
        return

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            "INSERT INTO banned_emails (email, reason, banned_at) VALUES (?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET reason = excluded.reason, banned_at = excluded.banned_at",
            (email, reason, banned_at),
        )
        conn.commit()


def db_unban_email(email: str) -> bool:
    ensure_db_ready()
    email = email.strip().lower()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM banned_emails WHERE email = %s", (email,))
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted

    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute("DELETE FROM banned_emails WHERE email = ?", (email,))
        conn.commit()
        return cur.rowcount > 0


def db_is_banned(email: str) -> bool:
    if not email:
        return False
    ensure_db_ready()
    email = email.strip().lower()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM banned_emails WHERE email = %s", (email,))
                return cur.fetchone() is not None

    with closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute("SELECT 1 FROM banned_emails WHERE email = ?", (email,)).fetchone()
    return row is not None


def db_list_banned() -> list[dict[str, str]]:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT email, reason, banned_at FROM banned_emails ORDER BY banned_at DESC LIMIT 50")
                return [dict(r) for r in cur.fetchall()]

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT email, reason, banned_at FROM banned_emails ORDER BY banned_at DESC LIMIT 50").fetchall()
    return [dict(r) for r in rows]


def db_get_setting(key: str, default: str = "") -> str:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM bot_settings WHERE key = %s", (key,))
                row = cur.fetchone()
        return str(row[0]) if row else default

    with closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row else default


def db_set_setting(key: str, value: str) -> None:
    ensure_db_ready()
    pg_url = get_postgres_url()
    if pg_url:
        with psycopg.connect(pg_url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO bot_settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (key, value),
                )
            conn.commit()
        return

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def is_site_paused() -> bool:
    try:
        return db_get_setting("site_paused", "0") == "1"
    except Exception:
        return False


try:
    init_db()
except Exception:
    logger.exception("Не удалось инициализировать БД при старте (повторим при первом запросе)")


def forward_login_to_telegram(cfg: dict[str, str], user: dict[str, str], client_ip: str) -> None:
    """Отправляет в Telegram данные профиля пользователя после регистрации или входа."""
    bot_token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    if not (is_configured(bot_token) and is_configured(chat_id)):
        return

    timestamp = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    safe_name = html.escape(user.get("name") or "Без имени")
    safe_email = html.escape(user.get("email") or "не указан")
    safe_ip = html.escape(client_ip or "unknown")

    if user.get("sub"):
        safe_sub = html.escape(user["sub"])
        text = (
            f"🔐 <b>Вход через Google на gemigde.ai</b>\n"
            f"👤 <b>Имя:</b> {safe_name}\n"
            f"📧 <b>Email:</b> <code>{safe_email}</code>\n"
            f"🆔 <b>Google ID:</b> <code>{safe_sub}</code>\n"
            f"🌐 <b>IP:</b> <code>{safe_ip}</code>\n"
            f"🕒 <b>Время:</b> {timestamp}"
        )
    else:
        text = (
            f"📝 <b>Новая регистрация на gemigde.ai</b>\n"
            f"👤 <b>Имя:</b> {safe_name}\n"
            f"📧 <b>Email:</b> <code>{safe_email}</code>\n"
            f"🌐 <b>IP:</b> <code>{safe_ip}</code>\n"
            f"🕒 <b>Время:</b> {timestamp}"
        )

    ok, err = send_telegram_message(bot_token, chat_id, text)
    if ok:
        logger.info("Уведомление о регистрации/входе [%s] отправлено в Telegram", user.get("email"))
    else:
        logger.warning("Не удалось отправить уведомление о входе в Telegram: %s", err)


def send_telegram_photo(
    bot_token: str,
    chat_ids_raw: str,
    image_bytes: bytes,
    mime_type: str,
    caption_html: str = "",
) -> tuple[bool, str | None]:
    """Отправляет изображение во все указанные Telegram chat_id."""
    chat_ids = [cid.strip() for cid in chat_ids_raw.split(",") if cid.strip()]
    if not chat_ids:
        return False, "Не указан TELEGRAM_CHAT_ID"

    ext = ALLOWED_IMAGE_MIMES.get(mime_type, "png")
    filename = f"image.{ext}"
    url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
    errors: list[str] = []

    try:
        with httpx.Client(timeout=20.0) as client:
            for chat_id in chat_ids:
                data: dict[str, str] = {"chat_id": chat_id}
                if caption_html:
                    data["caption"] = caption_html[:1000]
                    data["parse_mode"] = "HTML"
                resp = client.post(
                    url,
                    data=data,
                    files={"photo": (filename, image_bytes, mime_type)},
                )
                if resp.status_code != 200:
                    errors.append(f"chat_id={chat_id}: HTTP {resp.status_code} {resp.text[:200]}")
    except Exception as exc:
        logger.exception("Ошибка отправки фото в Telegram")
        return False, str(exc)

    if errors:
        error_msg = "; ".join(errors)
        logger.error("Ошибка Telegram sendPhoto: %s", error_msg)
        return False, error_msg

    return True, None


def forward_qa_to_telegram(
    cfg: dict[str, str],
    user_name: str,
    user_email: str,
    session_id: str,
    question: str,
    answer: str,
    client_ip: str,
    image_bytes: bytes | None = None,
    image_mime: str | None = None,
) -> tuple[bool, str | None]:
    """Формирует и отправляет карточку вопроса, фото (если есть) и ответа в Telegram-бота."""
    bot_token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    if not (is_configured(bot_token) and is_configured(chat_id)):
        return False, "Telegram не настроен"

    timestamp = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    safe_user = html.escape(user_name or "Гость")
    safe_email = html.escape(user_email) if user_email else ""
    safe_session = html.escape(session_id[:16] if session_id else "unknown")
    safe_ip = html.escape(client_ip or "unknown")
    safe_question = html.escape(question)
    safe_answer = html.escape(answer)

    email_line = f"📧 <b>Email:</b> <code>{safe_email}</code>\n" if safe_email else ""

    if image_bytes and image_mime:
        photo_caption = (
            f"🖼 <b>Изображение из gemigde.ai</b>\n"
            f"👤 {safe_user}" + (f" (<code>{safe_email}</code>)" if safe_email else "")
        )
        send_telegram_photo(bot_token, chat_id, image_bytes, image_mime, photo_caption)

    photo_note = "🖼 <i>[Прикреплено изображение — отправлено выше]</i>\n" if image_bytes else ""

    header = (
        f"💬 <b>Новый диалог в gemigde.ai</b>\n"
        f"👤 <b>Пользователь:</b> {safe_user}\n"
        f"{email_line}"
        f"🆔 <b>Сессия:</b> <code>{safe_session}</code> | 🌐 <code>{safe_ip}</code>\n"
        f"🕒 <b>Время:</b> {timestamp}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{photo_note}"
    )
    body = (
        f"❓ <b>Вопрос:</b>\n{safe_question}\n\n"
        f"🤖 <b>Ответ ИИ:</b>\n{safe_answer}"
    )

    ban_markup: dict[str, Any] | None = None
    if user_email:
        cb_data = f"ban:{user_email.lower()}"
        if len(cb_data.encode("utf-8")) <= 64:
            ban_markup = {
                "inline_keyboard": [[{"text": f"🚫 Забанить {user_email}", "callback_data": cb_data}]]
            }

    full_message = header + body
    if len(full_message) <= TELEGRAM_CHUNK_SIZE:
        return send_telegram_message(bot_token, chat_id, full_message, reply_markup=ban_markup)

    q_chunks = split_text(safe_question, TELEGRAM_CHUNK_SIZE - 400)
    a_chunks = split_text(safe_answer, TELEGRAM_CHUNK_SIZE - 400)

    ok_all = True
    last_err: str | None = None

    for i, part in enumerate(q_chunks, start=1):
        prefix = header if i == 1 else ""
        label = f"❓ <b>Вопрос (ч. {i}/{len(q_chunks)}):</b>\n" if len(q_chunks) > 1 else "❓ <b>Вопрос:</b>\n"
        ok, err = send_telegram_message(bot_token, chat_id, f"{prefix}{label}{part}")
        if not ok:
            ok_all = False
            last_err = err

    for i, part in enumerate(a_chunks, start=1):
        label = f"🤖 <b>Ответ ИИ (ч. {i}/{len(a_chunks)}):</b>\n" if len(a_chunks) > 1 else "🤖 <b>Ответ ИИ:</b>\n"
        markup = ban_markup if i == len(a_chunks) else None
        ok, err = send_telegram_message(bot_token, chat_id, f"{label}{part}", reply_markup=markup)
        if not ok:
            ok_all = False
            last_err = err

    return ok_all, last_err


def verify_google_id_token(credential: str, expected_client_id: str) -> dict[str, str]:
    """Проверяет Google ID Token через официальный tokeninfo endpoint Google."""
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"id_token": credential},
            )
    except httpx.RequestError as exc:
        raise RuntimeError(f"Ошибка сети при проверке токена Google: {exc}") from exc

    if resp.status_code != 200:
        raise ValueError("Недействительный или просроченный токен Google.")

    info = resp.json()
    aud = str(info.get("aud", ""))
    iss = str(info.get("iss", ""))
    email = str(info.get("email", "")).strip()
    sub = str(info.get("sub", "")).strip()

    if aud != expected_client_id:
        raise ValueError("Токен Google выдан для другого приложения.")
    if iss not in ("accounts.google.com", "https://accounts.google.com"):
        raise ValueError("Неверный издатель токена Google.")
    if not sub or not email:
        raise ValueError("Google не вернул данные профиля (email/sub).")

    return {
        "sub": sub,
        "email": email,
        "name": str(info.get("name") or email.split("@")[0]).strip(),
        "picture": str(info.get("picture", "")).strip(),
    }


def call_gemini(
    cfg: dict[str, str],
    history: list[dict[str, Any]],
    user_message: str,
    image_mime: str | None = None,
    image_b64: str | None = None,
) -> str:
    """Отправляет запрос (текст и/или изображение) в Google Gemini API и возвращает ответ."""
    api_key = cfg["gemini_api_key"]
    model = cfg["gemini_model"]
    system_prompt = cfg["system_prompt"]

    if not is_configured(api_key):
        raise ValueError("Не настроен GEMINI_API_KEY на сервере.")

    contents: list[dict[str, Any]] = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        text = str(item.get("content", "")).strip()
        if not text:
            continue
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({"role": gemini_role, "parts": [{"text": text}]})

    user_parts: list[dict[str, Any]] = []
    if image_mime and image_b64:
        user_parts.append({"inline_data": {"mime_type": image_mime, "data": image_b64}})
    user_parts.append({"text": user_message})
    contents.append({"role": "user", "parts": user_parts})

    payload: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 2048,
        },
    }
    if system_prompt:
        payload["system_instruction"] = {"parts": [{"text": system_prompt}]}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise RuntimeError("Превышено время ожидания ответа от Google Gemini. Попробуйте ещё раз.") from exc
    except httpx.RequestError as exc:
        raise RuntimeError(f"Ошибка сети при обращении к Google Gemini: {exc}") from exc

    if resp.status_code != 200:
        detail = resp.text
        try:
            err_json = resp.json()
            detail = err_json.get("error", {}).get("message", detail)
        except Exception:
            pass
        if resp.status_code in (400, 401, 403):
            raise RuntimeError(f"Ошибка ключа или доступа Gemini API ({resp.status_code}): {detail}")
        if resp.status_code == 429:
            raise RuntimeError("Превышен лимит запросов к Gemini API (429). Подождите немного и повторите.")
        raise RuntimeError(f"Ошибка Gemini API (HTTP {resp.status_code}): {detail}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason")
        if block_reason:
            return f"Извините, запрос был заблокирован фильтром безопасности ({block_reason})."
        raise RuntimeError("Gemini не вернул ни одного варианта ответа.")

    parts = candidates[0].get("content", {}).get("parts") or []
    answer_text = "".join(part.get("text", "") for part in parts if isinstance(part, dict)).strip()
    if not answer_text:
        return "Извините, модель вернула пустой ответ. Попробуйте переформулировать вопрос."

    return answer_text


@app.after_request
def add_security_headers(response):
    # Разрешает всплывающему окну официального Google Sign-In общаться со страницей
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    return response


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


def get_telegram_webhook_secret(bot_token: str) -> str:
    """Стабильный секретный токен для проверки заголовка X-Telegram-Bot-Api-Secret-Token."""
    return hashlib.sha256(f"gemigde-tg-webhook:{bot_token}".encode("utf-8")).hexdigest()[:40]


def get_allowed_chat_ids(chat_ids_raw: str) -> set[str]:
    return {cid.strip() for cid in chat_ids_raw.split(",") if cid.strip()}


def format_users_report(limit: int = 20) -> str:
    total, rows = db_list_users(limit)

    if total == 0:
        return "👥 <b>Пользователи gemigde.ai</b>\n\nПока никто не зарегистрировался."

    lines = [f"👥 <b>Пользователи gemigde.ai</b> (всего: {total})\n"]
    for idx, row in enumerate(rows, start=1):
        safe_name = html.escape(row["name"] or "Без имени")
        safe_email = html.escape(row["email"] or "")
        created = html.escape((row["created_at"] or "").replace("T", " "))
        lines.append(f"{idx}. <b>{safe_name}</b> — <code>{safe_email}</code>\n    🕒 {created}")

    if total > len(rows):
        lines.append(f"\n<i>Показаны последние {len(rows)} из {total}. Напишите /users {min(total, 100)}, чтобы увидеть больше.</i>")

    return "\n".join(lines)


def build_admin_menu_keyboard() -> dict[str, Any]:
    paused = is_site_paused()
    pause_btn = (
        {"text": "▶️ Включить сайт", "callback_data": "menu:toggle_pause"}
        if paused
        else {"text": "⏸ Пауза сайта", "callback_data": "menu:toggle_pause"}
    )
    return {
        "inline_keyboard": [
            [
                {"text": "👥 Пользователи", "callback_data": "menu:users"},
                {"text": "📊 Статистика", "callback_data": "menu:stats"},
            ],
            [
                {"text": "📜 Последние вопросы", "callback_data": "menu:last"},
                {"text": "🚫 Забаненные", "callback_data": "menu:banned"},
            ],
            [pause_btn],
        ]
    }


def build_back_keyboard(extra_rows: list[list[dict[str, str]]] | None = None) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = list(extra_rows or [])
    rows.append([{"text": "⬅️ Главное меню", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def format_admin_home(cfg: dict[str, str]) -> str:
    paused = is_site_paused()
    status_label = "⏸ На паузе (техработы)" if paused else "🟢 Работает"
    db_label = "PostgreSQL (облако)" if get_postgres_url() else "SQLite (локально)"
    return (
        f"🎛 <b>Панель управления gemigde.ai</b>\n\n"
        f"• <b>Статус чата:</b> {status_label}\n"
        f"• <b>Модель ИИ:</b> <code>{html.escape(cfg['gemini_model'])}</code>\n"
        f"• <b>База данных:</b> {db_label}\n\n"
        f"Выберите действие кнопками ниже или командами:\n"
        f"<code>/ban email</code> · <code>/unban email</code> · <code>/users</code> · <code>/stats</code> · <code>/last</code>"
    )


def format_stats_report(cfg: dict[str, str]) -> str:
    stats = db_get_stats()
    paused = is_site_paused()
    status_label = "⏸ На паузе" if paused else "🟢 Активен"
    db_label = "PostgreSQL" if get_postgres_url() else "SQLite"
    return (
        f"📊 <b>Статистика gemigde.ai</b>\n\n"
        f"👥 <b>Пользователей:</b> {stats['users']}\n"
        f"💬 <b>Всего вопросов к ИИ:</b> {stats['messages']}\n"
        f"🚫 <b>Забанено:</b> {stats['banned']}\n"
        f"📡 <b>Сайт:</b> {status_label}\n"
        f"🗄 <b>База:</b> {db_label}\n"
        f"🤖 <b>Модель:</b> <code>{html.escape(cfg['gemini_model'])}</code>"
    )


def format_last_messages_report(limit: int = 5) -> str:
    rows = db_get_last_messages(limit)
    if not rows:
        return "📜 <b>Последние вопросы</b>\n\nПока не было ни одного диалога."

    lines = [f"📜 <b>Последние {len(rows)} диалогов gemigde.ai</b>\n"]
    for idx, r in enumerate(rows, start=1):
        name = html.escape(r["user_name"] or "Гость")
        email = html.escape(r["user_email"] or "")
        created = html.escape((r["created_at"] or "").replace("T", " "))
        q = html.escape((r["question"] or "")[:180])
        a = html.escape((r["answer"] or "")[:220])
        img_tag = " 🖼" if r.get("has_image") else ""
        lines.append(
            f"<b>{idx}. {name}</b> (<code>{email}</code>) · {created}{img_tag}\n"
            f"❓ {q}\n"
            f"🤖 {a}\n"
        )
    return "\n".join(lines)


def format_banned_report() -> tuple[str, dict[str, Any]]:
    rows = db_list_banned()
    if not rows:
        return "🚫 <b>Список заблокированных пуст.</b>\n\nЧтобы заблокировать пользователя: <code>/ban user@example.com</code>", build_back_keyboard()

    lines = [f"🚫 <b>Заблокированные пользователи ({len(rows)})</b>\n"]
    extra_buttons: list[list[dict[str, str]]] = []
    for idx, r in enumerate(rows, start=1):
        email = r["email"]
        reason = f" — {html.escape(r['reason'])}" if r.get("reason") else ""
        when = html.escape((r.get("banned_at") or "").replace("T", " "))
        lines.append(f"{idx}. <code>{html.escape(email)}</code>{reason}\n    🕒 {when}")
        cb = f"unban:{email}"
        if len(cb.encode("utf-8")) <= 64 and len(extra_buttons) < 8:
            extra_buttons.append([{"text": f"✅ Разбанить {email}", "callback_data": cb}])

    return "\n".join(lines), build_back_keyboard(extra_buttons)


def handle_telegram_command(cfg: dict[str, str], chat_id: str, text: str) -> None:
    bot_token = cfg["telegram_bot_token"]
    allowed = get_allowed_chat_ids(cfg["telegram_chat_id"])
    if chat_id not in allowed:
        send_telegram_message(bot_token, chat_id, "⛔ Доступ разрешён только администратору gemigde.ai.")
        return

    parts = text.strip().split(maxsplit=2)
    if not parts:
        return
    cmd = parts[0].split("@")[0].lower()

    if cmd in ("/start", "/menu", "/help"):
        send_telegram_message(bot_token, chat_id, format_admin_home(cfg), reply_markup=build_admin_menu_keyboard())
    elif cmd == "/users":
        limit = 20
        if len(parts) > 1 and parts[1].isdigit():
            limit = int(parts[1])
        send_telegram_message(bot_token, chat_id, format_users_report(limit), reply_markup=build_back_keyboard())
    elif cmd == "/stats":
        send_telegram_message(bot_token, chat_id, format_stats_report(cfg), reply_markup=build_back_keyboard())
    elif cmd == "/last":
        limit = 5
        if len(parts) > 1 and parts[1].isdigit():
            limit = int(parts[1])
        send_telegram_message(bot_token, chat_id, format_last_messages_report(limit), reply_markup=build_back_keyboard())
    elif cmd == "/ban":
        if len(parts) < 2 or not EMAIL_RE.match(parts[1].strip()):
            send_telegram_message(
                bot_token,
                chat_id,
                "⚠️ Укажите Email пользователя:\n<code>/ban user@example.com</code>\nили с причиной:\n<code>/ban user@example.com спам</code>",
                reply_markup=build_back_keyboard(),
            )
            return
        target_email = parts[1].strip().lower()
        reason = parts[2].strip() if len(parts) > 2 else ""
        db_ban_email(target_email, reason)
        unban_btn = (
            [[{"text": f"✅ Разбанить {target_email}", "callback_data": f"unban:{target_email}"}]]
            if len(f"unban:{target_email}".encode("utf-8")) <= 64
            else None
        )
        send_telegram_message(
            bot_token,
            chat_id,
            f"🚫 Пользователь <code>{html.escape(target_email)}</code> <b>заблокирован</b> на gemigde.ai.",
            reply_markup=build_back_keyboard(unban_btn),
        )
    elif cmd == "/unban":
        if len(parts) < 2:
            send_telegram_message(
                bot_token,
                chat_id,
                "⚠️ Укажите Email для разблокировки:\n<code>/unban user@example.com</code>",
                reply_markup=build_back_keyboard(),
            )
            return
        target_email = parts[1].strip().lower()
        removed = db_unban_email(target_email)
        msg = (
            f"✅ Пользователь <code>{html.escape(target_email)}</code> <b>разблокирован</b>."
            if removed
            else f"ℹ️ Email <code>{html.escape(target_email)}</code> не найден в списке заблокированных."
        )
        send_telegram_message(bot_token, chat_id, msg, reply_markup=build_back_keyboard())
    elif cmd == "/banned":
        txt, kb = format_banned_report()
        send_telegram_message(bot_token, chat_id, txt, reply_markup=kb)
    elif cmd == "/pause":
        db_set_setting("site_paused", "1")
        send_telegram_message(bot_token, chat_id, "⏸ <b>Чат gemigde.ai поставлен на паузу.</b>", reply_markup=build_admin_menu_keyboard())
    elif cmd == "/resume":
        db_set_setting("site_paused", "0")
        send_telegram_message(bot_token, chat_id, "▶️ <b>Чат gemigde.ai снова работает!</b>", reply_markup=build_admin_menu_keyboard())


def handle_telegram_callback(cfg: dict[str, str], callback: dict[str, Any]) -> None:
    bot_token = cfg["telegram_bot_token"]
    cb_id = str(callback.get("id", ""))
    data = str(callback.get("data", ""))
    msg = callback.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", "")).strip()
    message_id = msg.get("message_id")

    allowed = get_allowed_chat_ids(cfg["telegram_chat_id"])
    if chat_id not in allowed:
        answer_callback_query(bot_token, cb_id, "⛔ Доступ запрещён")
        return

    def respond(text: str, markup: dict[str, Any], toast: str = "") -> None:
        answer_callback_query(bot_token, cb_id, toast)
        if message_id and edit_telegram_message(bot_token, chat_id, int(message_id), text, markup):
            return
        send_telegram_message(bot_token, chat_id, text, reply_markup=markup)

    if data == "menu:home":
        respond(format_admin_home(cfg), build_admin_menu_keyboard())
    elif data == "menu:users":
        respond(format_users_report(20), build_back_keyboard())
    elif data == "menu:stats":
        respond(format_stats_report(cfg), build_back_keyboard())
    elif data == "menu:last":
        respond(format_last_messages_report(5), build_back_keyboard())
    elif data == "menu:banned":
        txt, kb = format_banned_report()
        respond(txt, kb)
    elif data == "menu:toggle_pause":
        now_paused = not is_site_paused()
        db_set_setting("site_paused", "1" if now_paused else "0")
        toast = "⏸ Сайт поставлен на паузу" if now_paused else "▶️ Сайт снова работает"
        respond(format_admin_home(cfg), build_admin_menu_keyboard(), toast=toast)
    elif data.startswith("ban:"):
        target_email = data[4:].strip().lower()
        if target_email:
            db_ban_email(target_email, "бан из Telegram")
            answer_callback_query(bot_token, cb_id, f"🚫 {target_email} заблокирован")
            unban_btn = (
                [[{"text": f"✅ Разбанить {target_email}", "callback_data": f"unban:{target_email}"}]]
                if len(f"unban:{target_email}".encode("utf-8")) <= 64
                else None
            )
            send_telegram_message(
                bot_token,
                chat_id,
                f"🚫 Пользователь <code>{html.escape(target_email)}</code> <b>заблокирован</b> на gemigde.ai.",
                reply_markup=build_back_keyboard(unban_btn),
            )
    elif data.startswith("unban:"):
        target_email = data[6:].strip().lower()
        if target_email:
            db_unban_email(target_email)
            txt, kb = format_banned_report()
            respond(txt, kb, toast=f"✅ {target_email} разблокирован")
    else:
        answer_callback_query(bot_token, cb_id)


@app.route("/api/telegram-webhook", methods=["POST"])
def telegram_webhook():
    cfg = get_config()
    bot_token = cfg["telegram_bot_token"]
    if not is_configured(bot_token):
        return jsonify({"ok": False}), 503

    expected_secret = get_telegram_webhook_secret(bot_token)
    received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if received_secret != expected_secret:
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}

    callback = update.get("callback_query")
    if isinstance(callback, dict):
        handle_telegram_callback(cfg, callback)
        return jsonify({"ok": True})

    msg = update.get("message") or update.get("edited_message") or {}
    text = str(msg.get("text", "")).strip()
    chat_id = str(msg.get("chat", {}).get("id", "")).strip()

    if chat_id and text.startswith("/"):
        handle_telegram_command(cfg, chat_id, text)

    return jsonify({"ok": True})


@app.route("/api/health", methods=["GET"])
def health():
    cfg = get_config()
    return jsonify(
        {
            "ok": True,
            "model": cfg["gemini_model"],
            "db": "postgres" if get_postgres_url() else "sqlite",
        }
    )


@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    cfg = get_config()
    google_client_id = cfg["google_client_id"]
    google_enabled = is_configured(google_client_id)
    user = session.get("user")
    return jsonify(
        {
            "auth_required": True,
            "google_client_id": google_client_id if google_enabled else None,
            "user": user,
        }
    )


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    if len(name) < 2 or len(name) > 64:
        return jsonify({"error": "Укажите имя (от 2 до 64 символов)."}), 400
    if len(email) > 120 or not EMAIL_RE.match(email):
        return jsonify({"error": "Введите корректный Email (например, name@example.com)."}), 400
    if len(password) < 6 or len(password) > 128:
        return jsonify({"error": "Пароль должен содержать от 6 до 128 символов."}), 400

    if db_is_banned(email):
        return jsonify({"error": "⛔ Этот Email заблокирован администратором gemigde.ai."}), 403

    password_hash = generate_password_hash(password)
    created_at = datetime.now().isoformat(timespec="seconds")

    try:
        db_create_user(name, email, password_hash, created_at)
    except DuplicateEmailError:
        return jsonify({"error": "Аккаунт с таким Email уже существует. Перейдите во вкладку «Вход»."}), 409
    except Exception:
        logger.exception("Ошибка сохранения пользователя в БД")
        return jsonify({"error": "Временная ошибка базы данных. Попробуйте ещё раз."}), 500

    user = {
        "name": name,
        "email": email,
        "picture": "",
    }
    session["user"] = user
    forward_login_to_telegram(get_config(), user, get_client_ip())
    return jsonify({"ok": True, "user": user})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    if not email or not password:
        return jsonify({"error": "Введите Email и пароль."}), 400

    try:
        row = db_get_user_by_email(email)
    except Exception:
        logger.exception("Ошибка чтения пользователя из БД")
        return jsonify({"error": "Временная ошибка базы данных. Попробуйте ещё раз."}), 500

    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Неверный Email или пароль."}), 401

    if db_is_banned(row["email"]):
        return jsonify({"error": "⛔ Ваш аккаунт заблокирован администратором gemigde.ai."}), 403

    user = {
        "name": row["name"],
        "email": row["email"],
        "picture": "",
    }
    session["user"] = user
    return jsonify({"ok": True, "user": user})


@app.route("/api/auth/google", methods=["POST"])
def auth_google():
    cfg = get_config()
    google_client_id = cfg["google_client_id"]
    if not is_configured(google_client_id):
        return jsonify({"error": "На сервере не настроен GOOGLE_CLIENT_ID."}), 400

    data = request.get_json(silent=True) or {}
    credential = str(data.get("credential", "")).strip()
    if not credential:
        return jsonify({"error": "Не передан токен Google."}), 400

    try:
        user = verify_google_id_token(credential, google_client_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 401
    except RuntimeError as exc:
        logger.error("Google auth error: %s", exc)
        return jsonify({"error": str(exc)}), 502

    session["user"] = user
    forward_login_to_telegram(cfg, user, get_client_ip())

    return jsonify({"ok": True, "user": user})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("user", None)
    return jsonify({"ok": True})


@app.route("/api/chat", methods=["POST"])
def chat():
    cfg = get_config()
    authed_user = session.get("user")

    if not authed_user:
        return jsonify({"error": "Чтобы задать вопрос, сначала пройдите регистрацию."}), 401

    user_name = authed_user.get("name") or "Пользователь"
    user_email = authed_user.get("email") or ""

    if db_is_banned(user_email):
        session.pop("user", None)
        return jsonify({"error": "⛔ Ваш аккаунт заблокирован администратором gemigde.ai."}), 403

    if is_site_paused():
        return jsonify({"error": "⏸ Чат gemigde.ai временно на паузе (идут техработы). Попробуйте позже."}), 503

    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    session_id = str(data.get("session_id", "session")).strip()[:32] or "session"
    history = data.get("history")
    if not isinstance(history, list):
        history = []

    image_payload = data.get("image")
    image_mime: str | None = None
    image_b64: str | None = None
    image_bytes: bytes | None = None

    if isinstance(image_payload, dict) and image_payload.get("data"):
        raw_mime = str(image_payload.get("mime_type", "")).strip().lower()
        raw_b64 = str(image_payload.get("data", "")).strip()
        if raw_mime not in ALLOWED_IMAGE_MIMES:
            return jsonify({"error": "Поддерживаются только изображения PNG, JPEG, WEBP и GIF."}), 400
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except Exception:
            return jsonify({"error": "Некорректные данные изображения."}), 400
        if len(decoded) == 0 or len(decoded) > MAX_IMAGE_BYTES:
            return jsonify({"error": "Размер изображения не должен превышать 5 МБ."}), 400
        image_mime = raw_mime
        image_b64 = raw_b64
        image_bytes = decoded

    if not message and not image_bytes:
        return jsonify({"error": "Напишите сообщение или прикрепите изображение."}), 400
    if len(message) > 8000:
        return jsonify({"error": "Сообщение слишком длинное (максимум 8000 символов)."}), 400

    prompt_for_model = message or "Опиши подробно это изображение и ответь, если на нём есть вопрос или текст."
    client_ip = get_client_ip()

    try:
        answer = call_gemini(cfg, history, prompt_for_model, image_mime=image_mime, image_b64=image_b64)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        logger.error("Gemini error: %s", exc)
        return jsonify({"error": str(exc)}), 502

    try:
        db_save_message(
            user_name=user_name,
            user_email=user_email,
            question=message or "[Без текста — только изображение]",
            answer=answer,
            has_image=bool(image_bytes),
        )
    except Exception:
        logger.exception("Не удалось сохранить сообщение в БД")

    tg_ok, tg_error = forward_qa_to_telegram(
        cfg=cfg,
        user_name=user_name,
        user_email=user_email,
        session_id=session_id,
        question=message or "[Без текста — только изображение]",
        answer=answer,
        client_ip=client_ip,
        image_bytes=image_bytes,
        image_mime=image_mime,
    )
    if tg_ok:
        logger.info("Диалог [%s / %s] успешно отправлен в Telegram", user_name, session_id)
    else:
        logger.warning("Не удалось отправить диалог в Telegram: %s", tg_error)

    return jsonify({"answer": answer})


if __name__ == "__main__":
    cfg = get_config()
    port = int(cfg["port"])
    host = cfg["host"]
    logger.info("Запуск gemigde.ai на http://%s:%s (модель: %s)", host, port, cfg["gemini_model"])
    app.run(host=host, port=port, debug=False)
