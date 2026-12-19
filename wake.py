"""wake.py - Matcher fonético y VAD ligero para palabra clave 'Bellion'/'Belion'."""
import array
import collections
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import wave

RATE = 16000
CHUNK_MS = 20
BYTES_PER_MS = RATE * 2 // 1000
CHUNK_BYTES = BYTES_PER_MS * CHUNK_MS
STEREO_CHANNELS = 2
STEREO_CHUNK_BYTES = CHUNK_BYTES * STEREO_CHANNELS
STARTUP_DISCARD_MS = 500


def _env_float(name, default, minimum=1.0):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(default)
    return value if value >= minimum else float(default)


HPF_HZ = _env_float("DESKTOP_LITE_HPF_HZ", 150.0)
DC_BLOCK_HZ = _env_float("DESKTOP_LITE_DC_HZ", 20.0)
SEGMENT_FILTER = os.environ.get(
    "DESKTOP_LITE_SEG_FILTER",
    "highpass=f=150,lowpass=f=7000,afftdn=nf=-25",
)
SEGMENT_FFMPEG = os.environ.get(
    "DESKTOP_LITE_SEG_FFMPEG", "1"
).strip().lower() not in ("0", "false", "no", "off")
SEGMENT_TARGET_RMS = 3932.0  # ~0.12 de escala completa int16
WAKE_WORDS = (
    "bellion", "belion", "velion", "vellion",
    "bellon", "belon", "beyon", "belyon",
)
_ACCENTS = str.maketrans(
    "áéíóúüñÁÉÍÓÚÜÑàèìòùÀÈÌÒÙâêîôûÂÊÎÔÛ",
    "aeiouunAEIOUUNaeiouAEIOUaeiouAEIOU",
)
_PREFIX = r"(?:(?:hey|oye|hola)\b[\s,.;:¡!¿?…\"'\-–—]*)?"
_WAKE_RE = re.compile(
    r"^\s*[¿¡!.,;:…\"'\-–—]*\s*" + _PREFIX +
    r"(?P<wake>" + "|".join(WAKE_WORDS) + r")\b(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_REJECT_PHRASES = (
    "la rebelion", "un millon", "avion", "balcon",
    "perdon", "leon", "camion", "belen",
)


def normalize_text(text):
    return str(text or "").translate(_ACCENTS).lower()


def _strip_connectors(rest):
    s = str(rest or "").strip()
    s = re.sub(r'^[\s,.;:¡!¿?…"\'\-–—]+', '', s)
    for _ in range(3):
        m = re.match(r'^(?:por\s+favor|porfa)\b[\s,.;:¡!¿?…"\'\-–—]*', s, re.IGNORECASE)
        if not m:
            break
        s = s[m.end():].strip()
    s = re.sub(r'^[\s,.;:¡!¿?…"\'\-–—]+', '', s)
    s = re.sub(r"[,;:]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.strip(' .…"\'')
    return s


def match_wake(text, words=None):
    orig = str(text or "").strip()
    if not orig:
        return None
    norm = normalize_text(orig)
    stripped = norm.strip(" \t\r\n¿¡!.,;:…\"'-–—")
    for bad in _REJECT_PHRASES:
        if stripped == bad or stripped.startswith(bad + " "):
            return None
    if words:
        wake_words = tuple(
            normalize_text(w).strip() for w in words
            if normalize_text(w).strip()
        )
        if not wake_words:
            wake_words = WAKE_WORDS
        pattern = re.compile(
            r"^\s*[¿¡!.,;:…\"'\-–—]*\s*" + _PREFIX +
            r"(?P<wake>" + "|".join(re.escape(w) for w in wake_words) +
            r")\b(?P<rest>.*)$",
            re.IGNORECASE | re.DOTALL,
        )
    else:
        pattern = _WAKE_RE
    m = pattern.match(norm)
    if not m:
        return None
    rest_idx = m.start("rest")
    rest_orig = orig[rest_idx:] if rest_idx < len(orig) else ""
    return {
        "wake": m.group("wake"),
        "command": _strip_connectors(rest_orig),
        "raw": orig,
    }


def pcm_rms(block):
    if len(block) < 2:
        return 0.0
    a = array.array("h")
    a.frombytes(block[: len(block) - (len(block) % 2)])
    if sys.byteorder != "little":
        a.byteswap()
    if not a:
        return 0.0
    return math.sqrt(sum(map(lambda v: v * v, a)) / len(a))


def write_pcm_wav(path, pcm, rate=RATE):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(pcm))


class DmicStreamFilter:
    """Estéreo s16le -> mono, DC blocker y HPF Butterworth 2º orden (150 Hz)."""

    def __init__(self, hpf_hz=None, dc_hz=None, rate=RATE):
        self.rate = int(rate)
        self.hpf_hz = float(HPF_HZ if hpf_hz is None else hpf_hz)
        self.dc_hz = float(DC_BLOCK_HZ if dc_hz is None else dc_hz)
        self._dc_r = math.exp(-2.0 * math.pi * self.dc_hz / self.rate)
        q = 0.7071067811865476
        w0 = 2.0 * math.pi * self.hpf_hz / self.rate
        alpha = math.sin(w0) / (2.0 * q)
        c = math.cos(w0)
        b0 = (1.0 + c) * 0.5
        b1 = -(1.0 + c)
        b2 = (1.0 + c) * 0.5
        a0 = 1.0 + alpha
        a1 = -2.0 * c
        a2 = 1.0 - alpha
        self._b0 = b0 / a0
        self._b1 = b1 / a0
        self._b2 = b2 / a0
        self._a1 = a1 / a0
        self._a2 = a2 / a0
        self._pending = b""
        self._initialized = False
        self._dc_x = 0.0
        self._dc_y = 0.0
        self._x1 = 0.0
        self._x2 = 0.0
        self._y1 = 0.0
        self._y2 = 0.0

    def process(self, data):
        if not data:
            return b""
        raw = self._pending + bytes(data)
        usable = len(raw) - (len(raw) % 4)
        self._pending = raw[usable:]
        if usable == 0:
            return b""
        arr = array.array("h")
        arr.frombytes(raw[:usable])
        if sys.byteorder != "little":
            arr.byteswap()
        mono = [(arr[i] + arr[i + 1]) * 0.5 for i in range(0, len(arr), 2)]
        if not mono:
            return b""
        if not self._initialized:
            mean = sum(mono) / len(mono)
            self._dc_x = mean
            self._dc_y = 0.0
            self._x1 = 0.0
            self._x2 = 0.0
            self._y1 = 0.0
            self._y2 = 0.0
            self._initialized = True
        r = self._dc_r
        dc_x = self._dc_x
        dc_y = self._dc_y
        x1 = self._x1
        x2 = self._x2
        y1 = self._y1
        y2 = self._y2
        b0 = self._b0
        b1 = self._b1
        b2 = self._b2
        a1 = self._a1
        a2 = self._a2
        out = array.array("h")
        append = out.append
        for x in mono:
            dy = x - dc_x + r * dc_y
            dc_x = x
            dc_y = dy
            yv = b0 * dy + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2 = x1
            x1 = dy
            y2 = y1
            y1 = yv
            iv = int(round(yv))
            if iv > 32767:
                iv = 32767
            elif iv < -32768:
                iv = -32768
            append(iv)
        self._dc_x = dc_x
        self._dc_y = dc_y
        self._x1 = x1
        self._x2 = x2
        self._y1 = y1
        self._y2 = y2
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


def prepare_segment_wav(src_wav, dst_wav, filter_expr=None,
                        use_ffmpeg=None, target_rms=None):
    """Limpieza opcional con ffmpeg + normalización por RMS de voz."""
    src = os.fspath(src_wav)
    dst = os.fspath(dst_wav)
    parent = os.path.dirname(dst)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if filter_expr is None:
        filter_expr = SEGMENT_FILTER
    if use_ffmpeg is None:
        use_ffmpeg = SEGMENT_FFMPEG
    if target_rms is None:
        target_rms = SEGMENT_TARGET_RMS
    tmp_ff = dst + ".ff.wav"
    filter_ms = 0
    used_ffmpeg = False
    prepared = src
    ffmpeg_bin = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    if use_ffmpeg and filter_expr and os.path.exists(ffmpeg_bin):
        t0 = time.perf_counter()
        try:
            subprocess.run(
                [
                    ffmpeg_bin, "-nostdin", "-y", "-loglevel", "error",
                    "-i", src, "-af", str(filter_expr),
                    "-ar", str(RATE), "-ac", "1", "-c:a", "pcm_s16le", tmp_ff,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=8.0,
                check=True,
            )
            filter_ms = int(round((time.perf_counter() - t0) * 1000))
            prepared = tmp_ff
            used_ffmpeg = True
        except Exception:
            filter_ms = int(round((time.perf_counter() - t0) * 1000))
            try:
                os.unlink(tmp_ff)
            except Exception:
                pass
            prepared = src
    try:
        with wave.open(prepared, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError("segmento debe ser mono s16le")
            rate = w.getframerate()
            raw_pcm = w.readframes(w.getnframes())
        samples = array.array("h")
        samples.frombytes(raw_pcm[: len(raw_pcm) - (len(raw_pcm) % 2)])
        if sys.byteorder != "little":
            samples.byteswap()
        frame_len = max(1, int(round(rate * 0.02)))
        frame_rms = []
        for i in range(0, len(samples), frame_len):
            frame = samples[i:i + frame_len]
            if not frame:
                continue
            frame_rms.append(
                math.sqrt(sum(v * v for v in frame) / len(frame))
            )
        if frame_rms:
            ordered = sorted(frame_rms)
            p20 = ordered[int(0.2 * (len(ordered) - 1))]
            active_threshold = max(p20 * 2.0, 30.0)
            active = [r for r in frame_rms if r >= active_threshold]
            if not active:
                active = [ordered[int(0.8 * (len(ordered) - 1))]]
            voice_rms = math.sqrt(
                sum(r * r for r in active) / len(active)
            )
        else:
            voice_rms = 0.0
        gain = 1.0
        if voice_rms > 1e-6:
            gain = max(0.25, min(12.0, float(target_rms) / voice_rms))
        knee = 0.80 * 32767.0
        span = 32767.0 - knee
        out = array.array("h")
        append = out.append
        for x in samples:
            y = x * gain
            ay = abs(y)
            if ay > knee:
                y = math.copysign(knee + span * math.tanh((ay - knee) / span), y)
            iv = int(round(y))
            if iv > 32767:
                iv = 32767
            elif iv < -32768:
                iv = -32768
            append(iv)
        if sys.byteorder != "little":
            out.byteswap()
        with wave.open(dst, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(out.tobytes())
        return {
            "ok": True,
            "path": dst,
            "filter_ms": filter_ms,
            "used_ffmpeg": used_ffmpeg,
            "gain": round(gain, 3),
            "voice_rms": round(voice_rms, 1),
        }
    finally:
        if used_ffmpeg:
            try:
                os.unlink(tmp_ff)
            except Exception:
                pass


class VadSegmenter:
    def __init__(self, mode="wake"):
        self.min_threshold = 180.0
        self.factor = 2.5
        self.margin = 80.0
        self.preroll = collections.deque(maxlen=max(1, 400 // CHUNK_MS))
        self.mode = mode
        self.floor = 0.0
        self._has_floor = False
        self.buf = bytearray()
        self.in_voice = False
        self.voice_ms = 0
        self.silence_ms = 0
        self.segment = bytearray()
        self.no_voice_ms = 0
        self._command_timed_out = False
        self.seg_floor = 0.0
        self.seg_peak = 0.0
        self.set_mode(mode)

    def set_mode(self, mode):
        if mode not in ("wake", "command", "paused", "conversation", "manual"):
            mode = "wake"
        self.mode = mode
        if mode == "conversation":
            self.min_voice_ms = 200
            self.silence_limit_ms = 1000
            self.max_ms = 15000
            self.timeout_ms = 0
        elif mode == "manual":
            self.min_voice_ms = 200
            self.silence_limit_ms = 1200
            self.max_ms = 15000
            self.timeout_ms = 6000
        elif mode == "wake":
            self.min_voice_ms = 350
            self.silence_limit_ms = 500
            self.max_ms = 8000
            self.timeout_ms = 0
        elif mode == "command":
            self.min_voice_ms = 350
            self.silence_limit_ms = 1300
            self.max_ms = 15000
            self.timeout_ms = 6000
        else:
            self.min_voice_ms = 350
            self.silence_limit_ms = 500
            self.max_ms = 8000
            self.timeout_ms = 0
        self.buf = bytearray()
        self.in_voice = False
        self.voice_ms = 0
        self.silence_ms = 0
        self.segment = bytearray()
        self.preroll.clear()
        self.no_voice_ms = 0
        self._command_timed_out = False
        self.seg_floor = 0.0
        self.seg_peak = 0.0

    def _threshold(self):
        return max(self.min_threshold, self.floor * self.factor + self.margin)

    def _reset_candidate(self):
        self.in_voice = False
        self.voice_ms = 0
        self.silence_ms = 0
        self.segment = bytearray()

    def feed(self, pcm):
        events = []
        self.buf.extend(pcm)
        while len(self.buf) >= CHUNK_BYTES:
            chunk = bytes(self.buf[:CHUNK_BYTES])
            del self.buf[:CHUNK_BYTES]
            ev = self._chunk(chunk)
            if ev:
                events.extend(ev)
        return events

    def _chunk(self, chunk):
        energy = pcm_rms(chunk)
        if self.mode == "paused":
            return []
        if not self._has_floor:
            self.floor = energy
            self._has_floor = True
            return []
        threshold = self._threshold()
        if not self.in_voice:
            self.preroll.append(chunk)
            if self.mode in ("command", "manual"):
                self.no_voice_ms += CHUNK_MS
            if energy >= threshold:
                self.in_voice = True
                self.voice_ms = CHUNK_MS
                self.silence_ms = 0
                self.seg_floor = self.floor
                self.seg_peak = energy
                self.segment = bytearray(b"".join(self.preroll))
                self.no_voice_ms = 0
            else:
                self.floor = self.floor * 0.95 + energy * 0.05
                if (self.timeout_ms > 0 and not self._command_timed_out
                        and self.no_voice_ms >= self.timeout_ms):
                    self._command_timed_out = True
                    return [("command_timeout",)]
            return []

        self.segment.extend(chunk)
        if energy >= threshold:
            self.voice_ms += CHUNK_MS
            self.silence_ms = 0
            if energy > self.seg_peak:
                self.seg_peak = energy
        else:
            self.silence_ms += CHUNK_MS
        if self.voice_ms < self.min_voice_ms and self.silence_ms >= 160:
            self.floor = self.floor * 0.9 + energy * 0.1
            self._reset_candidate()
            return []
        dur_ms = len(self.segment) // BYTES_PER_MS
        if self.silence_ms >= self.silence_limit_ms or dur_ms >= self.max_ms:
            mode = self.mode
            pcm = bytes(self.segment)
            voice_ms = self.voice_ms
            rms_floor = self.seg_floor
            rms_peak = self.seg_peak
            self.floor = self.floor * 0.9 + energy * 0.1
            self._reset_candidate()
            if voice_ms >= self.min_voice_ms:
                return [("segment", pcm, dur_ms, mode, rms_floor, rms_peak)]
        return []


class WakeEngine:
    def __init__(self, on_segment, on_timeout):
        self.on_segment = on_segment
        self.on_timeout = on_timeout
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._proc = None
        self._running = False
        self.mode = "wake"
        self.seg = VadSegmenter("wake")
        self._wav_path = None
        self._wav_data = None
        self._wav_pos = 0

    def is_running(self):
        with self._lock:
            return bool(self._running and self._thread and self._thread.is_alive())

    def set_mode(self, mode):
        with self._lock:
            self.mode = mode
            self.seg.set_mode(mode)

    def start(self, wav_path=None):
        with self._lock:
            if self._running and self._thread and self._thread.is_alive():
                if wav_path != self._wav_path:
                    self._wav_path = wav_path
                    self._wav_data = None
                    self._wav_pos = 0
                return
            mode = self.mode if self.mode != "paused" else "wake"
            self.seg = VadSegmenter(mode)
            self._stop.clear()
            if wav_path != self._wav_path:
                self._wav_path = wav_path
                self._wav_data = None
                self._wav_pos = 0
            self._running = True
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self):
        with self._lock:
            self._running = False
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._proc = None
        self._thread = None

    def _run(self):
        try:
            if self._wav_path:
                self._run_wav(self._wav_path)
            else:
                self._run_pwcat()
        except Exception:
            pass

    def _run_pwcat(self):
        proc = subprocess.Popen(
            ["pw-cat", "--raw", "--record", "--rate", str(RATE),
             "--channels", str(STEREO_CHANNELS), "--format", "s16", "-"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._proc = proc
        filt = DmicStreamFilter()
        pending = bytearray()
        discard_chunks = STARTUP_DISCARD_MS // CHUNK_MS
        skipped = 0
        try:
            while not self._stop.is_set():
                data = proc.stdout.read(STEREO_CHUNK_BYTES)
                if not data:
                    break
                pending.extend(data)
                while len(pending) >= STEREO_CHUNK_BYTES and not self._stop.is_set():
                    chunk = bytes(pending[:STEREO_CHUNK_BYTES])
                    del pending[:STEREO_CHUNK_BYTES]
                    mono = filt.process(chunk)
                    if skipped < discard_chunks:
                        skipped += 1
                        continue
                    if mono:
                        self._feed(mono)
        finally:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            if self._proc is proc:
                self._proc = None

    def _run_wav(self, path):
        if self._wav_data is None:
            with wave.open(path, "rb") as w:
                if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != RATE:
                    raise ValueError("WAV de prueba debe ser 16 kHz mono s16le")
                self._wav_data = w.readframes(w.getnframes())
        zeros = b"\x00\x00" * (CHUNK_BYTES // 2)
        while not self._stop.is_set():
            if self._wav_pos < len(self._wav_data):
                chunk = self._wav_data[self._wav_pos:self._wav_pos + CHUNK_BYTES]
                self._wav_pos += len(chunk)
                if len(chunk) < CHUNK_BYTES:
                    chunk = chunk + zeros[:CHUNK_BYTES - len(chunk)]
            else:
                chunk = zeros
            self._feed(chunk)
            self._stop.wait(CHUNK_MS / 1000.0)

    def _feed(self, chunk):
        with self._lock:
            seg = self.seg
            mode = self.mode
        events = seg.feed(chunk)
        for ev in events:
            if self._stop.is_set():
                return
            if ev[0] == "segment":
                _, pcm, dur_ms, seg_mode, rms_floor, rms_peak = ev
                try:
                    self.on_segment(pcm, dur_ms, seg_mode, rms_floor, rms_peak)
                except Exception:
                    pass
            elif ev[0] == "command_timeout":
                try:
                    self.on_timeout()
                except Exception:
                    pass
