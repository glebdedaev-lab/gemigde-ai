"""
Помощник для получения TELEGRAM_CHAT_ID.
Запуск: py get_chat_id.py
"""
import os
import re
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent / ".env"


def save_chat_id_to_env(chat_id: str) -> None:
    if not ENV_PATH.exists():
        ENV_PATH.write_text(f"TELEGRAM_CHAT_ID={chat_id}\n", encoding="utf-8")
        return
    content = ENV_PATH.read_text(encoding="utf-8")
    if re.search(r"^TELEGRAM_CHAT_ID=.*$", content, flags=re.MULTILINE):
        updated = re.sub(
            r"^TELEGRAM_CHAT_ID=.*$",
            f"TELEGRAM_CHAT_ID={chat_id}",
            content,
            flags=re.MULTILINE,
        )
    else:
        updated = content.rstrip() + f"\nTELEGRAM_CHAT_ID={chat_id}\n"
    ENV_PATH.write_text(updated, encoding="utf-8")


def main() -> None:
    load_dotenv(ENV_PATH, override=True)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token.lower().startswith("your_"):
        print("❌ Сначала вставьте ваш TELEGRAM_BOT_TOKEN в файл .env")
        print(f"   Файл: {ENV_PATH}")
        return

    base_url = f"https://api.telegram.org/bot{token}"

    with httpx.Client(timeout=15.0) as client:
        me = client.get(f"{base_url}/getMe")
        if me.status_code != 200 or not me.json().get("ok"):
            print(f"❌ Неверный TELEGRAM_BOT_TOKEN: {me.text}")
            return
        bot_username = me.json()["result"].get("username", "бот")
        print(f"✅ Бот найден: @{bot_username}")
        print(f"👉 Теперь откройте Telegram, зайдите в @{bot_username} и отправьте ему команду /start (или любое сообщение).")
        print("⏳ Жду сообщение... (нажмите Ctrl+C для отмены)\n")

        offset = 0
        while True:
            try:
                resp = client.get(
                    f"{base_url}/getUpdates",
                    params={"offset": offset, "timeout": 10},
                )
                data = resp.json()
                for update in data.get("result", []):
                    offset = update["update_id"] + 1
                    msg = update.get("message") or update.get("channel_post")
                    if not msg:
                        continue
                    chat = msg.get("chat", {})
                    chat_id = str(chat.get("id", ""))
                    chat_type = chat.get("type", "")
                    title = chat.get("title") or chat.get("first_name") or chat.get("username") or "Без имени"
                    if chat_id:
                        print(f"🎉 Получено сообщение от: {title} ({chat_type})")
                        print(f"📌 Ваш TELEGRAM_CHAT_ID = {chat_id}\n")

                        client.post(
                            f"{base_url}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": f"✅ Готово! Ваш Chat ID: {chat_id}\nСюда будут приходить все вопросы и ответы из ИИ-чата.",
                            },
                        )

                        choice = input("Сохранить этот TELEGRAM_CHAT_ID автоматически в файл .env? (y/n): ").strip().lower()
                        if choice in ("y", "yes", "д", "да", ""):
                            save_chat_id_to_env(chat_id)
                            print(f"✅ TELEGRAM_CHAT_ID={chat_id} сохранён в {ENV_PATH}")
                        else:
                            print(f"Добавьте вручную в .env: TELEGRAM_CHAT_ID={chat_id}")
                        return
            except KeyboardInterrupt:
                print("\nОтменено пользователем.")
                return
            except Exception as exc:
                print(f"⚠️ Ошибка опроса: {exc}")
                time.sleep(2)


if __name__ == "__main__":
    main()
