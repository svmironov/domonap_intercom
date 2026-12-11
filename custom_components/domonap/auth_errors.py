"""Map Domonap account states and extract the API's user-facing auth errors."""

import json
from collections.abc import Mapping

ACCOUNT_BLOCKED = "account_blocked"
ACCOUNT_DEACTIVATED = "account_deactivated"
PHONE_NOT_REGISTERED = "phone_not_registered"

ACCOUNT_STATUS_ERRORS = {
    "blocked": ACCOUNT_BLOCKED,
    "deactivated": ACCOUNT_DEACTIVATED,
    "deleted": PHONE_NOT_REGISTERED,
    "none": PHONE_NOT_REGISTERED,
}


def _error_message(payload: object) -> str | None:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, Mapping):
        return None
    message = payload.get("errorText")
    if not isinstance(message, str):
        return None
    return " ".join(message.split())[:500] or None


def server_auth_message(response: object) -> str | None:
    """Accept only the API's explicit display field, never an arbitrary body."""
    message = _error_message(response)
    if message is None and isinstance(response, Mapping):
        return _error_message(response.get("body"))
    return message


def account_auth_error(response: object) -> str | None:
    """Identify explicit account state errors without guessing from HTTP status."""
    message = server_auth_message(response)
    if not message:
        return None
    normalized = message.casefold().replace("ё", "е")
    if any(phrase in normalized for phrase in (
        "аккаунт заблокирован", "профиль заблокирован", "пользователь заблокирован",
        "account has been blocked", "account is blocked", "profile is blocked",
    )):
        return ACCOUNT_BLOCKED
    if any(phrase in normalized for phrase in (
        "аккаунт был отключен", "аккаунт деактивирован", "account was deactivated",
        "account is deactivated",
    )):
        return ACCOUNT_DEACTIVATED
    return None
