"""Schedule without manual entry: import (flat table / school grid / aSc XML), bells, auto-generation, export."""
import base64
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import schedule_import as si  # noqa: E402
from app import ApiServer  # noqa: E402
from core import InputError, Store  # noqa: E402
from imports import ImportError_  # noqa: E402
from test_onboarding import make_xlsx  # noqa: E402

core.PBKDF2_ITERATIONS = 1000

ASC_XML = '''<?xml version="1.0" encoding="UTF-8"?>
<timetable ascttversion="2023" importtype="database" options="idprefix:X">
 <periods options="canadd" columns="period,name,short,starttime,endtime">
  <period name="1" short="1" period="1" starttime="8:00" endtime="8:45"/>
  <period name="2" short="2" period="2" starttime="8:55" endtime="9:40"/>
  <period name="3" short="3" period="3" starttime="9:50" endtime="10:35"/>
 </periods>
 <subjects><subject id="S1" name="Математика" short="Мат"/><subject id="S2" name="Физика" short="Физ"/></subjects>
 <teachers><teacher id="T1" name="Иванова А." short="ИА"/></teachers>
 <classrooms><classroom id="R1" name="Кабинет 21" short="21"/></classrooms>
 <classes><class id="C1" name="5-А" short="5А"/><class id="C2" name="5-Б" short="5Б"/></classes>
 <lessons>
  <lesson id="L1" classids="C1,C2" subjectid="S1" periodspercard="1" teacherids="T1" classroomids=""/>
  <lesson id="L2" classids="C1" subjectid="S2" periodspercard="2" teacherids="" classroomids="R1"/>
 </lessons>
 <cards>
  <card lessonid="L1" classroomids="" period="1" weeks="1" days="10000"/>
  <card lessonid="L2" classroomids="R1" period="2" weeks="1" days="01000"/>
 </cards>
</timetable>'''.encode()


class ParserTests(unittest.TestCase):
    def test_class_and_room_keys(self):
        for name in ('5-А', '5 «А»', '5A', '5-a класс', '05А'):
            self.assertEqual(si.class_key(name), '5a', name)
        self.assertEqual(si.class_key('10-Б'), si.class_key('10B'))
        self.assertNotEqual(si.class_key('5-А'), si.class_key('15-А'))
        self.assertEqual(si.room_key('Каб. 12'), '12')
        self.assertEqual(si.room_key('кабинет №12'), '12')

    def test_days_in_three_languages(self):
        for v, d in (('Пн', 1), ('вторник', 2), ('Chorshanba', 3), ('Пайшанба', 4), ('Fri', 5), ('Шанба', 6), ('Душанба', 1), ('7', 7)):
            self.assertEqual(si.parse_day(v), d, v)
        self.assertIsNone(si.parse_day('08:00-08:45'))

    def test_flat_csv_with_times_and_numbers(self):
        csv = ('класс;день;урок;время;предмет;учитель;кабинет\n'
               '5-А;Пн;1;08:00-08:45;Математика;Иванова;12\n'
               '5-А;Пн;2;;Русский язык;;\n'
               '5-А;Funday;3;;Химия;;\n'
               ';Пн;3;;Химия;;\n').encode('utf-8-sig')
        lessons, errors, fmt = si.parse_schedule('r.csv', csv)
        self.assertEqual(fmt, 'table')
        self.assertEqual([(l['weekday'], l['period'], l['start'], l['subject'], l['room']) for l in lessons],
                         [(1, 1, '08:00', 'Математика', '12'), (1, 2, None, 'Русский язык', '')])
        self.assertEqual(len(errors), 2)

    def test_school_grid_xlsx(self):
        """Printed timetable: merged day cells, classes as columns, multi-line cells."""
        rows = [['Расписание на 1 полугодие'],
                ['День', '№', 'Время', '5-А', '5-Б'],
                ['Понедельник', 1, '8:00-8:45', 'Математика\nИванова А.\nкаб. 12', 'Русский язык / Петрова / 14'],
                ['', 2, '8:50-9:35', 'Физкультура', '—'],
                ['Вторник', 1, '', 'Английский (гр.1)', 'История']]
        lessons, errors, fmt = si.parse_schedule('grid.xlsx', make_xlsx(rows))
        self.assertEqual((fmt, errors), ('grid', []))
        got = [(l['class'], l['weekday'], l['period'], l['start'], l['subject'], l['teacher'], l['room']) for l in lessons]
        self.assertIn(('5-А', 1, 1, '08:00', 'Математика', 'Иванова А.', '12'), got)
        self.assertIn(('5-Б', 1, 1, '08:00', 'Русский язык', 'Петрова', '14'), got)
        self.assertIn(('5-А', 1, 2, '08:50', 'Физкультура', '', ''), got)
        self.assertIn(('5-Б', 2, 1, None, 'История', '', ''), got)
        self.assertEqual(len(got), 5)  # '—' is an empty slot

    def test_excel_time_cells(self):
        rows = [['класс', 'день', 'начало', 'конец', 'предмет'], ['5-А', 'Пн', 0.3333333333, 0.3645833333, 'Математика']]
        lessons, _, _ = si.parse_schedule('t.xlsx', make_xlsx(rows))
        self.assertEqual((lessons[0]['start'], lessons[0]['end']), ('08:00', '08:45'))

    def test_asc_xml(self):
        lessons, errors, fmt = si.parse_schedule('export.xml', ASC_XML)
        self.assertEqual((fmt, errors), ('asc', []))
        got = sorted((l['class'], l['weekday'], l['start'], l['end'], l['subject'], l['teacher'], l['room']) for l in lessons)
        self.assertEqual(got, [('5-А', 1, '08:00', '08:45', 'Математика', 'Иванова А.', ''),
                               ('5-А', 2, '08:55', '09:40', 'Физика', '', '21'),
                               ('5-А', 2, '09:50', '10:35', 'Физика', '', '21'),   # double lesson
                               ('5-Б', 1, '08:00', '08:45', 'Математика', 'Иванова А.', '')])

    def test_rejects_entities_and_garbage(self):
        with self.assertRaises(ImportError_):
            si.parse_schedule('x.xml', b'<?xml version="1.0"?><!DOCTYPE t [<!ENTITY a "aaaa">]><timetable>&a;</timetable>')
        with self.assertRaises(ImportError_):
            si.parse_schedule('x.csv', 'имя;возраст\nА;5\n'.encode())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.sid = self.store.create_school({'name': 'A'})['id']
        self.c5a = self.store.create_class(self.sid, {'name': '5-А'})['id']
        self.c5b = self.store.create_class(self.sid, {'name': '5-Б'})['id']
        self.cam_a = self.store.create_camera(self.sid, {'camera_key': 'k5a', 'name': 'Кабинет 5-А', 'room': '11', 'kind': 'classroom'})['id']
        self.cam_21 = self.store.create_camera(self.sid, {'camera_key': 'k21', 'name': 'Физика', 'room': 'каб. 21', 'kind': 'classroom'})['id']
        self.store.create_camera(self.sid, {'camera_key': 'gate', 'name': 'КПП 5-Б', 'room': 'вход', 'kind': 'entry'})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def week(self, cid):
        return [(l['weekday'], l['start_time'], l['end_time'], l['subject'], l['camera_id']) for l in self.store.list_lessons(self.sid, cid)]


class StoreTests(Base):
    def test_bells_default_and_validation(self):
        self.assertFalse(self.store.get_bells(self.sid)['custom'])
        self.assertEqual(self.store.get_bells(self.sid)['bells'][0], {'start': '08:00', 'end': '08:45'})
        with self.assertRaises(InputError):
            self.store.set_bells(self.sid, {'bells': [{'start': '08:00', 'end': '08:45'}, {'start': '08:30', 'end': '09:00'}]})
        with self.assertRaises(InputError):
            self.store.set_bells(self.sid, {'bells': [{'start': '09:00', 'end': '08:45'}]})
        r = self.store.set_bells(self.sid, {'bells': [{'start': '13:30', 'end': '14:10'}, {'start': '14:15', 'end': '14:55'}]})
        self.assertTrue(r['custom'])
        self.assertEqual(len(r['bells']), 2)

    def test_import_asc_matches_classes_rooms_and_cameras(self):
        lessons, _, _ = si.parse_schedule('export.xml', ASC_XML)
        dry = self.store.import_schedule(self.sid, lessons, dry_run=True)
        self.assertEqual((dry['total'], dry['unknown_classes'], dry['errors']), (4, [], []))
        self.assertEqual(self.store.list_lessons(self.sid), [])           # dry run writes nothing
        self.store.import_schedule(self.sid, lessons, dry_run=False)
        self.assertEqual(self.week(self.c5a), [(1, '08:00', '08:45', 'Математика', self.cam_a),   # class camera by name "Кабинет 5-А"
                                               (2, '08:55', '09:40', 'Физика', self.cam_21),      # room 21 -> camera room "каб. 21"
                                               (2, '09:50', '10:35', 'Физика', self.cam_21)])
        self.assertEqual(self.week(self.c5b), [(1, '08:00', '08:45', 'Математика', None)])        # entry camera is never a lesson camera

    def test_lesson_numbers_use_bells_groups_merge_overlaps_reported(self):
        self.store.set_bells(self.sid, {'bells': [{'start': '13:30', 'end': '14:10'}, {'start': '14:15', 'end': '14:55'}]})
        rows = [{'row': 2, 'class': '5а', 'weekday': 3, 'period': 1, 'start': None, 'end': None, 'subject': 'Английский', 'teacher': 'Ким', 'room': ''},
                {'row': 3, 'class': '5 «А»', 'weekday': 3, 'period': 1, 'start': None, 'end': None, 'subject': 'Информатика', 'teacher': 'Ли', 'room': ''},
                {'row': 4, 'class': '5-А', 'weekday': 3, 'period': None, 'start': '14:00', 'end': '14:40', 'subject': 'Химия', 'teacher': '', 'room': ''},
                {'row': 5, 'class': '5-А', 'weekday': 3, 'period': 9, 'start': None, 'end': None, 'subject': 'Труд', 'teacher': '', 'room': ''},
                {'row': 6, 'class': '9-В', 'weekday': 3, 'period': 1, 'start': None, 'end': None, 'subject': 'Труд', 'teacher': '', 'room': ''}]
        r = self.store.import_schedule(self.sid, rows, dry_run=False)
        self.assertTrue(r['used_bells'])
        self.assertEqual(self.week(self.c5a), [(3, '13:30', '14:10', 'Английский / Информатика', self.cam_a)])
        self.assertEqual(sorted(e['row'] for e in r['errors']), [4, 5])
        self.assertEqual(r['unknown_classes'], [{'name': '9-В', 'lessons': 1}])

    def test_import_replaces_only_classes_in_file(self):
        self.store.create_lesson(self.sid, {'class_id': self.c5a, 'weekday': 1, 'start_time': '08:00', 'end_time': '08:45', 'subject': 'Старый'})
        self.store.create_lesson(self.sid, {'class_id': self.c5b, 'weekday': 1, 'start_time': '08:00', 'end_time': '08:45', 'subject': 'Оставить'})
        rows = [{'row': 2, 'class': '5-А', 'weekday': 2, 'period': 1, 'start': None, 'end': None, 'subject': 'Новый', 'teacher': '', 'room': ''}]
        self.store.import_schedule(self.sid, rows, dry_run=False)
        self.assertEqual([l[3] for l in self.week(self.c5a)], ['Новый'])
        self.assertEqual([l[3] for l in self.week(self.c5b)], ['Оставить'])

    def test_generate_by_bells(self):
        dry = self.store.generate_schedule(self.sid, {'class_ids': 'all', 'weekdays': [1, 2, 3, 4, 5, 6], 'lessons_per_day': 5})
        self.assertEqual(dry['total'], 2 * 6 * 5)
        self.assertEqual(self.store.list_lessons(self.sid), [])
        r = self.store.generate_schedule(self.sid, {'class_ids': [self.c5a], 'weekdays': [1, 2], 'lessons_per_day': 2}, dry_run=False)
        self.assertEqual(r['without_camera'], 0)
        self.assertEqual(self.week(self.c5a), [(1, '08:00', '08:45', 'Урок 1', self.cam_a), (1, '08:50', '09:35', 'Урок 2', self.cam_a),
                                               (2, '08:00', '08:45', 'Урок 1', self.cam_a), (2, '08:50', '09:35', 'Урок 2', self.cam_a)])
        with self.assertRaises(InputError):
            self.store.generate_schedule(self.sid, {'class_ids': 'all', 'weekdays': [1], 'lessons_per_day': 99})
        other = self.store.create_school({'name': 'B'})['id']
        foreign = self.store.create_class(other, {'name': '1-А'})['id']
        with self.assertRaises(core.NotFound):
            self.store.generate_schedule(self.sid, {'class_ids': [foreign], 'weekdays': [1], 'lessons_per_day': 1})

    def test_generate_reuses_a_class_camera_only_when_it_is_its_home_room(self):
        mk = lambda d, cam: self.store.create_lesson(self.sid, {'class_id': self.c5b, 'weekday': d, 'start_time': '08:00',
                                                                'end_time': '08:45', 'subject': 'X', 'camera_id': cam})
        mk(1, self.cam_21), mk(2, None), mk(3, None)      # physics room once a week is not 5-Б's room
        self.store.generate_schedule(self.sid, {'class_ids': [self.c5b], 'weekdays': [1], 'lessons_per_day': 1}, dry_run=False)
        self.assertEqual(self.week(self.c5b), [(1, '08:00', '08:45', 'Урок 1', None)])
        mk(2, self.cam_21)                                 # now it is half of the lessons
        self.store.generate_schedule(self.sid, {'class_ids': [self.c5b], 'weekdays': [1], 'lessons_per_day': 1}, dry_run=False)
        self.assertEqual(self.week(self.c5b), [(1, '08:00', '08:45', 'Урок 1', self.cam_21)])

    def test_export_round_trip(self):
        lessons, _, _ = si.parse_schedule('export.xml', ASC_XML)
        self.store.import_schedule(self.sid, lessons, dry_run=False)
        before = self.week(self.c5a) + self.week(self.c5b)
        header, rows = self.store.export_schedule(self.sid)
        csv = (';'.join(header) + '\n' + '\n'.join(';'.join(str(v) for v in r) for r in rows)).encode('utf-8')
        again, errors, fmt = si.parse_schedule('raspisanie.csv', csv)
        self.assertEqual((fmt, errors), ('table', []))
        self.store.import_schedule(self.sid, again, dry_run=False)
        self.assertEqual(self.week(self.c5a) + self.week(self.c5b), before)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = s = Store(Path(cls.tmp.name) / 'db.sqlite3')
        s.create_user({'username': 'root', 'role': 'superadmin', 'password': 'test-fixture-pass-1'})
        cls.sid = s.create_school({'name': 'A'})['id']
        s.create_class(cls.sid, {'name': '5-А'})
        cls.server = ApiServer(('127.0.0.1', 0), s)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()
        cls.tmp.cleanup()

    def req(self, route, method='GET', body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        h = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        c.request(method, route, payload, h)
        r = c.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        c.close()
        return out

    def test_endpoints(self):
        st, hd, body = self.req('/api/login', 'POST', {'username': 'root', 'password': 'test-fixture-pass-1'})
        auth = {'Cookie': hd['set-cookie'].split(';')[0], 'X-CSRF-Token': json.loads(body)['csrf']}
        self.assertEqual(self.req(f'/api/s/{self.sid}/import/schedule', 'POST', {'filename': 'a.csv', 'data_base64': ''})[0], 401)
        self.assertEqual(self.req(f'/api/support/{self.sid}', 'POST', {}, auth)[0], 200)
        data = base64.b64encode(si.TEMPLATE_CSV.encode('utf-8')).decode()
        st, _, body = self.req(f'/api/s/{self.sid}/import/schedule', 'POST', {'filename': 'a.csv', 'data_base64': data}, auth)
        r = json.loads(body)
        self.assertEqual((st, r['format'], r['total'], r['unknown_classes']), (200, 'table', 2, [{'name': '5-Б', 'lessons': 1}]))
        st, _, body = self.req(f'/api/s/{self.sid}/import/schedule', 'POST',
                               {'filename': 'a.csv', 'data_base64': data, 'dry_run': False}, auth)
        self.assertTrue(json.loads(body)['applied'])
        st, hd, body = self.req(f'/api/s/{self.sid}/export/schedule.csv', headers=auth)
        self.assertEqual(st, 200)
        self.assertIn('attachment', hd['content-disposition'])
        self.assertIn('Математика', body.decode('utf-8-sig'))
        st, _, body = self.req(f'/api/s/{self.sid}/bells', 'PUT', {'bells': [{'start': '08:30', 'end': '09:15'}]}, auth)
        self.assertEqual((st, json.loads(body)['bells']), (200, [{'start': '08:30', 'end': '09:15'}]))
        st, _, body = self.req(f'/api/s/{self.sid}/lessons/generate', 'POST',
                               {'class_ids': 'all', 'weekdays': [1, 2, 3, 4, 5], 'lessons_per_day': 1}, auth)
        self.assertEqual((st, json.loads(body)['total']), (200, 5))
        self.assertEqual(self.req('/api/import/schedule-template.csv', headers=auth)[0], 200)


if __name__ == '__main__':
    unittest.main()
