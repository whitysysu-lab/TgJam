import hashlib
import hmac
import json
from typing import Any
from urllib.parse import parse_qsl

from app.config import settings


def verify_init_data(init_data: str) -> dict[str, Any] | None:
    """
    Проверяет подпись Telegram WebApp initData (HMAC-SHA256).
    Возвращает словарь пользователя {id, first_name, username, photo_url} или None.
    """
    if not init_data:
        if settings.ALLOW_DEV_AUTH:
            return {
                "id": 9990001,
                "first_name": "Dev User",
                "username": "dev_tester",
                "photo_url": None,
            }
        return None

    if not settings.BOT_TOKEN:
        if settings.ALLOW_DEV_AUTH:
            return {
                "id": 9990001,
                "first_name": "Dev User",
                "username": "dev_tester",
                "photo_url": None,
            }
        return None

    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", settings.BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user_raw = parsed.get("user")
        if not user_raw:
            return None

        user = json.loads(user_raw)
        return {
            "id": int(user["id"]),
            "first_name": user.get("first_name", "Участник"),
            "username": user.get("username"),
            "photo_url": user.get("photo_url"),
        }
    except Exception:
        return None
