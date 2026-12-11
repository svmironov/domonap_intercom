from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import Any

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    StreamType,
)
from homeassistant.core import callback

try:
    from homeassistant.components.camera import (
        WebRTCAnswer,
        WebRTCClientConfiguration,
        WebRTCError,
        WebRTCSendMessage,
    )
except ImportError:
    WebRTCAnswer = None
    WebRTCClientConfiguration = None
    WebRTCError = None
    WebRTCSendMessage = None

from .const import API, DOMAIN, PARAM_WEBRTC_PROXY_SECRET, WEBRTC_PROXY
from .stream_access import StreamAccess, without_stream_access
from .stream_access import whep_url_from_webrtc_url as _whep_url_from_webrtc_url
from .util import scoped_device_id, scoped_entity_unique_id
from .webrtc_proxy import _resolve_upstream_session_url

_LOGGER = logging.getLogger(__name__)
_SNAPSHOT_REFRESH_INTERVAL_SECONDS = 60
CAMERA_CATEGORY_NAMES = {
    "Parking": "Parking",
    "House": "House",
    "Entrance": "Entrance",
    "None": "None",
}


@dataclass(frozen=True)
class WHEPMedia:
    media: str
    mid: str


@dataclass(frozen=True)
class WHEPOfferData:
    ice_ufrag: str
    ice_pwd: str
    medias: list[WHEPMedia]


@dataclass(frozen=True)
class WHEPSession:
    session_url: str
    offer_data: WHEPOfferData
    stream_token: str | None = field(default=None, repr=False)


async def async_setup_entry(hass, config_entry, async_add_entities):
    api = hass.data[DOMAIN][config_entry.entry_id][API]
    proxy = hass.data[DOMAIN][WEBRTC_PROXY]
    proxy_secret = config_entry.data.get(PARAM_WEBRTC_PROXY_SECRET)
    # Load both Main (favorites) and Active keys.
    # Door entities use Active so non-favorite doors remain available.
    # Checking both ensures that if keys are not favorited in the mobile app,
    # or if active keys contain stream fields / sourceId, key cameras are still loaded.
    main_keys_resp, active_keys_resp = await asyncio.gather(
        api.get_keys(keys_type="Main"),
        api.get_keys(keys_type="Active"),
        return_exceptions=True,
    )

    merged_keys: list[dict] = []
    seen_key_ids: set[str] = set()

    for resp in (main_keys_resp, active_keys_resp):
        if isinstance(resp, dict) and isinstance(resp.get("results"), list):
            for key in resp["results"]:
                if isinstance(key, dict):
                    k_id = key.get("id")
                    if k_id and k_id not in seen_key_ids:
                        seen_key_ids.add(k_id)
                        merged_keys.append(key)

    archive_sources: dict[str, str] = {}

    async def _resolve_key_stream(key: dict) -> dict:
        if not (key.get("httpVideoUrl") or key.get("webrtcVideoUrl")):
            source_id = key.get("sourceId")
            if source_id:
                try:
                    archive = await api.get_video_archive(source_id)
                    if isinstance(archive, dict) and "error" not in archive:
                        updated = dict(key)
                        if archive.get("webRtcUrl"):
                            archive_sources[key["id"]] = source_id
                            updated = without_stream_access(updated)
                            updated["webrtcVideoUrl"] = archive["webRtcUrl"]
                            updated["accessToken"] = archive.get("accessToken")
                            updated["accessTokenExpiresAtUtc"] = archive.get("accessTokenExpiresAtUtc")
                        if archive.get("hlsUrl") or archive.get("httpVideoUrl"):
                            updated["httpVideoUrl"] = archive.get("hlsUrl") or archive.get("httpVideoUrl")
                        return updated
                except Exception as ex:
                    _LOGGER.debug(
                        "Could not resolve archive streams for key %s: %s",
                        key.get("id"),
                        type(ex).__name__,
                    )
        return key

    if merged_keys:
        resolved_keys = await asyncio.gather(
            *(_resolve_key_stream(k) for k in merged_keys),
            return_exceptions=False,
        )
        key_payload = {"results": resolved_keys}
    else:
        err_resp = (
            main_keys_resp
            if (isinstance(main_keys_resp, (dict, Exception)) and not isinstance(main_keys_resp, list))
            else active_keys_resp
        )
        key_payload = err_resp if isinstance(err_resp, (dict, Exception)) else {"results": []}

    key_entities = _build_key_camera_entities(
        config_entry,
        api,
        proxy,
        proxy_secret,
        key_payload,
        archive_sources=archive_sources,
    )
    if key_entities:
        async_add_entities(key_entities, True)

    video_areas_response = await api.get_video_area()
    video_entities = await _build_video_camera_entities(
        config_entry,
        api,
        proxy,
        proxy_secret,
        video_areas_response,
    )
    if video_entities:
        async_add_entities(video_entities, True)

    return True


def _build_key_camera_entities(
    config_entry,
    api,
    proxy,
    proxy_secret: str | None,
    response,
    *,
    archive_sources: dict[str, str] | None = None,
) -> list[Camera]:
    if isinstance(response, Exception):
        _LOGGER.exception("Failed to load Domonap key cameras", exc_info=response)
        return []

    if not isinstance(response, dict):
        _LOGGER.warning(
            "Unexpected Domonap key camera payload: %s", type(response).__name__
        )
        return []

    if "error" in response:
        _log_api_error("Loading Domonap key cameras", response)
        return []

    entities: list[Camera] = []
    for key in response.get("results", []):
        key_id = key.get("id")
        name = key.get("name")
        if not key_id or not name:
            _LOGGER.debug("Skipping key camera with a missing ID or name")
            continue

        if not (key.get("httpVideoUrl") or key.get("webrtcVideoUrl")):
            continue

        camera_class = IntercomCamera
        stream_options = {}
        if key.get("webrtcVideoUrl"):
            camera_class = IntercomWebRTCCamera
            if StreamAccess.from_payload(key):
                source_id = archive_sources.get(key_id) if archive_sources else None
                stream_options["load_stream_details"] = (
                    partial(api.get_video_archive, source_id)
                    if source_id else partial(api.get_user_key, key_id)
                )
        entities.append(
            camera_class(
                api,
                key_id,
                name,
                key.get("httpVideoUrl"),
                key.get("videoPreview"),
                key,
                proxy=proxy,
                proxy_secret=proxy_secret,
                entity_unique_id=scoped_entity_unique_id(
                    config_entry,
                    str(key_id),
                ),
                **stream_options,
            )
        )

    return entities


async def _build_video_camera_entities(
    config_entry,
    api,
    proxy,
    proxy_secret: str | None,
    response,
) -> list[Camera]:
    if isinstance(response, Exception):
        _LOGGER.exception("Failed to load Domonap video areas", exc_info=response)
        return []

    if isinstance(response, dict) and "error" in response:
        _log_api_error("Loading Domonap video areas", response)
        return []

    if not isinstance(response, list):
        if response is not None:
            _LOGGER.warning(
                "Unexpected Domonap video areas payload: %s", type(response).__name__
            )
        return []

    area_tasks = []
    area_meta: list[tuple[str, str, str, str]] = []

    for area in response:
        if not isinstance(area, dict):
            continue
        folder_id = area.get("folderId")
        folder_name = area.get("folderName")
        category = area.get("category")

        if folder_id:
            area_tasks.append(api.get_folder_video_cameras(folder_id))
            area_meta.append(("folder", folder_id, folder_name or "Folder", category or "None"))
        elif category:
            area_tasks.append(api.get_user_video_cameras(category))
            area_meta.append(("category", category, "", category))

    entities: list[Camera] = []
    seen_unique_ids: set[str] = set()

    if area_tasks:
        area_responses = await asyncio.gather(*area_tasks, return_exceptions=True)

        for (area_type, area_id, folder_name, category), area_resp in zip(
            area_meta, area_responses
        ):
            if isinstance(area_resp, Exception):
                _LOGGER.exception(
                    "Failed to load Domonap cameras for %s %s",
                    area_type,
                    area_id,
                    exc_info=area_resp,
                )
                continue

            if isinstance(area_resp, dict) and "error" in area_resp:
                _log_api_error(
                    f"Loading Domonap cameras for {area_type} {area_id}", area_resp
                )
                continue

            if not isinstance(area_resp, list):
                _LOGGER.warning(
                    "Unexpected Domonap cameras payload for %s %s: %s",
                    area_type,
                    area_id,
                    type(area_resp).__name__,
                )
                continue

            category_name = (
                folder_name
                if area_type == "folder"
                else CAMERA_CATEGORY_NAMES.get(category, category)
            )
            for camera in area_resp:
                entity = _make_video_camera_entity(
                    config_entry,
                    api,
                    proxy,
                    proxy_secret,
                    camera,
                    category,
                    category_name,
                )
                if entity is None or entity.unique_id in seen_unique_ids:
                    continue

                seen_unique_ids.add(entity.unique_id)
                entities.append(entity)

    # If any area provides cameraIds not yet loaded, load them individually:
    extra_camera_ids: list[tuple[str, str, str]] = []
    for area in response:
        if isinstance(area, dict):
            c_ids = area.get("cameraIds")
            if isinstance(c_ids, list):
                f_name = area.get("folderName")
                cat = area.get("category") or "None"
                cat_name = f_name or CAMERA_CATEGORY_NAMES.get(cat, cat)
                for cid in c_ids:
                    if (
                        isinstance(cid, str)
                        and f"video_camera_{cid}" not in seen_unique_ids
                    ):
                        extra_camera_ids.append((cid, cat, cat_name))

    if extra_camera_ids:
        extra_resps = await asyncio.gather(
            *(api.get_user_video_camera(cid) for cid, _, _ in extra_camera_ids),
            return_exceptions=True,
        )
        for (cid, cat, cat_name), cam_resp in zip(extra_camera_ids, extra_resps):
            if isinstance(cam_resp, dict) and "error" not in cam_resp:
                entity = _make_video_camera_entity(
                    config_entry,
                    api,
                    proxy,
                    proxy_secret,
                    cam_resp,
                    cat,
                    cat_name,
                )
                if entity is not None and entity.unique_id not in seen_unique_ids:
                    seen_unique_ids.add(entity.unique_id)
                    entities.append(entity)

    return entities


def _make_video_camera_entity(
    config_entry,
    api,
    proxy,
    proxy_secret: str | None,
    camera: dict,
    category: str,
    category_name: str,
):
    if not isinstance(camera, dict):
        return None

    camera_id = camera.get("id")
    name = camera.get("name")
    if not camera_id or not name:
        _LOGGER.debug("Skipping Domonap video camera with a missing ID or name")
        return None

    if not (camera.get("httpVideoUrl") or camera.get("webrtcVideoUrl")):
        return None

    entity_unique_id = f"video_camera_{camera_id}"
    camera_data = dict(camera)
    camera_data["category"] = category
    camera_data["categoryName"] = category_name
    camera_data["source"] = "video_tab"

    camera_class = IntercomCamera
    stream_options = {}
    if camera.get("webrtcVideoUrl"):
        camera_class = IntercomWebRTCCamera
        if StreamAccess.from_payload(camera):
            stream_options["load_stream_details"] = partial(api.get_user_video_camera, camera_id)
    return camera_class(
        api,
        entity_unique_id,
        name,
        camera.get("httpVideoUrl"),
        camera.get("videoPreviewUrl"),
        camera_data,
        proxy=proxy,
        proxy_secret=proxy_secret,
        entity_unique_id=scoped_entity_unique_id(
            config_entry,
            entity_unique_id,
        ),
        device_identifier=entity_unique_id,
        device_name=name,
        device_model="Video Camera",
        video_camera_id=camera_id,
        **stream_options,
    )


def _log_api_error(context: str, response: dict) -> None:
    _LOGGER.warning(
        "%s failed: %s",
        context,
        response.get("error"),
    )


class IntercomCamera(Camera):
    _attr_has_entity_name = True
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_frontend_stream_type = StreamType.HLS
    _attr_motion_detection_enabled = False
    _attr_translation_key = "camera"

    def __init__(
        self,
        api,
        key_id: str,
        name: str,
        stream_url: str | None,
        snapshot_url: str | None,
        key_data: dict,
        proxy=None,
        proxy_secret: str | None = None,
        *,
        entity_unique_id: str | None = None,
        device_identifier: str | None = None,
        device_name: str | None = None,
        device_model: str = "Intercom Device",
        video_camera_id: str | None = None,
    ):
        super().__init__()
        self._api = api
        self._key_id = key_id
        self._entity_unique_id = entity_unique_id or key_id
        self._name = name
        self._stream_url = stream_url
        self._snapshot_url = snapshot_url
        self._video_camera_id = video_camera_id
        self._snapshot_refresh_lock = asyncio.Lock()
        self._next_snapshot_refresh = 0.0
        self._key_data = without_stream_access(key_data)
        self._source_id = key_data.get("sourceId")
        self._proxy = proxy
        self._proxy_secret = proxy_secret
        self._proxy_stream_path: str | None = None
        self._proxy_stream_url: str | None = None
        self._device_identifier = device_identifier or key_id
        self._device_name = device_name or name
        self._device_model = device_model

    @property
    def source_id(self) -> str | None:
        return self._source_id

    async def async_get_video_archive(self) -> dict[str, Any] | None:
        if not self._source_id:
            return None
        return await self._api.get_video_archive(self._source_id)

    @property
    def extra_state_attributes(self):
        attributes = dict(self._key_data)
        if self._source_id and "source_id" not in attributes:
            attributes["source_id"] = self._source_id
        if self._proxy_stream_path:
            attributes["go2rtc_webrtc_path"] = self._proxy_stream_path
        if self._proxy_stream_url:
            attributes["go2rtc_webrtc_url"] = self._proxy_stream_url
        return attributes

    @property
    def unique_id(self):
        return self._entity_unique_id

    async def async_camera_image(self, width=None, height=None):
        snapshot_url = self._snapshot_url
        if not snapshot_url:
            return None

        response = await self._api.fetch_external_bytes(snapshot_url)
        if response.get("status") == 404:
            refreshed_url = await self._async_refresh_snapshot_url(snapshot_url)
            if refreshed_url:
                response = await self._api.fetch_external_bytes(refreshed_url)

        if response["ok"]:
            _LOGGER.debug("Successfully fetched snapshot for %s", self._name)
            return response["body"]

        _LOGGER.error(
            "Failed to fetch snapshot for %s: %s",
            self._name,
            response.get("error"),
        )
        return None

    async def _async_refresh_snapshot_url(self, failed_url: str) -> str | None:
        async with self._snapshot_refresh_lock:
            # Another request may already have replaced the URL that returned 404.
            if self._snapshot_url != failed_url:
                return self._snapshot_url

            now = monotonic()
            if now < self._next_snapshot_refresh:
                return None
            self._next_snapshot_refresh = now + _SNAPSHOT_REFRESH_INTERVAL_SECONDS

            try:
                if self._video_camera_id is None:
                    details = await self._api.get_user_key(self._key_id)
                    field_name = "videoPreview"
                else:
                    details = await self._api.get_user_video_camera(self._video_camera_id)
                    field_name = "videoPreviewUrl"
            except Exception as err:
                _LOGGER.debug(
                    "Could not refresh snapshot URL for %s: %s",
                    self._name,
                    type(err).__name__,
                )
                return None

            if not isinstance(details, dict) or "error" in details:
                return None
            preview = details.get(field_name)
            if not isinstance(preview, str) or not preview.strip():
                return None

            self._snapshot_url = preview.strip()
            self._key_data[field_name] = self._snapshot_url
            return self._snapshot_url

    async def stream_source(self):
        return self._stream_url or None

    @property
    def supported_features(self):
        return self._attr_supported_features

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, scoped_device_id(self._api.config_entry_id, self._device_identifier))},
            "name": self._device_name,
            "manufacturer": "Domonap",
            "model": self._device_model,
        }

    async def async_update(self):
        _LOGGER.debug(f"Updating camera: {self._name}")


class IntercomWebRTCCamera(IntercomCamera):
    _attr_frontend_stream_type = getattr(StreamType, "WEB_RTC", StreamType.HLS)

    def __init__(
        self,
        api,
        key_id: str,
        name: str,
        stream_url: str | None,
        snapshot_url: str | None,
        key_data: dict,
        *,
        load_stream_details: Callable[[], Awaitable[dict]] | None = None,
        **kwargs,
    ):
        super().__init__(
            api,
            key_id,
            name,
            stream_url,
            snapshot_url,
            key_data,
            **kwargs,
        )
        self._whep_url = _whep_url_from_webrtc_url(key_data["webrtcVideoUrl"])
        self._stream_access = StreamAccess.from_payload(key_data)
        self._load_stream_details = load_stream_details
        self._stream_access_lock = asyncio.Lock()
        self._webrtc_sessions: dict[str, WHEPSession] = {}
        self._pending_candidates = defaultdict(list)
        self._offer_tokens = {}
        self._offer_tasks: set[asyncio.Task] = set()
        self._close_tasks: set[asyncio.Task] = set()
        self._removing = False
        if self._proxy and self._proxy_secret:
            self._proxy_stream_path = self._proxy.register_camera(
                self._proxy_secret,
                self.unique_id,
                self._api,
                self._whep_url,
                resolve_stream=self._resolve_whep_stream,
            )
            self._proxy_stream_url = self._proxy.get_proxy_url(
                self._proxy_secret,
                self.unique_id,
            )

    async def _resolve_whep_stream(self) -> tuple[str, str | None]:
        async with self._stream_access_lock:
            access = self._stream_access
            stream_token = access.usable_token() if access else None
            if access is not None and stream_token is None and self._load_stream_details:
                try:
                    details = await self._load_stream_details()
                except Exception as err:
                    _LOGGER.debug("Could not refresh Domonap video access: %s", type(err).__name__)
                else:
                    if isinstance(details, dict) and "error" not in details:
                        stream_url = details.get("webrtcVideoUrl") or details.get("webRtcUrl")
                        if isinstance(stream_url, str) and stream_url:
                            self._whep_url = _whep_url_from_webrtc_url(stream_url)
                            self._stream_access = StreamAccess.from_payload(details)
                            if self._stream_access:
                                stream_token = self._stream_access.usable_token()
            return self._whep_url, stream_token

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        if self._removing:
            return
        if session_id in self._webrtc_sessions:
            self.close_webrtc_session(session_id)
        token = object()
        self._offer_tokens[session_id] = token
        task = asyncio.current_task()
        self._offer_tasks.add(task)
        try:
            await self._async_process_offer(offer_sdp, session_id, send_message, token)
        finally:
            self._offer_tasks.discard(task)
            if self._offer_tokens.get(session_id) is token:
                self._offer_tokens.pop(session_id, None)
                self._pending_candidates.pop(session_id, None)

    async def _async_process_offer(self, offer_sdp, session_id, send_message, token):
        if WebRTCAnswer is None or WebRTCError is None:
            _LOGGER.error("Home Assistant WebRTC API is not available")
            return

        offer_data = _parse_offer_sdp(offer_sdp)
        whep_url, stream_token = await self._resolve_whep_stream()
        response = await self._api.create_whep_session(
            whep_url, offer_sdp, stream_token=stream_token
        )
        if not response["ok"]:
            send_message(
                WebRTCError(
                    "domonap_webrtc_offer_failed",
                    f"Domonap WHEP offer failed: {response.get('error')}",
                )
            )
            return

        if self._removing or self._offer_tokens.get(session_id) is not token:
            await self._async_close_whep_session(
                _resolve_upstream_session_url(whep_url, response["location"]),
                stream_token,
            )
            return

        self._webrtc_sessions[session_id] = WHEPSession(
            session_url=_resolve_upstream_session_url(
                whep_url,
                response["location"],
            ),
            offer_data=offer_data,
            stream_token=stream_token,
        )
        send_message(WebRTCAnswer(response["answer_sdp"]))

        pending_candidates = self._pending_candidates.pop(session_id, [])
        if pending_candidates:
            await self._async_send_webrtc_candidates(session_id, pending_candidates)

    @callback
    def _async_get_webrtc_client_configuration(self):
        if WebRTCClientConfiguration is None:
            return super()._async_get_webrtc_client_configuration()

        return WebRTCClientConfiguration(data_channel="domonap")

    async def async_on_webrtc_candidate(self, session_id: str, candidate) -> None:
        if self._removing or not getattr(candidate, "candidate", None):
            return

        if session_id not in self._webrtc_sessions:
            self._pending_candidates[session_id].append(candidate)
            return

        await self._async_send_webrtc_candidates(session_id, [candidate])

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        self._offer_tokens.pop(session_id, None)
        self._pending_candidates.pop(session_id, None)
        whep_session = self._webrtc_sessions.pop(session_id, None)
        if whep_session is None:
            return

        task = self.hass.async_create_task(
            self._async_close_whep_session(whep_session.session_url, whep_session.stream_token)
        )
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    async def async_will_remove_from_hass(self) -> None:
        self._removing = True
        self._offer_tokens.clear()
        await asyncio.gather(*self._offer_tasks, return_exceptions=True)
        for session_id in list(self._webrtc_sessions):
            self.close_webrtc_session(session_id)
        await asyncio.gather(*self._close_tasks, return_exceptions=True)
        self._pending_candidates.clear()
        await super().async_will_remove_from_hass()
        if self._proxy and self._proxy_secret:
            self._proxy.unregister_camera(self._proxy_secret, self.unique_id)

    async def _async_send_webrtc_candidates(self, session_id: str, candidates) -> None:
        whep_session = self._webrtc_sessions.get(session_id)
        if whep_session is None:
            return

        sdp_fragment = _generate_sdp_fragment(whep_session.offer_data, candidates)
        if not sdp_fragment:
            return

        response = await self._api.send_whep_candidates(
            whep_session.session_url,
            sdp_fragment,
            stream_token=whep_session.stream_token,
        )
        if not response["ok"]:
            _LOGGER.warning(
                "Domonap WHEP candidate failed for %s: %s",
                self._name,
                response.get("error"),
            )

    async def _async_close_whep_session(
        self, session_url: str, stream_token: str | None
    ) -> None:
        response = await self._api.close_whep_session(session_url, stream_token=stream_token)
        if not response["ok"]:
            _LOGGER.debug(
                "Domonap WHEP session close failed for %s: %s",
                self._name,
                response.get("error"),
            )


def _parse_offer_sdp(offer_sdp: str) -> WHEPOfferData:
    ice_ufrag = ""
    ice_pwd = ""
    medias: list[WHEPMedia] = []

    for line in offer_sdp.split("\r\n"):
        if line.startswith("m="):
            medias.append(WHEPMedia(media=line[2:], mid=str(len(medias))))
        elif line.startswith("a=mid:") and medias:
            medias[-1] = WHEPMedia(media=medias[-1].media, mid=line[6:])
        elif not ice_ufrag and line.startswith("a=ice-ufrag:"):
            ice_ufrag = line[len("a=ice-ufrag:"):]
        elif not ice_pwd and line.startswith("a=ice-pwd:"):
            ice_pwd = line[len("a=ice-pwd:"):]

    return WHEPOfferData(ice_ufrag=ice_ufrag, ice_pwd=ice_pwd, medias=medias)


def _generate_sdp_fragment(offer_data: WHEPOfferData, candidates) -> str | None:
    candidates_by_media = defaultdict(list)

    for candidate in candidates:
        candidate_value = getattr(candidate, "candidate", None)
        if not candidate_value:
            continue

        media_index = _candidate_media_index(offer_data, candidate)
        if media_index is None:
            continue
        if media_index < 0 or media_index >= len(offer_data.medias):
            continue

        candidates_by_media[media_index].append(candidate_value)

    if not candidates_by_media:
        return None

    fragment = f"a=ice-ufrag:{offer_data.ice_ufrag}\r\n"
    if offer_data.ice_pwd:
        fragment += f"a=ice-pwd:{offer_data.ice_pwd}\r\n"

    for media_index, media in enumerate(offer_data.medias):
        if media_index not in candidates_by_media:
            continue

        fragment += f"m={media.media}\r\n"
        fragment += f"a=mid:{media.mid}\r\n"
        for candidate_value in candidates_by_media[media_index]:
            fragment += f"a={candidate_value}\r\n"

    return fragment


def _candidate_media_index(offer_data: WHEPOfferData, candidate) -> int | None:
    media_index = getattr(candidate, "sdp_m_line_index", None)
    if media_index is not None:
        return media_index

    candidate_mid = getattr(candidate, "sdp_mid", None)
    if candidate_mid is None:
        return 0 if offer_data.medias else None

    for index, media in enumerate(offer_data.medias):
        if media.mid == candidate_mid:
            return index

    if str(candidate_mid).isdigit():
        return int(candidate_mid)

    return None
