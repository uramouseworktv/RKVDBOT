import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional, Set

import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

if load_dotenv:
    load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s: %(message)s",
)
logger = logging.getLogger("max-bot")


def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value.strip()


TOKEN = required_env("TOKEN")
STAFF_CHAT_ID = required_env("STAFF_CHAT_ID")
BASE_URL = required_env("BASE_URL").rstrip("/")

HEADERS = {"Authorization": TOKEN}
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "2"))

WELCOME_TEXT = os.getenv(
    "WELCOME_TEXT",
    "Здравствуйте!\nВас приветствует Администрация РКВД!\nНапишите нам свой вопрос:",
)
SPECIALIST_PREFIX = os.getenv("SPECIALIST_PREFIX", "Ответ специалиста:")

marker: Optional[str] = None
welcomed_users: Set[str] = set()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("OK".encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        return


def start_health_server() -> None:
    port = os.getenv("PORT")
    if not port:
        return

    def run() -> None:
        server = HTTPServer(("0.0.0.0", int(port)), HealthHandler)
        logger.info("Health-сервер запущен на порту %s", port)
        server.serve_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()


def normalize_id(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def extract_text(message: Dict[str, Any]) -> str:
    body = message.get("body") or {}
    if isinstance(body, dict):
        text = body.get("text") or body.get("plain_text") or ""
        return str(text).strip()
    return ""


def extract_sender_display(message: Dict[str, Any]) -> str:
    sender = message.get("sender") or {}
    username = sender.get("username")
    if username:
        return f"@{username}"
    return sender.get("name") or sender.get("first_name") or "Без имени"


def extract_reply_source_text(link: Dict[str, Any]) -> str:
    linked_message = link.get("message") or {}
    direct_text = linked_message.get("text")
    if direct_text:
        return str(direct_text)
    return extract_text(linked_message)


def extract_client_chat_id(text: str) -> Optional[str]:
    match = re.search(r"(?:^|\n)ID:\s*([^\n\r]+)", text)
    if not match:
        return None
    return match.group(1).strip()


def api_get(path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    response = requests.get(
        f"{BASE_URL}{path}",
        headers=HEADERS,
        params=params,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def api_post(path: str, params: Dict[str, Any], payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    response = requests.post(
        f"{BASE_URL}{path}",
        headers=HEADERS,
        params=params,
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )
    if not response.ok:
        logger.error("Ошибка отправки %s: %s", response.status_code, response.text[:500])
        return None
    if not response.text:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def get_updates() -> Dict[str, Any]:
    params: Dict[str, Any] = {"limit": 100}
    if marker is not None:
        params["marker"] = marker
    return api_get("/updates", params)


def send_message(chat_id: Any, text: str) -> None:
    chat_id_value = normalize_id(chat_id)
    if not chat_id_value:
        logger.warning("Пропущена отправка: пустой chat_id")
        return
    if not text.strip():
        logger.warning("Пропущена отправка: пустой текст")
        return
    api_post("/messages", {"chat_id": chat_id_value}, {"text": text})


def handle_bot_started(update: Dict[str, Any]) -> None:
    started = update.get("bot_started") or {}
    chat_id = normalize_id(started.get("chat_id"))
    user = started.get("user") or {}
    user_id = normalize_id(user.get("user_id")) or chat_id
    if chat_id and user_id not in welcomed_users:
        send_message(chat_id, WELCOME_TEXT)
        welcomed_users.add(user_id)


def handle_staff_message(message: Dict[str, Any], text: str) -> None:
    link = message.get("link") or {}
    if link.get("type") != "reply":
        return

    original_text = extract_reply_source_text(link)
    client_chat_id = extract_client_chat_id(original_text)
    if not client_chat_id:
        send_message(STAFF_CHAT_ID, "Не удалось определить ID пользователя. Ответьте реплаем на сообщение с обращением, где есть строка ID:")
        return

    if not text:
        send_message(STAFF_CHAT_ID, "Ответ не отправлен: пустое сообщение.")
        return

    send_message(client_chat_id, f"{SPECIALIST_PREFIX}\n{text}")


def handle_client_message(message: Dict[str, Any], chat_id: str, sender_id: str, text: str) -> None:
    if sender_id not in welcomed_users:
        send_message(chat_id, WELCOME_TEXT)
        welcomed_users.add(sender_id)

    if not text:
        send_message(chat_id, "Пожалуйста, отправьте вопрос текстовым сообщением.")
        return

    display = extract_sender_display(message)
    forward_text = (
        "Новое обращение\n"
        f"Пользователь: {display}\n"
        f"ID: {chat_id}\n"
        "Сообщение:\n"
        f"{text}"
    )
    send_message(STAFF_CHAT_ID, forward_text)


def handle_message_created(update: Dict[str, Any]) -> None:
    message = update.get("message") or {}
    recipient = message.get("recipient") or {}
    sender = message.get("sender") or {}

    chat_id = normalize_id(recipient.get("chat_id"))
    sender_id = normalize_id(sender.get("user_id")) or chat_id
    text = extract_text(message)

    if not chat_id:
        logger.warning("Получено сообщение без chat_id: %s", update)
        return

    if chat_id == STAFF_CHAT_ID:
        handle_staff_message(message, text)
        return

    handle_client_message(message, chat_id, sender_id, text)


def process_update(update: Dict[str, Any]) -> None:
    update_type = update.get("update_type")
    if update_type == "bot_started":
        handle_bot_started(update)
        return
    if update_type == "message_created":
        handle_message_created(update)
        return


def run_bot() -> None:
    global marker
    logger.info("Бот запущен. BASE_URL=%s STAFF_CHAT_ID=%s", BASE_URL, STAFF_CHAT_ID)

    while True:
        try:
            data = get_updates()
            next_marker = data.get("marker")

            for update in data.get("updates", []):
                try:
                    process_update(update)
                except Exception:
                    logger.exception("Ошибка обработки update")

            if next_marker is not None:
                marker = next_marker

        except requests.HTTPError as error:
            body = getattr(error.response, "text", "")[:500]
            logger.error("HTTP ошибка API: %s %s", error, body)
            time.sleep(10)
        except requests.RequestException:
            logger.exception("Сетевая ошибка API")
            time.sleep(10)
        except Exception:
            logger.exception("Неожиданная ошибка")
            time.sleep(10)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    start_health_server()
    run_bot()
