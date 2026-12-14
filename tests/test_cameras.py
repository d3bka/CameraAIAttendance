import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import nvr  # noqa: E402
from core import InputError, NotFound, Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 64 + b'\xff\xd9'


class CameraSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.a = self.store.create_school({'name': 'School A'})['id']
        self.b = self.store.create_school({'name': 'School B'})['id']
        self.nvr = self.store.create_nvr(self.a, {'name': 'NVR', 'host': '10.0.0.250', 'username': 'admin',
                                                  'password': 'p@ss:w/rd'})['id']

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def cam(self, key, **extra):
        return self.store.create_camera(self.a, {'camera_key': key, 'name': key, 'room': 'KPP', 'kind': 'entry', **extra})['id']

    def test_nvr_password_never_listed(self):
        rows = self.store.list_nvrs(self.a)
        self.assertEqual(len(rows), 1)
        self.assertNotIn('password', rows[0])
        self.assertEqual(self.store.list_nvrs(self.b), [])

    def test_nvr_camera_url_is_built_for_worker_only(self):
        self.cam('kpp', source_type='nvr', nvr_id=self.nvr, nvr_channel=12)
        self.cam('sub', source_type='nvr', nvr_id=self.nvr, nvr_channel=2, stream='sub')
        urls = self.store.worker_cameras(self.a)['cameras']
        self.assertEqual(urls['kpp'], 'rtsp://admin:p%40ss%3Aw%2Frd@10.0.0.250:554/Streaming/Channels/1201')
        self.assertTrue(urls['sub'].endswith('/Streaming/Channels/202'))
        self.assertEqual(self.store.worker_cameras(self.b)['cameras'], {})

    def test_sdk_decoder_builds_hik_source(self):
        self.store.update_nvr(self.a, self.nvr, {'decoder': 'sdk'})
        self.cam('kpp', source_type='nvr', nvr_id=self.nvr, nvr_channel=12)
        url = self.store.worker_cameras(self.a)['cameras']['kpp']
        self.assertEqual(url, 'hik://admin:p%40ss%3Aw%2Frd@10.0.0.250:8000/12?stream=main&http=80')
        self.assertEqual(nvr.redact(url), 'hik://admin:***@10.0.0.250:8000/12?stream=main&http=80')
        self.assertEqual(self.store.list_nvrs(self.a)[0]['decoder'], 'sdk')
        self.assertEqual(self.store.list_cameras(self.a)[0]['nvr_decoder'], 'sdk')
        with self.assertRaises(InputError):
            self.store.update_nvr(self.a, self.nvr, {'decoder': 'magic'})

    def test_rtsp_url_redacted_and_kept_on_update(self):
        cid = self.cam('gate', source_type='rtsp', rtsp_url='rtsp://admin:secret@10.0.0.5:554/Streaming/Channels/101')
        listed = self.store.list_cameras(self.a)[0]
        self.assertNotIn('secret', listed['rtsp_url'])
        self.store.update_camera(self.a, cid, {'name': 'Gate', 'rtsp_url': listed['rtsp_url']})  # panel sends the redacted value back
        self.assertIn('secret', self.store.worker_cameras(self.a)['cameras']['gate'])

    def test_validation(self):
        with self.assertRaises(InputError):
            self.cam('x1', source_type='rtsp', rtsp_url='http://nope')
        with self.assertRaises(InputError):
            self.cam('x2', source_type='ftp')
        other = self.store.create_nvr(self.b, {'name': 'B', 'host': '10.1.1.1', 'password': 'x'})['id']
        with self.assertRaises(NotFound):  # another school's recorder
            self.cam('x3', source_type='nvr', nvr_id=other, nvr_channel=1)
        with self.assertRaises(InputError):
            self.store.create_nvr(self.a, {'name': 'bad', 'host': 'http://x/', 'password': 'x'})

    def test_disabled_cameras_are_not_streamed_observe_only_for_live_view(self):
        cid = self.cam('kpp', source_type='nvr', nvr_id=self.nvr, nvr_channel=1)
        self.cam('watch', source_type='nvr', nvr_id=self.nvr, nvr_channel=2, kind='observe')
        self.store.update_camera(self.a, cid, {'enabled': False})
        self.assertEqual(list(self.store.worker_cameras(self.a)['cameras']), ['watch'])  # observe: live view, no recognition

    def test_live_view_flow(self):
        cid = self.cam('kpp')
        other = self.store.create_camera(self.b, {'camera_key': 'x', 'name': 'x', 'room': '1', 'kind': 'entry'})['id']
        self.assertEqual(self.store.store_live_frame(self.a, 'kpp', JPEG), {'continue': False})   # nobody watches
        self.assertIsNone(self.store.live_frame(self.a, cid))
        out = self.store.live_request(self.a, [cid, other], 'large')
        self.assertEqual([c['id'] for c in out['cameras']], [cid])                              # foreign camera ignored
        self.assertEqual(self.store.live_requests(self.a), {'kpp': 'large'})
        self.assertEqual(self.store.live_requests(self.b), {})
        self.assertEqual(self.store.store_live_frame(self.a, 'kpp', JPEG), {'continue': True})
        self.assertEqual(self.store.live_frame(self.a, cid)['image'], JPEG)
        with self.assertRaises(InputError):
            self.store.store_live_frame(self.a, 'kpp', b'<html>')
        with self.assertRaises(NotFound):
            self.store.live_frame(self.b, cid)
        with self.assertRaises(InputError):
            self.store.live_request(self.a, [], 'small')

    def test_delete_nvr_detaches_cameras(self):
        cid = self.cam('kpp', source_type='nvr', nvr_id=self.nvr, nvr_channel=1)
        self.store.delete_nvr(self.a, self.nvr)
        cam = next(c for c in self.store.list_cameras(self.a) if c['id'] == cid)
        self.assertEqual((cam['source_type'], cam['nvr_id']), ('', None))
        self.assertEqual(self.store.worker_cameras(self.a)['cameras'], {})

    def test_snapshot_roundtrip(self):
        cid = self.cam('kpp')
        self.assertEqual(self.store.get_snapshot(self.a, cid), (None, False))
        self.store.request_snapshot(self.a, cid)
        self.assertEqual(self.store.pending_snapshot_requests(self.a), ['kpp'])
        self.assertEqual(self.store.pending_snapshot_requests(self.b), [])
        self.assertTrue(self.store.get_snapshot(self.a, cid)[1])
        self.store.store_snapshot(self.a, {'camera_key': 'kpp', 'faces': 2, 'max_face': 88, 'error': ''}, JPEG)
        snap, waiting = self.store.get_snapshot(self.a, cid)
        self.assertFalse(waiting)
        self.assertEqual(snap['info']['max_face'], 88)
        self.assertEqual(self.store.pending_snapshot_requests(self.a), [])
        with self.assertRaises(InputError):
            self.store.store_snapshot(self.a, {'camera_key': 'kpp'}, b'not a jpeg')

    def test_heartbeat_error_shown(self):
        self.cam('kpp')
        self.store.heartbeat(self.a, {'camera_key': 'kpp', 'ok': False, 'error': 'Видео искажено', 'garbled': 1, 'max_face': 40})
        cam = self.store.list_cameras(self.a)[0]
        self.assertEqual(cam['last_error'], 'Видео искажено')
        self.assertTrue(cam['seen_recently'])
        self.assertFalse(cam['online'])
        self.assertEqual(cam['stats']['garbled'], 1)


class NvrHelperTests(unittest.TestCase):
    def test_parse_channels(self):
        xml = ('<InputProxyChannelList version="2.0"><InputProxyChannel version="2.0"><id>1</id><name>KPP_Vxod</name>'
               '<sourceInputPortDescriptor><ipAddress>10.0.0.155</ipAddress><model>DS-2CD</model></sourceInputPortDescriptor>'
               '</InputProxyChannel></InputProxyChannelList>')
        status = ('<InputProxyChannelStatusList><InputProxyChannelStatus version="2.0"><id>1</id><online>true</online>'
                  '</InputProxyChannelStatus></InputProxyChannelStatusList>')
        orig = nvr._fetch
        nvr._fetch = lambda h, p, u, pw, path: status if path.endswith('/status') else xml
        try:
            self.assertEqual(nvr.list_channels('h', 80, 'u', 'p'),
                             [{'channel': 1, 'name': 'KPP_Vxod', 'ip': '10.0.0.155', 'model': 'DS-2CD', 'online': True}])
        finally:
            nvr._fetch = orig

    def test_redact(self):
        self.assertEqual(nvr.redact('rtsp://admin:x@y@10.0.0.1:554/a'), 'rtsp://admin:***@10.0.0.1:554/a')


if __name__ == '__main__':
    unittest.main()
