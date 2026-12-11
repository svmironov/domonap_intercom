import json
import logging
import re
import aiohttp
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from secrets import token_bytes
from typing import Any, Callable, Dict, Optional, Union
from urllib.parse import urlencode, urljoin, urlsplit
from uuid import UUID

from yarl import URL

from .auth_errors import account_auth_error, server_auth_message
from .sip import DomonapSipCall
from .runtime_status import RuntimeStatus
from .const import CALL_END_MODE_ANSWER

_LOGGER = logging.getLogger(__name__)


DEFAULT_DEVICE_PLATFORM = "Android"
DEFAULT_DOM_APP = "mobile"
DEFAULT_JSON_CONTENT_TYPE = "application/json; charset=UTF-8"
DEFAULT_USER_AGENT = "okhttp/5.3.2"
# User-Agent, который клиент Microsoft SignalR (Java, v8.0.6) ставит на negotiate
# и WebSocket-апгрейд. UserAgentHelper.createUserAgentString():
#   "Microsoft SignalR/8.0 (8.0.6; <os.name>; Java; <java.version>; <java.vendor>)"
# На Android: os.name="Linux", java.version="0", java.vendor="The Android Project".
# OkHttp не перезаписывает UA, т.к. SignalR уже задал его в заголовках запроса.
SIGNALR_USER_AGENT = "Microsoft SignalR/8.0 (8.0.6; Linux; Java; 0; The Android Project)"
_ANDROID_GUID_RETRY_LIMIT = 8
_GENERATED_ANDROID_GUIDS: set[str] = set()

# Версия приложения Domonap (BuildConfig.VERSION_CODE / VERSION_NAME из APK).
# Подставляется в заголовок device-info, чтобы совпадать с оригинальным клиентом.
APP_VERSION_CODE = "9853"
APP_VERSION_NAME = "9853"

# Реальные согласованные Build-профили Android-устройств (Google-флейвор,
# DeviceCoreService.Android). Профиль выбирается детерминированно по instanceId,
# поэтому стабилен для установки и различается между установками — как у набора
# реальных телефонов, а не одинаковый на всех.
_DEVICE_PROFILES = (
    # brand, manufacturer, model, device, product, build_id, release, sdk
    ("samsung", "samsung", "SM-S911B", "dm3q", "dm3qxxx", "UP1A.231005.007", "14", "34"),
    ("samsung", "samsung", "SM-A546E", "a54x", "a54xnaser", "UP1A.231005.007", "14", "34"),
    ("samsung", "samsung", "SM-G991B", "o1s", "o1sxxx", "TP1A.220624.014", "13", "33"),
    ("google", "Google", "Pixel 7", "panther", "panther", "UP1A.231105.003", "14", "34"),
    ("google", "Google", "Pixel 6a", "bluejay", "bluejay", "UP1A.231105.001", "14", "34"),
    ("Xiaomi", "Xiaomi", "2211133C", "fuxi", "fuxi", "UKQ1.230804.001", "14", "34"),
    ("Redmi", "Xiaomi", "23021RAA2Y", "ruby", "ruby_global", "TP1A.220624.014", "13", "33"),
    ("OnePlus", "OnePlus", "CPH2449", "OP594DL1", "CPH2449", "UKQ1.230924.001", "14", "34"),
)


def _with_app_header_suffix(value: str) -> str:
    return value if value.endswith(";") else f"{value};"


def _build_device_info(instance_id: str) -> str:
    """Собирает заголовок `device-info` в том же формате, что и приложение.

    Приложение сериализует Gson'ом модель DeviceInfoModel (компактный JSON без
    пробелов) и шлёт его на каждом запросе. Профиль устройства выбирается по
    instanceId, чтобы быть стабильным и правдоподобным.
    """
    idx = int(sha256(instance_id.encode("utf-8")).hexdigest(), 16) % len(_DEVICE_PROFILES)
    brand, manufacturer, model, device, product, build_id, release, sdk = _DEVICE_PROFILES[idx]
    info = {
        "OsVersion": sdk,
        "Release": release,
        "Device": device,
        "Model": model,
        "Product": product,
        "Brand": brand,
        "ID": build_id,
        "Manufacturer": manufacturer,
        "InstanceId": instance_id,
        "versionCode": APP_VERSION_CODE,
        "versionName": APP_VERSION_NAME,
        "isGrapheneOs": False,
    }
    return json.dumps(info, separators=(",", ":"), ensure_ascii=False)


def _generate_android_guid() -> str:
    random_bytes = bytearray(token_bytes(16))
    # Match Java/Android UUID.randomUUID(): RFC 4122 variant, version 4.
    random_bytes[6] = (random_bytes[6] & 0x0F) | 0x40
    random_bytes[8] = (random_bytes[8] & 0x3F) | 0x80
    return str(UUID(bytes=bytes(random_bytes)))


def _generate_unique_android_guid() -> str:
    for _ in range(_ANDROID_GUID_RETRY_LIMIT):
        guid = _generate_android_guid()
        if guid not in _GENERATED_ANDROID_GUIDS:
            _GENERATED_ANDROID_GUIDS.add(guid)
            return guid
    guid = _generate_android_guid()
    _GENERATED_ANDROID_GUIDS.add(guid)
    return guid


def _generate_device_token() -> str:
    return _generate_unique_android_guid()


def is_android_guid(value: Optional[str]) -> bool:
    if not isinstance(value, str):
        return False
    try:
        guid = UUID(value)
    except ValueError:
        return False
    return guid.version == 4 and value == str(guid)


class IntercomAPI:
    def __init__(
        self,
        base_url: str = "https://api.domonap.ru",
        device_token: Optional[str] = None,
        instance_id: Optional[str] = None,
        device_platform: str = DEFAULT_DEVICE_PLATFORM,
        dom_app: str = DEFAULT_DOM_APP,
    ):
        self.base_url = base_url.rstrip("/")
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.refresh_expiration_date: Optional[str] = None
        self.device_token = device_token or _generate_device_token()
        self.instance_id = instance_id or _generate_unique_android_guid()
        self.device_platform = device_platform
        self.dom_app = dom_app
        self._refresh_token_invalid: bool = False
        self.session_auth_error: str | None = None
        self._refresh_lock = asyncio.Lock()
        self._active_call_id: Optional[str] = None
        self._active_call_lock = asyncio.Lock()
        self._active_sip_call: Optional[DomonapSipCall] = None
        self._active_sip_call_id: Optional[str] = None
        # How an active call is ended around relay actions: "answer" accepts it
        # first (200 OK mutes the panel) and hangs up with BYE, "reject" declines
        # with 603 right away.
        self.call_end_mode: str = CALL_END_MODE_ANSWER
        # Порядок и формат заголовков как у DeviceIdInterceptor приложения:
        # dom-app/dom-platform с суффиксом ";", instanceId — БЕЗ ";", плюс
        # device-info с JSON профиля устройства.
        self.headers: Dict[str, str] = {
            "User-Agent": DEFAULT_USER_AGENT,
            "dom-app": _with_app_header_suffix(self.dom_app),
            "dom-platform": _with_app_header_suffix(self.device_platform),
            "instanceId": self.instance_id,
            "device-info": _build_device_info(self.instance_id),
        }
        self.token_update_callback: Optional[
            Callable[[Optional[str], Optional[str], Optional[str]], None]
        ] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._external_session: Optional[aiohttp.ClientSession] = None
        self._closed = False
        self.config_entry_id: str | None = None
        self.runtime_status = RuntimeStatus()
        self._keys_lock = asyncio.Lock()
        self._keys_cache: dict[str, dict[str, Any]] | None = None
        self._background_tasks: set[asyncio.Task] = set()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError("Client is closed")
        if not self._session or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(headers=self.headers, timeout=timeout)
        return self._session

    async def _ensure_external_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError("Client is closed")
        if not self._external_session or self._external_session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._external_session = aiohttp.ClientSession(timeout=timeout)
        return self._external_session

    def _track_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        def done(completed):
            self._background_tasks.discard(completed)
            if not completed.cancelled() and completed.exception() is not None:
                _LOGGER.warning("SIP background cleanup failed", exc_info=completed.exception())
        task.add_done_callback(done)
        return task

    async def close(self):
        self._closed = True
        try:
            if self._active_sip_call is not None:
                await self._active_sip_call.stop()
        finally:
            self._active_sip_call = None
            self._active_sip_call_id = None
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            sessions = [session.close() for session in (self._session, self._external_session)
                        if session is not None and not session.closed]
            await asyncio.gather(*sessions, return_exceptions=True)
            self._keys_cache = None

    async def __aenter__(self):
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    def set_tokens(
        self,
        access_token: Optional[str],
        refresh_token: Optional[str],
        refresh_expiration_date: Optional[str],
    ):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.refresh_expiration_date = refresh_expiration_date
        if refresh_token:
            self._refresh_token_invalid = False
            self.session_auth_error = None
        self.headers.pop("Authorization", None)
        if self._session and not self._session.closed:
            self._session._default_headers.clear()
            self._session._default_headers.update(self.headers)

    def signalr_headers(self) -> Dict[str, str]:
        """Заголовки для SignalR (WebSocket-апгрейд хаба).

        В приложении hub использует отдельный OkHttp-клиент, который в DI-колбэке
        (`provideSignalR`) получает только DeviceCoreServicesRepository, поэтому
        добавляет `dom-app`/`dom-platform`, но НЕ instanceId и НЕ device-info
        (у него нет соответствующих репозиториев). Авторизацию (Bearer) добавляет
        вызывающий код. User-Agent — как у клиента Microsoft SignalR, а не okhttp.
        """
        return {
            "User-Agent": SIGNALR_USER_AGENT,
            "dom-app": self.headers["dom-app"],
            "dom-platform": self.headers["dom-platform"],
        }

    def _parse_dt(self, val: str) -> Optional[datetime]:
        fmts = ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z")
        for fmt in fmts:
            try:
                dt = datetime.strptime(val, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            pass
        _LOGGER.warning("Cannot parse datetime: %s", val)
        return None

    def _now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def _refresh_expired(self) -> bool:
        if not self.refresh_token or not self.refresh_expiration_date:
            return False
        exp = self._parse_dt(self.refresh_expiration_date)
        return bool(exp and self._now_utc() >= exp)

    def has_valid_refresh_token(self) -> bool:
        return bool(
            self.refresh_token
            and not self._refresh_token_invalid
            and not self._refresh_expired()
        )

    def mark_session_expired(self, reason: str) -> None:
        self._mark_refresh_token_invalid(reason)

    def _mark_refresh_token_invalid(
        self, reason: str, *, auth_error: str | None = None
    ) -> None:
        if self._refresh_token_invalid and not self.refresh_token and not self.access_token:
            return
        _LOGGER.warning("Domonap session expired: %s", reason)
        self._refresh_token_invalid = True
        self.session_auth_error = auth_error
        self.access_token = None
        self.refresh_token = None
        self.refresh_expiration_date = None
        self.headers.pop("Authorization", None)
        if self.token_update_callback:
            self.token_update_callback(None, None, None)

    def _refresh_unavailable_error(self, error: str) -> Dict[str, Any]:
        return {
            "error": error,
            "ok": False,
            "session_expired": self._refresh_token_invalid,
            "body": "",
        }

    def _ensure_refresh_is_available(self) -> bool:
        if self._refresh_token_invalid:
            return False
        if self._refresh_expired():
            self._mark_refresh_token_invalid("refresh token expired")
            return False
        return bool(self.refresh_token)

    async def _ensure_alive(self) -> None:
        if self._refresh_expired():
            self._mark_refresh_token_invalid("refresh token expired")

    async def _refresh_for_retry(self, first_try_access_token: Optional[str]) -> bool:
        if not self._ensure_refresh_is_available():
            return False
        async with self._refresh_lock:
            if (
                first_try_access_token
                and self.access_token
                and self.access_token != first_try_access_token
            ):
                return True
            if not self._ensure_refresh_is_available():
                return False
            result = await self.update_token()
            return bool(isinstance(result, dict) and result.get("ok"))

    async def _post(self, *args, **kwargs):
        try:
            return await self._post_request(*args, **kwargs)
        except Exception as err:
            self.runtime_status.failed("http", type(err).__name__)
            raise

    async def _post_request(
        self,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        need_auth: bool = False,
        ensure_alive: bool = True,
        send_auth: Optional[bool] = None,
        expect: str = "json",
        retry_on_401: bool = True,
        header_set: Optional[Dict[str, str]] = None,
    ) -> Union[Dict[str, Any], str]:
        if send_auth is None:
            send_auth = need_auth
        if need_auth:
            if self._refresh_token_invalid:
                return self._refresh_unavailable_error("Session expired")
            if not self.access_token:
                return {"error": "No access token available", "ok": False, "body": ""}
            if ensure_alive:
                await self._ensure_alive()
            if not self.access_token:
                return self._refresh_unavailable_error("Session expired")

        session = await self._ensure_session()
        url = f"{self.base_url}{path}"
        first_try_access_token = self.access_token

        async def _do() -> aiohttp.ClientResponse:
            headers = dict(self.headers if header_set is None else header_set)
            if payload is not None:
                headers["Content-Type"] = DEFAULT_JSON_CONTENT_TYPE
            if send_auth and self.access_token:
                headers["Authorization"] = f"Bearer {self.access_token}"
            if payload is None:
                return await session.post(url, headers=headers)
            return await session.post(url, json=payload, headers=headers)

        resp = await _do()
        try:
            if resp.status == 401 and retry_on_401 and self.refresh_token:
                if need_auth:
                    body = await resp.text()
                    if self._invalidate_rejected_account(resp.status, body):
                        return self._http_failure(path, resp.status, body)
                # Release the first response before refreshing/retrying, including
                # when refreshing itself raises or is cancelled.
                resp.release()
                if await self._refresh_for_retry(first_try_access_token):
                    resp = await _do()
                else:
                    return self._refresh_unavailable_error("Session expired")

            if 200 <= resp.status < 300:
                return await resp.json() if expect == "json" else await resp.text()
            body = await resp.text()
            if need_auth:
                self._invalidate_rejected_account(resp.status, body)
            return self._http_failure(path, resp.status, body)
        finally:
            resp.release()

    def _http_failure(self, path: str, status: int, body: str) -> dict:
        self.runtime_status.failed("http", f"HTTP {status}")
        _LOGGER.error("Request failed: POST %s status=%s", path, status)
        return {"error": f"HTTP {status}", "status": status, "body": body[:2000]}

    def _invalidate_rejected_account(self, status: int, body: str) -> bool:
        if status in (400, 401, 403):
            auth_error = account_auth_error(body)
            if auth_error:
                self._mark_refresh_token_invalid(auth_error, auth_error=auth_error)
                return True
        return False

    async def update_device_token(self, device_token: Optional[str]) -> bool:
        if not device_token:
            _LOGGER.debug("UpdateDeviceToken skipped: empty device_token")
            return True
        _LOGGER.debug("UpdateDeviceToken start")
        result = await self._post(
            "/sso-api/Authorization/UpdateDeviceToken",
            {"deviceToken": device_token, "platform": self.device_platform},
            need_auth=True,
            ensure_alive=False,
            expect="text",
            retry_on_401=True,
        )
        if isinstance(result, dict) and "error" in result:
            _LOGGER.warning("UpdateDeviceToken failed: %s", result["error"])
            return False
        _LOGGER.debug("UpdateDeviceToken ok")
        return True

    async def get_user_status_by_phone_number(
        self, country_code: str, phone_number: str
    ) -> str | Dict[str, Any]:
        return await self._post(
            "/sso-api/Identity/GetUserStatusByPhoneNumber",
            {"phoneNumber": self._phone_number(country_code, phone_number)},
            need_auth=False,
            retry_on_401=False,
        )

    async def authorize(self, country_code: str, phone_number: str) -> Union[bool, Dict[str, Any]]:
        payload = {"phoneNumber": self._phone_number(country_code, phone_number)}
        res = await self._post("/sso-api/Authorization/Authorize", payload, expect="text", need_auth=False)
        if isinstance(res, dict) and (res.get("error") or server_auth_message(res)):
            return res
        message = server_auth_message(res)
        if message:
            return {"errorText": message}
        return True

    async def confirm_authorization(
        self,
        country_code: str,
        phone_number: str,
        confirm_code: str,
        device_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_token = device_token or self.device_token
        payload = {
            "phoneNumber": self._phone_number(country_code, phone_number),
            "confirmCode": confirm_code,
            "deviceToken": target_token,
        }
        res = await self._post("/sso-api/Authorization/ConfirmAuthorization", payload, expect="json", need_auth=False)
        if isinstance(res, dict) and (res.get("error") or server_auth_message(res)):
            return res
        try:
            ct = res["completeToken"]
            access, refresh, expiration = (
                ct["accessToken"], ct["refreshToken"], ct["refreshExpirationDate"]
            )
            if not all(isinstance(value, str) and value for value in (access, refresh, expiration)):
                raise ValueError("Missing session credentials")
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Unexpected Domonap SMS confirmation response")
            return {"error": "invalid_auth_response"}
        self.set_tokens(access, refresh, expiration)
        if self.token_update_callback:
            self.token_update_callback(access, refresh, expiration)
        if target_token:
            try:
                await self.update_device_token(target_token)
            except Exception as ex:
                _LOGGER.warning("Could not update device token: %s", type(ex).__name__)
        return res

    def _phone_number(self, country_code: str, phone_number: str) -> Dict[str, int]:
        cc_clean = re.sub(r"\D", "", str(country_code or ""))
        pn_clean = re.sub(r"\D", "", str(phone_number or ""))
        if not cc_clean:
            if len(pn_clean) == 11 and pn_clean[0] in ("7", "8"):
                cc_clean = "7"
                pn_clean = pn_clean[1:]
            else:
                cc_clean = "7"
        elif cc_clean in ("7", "8"):
            cc_clean = "7"
            if len(pn_clean) == 11 and pn_clean[0] == "8":
                pn_clean = pn_clean[1:]
            elif pn_clean.startswith("7") and len(pn_clean) > 10:
                pn_clean = pn_clean[1:]
        elif cc_clean and pn_clean.startswith(cc_clean) and len(pn_clean) > len(cc_clean):
            pn_clean = pn_clean[len(cc_clean):]

        return {"countryCode": int(cc_clean or 7), "number": int(pn_clean or 0)}

    async def update_token(self) -> Dict[str, Any]:
        if self._refresh_token_invalid:
            return self._refresh_unavailable_error("Refresh token is invalid")
        if not self.refresh_token:
            return {"error": "No refresh token available", "ok": False, "body": ""}
        if self._refresh_expired():
            self._mark_refresh_token_invalid("refresh token expired")
            return self._refresh_unavailable_error("Refresh token expired")
        _LOGGER.info("Begin refreshToken. Old refresh_expiration=%s now=%s", self.refresh_expiration_date, self._now_utc())
        res = await self._post(
            "/sso-api/Authorization/RefreshToken",
            {"refreshToken": self.refresh_token},
            expect="json",
            need_auth=False,
            retry_on_401=False,
        )
        auth_error = account_auth_error(res)
        if auth_error:
            self._mark_refresh_token_invalid(auth_error, auth_error=auth_error)
            return self._refresh_unavailable_error(auth_error)
        if isinstance(res, dict) and "error" in res and "status" in res:
            if res["status"] in (400, 401, 403):
                self._mark_refresh_token_invalid(f"refresh token rejected with HTTP {res['status']}")
            return res
        if server_auth_message(res):
            return self._refresh_unavailable_error("Refresh token rejected")
        try:
            self.set_tokens(res["accessToken"], res["refreshToken"], res["refreshExpirationDate"])
            _LOGGER.info("Tokens refreshed. New refresh_expiration=%s", res["refreshExpirationDate"])
            if self.token_update_callback:
                self.token_update_callback(res["accessToken"], res["refreshToken"], res["refreshExpirationDate"])
            return {
                "ok": True,
                "access_token": res["accessToken"],
                "refresh_token": res["refreshToken"],
                "refresh_expiration_date": res["refreshExpirationDate"],
            }
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Unexpected Domonap token refresh response")
            return self._refresh_unavailable_error("Unexpected refresh response format")

    async def get_user(self) -> Union[Dict[str, Any], str]:
        return await self._post("/sso-api/User/GetUser", need_auth=True, expect="json")

    async def get_username(self):
        user = await self.get_user()
        if isinstance(user, dict) and isinstance(profile := user.get("userProfile"), dict):
            return profile.get("username")

    async def get_paged_keys(self, per_page: int = 100, current_page: int = 1, keys_type: str = "Active"):
        """Return a page of usable keys; ``Main`` contains only favorites."""
        payload = {
            "currentPage": current_page,
            "perPage": per_page,
            "keysType": keys_type,
            "search": None,
        }
        return await self._post("/client-api/Key/GetPagedKeysByKeysType", payload, need_auth=True, expect="json")

    async def get_keys(self, keys_type: str = "Active"):
        """Load all keys of one type once; reload the entry to refresh.

        Failed or partial reads never replace the cache. Concurrent callers share
        the refresh lock; pagination without metadata ends on a short page.
        """
        async with self._keys_lock:
            cached = (
                self._keys_cache.get(keys_type)
                if self._keys_cache is not None
                else None
            )
            if cached is not None:
                return deepcopy(cached)
            keys = []
            seen = set()
            for page in range(1, 1001):
                response = await self.get_paged_keys(
                    current_page=page,
                    keys_type=keys_type,
                )
                if not isinstance(response, dict) or not isinstance(response.get("results"), list):
                    if isinstance(response, dict) and "error" in response:
                        return response
                    return {"ok": False, "error": "Unexpected key list response"}
                if "error" in response:
                    return response
                batch = response["results"]
                previous_count = len(keys)
                for key in batch:
                    if not isinstance(key, dict) or key.get("id") is None:
                        continue
                    key_id = str(key["id"])
                    if key_id not in seen:
                        keys.append(key)
                        seen.add(key_id)
                page_count = response.get("pageCount")
                if (isinstance(page_count, int) and page >= page_count) or (
                    page_count is None and len(batch) < 100
                ):
                    result = {"results": keys}
                    if self._keys_cache is None:
                        self._keys_cache = {}
                    self._keys_cache[keys_type] = result
                    return deepcopy(result)
                if len(keys) == previous_count:
                    return {"ok": False, "error": "Key pagination made no progress"}
            return {"ok": False, "error": "Key pagination limit exceeded"}

    async def get_video_area(self):
        return await self._post(
            "/client-api/VideoCamera/GetVideoArea",
            need_auth=True,
            expect="json",
        )

    async def get_user_video_cameras(self, category: str):
        payload = {"category": category}
        return await self._post(
            "/client-api/VideoCamera/GetUserVideoCameras",
            payload,
            need_auth=True,
            expect="json",
        )

    async def get_folder_video_cameras(self, folder_id: str):
        payload = {"cameraFolderId": folder_id}
        return await self._post(
            "/client-api/VideoCamera/GetFolderVideoCameras",
            payload,
            need_auth=True,
            expect="json",
        )

    async def get_user_video_camera(self, camera_id: str):
        payload = {"cameraId": camera_id}
        return await self._post(
            "/client-api/VideoCamera/GetUserVideoCamera",
            payload,
            need_auth=True,
            expect="json",
        )

    async def get_video_archive(self, source_id: str) -> Dict[str, Any]:
        """Fetch video archive info for a camera/key source."""
        payload = {"sourceId": source_id}
        return await self._post(
            "/client-api/VideoArchive/GetVideoArchive",
            payload,
            need_auth=True,
            expect="json",
        )

    async def get_video_archive_segments(
        self,
        playback_url: str,
        access_token: str,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Query MediaMTX recording segments for video archive playback."""
        parsed = urlsplit(playback_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        playback_path = parsed.path.lstrip("/")
        params: dict[str, str] = {"path": playback_path}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end

        query_str = urlencode(params)
        url = f"{origin}/list?{query_str}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        session = await self._ensure_external_session()
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return {"ok": True, "segments": data}
                body = await resp.text()
                return {"ok": False, "status": resp.status, "error": body}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def build_video_archive_playback_url(
        playback_url: str,
        start: str,
        duration: float,
        format: str = "fmp4",
    ) -> str:
        """Construct a MediaMTX playback segment URL."""
        parsed = urlsplit(playback_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        playback_path = parsed.path.lstrip("/")
        params = {
            "path": playback_path,
            "start": start,
            "duration": str(duration),
            "format": format,
        }
        return f"{origin}/get?{urlencode(params)}"

    async def get_open_door_by_key_logs(
        self,
        key_id: str,
        start_index: int = 0,
        count: int = 30,
    ) -> Dict[str, Any]:
        """Fetch door opening logs for a specific key."""
        payload = {
            "keyId": key_id,
            "startIndex": start_index,
            "count": count,
        }
        return await self._post(
            "/client-api/Device/GetOpenDoorByKeyLogs",
            payload,
            need_auth=True,
            expect="json",
        )

    async def get_user_key(self, key_id: str):
        payload = {"keyId": key_id}
        return await self._post("/client-api/Key/GetUserKey", payload, need_auth=True, expect="json")

    async def get_call_logs(
        self,
        per_page: int = 20,
        current_page: int = 1,
        missed_calls: bool = False,
    ):
        payload = {
            "currentPage": current_page,
            "perPage": per_page,
            "missedCalls": missed_calls,
        }
        return await self._post(
            "/client-api/CallLog/GetCallLogs",
            payload,
            need_auth=True,
            expect="json",
        )

    async def open_relay_by_door_id(self, door_id: str):
        payload = {"doorId": door_id}
        await self._answer_active_sip_before_open()
        res = await self._post("/client-api/Device/OpenRelayByDoorId", payload, need_auth=True, expect="text")
        if isinstance(res, dict) and "error" in res:
            return res
        return {"ok": True, "body": res}

    async def open_relay_by_key_id(
        self, key_id: str, *, answer_before_open: bool = True
    ):
        """Open a relay, optionally skipping an answer already handled by the caller."""
        payload = {"keyId": key_id}
        if answer_before_open:
            await self._answer_active_sip_before_open()
        res = await self._post("/client-api/Device/OpenRelayByKeyId", payload, need_auth=True, expect="text")
        if isinstance(res, dict) and "error" in res:
            return res
        return {"ok": True, "body": res}

    async def _answer_active_sip_before_open(self, *, force: bool = False) -> Dict[str, Any] | None:
        """Answer the active SIP call before a relay action, like the app.

        The app accepts the incoming call before requesting the relay opening.
        That ordering matters for forked calls: rejecting our still-ringing
        branch does not stop the originating panel while accepting it does.
        Answering sends a 200 OK with a no-media SDP, so the panel goes silent
        without any audio flowing through Home Assistant.

        Skipped in the "reject" call-end mode unless ``force`` is set (the
        silence service always mutes the panel regardless of the mode).
        """
        if not force and self.call_end_mode != CALL_END_MODE_ANSWER:
            return None
        sip_call = self._active_sip_call
        answer = getattr(sip_call, "answer", None)
        if not self._active_call_id or not callable(answer):
            return None
        try:
            result = await sip_call.answer(timeout=2.0)
        except Exception as err:
            self.runtime_status.failed("sip", type(err).__name__)
            _LOGGER.warning("SIP answer before relay opening failed: %s", err)
            return {"ok": False, "error": str(err)}
        if not (isinstance(result, dict) and result.get("ok") is True):
            self.runtime_status.failed("sip", "answer_failed")
            _LOGGER.warning("SIP answer before relay opening failed: %s", result)
        else:
            _LOGGER.info(
                "SIP call %s answered before relay opening",
                self._active_call_id,
            )
        return result

    @property
    def active_call_id(self) -> Optional[str]:
        """Return the call currently reported as active by the notification hub."""
        return self._active_call_id

    def set_active_call(self, call_id: Optional[str]) -> None:
        """Update the active call reported by the notification hub."""
        normalized_call_id = str(call_id).strip() if call_id is not None else ""
        self._active_call_id = normalized_call_id or None

    def start_active_sip_call(self, push_data: dict[str, Any]) -> None:
        """Start the SIP registration used by the APK for an incoming call."""
        raw_call_id = push_data.get("CallId") or push_data.get("callId")
        call_id = str(raw_call_id).strip() if raw_call_id is not None else ""
        if (
            call_id
            and call_id == self._active_sip_call_id
            and self._active_sip_call is not None
        ):
            return
        sip_data = push_data.get("SipData") or push_data.get("sipData") or push_data
        if not isinstance(sip_data, dict):
            return
        account = (
            sip_data.get("SipAccount")
            or sip_data.get("sipAccount")
            or sip_data.get("account")
        )
        password = (
            sip_data.get("SipPassword")
            or sip_data.get("sipPassword")
            or sip_data.get("password")
        )
        domain = (
            sip_data.get("SipDomain")
            or sip_data.get("sipDomain")
            or sip_data.get("domain")
        )
        raw_port = (
            sip_data.get("SipPort")
            or sip_data.get("sipPort")
            or sip_data.get("port")
        )
        if not all((account, password, domain, raw_port)):
            _LOGGER.debug("Incoming call does not contain complete SIP credentials")
            return
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            _LOGGER.warning("Invalid Domonap SIP port: %s", raw_port)
            return

        previous = self._active_sip_call
        if previous is not None:
            self._track_task(previous.stop())
        self._active_sip_call = DomonapSipCall(
            str(account), str(password), str(domain), port
        )
        self._active_sip_call_id = call_id or self._active_call_id
        self._active_sip_call.start()

    def clear_active_call(self, call_id: Optional[str] = None) -> None:
        """Clear the active call, optionally only when its id still matches."""
        normalized_call_id = str(call_id).strip() if call_id is not None else ""
        if not normalized_call_id or self._active_call_id == normalized_call_id:
            self._active_call_id = None
            sip_call = self._active_sip_call
            self._active_sip_call = None
            self._active_sip_call_id = None
            if sip_call is not None:
                self._track_task(sip_call.stop())

    async def end_active_call(self, *, expected_call_id: str | None = None):
        """End the current call once and return the API response, if any."""
        async with self._active_call_lock:
            call_id = self._active_call_id
            if expected_call_id and call_id != expected_call_id:
                return {"ok": True, "skipped": True, "reason": "call_replaced"}
            if not call_id:
                return None

            sip_call = self._active_sip_call
            if sip_call is None:
                sip_result = None
                notify_result = await self.end_call_notify(call_id)
            else:
                try:
                    sip_result = await sip_call.end()
                except Exception as err:
                    sip_result = {"ok": False, "error": str(err)}
                if isinstance(sip_result, dict) and sip_result.get("ok") is True:
                    notify_result = None
                else:
                    _LOGGER.warning(
                        "SIP call termination unavailable for %s (%s); using REST fallback",
                        call_id,
                        sip_result,
                    )
                    notify_result = await self.end_call_notify(call_id)
            sip_ok = isinstance(sip_result, dict) and sip_result.get("ok") is True
            notify_ok = (
                isinstance(notify_result, dict)
                and notify_result.get("ok") is True
            )
            result = {
                "ok": sip_ok or notify_ok,
                "sip": sip_result,
                "notify": notify_result,
            }
            if result["ok"]:
                self.clear_active_call(call_id)
            return result

    async def fetch_external_bytes(
        self,
        url: str,
        *,
        authorized: bool = True,
        headers: Optional[Dict[str, str]] = None,
        retry_on_401: bool = True,
    ) -> Dict[str, Any]:
        if authorized:
            auth_error = await self._ensure_external_auth()
            if auth_error:
                return auth_error

        session = await self._ensure_external_session()
        first_try_access_token = self.access_token

        def _request():
            request_headers = dict(headers or {})
            if authorized:
                request_headers = self._authorized_external_headers(request_headers)
            return session.get(url, headers=request_headers)

        async def _handle_response(resp: aiohttp.ClientResponse) -> Dict[str, Any]:
            body = await resp.read()
            if 200 <= resp.status < 300:
                return {
                    "ok": True,
                    "status": resp.status,
                    "body": body,
                    "content_type": resp.headers.get("Content-Type"),
                }
            return {
                "ok": False,
                "error": f"HTTP {resp.status}",
                "status": resp.status,
                "body": body[:2000].decode("utf-8", "replace"),
            }

        try:
            async with _request() as resp:
                if (
                    resp.status == 401
                    and authorized
                    and retry_on_401
                    and self.refresh_token
                ):
                    _LOGGER.warning(
                        "401 Unauthorized, refreshing token and retrying external GET %s",
                        url,
                    )
                    if await self._refresh_for_retry(first_try_access_token):
                        async with _request() as retry_resp:
                            return await _handle_response(retry_resp)

                return await _handle_response(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.error("External GET failed: %s -> %s", url, err)
            return {"ok": False, "error": str(err), "body": ""}

    def _authorized_external_headers(
        self, headers: Dict[str, str], *, stream_token: str | None = None
    ) -> Dict[str, str]:
        request_headers = dict(headers)
        token = self.access_token if stream_token is None else stream_token
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        return request_headers

    async def _ensure_external_auth(self) -> Optional[Dict[str, Any]]:
        if not self.access_token:
            return {"ok": False, "error": "No access token available", "body": ""}
        await self._ensure_alive()
        if not self.access_token:
            return self._refresh_unavailable_error("Session expired")
        return None

    async def get_whep_ice_links(
        self, whep_url: str, *, stream_token: str
    ) -> Dict[str, Any]:
        """Fetch upstream ICE servers for a protected WHEP stream."""
        session = await self._ensure_external_session()
        try:
            async with session.options(
                whep_url,
                headers=self._authorized_external_headers({}, stream_token=stream_token),
                allow_redirects=False,
            ) as resp:
                if 200 <= resp.status < 300:
                    return {
                        "ok": True,
                        "status": resp.status,
                        "links": resp.headers.getall("Link", []),
                    }
                return {"ok": False, "error": f"HTTP {resp.status}", "status": resp.status}
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"ok": False, "error": type(err).__name__}

    async def create_whep_session(
        self, whep_url: str, offer_sdp: str, *, stream_token: str | None = None
    ) -> Dict[str, Any]:
        if stream_token is None:
            auth_error = await self._ensure_external_auth()
            if auth_error:
                return auth_error

        session = await self._ensure_external_session()
        first_try_access_token = self.access_token

        def _request():
            return session.post(
                whep_url,
                data=offer_sdp,
                headers=self._authorized_external_headers(
                    {
                        "Content-Type": "application/sdp",
                        "Accept": "application/sdp",
                    },
                    stream_token=stream_token,
                ),
                allow_redirects=stream_token is None,
            )

        async def _handle_response(resp: aiohttp.ClientResponse) -> Dict[str, Any]:
            if resp.status != 201:
                return {
                    "ok": False,
                    "error": f"HTTP {resp.status}",
                    "status": resp.status,
                    "body": (await resp.text())[:2000] if stream_token is None else "",
                }

            location = resp.headers.get("Location")
            if not location:
                return {
                    "ok": False,
                    "error": "WHEP response did not include a session URL",
                    "status": resp.status,
                    "body": (await resp.text())[:2000] if stream_token is None else "",
                }
            if stream_token is not None:
                try:
                    session_url = URL(urljoin(whep_url, location))
                    same_origin = session_url.origin() == URL(whep_url).origin()
                except ValueError:
                    same_origin = False
                if not same_origin:
                    return {
                        "ok": False,
                        "error": "WHEP session URL is outside the stream origin",
                        "status": resp.status,
                        "body": "",
                    }

            return {
                "ok": True,
                "status": resp.status,
                "answer_sdp": await resp.text(),
                "location": location,
            }

        try:
            async with _request() as resp:
                if stream_token is None and resp.status == 401 and self.refresh_token:
                    _LOGGER.warning("401 Unauthorized, refreshing token and retrying WHEP offer %s", whep_url)
                    if await self._refresh_for_retry(first_try_access_token):
                        async with _request() as retry_resp:
                            return await _handle_response(retry_resp)

                return await _handle_response(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.error("WHEP offer failed: %s -> %s", whep_url, err)
            return {"ok": False, "error": str(err), "body": ""}

    async def send_whep_candidates(
        self, session_url: str, sdp_fragment: str, *, stream_token: str | None = None
    ) -> Dict[str, Any]:
        if stream_token is None:
            auth_error = await self._ensure_external_auth()
            if auth_error:
                return auth_error

        session = await self._ensure_external_session()
        first_try_access_token = self.access_token

        def _request():
            return session.patch(
                session_url,
                data=sdp_fragment,
                headers=self._authorized_external_headers(
                    {
                        "Content-Type": "application/trickle-ice-sdpfrag",
                        "If-Match": "*",
                    },
                    stream_token=stream_token,
                ),
                allow_redirects=stream_token is None,
            )

        async def _handle_response(resp: aiohttp.ClientResponse) -> Dict[str, Any]:
            if resp.status in (200, 204):
                return {"ok": True, "status": resp.status}

            return {
                "ok": False,
                "error": f"HTTP {resp.status}",
                "status": resp.status,
                "body": (await resp.text())[:2000] if stream_token is None else "",
            }

        try:
            async with _request() as resp:
                if stream_token is None and resp.status == 401 and self.refresh_token:
                    _LOGGER.warning("401 Unauthorized, refreshing token and retrying WHEP candidate %s", session_url)
                    if await self._refresh_for_retry(first_try_access_token):
                        async with _request() as retry_resp:
                            return await _handle_response(retry_resp)

                return await _handle_response(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.error("WHEP candidate failed: %s -> %s", session_url, err)
            return {"ok": False, "error": str(err), "body": ""}

    async def close_whep_session(
        self, session_url: str, *, stream_token: str | None = None
    ) -> Dict[str, Any]:
        if stream_token is None:
            auth_error = await self._ensure_external_auth()
            if auth_error:
                return auth_error

        session = await self._ensure_external_session()
        first_try_access_token = self.access_token

        def _request():
            return session.delete(
                session_url,
                headers=self._authorized_external_headers({}, stream_token=stream_token),
                allow_redirects=stream_token is None,
            )

        async def _handle_response(resp: aiohttp.ClientResponse) -> Dict[str, Any]:
            if resp.status in (200, 204):
                return {"ok": True, "status": resp.status}
            return {
                "ok": False,
                "error": f"HTTP {resp.status}",
                "status": resp.status,
                "body": await resp.text() if stream_token is None else "",
            }

        try:
            async with _request() as resp:
                if stream_token is None and resp.status == 401 and self.refresh_token:
                    _LOGGER.warning("401 Unauthorized, refreshing token and retrying WHEP close %s", session_url)
                    if await self._refresh_for_retry(first_try_access_token):
                        async with _request() as retry_resp:
                            return await _handle_response(retry_resp)

                return await _handle_response(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("WHEP session close failed: %s -> %s", session_url, err)
            return {"ok": False, "error": str(err), "body": ""}

    async def end_call_notify(self, call_id: str):
        payload = {"callId": call_id}
        res = await self._post("/communication-api/Call/NotifyCallEnded", payload, need_auth=True, expect="text")
        if isinstance(res, dict) and "error" in res:
            return res
        _LOGGER.debug("end_call_notify(%s) -> %s", call_id, res)
        return {"ok": True, "body": res}
