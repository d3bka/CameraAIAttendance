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


class StaffBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.a = self.store.create_school({'name': 'School A'})['id']
        self.b = self.store.create_school({'name': 'School B'})['id']
        self.store.update_school(self.a, {'staff_start': '08:00', 'staff_end': '17:00', 'staff_grace_min': 10,
                                          'staff_workdays': '1,2,3,4,5,6'})
        for key, kind in (('kpp_in', 'entry'), ('kpp_out', 'exit'), ('room', 'observe')):
            self.store.create_camera(self.a, {'camera_key': key, 'name': key, 'room': 'KPP', 'kind': kind})
        self.cams = {c['camera_key']: c['id'] for c in self.store.list_cameras(self.a)}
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


class StaffTests(StaffBase):
    def test_staff_requires_consent_and_unique_code(self):
        with self.assertRaises(InputError):
            self.store.create_staff(self.a, {'full_name': 'No consent'})
        with self.assertRaises(InputError):
            self.store.create_staff(self.a, {'code': '30210892940028', 'full_name': 'Clash', 'consent_confirmed': True})

    def test_school_isolation(self):
        with self.assertRaises(NotFound):
            self.store.update_staff(self.b, self.t1, {'position': 'x'})
        with self.assertRaises(NotFound):
            self.store.delete_staff(self.b, self.t1)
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
            self.store.set_staff_mark(self.b, {'staff_id': self.t2, 'day': self.day.isoformat(), 'status': 'present'})
        with self.assertRaises(InputError):
            self.store.set_staff_mark(self.a, {'staff_id': self.t2, 'day': (datetime.now(TZ).date() + timedelta(days=1)).isoformat(),
                                               'status': 'present'})


    # ------------------------------------------------------------------ settings & schedule
    def test_settings_validation(self):
        with self.assertRaises(InputError):
            self.store.update_school(self.a, {'staff_start': '18:00', 'staff_end': '08:00'})
        with self.assertRaises(InputError):
            self.store.update_school(self.a, {'staff_workdays': '0,8'})
        s = self.store.update_school(self.a, {'staff_workdays': [5, 1, 1, 3]})
        self.assertEqual(s['staff_workdays'], '1,3,5')



class TimelineTests(StaffBase):
    """Green = inside, red = outside during the working day; missed passes never accuse anybody."""
    CODE = '30210892940028'

    def go(self, *passes):
        for hhmm, cam in passes:
            h, m = map(int, hhmm.split(':'))
            self.face(self.CODE, self.at(h, m), cam='kpp_in' if cam == 'in' else 'kpp_out')

    def bars(self, now=None):
        row = self.report(now=now)[0]['Teacher One']
        t = lambda v: core.from_iso(v).astimezone(TZ).strftime('%H:%M')  # noqa: E731
        return [(t(a), t(b), k) for a, b, k in row['segments']], row

    def test_lunch_outside_is_red(self):
        self.go(('07:55', 'in'), ('12:00', 'out'), ('12:45', 'in'), ('17:05', 'out'))
        bars, row = self.bars()
        self.assertEqual(bars, [('07:55', '12:00', 'in'), ('12:00', '12:45', 'out'), ('12:45', '17:05', 'in')])
        self.assertEqual((row['worked_min'], row['out_min'], row['no_exit'], row['left_early']), (505, 45, False, False))

    def test_never_left_is_one_line(self):
        self.go(('07:55', 'in'), ('17:05', 'out'))
        self.assertEqual(self.bars()[0], [('07:55', '17:05', 'in')])

    def test_short_exit_is_not_shown(self):
        self.go(('08:00', 'in'), ('10:00', 'out'), ('10:02', 'in'), ('17:00', 'out'))
        self.assertEqual(self.bars()[0], [('08:00', '17:00', 'in')])
        self.store.update_school(self.a, {'break_min': 0})
        self.assertEqual(self.bars()[1]['out_min'], 2)

    def test_left_early_is_red_until_the_end_of_the_day(self):
        self.go(('08:00', 'in'), ('15:00', 'out'))
        self.assertEqual(self.bars()[0], [('08:00', '15:00', 'in'), ('15:00', '17:00', 'out')])
        self.assertEqual(self.bars(now=self.at(15, 30))[0][-1], ('15:00', '15:30', 'out'))  # still running today

    def test_unseen_exit_invents_no_hours(self):
        self.go(('08:00', 'in'))
        bars, row = self.bars()
        self.assertEqual(bars, [('08:00', '17:00', 'unknown')])
        self.assertIsNone(row['worked_min'])
        self.assertTrue(row['no_exit'])
        now_bars, now_row = self.bars(now=self.at(11, 0))
        self.assertEqual((now_bars, now_row['inside']), ([('08:00', '11:00', 'in')], True))

    def test_missed_entry_between_two_exits_is_not_an_absence(self):
        self.go(('08:00', 'in'), ('12:00', 'out'), ('17:10', 'out'))
        self.assertEqual(self.bars()[0], [('08:00', '17:10', 'in')])

    def test_repeats_are_one_pass_but_a_quick_return_is_not_lost(self):
        self.go(('08:00', 'in'), ('08:02', 'in'), ('08:03', 'out'), ('08:04', 'in'))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 3)
        self.assertTrue(self.bars(now=self.at(9, 0))[1]['inside'])

    def test_week_and_export(self):
        self.go(('07:52', 'in'), ('12:00', 'out'), ('13:00', 'in'), ('17:30', 'out'))
        w = self.store.staff_week(self.a, self.t1, self.day.isoformat(), now=self.at(23, 0))
        self.assertEqual((len(w['days']), w['from']), (7, self.day.isoformat()))
        self.assertEqual([p['kind'] for p in w['days'][0]['pass_list']], ['exit', 'entry', 'exit', 'entry'])  # newest first
        header, rows = self.store.export_staff(self.a, self.day.isoformat(), self.day.isoformat())
        one = dict(zip(header, next(r for r in rows if r[1] == 'Teacher One')))
        self.assertEqual((one['Отметка'], one['Пришёл'], one['Ушёл'], one['На месте, ч:мм'], one['Выходил, ч:мм']), ('П', '07:52', '17:30', '8:38', '1:00'))
        with self.assertRaises(NotFound):
            self.store.staff_week(self.b, self.t1, self.day.isoformat())

    def test_gate_cameras_watch_the_working_day(self):
        w = self.store.worker_schedule(self.a, self.day.isoformat())['windows']
        start, end = (core.from_iso(x).astimezone(TZ).strftime('%H:%M') for x in w['kpp_in'][0])
        self.assertEqual((start, end), ('06:00', '21:00'))
        self.assertTrue(w['kpp_out'])
        self.assertEqual(w['room'], [])
        self.assertEqual(self.store.worker_schedule(self.a, last_weekday(7).isoformat())['windows']['kpp_in'], [])


class SnapTests(StaffBase):
    JPEG = b'\xff\xd8\xff\xe0' + b'0' * 200

    def snap(self, when, image, uid='s1'):
        return self.store.ingest(self.a, {'camera_key': 'kpp_in', 'event_uid': uid, 'event_type': 'face_match', 'verification_method': 'ai_face',
                                          'person_code': '30210892940028', 'confidence': 0.7, 'observed_at': when.isoformat()}, image)

    def test_stored_shown_and_deleted_with_the_person(self):
        eid = self.snap(self.at(8, 0), self.JPEG)['id']
        self.assertEqual(self.store.snap_file(self.a, eid).read_bytes(), self.JPEG)
        self.assertEqual(self.report()[0]['Teacher One']['snap_id'], eid)
        with self.assertRaises(NotFound):
            self.store.snap_file(self.b, eid)
        path = self.store.snap_file(self.a, eid)
        self.store.delete_staff(self.a, self.t1)
        self.assertFalse(path.exists())

    def test_bad_picture_keeps_the_pass(self):
        r = self.snap(self.at(8, 0), b'<html>')
        self.assertTrue(r['stored'])
        with self.assertRaises(NotFound):
            self.store.snap_file(self.a, r['id'])

    def test_each_client_has_its_own_limit(self):
        eid = self.snap(self.at(8, 0), self.JPEG)['id']
        self.store.purge_snaps(self.day + timedelta(days=30))
        self.assertTrue(self.store.snap_file(self.a, eid))
        self.store.update_school(self.a, {'snap_days': 7})
        self.store.purge_snaps(self.day + timedelta(days=8))
        with self.assertRaises(NotFound):
            self.store.snap_file(self.a, eid)
        self.assertEqual(self.report()[0]['Teacher One']['status'], 'present')  # the pass itself stays
        with self.assertRaises(InputError):
            self.store.update_school(self.a, {'snap_days': 5000})


class PupilsRemovalTests(unittest.TestCase):
    def test_old_database_is_backed_up_and_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'p.sqlite3'
            s = Store(path)
            sid = s.create_school({'name': 'Old'})['id']
            keep = s.create_staff(sid, {'code': 'T1', 'full_name': 'Teacher', 'consent_confirmed': True})['id']
            s.add_photo(sid, keep, b'\xff\xd8\xff' + b'1' * 50)
            now = '2026-12-01T00:00:00+00:00'
            with s.connect() as db:
                db.execute("INSERT INTO classes(id,school_id,name,kind,created_at) VALUES(50,?,'5-A','class',?)", (sid, now))
                db.execute("INSERT INTO students(id,school_id,class_id,code,full_name,consent_at,created_at) VALUES(60,?,50,'S1','Pupil',?,?)", (sid, now, now))
                db.execute("INSERT INTO users(username,password_hash,full_name,role,school_id,created_at) VALUES('teach','x','T','teacher',?,?)", (sid, now))
                db.execute('CREATE TABLE lessons (id INTEGER PRIMARY KEY, class_id INTEGER REFERENCES classes(id))')
                db.execute('INSERT INTO lessons(class_id) VALUES(50)')
            s.add_photo(sid, 60, b'\xff\xd8\xff' + b'2' * 50)
            s.close()
            s = Store(path)
            try:
                self.assertEqual([p['full_name'] for p in s.list_staff(sid)], ['Teacher'])
                self.assertEqual(len(s.list_staff(sid)[0]['photos']), 1)
                self.assertEqual(s.list_users(sid), [])
                self.assertEqual(len(list((s.photo_dir / str(sid)).iterdir())), 1)
                backup = next(Path(tmp).glob('backup-before-staff-only-*'))
                self.assertEqual(len(list((backup / 'photos' / str(sid)).iterdir())), 1)
                import sqlite3
                conn = sqlite3.connect(backup / 'p.sqlite3')
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM students WHERE full_name='Pupil'").fetchone()[0], 1)
                conn.close()
            finally:
                s.close()
            Store(path).close()  # the second start does nothing more
            self.assertEqual(len(list(Path(tmp).glob('backup-before-staff-only-*'))), 1)


if __name__ == '__main__':
    unittest.main()
