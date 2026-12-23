"""Recorder channels are read by the school's AI worker when the platform cannot reach the school LAN."""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import face_worker  # noqa: E402
import nvr  # noqa: E402
from app import ApiServer  # noqa: E402
from core import NotFound, Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000
SCAN = {'device': {'deviceName': 'NVR KPP', 'model': 'DS-7616NI-K2', 'serialNumber': 'X', 'firmwareVersion': 'V4'},
        'channels': [{'channel': 1, 'name': 'KPP_Vxod', 'ip': '10.10.2.11', 'online': True, 'model': 'cam'},
                     {'channel': 2, 'name': 'KPP_Vyxod', 'ip': '10.10.2.12', 'online': False, 'model': 'cam'}],
        'stream_encrypted': False}


class StoreJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        s = self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.addCleanup(s.close)
        self.a = s.create_school({'name': 'A'})['id']
        self.b = s.create_school({'name': 'B'})['id']
        self.nid = s.create_nvr(self.a, {'name': 'NVR KPP', 'host': '10.10.2.250', 'password': 'secret1'})['id']

    def test_worker_status(self):
        self.assertEqual(self.store.worker_status(self.a), 'offline')
        self.store.worker_polled(self.a, [''])
        self.assertEqual(self.store.worker_status(self.a), 'old')
        self.store.worker_polled(self.a, ['nvr_scan'])
        self.assertEqual(self.store.worker_status(self.a), 'ready')
        self.assertEqual(self.store.worker_status(self.b), 'offline')
        self.store._worker_polls[self.a]['at'] -= timedelta(minutes=5)
        self.assertEqual(self.store.worker_status(self.a), 'offline')

    def test_job_round_trip_and_isolation(self):
        s = self.store
        self.assertEqual(s.get_nvr_scan(self.a, self.nid), (None, False))
        s.request_nvr_scan(self.a, self.nid)
        self.assertEqual(s.get_nvr_scan(self.a, self.nid), (None, True))
        jobs = s.pending_nvr_scans(self.a)
        self.assertEqual(jobs, [{'nvr_id': self.nid, 'host': '10.10.2.250', 'http_port': 80, 'username': 'admin', 'password': 'secret1'}])
        self.assertEqual(s.pending_nvr_scans(self.b), [])
        with self.assertRaises(NotFound):
            s.request_nvr_scan(self.b, self.nid)
        self.assertEqual(s.store_nvr_scan(self.b, {'nvr_id': self.nid, **SCAN}), {'stored': False})
        s.store_nvr_scan(self.a, {'nvr_id': self.nid, **SCAN, 'channels': SCAN['channels'] + [{'channel': 'x'}, 'junk']})
        result, waiting = s.get_nvr_scan(self.a, self.nid)
        self.assertFalse(waiting)
        self.assertEqual([c['channel'] for c in result['channels']], [1, 2])
        self.assertEqual(result['device']['model'], 'DS-7616NI-K2')
        self.assertEqual(s.pending_nvr_scans(self.a), [])

    def test_expired_job_is_dropped(self):
        self.store.request_nvr_scan(self.a, self.nid)
        self.store._nvr_jobs[(self.a, self.nid)]['requested'] -= timedelta(minutes=5)
        self.assertEqual(self.store.pending_nvr_scans(self.a), [])
        self.assertEqual(self.store.get_nvr_scan(self.a, self.nid), (None, False))


class WorkerScanTests(unittest.TestCase):
    def test_scan_recorder_posts_result_or_error(self):
        control = mock.Mock()
        job = {'nvr_id': 7, 'host': '10.10.2.250', 'http_port': 80, 'username': 'admin', 'password': 'p'}
        with mock.patch.object(nvr, 'scan', return_value=SCAN):
            face_worker.scan_recorder(control, job)
        self.assertEqual(control.nvr_scan_result.call_args[0][0], {'nvr_id': 7, **SCAN})
        with mock.patch.object(nvr, 'scan', side_effect=nvr.NvrError('NVR отклонил логин или пароль')):
            face_worker.scan_recorder(control, job)
        self.assertEqual(control.nvr_scan_result.call_args[0][0], {'nvr_id': 7, 'error': 'NVR отклонил логин или пароль'})


class HttpFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        s = cls.store = Store(Path(cls.tmp.name) / 'test.sqlite3')
        cls.a = s.create_school({'name': 'A'})['id']
        s.create_user({'username': 'adm', 'role': 'school_admin', 'school_id': cls.a, 'password': 'AdminPass1234'})
        cls.nid = s.create_nvr(cls.a, {'name': 'NVR KPP', 'host': '10.10.2.250', 'password': 'secret1'})['id']
        s.create_camera(cls.a, {'camera_key': 'kpp_in', 'name': 'КПП вход', 'room': 'КПП', 'kind': 'entry',
                                'source_type': 'nvr', 'nvr_id': cls.nid, 'nvr_channel': 1})
        cls.token = s.create_token(cls.a, {'name': 'w'})['token']
        cls.server = ApiServer(('127.0.0.1', 0), s)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)
        cls.store.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.store._worker_polls.clear()
        self.store._nvr_jobs.clear()

    def req(self, route, method='GET', body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        c.request(method, route, payload, h)
        r = c.getresponse()
        out = r.status, r.getheader('Set-Cookie'), r.read()
        c.close()
        return out

    def admin(self):
        _, cookie, body = self.req('/api/login', 'POST', {'username': 'adm', 'password': 'AdminPass1234'})
        return {'Cookie': cookie.split(';')[0], 'X-CSRF-Token': json.loads(body)['csrf']}

    def test_scan_through_worker(self):
        auth, tok = self.admin(), {'X-Ingest-Token': self.token}
        url = f'/api/s/{self.a}/nvrs/{self.nid}/channels'
        self.assertEqual(self.req('/api/worker/requests?caps=nvr_scan', headers=tok)[0], 200)
        with mock.patch.object(nvr, 'scan', side_effect=AssertionError('platform must not call the recorder')):
            self.assertEqual(json.loads(self.req(url + '?fresh=1', headers=auth)[2])['state'], 'waiting')
            jobs = json.loads(self.req('/api/worker/requests?caps=nvr_scan', headers=tok)[2])['nvr_scan']
            self.assertEqual([j['host'] for j in jobs], ['10.10.2.250'])
            self.assertEqual(json.loads(self.req(url, headers=auth)[2])['state'], 'waiting')
            self.assertEqual(self.req('/api/worker/nvr-scan', 'POST', {'nvr_id': self.nid, **SCAN}, tok)[0], 200)
            data = json.loads(self.req(url, headers=auth)[2])
        self.assertEqual(data['state'], 'ready')
        self.assertEqual(data['via'], 'worker')
        self.assertEqual(data['channels'][0]['camera'], 'КПП вход')
        self.assertIsNone(data['channels'][1]['camera'])
        self.assertNotIn('password', json.dumps(data))

    def test_worker_reports_error(self):
        auth, tok = self.admin(), {'X-Ingest-Token': self.token}
        url = f'/api/s/{self.a}/nvrs/{self.nid}/channels'
        self.req('/api/worker/requests?caps=nvr_scan', headers=tok)
        self.req(url + '?fresh=1', headers=auth)
        self.req('/api/worker/nvr-scan', 'POST', {'nvr_id': self.nid, 'error': 'NVR отклонил логин или пароль'}, tok)
        status, _, body = self.req(url, headers=auth)
        self.assertEqual(status, 400)
        self.assertIn('компьютера с AI', json.loads(body)['error'])

    def test_no_worker_explains_lan_address(self):
        auth = self.admin()
        with mock.patch.object(nvr, 'scan', side_effect=nvr.NvrError('NVR 10.10.2.250:80 недоступен')):
            status, _, body = self.req(f'/api/s/{self.a}/nvrs/{self.nid}/channels?fresh=1', headers=auth)
        self.assertEqual(status, 400)
        self.assertIn('локальной сети клиента', json.loads(body)['error'])
        self.assertIn('Запустите программу на компьютере с AI', json.loads(body)['error'])

    def test_old_worker_is_told_to_update(self):
        auth = self.admin()
        self.req('/api/worker/requests', headers={'X-Ingest-Token': self.token})  # no caps: old worker
        with mock.patch.object(nvr, 'scan', side_effect=nvr.NvrError('NVR 10.10.2.250:80 недоступен')):
            body = self.req(f'/api/s/{self.a}/nvrs/{self.nid}/channels?fresh=1', headers=auth)[2]
        self.assertIn('старой версии', json.loads(body)['error'])

    def test_direct_scan_when_reachable(self):
        auth = self.admin()
        with mock.patch.object(nvr, 'scan', return_value=json.loads(json.dumps(SCAN))):
            data = json.loads(self.req(f'/api/s/{self.a}/nvrs/{self.nid}/channels?fresh=1', headers=auth)[2])
        self.assertEqual((data['state'], data['via']), ('ready', 'platform'))


if __name__ == '__main__':
    unittest.main()
