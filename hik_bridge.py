"""Hikvision SDK bridge: decrypted live video from an NVR channel, for the AI worker.

Why: with Hik-Connect "stream encryption" on, RTSP gives encrypted H.264 that OpenCV/FFmpeg decode as green garbage.
The official HCNetSDK + PlayCtrl decrypt it with the device verification code. Those DLLs on this PC are 32-bit
(iVMS-4200), so this script runs under a 32-bit Python (vendor/python32) and pipes raw frames to the 64-bit worker.

Runs with the stdlib only. Usage (credentials via environment, never on the command line):
    set HIK_USER=admin & set HIK_PASSWORD=...
    python32 hik_bridge.py --host 192.168.1.250 --channel 1 [--stream main|sub] [--fps 5] [--sdk-dir DIR]

stdout: repeated frames  b'YV12' + <uint32 width, uint32 height, uint32 size> + size bytes (YV12 planar).
stderr: one JSON object per line: {"event": "...", ...} for status and errors.
The stream key is read from the NVR itself (ISAPI /System/Network/EZVIZ verificationCode) and never printed.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.request
from ctypes import wintypes

DEFAULT_SDK = r'C:\Program Files (x86)\iVMS-4200 Site\iVMS-4200 Client\Client'
NET_DVR_SYSHEAD, NET_DVR_STREAMDATA = 1, 2
STREAME_REALTIME = 0
T_YV12 = 3
MAGIC = b'YV12'


def say(event, **fields):
    sys.stderr.write(json.dumps({'event': event, **fields}, ensure_ascii=False) + '\n')
    sys.stderr.flush()


class PREVIEWINFO(ctypes.Structure):
    _fields_ = [('lChannel', wintypes.LONG), ('dwStreamType', wintypes.DWORD), ('dwLinkMode', wintypes.DWORD),
                ('hPlayWnd', wintypes.HWND), ('bBlocked', wintypes.DWORD), ('bPassbackRecord', wintypes.DWORD),
                ('byPreviewMode', ctypes.c_ubyte), ('byStreamID', ctypes.c_ubyte * 32), ('byProtoType', ctypes.c_ubyte),
                ('byRes1', ctypes.c_ubyte), ('byVideoCodingType', ctypes.c_ubyte), ('dwDisplayBufNum', wintypes.DWORD),
                ('byNPQMode', ctypes.c_ubyte), ('byRecvMetaData', ctypes.c_ubyte), ('byDataType', ctypes.c_ubyte),
                ('byRes', ctypes.c_ubyte * 213)]


class FRAME_INFO(ctypes.Structure):
    _fields_ = [('nWidth', ctypes.c_long), ('nHeight', ctypes.c_long), ('nStamp', ctypes.c_long),
                ('nType', ctypes.c_long), ('nFrameRate', ctypes.c_long), ('dwFrameNum', wintypes.DWORD)]


REALDATA_CB = ctypes.WINFUNCTYPE(None, wintypes.LONG, wintypes.DWORD, ctypes.POINTER(ctypes.c_ubyte), wintypes.DWORD, ctypes.c_void_p)
DEC_CB = ctypes.WINFUNCTYPE(None, ctypes.c_long, ctypes.POINTER(ctypes.c_char), ctypes.c_long, ctypes.POINTER(FRAME_INFO),
                            ctypes.c_long, ctypes.c_long)


def stream_key(host, port, user, password):
    """Verification code (= stream encryption key) from the NVR; '' when unavailable."""
    url = f'http://{host}:{port}/ISAPI/System/Network/EZVIZ'
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, url, user, password)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr), urllib.request.HTTPBasicAuthHandler(mgr))
    try:
        with opener.open(url, timeout=10) as r:
            xml = r.read(65536).decode('utf-8', 'replace')
    except OSError:
        return ''
    m = re.search(r'<verificationCode(?:\s[^>]*)?>([^<]*)</verificationCode>', xml)
    return m.group(1).strip() if m else ''


class Bridge:
    def __init__(self, args, user, password):
        self.args, self.user, self.password = args, user, password
        os.add_dll_directory(args.sdk_dir)
        os.chdir(args.sdk_dir)  # HCNetSDK loads its HCNetSDKCom components relative to the working directory
        self.sdk = ctypes.WinDLL(os.path.join(args.sdk_dir, 'HCNetSDK.dll'))
        self.play = ctypes.WinDLL(os.path.join(args.sdk_dir, 'PlayCtrl.dll'))
        self.port = ctypes.c_long(-1)
        self.key = b''
        self.out = sys.stdout.buffer
        self.lock = threading.Lock()
        self.min_gap = 1.0 / max(0.5, args.fps)
        self.last_emit = 0.0
        self.frames = 0
        self.last_data = time.monotonic()
        self.broken = threading.Event()
        self._real_cb = REALDATA_CB(self.on_data)  # keep references: the SDK calls them from its threads
        self._dec_cb = DEC_CB(self.on_frame)

    def err(self):
        return self.sdk.NET_DVR_GetLastError()

    def login(self):
        if not self.sdk.NET_DVR_Init():
            raise RuntimeError(f'NET_DVR_Init failed: {self.err()}')
        self.sdk.NET_DVR_SetConnectTime(5000, 3)
        self.sdk.NET_DVR_SetReconnect(10000, True)
        info = ctypes.create_string_buffer(512)  # NET_DVR_DEVICEINFO_V30 (+ slack)
        uid = self.sdk.NET_DVR_Login_V30(self.args.host.encode(), self.args.sdk_port, self.user.encode(), self.password.encode(), info)
        if uid < 0:
            code = self.err()
            raise RuntimeError({1: 'Неверный логин или пароль регистратора', 7: 'Регистратор недоступен (порт SDK 8000)',
                                153: 'Пользователь заблокирован регистратором'}.get(code, f'Вход в регистратор не удался (код {code})'))
        raw = info.raw
        start_dchan = raw[66] or 33
        ip_chans = raw[55] + raw[68] * 256
        return uid, start_dchan, ip_chans

    def on_data(self, handle, dtype, buf, size, user):
        try:
            self.last_data = time.monotonic()
            if dtype == NET_DVR_SYSHEAD:
                if self.port.value >= 0:
                    return
                if not self.play.PlayM4_GetPort(ctypes.byref(self.port)):
                    say('error', message='PlayM4_GetPort failed')
                    return
                p = self.port.value
                self.play.PlayM4_SetStreamOpenMode(p, STREAME_REALTIME)
                if self.key:
                    if not self.play.PlayM4_SetSecretKey(p, 1, ctypes.c_char_p(self.key), 128):
                        say('warning', message=f'PlayM4_SetSecretKey failed: {self.play.PlayM4_GetLastError(p)}')
                if not self.play.PlayM4_OpenStream(p, buf, size, 4 * 1024 * 1024):
                    say('error', message=f'PlayM4_OpenStream failed: {self.play.PlayM4_GetLastError(p)}')
                    return
                self.play.PlayM4_SetDecCallBack(p, self._dec_cb)
                if not self.play.PlayM4_Play(p, None):
                    say('error', message=f'PlayM4_Play failed: {self.play.PlayM4_GetLastError(p)}')
            elif size > 0 and self.port.value >= 0:
                self.play.PlayM4_InputData(self.port.value, buf, size)
        except Exception as exc:  # never raise into the SDK thread
            say('error', message=f'data callback: {exc}')

    def on_frame(self, port, buf, size, info, r1, r2):
        try:
            fi = info.contents
            if fi.nType != T_YV12:
                return
            now = time.monotonic()
            if now - self.last_emit < self.min_gap:
                return
            self.last_emit = now
            data = ctypes.string_at(buf, size)
            with self.lock:
                self.out.write(MAGIC + struct.pack('<III', fi.nWidth, fi.nHeight, size))
                self.out.write(data)
                self.out.flush()
            self.frames += 1
            if self.frames == 1:
                say('first_frame', width=fi.nWidth, height=fi.nHeight)
        except (BrokenPipeError, OSError):
            self.broken.set()  # the worker went away
        except Exception as exc:
            say('error', message=f'frame callback: {exc}')

    def run(self):
        self.key = stream_key(self.args.host, self.args.http_port, self.user, self.password).encode()
        say('key', available=bool(self.key))
        uid, start_dchan, ip_chans = self.login()
        if self.args.channel > max(ip_chans, 1):
            raise RuntimeError(f'На регистраторе нет канала D{self.args.channel} (IP-каналов: {ip_chans})')
        pv = PREVIEWINFO()
        pv.lChannel = start_dchan + self.args.channel - 1
        pv.dwStreamType = 0 if self.args.stream == 'main' else 1
        pv.dwLinkMode = 0  # TCP
        pv.hPlayWnd = None
        pv.bBlocked = 1
        handle = self.sdk.NET_DVR_RealPlay_V40(uid, ctypes.byref(pv), self._real_cb, None)
        if handle < 0:
            raise RuntimeError(f'Не удалось открыть канал D{self.args.channel} (код {self.err()})')
        say('started', channel=self.args.channel, sdk_channel=pv.lChannel)
        try:
            while not self.broken.is_set():
                time.sleep(1)
                if time.monotonic() - self.last_data > 20:
                    raise RuntimeError('Регистратор перестал присылать видео (20 с)')
                if self.args.seconds and time.monotonic() - self.started > self.args.seconds:
                    break
        finally:
            self.sdk.NET_DVR_StopRealPlay(handle)
            if self.port.value >= 0:
                self.play.PlayM4_Stop(self.port.value)
                self.play.PlayM4_CloseStream(self.port.value)
                self.play.PlayM4_FreePort(self.port.value)
            self.sdk.NET_DVR_Logout(uid)
            self.sdk.NET_DVR_Cleanup()


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--host', required=True)
    p.add_argument('--channel', type=int, required=True, help='IP channel number as shown by the NVR (D1 = 1)')
    p.add_argument('--stream', choices=('main', 'sub'), default='main')
    p.add_argument('--sdk-port', type=int, default=8000)
    p.add_argument('--http-port', type=int, default=80)
    p.add_argument('--fps', type=float, default=5.0)
    p.add_argument('--seconds', type=float, default=0, help='stop after N seconds (0 = run until the reader exits)')
    p.add_argument('--sdk-dir', default=os.environ.get('HIK_SDK_DIR', DEFAULT_SDK))
    args = p.parse_args()
    user, password = os.environ.get('HIK_USER', 'admin'), os.environ.get('HIK_PASSWORD', '')
    if not password:
        say('fatal', message='HIK_PASSWORD не задан')
        return 2
    if struct.calcsize('P') != 4:
        say('fatal', message='Нужен 32-битный Python (DLL iVMS-4200 32-битные)')
        return 2
    bridge = Bridge(args, user, password)
    bridge.started = time.monotonic()
    try:
        bridge.run()
    except RuntimeError as exc:
        say('fatal', message=str(exc))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
