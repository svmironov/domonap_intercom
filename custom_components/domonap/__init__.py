from __future__ import annotations

import asyncio
import logging
from secrets import token_urlsafe
from typing import Optional

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .auth_errors import ACCOUNT_BLOCKED, ACCOUNT_DEACTIVATED
from .const import (
    DOMAIN,
    API,
    CALL_CONTROLLER,
    AUTH_MODE_PHONE,
    AUTH_MODE_PANEL,
    PARAM_AUTH_MODE,
    PARAM_ACCESS_TOKEN,
    PARAM_DEVICE_TOKEN,
    PARAM_INSTANCE_ID,
    PARAM_REFRESH_TOKEN,
    PARAM_REFRESH_EXPIRATION,
    PARAM_PANEL_USER_ID,
    PARAM_PANEL_NAME,
    PARAM_PANEL_DEVICE_INFO,
    MEDIA_PROXY,
    PARAM_WEBRTC_PROXY_SECRET,
    PLATFORMS,
    WEBRTC_PROXY,
    OPT_EXTERNAL_SIP_ENABLED,
    OPT_EXTERNAL_SIP_USER,
    OPT_EXTERNAL_SIP_PASSWORD,
    OPT_EXTERNAL_SIP_DOMAIN,
    OPT_EXTERNAL_SIP_TRANSPORT,
    OPT_EXTERNAL_SIP_CALL_NUMBER,
    EXTERNAL_SIP_TRANSPORT_UDP,
    OPT_CALL_END_MODE,
    CALL_END_MODE_ANSWER,
)

_LOGGER = logging.getLogger(__name__)

REAUTH_NOTIFICATION_TITLE = "Domonap: требуется повторная авторизация"
REAUTH_NOTIFICATION_MESSAGE = (
    "Refresh token отсутствует или недействителен. "
    "Выполните повторную авторизацию интеграции Domonap в Home Assistant."
)
_ACCOUNT_REAUTH_MESSAGES = {
    ACCOUNT_BLOCKED: "Ваш аккаунт заблокирован, обратитесь в службу поддержки",
    ACCOUNT_DEACTIVATED: "Аккаунт был отключён. Вы можете восстановить его в приложении Domonap.",
}


def _reauth_notification_id(entry: ConfigEntry) -> str:
    return f"{DOMAIN}_{entry.entry_id}_reauth_required"


def _create_reauth_notification(
    hass: HomeAssistant, entry: ConfigEntry, message: str
) -> None:
    persistent_notification.async_create(
        hass,
        message,
        title=REAUTH_NOTIFICATION_TITLE,
        notification_id=_reauth_notification_id(entry),
    )


def _dismiss_reauth_notification(hass: HomeAssistant, entry: ConfigEntry) -> None:
    persistent_notification.async_dismiss(hass, _reauth_notification_id(entry))


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    # Token refresh updates entry.data too; it must not restart connections or
    # re-fetch the startup-only door list.
    if runtime.get("options") != dict(entry.options):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})

    from .actions import async_setup_actions
    from .media_proxy import DomonapMediaProxy, DomonapMediaProxyView
    from .webrtc_proxy import DomonapWebRTCProxy, DomonapWebRTCProxySessionView, DomonapWebRTCProxyView

    await async_setup_actions(hass)
    proxy = DomonapWebRTCProxy(hass)
    hass.data[DOMAIN][WEBRTC_PROXY] = proxy
    hass.http.register_view(DomonapWebRTCProxyView(proxy))
    hass.http.register_view(DomonapWebRTCProxySessionView(proxy))
    media_proxy = DomonapMediaProxy(hass)
    hass.data[DOMAIN][MEDIA_PROXY] = media_proxy
    hass.http.register_view(DomonapMediaProxyView(media_proxy))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .api import IntercomAPI, is_android_guid
    from .notify_consumer import IntercomNotifyConsumer
    from .panel_api import RubetekPanelIntercomAPI
    from .panel_runtime_consumer import RubetekPanelRuntimeConsumer
    from .panel_call_controller import PanelCallController
    from .util import migrate_panel_entity_unique_ids, migrate_device_identifiers

    hass.data[DOMAIN].setdefault(entry.entry_id, {})

    # Entries created before panel support have no auth_mode and therefore keep
    # the exact legacy phone/SMS behavior from main.
    auth_mode = entry.data.get(PARAM_AUTH_MODE, AUTH_MODE_PHONE)

    if auth_mode == AUTH_MODE_PANEL:
        api = RubetekPanelIntercomAPI(
            instance_id=entry.data.get(PARAM_INSTANCE_ID),
            device_info=entry.data.get(PARAM_PANEL_DEVICE_INFO),
        )
        api.panel = {
            key: value
            for key, value in {
                "userId": entry.data.get(PARAM_PANEL_USER_ID),
                "name": entry.data.get(PARAM_PANEL_NAME),
            }.items()
            if value is not None
        }
    else:
        stored_device_token = entry.data.get(PARAM_DEVICE_TOKEN)
        api = IntercomAPI(
            device_token=(
                stored_device_token if is_android_guid(stored_device_token) else None
            ),
            instance_id=entry.data.get(PARAM_INSTANCE_ID),
        )

    api.config_entry_id = entry.entry_id
    new_data = dict(entry.data)
    if not new_data.get(PARAM_WEBRTC_PROXY_SECRET):
        new_data[PARAM_WEBRTC_PROXY_SECRET] = token_urlsafe(24)
    if not new_data.get(PARAM_INSTANCE_ID):
        new_data[PARAM_INSTANCE_ID] = api.instance_id

    if auth_mode == AUTH_MODE_PANEL:
        new_data[PARAM_AUTH_MODE] = AUTH_MODE_PANEL
        new_data[PARAM_PANEL_DEVICE_INFO] = api.device_info
        new_data.pop(PARAM_DEVICE_TOKEN, None)
    else:
        if not is_android_guid(new_data.get(PARAM_DEVICE_TOKEN)):
            if new_data.get(PARAM_DEVICE_TOKEN):
                _LOGGER.info("Replacing legacy Domonap DeviceToken with Android GUID")
            new_data[PARAM_DEVICE_TOKEN] = api.device_token

    if new_data != entry.data:
        hass.config_entries.async_update_entry(entry, data=new_data)

    # Scope registry unique IDs before platforms are loaded. This preserves the
    # current entity_id names while making duplicate DoorId/KeyId/camera ids from
    # multiple Rubetek accounts legal in Home Assistant.
    if auth_mode == AUTH_MODE_PANEL:
        migrate_panel_entity_unique_ids(hass, entry)

    migrate_device_identifiers(hass, entry)

    api.set_tokens(
        new_data.get(PARAM_ACCESS_TOKEN),
        new_data.get(PARAM_REFRESH_TOKEN),
        new_data.get(PARAM_REFRESH_EXPIRATION),
    )
    # How relay actions end the active call: accept first (mutes the panel,
    # BYE afterwards) or decline right away (603, faster on flaky SIP).
    api.call_end_mode = entry.options.get(OPT_CALL_END_MODE, CALL_END_MODE_ANSWER)
    setup_complete = False

    def reauth_message() -> str:
        return _ACCOUNT_REAUTH_MESSAGES.get(api.session_auth_error, REAUTH_NOTIFICATION_MESSAGE)

    def update_entry(
        access_token: Optional[str],
        refresh_token: Optional[str],
        refresh_expiration_date: Optional[str],
    ) -> None:
        nonlocal setup_complete
        _LOGGER.debug("Updating entry tokens in config_entry data")
        updated = dict(entry.data)
        updated.setdefault(PARAM_INSTANCE_ID, api.instance_id)
        if auth_mode == AUTH_MODE_PANEL:
            updated[PARAM_AUTH_MODE] = AUTH_MODE_PANEL
            updated[PARAM_PANEL_DEVICE_INFO] = api.device_info
            if api.panel.get("userId"):
                updated[PARAM_PANEL_USER_ID] = api.panel["userId"]
            if api.panel.get("name"):
                updated[PARAM_PANEL_NAME] = api.panel["name"]
            updated.pop(PARAM_DEVICE_TOKEN, None)
        else:
            updated.setdefault(PARAM_DEVICE_TOKEN, api.device_token)

        if access_token and refresh_token and refresh_expiration_date:
            updated.update(
                {
                    PARAM_ACCESS_TOKEN: access_token,
                    PARAM_REFRESH_TOKEN: refresh_token,
                    PARAM_REFRESH_EXPIRATION: refresh_expiration_date,
                }
            )
            _dismiss_reauth_notification(hass, entry)
        else:
            updated.pop(PARAM_ACCESS_TOKEN, None)
            updated.pop(PARAM_REFRESH_TOKEN, None)
            updated.pop(PARAM_REFRESH_EXPIRATION, None)
            _create_reauth_notification(hass, entry, reauth_message())
            if setup_complete and hasattr(entry, "async_start_reauth"):
                entry.async_start_reauth(hass)
        hass.config_entries.async_update_entry(entry, data=updated)

    api.token_update_callback = update_entry
    if not api.has_valid_refresh_token():
        api.mark_session_expired("refresh token missing or expired")
        raise ConfigEntryAuthFailed(REAUTH_NOTIFICATION_MESSAGE)
    _dismiss_reauth_notification(hass, entry)

    try:
        keys = await api.get_keys()
        if "error" in keys:
            raise ConfigEntryNotReady("Could not load Domonap doors")
    except Exception as err:
        await api.close()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if api._refresh_token_invalid:
            raise ConfigEntryAuthFailed(reauth_message()) from err
        raise ConfigEntryNotReady("Could not load Domonap doors") from err

    call_controller = None
    if auth_mode == AUTH_MODE_PANEL:
        options = entry.options
        call_controller = PanelCallController(
            hass,
            api,
            config_entry_id=entry.entry_id,
            enabled=options.get(OPT_EXTERNAL_SIP_ENABLED, False),
            user=options.get(OPT_EXTERNAL_SIP_USER, ""),
            password=options.get(OPT_EXTERNAL_SIP_PASSWORD, ""),
            domain=options.get(OPT_EXTERNAL_SIP_DOMAIN, ""),
            transport=options.get(
                OPT_EXTERNAL_SIP_TRANSPORT, EXTERNAL_SIP_TRANSPORT_UDP
            ),
            call_number=options.get(OPT_EXTERNAL_SIP_CALL_NUMBER, ""),
        )
        try:
            await call_controller.start()
        except Exception:
            # External SIP is optional.  Keep cameras, relay actions and SignalR
            # available even when Asterisk is temporarily unreachable.
            api.runtime_status.failed("external_sip", "start_failed")
            _LOGGER.warning("External SIP controller failed to start", exc_info=True)
        hass.data[DOMAIN][entry.entry_id][CALL_CONTROLLER] = call_controller

        consumer = RubetekPanelRuntimeConsumer(
            hass,
            api,
            hass.data[DOMAIN].get(MEDIA_PROXY),
            new_data.get(PARAM_WEBRTC_PROXY_SECRET),
            webrtc_proxy=hass.data[DOMAIN].get(WEBRTC_PROXY),
            config_entry_id=entry.entry_id,
            call_controller=call_controller,
        )
    else:
        consumer = IntercomNotifyConsumer(
            hass,
            api,
            hass.data[DOMAIN].get(MEDIA_PROXY),
            new_data.get(PARAM_WEBRTC_PROXY_SECRET),
            webrtc_proxy=hass.data[DOMAIN].get(WEBRTC_PROXY),
        )

    hass.data[DOMAIN][entry.entry_id]["options"] = dict(entry.options)
    hass.data[DOMAIN][entry.entry_id][API] = api
    hass.data[DOMAIN][entry.entry_id]["notify_consumer"] = consumer

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except (Exception, asyncio.CancelledError):
        if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
            await _async_close_runtime(hass, entry)
        raise

    setup_complete = True
    hass.data[DOMAIN][entry.entry_id]["notify_task"] = entry.async_create_background_task(
        hass, consumer.start(), "domonap_notify"
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False

    await _async_close_runtime(hass, entry)
    return True


async def _async_close_runtime(hass: HomeAssistant, entry: ConfigEntry) -> None:
    stored = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    consumer = stored.get("notify_consumer")
    if consumer:
        try:
            await consumer.stop()
        except Exception:
            _LOGGER.debug("Exception while stopping notify consumer", exc_info=True)

    task = stored.get("notify_task")
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    controller = stored.get(CALL_CONTROLLER)
    if controller:
        try:
            await controller.stop()
        except Exception:
            _LOGGER.debug("Exception while stopping call controller", exc_info=True)

    api = stored.get(API)
    if api:
        media_proxy = hass.data[DOMAIN].get(MEDIA_PROXY)
        if media_proxy is not None:
            media_proxy.unregister_api(api)
        proxy = hass.data[DOMAIN].get(WEBRTC_PROXY)
        if proxy is not None:
            await proxy.close_for_api(api)
        try:
            await api.close()
        except Exception:
            _LOGGER.debug("Exception while closing API client", exc_info=True)

    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)

    # Services and proxy views are domain-wide, registered by async_setup.
    # Keep them available for a subsequent entry reload/addition.
