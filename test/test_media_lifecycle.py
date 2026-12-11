import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import test_panel_call_flow  # noqa: F401 - bootstrap the integration package
from aiohttp import web
from custom_components.domonap import camera, image, webrtc_proxy
from custom_components.domonap.stream_access import StreamAccess


class ImageLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_image_cannot_replace_new_image_and_unload_waits(self):
        with patch.object(image.ImageEntity, '__init__', return_value=None):
            entity = image.IntercomCallImageEntity(
                None, None, 'key', 'door', 'Door', entry_id='entry',
                panel_scoped=True, unique_id='image')
        entity.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        entity._set_image = AsyncMock()
        started = asyncio.Event()
        async def fetch(url, **kwargs):
            if url == 'old':
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # Even a transport that returns after cancellation must not
                    # overwrite the newer incoming call's image.
                    return b'old'
            return b'new'
        entity._http_get_bytes = fetch
        entity._start_fetch('old')
        await started.wait()
        entity._start_fetch('new')
        await entity._fetch_task
        entity._set_image.assert_awaited_once_with(b'new')
        await entity.async_will_remove_from_hass()
        self.assertIsNone(entity._fetch_task)
        entity._start_fetch('after-unload')
        self.assertIsNone(entity._fetch_task)


class CameraSnapshotTests(unittest.IsolatedAsyncioTestCase):
    old_url = "https://video.example/snapshot/old"
    new_url = "https://video.example/snapshot/new"
    not_found = {"ok": False, "status": 404, "error": "HTTP 404"}
    success = {"ok": True, "status": 200, "body": b"snapshot"}

    def setUp(self):
        self.api = SimpleNamespace(
            get_user_key=AsyncMock(),
            get_user_video_camera=AsyncMock(),
            fetch_external_bytes=AsyncMock(),
        )
        self.entry = SimpleNamespace(entry_id="entry", data={})

    def make_key_camera(self):
        key = {
            "id": "key-1",
            "name": "Entrance",
            "httpVideoUrl": "https://video.example/hls",
            "videoPreview": self.old_url,
        }
        (entity,) = camera._build_key_camera_entities(
            self.entry, self.api, None, None, {"results": [key]},
        )
        return entity

    async def test_concurrent_key_snapshots_refresh_once_and_keep_new_url(self):
        entity = self.make_key_camera()

        async def refresh(key_id):
            # Allow the other snapshot request to observe the same expired URL.
            await asyncio.sleep(0)
            return {"id": key_id, "videoPreview": self.new_url}

        responses = {self.old_url: self.not_found, self.new_url: self.success}
        self.api.get_user_key.side_effect = refresh
        self.api.fetch_external_bytes.side_effect = responses.__getitem__
        images = await asyncio.gather(
            entity.async_camera_image(), entity.async_camera_image(),
        )
        self.assertEqual(images, [b"snapshot", b"snapshot"])
        self.api.get_user_key.assert_awaited_once_with("key-1")

        self.api.fetch_external_bytes.reset_mock()
        self.assertEqual(await entity.async_camera_image(), b"snapshot")
        self.api.fetch_external_bytes.assert_awaited_once_with(self.new_url)
        self.api.get_user_key.assert_awaited_once()

    async def test_video_tab_refresh_uses_camera_id_and_video_preview_url(self):
        entity = camera._make_video_camera_entity(
            self.entry, self.api, None, None,
            {
                "id": "cam-2",
                "name": "Yard",
                "videoPreviewUrl": self.old_url,
                "webrtcVideoUrl": "https://video.example/stream",
            },
            "House", "House",
        )
        self.api.get_user_video_camera.return_value = {
            "id": "cam-2", "videoPreviewUrl": self.new_url,
        }
        self.api.fetch_external_bytes.side_effect = [self.not_found, self.success]
        self.assertEqual(await entity.async_camera_image(), b"snapshot")
        self.api.get_user_video_camera.assert_awaited_once_with("cam-2")
        self.api.get_user_key.assert_not_awaited()
        self.assertEqual(
            self.api.fetch_external_bytes.await_args_list,
            [call(self.old_url), call(self.new_url)],
        )

    async def test_persistent_404_retries_once_and_limits_refreshes(self):
        entity = self.make_key_camera()
        self.api.fetch_external_bytes.return_value = self.not_found
        self.api.get_user_key.return_value = {"videoPreview": self.new_url}

        self.assertIsNone(await entity.async_camera_image())
        self.assertEqual(
            self.api.fetch_external_bytes.await_args_list,
            [call(self.old_url), call(self.new_url)],
        )
        self.assertIsNone(await entity.async_camera_image())
        self.api.get_user_key.assert_awaited_once_with("key-1")

    async def test_key_lookup_recovers_after_refresh_cooldown(self):
        entity = self.make_key_camera()
        self.api.get_user_key.side_effect = [
            {"error": "HTTP 503"}, {"videoPreview": self.new_url},
        ]
        responses = {self.old_url: self.not_found, self.new_url: self.success}
        self.api.fetch_external_bytes.side_effect = responses.__getitem__
        with patch.object(camera, "monotonic", return_value=1000) as clock:
            self.assertIsNone(await entity.async_camera_image())
            clock.return_value += 1
            self.assertIsNone(await entity.async_camera_image())
            self.api.get_user_key.assert_awaited_once_with("key-1")
            clock.return_value += 60
            self.assertEqual(await entity.async_camera_image(), b"snapshot")
        self.assertEqual(self.api.get_user_key.await_count, 2)

    async def test_server_error_does_not_refresh_preview(self):
        entity = self.make_key_camera()
        self.api.fetch_external_bytes.return_value = {
            "ok": False, "status": 503, "error": "HTTP 503",
        }
        self.assertIsNone(await entity.async_camera_image())
        self.api.get_user_key.assert_not_awaited()
        self.api.fetch_external_bytes.assert_awaited_once_with(self.old_url)


class VideoLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def make_camera(self, api):
        entity = camera.IntercomWebRTCCamera(
            api, 'key', 'Door', None, None,
            {'webrtcVideoUrl': 'https://video.example/stream'})
        entity.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        return entity

    async def test_native_and_proxy_use_refreshed_stream_token_for_whep_lifecycle(self):
        api = SimpleNamespace(
            create_whep_session=AsyncMock(return_value={
                'ok': True, 'location': '/session', 'answer_sdp': 'answer',
            }),
            send_whep_candidates=AsyncMock(return_value={'ok': True}),
            close_whep_session=AsyncMock(return_value={'ok': True}),
        )
        refresh = AsyncMock(return_value={
            'webrtcVideoUrl': 'https://video.example/renewed',
            'accessToken': 'fresh-token',
        })
        proxy = webrtc_proxy.DomonapWebRTCProxy(None)
        proxy.get_proxy_url = Mock(return_value=None)
        entity = camera.IntercomWebRTCCamera(
            api, 'key', 'Door', None, None,
            {
                'webrtcVideoUrl': 'https://video.example/old',
                'accessToken': 'expired-token',
                'accessTokenExpiresAtUtc': '2000-01-01T00:00:00Z',
            },
            proxy=proxy, proxy_secret='secret', load_stream_details=refresh,
        )
        entity.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        self.assertNotIn('accessToken', entity.extra_state_attributes)
        self.assertNotIn('accessTokenExpiresAtUtc', entity.extra_state_attributes)
        with patch.object(camera, 'WebRTCAnswer', lambda value: value), \
             patch.object(camera, 'WebRTCError', Mock()), \
             patch.object(camera, '_generate_sdp_fragment', return_value='candidate'):
            await entity.async_handle_async_webrtc_offer('native offer', 'native', Mock())
            await entity.async_on_webrtc_candidate('native', SimpleNamespace(candidate='ice'))
        entity.close_webrtc_session('native')
        await asyncio.gather(*entity._close_tasks)

        _, headers, _ = await proxy.create_session('secret', 'key', 'proxy offer')
        proxy_session_id = headers['Location'].rsplit('/', 1)[-1]
        await proxy.patch_session(proxy_session_id, 'candidate')
        await proxy.delete_session(proxy_session_id)

        refresh.assert_awaited_once()
        for call, offer in zip(api.create_whep_session.await_args_list, ('native offer', 'proxy offer'), strict=True):
            self.assertEqual(call.args, ('https://video.example/renewed/whep', offer))
            self.assertEqual(call.kwargs, {'stream_token': 'fresh-token'})
        for call in api.send_whep_candidates.await_args_list:
            self.assertEqual(call.args, ('https://video.example/session', 'candidate'))
            self.assertEqual(call.kwargs, {'stream_token': 'fresh-token'})
        self.assertEqual(api.send_whep_candidates.await_count, 2)
        for call in api.close_whep_session.await_args_list:
            self.assertEqual(call.args, ('https://video.example/session',))
            self.assertEqual(call.kwargs, {'stream_token': 'fresh-token'})
        self.assertEqual(api.close_whep_session.await_count, 2)

    def test_stream_access_expiration_and_legacy_payloads(self):
        self.assertIsNone(StreamAccess.from_payload({}))
        for expires_at, expected in (
            (None, 'stream'),
            ('2000-01-01T00:00:00Z', None),
            ('2099-01-01T04:30:00+04:30', 'stream'),
            ('invalid', None),
        ):
            with self.subTest(expires_at=expires_at):
                access = StreamAccess.from_payload({
                    'accessToken': 'stream', 'accessTokenExpiresAtUtc': expires_at,
                })
                self.assertEqual(access.usable_token(), expected)

    async def test_unload_closes_existing_and_in_flight_camera_sessions(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        async def create(*_, **_kwargs):
            entered.set()
            await release.wait()
            return {'ok': True, 'location': '/new-session', 'answer_sdp': 'answer'}
        api = SimpleNamespace(create_whep_session=create, close_whep_session=AsyncMock(return_value={'ok': True}))
        entity = self.make_camera(api)
        entity._webrtc_sessions['old'] = camera.WHEPSession('https://video.example/old', None)
        send = Mock()
        # HA versions differ in their answer/error dataclasses; protocol behavior
        # is tested independently of their constructors.
        with patch.object(camera, 'WebRTCAnswer', lambda value: value), \
             patch.object(camera, 'WebRTCError', Mock()), \
             patch.object(camera.Camera, 'async_will_remove_from_hass', new=AsyncMock()):
            offer = asyncio.create_task(entity.async_handle_async_webrtc_offer('v=0\r\n', 'new', send))
            await entered.wait()
            unload = asyncio.create_task(entity.async_will_remove_from_hass())
            await asyncio.sleep(0)
            self.assertFalse(unload.done())
            release.set()
            await asyncio.gather(offer, unload)
        urls = {call.args[0] for call in api.close_whep_session.await_args_list}
        self.assertEqual(urls, {'https://video.example/old', 'https://video.example/new-session'})
        self.assertFalse(entity._webrtc_sessions)
        self.assertFalse(entity._pending_candidates)
        send.assert_not_called()

    async def test_proxy_unload_waits_for_inflight_offer_and_closes_upstream(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        async def create(*_):
            entered.set()
            await release.wait()
            return {'ok': True, 'location': '/new', 'answer_sdp': 'answer'}
        api = SimpleNamespace(create_whep_session=create, close_whep_session=AsyncMock(return_value={'ok': True}))
        proxy = webrtc_proxy.DomonapWebRTCProxy(None)
        proxy.register_camera('secret', 'camera', api, 'https://video.example/whep')
        offer = asyncio.create_task(proxy.create_session('secret', 'camera', 'offer'))
        await entered.wait()
        unload = asyncio.create_task(proxy.close_for_api(api))
        await asyncio.sleep(0)
        self.assertFalse(unload.done())
        release.set()
        with self.assertRaises(web.HTTPNotFound):
            await offer
        await unload
        api.close_whep_session.assert_awaited_once_with('https://video.example/new')
        self.assertFalse(proxy._sessions)
        self.assertFalse(proxy._targets)

    async def test_camera_exposes_source_id_and_fetches_archive(self):
        api = SimpleNamespace(get_video_archive=AsyncMock(return_value={"ok": True, "playbackUrl": "https://video.example/get"}))
        entity = camera.IntercomWebRTCCamera(
            api, 'key-1', 'Door 1', None, None,
            {'webrtcVideoUrl': 'https://video.example/stream', 'sourceId': 'source-123'})
        self.assertEqual(entity.source_id, 'source-123')
        self.assertEqual(entity.extra_state_attributes.get('source_id'), 'source-123')
        archive = await entity.async_get_video_archive()
        self.assertEqual(archive, {"ok": True, "playbackUrl": "https://video.example/get"})
        api.get_video_archive.assert_awaited_once_with('source-123')

    def test_whep_url_from_webrtc_url_handles_trailing_whep(self):
        self.assertEqual(
            camera._whep_url_from_webrtc_url("https://video.example/live/stream"),
            "https://video.example/live/stream/whep",
        )
        self.assertEqual(
            camera._whep_url_from_webrtc_url("https://video.example/live/stream/whep"),
            "https://video.example/live/stream/whep",
        )
        self.assertEqual(
            camera._whep_url_from_webrtc_url("https://video.example/live/stream/whep?token=123"),
            "https://video.example/live/stream/whep?token=123",
        )

    async def test_async_setup_entry_merges_main_and_active_keys_and_resolves_archive(self):
        # Main has 0 keys (e.g. user didn't favorite in app), Active has 1 key with sourceId only
        api = SimpleNamespace(
            config_entry_id="entry-1",
            get_keys=AsyncMock(side_effect=lambda keys_type="Active": {
                "results": [] if keys_type == "Main" else [
                    {"id": "active-door-1", "name": "Active Door", "sourceId": "src-456"}
                ]
            }),
            get_video_archive=AsyncMock(return_value={
                "webRtcUrl": "https://video.example/active/stream",
                "hlsUrl": "https://video.example/active/hls.m3u8",
                "accessToken": "archive-token",
            }),
            get_video_area=AsyncMock(return_value=[]),
        )
        config_entry = SimpleNamespace(entry_id="entry-1", data={})
        hass = SimpleNamespace(
            data={
                "domonap": {
                    "entry-1": {"api": api},
                    "webrtc_proxy": None,
                }
            }
        )
        added_entities = []
        def async_add_entities(entities, update):
            added_entities.extend(entities)

        result = await camera.async_setup_entry(hass, config_entry, async_add_entities)
        self.assertTrue(result)
        self.assertEqual(len(added_entities), 1)
        self.assertEqual(added_entities[0]._name, "Active Door")
        self.assertEqual(added_entities[0]._source_id, "src-456")
        self.assertEqual(added_entities[0]._stream_url, "https://video.example/active/hls.m3u8")
        self.assertEqual(await added_entities[0]._resolve_whep_stream(), (
            "https://video.example/active/stream/whep", "archive-token",
        ))
        self.assertNotIn("accessToken", added_entities[0].extra_state_attributes)

    async def test_build_video_camera_entities_loads_folders_and_categories_and_camera_ids(self):
        api = SimpleNamespace(
            config_entry_id="entry-1",
            get_folder_video_cameras=AsyncMock(return_value=[
                {
                    "id": "cam-folder-1",
                    "name": "Folder Camera",
                    "httpVideoUrl": "https://video.example/folder/cam.m3u8",
                }
            ]),
            get_user_video_cameras=AsyncMock(return_value=[
                {
                    "id": "cam-cat-1",
                    "name": "Category Camera",
                    "httpVideoUrl": "https://video.example/cat/cam.m3u8",
                }
            ]),
            get_user_video_camera=AsyncMock(return_value={
                "id": "cam-extra-1",
                "name": "Extra Camera",
                "httpVideoUrl": "https://video.example/extra/cam.m3u8",
            }),
        )
        config_entry = SimpleNamespace(entry_id="entry-1", data={})
        areas_response = [
            {"folderId": "folder-123", "folderName": "Yard", "category": "House"},
            {"category": "Parking"},
            {"folderName": "Other", "cameraIds": ["cam-extra-1"]},
        ]
        entities = await camera._build_video_camera_entities(
            config_entry, api, None, None, areas_response
        )
        self.assertEqual(len(entities), 3)
        cam_names = [e._name for e in entities]
        self.assertIn("Folder Camera", cam_names)
        self.assertIn("Category Camera", cam_names)
        self.assertIn("Extra Camera", cam_names)
        api.get_folder_video_cameras.assert_awaited_once_with("folder-123")
        api.get_user_video_cameras.assert_awaited_once_with("Parking")
        api.get_user_video_camera.assert_awaited_once_with("cam-extra-1")


if __name__ == '__main__':
    unittest.main()
