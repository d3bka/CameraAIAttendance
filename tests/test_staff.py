import sys
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
from core import TZ, InputError, NotFound, Store, minute_key  # noqa: E402

core.PBKDF2_ITERATIONS = 1000


def last_weekday(iso_weekday):
    """Most recent past date (not today) with the given ISO weekday: inside the 30-day ingest window."""
    d = datetime.now(TZ).date() - timedelta(days=1)
    while d.isoweekday() != iso_weekday:
        d -= timedelta(days=1)
    return d


class StaffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.a = self.store.create_school({'name': 'School A'})['id']
        self.b = self.store.create_school({'name': 'School B'})['id']
        self.store.update_school(self.a, {'staff_start': '08:00', 'staff_end': '17:00', 'staff_grace_min': 10,
                                          'staff_workdays': '1,2,3,4,5,6'})
        for key, kind in (('kpp_in', 'entry'), ('kpp_out', 'exit'), ('room', 'classroom')):
            self.store.create_camera(self.a, {'camera_key': key, 'name': key, 'room': 'KPP', 'kind': kind})
        self.cams = {c['camera_key']: c['id'] for c in self.store.list_cameras(self.a)}
        self.cls = self.store.create_class(self.a, {'name': '5-A'})['id']
        self.pupil = self.store.create_student(self.a, {'code': 'S1', 'full_name': 'Pupil', 'class_id': self.cls,
                                                        'consent_confirmed': True})['id']
        self.t1 = self.store.create_staff(self.a, {'code': '30210892940028', 'full_name': 'Teacher One', 'position': 'Matematika',
                                                   'consent_confirmed': True})['id']
        self.t2 = self.store.create_staff(self.a, {'full_name': 'Teacher Two', 'position': 'Fizika', 'consent_confirmed': True})['id']
        self.day = last_weekday(1)  # a past Monday (working day)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def at(self, hh, mm, day=None):
        return datetime.combine(day or self.day, time(hh, mm), TZ)

    def face(self, code, when, conf=0.6, cam='kpp_in'):
        return self.store.ingest(self.a, {'camera_key': cam, 'event_uid': f'{code}-{cam}-{when.timestamp()}', 'event_type': 'face_match',
                                          'verification_method': 'ai_face', 'person_code': code, 'confidence': conf,
                                          'observed_at': when.isoformat()})

    def report(self, now=None, day=None):
        d = day or self.day
        r = self.store.staff_attendance(self.a, d.isoformat(), now=now or self.at(23, 0, d))
        return {row['person']['full_name']: row for row in r['rows']}, r

    def code(self, pid):
        return next(s['code'] for s in self.store.list_staff(self.a) if s['id'] == pid)

    # ------------------------------------------------------------------ separation from students
    def test_staff_hidden_from_student_views(self):
        self.assertEqual([c['name'] for c in self.store.list_classes(self.a)], ['5-A'])
        self.assertEqual([s['full_name'] for s in self.store.list_students(self.a)], ['Pupil'])
        self.assertEqual(self.store.overview(self.a)['stats']['students'], 1)
        school = self.store.list_schools(only_id=self.a)[0]
        self.assertEqual((school['students'], school['staff'], school['classes']), (1, 2, 1))
        self.assertEqual(len(self.store.list_staff(self.a)), 2)
        self.assertEqual(self.code(self.t2), f'T{self.a}-0003')  # generated code does not clash with students

    def test_staff_group_is_not_a_class(self):
        with self.store.connect() as db:
            group = self.store._staff_group(db, self.a)
        with self.assertRaises(NotFound):
            self.store.create_student(self.a, {'code': 'S9', 'full_name': 'X', 'class_id': group, 'consent_confirmed': True})
        with self.assertRaises(NotFound):
            self.store.create_lesson(self.a, {'class_id': group, 'weekday': 1, 'start_time': '08:00', 'end_time': '08:45', 'subject': 'M'})
        with self.assertRaises(InputError):
            self.store.update_student(self.a, self.t1, {'class_id': self.cls})
        with self.assertRaises(NotFound):
            self.store.tg_parent_codes(self.a, [self.t1])
        self.assertEqual(self.store.bulk_students(self.a, {'action': 'move', 'student_ids': [self.t1], 'class_id': self.cls})['moved'], 0)
        with self.assertRaises(NotFound):
            self.store.delete_class(self.a, group)

    def test_staff_requires_consent_and_unique_code(self):
        with self.assertRaises(InputError):
            self.store.create_staff(self.a, {'full_name': 'No consent'})
        with self.assertRaises(InputError):
            self.store.create_staff(self.a, {'code': 'S1', 'full_name': 'Clash', 'consent_confirmed': True})

    def test_school_isolation(self):
        with self.assertRaises(NotFound):
            self.store.update_staff(self.b, self.t1, {'position': 'x'})
        with self.assertRaises(NotFound):
            self.store.delete_staff(self.b, self.t1)
        with self.assertRaises(NotFound):
            self.store.delete_staff(self.a, self.pupil)  # a pupil is not staff
        self.assertEqual(self.store.list_staff(self.b), [])

    def test_staff_in_worker_roster(self):
        self.store.add_photo(self.a, self.t1, b'\xff\xd8\xff' + b'0' * 100)
        codes = [s['code'] for s in self.store.worker_roster(self.a)['students']]
        self.assertIn('30210892940028', codes)

    # ------------------------------------------------------------------ attendance report
    def test_present_late_absent(self):
        self.face('30210892940028', self.at(7, 52))
        self.face('30210892940028', self.at(17, 5), cam='kpp_out')
        rows, r = self.report()
        one, two = rows['Teacher One'], rows['Teacher Two']
        self.assertEqual(one['status'], 'present')
        self.assertEqual(core.from_iso(one['first_seen']).astimezone(TZ).strftime('%H:%M'), '07:52')
        self.assertEqual(core.from_iso(one['last_seen']).astimezone(TZ).strftime('%H:%M'), '17:05')
        self.assertFalse(one['left_early'])
        self.assertTrue(r['gate_worked'])
        self.assertEqual(two['status'], 'absent')

    def test_late_and_left_early(self):
        code = self.code(self.t2)
        self.face(code, self.at(8, 25))
        self.face(code, self.at(14, 0), cam='kpp_out')
        row = self.report()[0]['Teacher Two']
        self.assertEqual(row['status'], 'late')
        self.assertTrue(row['left_early'])

    def test_classroom_camera_counts_as_presence(self):
        self.face('30210892940028', self.at(9, 0), cam='room')
        self.assertEqual(self.report()[0]['Teacher One']['status'], 'late')

    def test_no_data_when_gate_cameras_silent(self):
        rows, r = self.report()
        self.assertFalse(r['gate_worked'])
        self.assertEqual(rows['Teacher One']['status'], 'no_data')

    def test_heartbeat_proves_gate_worked(self):
        with self.store.connect() as db:
            db.execute('INSERT INTO camera_uptime(camera_id,minute) VALUES(?,?)', (self.cams['kpp_in'], minute_key(self.at(8, 30))))
        self.assertEqual(self.report()[0]['Teacher One']['status'], 'absent')
        self.assertEqual(self.report(now=self.at(9, 0))[0]['Teacher One']['status'], 'not_seen')
        self.assertEqual(self.report(now=self.at(7, 0))[0]['Teacher One']['status'], 'upcoming')

    def test_day_off(self):
        sunday = last_weekday(7)
        rows, r = self.report(day=sunday)
        self.assertFalse(r['workday'])
        self.assertEqual(rows['Teacher One']['status'], 'day_off')

    def test_pending_matches(self):
        self.face('30210892940028', self.at(7, 50), conf=0.40)
        self.assertEqual(self.report()[0]['Teacher One']['status'], 'needs_review')
        self.face('30210892940028', self.at(7, 51), conf=0.40)
        self.assertEqual(self.report()[0]['Teacher One']['status'], 'present')  # two medium sightings confirm

    def test_manual_mark_wins_and_clears(self):
        self.store.set_staff_mark(self.a, {'staff_id': self.t2, 'day': self.day.isoformat(), 'status': 'excused', 'note': 'kasal'})
        row = self.report()[0]['Teacher Two']
        self.assertEqual((row['status'], row['source'], row['note']), ('excused', 'manual', 'kasal'))
        self.store.set_staff_mark(self.a, {'staff_id': self.t2, 'day': self.day.isoformat(), 'status': 'clear'})
        self.assertNotEqual(self.report()[0]['Teacher Two']['source'], 'manual')
        with self.assertRaises(NotFound):
            self.store.set_staff_mark(self.a, {'staff_id': self.pupil, 'day': self.day.isoformat(), 'status': 'present'})
        with self.assertRaises(InputError):
            self.store.set_staff_mark(self.a, {'staff_id': self.t2, 'day': (datetime.now(TZ).date() + timedelta(days=1)).isoformat(),
                                               'status': 'present'})

    def test_export(self):
        self.face('30210892940028', self.at(7, 52))
        header, rows = self.store.export_staff(self.a, self.day.isoformat(), self.day.isoformat())
        self.assertEqual(header[1], 'ФИО')
        one = next(r for r in rows if r[1] == 'Teacher One')
        self.assertEqual((one[4], one[6]), ('П', '07:52'))

    # ------------------------------------------------------------------ settings & schedule
    def test_settings_validation(self):
        with self.assertRaises(InputError):
            self.store.update_school(self.a, {'staff_start': '18:00', 'staff_end': '08:00'})
        with self.assertRaises(InputError):
            self.store.update_school(self.a, {'staff_workdays': '0,8'})
        s = self.store.update_school(self.a, {'staff_workdays': [5, 1, 1, 3]})
        self.assertEqual(s['staff_workdays'], '1,3,5')

    def test_gate_cameras_follow_working_day(self):
        w = self.store.worker_schedule(self.a, self.day.isoformat())['windows']
        start, end = (core.from_iso(x).astimezone(TZ).strftime('%H:%M') for x in w['kpp_in'][0])
        self.assertEqual((start, end), ('06:30', '18:30'))
        self.assertTrue(w['kpp_out'])
        self.assertEqual(w['room'], [])  # classroom cameras still follow lessons only
        self.assertEqual(self.store.worker_schedule(self.a, last_weekday(7).isoformat())['windows']['kpp_in'], [])

    def test_migration_from_old_database(self):
        path = Path(self.tmp.name) / 'old.sqlite3'
        import sqlite3
        conn = sqlite3.connect(path)
        conn.executescript('''CREATE TABLE schools (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, city TEXT NOT NULL DEFAULT '',
            late_grace_min INTEGER NOT NULL DEFAULT 10, face_auto_threshold REAL NOT NULL DEFAULT 0.45,
            face_review_threshold REAL NOT NULL DEFAULT 0.363, created_at TEXT NOT NULL);
            CREATE TABLE classes (id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL, name TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE students (id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL, class_id INTEGER NOT NULL, code TEXT NOT NULL,
            full_name TEXT NOT NULL, consent_at TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO schools(name,created_at) VALUES('Old','2024-01-01');
            INSERT INTO classes(school_id,name,created_at) VALUES(1,'1-A','2024-01-01');''')
        conn.close()
        old = Store(path)
        try:
            self.assertEqual([c['name'] for c in old.list_classes(1)], ['1-A'])
            old.create_staff(1, {'full_name': 'T', 'consent_confirmed': True})
            self.assertEqual(old.get_school(1)['staff_start'], '08:00')
        finally:
            old.close()


if __name__ == '__main__':
    unittest.main()
