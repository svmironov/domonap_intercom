from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urljoin
from uuid import uuid4

from aiohttp import hdrs, web
from aiohttp_cors import CorsViewMixin
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.cors import KEY_ALLOW_CONFIGURED_CORS
from homeassistant.components.http.view import request_handler_factory
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

try:
    from homeassistant.helpers.network import NoURLAvailableError, get_url
except ImportError:  # pragma: no cover - depends on HA version
    NoURLAvailableError = ValueError
    get_url = None


@dataclass(slots=True)
class WebRTCProxyTarget:
    api: object
    camera_id: str
    whep_url: str
    resolve_stream: Callable[[], Awaitable[tuple[str, str | None]]] | None = None


@dataclass(slots=True)
class WebRTCProxySession:
    api: object
    upstream_session_url: str
    stream_token: str | None = field(default=None, repr=False)


class DomonapWebRTCProxy:
    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._targets: dict[tuple[str, str], WebRTCProxyTarget] = {}
        self._sessions: dict[str, WebRTCProxySession] = {}
        self._target_tasks: dict[asyncio.Task, object] = {}

    def register_camera(
        self,
        proxy_secret: str,
        camera_id: str,
        api: object,
        whep_url: str,
        *,
        resolve_stream: Callable[[], Awaitable[tuple[str, str | None]]] | None = None,
    ) -> str:
        self._targets[(proxy_secret, camera_id)] = WebRTCProxyTarget(
            api=api,
            camera_id=camera_id,
            whep_url=whep_url,
            resolve_stream=resolve_stream,
        )
        return self.get_proxy_path(proxy_secret, camera_id)

    def unregister_camera(self, proxy_secret: str, camera_id: str) -> None:
        self._targets.pop((proxy_secret, camera_id), None)

    async def close_for_api(self, api) -> None:
        """Remove targets first so in-flight offers cannot leave new sessions."""
        for key, target in list(self._targets.items()):
            if target.api is api:
                self._targets.pop(key, None)
        await asyncio.gather(
            *(task for task, owner in list(self._target_tasks.items()) if owner is api),
            return_exceptions=True,
        )
        await asyncio.gather(
            *(self.delete_session(key) for key, session in list(self._sessions.items())
              if session.api is api),
            return_exceptions=True,
        )

    def get_proxy_path(self, proxy_secret: str, camera_id: str) -> str:
        return f"/api/{DOMAIN}/webrtc_proxy/{proxy_secret}/{camera_id}/whep"

    def get_proxy_url(self, proxy_secret: str, camera_id: str) -> str | None:
        path = self.get_proxy_path(proxy_secret, camera_id)
        if get_url is None:
            return None

        try:
            return f"{get_url(self._hass, prefer_external=False)}{path}"
        except (NoURLAvailableError, TypeError, ValueError):
            try:
                return f"{get_url(self._hass, prefer_external=True)}{path}"
            except (NoURLAvailableError, TypeError, ValueError):
                _LOGGER.debug("Unable to build Domonap WebRTC proxy URL", exc_info=True)
                return None

    async def create_session(
        self,
        proxy_secret: str,
        camera_id: str,
        offer_sdp: str,
    ) -> tuple[int, dict[str, str], str]:
        with self._track_target_request(proxy_secret, camera_id) as target:
            return await self._create_session(proxy_secret, camera_id, offer_sdp, target)

    async def ice_options(self, proxy_secret: str, camera_id: str) -> web.Response:
        with self._track_target_request(proxy_secret, camera_id) as target:
            whep_url, stream_token = await self._resolve_stream(proxy_secret, camera_id, target)
            if stream_token is None:
                raise web.HTTPMethodNotAllowed("OPTIONS", ["POST"])

            response = await target.api.get_whep_ice_links(whep_url, stream_token=stream_token)
            if not response.get("ok"):
                raise web.HTTPBadGateway(text=str(response.get("error", "WHEP options failed")))
            return web.Response(
                status=response["status"],
                headers=[("Link", link) for link in response["links"]],
            )

    @contextmanager
    def _track_target_request(
        self, proxy_secret: str, camera_id: str
    ) -> Iterator[WebRTCProxyTarget]:
        target = self._targets.get((proxy_secret, camera_id))
        if target is None:
            raise web.HTTPNotFound(text="Unknown camera stream")

        task = asyncio.current_task()
        self._target_tasks[task] = target.api
        try:
            yield target
        finally:
            self._target_tasks.pop(task, None)

    async def _resolve_stream(
        self, proxy_secret: str, camera_id: str, target: WebRTCProxyTarget
    ) -> tuple[str, str | None]:
        if target.resolve_stream is None:
            return target.whep_url, None
        stream = await target.resolve_stream()
        if self._targets.get((proxy_secret, camera_id)) is not target:
            raise web.HTTPNotFound(text="Camera stream was removed")
        return stream

    async def _create_session(self, proxy_secret, camera_id, offer_sdp, target):
        whep_url, stream_token = await self._resolve_stream(proxy_secret, camera_id, target)
        auth = {"stream_token": stream_token} if stream_token is not None else {}
        response = await target.api.create_whep_session(whep_url, offer_sdp, **auth)
        if not response.get("ok"):
            _LOGGER.warning(
                "Domonap WebRTC proxy offer failed for %s: %s",
                camera_id,
                response.get("error"),
            )
            raise web.HTTPBadGateway(text=str(response.get("error", "WHEP offer failed")))

        upstream_session_url = _resolve_upstream_session_url(whep_url, response["location"])
        if self._targets.get((proxy_secret, camera_id)) is not target:
            await target.api.close_whep_session(upstream_session_url, **auth)
            raise web.HTTPNotFound(text="Camera stream was removed")

        session_id = uuid4().hex
        session_url = self._session_url(session_id)
        self._sessions[session_id] = WebRTCProxySession(
            api=target.api,
            upstream_session_url=upstream_session_url,
            stream_token=stream_token,
        )
        headers = {
            "Content-Type": "application/sdp",
            "Location": session_url,
        }
        return 201, headers, response["answer_sdp"]

    async def patch_session(self, session_id: str, sdp_fragment: str) -> web.Response:
        session = self._sessions.get(session_id)
        if session is None:
            raise web.HTTPNotFound(text="Unknown WebRTC session")

        auth = {"stream_token": session.stream_token} if session.stream_token is not None else {}
        response = await session.api.send_whep_candidates(
            session.upstream_session_url,
            sdp_fragment,
            **auth,
        )
        if not response.get("ok"):
            raise web.HTTPBadGateway(
                text=str(response.get("error", "WHEP candidate patch failed"))
            )

        return web.Response(status=response.get("status", 204))

    async def delete_session(self, session_id: str) -> web.Response:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return web.Response(status=204)

        auth = {"stream_token": session.stream_token} if session.stream_token is not None else {}
        response = await session.api.close_whep_session(session.upstream_session_url, **auth)
        if not response.get("ok"):
            _LOGGER.debug(
                "Domonap WebRTC proxy close failed for %s: %s",
                session_id,
                response.get("error"),
            )
            return web.Response(status=502, text=str(response.get("error", "")))

        return web.Response(status=response.get("status", 204))

    def _session_url(self, session_id: str) -> str:
        return f"/api/{DOMAIN}/webrtc_proxy/session/{session_id}"


def _resolve_upstream_session_url(whep_url: str, location: str) -> str:
    base_url = whep_url if whep_url.endswith("/") else f"{whep_url}/"
    return urljoin(base_url, location)


class DomonapWebRTCProxyView(HomeAssistantView):
    url = f"/api/{DOMAIN}/webrtc_proxy/{{proxy_secret}}/{{camera_id}}/whep"
    name = f"api:{DOMAIN}:webrtc_proxy_offer"
    requires_auth = False

    def __init__(self, proxy: DomonapWebRTCProxy) -> None:
        self._proxy = proxy

    def register(self, hass: HomeAssistant, app: web.Application, router: web.UrlDispatcher) -> None:
        # A combined view lets CORS preflight and WHEP discovery share OPTIONS.
        post = request_handler_factory(hass, self, self.post)
        options = request_handler_factory(hass, self, self.options)

        class OfferRoute(web.View, CorsViewMixin):
            async def post(self) -> web.Response:
                return await post(self.request)

            async def options(self) -> web.Response:
                if hdrs.ACCESS_CONTROL_REQUEST_METHOD in self.request.headers:
                    return await super().options()
                return await options(self.request)

        route = router.add_view(self.url, OfferRoute)
        if allow_cors := app.get(KEY_ALLOW_CONFIGURED_CORS):
            allow_cors(route)

    async def options(self, request: web.Request, proxy_secret: str, camera_id: str) -> web.Response:
        return await self._proxy.ice_options(proxy_secret, camera_id)

    async def post(self, request: web.Request, proxy_secret: str, camera_id: str) -> web.Response:
        offer_sdp = await request.text()
        status, headers, body = await self._proxy.create_session(
            proxy_secret,
            camera_id,
            offer_sdp,
        )
        if headers.get("Location", "").startswith("/"):
            headers["Location"] = str(
                request.url.with_path(headers["Location"]).with_query({})
            )
        return web.Response(status=status, headers=headers, text=body)


class DomonapWebRTCProxySessionView(HomeAssistantView):
    url = f"/api/{DOMAIN}/webrtc_proxy/session/{{session_id}}"
    name = f"api:{DOMAIN}:webrtc_proxy_session"
    requires_auth = False

    def __init__(self, proxy: DomonapWebRTCProxy) -> None:
        self._proxy = proxy

    async def patch(self, request: web.Request, session_id: str) -> web.Response:
        return await self._proxy.patch_session(session_id, await request.text())

    async def delete(self, request: web.Request, session_id: str) -> web.Response:
        return await self._proxy.delete_session(session_id)
