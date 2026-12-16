import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import envfile  # noqa: E402


class ParseTest(unittest.TestCase):
    def test_formats(self):
        text = (
            '# comment\n'
            '\n'
            'PLAIN=value\n'
            'export EXPORTED=yes\n'
            'DQ="with spaces # not a comment"\n'
            "SQ='single'\n"
            'INLINE=abc  # trailing comment\n'
            'EMPTY=\n'
            'EQUALS=a=b=c\n'
            'bad line\n'
            '1BAD=x\n'
        )
        self.assertEqual(envfile.parse(text), {
            'PLAIN': 'value', 'EXPORTED': 'yes', 'DQ': 'with spaces # not a comment',
            'SQ': 'single', 'INLINE': 'abc', 'EMPTY': '', 'EQUALS': 'a=b=c',
        })

    def test_bom(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / '.env'
            p.write_bytes('﻿ENVTEST_BOM=1\n'.encode('utf-8'))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop('ENVTEST_BOM', None)
                envfile.load(p)
                self.assertEqual(os.environ['ENVTEST_BOM'], '1')


class LoadTest(unittest.TestCase):
    def test_real_environment_wins(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / '.env'
            p.write_text('ENVTEST_A=file\nENVTEST_B=file\n', encoding='utf-8')
            with mock.patch.dict(os.environ, {'ENVTEST_A': 'real'}):
                os.environ.pop('ENVTEST_B', None)
                applied = envfile.load(p)
                self.assertEqual(os.environ['ENVTEST_A'], 'real')
                self.assertEqual(os.environ['ENVTEST_B'], 'file')
                self.assertEqual(applied, {'ENVTEST_B': 'file'})

    def test_non_utf8_file_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / '.env'
            p.write_bytes('ENVTEST_CP=1\nHIK_SDK_DIR=C:\\путь\n'.encode('cp1251'))
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch('locale.getpreferredencoding', return_value='cp1251'):
                os.environ.pop('ENVTEST_CP', None)
                os.environ.pop('HIK_SDK_DIR', None)
                envfile.load(p)
                self.assertEqual(os.environ['ENVTEST_CP'], '1')
                self.assertEqual(os.environ['HIK_SDK_DIR'], 'C:\\путь')

    def test_missing_file_is_fine(self):
        self.assertEqual(envfile.load(Path(tempfile.gettempdir()) / 'no-such-dir' / '.env'), {})

    def test_flag(self):
        for value, expected in [('1', True), ('true', True), ('YES', True), ('on', True),
                                ('0', False), ('', False), ('no', False)]:
            with mock.patch.dict(os.environ, {'ENVTEST_FLAG': value}):
                self.assertIs(envfile.flag('ENVTEST_FLAG'), expected)


if __name__ == '__main__':
    unittest.main()
