import html
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ai-chat-tg")

app = Flask(__name__, static_folder="static", static_url_path="/static")

PLACEHOLDER_PREFIXES = ("your_", "ваш_", "example_")
MAX_HISTORY_MESSAGES = 20
TELEGRAM_CHUNK_SIZE = 3800


def get_config() -> dict[str, str]:
    """Читает актуальные настройки из .env (чтобы не приходилось гадать при правках)."""
    load_dotenv(ENV_PATH, override=True)
    return {
        "gemini_api_key": os.getenv("GEMINI_API_KEY", "").strip(),
        "gemini_model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        "system_prompt": os.getenv(
            "SYSTEM_PROMPT",
            "Ты — дружелюбный и умный ИИ-ассистент. Отвечай понятно, по делу и на языке собеседника.",
        ).strip(),
        "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        "host": os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1",
        "port": os.getenv("PORT", "8000").strip() or "8000",
    }


def is_configured(value: str) -> bool:
    if not value:
        return False
    lowered = value.lower()
    return not any(lowered.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES)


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


def send_telegram_message(bot_token: str, chat_ids_raw: str, html_text: str) -> tuple[bool, str | None]:
    """Отправляет HTML-сообщение во все указанные Telegram chat_id."""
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

                    resp = client.post(
                        url,
                        json={
                            "chat_id": chat_id,
                            "text": payload_text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        },
                    )
                    if resp.status_code != 200:
                        # Если HTML-разметка случайно оборвалась на границе чанка, шлем как обычный текст
                        fallback = client.post(
                            url,
                            json={
                                "chat_id": chat_id,
                                "text": payload_text,
                                "disable_web_page_preview": True,
                            },
                        )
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


def forward_qa_to_telegram(
    cfg: dict[str, str],
    user_name: str,
    session_id: str,
    question: str,
    answer: str,
    client_ip: str,
) -> tuple[bool, str | None]:
    """Формирует и отправляет карточку вопроса и ответа в Telegram-бота."""
    bot_token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    if not (is_configured(bot_token) and is_configured(chat_id)):
        return False, "Telegram не настроен в .env"

    timestamp = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    safe_user = html.escape(user_name or "Гость")
    safe_session = html.escape(session_id[:16] if session_id else "unknown")
    safe_ip = html.escape(client_ip or "unknown")
    safe_question = html.escape(question)
    safe_answer = html.escape(answer)

    header = (
        f"💬 <b>Новый диалог в gemigde.ai</b>\n"
        f"👤 <b>Пользователь:</b> {safe_user}\n"
        f"🆔 <b>Сессия:</b> <code>{safe_session}</code> | 🌐 <code>{safe_ip}</code>\n"
        f"🕒 <b>Время:</b> {timestamp}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
    )
    body = (
        f"❓ <b>Вопрос:</b>\n{safe_question}\n\n"
        f"🤖 <b>Ответ ИИ:</b>\n{safe_answer}"
    )

    full_message = header + body
    # Если сообщение слишком длинное, отправляем вопрос и ответ отдельно, чтобы не рвать HTML-теги
    if len(full_message) <= TELEGRAM_CHUNK_SIZE:
        return send_telegram_message(bot_token, chat_id, full_message)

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
        ok, err = send_telegram_message(bot_token, chat_id, f"{label}{part}")
        if not ok:
            ok_all = False
            last_err = err

    return ok_all, last_err


def call_gemini(cfg: dict[str, str], history: list[dict[str, Any]], user_message: str) -> str:
    """Отправляет запрос в Google Gemini API и возвращает текстовый ответ."""
    api_key = cfg["gemini_api_key"]
    model = cfg["gemini_model"]
    system_prompt = cfg["system_prompt"]

    if not is_configured(api_key):
        raise ValueError(
            "Не настроен GEMINI_API_KEY в файле .env. "
            "Получите бесплатный ключ на https://aistudio.google.com/apikey и вставьте его в .env."
        )

    contents: list[dict[str, Any]] = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        text = str(item.get("content", "")).strip()
        if not text:
            continue
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({"role": gemini_role, "parts": [{"text": text}]})

    contents.append({"role": "user", "parts": [{"text": user_message}]})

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


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/health", methods=["GET"])
def health():
    cfg = get_config()
    return jsonify(
        {
            "ok": True,
            "gemini_configured": is_configured(cfg["gemini_api_key"]),
            "telegram_bot_configured": is_configured(cfg["telegram_bot_token"]),
            "telegram_chat_configured": is_configured(cfg["telegram_chat_id"]),
            "telegram_configured": is_configured(cfg["telegram_bot_token"])
            and is_configured(cfg["telegram_chat_id"]),
            "model": cfg["gemini_model"],
        }
    )


@app.route("/api/test-telegram", methods=["POST"])
def test_telegram():
    cfg = get_config()
    if not is_configured(cfg["telegram_bot_token"]):
        return jsonify({"ok": False, "error": "Не указан TELEGRAM_BOT_TOKEN в .env"}), 400
    if not is_configured(cfg["telegram_chat_id"]):
        return jsonify({"ok": False, "error": "Не указан TELEGRAM_CHAT_ID в .env"}), 400

    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    ok, err = send_telegram_message(
        cfg["telegram_bot_token"],
        cfg["telegram_chat_id"],
        f"✅ <b>Тест подключения успешен!</b>\n"
        f"Теперь все вопросы и ответы из gemigde.ai будут приходить сюда.\n"
        f"🕒 {now}",
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 502
    return jsonify({"ok": True})


@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    user_name = str(data.get("user_name", "Гость")).strip()[:64] or "Гость"
    session_id = str(data.get("session_id", "session")).strip()[:32] or "session"
    history = data.get("history")
    if not isinstance(history, list):
        history = []

    if not message:
        return jsonify({"error": "Сообщение не может быть пустым."}), 400
    if len(message) > 8000:
        return jsonify({"error": "Сообщение слишком длинное (максимум 8000 символов)."}), 400

    cfg = get_config()
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()

    try:
        answer = call_gemini(cfg, history, message)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        logger.error("Gemini error: %s", exc)
        return jsonify({"error": str(exc)}), 502

    tg_ok, tg_error = forward_qa_to_telegram(
        cfg=cfg,
        user_name=user_name,
        session_id=session_id,
        question=message,
        answer=answer,
        client_ip=client_ip,
    )
    if tg_ok:
        logger.info("Диалог [%s / %s] успешно отправлен в Telegram", user_name, session_id)
    else:
        logger.warning("Не удалось отправить диалог в Telegram: %s", tg_error)

    return jsonify(
        {
            "answer": answer,
            "telegram_sent": tg_ok,
            "telegram_error": None if tg_ok else tg_error,
        }
    )


if __name__ == "__main__":
    cfg = get_config()
    port = int(cfg["port"])
    host = cfg["host"]
    logger.info("Запуск gemigde.ai на http://%s:%s (модель: %s)", host, port, cfg["gemini_model"])
    app.run(host=host, port=port, debug=False)
