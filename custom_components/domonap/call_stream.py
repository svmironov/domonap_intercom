"""Authorize protected incoming-call preview streams through the local proxy."""

import asyncio
import logging
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import web

from .stream_access import StreamAccess, whep_url_from_webrtc_url, without_stream_access

_LOGGER = logging.getLogger(__name__)
_MAX_CALL_STREAM_SECONDS = 300


class CallStreamProxy:
    """Keep the most recent protected call preview scoped to this consumer."""

    def __init__(self, proxy, secret: str | None, api) -> None:
        self._proxy = proxy
        self._secret = secret
        self._api = api
        self._call_id: str | None = None
        self._target_id: str | None = None
        self._expiration: asyncio.TimerHandle | None = None

    def prepare(self, push_data: dict) -> dict:
        public_data = without_stream_access(push_data)
        self.clear()
        if self._proxy is None or not self._secret:
            return public_data

        access = StreamAccess.from_payload(push_data)
        url = push_data.get("WebrtcVideoUrl") or push_data.get("webrtcVideoUrl")
        if access is None or not access.usable_token() or not isinstance(url, str):
            return public_data

        loop = asyncio.get_running_loop()
        lifetime = _MAX_CALL_STREAM_SECONDS
        if access.expires_at is not None:
            remaining = (access.expires_at - datetime.now(timezone.utc)).total_seconds()
            lifetime = min(lifetime, remaining)
        if lifetime <= 0:
            return public_data
        deadline = loop.time() + lifetime

        target_id = f"call-{uuid4().hex}"
        try:
            whep_url = whep_url_from_webrtc_url(url)
            parsed = urlsplit(whep_url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
            ):
                return public_data

            async def resolve_stream() -> tuple[str, str]:
                token = access.usable_token()
                if token is None or loop.time() >= deadline:
                    raise web.HTTPNotFound(text="Incoming call preview expired")
                return whep_url, token

            path = self._proxy.register_camera(
                self._secret, target_id, self._api, whep_url, resolve_stream=resolve_stream
            )
            local_url = self._proxy.get_proxy_url(self._secret, target_id) or path
        except Exception:
            self._proxy.unregister_camera(self._secret, target_id)
            _LOGGER.debug("Unable to register Domonap incoming call video proxy")
            return public_data

        self._call_id = self._extract_call_id(push_data)
        self._target_id = target_id
        self._expiration = loop.call_at(deadline, self.clear)
        public_data.setdefault("OriginalWebrtcVideoUrl", url)
        public_data["WebrtcVideoUrl"] = local_url
        public_data["webrtcVideoUrl"] = local_url
        return public_data

    def clear(self, ended_call: dict | None = None) -> None:
        if self._target_id is None:
            return
        if ended_call is not None:
            call_id = self._extract_call_id(ended_call)
            if call_id and self._call_id and call_id != self._call_id:
                return
        if self._expiration is not None:
            self._expiration.cancel()
        self._proxy.unregister_camera(self._secret, self._target_id)
        self._expiration = None
        self._target_id = None
        self._call_id = None

    @staticmethod
    def _extract_call_id(push_data: dict) -> str | None:
        value = push_data.get("CallId") or push_data.get("callId")
        return (str(value).strip() or None) if value is not None else None
