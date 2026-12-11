"""Exercise Domonap's supported sign-in forms against modeled SSO responses."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import test_panel_call_flow  # noqa: F401 - bootstrap the integration package
from custom_components.domonap.config_flow import (
    IntercomFlowHandler,
    RubetekPanelIntercomAPI,
)
from custom_components.domonap.const import (
    CONF_CONFIRM_CODE,
    CONF_COUNTRY_CODE,
    CONF_PHONE_NUMBER,
)


_PHONE_FORM = {CONF_COUNTRY_CODE: "+7", CONF_PHONE_NUMBER: "900 000 00 00"}
_STATUS_PATH = "/sso-api/Identity/GetUserStatusByPhoneNumber"
_AUTHORIZE_PATH = "/sso-api/Authorization/Authorize"
_CONFIRM_PATH = "/sso-api/Authorization/ConfirmAuthorization"
_PANEL_PATH = "/sso-api/Authorization/ConfirmAuthorizationCode"


def http_error(status, error_text=None):
    body = "" if error_text is None else json.dumps({"errorText": error_text})
    return {"error": f"HTTP {status}", "status": status, "body": body}


def make_flow(api=None):
    flow = IntercomFlowHandler()
    flow.flow_id = "auth-flow-test"
    flow.context = {"source": "user"}
    flow._country_code = "7"
    flow._phone_number = "9000000000"
    if api is not None:
        flow._api = api
    return flow


class AuthConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    def test_authentication_errors_are_localized(self):
        translation_dir = (
            Path(__file__).resolve().parents[1] / "custom_components" / "domonap" / "translations"
        )
        errors = {
            language: json.loads((translation_dir / f"{language}.json").read_text())["config"]["error"]
            for language in ("en", "ru")
        }
        self.assertEqual(errors["ru"]["account_blocked"],
                         "Ваш аккаунт заблокирован, обратитесь в службу поддержки")
        for messages in errors.values():
            for key in ("account_deactivated", "phone_not_registered", "cannot_connect", "too_many_attempts"):
                self.assertTrue(messages[key])
            self.assertIn("{auth_error}", messages["authorization_server_message"])

    async def test_unavailable_profile_does_not_send_confirmation_code(self):
        for status, error in (
            ("Blocked", "account_blocked"),
            ("Deactivated", "account_deactivated"),
            ("Deleted", "phone_not_registered"),
            ("None", "phone_not_registered"),
        ):
            with self.subTest(status=status):
                flow = make_flow()
                flow._api._post = AsyncMock(return_value=status)

                result = await flow.async_step_phone(_PHONE_FORM)

                self.assertEqual(result["step_id"], "phone")
                self.assertEqual(result["errors"], {"base": error})
                flow._api._post.assert_awaited_once()
                (path, payload), request_options = flow._api._post.await_args
                self.assertEqual(path, _STATUS_PATH)
                self.assertEqual(payload, {
                    "phoneNumber": {"countryCode": 7, "number": 9000000000},
                })
                self.assertEqual(request_options.get("expect", "json"), "json")
                self.assertFalse(request_options.get("need_auth", False))

    async def test_active_or_unsupported_status_lookup_continues_sms_login(self):
        for response in ("Active", http_error(404)):
            with self.subTest(response=response):
                flow = make_flow()
                flow._api._post = AsyncMock(side_effect=[response, ""])

                result = await flow.async_step_phone(_PHONE_FORM)

                self.assertEqual(result["step_id"], "confirm")
                self.assertFalse(result["errors"])
                paths = [call.args[0] for call in flow._api._post.await_args_list]
                self.assertEqual(paths, [_STATUS_PATH, _AUTHORIZE_PATH])

    async def test_error_text_returned_by_sms_request_is_displayed(self):
        flow = make_flow()
        message = "Повторная отправка временно недоступна"
        user_status_response = SimpleNamespace(
            status=200,
            json=AsyncMock(return_value="Active"),
            text=AsyncMock(return_value='"Active"'),
            release=Mock(),
        )
        authorize_response = SimpleNamespace(
            status=400,
            text=AsyncMock(return_value=json.dumps({
                "statusCode": 400,
                "errorText": message,
                "details": "internal response data",
            })),
            release=Mock(),
        )
        session = SimpleNamespace(post=AsyncMock(side_effect=[user_status_response, authorize_response]))
        flow._api._ensure_session = AsyncMock(return_value=session)

        result = await flow.async_step_phone(_PHONE_FORM)

        self.assertEqual(result["step_id"], "phone")
        self.assertEqual(result["errors"], {"base": "authorization_server_message"})
        self.assertEqual(result["description_placeholders"], {"auth_error": message})
        user_status_response.release.assert_called_once()
        authorize_response.release.assert_called_once()

    async def test_reauth_returns_the_same_blocked_error(self):
        flow = make_flow()
        flow.context["source"] = "reauth"
        flow._api._post = AsyncMock(return_value="Blocked")

        result = await flow.async_step_reauth_confirm({})

        self.assertEqual(result["step_id"], "reauth_confirm")
        self.assertEqual(result["errors"], {"base": "account_blocked"})
        flow._api._post.assert_awaited_once()

    async def test_sms_confirmation_identifies_blocked_profile(self):
        flow = make_flow()
        flow._api._post = AsyncMock(return_value=http_error(
            403, "Ваш аккаунт заблокирован, обратитесь в службу поддержки",
        ))

        result = await flow.async_step_confirm({CONF_CONFIRM_CODE: "1234"})

        self.assertEqual(result["errors"], {"base": "account_blocked"})
        self.assertEqual(flow._api._post.await_args.args[0], _CONFIRM_PATH)
        self.assertIsNone(flow._api.access_token)

    async def test_successful_confirmation_still_creates_a_phone_entry(self):
        flow = make_flow()
        flow._api._post = AsyncMock(side_effect=[
            {"completeToken": {
                "accessToken": "dummy-access-token",
                "refreshToken": "dummy-refresh-token",
                "refreshExpirationDate": "2099-01-01T00:00:00Z",
            }},
            "",
        ])

        result = await flow.async_step_confirm({CONF_CONFIRM_CODE: "1234"})

        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"]["access_token"], "dummy-access-token")
        self.assertEqual(result["data"]["refresh_token"], "dummy-refresh-token")
        self.assertEqual(result["data"]["auth_mode"], "phone")

    async def test_confirmation_displays_server_text_as_plain_text(self):
        flow = make_flow()
        flow._api._post = AsyncMock(return_value=http_error(400, "Неверный **код**"))

        result = await flow.async_step_confirm({CONF_CONFIRM_CODE: "1234"})

        self.assertEqual(result["errors"], {"base": "authorization_server_message"})
        self.assertEqual(result["description_placeholders"], {"auth_error": "Неверный **код**"})

    async def test_panel_forbidden_without_a_message_remains_an_activation_error(self):
        flow = make_flow(RubetekPanelIntercomAPI())
        flow._api._post = AsyncMock(return_value=http_error(403))

        result = await flow.async_step_panel({CONF_CONFIRM_CODE: "12345678"})

        self.assertEqual(result["step_id"], "panel")
        self.assertEqual(result["errors"], {"base": "panel_confirmation_failed"})
        self.assertEqual(flow._api._post.await_args.args[0], _PANEL_PATH)

    async def test_panel_code_error_preserves_server_text(self):
        flow = make_flow(RubetekPanelIntercomAPI())
        message = "Код активации просрочен"
        flow._api._post = AsyncMock(return_value={"errorText": message})

        result = await flow.async_step_panel({CONF_CONFIRM_CODE: "12345678"})

        self.assertEqual(result["errors"], {"base": "authorization_server_message"})
        self.assertEqual(result["description_placeholders"], {"auth_error": message})

    async def test_network_failure_during_confirmation_leaves_the_form_open(self):
        for exception in (aiohttp.ClientConnectionError, TimeoutError):
            with self.subTest(exception=exception):
                flow = make_flow()
                flow._api._post = AsyncMock(side_effect=exception("internal details"))

                result = await flow.async_step_confirm({CONF_CONFIRM_CODE: "1234"})

                self.assertEqual(result["step_id"], "confirm")
                self.assertEqual(result["errors"], {"base": "cannot_connect"})
                self.assertNotIn("internal details", str(result))

    async def test_rate_limit_has_its_own_message(self):
        flow = make_flow()
        flow._api._post = AsyncMock(side_effect=["Active", http_error(429)])

        result = await flow.async_step_phone(_PHONE_FORM)

        self.assertEqual(result["errors"], {"base": "too_many_attempts"})


class AuthSessionFailureTests(unittest.IsolatedAsyncioTestCase):
    blocked_message = "Ваш аккаунт заблокирован, обратитесь в службу поддержки"

    def prepare_api(self):
        self.api = make_flow()._api
        self.api.set_tokens("dummy-access-token", "dummy-refresh-token", "2099-01-01T00:00:00Z")
        self.api._refresh_for_retry = AsyncMock()
        self.reasons = []
        self.api.token_update_callback = Mock(
            side_effect=lambda *_: self.reasons.append(self.api.session_auth_error),
        )

    def return_response(self, status, message=None):
        error = {"statusCode": status, "errorText": message} if message else {}
        response = SimpleNamespace(
            status=status,
            json=AsyncMock(return_value=error),
            text=AsyncMock(return_value=json.dumps(error)),
            release=Mock(),
        )
        session = SimpleNamespace(post=AsyncMock(return_value=response))
        self.api._ensure_session = AsyncMock(return_value=session)
        return response, session

    def assert_blocked(self):
        self.assertEqual(self.api.session_auth_error, "account_blocked")
        self.assertEqual(self.reasons, ["account_blocked"])
        self.assertFalse(self.api.has_valid_refresh_token())
        self.api.token_update_callback.assert_called_once_with(None, None, None)
        self.api._refresh_for_retry.assert_not_awaited()

    async def test_blocked_runtime_401_preserves_reason_before_token_callback(self):
        self.prepare_api()
        response, _ = self.return_response(401, self.blocked_message)

        result = await self.api.get_user()

        self.assertEqual(result["status"], 401)
        self.assert_blocked()
        response.release.assert_called_once()

    async def test_refresh_with_error_body_invalidates_a_blocked_account(self):
        for status in (200, 403):
            with self.subTest(status=status):
                self.prepare_api()
                response, session = self.return_response(status, self.blocked_message)

                await self.api.update_token()

                self.assert_blocked()
                self.assertTrue(session.post.await_args.args[0].endswith("/Authorization/RefreshToken"))
                response.release.assert_called_once()

    async def test_loading_keys_distinguishes_blocked_account_and_generic_forbidden(self):
        for message in (self.blocked_message, None):
            with self.subTest(message=message):
                self.prepare_api()
                response, session = self.return_response(403, message)

                result = await self.api.get_keys()

                self.assertEqual(result["status"], 403)
                self.assertTrue(session.post.await_args.args[0].endswith("/Key/GetPagedKeysByKeysType"))
                response.release.assert_called_once()
                if message:
                    self.assert_blocked()
                else:
                    self.assertIsNone(self.api.session_auth_error)
                    self.assertTrue(self.api.has_valid_refresh_token())
                    self.api.token_update_callback.assert_not_called()
