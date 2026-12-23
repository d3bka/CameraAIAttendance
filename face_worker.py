"""AI face-recognition worker for ordinary IP cameras at the entrance (RTSP / webcam / video file).

Runs unattended: ONE process watches ALL cameras of an organisation (one thread per camera) and
connects to each gate camera only around the working day, taken live from the platform.
Pipeline per frame:
  latest RTSP frame -> YuNet face detector -> quality gates (size, blur)
  -> SFace embedding -> cosine match against the enrolled photos of its employees
  -> temporal confirmation (N hits in a time window) -> POST /api/ingest (face_match)
Every minute each camera sends a heartbeat, so the platform knows when a camera was blind
and reports "no data" instead of wrongly marking everyone absent.

Privacy: whole frames are never stored. With each pass goes a crop of the recognised person; the platform keeps it
for the number of days the client has chosen. Face templates live in memory only.

    pip install -r requirements-ai.txt
    python face_worker.py --download-models
    python face_worker.py --config data/cameras.json            # all cameras, schedule-driven
    python face_worker.py --camera-key gate_in --source 0 --show # quick test with a webcam
"""
from __future__ import annotations

import argparse
import collections
import base64
import hashlib
import ipaddress
import json
import logging
import re
import os
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

try:
    import cv2
    import numpy as np
    import requests
except ImportError:  # pragma: no cover
    raise SystemExit('Install AI worker requirements: pip install -r requirements-ai.txt')

LOG = logging.getLogger('face_worker')
ROOT = Path(__file__).resolve().parent

import envfile  # noqa: E402

envfile.load()
# Hikvision NVRs/cameras lose UDP video across subnets; TCP interleaving is reliable (overridable via the env var).
os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')
MODELS = {
    'detector': ('face_detection_yunet_2023mar.onnx',
                 'https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx',
                 '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'),
    'recognizer': ('face_recognition_sface_2021dec.onnx',
                   'https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx',
                   '0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79'),
}


# Optional second-opinion model (ArcFace R50, InsightFace "buffalo_l" pack).
# LICENSE: InsightFace pretrained models are for NON-COMMERCIAL research use; obtain a commercial
# licence or swap in another 512-d ONNX face model (same 112x112 aligned input) before selling the product.
VERIFIER = ('w600k_r50.onnx', 'https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip',
            '4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43')
VERIFIER_ACCEPT = 0.40   # ArcFace cosine: same person with high probability
VERIFIER_REJECT = 0.20   # ArcFace cosine: almost certainly a different person -> veto
# Anti-spoofing (photo / phone screen held up to the camera): MiniFASNet V2, Apache-2.0
# (minivision-ai/Silent-Face-Anti-Spoofing, ONNX packaged by yakhyo/uniface-weights).
LIVENESS = ('minifasnet_v2.onnx', 'https://huggingface.co/yakhyo/uniface-weights/resolve/main/minifasnet_v2.onnx',
            'b32929adc2d9c34b9486f8c4c7bc97c1b69bc0ea9befefc380e4faae4e463907')
LIVENESS_MIN_FACE = 60       # below this the model is not reliable on CCTV images -> no opinion
LIVENESS_SUSPECT = 0.5       # P(real) below this: flag the sighting for a human instead of auto-marking
LEARN_MIN_SCORE = 0.55       # self-learning: main model must be confident ...
LEARN_MIN_SECOND = 0.50      # ... and the second model must agree
LEARN_MAX_SIMILARITY = 0.85  # skip views that are almost identical to existing references
LEARN_MIN_FACE = 80
LEARN_MIN_SHARPNESS = 40.0


def redact(url: str) -> str:
    try:
        parts = urlsplit(url)
        return f'{parts.scheme}://{parts.hostname or "?"}{":" + str(parts.port) if parts.port else ""}{parts.path}'
    except ValueError:
        return '<source>'


MAC_RE = re.compile(r'([0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2}')


def camera_ip(source):
    """IPv4 address of an RTSP camera on a private network, else None (webcams/files are not pinned)."""
    try:
        host = urlsplit(str(source)).hostname
        ip = ipaddress.ip_address(socket.gethostbyname(host)) if host else None
    except (ValueError, OSError):
        return None
    return str(ip) if ip and ip.version == 4 and ip.is_private else None


def arp_mac(ip, port=554):
    """MAC address of `ip` from the OS ARP cache, after a bare TCP probe (no data, no credentials)."""
    try:
        with socket.create_connection((ip, port), timeout=2):
            pass
    except OSError:
        return None
    try:
        if os.name == 'nt':
            out = subprocess.run(['arp', '-a', ip], capture_output=True, timeout=5).stdout.decode('ascii', 'ignore')
            line = next((l for l in out.splitlines() if l.split()[:1] == [ip]), '')
        else:
            line = next((l for l in Path('/proc/net/arp').read_text().splitlines() if l.split()[:1] == [ip]), '')
    except (OSError, subprocess.SubprocessError):
        return None
    m = MAC_RE.search(line)
    return m.group(0).lower().replace('-', ':') if m else None


class CameraPins:
    """Trust-on-first-use: remember each camera's MAC address and never send its password to another device.

    Protects RTSP credentials when the worker PC moves to another network where the same IP belongs
    to someone else (the RTSP client may otherwise hand the password to that device)."""

    def __init__(self, path: Path, enabled=True, mac_lookup=arp_mac):
        self.path, self.enabled, self.mac_lookup = Path(path), enabled, mac_lookup
        self.lock = threading.Lock()
        try:
            self.pins = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.pins = {}
        self.warned: dict[str, float] = {}

    def verify(self, camera_key, source):
        ip = camera_ip(source)
        if not self.enabled or ip is None:
            return True
        port = urlsplit(str(source)).port or 554
        mac = self.mac_lookup(ip, port)
        with self.lock:
            pinned = self.pins.get(camera_key, {}).get('mac')
            if mac is None:
                self._warn(camera_key, f'camera {ip} not reachable; not sending credentials')
                return False
            if pinned is None:
                self.pins[camera_key] = {'mac': mac, 'ip': ip, 'pinned_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
                self._save()
                LOG.info('[%s] camera identity pinned (MAC %s)', camera_key, mac)
                return True
            if pinned != mac:
                self._warn(camera_key, f'IDENTITY MISMATCH: {ip} is {mac}, expected {pinned}. Wrong network or replaced camera - '
                                       f'credentials NOT sent. If the camera was replaced: python face_worker.py --reset-pin {camera_key}')
                return False
            return True

    def reset(self, camera_key):
        with self.lock:
            removed = self.pins.pop(camera_key, None) is not None
            self._save()
        return removed

    def _warn(self, key, message):
        now = time.monotonic()
        if now - self.warned.get(key, -1e9) > 300:
            self.warned[key] = now
            LOG.warning('[%s] %s', key, message)

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.pins, indent=2), encoding='utf-8')
        tmp.replace(self.path)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for block in iter(lambda: fh.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def ensure_models(models_dir: Path, download=False) -> dict:
    models_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for key, (name, url, digest) in MODELS.items():
        path = models_dir / name
        if not path.exists():
            if not download:
                raise SystemExit(f'Model {name} not found. Run: python face_worker.py --download-models')
            LOG.info('Downloading %s ...', name)
            tmp = path.with_suffix('.part')
            with requests.get(url, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                with tmp.open('wb') as fh:
                    for chunk in resp.iter_content(1 << 16):
                        fh.write(chunk)
            tmp.replace(path)
        actual = file_sha256(path)
        if actual != digest:
            path.unlink(missing_ok=True)
            raise SystemExit(f'Checksum mismatch for {name}; file removed. Re-run --download-models.')
        paths[key] = path
    return paths


# --------------------------------------------------------------------------- vision engine
class FaceEngine:
    def __init__(self, paths: dict, det_score=0.75):
        self.detector = cv2.FaceDetectorYN.create(str(paths['detector']), '', (320, 320), det_score, 0.3, 5000)
        self.recognizer = cv2.FaceRecognizerSF.create(str(paths['recognizer']), '')

    def detect(self, image, max_width=None):
        """Return faces as an (N, 15) array in ORIGINAL image coordinates."""
        h, w = image.shape[:2]
        scale = 1.0
        work = image
        if max_width and w > max_width:
            scale = max_width / w
            work = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        self.detector.setInputSize((work.shape[1], work.shape[0]))
        _, faces = self.detector.detect(work)
        if faces is None:
            return np.zeros((0, 15), dtype=np.float32)
        faces = faces.copy()
        faces[:, :14] /= scale
        return faces

    def embed(self, image, face):
        aligned = self.recognizer.alignCrop(image, face)
        feature = self.recognizer.feature(aligned).flatten().astype(np.float32)
        norm = float(np.linalg.norm(feature))
        return (feature / norm if norm else feature), aligned


class Verifier:
    """Second, stronger face model. Runs only on faces the main model already matched to a person,
    so CPU cost stays low. ONNX Runtime sessions are safe to share between camera threads."""

    def __init__(self, path: Path):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.session = ort.InferenceSession(str(path), opts, providers=['CPUExecutionProvider'])
        self.input = self.session.get_inputs()[0].name

    def embed(self, aligned_bgr):
        rgb = cv2.cvtColor(aligned_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
        blob = ((rgb - 127.5) / 127.5).transpose(2, 0, 1)[None]
        feature = self.session.run(None, {self.input: blob})[0][0].astype(np.float32)
        norm = float(np.linalg.norm(feature))
        return feature / norm if norm else feature


class Liveness:
    """P(real face) for a detected face; crop/scale exactly as the Silent-Face MiniFASNet V2 expects."""

    def __init__(self, path: Path, scale=2.7):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), opts, providers=['CPUExecutionProvider'])
        self.input = self.session.get_inputs()[0].name
        self.size = tuple(self.session.get_inputs()[0].shape[2:4][::-1])
        self.scale = scale

    def real_prob(self, image, face):
        x, y, w, h = (float(v) for v in face[:4])
        H, W = image.shape[:2]
        scale = min((H - 1) / max(h, 1), (W - 1) / max(w, 1), self.scale)
        cx, cy = x + w / 2, y + h / 2
        x1, y1 = max(0, int(cx - w * scale / 2)), max(0, int(cy - h * scale / 2))
        x2, y2 = min(W - 1, int(cx + w * scale / 2)), min(H - 1, int(cy + h * scale / 2))
        crop = cv2.resize(image[y1:y2 + 1, x1:x2 + 1], self.size).astype(np.float32).transpose(2, 0, 1)[None]
        logits = self.session.run(None, {self.input: crop})[0][0]
        p = np.exp(logits - logits.max())
        return float(p[1] / p.sum())  # class 1 = live; 0 and 2 = print / replay attacks


def load_liveness(models_dir: Path, download=False, disabled=False):
    if disabled:
        return None
    name, url, digest = LIVENESS
    path = models_dir / name
    if not path.exists():
        if not download:
            LOG.info('Anti-spoofing model not installed (optional): python face_worker.py --download-models')
            return None
        models_dir.mkdir(parents=True, exist_ok=True)
        with requests.get(url, timeout=60) as resp:
            resp.raise_for_status()
            path.write_bytes(resp.content)
    if file_sha256(path) != digest:
        path.unlink(missing_ok=True)
        raise SystemExit(f'Checksum mismatch for {name}; file removed. Re-run --download-models.')
    try:
        model = Liveness(path)
    except ImportError:
        LOG.warning('onnxruntime is not installed; anti-spoofing disabled (pip install onnxruntime)')
        return None
    LOG.info('Anti-spoofing enabled: %s (suspect below %.2f, faces >= %d px)', name, LIVENESS_SUSPECT, LIVENESS_MIN_FACE)
    return model


def load_verifier(models_dir: Path, path=None, download=False, disabled=False):
    """Return a Verifier or None (the worker runs fine without it)."""
    if disabled:
        return None
    name, url, digest = VERIFIER
    target = Path(path) if path else models_dir / name
    if not target.exists():
        if not download:
            LOG.info('Second-opinion model not installed (optional): python face_worker.py --download-verifier')
            return None
        LOG.info('Downloading second-opinion model pack (~290 MB, non-commercial licence) ...')
        models_dir.mkdir(parents=True, exist_ok=True)
        tmp = models_dir / 'buffalo_l.zip.part'
        with requests.get(url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            with tmp.open('wb') as fh:
                for chunk in resp.iter_content(1 << 20):
                    fh.write(chunk)
        with zipfile.ZipFile(tmp) as zf:
            member = next(m for m in zf.namelist() if m.endswith(name))
            target.write_bytes(zf.read(member))
        tmp.unlink(missing_ok=True)
    if not path and file_sha256(target) != digest:
        target.unlink(missing_ok=True)
        raise SystemExit(f'Checksum mismatch for {name}; file removed. Re-run --download-verifier.')
    try:
        verifier = Verifier(target)
    except ImportError:
        LOG.warning('onnxruntime is not installed; second-opinion model disabled (pip install onnxruntime)')
        return None
    LOG.info('Second-opinion model enabled: %s (accept >= %.2f, veto < %.2f)', target.name, VERIFIER_ACCEPT, VERIFIER_REJECT)
    return verifier


def blur_score(crop) -> float:
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def enrollment_quality(faces, min_face_px=60):
    """Pick the face to enrol from a reference photo. Returns (status, index|None)."""
    if len(faces) == 0:
        return 'no_face', None
    areas = faces[:, 2] * faces[:, 3]
    order = np.argsort(areas)[::-1]
    best = int(order[0])
    if len(faces) > 1 and areas[order[1]] * 2.0 > areas[best]:
        return 'multiple_faces', None
    if faces[best, 2] < min_face_px:
        return 'too_small', None
    return 'ok', best


# --------------------------------------------------------------------------- matching logic (pure numpy)
class Gallery:
    """Enrolled face templates of one school (several photos per person)."""

    def __init__(self):
        self.features = np.zeros((0, 128), dtype=np.float32)
        self.codes: list[str] = []
        self.second: dict[str, np.ndarray] = {}   # person code -> stacked second-model templates
        self.by_sha: dict[str, tuple] = {}

    def rebuild(self, entries):
        """entries: iterable of (person_code, feature or None[, second_feature or None])."""
        feats, codes, second = [], [], {}
        for entry in entries:
            code, feat = entry[0], entry[1]
            feat2 = entry[2] if len(entry) > 2 else None
            if feat is not None:
                feats.append(feat)
                codes.append(code)
                if feat2 is not None:
                    second.setdefault(code, []).append(feat2)
        self.features = np.vstack(feats).astype(np.float32) if feats else np.zeros((0, 128), dtype=np.float32)
        self.codes = codes
        self.second = {code: np.vstack(v).astype(np.float32) for code, v in second.items()}

    def verify(self, code, feature2):
        """Second-model score of this face against the person's own templates (None if unavailable)."""
        templates = self.second.get(code)
        if templates is None or feature2 is None:
            return None
        return float((templates @ feature2).max())

    @property
    def students(self):
        return len(set(self.codes))

    def match(self, feature, margin=0.04):
        """Best person and score; None if ambiguous between two different people."""
        if not len(self.codes):
            return None
        scores = self.features @ feature
        best_per_code: dict[str, float] = {}
        for code, score in zip(self.codes, scores.tolist()):
            if score > best_per_code.get(code, -1.0):
                best_per_code[code] = score
        ranked = sorted(best_per_code.items(), key=lambda kv: kv[1], reverse=True)
        code, best = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else -1.0
        if best - second < margin:
            return None
        return code, best, second


class Confirmer:
    """Require several consistent sightings before reporting a person (filters one-frame mistakes)."""

    def __init__(self, min_hits=3, window=20.0, cooldown=60.0):
        self.min_hits, self.window, self.cooldown = min_hits, window, cooldown
        self.hits: dict[str, collections.deque] = {}
        self.last_sent: dict[str, float] = {}

    def observe(self, code: str, score: float, now: float, second: float | None = None, live: float | None = None):
        """Returns None, or (median score, median second-model score|None, min liveness|None) when confirmed."""
        q = self.hits.setdefault(code, collections.deque())
        q.append((now, score, second, live))
        while q and now - q[0][0] > self.window:
            q.popleft()
        if len(q) < self.min_hits:
            return None
        if now - self.last_sent.get(code, -1e9) < self.cooldown:
            return None
        self.last_sent[code] = now
        confidence = statistics.median(x[1] for x in q)
        seconds = [x[2] for x in q if x[2] is not None]
        lives = [x[3] for x in q if x[3] is not None]
        q.clear()
        # liveness: the WORST frame counts - one clear photo/screen frame is enough to ask a human
        return confidence, (statistics.median(seconds) if seconds else None), (min(lives) if lives else None)


# --------------------------------------------------------------------------- I/O
def frame_garbled(frame) -> bool:
    """Frames decoded without their reference data (Hik-Connect stream encryption, heavy packet loss) come out as
    flat saturated green. Such video must never be treated as 'the camera works, nobody was there'."""
    if frame is None or frame.size == 0:
        return False
    small = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)
    b, g, r = small[..., 0], small[..., 1], small[..., 2]
    greenish = np.mean((g > r + 40) & (g > b + 40))
    return bool(greenish > 0.6)


HIK_PYTHON32 = Path(os.environ.get('HIK_PYTHON32', ROOT / 'vendor' / 'python32' / 'py' / 'python.exe'))


class HikCapture:
    """cv2.VideoCapture look-alike for hik://user:pass@nvr:8000/<channel>?stream=main&http=80.
    Runs hik_bridge.py under 32-bit Python (official Hikvision SDK, decrypts Hik-Connect encrypted streams)
    and reads raw YV12 frames from its stdout. Credentials go to the bridge via environment, not argv."""

    def __init__(self, source, first_frame_timeout=25.0):
        from urllib.parse import parse_qs, unquote
        u = urlsplit(source)
        q = parse_qs(u.query)
        self.error = ''
        self.proc = None
        self._pending = None
        if not HIK_PYTHON32.is_file():
            self.error = f'Нет 32-битного Python для SDK Hikvision ({HIK_PYTHON32})'
            return
        env = dict(os.environ, HIK_USER=unquote(u.username or 'admin'), HIK_PASSWORD=unquote(u.password or ''))
        cmd = [str(HIK_PYTHON32), '-I', str(ROOT / 'hik_bridge.py'), '--host', u.hostname or '', '--sdk-port', str(u.port or 8000),
               '--http-port', q.get('http', ['80'])[0], '--channel', u.path.strip('/') or '1',
               '--stream', q.get('stream', ['main'])[0], '--fps', q.get('fps', ['6'])[0]]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            self.error = f'Мост SDK не запустился: {exc}'
            return
        threading.Thread(target=self._read_stderr, daemon=True).start()
        result = {}
        reader = threading.Thread(target=lambda: result.setdefault('frame', self._read_frame()), daemon=True)
        reader.start()
        reader.join(first_frame_timeout)
        frame = result.get('frame')
        if frame is None:
            self.error = self.error or 'Регистратор не прислал видео через SDK'
            self.release()
        else:
            self._pending = frame

    def _read_stderr(self):
        for line in self.proc.stderr:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get('event') in ('fatal', 'error'):
                self.error = str(msg.get('message', ''))[:200]
                LOG.warning('Hikvision SDK: %s', self.error)

    def _read_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def _read_frame(self):
        if self.proc is None:
            return None
        head = self._read_exact(16)
        if head is None or head[:4] != b'YV12':
            return None
        w, h, size = struct.unpack('<III', head[4:])
        data = self._read_exact(size)
        if data is None or size < w * h * 3 // 2:
            return None
        yuv = np.frombuffer(data, np.uint8)[: w * h * 3 // 2].reshape(h * 3 // 2, w)
        return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_YV12)

    def isOpened(self):
        return self.proc is not None and (self._pending is not None or self.proc.poll() is None)

    def read(self):
        if self._pending is not None:
            frame, self._pending = self._pending, None
            return True, frame
        frame = self._read_frame()
        return frame is not None, frame

    def get(self, prop):
        return 0

    def release(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass


def open_capture(source):
    """RTSP over TCP: Hikvision recorders often drop UDP video between subnets.
    hik:// goes through the official Hikvision SDK bridge (encrypted NVR streams)."""
    if isinstance(source, str) and source.lower().startswith('hik://'):
        return HikCapture(source)
    if isinstance(source, str) and source.lower().startswith('rtsp'):
        return cv2.VideoCapture(source, cv2.CAP_FFMPEG)
    return cv2.VideoCapture(source)


class FrameGrabber(threading.Thread):
    """Continuously reads the stream and keeps only the newest frame (no RTSP lag on slow CPUs)."""

    def __init__(self, source, guard=None):
        super().__init__(daemon=True)
        self.guard = guard  # callable -> bool; checked before every (re)connect
        self.source = int(source) if str(source).isdigit() else source
        self.is_file = isinstance(self.source, str) and Path(self.source).is_file()
        self.lock = threading.Lock()
        self.frame = None
        self.frame_time = 0.0
        self.frames = 0
        self.error = ''  # human-readable reason shown in the panel ('' = fine)
        self.stop = threading.Event()

    def latest(self):
        with self.lock:
            return self.frame, self.frame_time

    def run(self):
        while not self.stop.is_set():
            if self.guard is not None and not self.guard():
                self.error = 'Камера не прошла проверку подлинности (MAC); подключение заблокировано'
                self.stop.wait(30)
                continue
            cap = open_capture(self.source)
            if not cap.isOpened():
                self.error = getattr(cap, 'error', '') or 'Не удалось открыть видеопоток (адрес, логин/пароль или сеть)'
                LOG.warning('Cannot open video source; retrying in 5 s')
                self.stop.wait(5)
                continue
            fps = cap.get(cv2.CAP_PROP_FPS) or 25
            self.error = ''
            LOG.info('Video source connected')
            try:
                while not self.stop.is_set():
                    ok, frame = cap.read()
                    if not ok:
                        break
                    with self.lock:
                        self.frame, self.frame_time = frame, time.monotonic()
                        self.frames += 1
                    if self.is_file:
                        time.sleep(1.0 / max(1.0, fps))
            finally:
                cap.release()
            if self.is_file:
                LOG.info('Video file finished')
                self.stop.set()
                return
            self.error = 'Видеопоток прервался или кадры не декодируются'
            LOG.warning('Video stream lost; reconnecting in 5 s')
            self.stop.wait(5)


class Platform:
    """HTTP client for one thread (requests.Session is not shared between threads)."""

    def __init__(self, api: str, token: str, camera_key: str = ''):
        self.api = api.rstrip('/')
        self.camera_key = camera_key
        self.session = requests.Session()
        self.session.headers['X-Ingest-Token'] = token
        self.outbox: collections.deque = collections.deque(maxlen=2000)  # ~100 MB at worst: passes keep their photos while offline

    def get_json(self, path):
        r = self.session.get(self.api + path, timeout=15)
        r.raise_for_status()
        return r.json()

    def roster(self):
        return self.get_json('/api/worker/roster')

    def schedule(self):
        return self.get_json('/api/worker/schedule')

    def photo(self, pid):
        r = self.session.get(f'{self.api}/api/worker/photos/{pid}', timeout=30)
        r.raise_for_status()
        return r.content

    def photo_quality(self, pid, status):
        try:
            self.session.post(f'{self.api}/api/worker/photos/{pid}/quality', json={'face_status': status}, timeout=10)
        except requests.RequestException:
            pass

    def auto_photo(self, code, jpeg_bytes):
        try:
            r = self.session.post(self.api + '/api/worker/auto-photo', timeout=15,
                                  json={'code': code, 'data_base64': base64.b64encode(jpeg_bytes).decode('ascii')})
            return r.status_code == 200 and r.json().get('stored')
        except (requests.RequestException, ValueError):
            return False

    def cameras(self):
        """Camera sources configured in the panel: {camera_key: url}."""
        return self.get_json('/api/worker/cameras').get('cameras', {})

    def requests_pending(self):
        """{'snapshot': [camera_key], 'live': {camera_key: 'small'|'large'}, 'nvr_scan': [recorder]} the panel is waiting for.
        caps tells the platform this worker can scan recorders in the school's LAN for it."""
        data = self.get_json('/api/worker/requests?caps=nvr_scan')
        return {'snapshot': data.get('snapshot', []), 'live': data.get('live', {}), 'nvr_scan': data.get('nvr_scan', [])}

    def nvr_scan_result(self, payload):
        try:
            self.session.post(self.api + '/api/worker/nvr-scan', json=payload, timeout=20)
        except requests.RequestException as exc:
            LOG.warning('NVR scan upload failed: %s', type(exc).__name__)

    def live_frame(self, camera_key, jpeg_bytes):
        """One live-view frame (kept in server memory for seconds, never stored). False = nobody watches any more."""
        try:
            r = self.session.post(self.api + '/api/worker/live', data=jpeg_bytes, timeout=10,
                                  headers={'Content-Type': 'image/jpeg', 'X-Camera-Key': camera_key})
            if r.status_code != 200:
                return False
            return bool(r.json().get('continue'))
        except (requests.RequestException, ValueError):
            return False

    def snapshot(self, camera_key, jpeg_bytes, info):
        payload = {'camera_key': camera_key, **info}
        if jpeg_bytes:
            payload['data_base64'] = base64.b64encode(jpeg_bytes).decode('ascii')
        try:
            self.session.post(self.api + '/api/worker/snapshot', json=payload, timeout=20)
        except requests.RequestException as exc:
            LOG.warning('[%s] snapshot upload failed: %s', camera_key, type(exc).__name__)

    def heartbeat(self, ok, stats, idle=False, error=''):
        try:
            r = self.session.post(self.api + '/api/worker/heartbeat',
                                  json={'camera_key': self.camera_key, 'ok': ok, 'idle': idle, 'error': error, **stats}, timeout=10)
            if r.status_code >= 400:
                LOG.warning('[%s] heartbeat rejected: HTTP %s %s', self.camera_key, r.status_code, r.text[:200])
        except requests.RequestException as exc:
            LOG.warning('[%s] heartbeat failed: %s', self.camera_key, type(exc).__name__)

    def send_match(self, code, confidence, second=None, live=None, photo=None):
        event = {'camera_key': self.camera_key, 'event_uid': 'face-' + uuid.uuid4().hex,
                 'event_type': 'face_match', 'verification_method': 'ai_face', 'person_code': code,
                 'confidence': round(float(confidence), 4), 'observed_at': datetime.now(timezone.utc).isoformat()}
        if second is not None:
            event['second_score'] = round(min(1.0, max(0.0, float(second))), 4)
        if live is not None:
            event['liveness'] = round(min(1.0, max(0.0, float(live))), 4)
        if photo:
            event['photo_base64'] = base64.b64encode(photo).decode('ascii')
        self.outbox.append(event)
        self.flush()

    def flush(self):
        """Deliver queued events; keep them on network failure (events are idempotent by event_uid)."""
        while self.outbox:
            event = self.outbox[0]
            try:
                r = self.session.post(self.api + '/api/ingest', json=event, timeout=10)
            except requests.RequestException:
                LOG.warning('[%s] platform unreachable; %d event(s) queued', self.camera_key, len(self.outbox))
                return
            self.outbox.popleft()
            if r.status_code >= 400:
                LOG.warning('[%s] event rejected: HTTP %s %s', self.camera_key, r.status_code, r.text[:200])
            else:
                body = r.json()
                second = f", 2nd model {event['second_score']:.2f}" if 'second_score' in event else ''
                LOG.info('[%s] recognised %s (%.2f%s) -> %s', self.camera_key, event['person_code'], event['confidence'],
                         second, 'confirmed' if body.get('verified') else body.get('review_status') or body.get('reason'))


class SharedGallery:
    """Gallery used by all camera threads; rebuilt atomically by the sync thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.gallery = Gallery()
        self.review_threshold = 0.363
        self.verifier: Verifier | None = None
        self.pins: CameraPins | None = None
        self.liveness: Liveness | None = None
        self.auto_learn = False
        self.learned: dict[str, str] = {}  # person code -> date of the last camera-learned photo

    def match(self, feature, margin):
        with self.lock:
            return self.gallery.match(feature, margin), self.review_threshold

    def verify(self, code, feature2):
        with self.lock:
            return self.gallery.verify(code, feature2)


def sync_gallery(engine: FaceEngine, platform: Platform, shared: SharedGallery, min_face_px=60):
    roster = platform.roster()
    entries = []
    cache = shared.gallery.by_sha
    for student in roster['students']:
        for photo in student['photos']:
            cached = cache.get(photo['sha256'])
            if cached is None:
                feature, feature2, status = None, None, 'unreadable'
                try:
                    data = np.frombuffer(platform.photo(photo['id']), dtype=np.uint8)
                    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
                    if image is not None:
                        faces = engine.detect(image, max_width=1280)
                        status, idx = enrollment_quality(faces, min_face_px)
                        if idx is not None:
                            feature, aligned = engine.embed(image, faces[idx])
                            if shared.verifier is not None:
                                feature2 = shared.verifier.embed(aligned)
                except requests.RequestException as exc:
                    LOG.warning('Photo download failed: %s', type(exc).__name__)
                    continue
                cached = (status, feature, feature2)
                if status != photo.get('face_status'):
                    platform.photo_quality(photo['id'], status)
            entries.append((student['code'], photo['sha256'], cached))
    fresh = Gallery()
    fresh.by_sha = {sha: cached for _, sha, cached in entries}
    fresh.rebuild((code, cached[1], cached[2] if len(cached) > 2 else None) for code, _, cached in entries)
    with shared.lock:
        shared.gallery = fresh
        shared.review_threshold = roster['face_review_threshold']
        shared.auto_learn = bool(roster.get('auto_learn')) and not getattr(shared, 'auto_learn_disabled', False)
    LOG.info('Gallery: %d template(s) for %d person(s)', len(fresh.codes), fresh.students)
    return roster


class Schedule:
    """Today's watch windows per camera, refreshed from the platform (settings can change any time)."""

    def __init__(self, always_on=False):
        self.always_on = always_on
        self.lock = threading.Lock()
        self.windows: dict[str, list] = {}
        self.loaded = False

    def update(self, data):
        parsed = {key: [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in spans]
                  for key, spans in data['windows'].items()}
        with self.lock:
            self.windows, self.loaded = parsed, True

    def active(self, camera_key, now=None):
        if self.always_on:
            return True
        now = now or datetime.now(timezone.utc)
        with self.lock:
            if not self.loaded:
                return True  # platform unreachable at start: better to watch than to miss someone
            return any(a <= now <= b for a, b in self.windows.get(camera_key, []))

    def next_start(self, camera_key, now=None):
        now = now or datetime.now(timezone.utc)
        with self.lock:
            upcoming = [a for a, _ in self.windows.get(camera_key, []) if a > now]
        return min(upcoming) if upcoming else None


LIVE_HOLD = 15.0  # seconds a live-view request keeps the camera open (the panel repeats it every ~10 s)
LIVE_PROFILES = {'small': (640, 60, 1.0), 'large': (1280, 70, 0.5)}  # max width, JPEG quality, seconds between frames


class LiveSender(threading.Thread):
    """Streams ~1-2 fps JPEGs of one camera to the panel while somebody is watching (no recording anywhere)."""

    def __init__(self, worker):
        super().__init__(daemon=True, name=f'live-{worker.camera_key}')
        self.worker = worker
        self.platform = Platform(worker.args.api, worker.token, worker.camera_key)  # own HTTP session for this thread

    def run(self):
        w, last_t = self.worker, 0.0
        while not w.stop_event.is_set() and time.monotonic() < w.live_until:
            width, quality, interval = LIVE_PROFILES.get(w.live_size, LIVE_PROFILES['small'])
            started = time.monotonic()
            grabber = w.grabber
            frame, t = grabber.latest() if grabber is not None else (None, 0.0)
            if frame is not None and t != last_t:
                last_t = t
                scale = min(1.0, width / frame.shape[1])
                if scale < 1:
                    frame = cv2.resize(frame, (int(frame.shape[1] * scale), int(frame.shape[0] * scale)), interpolation=cv2.INTER_AREA)
                ok, jpg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
                if ok and not self.platform.live_frame(w.camera_key, jpg.tobytes()):
                    w.live_until = 0.0  # the viewer closed the page
                    break
            w.stop_event.wait(max(0.05, interval - (time.monotonic() - started)))


class CameraWorker(threading.Thread):
    """Watches one camera: connects only inside its schedule window, recognises, reports, heartbeats.
    Outside the window it may also be opened for the panel's live view (then without recognition)."""

    def __init__(self, camera_key, source, paths, token, shared, schedule, args, stop_event):
        super().__init__(daemon=True, name=f'cam-{camera_key}')
        self.camera_key, self.source, self.paths = camera_key, source, paths
        self.shared, self.schedule, self.args, self.stop_event = shared, schedule, args, stop_event
        self.platform = Platform(args.api, token, camera_key)
        self.token = token
        self.live_until, self.live_size, self.live_sender = 0.0, 'small', None
        self.confirmer = Confirmer(args.min_hits, args.window, args.cooldown)
        self.stats = collections.Counter()
        self.finished = False  # a video file reached its end
        self.grabber = None
        self.snapshot_requested = threading.Event()  # set by the manager when an admin presses «Проверить»
        self.frame_shape = None
        self.max_face = 0
        self.garbled = False

    def request_live(self, size):
        self.live_size = size if size in LIVE_PROFILES else 'small'
        self.live_until = time.monotonic() + LIVE_HOLD

    def run(self):
        try:
            self._loop()
        except Exception:  # never let one broken camera kill the whole worker silently
            LOG.exception('[%s] camera thread crashed', self.camera_key)
        finally:
            self.finished = True

    def _loop(self):
        args = self.args
        engine = FaceEngine(self.paths, det_score=args.det_score)  # OpenCV DNN objects are per-thread
        grabber = None
        last_frames, last_heartbeat, last_frame_time = 0, time.monotonic(), 0.0
        period = 1.0 / args.fps
        src = str(self.source)
        src_label = 'webcam' if src.isdigit() else ('video file' if Path(src).is_file() else redact(src))
        try:
            while not self.stop_event.is_set():
                loop_start = time.monotonic()
                active = self.schedule.active(self.camera_key)  # recognition window
                live = time.monotonic() < self.live_until          # somebody watches it in the panel
                if (active or live) and grabber is None:
                    LOG.info('[%s] %s -> connecting to %s', self.camera_key, 'watch window open' if active else 'live view',
                             src_label)
                    guard = (lambda: self.shared.pins.verify(self.camera_key, self.source)) if self.shared.pins else None
                    grabber = self.grabber = FrameGrabber(self.source, guard=guard)
                    grabber.start()
                    last_frames = 0
                elif not active and not live and grabber is not None:
                    nxt = self.schedule.next_start(self.camera_key)
                    LOG.info('[%s] window closed -> camera released%s', self.camera_key,
                             f'; next at {nxt.astimezone().strftime("%H:%M")}' if nxt else '; done for today')
                    grabber.stop.set()
                    grabber = self.grabber = None
                if grabber is not None:
                    frame, frame_time = grabber.latest()
                    if frame is not None and frame_time != last_frame_time:
                        last_frame_time = frame_time
                        self.frame_shape = frame.shape[1::-1]
                        if self.stats['processed'] % 20 == 0:
                            self.garbled = frame_garbled(frame)
                        if active:
                            faces = self.process(engine, frame)
                        elif self.snapshot_requested.is_set():
                            faces = engine.detect(frame, max_width=args.det_width)
                        if self.snapshot_requested.is_set():
                            self.snapshot_requested.clear()
                            send_snapshot(self.platform, self.camera_key, frame, faces, self.args.min_face)
                    if live and (self.live_sender is None or not self.live_sender.is_alive()):
                        self.live_sender = LiveSender(self)
                        self.live_sender.start()
                    if grabber.is_file and grabber.stop.is_set():
                        LOG.info('[%s] video file finished', self.camera_key)
                        return
                now = time.monotonic()
                if now - last_heartbeat >= 60:
                    if grabber is not None and active:
                        frames = grabber.frames - last_frames
                        last_frames = grabber.frames
                        error = grabber.error or ('Видео искажено: вероятно, включено шифрование потока на регистраторе'
                                                  if self.garbled else '')
                        self.platform.heartbeat(frames > 0 and not self.garbled, self.heartbeat_stats(now - last_heartbeat, frames),
                                                error=error)
                        self.warn_small_faces()
                    else:  # outside the window (live view alone does not count as watching)
                        if grabber is not None:
                            last_frames = grabber.frames
                        self.platform.heartbeat(True, {}, idle=True)
                    self.stats.clear()
                    self.max_face = 0
                    last_heartbeat = now
                    self.platform.flush()
                sleep = period if grabber is not None else 5.0
                self.stop_event.wait(max(0.0, sleep - (time.monotonic() - loop_start)))
        finally:
            if grabber is not None:
                grabber.stop.set()
            self.platform.flush()

    def process(self, engine, frame):
        args = self.args
        self.stats['processed'] += 1
        faces = engine.detect(frame, max_width=args.det_width)
        self.stats['faces'] += len(faces)
        if len(faces):
            self.max_face = max(self.max_face, int(faces[:, 2].max()))
        for face in faces:
            if face[2] < args.min_face:
                self.stats['small_faces'] += 1
                continue
            feature, crop = engine.embed(frame, face)
            if blur_score(crop) < args.min_sharpness:
                self.stats['blurry'] += 1
                continue
            found, review_threshold = self.shared.match(feature, args.margin)
            if found is None:
                self.stats['ambiguous'] += 1
                continue
            code, score, _ = found
            if score < review_threshold:
                self.stats['unknown'] += 1
                continue
            second = None
            if self.shared.verifier is not None:
                second = self.shared.verify(code, self.shared.verifier.embed(crop))
                if second is not None and second < VERIFIER_REJECT:
                    self.stats['vetoed'] += 1  # the stronger model says: not this person
                    continue
            live = None
            if self.shared.liveness is not None and face[2] >= LIVENESS_MIN_FACE:
                live = self.shared.liveness.real_prob(frame, face)
                if live < LIVENESS_SUSPECT:
                    self.stats['spoof_suspect'] += 1
            confirmed = self.confirmer.observe(code, score, time.monotonic(), second, live)
            if confirmed is not None:
                self.stats['matches'] += 1
                self.platform.send_match(code, *confirmed, photo=pass_photo(frame, face))
                self.maybe_learn(code, score, second, frame, face, crop, confirmed[2])
        if args.show:
            preview = frame.copy()
            for face in faces:
                x, y, w, h = face[:4].astype(int)
                cv2.rectangle(preview, (x, y), (x + w, y + h), (0, 255, 0) if w >= args.min_face else (0, 0, 255), 2)
            cv2.imshow(f'{self.camera_key} (q = quit)', preview)
            if cv2.waitKey(1) & 0xFF == ord('q'):
                self.stop_event.set()
        return faces

    def maybe_learn(self, code, score, second, frame, face, aligned, live=None):
        """Add a new reference photo only when we are sure who it is AND the view adds information."""
        if live is not None and live < LIVENESS_SUSPECT:
            return False  # never learn from a possible photo/screen
        today = datetime.now().date().isoformat()
        sure = score >= LEARN_MIN_SCORE and (self.shared.verifier is None or (second is not None and second >= LEARN_MIN_SECOND))
        novel = score < LEARN_MAX_SIMILARITY  # near-duplicates of existing references teach nothing
        if not (self.shared.auto_learn and sure and novel) or self.shared.learned.get(code) == today:
            return False
        if face[2] < LEARN_MIN_FACE or blur_score(aligned) < LEARN_MIN_SHARPNESS:
            return False
        x, y, w, h = face[:4]
        m = 0.6
        x0, y0 = int(max(0, x - w * m)), int(max(0, y - h * m))
        x1, y1 = int(min(frame.shape[1], x + w * (1 + m))), int(min(frame.shape[0], y + h * (1 + m)))
        ok, jpg = cv2.imencode('.jpg', frame[y0:y1, x0:x1], [cv2.IMWRITE_JPEG_QUALITY, 90])
        self.shared.learned[code] = today  # at most one attempt per person per day, even if the upload fails
        if ok and self.platform.auto_photo(code, jpg.tobytes()):
            LOG.info('[%s] learned a new reference view of %s (score %.2f)', self.camera_key, code, score)
            return True
        return False

    def heartbeat_stats(self, elapsed, frames):
        with self.shared.lock:
            gallery = self.shared.gallery.students
        out = {'frames': frames, 'faces': self.stats['faces'], 'matches': self.stats['matches'],
               'small_faces': self.stats['small_faces'], 'gallery': gallery,
               'fps': round(self.stats['processed'] / max(elapsed, 1e-6), 2), 'max_face': self.max_face,
               'garbled': int(self.garbled)}
        if self.frame_shape:
            out['width'], out['height'] = int(self.frame_shape[0]), int(self.frame_shape[1])
        return out

    def warn_small_faces(self):
        if self.stats['faces'] > 20 and self.stats['small_faces'] > self.stats['faces'] * 0.5:
            LOG.warning('[%s] most faces are too small (<%d px): use the main 1080p stream, not the sub stream, '
                        'or move/zoom the camera closer to the passage.', self.camera_key, self.args.min_face)


def pass_photo(frame, face, max_height=480):
    """JPEG crop of the recognised person (head and upper body) kept with the pass; never the whole frame."""
    x, y, w, h = face[:4]
    x0, x1 = int(max(0, x - w * 1.1)), int(min(frame.shape[1], x + w * 2.1))
    y0, y1 = int(max(0, y - h * 0.8)), int(min(frame.shape[0], y + h * 2.9))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    crop = frame[y0:y1, x0:x1]
    scale = min(1.0, max_height / crop.shape[0])
    if scale < 1:
        crop = cv2.resize(crop, (max(1, int(crop.shape[1] * scale)), max_height), interpolation=cv2.INTER_AREA)
    ok, jpg = cv2.imencode('.jpg', crop, [cv2.IMWRITE_JPEG_QUALITY, 82])
    return jpg.tobytes() if ok else None


def scan_recorder(control, job):
    """«Каналы» in the panel: the recorder is in this school's LAN, so the worker reads its channels for the platform."""
    import nvr  # stdlib-only helper shipped with the platform
    payload = {'nvr_id': job.get('nvr_id')}
    try:
        payload.update(nvr.scan(job['host'], job['http_port'], job['username'], job['password']))
    except nvr.NvrError as exc:
        payload['error'] = str(exc)
    except (KeyError, TypeError, ValueError):
        payload['error'] = 'Некорректные данные регистратора'
    LOG.info('NVR %s scanned: %s', job.get('host'), payload.get('error') or f"{len(payload.get('channels', []))} channel(s)")
    control.nvr_scan_result(payload)


def send_snapshot(platform, camera_key, frame, faces, min_face, extra=None):
    """Downscaled frame with face boxes (green = big enough for recognition, red = too small), memory-only on the server."""
    preview = frame.copy()
    for face in faces:
        x, y, w, h = face[:4].astype(int)
        cv2.rectangle(preview, (x, y), (x + w, y + h), (0, 200, 0) if w >= min_face else (0, 0, 255), 3)
        cv2.putText(preview, f'{w}px', (x, max(20, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    scale = min(1.0, 1280 / preview.shape[1])
    if scale < 1:
        preview = cv2.resize(preview, (int(preview.shape[1] * scale), int(preview.shape[0] * scale)), interpolation=cv2.INTER_AREA)
    ok, jpg = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY, 80])
    garbled = frame_garbled(frame)
    info = {'width': int(frame.shape[1]), 'height': int(frame.shape[0]), 'faces': int(len(faces)),
            'max_face': int(faces[:, 2].max()) if len(faces) else 0, 'garbled': garbled,
            'error': 'Видео искажено (зелёные кадры): вероятно, включено шифрование потока на регистраторе' if garbled else ''}
    info.update(extra or {})
    platform.snapshot(camera_key, jpg.tobytes() if ok else None, info)


def probe_camera(platform, camera_key, source, paths, args, seconds=15.0):
    """One-off check of a camera that is outside its schedule window: connect, read for a few seconds, report."""
    engine = FaceEngine(paths, det_score=args.det_score)
    started = time.monotonic()
    cap = open_capture(int(source) if str(source).isdigit() else source)
    if not cap.isOpened():
        platform.snapshot(camera_key, None, {'error': getattr(cap, 'error', '') or 'Не удалось открыть видеопоток (адрес, логин/пароль или сеть)',
                                             'seconds': round(time.monotonic() - started, 1)})
        return
    best, best_faces, frames = None, np.zeros((0, 15), dtype=np.float32), 0
    try:
        while time.monotonic() - started < seconds:
            ok, frame = cap.read()
            if not ok:
                continue
            frames += 1
            if frames % 5 != 1:
                continue
            faces = engine.detect(frame, max_width=args.det_width)
            if best is None or len(faces) > len(best_faces):
                best, best_faces = frame, faces
    finally:
        cap.release()
    elapsed = round(time.monotonic() - started, 1)
    if best is None:
        platform.snapshot(camera_key, None, {'error': 'Поток открылся, но ни один кадр не декодировался '
                                                      '(шифрование потока или неподдерживаемый кодек)', 'frames': 0, 'seconds': elapsed})
        return
    send_snapshot(platform, camera_key, best, best_faces, args.min_face, {'frames': frames, 'seconds': elapsed})


CAMERA_REFRESH = 30.0  # seconds between re-reading the camera list from the panel


def load_cameras(args):
    """Camera list from --config JSON (all cameras of a school) or the single --camera-key/--source pair.
    With --config the "cameras" map is optional: sources are also taken from the panel (Камеры и AI)."""
    if args.config:
        try:
            config = json.loads(Path(args.config).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise SystemExit(f'Cannot read config {args.config}: {exc}')
        cameras = config.get('cameras') or {}
        if not isinstance(cameras, dict):
            raise SystemExit('Config "cameras" must be {"camera_key": "rtsp://..."}')
        cameras = {k: v for k, v in cameras.items() if 'USER:PASSWORD@' not in str(v)}  # unfilled template lines
        if config.get('api'):
            args.api = config['api']
        token = os.environ.get('ATTENDANCE_INGEST_TOKEN') or config.get('token')
        return {str(k): str(v) for k, v in cameras.items()}, token
    source = args.source or os.environ.get('ATTENDANCE_RTSP_URL')
    if not source and not args.check_photos:
        raise SystemExit('Use --config cameras.json, or --camera-key with ATTENDANCE_RTSP_URL / --source (0 = webcam)')
    return ({args.camera_key: source} if args.camera_key else {}), os.environ.get('ATTENDANCE_INGEST_TOKEN')


def pins_path(args):
    return (Path(args.config).resolve().parent if args.config else ROOT / 'data') / 'camera_pins.json'


def run(args):
    cameras, token = load_cameras(args)
    if not token:
        raise SystemExit('Set ATTENDANCE_INGEST_TOKEN (school device token from the admin panel) or "token" in the config')
    paths = ensure_models(Path(args.models_dir), download=args.download_models)
    engine = FaceEngine(paths, det_score=args.det_score)
    control = Platform(args.api, token, 'control')
    shared = SharedGallery()
    shared.verifier = load_verifier(Path(args.models_dir), args.verifier, args.download_verifier, args.no_verifier)
    shared.pins = CameraPins(pins_path(args), enabled=not args.no_pin)
    shared.liveness = load_liveness(Path(args.models_dir), args.download_models, args.no_liveness)
    shared.auto_learn_disabled = args.no_auto_learn
    while True:  # the platform may still be starting (e.g. both launched at Windows logon)
        try:
            sync_gallery(engine, control, shared, args.enroll_min_face)
            break
        except requests.RequestException as exc:
            if args.check_photos:
                raise
            LOG.warning('Platform not reachable yet (%s); retrying in 10 s', type(exc).__name__)
            time.sleep(10)
    if args.check_photos:
        LOG.info('Photo check finished; see statuses in the admin panel')
        return
    if not shared.gallery.codes:
        LOG.warning('No usable reference photos yet: upload clear frontal photos (2-5 per person)')
    schedule = Schedule(always_on=args.always_on)
    try:
        schedule.update(control.schedule())
    except requests.RequestException as exc:
        LOG.warning('Schedule unavailable (%s); cameras stay on until it loads', type(exc).__name__)
    unknown = [k for k in cameras if schedule.loaded and k not in schedule.windows]
    for key in unknown:
        LOG.warning('[%s] camera_key is not registered for this school in the panel; its events will be rejected', key)
    stop_event = threading.Event()
    file_cameras = cameras          # --config / --source entries win over the panel (explicit local override)
    use_panel = bool(args.config)   # config mode: camera sources are also managed in the panel, live
    workers: dict[str, tuple] = {}  # camera_key -> (CameraWorker, source)
    probes: dict[str, threading.Thread] = {}
    sources = dict(file_cameras)

    def desired():
        merged = {}
        if use_panel:
            try:
                merged.update({str(k): str(v) for k, v in control.cameras().items()})
            except requests.RequestException as exc:
                LOG.warning('Camera list unavailable (%s); keeping the current cameras', type(exc).__name__)
                return None
        merged.update(file_cameras)
        return merged

    def reconcile(target):
        for key in list(workers):
            worker, src = workers[key]
            if target.get(key) != src:
                LOG.info('[%s] camera %s in the panel -> thread stopped', key, 'changed' if key in target else 'removed/disabled')
                worker.stop_event.set()
                del workers[key]
        for key, src in target.items():
            if key not in workers:
                worker = CameraWorker(key, src, paths, token, shared, schedule, args, threading.Event())
                worker.start()
                workers[key] = (worker, src)
                LOG.info('[%s] camera added: %s', key, redact(src) if not str(src).isdigit() else 'webcam')

    nvr_scans = {}

    def serve_requests():
        """«Проверить» pressed in the panel: snapshot from a running camera, or a short one-off probe."""
        pending = control.requests_pending()
        for job in pending.get('nvr_scan', []):
            nid = job.get('nvr_id')
            if nid not in nvr_scans or not nvr_scans[nid].is_alive():
                nvr_scans[nid] = threading.Thread(target=scan_recorder, args=(control, job), daemon=True, name=f'nvr-scan-{nid}')
                nvr_scans[nid].start()
        for key, size in pending['live'].items():
            entry = workers.get(key)
            if entry is not None:
                entry[0].request_live(size)
        for key in pending['snapshot']:
            entry, src = workers.get(key), sources.get(key)
            if src is None:
                control.snapshot(key, None, {'error': 'У камеры не задан источник видео (канал регистратора или RTSP-адрес)'})
            elif entry and entry[0].grabber is not None:
                grabber = entry[0].grabber
                frame, t = grabber.latest()
                if grabber.error and (frame is None or time.monotonic() - t > 10):
                    control.snapshot(key, None, {'error': grabber.error})
                else:
                    entry[0].snapshot_requested.set()  # sent with the next processed frame
            elif key not in probes or not probes[key].is_alive():
                if shared.pins and not shared.pins.verify(key, src):
                    control.snapshot(key, None, {'error': 'Камера не прошла проверку подлинности (MAC); пароль не отправлен'})
                    continue
                probes[key] = threading.Thread(target=probe_camera, daemon=True, name=f'probe-{key}',
                                               args=(Platform(args.api, token, key), key, src, paths, args))
                probes[key].start()

    target = desired()
    sources = target if target is not None else dict(file_cameras)
    reconcile(sources)
    LOG.info('Watching %d camera(s): %s%s', len(workers), ', '.join(workers) or '—',
             ' (always on)' if args.always_on else ' (only around the working day)')
    last_sync = last_sched = last_cams = time.monotonic()
    try:
        while not stop_event.is_set():
            if not use_panel and workers and all(w.finished for w, _ in workers.values()):
                break
            stop_event.wait(5)
            now = time.monotonic()
            try:
                serve_requests()
            except requests.RequestException:
                pass
            if now - last_sched >= args.schedule_every:
                try:
                    schedule.update(control.schedule())
                except requests.RequestException as exc:
                    LOG.warning('Schedule refresh failed: %s', type(exc).__name__)
                last_sched = now
            if now - last_cams >= CAMERA_REFRESH:  # cameras added/changed in the panel start within ~30 s
                target = desired()
                if target is not None:
                    sources = target
                    reconcile(sources)
                last_cams = now
            if now - last_sync >= args.sync_every:
                try:
                    sync_gallery(engine, control, shared, args.enroll_min_face)
                except requests.RequestException as exc:
                    LOG.warning('Gallery sync failed: %s', type(exc).__name__)
                last_sync = now
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        for w, _ in workers.values():
            w.stop_event.set()
        for w, _ in workers.values():
            w.join(10)
        if args.show:
            cv2.destroyAllWindows()


def main(argv=None):
    parser = argparse.ArgumentParser(description='AI face recognition worker for gate IP cameras')
    parser.add_argument('--config', help='JSON: {"api": "...", "cameras": {"camera_key": "rtsp://..."}} - all cameras in one process')
    parser.add_argument('--camera-key', help='single camera mode: camera_key registered in the admin panel')
    parser.add_argument('--api', default='http://127.0.0.1:8080')
    parser.add_argument('--source', help='single camera mode: RTSP URL, webcam index (0) or video file; default $ATTENDANCE_RTSP_URL')
    parser.add_argument('--always-on', action='store_true', help='Ignore the schedule and watch cameras 24/7')
    parser.add_argument('--models-dir', default=str(ROOT / 'models'))
    parser.add_argument('--download-models', action='store_true', help='Download & verify models')
    parser.add_argument('--check-photos', action='store_true', help='Only validate enrolled photos and report their quality')
    parser.add_argument('--fps', type=float, default=2.0, help='Frames analysed per second per camera (CPU budget)')
    parser.add_argument('--det-width', type=int, default=1280, help='Max width for face detection (higher finds smaller faces)')
    parser.add_argument('--det-score', type=float, default=0.75)
    parser.add_argument('--min-face', type=int, default=40, help='Ignore faces narrower than this (pixels, full frame)')
    parser.add_argument('--enroll-min-face', type=int, default=60)
    parser.add_argument('--min-sharpness', type=float, default=15.0, help='Laplacian variance; lower = accept blurrier faces')
    parser.add_argument('--margin', type=float, default=0.04, help='Required score gap between best and 2nd-best person')
    parser.add_argument('--min-hits', type=int, default=3)
    parser.add_argument('--window', type=float, default=20.0)
    parser.add_argument('--cooldown', type=float, default=60.0,
                        help='Seconds before the same person is reported again (the platform merges repeats at one camera)')
    parser.add_argument('--sync-every', type=float, default=300.0, help='Seconds between photo/gallery refreshes')
    parser.add_argument('--schedule-every', type=float, default=120.0, help='Seconds between schedule refreshes')
    parser.add_argument('--show', action='store_true', help='Debug preview window (local use only)')
    parser.add_argument('--verifier', help='Path to a second-opinion 512-d ONNX face model (default: models/w600k_r50.onnx)')
    parser.add_argument('--download-verifier', action='store_true', help='Download ArcFace R50 (InsightFace, non-commercial licence)')
    parser.add_argument('--no-verifier', action='store_true', help='Disable the second-opinion model')
    parser.add_argument('--no-auto-learn', action='store_true', help='Do not add camera-learned reference photos')
    parser.add_argument('--no-liveness', action='store_true', help='Disable photo/screen (anti-spoofing) check')
    parser.add_argument('--no-pin', action='store_true', help='Do not verify camera identity (MAC) before sending credentials')
    parser.add_argument('--reset-pin', metavar='CAMERA_KEY', help='Forget the remembered identity of a replaced camera')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.reset_pin:
        removed = CameraPins(pins_path(args)).reset(args.reset_pin)
        LOG.info('Pin for %s %s', args.reset_pin, 'removed' if removed else 'was not set')
        return
    if (args.download_models or args.download_verifier) and not (args.camera_key or args.config):
        if args.download_models:
            ensure_models(Path(args.models_dir), download=True)
            load_liveness(Path(args.models_dir), download=True)
        if args.download_verifier:
            load_verifier(Path(args.models_dir), args.verifier, download=True)
        LOG.info('Models ready in %s', args.models_dir)
        return
    if not (args.camera_key or args.config or args.check_photos):
        parser.error('--config or --camera-key is required')
    if not 0.1 <= args.fps <= 15 or args.min_hits < 1 or args.window <= 0:
        parser.error('fps 0.1-15, min-hits >= 1, window > 0')
    run(args)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    main()
