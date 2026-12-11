import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import test_panel_call_flow  # noqa: F401 - bootstrap the integration package
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from homeassistant.components.http.cors import setup_cors
from multidict import CIMultiDict
from custom_components.domonap.api import IntercomAPI
from custom_components.domonap.webrtc_proxy import DomonapWebRTCProxy, DomonapWebRTCProxyView


def response(status, *, location=None, links=(), body=""):
    context = MagicMock()
    headers = CIMultiDict({"Location": location} if location else {})
    headers.extend(("Link", link) for link in links)
    context.__aenter__.return_value = SimpleNamespace(
        status=status,
        headers=headers,
        text=AsyncMock(return_value=body),
    )
    return context


class WHEPAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = IntercomAPI()
        self.api.refresh_token = "account-refresh"
        self.api._ensure_external_auth = AsyncMock()
        self.api._refresh_for_retry = AsyncMock()
        self.session = SimpleNamespace(post=Mock(), patch=Mock(), delete=Mock(), options=Mock())
        self.api._ensure_external_session = AsyncMock(return_value=self.session)

    async def test_stream_token_is_used_throughout_session(self):
        source = "https://video.example/whep"
        resource = "https://video.example/session"
        self.session.post.return_value = response(201, location=resource, body="answer")
        self.session.patch.return_value = response(204)
        self.session.delete.return_value = response(204)

        result = await self.api.create_whep_session(source, "offer", stream_token="stream")
        self.assertEqual(result["location"], resource)
        self.assertEqual(result["answer_sdp"], "answer")
        self.assertTrue((await self.api.send_whep_candidates(
            resource, "fragment", stream_token="stream"
        ))["ok"])
        self.assertTrue((await self.api.close_whep_session(
            resource, stream_token="stream"
        ))["ok"])
        for request in (self.session.post, self.session.patch, self.session.delete):
            self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer stream")
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
        self.api._ensure_external_auth.assert_not_awaited()

    async def test_rejected_stream_token_does_not_refresh_account(self):
        self.session.post.return_value = response(401, body="stream")
        result = await self.api.create_whep_session(
            "https://video.example/whep", "offer", stream_token="stream"
        )

        self.assertEqual(result["status"], 401)
        self.assertEqual(result["body"], "")
        self.session.post.assert_called_once()
        self.api._refresh_for_retry.assert_not_awaited()

    async def test_stream_session_location_must_remain_on_origin(self):
        for location in ("http://video.example/session", "//other.example/session"):
            with self.subTest(location=location):
                self.session.post.return_value = response(201, location=location)
                result = await self.api.create_whep_session(
                    "https://video.example/whep", "offer", stream_token="stream"
                )
                self.assertFalse(result["ok"])
                self.assertNotIn("location", result)

    async def test_account_token_is_refreshed_for_legacy_stream(self):
        self.api.access_token = "account-old"
        self.api._ensure_external_auth.return_value = None
        self.session.post.side_effect = [response(401), response(201, location="/session")]

        async def refresh(old_token):
            self.assertEqual(old_token, "account-old")
            self.api.access_token = "account-new"
            return True

        self.api._refresh_for_retry.side_effect = refresh
        result = await self.api.create_whep_session("https://video.example/whep", "offer")

        self.assertTrue(result["ok"])
        self.assertEqual(
            [call.kwargs["headers"]["Authorization"] for call in self.session.post.call_args_list],
            ["Bearer account-old", "Bearer account-new"],
        )
        self.api._refresh_for_retry.assert_awaited_once_with("account-old")

    async def test_proxy_forwards_protected_ice_links(self):
        links = [
            '<stun:stun.example>; rel="ice-server"',
            '<turn:turn.example>; rel="ice-server"',
        ]
        self.session.options.return_value = response(204, links=links)
        unsigned_url = "https://video.example/whep"
        protected_url = "https://video.example/protected/whep"
        proxy = DomonapWebRTCProxy(None)
        proxy.register_camera(
            "secret", "protected", self.api, unsigned_url,
            resolve_stream=AsyncMock(return_value=(protected_url, "stream")),
        )
        proxy.register_camera("secret", "legacy", self.api, unsigned_url)

        forwarded = await proxy.ice_options("secret", "protected")
        self.assertEqual(forwarded.status, 204)
        self.assertEqual(forwarded.headers.getall("Link"), links)
        self.session.options.assert_called_once_with(
            protected_url, headers={"Authorization": "Bearer stream"}, allow_redirects=False
        )
        self.api._ensure_external_auth.assert_not_awaited()
        with self.assertRaises(web.HTTPMethodNotAllowed):
            await proxy.ice_options("secret", "legacy")
        self.session.options.assert_called_once()

    async def test_offer_route_supports_cors_preflight_and_whep_options(self):
        app = web.Application()
        origin = "https://dashboard.example"
        setup_cors(app, [origin])
        proxy = SimpleNamespace(ice_options=AsyncMock(return_value=web.Response(status=204)))
        view = DomonapWebRTCProxyView(proxy)
        view.register(SimpleNamespace(is_stopping=False), app, app.router)
        path = "/api/domonap/webrtc_proxy/secret/camera/whep"

        async def route_request(headers):
            request = make_mocked_request("OPTIONS", path, app=app, headers=headers)
            info = await app.router.resolve(request)
            info.add_app(app)
            request._match_info = info
            return await info.handler(request)

        preflight = await route_request({
            "Origin": origin, "Access-Control-Request-Method": "POST"
        })
        self.assertEqual(preflight.headers["Access-Control-Allow-Origin"], origin)
        proxy.ice_options.assert_not_awaited()

        self.assertEqual((await route_request({})).status, 204)
        proxy.ice_options.assert_awaited_once_with("secret", "camera")
