#!/usr/bin/python3
"""hud.py - HUD flotante on-demand para desktop-lite (ACP persistente, GTK3/layer-shell)."""
import argparse
import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path

import wake

UID = os.getuid()
SOCK_PATH = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{UID}"), "desktop-lite-hud.sock"
)
TRIGGER = Path("/tmp/mcp_trigger_stop")
STOP_FILE = Path("/tmp/mcp_stop")
SHM_DIR = Path("/dev/shm/desktop-lite")
HUD_SHM_DIR = Path("/dev/shm/desktop-lite-hud")
PTT_WAV = HUD_SHM_DIR / "ptt.wav"
WAKE_WAV = HUD_SHM_DIR / "wake.wav"
WAKE_CLEAN_WAV = HUD_SHM_DIR / "wake_clean.wav"
LISTEN_LOG = HUD_SHM_DIR / "listen.log"
BASE_DIR = Path.home() / "dev" / "mcp-desktop"
STT_MODELS_DIR = BASE_DIR / "stt" / "models"
CWD = str(BASE_DIR)
OPENCODE = shutil.which("opencode") or str(Path.home() / ".opencode" / "bin" / "opencode")
WHISPER_CLI = (
    shutil.which("whisper-cli")
    or "/home/linuxbrew/.linuxbrew/bin/whisper-cli"
)
WHISPER_SERVER = (
    shutil.which("whisper-server")
    or "/home/linuxbrew/.linuxbrew/bin/whisper-server"
)
STT_INITIAL_PROMPT = (
    "Firefox, Konsole, KWrite, YouTube, Minecraft, Vegetta777, Bazzite, OpenCode"
)
DEFAULT_STT_MODEL = "small"
DEFAULT_STT_BACKEND = "local"
FALLBACK_STT_MODEL = "base-q5_1"
DEFAULT_OR_STT_MODEL = "openai/whisper-large-v3-turbo"
OPENROUTER_STT_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
try:
    OR_STT_TIMEOUT = max(1.0, float(os.environ.get("DESKTOP_LITE_STT_TIMEOUT", "8")))
except Exception:
    OR_STT_TIMEOUT = 8.0
FOLLOWUP_WINDOW_S = 25.0
ACP_MODEL = "openrouter/deepseek/deepseek-v4.1-flash-1214"
ACP_VARIANT = "low"
GATE_MODEL = "deepseek/deepseek-v4.1-flash-1214"
GATE_REASONING_EFFORT = "low"
GATE_MAX_TOKENS = 120
GATE_PROMPT = (
    "Eres un filtro de intención para un asistente de escritorio por voz. "
    "Clasifica el texto en español. Responde ACT si es una petición, orden o pregunta "
    "dirigida al asistente de escritorio, aunque no diga palabra clave "
    "(p. ej. 'abre Firefox', 'pon pausa', '¿qué dice esa ventana?', 'oye bájale'). "
    "Responde IGNORE si es conversación ajena, comentario de vídeo, charla de fondo "
    "o ruido (p. ej. 'oye mira qué bloque', 'sí claro ya voy', 'oye mira esto', "
    "frases sueltas sin relación). Responde SOLO una línea sin markdown: "
    "IGNORE o ACT: <orden limpia en español>. Ante duda, IGNORE."
)
_OR_KEY_LOADED = False
_OR_KEY_VALUE = None


def resolve_stt_model(value=None):
    raw = value if value is not None else (os.environ.get("DESKTOP_LITE_STT_MODEL") or DEFAULT_STT_MODEL)
    if isinstance(raw, Path):
        return raw
    v = str(raw).strip()
    p = Path(v).expanduser()
    if p.is_file():
        return p
    mapping = {
        "base": "ggml-base-q5_1.bin",
        "base-q5_1": "ggml-base-q5_1.bin",
        "small": "ggml-small-q5_1.bin",
        "small-q5_1": "ggml-small-q5_1.bin",
    }
    return STT_MODELS_DIR / mapping.get(v, "ggml-base-q5_1.bin")


def clean_transcript(raw):
    text = " ".join(str(raw or "").split()).strip()
    if not text:
        return ""
    letters = re.sub(r"[^\wáéíóúüñÁÉÍÓÚÜÑ]", "", text)
    if len(letters) <= 1:
        return ""
    low = text.lower().strip(" \t\r\n.,!¡?¿…\"'")
    if not low or re.fullmatch(r"[.…\s]+", low):
        return ""
    exact_noise = {
        "música", "musica", "[música]", "[musica]", "(música)", "(musica)",
        "subtítulos", "subtitulos", "suscríbete", "suscribete",
    }
    if low in exact_noise:
        return ""
    noise_patterns = (
        "gracias por ver el vídeo", "gracias por ver el video",
        "subtítulos realizados por", "subtitulos realizados por",
        "subtitulado por", "amara.org", "suscríbete al canal",
        "no olvides suscribirte", "www."
    )
    for pat in noise_patterns:
        if pat in low and len(low) <= len(pat) + 24:
            return ""
    return text

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

LS = None
try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell as LS  # noqa: E402
except Exception:
    LS = None


def log(msg):
    try:
        sys.stderr.write(f"[hud] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def get_openrouter_key():
    global _OR_KEY_LOADED, _OR_KEY_VALUE
    if _OR_KEY_LOADED:
        return _OR_KEY_VALUE
    _OR_KEY_LOADED = True
    for name in ("OPENROUTER_API_KEY", "OPENROUTER_KEY"):
        val = (os.environ.get(name) or "").strip()
        if val:
            _OR_KEY_VALUE = val
            return val
    try:
        p = subprocess.run(
            [OPENCODE, "auth", "export"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if p.returncode == 0 and p.stdout.strip():
            data = json.loads(p.stdout)
            entries = data if isinstance(data, list) else data.get("credentials", [data])
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                label = " ".join(
                    str(entry.get(k) or "") for k in ("integrationID", "id", "label", "name")
                ).lower()
                if "openrouter" not in label:
                    continue
                val = entry.get("value")
                if isinstance(val, dict):
                    key = val.get("key") or val.get("apiKey") or val.get("api_key")
                    if isinstance(key, str) and key.strip():
                        _OR_KEY_VALUE = key.strip()
                        return _OR_KEY_VALUE
                if isinstance(val, str) and val.strip():
                    _OR_KEY_VALUE = val.strip()
                    return _OR_KEY_VALUE
    except Exception as exc:
        log(f"gate: no se pudo leer credencial OpenRouter ({type(exc).__name__})")
    return _OR_KEY_VALUE


def _local_gate(text):
    norm = wake.normalize_text(text).strip(" \t\r\n¿¡!.,;:…\"'`")
    if len(re.sub(r"[^a-z0-9áéíóúüñ]", "", wake.normalize_text(text))) <= 1:
        return "IGNORE", ""
    ignorable = (
        "oye mira que bloque", "oye mira esto", "oye mira aquello",
        "sí claro ya voy", "si claro ya voy", "ya voy", "jaja", "jajaja",
        "qué fuerte", "que fuerte", "no manches", "bueno", "vale", "okey",
        "mira nada más", "oye qué onda", "está increíble", "esta increible",
    )
    if any(norm == x or norm.startswith(x + " ") for x in ignorable):
        return "IGNORE", ""
    starts = (
        "abre", "cierra", "busca", "pon", "quita", "sube", "baja", "pausa",
        "reanuda", "reproduce", "detén", "deten", "para", "muestra", "mira",
        "lee", "escribe", "dime", "cuéntame", "cuentame", "haz", "toca",
        "pulsa", "selecciona", "guarda", "envía", "envia", "manda", "activa",
        "desactiva", "silencia", "siguiente", "anterior", "atrás", "atras",
        "adelante", "cambia", "ve", "sal", "inicia", "reinicia", "apaga",
        "enciende", "bájale", "bajale", "súbele", "subele", "play", "stop",
        "y ahora", "ahora",
    )
    if norm.endswith("?") or any(norm.startswith(x + " ") or norm == x for x in starts):
        return "ACT", text.strip()
    qwords = ("qué ", "que ", "cómo ", "como ", "dónde ", "donde ", "cuándo ", "cuando ",
              "cuál ", "cual ", "quién ", "quien ", "puedes ", "podrías ", "podrias ",
              "necesito ", "quiero ")
    if any(norm.startswith(q) for q in qwords):
        return "ACT", text.strip()
    if any(w in norm for w in ("firefox", "konsole", "kwrite", "youtube", "minecraft",
                               "opencode", "ventana", "pantalla", "volumen", "pestaña")):
        return "ACT", text.strip()
    return "IGNORE", ""


def semantic_gate(text):
    t0 = time.perf_counter()
    raw_text = " ".join(str(text or "").split()).strip()
    key = get_openrouter_key()
    if not key:
        log("gate: sin API key OpenRouter; usando fallback local")
        g, order = _local_gate(raw_text)
        return g, order, int(round((time.perf_counter() - t0) * 1000)), "local"
    payload = {
        "model": GATE_MODEL,
        "messages": [
            {"role": "system", "content": GATE_PROMPT},
            {"role": "user", "content": raw_text},
        ],
        "max_tokens": GATE_MAX_TOKENS,
        "temperature": 0.0,
        "stream": False,
        "reasoning": {"effort": GATE_REASONING_EFFORT},
    }
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "X-Title": "desktop-lite-hud",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        content = data["choices"][0]["message"]["content"] or ""
        line = " ".join(str(content).strip().splitlines()[0:2]).strip()
        line = line.strip("` \t\r\n")
        up = line.upper()
        if up.startswith("IGNORE"):
            return "IGNORE", "", int(round((time.perf_counter() - t0) * 1000)), "openrouter"
        if up.startswith("ACT"):
            rest = line[3:].strip()
            rest = rest.lstrip(":|-–— ").strip().strip('"\'`')
            if rest:
                return "ACT", rest, int(round((time.perf_counter() - t0) * 1000)), "openrouter"
            return "ACT", raw_text, int(round((time.perf_counter() - t0) * 1000)), "openrouter"
        raise ValueError("respuesta de gate no reconocida")
    except Exception as exc:
        log(f"gate: OpenRouter falló ({type(exc).__name__}); usando fallback local")
        g, order = _local_gate(raw_text)
        return g, order, int(round((time.perf_counter() - t0) * 1000)), "local"


def extract_text(content):
    if isinstance(content, dict):
        if content.get("type") == "text":
            return content.get("text", "") or ""
        return extract_text(content.get("content"))
    if isinstance(content, list):
        return "".join(extract_text(c) for c in content)
    if isinstance(content, str):
        return content
    return ""


TOOL_PHASE_LABELS = {
    "desktop-lite_ui_tree": "Leyendo UI…",
    "desktop-lite_look": "Capturando…",
    "desktop-lite_act_batch": "Clic/teclado…",
    "desktop-lite_run_script": "Script…",
    "desktop-lite_stop": "Cerrando…",
    "desktop-lite_wait": "Esperando…",
}


class ACPClient:
    def __init__(self, on_stream, on_turn_done, on_thinking, on_phase=None):
        self.proc = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self.pending = {}
        self.session_id = None
        self.model = None
        self.mode = None
        self.reasoning = None
        self.reasoning_option = None
        self.config_errors = []
        self.busy = False
        self.turn_text = ""
        self.active_tool_id = None
        self.active_tool_label = None
        self.active_tool_name = ""
        self._phase_key = None
        self.on_stream = on_stream
        self.on_turn_done = on_turn_done
        self.on_thinking = on_thinking
        self.on_phase = on_phase

    def _id(self):
        with self._state_lock:
            rid = self._next_id
            self._next_id += 1
            return rid

    def _send(self, obj):
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError("opencode acp no está ejecutándose")
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def start(self):
        self.proc = subprocess.Popen(
            [OPENCODE, "acp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=CWD,
            start_new_session=True,
        )
        threading.Thread(target=self._read_stderr, daemon=True).start()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        self.request_sync(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "desktop-lite-hud", "version": "2.0"},
            },
            timeout=15,
        )
        r = self.request_sync(
            "session/new", {"cwd": CWD, "mcpServers": []}, timeout=20
        )
        if not isinstance(r, dict) or not r.get("sessionId"):
            raise RuntimeError("session/new sin sessionId")
        self.session_id = r["sessionId"]
        opts = self._config_options(r)
        res = self._set_required_option(opts, "mode", "desktop", "modo")
        opts = self._config_options(res)
        res = self._set_required_option(opts, "model", ACP_MODEL, "modelo")
        opts = self._config_options(res)
        reason_id = None
        for cid in ("effort", "reasoning", "reasoning_effort", "variant"):
            co = opts.get(cid)
            if isinstance(co, dict) and any(
                isinstance(o, dict) and o.get("value") == ACP_VARIANT
                for o in (co.get("options") or [])
            ):
                reason_id = cid
                break
        if reason_id is None:
            for cid, co in opts.items():
                if not isinstance(co, dict):
                    continue
                if co.get("category") in ("thought_level", "reasoning") and any(
                    isinstance(o, dict) and o.get("value") == ACP_VARIANT
                    for o in (co.get("options") or [])
                ):
                    reason_id = cid
                    break
        if reason_id is None:
            msg = (
                "ACP: el servidor no expone opción de razonamiento/variante "
                f"con valor {ACP_VARIANT!r}; no se inicia con otro valor"
            )
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        self.reasoning_option = reason_id
        res = self._set_required_option(
            opts, reason_id, ACP_VARIANT, "razonamiento"
        )
        vals = self._config_values(res)
        if vals.get("mode") != "desktop":
            msg = f"ACP: modo final no confirmado ({vals.get('mode')!r})"
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        if vals.get("model") != ACP_MODEL:
            msg = f"ACP: modelo final no confirmado ({vals.get('model')!r})"
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        if vals.get(reason_id) != ACP_VARIANT:
            msg = (
                f"ACP: {reason_id} final no confirmado "
                f"({vals.get(reason_id)!r})"
            )
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        self.mode = vals.get("mode")
        self.model = vals.get("model")
        self.reasoning = vals.get(reason_id)
        log(
            f"ACP confirmado: mode={self.mode} model={self.model} "
            f"{reason_id}={self.reasoning}"
        )

    @staticmethod
    def _config_options(result):
        if not isinstance(result, dict):
            return {}
        return {
            co.get("id"): co
            for co in (result.get("configOptions") or [])
            if isinstance(co, dict) and co.get("id")
        }

    @staticmethod
    def _config_values(result):
        return {
            cid: co.get("currentValue")
            for cid, co in ACPClient._config_options(result).items()
        }

    def _set_required_option(self, opts, config_id, value, label):
        co = opts.get(config_id) if isinstance(opts, dict) else None
        if not isinstance(co, dict):
            msg = (
                f"ACP: opción {config_id!r} no expuesta; no se puede fijar "
                f"{label}={value!r}"
            )
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        allowed = [
            o.get("value")
            for o in (co.get("options") or [])
            if isinstance(o, dict)
        ]
        if allowed and value not in allowed:
            msg = (
                f"ACP: valor {value!r} rechazado/no disponible para "
                f"{config_id}; opciones={allowed[:12]}"
            )
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        try:
            res = self.request_sync(
                "session/set_config_option",
                {
                    "sessionId": self.session_id,
                    "configId": config_id,
                    "value": value,
                },
                timeout=10,
            )
        except Exception as exc:
            msg = f"ACP: falló session/set_config_option {config_id}={value!r}: {exc}"
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg) from None
        vals = self._config_values(res)
        if vals.get(config_id) != value:
            msg = (
                f"ACP: {config_id} quedó en {vals.get(config_id)!r}; "
                f"se exigía {value!r}"
            )
            self.config_errors.append(msg)
            log(msg)
            raise RuntimeError(msg)
        return res

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                text = line.strip()
                if text:
                    log(f"opencode: {text[:300]}")
        except Exception:
            pass

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                self._dispatch(msg)
        except Exception as exc:
            log(f"stdout reader: {exc}")

    def _phase_for_tool(self, upd, fallback_name=""):
        raw = ""
        for key in ("name", "title"):
            val = upd.get(key)
            if isinstance(val, str) and val.strip():
                raw = " ".join(val.strip().splitlines())[:80]
                break
        if not raw:
            raw = str(fallback_name or "").strip()[:80]
        key = raw.split()[0] if raw else ""
        label = TOOL_PHASE_LABELS.get(raw) or TOOL_PHASE_LABELS.get(key)
        if not label:
            short = raw.replace("desktop-lite_", "")
            if "(" in short:
                short = short.split("(", 1)[0]
            short = " ".join(short.split())[:24]
            label = f"{short}…" if short else "Trabajando…"
        return label, (key or raw)[:48]

    def _emit_phase(self, label, tool_name="", status=""):
        key = f"{label}|{status}"
        if key == self._phase_key:
            return
        self._phase_key = key
        log(f"acp fase: {label} [{tool_name or '-'} {status or '-'}]")
        if self.on_phase is not None:
            try:
                GLib.idle_add(self.on_phase, label, tool_name, status)
            except Exception:
                pass

    def _dispatch(self, msg):
        if "id" in msg and ("result" in msg or "error" in msg):
            rid = msg.get("id")
            with self._state_lock:
                entry = self.pending.pop(rid, None)
            if entry is None:
                return
            if "error" in msg:
                entry["error"] = msg.get("error")
                entry["result"] = None
            else:
                entry["error"] = None
                entry["result"] = msg.get("result")
            if entry.get("event") is not None:
                entry["event"].set()
                return
            cb = entry.get("callback")
            if cb is not None:
                if entry.get("prompt"):
                    with self._state_lock:
                        text = self.turn_text
                    self.active_tool_id = None
                    self.active_tool_label = None
                    self.active_tool_name = ""
                    self._phase_key = None
                    GLib.idle_add(cb, entry.get("result"), entry.get("error"), text)
                else:
                    GLib.idle_add(cb, entry.get("result"), entry.get("error"))
            return

        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "session/update":
            if self.session_id and params.get("sessionId") not in (None, self.session_id):
                return
            upd = params.get("update") or {}
            su = upd.get("sessionUpdate")
            if su == "agent_message_chunk":
                text = extract_text(upd.get("content"))
                if text:
                    self.active_tool_id = None
                    self.active_tool_label = None
                    self.active_tool_name = ""
                    self._phase_key = None
                    with self._state_lock:
                        self.turn_text += text
                        snapshot = self.turn_text
                    GLib.idle_add(self.on_stream, snapshot)
            elif su == "agent_thought_chunk":
                if not self.active_tool_id:
                    self._emit_phase("Pensando…", "thought", "in_progress")
            elif su == "tool_call":
                label, tool_name = self._phase_for_tool(upd)
                self.active_tool_id = upd.get("toolCallId")
                self.active_tool_label = label
                self.active_tool_name = tool_name
                self._emit_phase(
                    label, tool_name, upd.get("status") or "pending"
                )
            elif su == "tool_call_update":
                status = str(upd.get("status") or "in_progress")
                tcid = upd.get("toolCallId")
                same_tool = bool(tcid) and tcid == self.active_tool_id
                fallback = self.active_tool_name if same_tool else ""
                label, tool_name = self._phase_for_tool(upd, fallback_name=fallback)
                if status in ("completed", "failed"):
                    completed_name = tool_name or self.active_tool_name or "tool"
                    if same_tool or not self.active_tool_id:
                        self.active_tool_id = None
                        self.active_tool_label = None
                        self.active_tool_name = ""
                    self._emit_phase(
                        "Pensando…", completed_name, status
                    )
                else:
                    if same_tool or not self.active_tool_id:
                        self.active_tool_id = tcid or self.active_tool_id
                        self.active_tool_label = label
                        if tool_name:
                            self.active_tool_name = tool_name
                    self._emit_phase(label, tool_name or "tool", status)
        elif method == "session/request_permission":
            options = params.get("options") or []
            choice = None
            for opt in options:
                if opt.get("kind") in ("allow_once", "allow_always"):
                    choice = opt.get("optionId")
                    break
            if choice is None and options:
                choice = options[0].get("optionId")
            result = (
                {"outcome": {"outcome": "selected", "optionId": choice}}
                if choice is not None
                else {"outcome": {"outcome": "cancelled"}}
            )
            try:
                self._send({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})
            except Exception:
                pass
        else:
            if method == "session/request_permission":
                pass

    def request_sync(self, method, params, timeout=30):
        rid = self._id()
        entry = {"event": threading.Event(), "result": None, "error": None}
        with self._state_lock:
            self.pending[rid] = entry
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not entry["event"].wait(timeout):
            with self._state_lock:
                self.pending.pop(rid, None)
            raise TimeoutError(f"timeout ACP {method}")
        if entry.get("error"):
            raise RuntimeError(f"ACP {method}: {entry['error']}")
        return entry.get("result")

    def send_prompt(self, text, callback):
        with self._state_lock:
            if self.busy:
                return False
            self.busy = True
            self.turn_text = ""
            self.active_tool_id = None
            self.active_tool_label = None
            self.active_tool_name = ""
            self._phase_key = None
            rid = self._next_id
            self._next_id += 1
            self.pending[rid] = {
                "event": None,
                "callback": callback,
                "prompt": True,
                "result": None,
                "error": None,
            }
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": self.session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                }
            )
        except Exception as exc:
            with self._state_lock:
                self.busy = False
                self.pending.pop(rid, None)
            log(f"send_prompt: {exc}")
            return False
        return True

    def _finish_turn_cleanup(self):
        with self._state_lock:
            self.busy = False

    def cancel(self):
        if not self.session_id or self.proc is None or self.proc.poll() is not None:
            return
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.session_id},
                }
            )
        except Exception as exc:
            log(f"cancel: {exc}")

    def force_idle(self):
        with self._state_lock:
            self.busy = False

    def close(self):
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


class HudSocketServer(threading.Thread):
    def __init__(self, app, path):
        super().__init__(daemon=True)
        self.app = app
        self.path = path
        self.stop_event = threading.Event()
        self.sock = None

    def run(self):
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(self.path)
            os.chmod(self.path, 0o600)
            s.listen(8)
            s.settimeout(0.3)
            self.sock = s
        except Exception as exc:
            log(f"socket bind: {exc}")
            return
        while not self.stop_event.is_set():
            try:
                conn, _ = s.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            except Exception as exc:
                log(f"socket handle: {exc}")
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _handle(self, conn):
        conn.settimeout(0.5)
        data = b""
        while b"\n" not in data and len(data) < 65536:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        line = data.decode("utf-8", errors="replace").splitlines()[0].strip() if data else ""
        resp = self.app.handle_socket_command(line)
        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))

    def stop(self):
        self.stop_event.set()
        try:
            if self.sock is not None:
                self.sock.close()
        except Exception:
            pass
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except Exception:
            pass


class HudApp:
    def __init__(self, stt_model_path=None, wake_enabled=True, wake_wav=None,
                 mode="conversational", wake_word=None,
                 stt_backend=DEFAULT_STT_BACKEND, or_stt_model=None):
        self._lock = threading.Lock()
        self.state = "idle"
        self.busy = False
        self.last_response = ""
        self.last_response_time = 0.0
        self._shutting = False
        self._bubble_timer = None
        self._cancel_watchdog = None
        self.layer_shell = False
        self.mode = mode if mode in ("conversational", "wake") else "conversational"
        self.wake_word = wake_word
        self.acp = ACPClient(
            self._on_stream, self._on_turn_done, self._on_thinking,
            self._on_acp_phase,
        )
        self.session_id = None
        self.model = None
        self._timer_id = None
        self._trigger_id = None
        self._socket_server = None
        self.stt_backend = (
            stt_backend if stt_backend in ("openrouter", "local")
            else DEFAULT_STT_BACKEND
        )
        self.or_stt_model = (
            str(or_stt_model).strip() if or_stt_model else DEFAULT_OR_STT_MODEL
        )
        self.stt_model_path = resolve_stt_model(stt_model_path)
        self.whisper_cli = WHISPER_CLI
        self.whisper_server = WHISPER_SERVER
        self.whisper_server_proc = None
        self.whisper_server_port = None
        self.whisper_server_ready = False
        self._stt_lock = threading.Lock()
        self.recording = False
        self.transcribing = False
        self.rec_proc = None
        self.stt_proc = None
        self._rec_timeout = None
        self.ptt_token = 0
        self.wake_enabled = bool(wake_enabled)
        self.wake_paused = False
        self.wake_wav = wake_wav
        self.wake_engine = wake.WakeEngine(
            self._on_wake_segment_thread, self._on_wake_timeout_thread
        )
        self.wake_stt_proc = None
        self._wake_processing = False
        self._wake_token = 0
        self._seg_meta = {}
        self._manual_active = False
        try:
            HUD_SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
        except Exception:
            pass
        self._build_ui()
        self.acp.start()
        self.session_id = self.acp.session_id
        self.model = self.acp.model
        self.acp_reasoning = self.acp.reasoning
        self.acp_variant = self.acp.reasoning
        self.acp_mode = self.acp.mode
        if self.stt_backend == "local":
            self._start_whisper_server()
        else:
            log(
                f"STT backend=openrouter modelo={self.or_stt_model} "
                f"(whisper-server no iniciado; fallback local {self.stt_model_path.name})"
            )
        self._socket_server = HudSocketServer(self, SOCK_PATH)
        self._socket_server.start()
        self._trigger_id = GLib.timeout_add(200, self._check_trigger)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_signal)
        GLib.idle_add(self._sync_wake)

    def _start_whisper_server(self):
        if not os.path.exists(self.whisper_server) or not self.stt_model_path.is_file():
            log("whisper-server no disponible; se usará whisper-cli")
            return
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
        except Exception as exc:
            log(f"whisper-server puerto: {exc}")
            return
        try:
            proc = subprocess.Popen(
                [
                    self.whisper_server, "--host", "127.0.0.1", "--port", str(port),
                    "--model", str(self.stt_model_path),
                    "-l", "es", "--prompt", STT_INITIAL_PROMPT,
                    "-t", "4", "-ng", "-nt",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            log(f"whisper-server inicio: {exc}")
            return
        self.whisper_server_proc = proc
        self.whisper_server_port = port
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                c = socket.create_connection(("127.0.0.1", port), timeout=0.2)
                c.close()
                self.whisper_server_ready = True
                break
            except Exception:
                time.sleep(0.05)
        if self.whisper_server_ready:
            log(f"whisper-server activo en 127.0.0.1:{port}")
        else:
            log("whisper-server no respondió; fallback a whisper-cli")
            self._stop_whisper_server()

    def _stop_whisper_server(self):
        proc = self.whisper_server_proc
        self.whisper_server_proc = None
        self.whisper_server_ready = False
        self.whisper_server_port = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        proc.kill()
        except Exception:
            pass

    def _redact_secret(self, text):
        out = str(text or "")
        key = _OR_KEY_VALUE
        if key:
            out = out.replace(key, "***")
        return out

    def _infer_openrouter(self, wav_path):
        key = get_openrouter_key()
        if not key:
            raise RuntimeError("sin API key de OpenRouter")
        with open(wav_path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        payload = {
            "model": self.or_stt_model,
            "input_audio": {"data": b64, "format": "wav"},
            "language": "es",
            "prompt": STT_INITIAL_PROMPT,
        }
        req = urllib.request.Request(
            OPENROUTER_STT_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=OR_STT_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                body = exc.read().decode("utf-8", "replace")
                parsed = json.loads(body)
                detail = (
                    (parsed.get("error") or {}).get("message")
                    if isinstance(parsed, dict) else ""
                ) or body
            except Exception:
                pass
            msg = self._redact_secret(detail or str(exc))
            raise RuntimeError(f"HTTP {exc.code}: {msg[:180]}") from None
        except Exception as exc:
            msg = self._redact_secret(f"{type(exc).__name__}: {exc}")
            raise RuntimeError(msg) from None
        return str(data.get("text", "") or "")

    def _infer_server(self, wav_path):
        port = self.whisper_server_port
        if not (self.whisper_server_ready and port):
            raise RuntimeError("server no listo")
        with open(wav_path, "rb") as fh:
            wav_bytes = fh.read()
        boundary = "----desktoplitehud" + uuid.uuid4().hex[:12]
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n".encode(),
            wav_bytes,
            b"\r\n",
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n".encode(),
            f"--{boundary}--\r\n".encode(),
        ]
        body = b"".join(parts)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/inference",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return str(data.get("text", "") or "")

    def _infer_cli(self, wav_path, timeout=45.0):
        cmd = [
            self.whisper_cli, "-m", str(self.stt_model_path),
            "-f", str(wav_path), "-l", "es", "--prompt", STT_INITIAL_PROMPT,
            "-t", "4", "-ng", "-np", "-nt",
        ]
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        self.wake_stt_proc = proc
        try:
            out, errout = proc.communicate(timeout=timeout)
        finally:
            if self.wake_stt_proc is proc:
                self.wake_stt_proc = None
        if proc.returncode != 0:
            raise RuntimeError(f"whisper-cli rc={proc.returncode}: {str(errout)[-160:]}")
        return " ".join(line.strip() for line in (out or "").splitlines() if line.strip())

    def transcribe_wav(self, wav_path):
        t0 = time.perf_counter()
        err = None
        raw = None
        used = self.stt_backend
        with self._stt_lock:
            if self.stt_backend == "openrouter":
                try:
                    raw = self._infer_openrouter(wav_path)
                    used = "openrouter"
                except Exception as exc:
                    msg = self._redact_secret(f"{type(exc).__name__}: {exc}")
                    log(f"STT OpenRouter falló ({msg[:200]}); fallback local whisper-cli")
                    try:
                        raw = self._infer_cli(wav_path)
                        used = "local_fallback"
                    except Exception as exc2:
                        err = self._redact_secret(f"{type(exc2).__name__}: {exc2}")
                        raw = ""
                        used = "local_fallback"
            else:
                used = "local"
                if self.whisper_server_ready:
                    try:
                        raw = self._infer_server(wav_path)
                    except Exception as exc:
                        log(f"whisper-server falló ({type(exc).__name__}); fallback whisper-cli")
                if raw is None:
                    try:
                        raw = self._infer_cli(wav_path)
                    except Exception as exc:
                        err = str(exc)
                        raw = ""
        ms = int(round((time.perf_counter() - t0) * 1000))
        return clean_transcript(raw), err, ms, used

    def _write_listen_log(self, text, gate, meta, stt_ms, gate_ms):
        try:
            HUD_SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
            if LISTEN_LOG.exists() and LISTEN_LOG.stat().st_size > 131072:
                try:
                    lines = LISTEN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
                    tmp = LISTEN_LOG.with_suffix(".log.tmp")
                    tmp.write_text("\n".join(lines[-200:]) + "\n", encoding="utf-8")
                    os.replace(tmp, LISTEN_LOG)
                except Exception:
                    pass
            clean_text = " ".join(str(text or "").split()).replace("|", "/")[:240]
            line = (
                f"ts={time.strftime('%H:%M:%S')} mode={self.mode} "
                f"rms_floor={meta.get('rms_floor', 0):.1f} "
                f"rms_peak={meta.get('rms_peak', 0):.1f} "
                f"dur_ms={int(meta.get('dur_ms', 0))} "
                f"stt_backend={meta.get('stt_backend', self.stt_backend)} "
                f"stt_ms={int(stt_ms)} "
                f"filter_ms={int(meta.get('filter_ms', 0))} "
                f"text={clean_text!r} gate={gate} gate_ms={int(gate_ms)}\n"
            )
            with open(LISTEN_LOG, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception as exc:
            log(f"listen.log: {exc}")

    def _build_ui(self):
        self.window = Gtk.Window(title="desktop-lite-hud")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_keep_above(True)
        try:
            screen = Gdk.Screen.get_default()
            visual = screen.get_rgba_visual()
            if visual is not None and screen.is_composited():
                self.window.set_visual(visual)
            self.window.set_app_paintable(True)
        except Exception:
            pass

        if LS is not None:
            try:
                if LS.is_supported():
                    LS.init_for_window(self.window)
                    LS.set_namespace(self.window, "desktop-lite-hud")
                    LS.set_layer(self.window, LS.Layer.OVERLAY)
                    LS.set_anchor(self.window, LS.Edge.TOP, True)
                    LS.set_anchor(self.window, LS.Edge.LEFT, False)
                    LS.set_anchor(self.window, LS.Edge.RIGHT, False)
                    LS.set_margin(self.window, LS.Edge.TOP, 16)
                    LS.set_exclusive_zone(self.window, -1)
                    LS.set_keyboard_mode(self.window, LS.KeyboardMode.ON_DEMAND)
                    self.layer_shell = True
            except Exception as exc:
                log(f"layer-shell: {exc}")
                self.layer_shell = False
        if not self.layer_shell:
            try:
                self.window.set_type_hint(Gdk.WindowTypeHint.UTILITY)
                self.window.stick()
            except Exception:
                pass

        css = b"""
        window { background-color: transparent; }
        button.hud-icon { min-width: 40px; min-height: 40px; border-radius: 20px;
            border: none; padding: 0; color: #ffffff; font-weight: bold; font-size: 18px;
            box-shadow: none; text-shadow: none; }
        button.hud-icon.idle { background-color: #2f7d4f; }
        button.hud-icon.thinking { background-color: #b7791f; }
        button.hud-icon.waiting_question { background-color: #6b46c1; }
        button.hud-icon.stopped { background-color: #9b2c2c; }
        button.hud-icon.listening { background-color: #2b6cb0; }
        button.hud-icon.transcribing { background-color: #805ad5; }
        button.hud-stop { min-width: 28px; min-height: 28px; border-radius: 14px;
            border: none; padding: 0; background-color: #c53030; color: #ffffff;
            font-weight: bold; font-size: 13px; box-shadow: none; text-shadow: none; }
        button.hud-stop:hover { background-color: #e53e3e; }
        button.hud-mic { min-width: 28px; min-height: 28px; border-radius: 14px;
            border: none; padding: 0; background-color: #2b6cb0; color: #ffffff;
            font-size: 13px; box-shadow: none; text-shadow: none; }
        button.hud-mic:hover { background-color: #3182ce; }
        button.hud-mic.recording { background-color: #c53030; }
        button.hud-wake { min-width: 28px; min-height: 28px; border-radius: 14px;
            border: none; padding: 0; background-color: #4a5568; color: #ffffff;
            font-weight: bold; font-size: 12px; box-shadow: none; text-shadow: none; }
        button.hud-wake.active { background-color: #2f7d4f; }
        button.hud-wake.paused { background-color: #975a16; }
        #hud-bubble { background-color: rgba(18,18,22,0.94); border-radius: 10px;
            padding: 8px 10px; }
        #hud-bubble label { color: #f5f5f5; font-size: 12px; }
        entry.hud-entry { min-width: 260px; background-color: rgba(18,18,22,0.96);
            color: #f5f5f5; border-radius: 8px; border: 1px solid #555555;
            padding: 6px 8px; }
        """
        provider = Gtk.CssProvider()
        try:
            provider.load_from_data(css)
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        except Exception as exc:
            log(f"css: {exc}")

        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.icon = Gtk.Button(label="●")
        self.icon.set_relief(Gtk.ReliefStyle.NONE)
        self.icon.get_style_context().add_class("hud-icon")
        self.icon.set_size_request(44, 44)
        self.icon.set_tooltip_text("desktop-lite: idle")
        self.icon.connect("clicked", self._on_icon_clicked)
        outer.pack_start(self.icon, False, False, 0)

        self.wake_btn = Gtk.Button(label="W")
        self.wake_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.wake_btn.get_style_context().add_class("hud-wake")
        self.wake_btn.set_size_request(30, 30)
        self.wake_btn.set_tooltip_text("Wake Bellion: silenciado")
        self.wake_btn.connect("clicked", lambda *_: self.toggle_wake())
        outer.pack_start(self.wake_btn, False, False, 0)

        self.mic_btn = Gtk.Button(label="🎤")
        self.mic_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.mic_btn.get_style_context().add_class("hud-mic")
        self.mic_btn.set_size_request(30, 30)
        self.mic_btn.set_tooltip_text("Push-to-talk")
        self.mic_btn.connect("clicked", lambda *_: self.toggle_ptt())
        outer.pack_start(self.mic_btn, False, False, 0)

        self.stop_btn = Gtk.Button(label="■")
        self.stop_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.stop_btn.get_style_context().add_class("hud-stop")
        self.stop_btn.set_size_request(30, 30)
        self.stop_btn.set_tooltip_text("Parar")
        self.stop_btn.connect("clicked", lambda *_: self.trigger_stop())
        outer.pack_start(self.stop_btn, False, False, 0)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.bubble_box = Gtk.EventBox()
        self.bubble_box.set_name("hud-bubble")
        self.bubble_label = Gtk.Label()
        self.bubble_label.set_use_markup(False)
        self.bubble_label.set_line_wrap(True)
        self.bubble_label.set_max_width_chars(48)
        self.bubble_label.set_xalign(0.0)
        self.bubble_box.add(self.bubble_label)
        self.content.pack_start(self.bubble_box, False, False, 0)

        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("Escribe…")
        self.entry.get_style_context().add_class("hud-entry")
        self.entry.connect("activate", self._on_entry_activate)
        self.entry.connect("key-press-event", self._on_entry_key)
        self.content.pack_start(self.entry, False, False, 0)
        outer.pack_start(self.content, False, False, 0)

        self.window.add(outer)
        self.window.show_all()
        self.bubble_box.hide()
        self.entry.hide()
        self._apply_state_ui("idle")
        self._apply_wake_ui(False)
        self.window.connect("delete-event", self._on_delete)

    def _apply_state_ui(self, state):
        ctx = self.icon.get_style_context()
        for cls in ("idle", "thinking", "waiting_question", "stopped",
                    "listening", "transcribing"):
            ctx.remove_class(cls)
        ctx.add_class(state)
        self.icon.set_label(
            {
                "idle": "●", "thinking": "…", "waiting_question": "?",
                "stopped": "■", "listening": "●", "transcribing": "◌",
            }.get(state, "●")
        )
        self.icon.set_tooltip_text(f"desktop-lite: {state}")
        try:
            mctx = self.mic_btn.get_style_context()
            if state == "listening":
                mctx.add_class("recording")
            else:
                mctx.remove_class("recording")
        except Exception:
            pass
        return False

    def set_state(self, state):
        if state not in ("idle", "thinking", "waiting_question", "stopped",
                         "listening", "transcribing"):
            state = "idle"
        with self._lock:
            self.state = state
        GLib.idle_add(self._apply_state_ui, state)
        GLib.idle_add(self._sync_wake)

    def _apply_wake_ui(self, active, paused_ui=False):
        try:
            ctx = self.wake_btn.get_style_context()
            ctx.remove_class("active")
            ctx.remove_class("paused")
            label = "L" if self.mode == "conversational" else "W"
            name = "Escucha continua" if self.mode == "conversational" else "Wake Bellion"
            self.wake_btn.set_label(label)
            if active:
                ctx.add_class("active")
                tip = f"{name}: activo"
            elif paused_ui:
                ctx.add_class("paused")
                tip = f"{name}: en pausa"
            else:
                tip = f"{name}: silenciado"
            self.wake_btn.set_tooltip_text(tip)
        except Exception:
            pass
        return False

    def toggle_wake(self):
        with self._lock:
            eff = bool(self.wake_enabled and not self.wake_paused)
        self._set_wake_enabled(not eff)
        return False

    def _set_wake_enabled(self, enabled):
        enabled = bool(enabled)
        with self._lock:
            self.wake_enabled = enabled
            if enabled:
                self.wake_paused = False
        if not enabled:
            self.wake_engine.stop()
            if self.state == "listening":
                self.recording = False
                self._manual_active = False
                self._hide_bubble()
                self.set_state("idle")
        self._sync_wake()
        return False

    def _should_wake(self):
        with self._lock:
            if not (self.wake_enabled and not self.wake_paused and not self._shutting):
                return False
            if self.busy or self.recording or self.transcribing or self._wake_processing:
                return False
            if self.mode == "conversational":
                return self.state in ("idle", "waiting_question")
            return self.state == "idle"

    def _sync_wake(self):
        if self._shutting:
            try:
                self.wake_engine.stop()
            except Exception:
                pass
            self._apply_wake_ui(False)
            return False
        with self._lock:
            state = self.state
            enabled = self.wake_enabled
            paused = self.wake_paused
            busy = self.busy
            tr = self.transcribing
            proc = self._wake_processing
        manual = bool(
            state == "listening" and self.wake_engine.mode == "manual"
            and not tr and not proc and not busy
        )
        followup = bool(
            state == "listening" and self.wake_engine.mode == "command"
            and not paused and not tr and not proc and not busy
        )
        should_run = manual or followup or self._should_wake()
        mode = (
            "manual" if manual
            else ("command" if followup
                  else ("conversation" if self.mode == "conversational" else "wake"))
        )
        try:
            if should_run:
                if not self.wake_engine.is_running() or self.wake_engine.mode != mode:
                    self.wake_engine.stop()
                    self.wake_engine.set_mode(mode)
                    self.wake_engine.start(self.wake_wav)
            else:
                if self.wake_engine.is_running():
                    self.wake_engine.stop()
        except Exception as exc:
            log(f"sync escucha: {exc}")
        self._apply_wake_ui(bool(enabled and not paused), bool(enabled and paused))
        return False

    def _clean_wake_wav(self):
        for path in (WAKE_WAV, WAKE_CLEAN_WAV):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass

    def _on_wake_segment_thread(self, pcm, dur_ms, mode, rms_floor, rms_peak):
        if not self._shutting:
            GLib.idle_add(
                self._handle_wake_segment, pcm, dur_ms, mode, rms_floor, rms_peak
            )

    def _on_wake_timeout_thread(self):
        if not self._shutting:
            GLib.idle_add(self._handle_wake_timeout)

    def _handle_wake_timeout(self):
        if self._shutting:
            return False
        if self.state == "listening":
            m = self.wake_engine.mode
            if m == "manual":
                log("ptt: timeout sin voz")
                self.recording = False
                self._manual_active = False
            else:
                log("wake: timeout sin voz tras palabra clave")
            self.wake_engine.stop()
            self._hide_bubble()
            self.set_state("idle")
            GLib.idle_add(self._sync_wake)
        return False

    def _handle_wake_segment(self, pcm, dur_ms, mode, rms_floor, rms_peak):
        if self._shutting:
            return False
        meta = {
            "mode": mode, "dur_ms": dur_ms,
            "rms_floor": float(rms_floor), "rms_peak": float(rms_peak),
            "prev_state": self.state,
        }
        if mode == "conversation":
            if not self._should_wake():
                return False
            self._wake_processing = True
            self.transcribing = True
            self.wake_engine.stop()
            self._wake_token += 1
            token = self._wake_token
            self._clean_wake_wav()
            self.set_state("transcribing")
            log(f"listen: segmento voz {dur_ms} ms")
            self._start_wake_stt(pcm, "conversation", token, meta)
        elif mode == "manual":
            with self._lock:
                ok = bool(self.state == "listening" and not self.busy and self._manual_active)
            if not ok:
                return False
            self._manual_active = False
            self.recording = False
            self._wake_processing = True
            self.transcribing = True
            self.wake_engine.stop()
            self._wake_token += 1
            token = self._wake_token
            self._clean_wake_wav()
            self.set_state("transcribing")
            self._show_bubble("Transcribiendo…", keep=True)
            log(f"ptt: segmento voz {dur_ms} ms")
            self._start_wake_stt(pcm, "manual", token, meta)
        elif mode == "wake":
            if not self._should_wake():
                return False
            self._wake_processing = True
            self.wake_engine.stop()
            self._wake_token += 1
            token = self._wake_token
            self._clean_wake_wav()
            log(f"wake: segmento voz {dur_ms} ms")
            self._start_wake_stt(pcm, "wake", token, meta)
        elif mode == "command":
            with self._lock:
                ok = bool(self.state == "listening" and not self.busy)
            if not ok:
                return False
            self._wake_processing = True
            self.transcribing = True
            self.wake_engine.stop()
            self._wake_token += 1
            token = self._wake_token
            self._clean_wake_wav()
            self.set_state("transcribing")
            self._show_bubble("Transcribiendo…", keep=True)
            log(f"wake: segmento orden {dur_ms} ms")
            self._start_wake_stt(pcm, "command", token, meta)
        return False

    def _start_wake_stt(self, pcm, mode, token, meta):
        threading.Thread(
            target=self._wake_stt_worker, args=(pcm, mode, token, meta), daemon=True
        ).start()

    def _wake_stt_worker(self, pcm, mode, token, meta):
        text = ""
        err = None
        stt_ms = 0
        proc = None
        try:
            HUD_SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
            wake.write_pcm_wav(WAKE_WAV, pcm)
            wav_for_stt = WAKE_WAV
            try:
                prep = wake.prepare_segment_wav(WAKE_WAV, WAKE_CLEAN_WAV)
                filter_ms = int(prep.get("filter_ms", 0))
                meta["filter_ms"] = filter_ms
                meta["seg_gain"] = prep.get("gain", 1.0)
                if prep.get("ok"):
                    wav_for_stt = WAKE_CLEAN_WAV
                log(
                    f"segmento: ffmpeg={'sí' if prep.get('used_ffmpeg') else 'no'} "
                    f"{filter_ms} ms, ganancia={prep.get('gain', 1.0)}x"
                )
            except Exception as exc:
                meta["filter_ms"] = 0
                log(f"segmento: limpieza falló ({type(exc).__name__}); uso WAV filtrado")
            text, err, stt_ms, used_backend = self.transcribe_wav(wav_for_stt)
            meta["stt_backend"] = used_backend
        except Exception as exc:
            err = str(exc)
            meta["stt_backend"] = f"{self.stt_backend}_error"
        finally:
            self._clean_wake_wav()
            if proc is not None and self.wake_stt_proc is proc:
                self.wake_stt_proc = None
            GLib.idle_add(self._on_wake_stt_done, token, mode, text, err, stt_ms, meta)

    def _on_wake_stt_done(self, token, mode, text, err, stt_ms, meta):
        if self._shutting or token != self._wake_token:
            self._clean_wake_wav()
            return False
        self._wake_processing = False
        self.transcribing = False
        with self._lock:
            enabled = self.wake_enabled
            paused = self.wake_paused
            busy = self.busy
        if err or not text:
            log(f"listen stt {stt_ms} ms: sin texto útil ({err or 'vacío'})")
            self._write_listen_log("", "NOISE", meta, stt_ms, 0)
            if mode == "conversation":
                target = "waiting_question" if meta.get("prev_state") == "waiting_question" else "idle"
                self.set_state(target)
            elif mode in ("manual", "command"):
                self._hide_bubble()
                self.set_state("idle")
            else:
                self.set_state("idle")
            GLib.idle_add(self._sync_wake)
            return False
        if mode == "conversation":
            prev_state = meta.get("prev_state", "idle")
            followup = (
                prev_state == "waiting_question"
                or (self.last_response_time > 0
                    and time.monotonic() - self.last_response_time <= FOLLOWUP_WINDOW_S)
            )
            gate_ms = 0
            if followup:
                gate, order = "FOLLOWUP", text
            else:
                gate, order, gate_ms, _src = semantic_gate(text)
            log(
                f"listen: {text!r} gate={gate} stt={stt_ms}ms "
                f"backend={meta.get('stt_backend', '')} "
                f"gate={gate_ms}ms filter={meta.get('filter_ms', 0)}ms"
            )
            self._write_listen_log(text, gate, meta, stt_ms, gate_ms)
            if gate == "IGNORE" or not order:
                target = "waiting_question" if prev_state == "waiting_question" else "idle"
                self.set_state(target)
                GLib.idle_add(self._sync_wake)
                return False
            self._show_bubble(order, keep=True)
            self.set_state("thinking")
            if self.busy:
                self.set_state("idle")
                GLib.idle_add(self._sync_wake)
                return False
            self.start_turn(order, keep_bubble=True)
            return False
        if mode == "manual":
            self._write_listen_log(text, "ACT", meta, stt_ms, 0)
            log(f"manual: {text!r} stt={stt_ms}ms")
            self._show_bubble(text, keep=True)
            self.set_state("thinking")
            if busy:
                self._hide_bubble()
                self.set_state("idle")
                GLib.idle_add(self._sync_wake)
                return False
            self.start_turn(text, keep_bubble=True)
            return False
        if mode == "wake":
            words = None
            if self.wake_word:
                words = [wake.normalize_text(w).strip() for w in self.wake_word.split(",") if w.strip()]
            m = wake.match_wake(text, words=words)
            log(f"wake stt {stt_ms} ms: {text[:140]!r} match={m}")
            if not m or not enabled or paused or busy:
                self._write_listen_log(text, "IGNORE", meta, stt_ms, 0)
                self.set_state("idle")
                GLib.idle_add(self._sync_wake)
                return False
            cmd = (m.get("command") or "").strip()
            self._write_listen_log(text, "ACT", meta, stt_ms, 0)
            if cmd:
                self._show_bubble(cmd, keep=True)
                self.set_state("thinking")
                self.start_turn(cmd, keep_bubble=True)
                return False
            self.set_state("listening")
            self._show_bubble("Escuchando…", keep=True)
            self.wake_engine.set_mode("command")
            self.wake_engine.start(self.wake_wav)
            return False
        if mode == "command":
            cmd = " ".join(str(text or "").split()).strip()
            if not cmd or busy:
                self._hide_bubble()
                self.set_state("idle")
                GLib.idle_add(self._sync_wake)
                return False
            self._write_listen_log(text, "FOLLOWUP", meta, stt_ms, 0)
            self._show_bubble(cmd, keep=True)
            self.set_state("thinking")
            self.start_turn(cmd, keep_bubble=True)
            return False
        return False

    def _on_icon_clicked(self, *_):
        self.toggle_entry()

    def toggle_entry(self):
        if self._shutting:
            return False
        if self.entry.get_visible():
            self.entry.hide()
        else:
            self.entry.show()
            self.entry.grab_focus()
            self.window.present()
        return False

    def _on_entry_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            self.entry.hide()
            return True
        return False

    def _on_entry_activate(self, widget):
        text = widget.get_text().strip()
        if not text:
            return
        widget.set_text("")
        self.entry.hide()
        self.start_turn(text)

    def _hide_bubble(self):
        if self._bubble_timer is not None:
            try:
                GLib.source_remove(self._bubble_timer)
            except Exception:
                pass
            self._bubble_timer = None
        self.bubble_box.hide()
        return False

    def _bubble_timeout(self):
        self._bubble_timer = None
        self.bubble_box.hide()
        return False

    def _show_bubble(self, text, keep=False):
        text = " ".join(str(text or "").split())
        if len(text) > 320:
            text = text[:319] + "…"
        if not text:
            return
        with self._lock:
            self.last_response = text

        def apply():
            self.bubble_label.set_text(text)
            self.bubble_box.show_all()
            if self._bubble_timer is not None:
                try:
                    GLib.source_remove(self._bubble_timer)
                except Exception:
                    pass
                self._bubble_timer = None
            if not keep:
                self._bubble_timer = GLib.timeout_add(7000, self._bubble_timeout)
            return False

        GLib.idle_add(apply)

    def _clear_bubble(self):
        self._hide_bubble()
        try:
            self.bubble_label.set_text("")
            self.entry.hide()
            with self._lock:
                self.last_response = ""
        except Exception:
            pass
        return False

    def _on_stream(self, text):
        with self._lock:
            if self._shutting or self.state == "stopped":
                return False
        clean = " ".join(str(text or "").split())
        if not clean:
            return False
        if len(clean) > 320:
            clean = clean[:319] + "…"
        self.bubble_label.set_text(clean)
        self.bubble_box.show_all()
        return False

    def _on_thinking(self):
        if self._shutting:
            return False
        with self._lock:
            if self.busy and self.state != "stopped":
                self.state = "thinking"
                GLib.idle_add(self._apply_state_ui, "thinking")
        return False

    def _on_acp_phase(self, label, tool_name="", status=""):
        with self._lock:
            if self._shutting or self.state == "stopped":
                return False
            self.state = "thinking"
        text = " ".join(str(label or "").split())[:48] or "Trabajando…"
        self._apply_state_ui("thinking")
        try:
            self.icon.set_tooltip_text(f"desktop-lite: thinking — {text}")
            self.bubble_label.set_text(text)
            self.bubble_box.show_all()
            if self._bubble_timer is not None:
                try:
                    GLib.source_remove(self._bubble_timer)
                except Exception:
                    pass
                self._bubble_timer = None
        except Exception:
            pass
        return False

    def _on_turn_done(self, result, error, text):
        if self._shutting:
            return False
        self.busy = False
        self.acp.force_idle()
        if self._cancel_watchdog is not None:
            try:
                GLib.source_remove(self._cancel_watchdog)
            except Exception:
                pass
            self._cancel_watchdog = None
        with self._lock:
            stopped = self.state == "stopped"
        if stopped or STOP_FILE.exists():
            self.set_state("stopped")
            self._clear_bubble()
            return False
        if error:
            self.set_state("stopped")
            self._show_bubble(f"Error: {str(error)[:120]}", keep=False)
            return False
        reason = result.get("stopReason") if isinstance(result, dict) else None
        final = " ".join((text or "").split())
        if reason == "cancelled":
            self.set_state("stopped")
            self._show_bubble(final or "Detenido", keep=False)
            return False
        final = final or "Hecho"
        self.last_response_time = time.monotonic()
        is_question = final.rstrip().endswith("?")
        self._show_bubble(final, keep=is_question)
        self.set_state("waiting_question" if is_question else "idle")
        return False

    def start_turn(self, text, keep_bubble=False, reserved=False):
        text = " ".join(str(text or "").split())
        if not text or self._shutting:
            return False
        with self._lock:
            if not reserved and self.busy:
                return False
            self.busy = True
            self.wake_paused = False
        self.recording = False
        self._manual_active = False
        self._wake_token += 1
        self._wake_processing = False
        self._clean_wake_wav()
        try:
            self.wake_engine.stop()
        except Exception:
            pass
        proc = self.wake_stt_proc
        if proc is not None and proc.poll() is None:
            self._kill_proc(proc, signal.SIGTERM, 0.5)
        for p in (STOP_FILE,):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
        if not keep_bubble:
            self._hide_bubble()
        self.entry.hide()
        self.set_state("thinking")

        def done(result, error, final_text):
            self._on_turn_done(result, error, final_text)

        ok = self.acp.send_prompt(text, done)
        if not ok:
            with self._lock:
                self.busy = False
            self.set_state("idle")
        return False

    def _cancel_watchdog_cb(self):
        self._cancel_watchdog = None
        with self._lock:
            if self.busy:
                self.busy = False
                self.acp.force_idle()
        return False

    def _clean_wav(self):
        try:
            PTT_WAV.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def _kill_proc(self, proc, sig=signal.SIGINT, timeout=1.5):
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    proc.send_signal(sig)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=timeout)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass
        except Exception:
            pass

    def toggle_ptt(self):
        if self._shutting or self.recording or self._manual_active:
            return False
        if self.transcribing or self._wake_processing:
            return False
        with self._lock:
            if self.busy:
                return False
        self.start_manual_ptt()
        return False

    def start_manual_ptt(self):
        self._wake_token += 1
        self._wake_processing = False
        self.transcribing = False
        try:
            self.wake_engine.stop()
        except Exception:
            pass
        self._clean_wake_wav()
        self._manual_active = True
        self.recording = True
        self.wake_engine.set_mode("manual")
        self.wake_engine.start(self.wake_wav)
        self._hide_bubble()
        self._show_bubble("Escuchando…", keep=True)
        self.set_state("listening")
        log("ptt: escucha manual (auto-corte por silencio ~1.2s)")

    def start_recording(self):
        if self._shutting or self.recording or self.transcribing:
            return
        with self._lock:
            if self.busy:
                return
            self.busy = True
        HUD_SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._clean_wav()
        self.ptt_token += 1
        token = self.ptt_token
        try:
            proc = subprocess.Popen(
                [
                    "pw-cat", "--record",
                    "--rate", "16000",
                    "--channels", "1",
                    "--format", "s16",
                    "--sample-count", "320000",
                    str(PTT_WAV),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            log(f"pw-cat start: {exc}")
            with self._lock:
                self.busy = False
            self._clean_wav()
            self.set_state("idle")
            return
        self.rec_proc = proc
        self.recording = True
        self._rec_timeout = GLib.timeout_add(20000, self._auto_stop_recording)
        self._hide_bubble()
        self._show_bubble("Escuchando…", keep=True)
        self.set_state("listening")
        log(f"ptt record start token={token} pid={proc.pid}")

    def _auto_stop_recording(self):
        self._rec_timeout = None
        if self.recording:
            self.stop_recording(True)
        return False

    def stop_recording(self, transcribe=True):
        if not self.recording:
            return
        self.recording = False
        if self._rec_timeout is not None:
            try:
                GLib.source_remove(self._rec_timeout)
            except Exception:
                pass
            self._rec_timeout = None
        proc = self.rec_proc
        self.rec_proc = None
        self._kill_proc(proc, signal.SIGINT, 1.5)
        token = self.ptt_token
        if not transcribe:
            self._clean_wav()
            return
        if not PTT_WAV.exists() or PTT_WAV.stat().st_size <= 44:
            self._clean_wav()
            with self._lock:
                self.busy = False
            self.set_state("idle")
            self._show_bubble("No se detectó voz.", keep=False)
            return
        self.transcribing = True
        self._hide_bubble()
        self._show_bubble("Transcribiendo…", keep=True)
        self.set_state("transcribing")
        threading.Thread(target=self._transcribe_worker, args=(token,), daemon=True).start()

    def _transcribe_worker(self, token):
        t0 = time.perf_counter()
        text = ""
        err = None
        proc = None
        try:
            cmd = [
                self.whisper_cli,
                "-m", str(self.stt_model_path),
                "-f", str(PTT_WAV),
                "-l", "es",
                "--prompt", STT_INITIAL_PROMPT,
                "-t", "4",
                "-ng", "-np", "-nt",
            ]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.stt_proc = proc
            out, errout = proc.communicate(timeout=45)
            if proc.returncode != 0:
                err = f"whisper-cli rc={proc.returncode}: {str(errout)[-160:]}"
            else:
                raw = " ".join(
                    line.strip() for line in (out or "").splitlines() if line.strip()
                )
                text = clean_transcript(raw)
        except Exception as exc:
            err = str(exc)
        finally:
            self._clean_wav()
            if proc is not None and self.stt_proc is proc:
                self.stt_proc = None
            ms = int(round((time.perf_counter() - t0) * 1000))
            GLib.idle_add(self._on_transcription_done, token, text, err, ms)

    def _on_transcription_done(self, token, text, err, ms):
        if self._shutting or token != self.ptt_token:
            self._clean_wav()
            return False
        self.transcribing = False
        if err:
            log(f"stt error: {err}")
            with self._lock:
                self.busy = False
            self.set_state("idle")
            self._show_bubble("No se detectó voz.", keep=False)
            return False
        if not text:
            log(f"stt {ms} ms: sin voz útil (filtrada)")
            with self._lock:
                self.busy = False
            self.set_state("idle")
            self._show_bubble("No se detectó voz.", keep=False)
            return False
        log(f"stt {ms} ms: {text[:120]}")
        self._show_bubble(text, keep=True)
        self.set_state("thinking")
        self.start_turn(text, keep_bubble=True, reserved=True)
        return False

    def trigger_stop(self):
        if self._shutting:
            return False
        self.ptt_token += 1
        self._wake_token += 1
        with self._lock:
            self.wake_paused = True
        self._wake_processing = False
        try:
            self.wake_engine.stop()
        except Exception:
            pass
        wproc = self.wake_stt_proc
        self.wake_stt_proc = None
        if wproc is not None:
            self._kill_proc(wproc, signal.SIGTERM, 0.5)
        self._clean_wake_wav()
        if self.recording or self._manual_active:
            self.recording = False
            self._manual_active = False
            with self._lock:
                self.busy = False
        if self.transcribing:
            self.transcribing = False
            with self._lock:
                self.busy = False
        self._clean_wav()
        try:
            STOP_FILE.touch()
        except Exception as exc:
            log(f"touch mcp_stop: {exc}")
        self.acp.cancel()
        self.set_state("stopped")
        self._clear_bubble()
        GLib.idle_add(self._sync_wake)
        if self.busy and self._cancel_watchdog is None:
            self._cancel_watchdog = GLib.timeout_add(1500, self._cancel_watchdog_cb)
        return False

    def _check_trigger(self):
        try:
            if TRIGGER.exists():
                try:
                    TRIGGER.unlink()
                except Exception:
                    pass
                self.trigger_stop()
        except Exception:
            pass
        return True

    def handle_socket_command(self, line):
        if not line:
            return {"ok": False, "error": "vacío"}
        cmd = ""
        text = ""
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except Exception:
                return {"ok": False, "error": "json inválido"}
            if not isinstance(obj, dict):
                return {"ok": False, "error": "json inválido"}
            cmd = str(obj.get("cmd") or obj.get("command") or obj.get("action") or "")
            text = obj.get("text") or obj.get("message") or obj.get("arg") or obj.get("value") or ""
            text = str(text)
        else:
            parts = line.split(None, 1)
            cmd = parts[0] if parts else ""
            text = parts[1].strip() if len(parts) > 1 else ""
        cmd = cmd.strip().lower().lstrip("/")
        if cmd == "ping":
            with self._lock:
                state_ok = (
                    self.state in ("idle", "waiting_question")
                    if self.mode == "conversational"
                    else self.state == "idle"
                )
                wake_active = bool(
                    self.wake_enabled and not self.wake_paused
                    and state_ok and not self.busy
                    and not self.recording and not self.transcribing
                    and not self._wake_processing
                    and self.wake_engine.is_running()
                )
                return {
                    "ok": True,
                    "cmd": "ping",
                    "state": self.state,
                    "session_id": self.session_id,
                    "busy": self.busy,
                    "last_response": self.last_response,
                    "model": self.model,
                    "acp_model": self.model,
                    "acp_reasoning": self.acp_reasoning,
                    "acp_variant": self.acp_variant,
                    "acp_mode": self.acp_mode,
                    "layer_shell": self.layer_shell,
                    "recording": self.recording,
                    "transcribing": self.transcribing,
                    "stt_backend": self.stt_backend,
                    "stt_model": (
                        self.or_stt_model if self.stt_backend == "openrouter"
                        else str(self.stt_model_path)
                    ),
                    "fallback_stt_model": str(self.stt_model_path),
                    "wake": wake_active,
                    "wake_enabled": bool(self.wake_enabled),
                    "wake_paused": bool(self.wake_paused),
                    "listen_mode": self.mode,
                    "whisper_server": bool(self.whisper_server_ready),
                }
        if cmd == "wake":
            arg = text.strip().lower()
            with self._lock:
                eff = bool(self.wake_enabled and not self.wake_paused)
            if arg in ("on", "1", "true", "enable", "activar"):
                desired = True
            elif arg in ("off", "0", "false", "disable", "silenciar"):
                desired = False
            elif arg in ("toggle", "switch", ""):
                desired = not eff
            else:
                return {"ok": False, "error": "uso: wake on|off|toggle"}
            with self._lock:
                self.wake_enabled = desired
                if desired:
                    self.wake_paused = False
            GLib.idle_add(self._sync_wake)
            return {
                "ok": True, "cmd": "wake", "wake": desired,
                "wake_enabled": desired, "session_id": self.session_id,
            }
        if cmd == "ptt":
            GLib.idle_add(self.toggle_ptt)
            return {"ok": True, "cmd": "ptt", "session_id": self.session_id}
        if cmd == "toggle":
            GLib.idle_add(self.toggle_entry)
            return {"ok": True, "cmd": "toggle", "session_id": self.session_id}
        if cmd == "stop":
            GLib.idle_add(self.trigger_stop)
            return {"ok": True, "cmd": "stop", "session_id": self.session_id}
        if cmd == "quit":
            GLib.timeout_add(50, self._deferred_shutdown)
            return {"ok": True, "cmd": "quit", "session_id": self.session_id}
        if cmd == "send":
            if not text.strip():
                return {"ok": False, "error": "falta texto"}
            with self._lock:
                if self.busy:
                    return {"ok": False, "error": "ocupado", "state": self.state}
            GLib.idle_add(self.start_turn, text)
            return {"ok": True, "cmd": "send", "session_id": self.session_id, "state": "thinking"}
        return {"ok": False, "error": "comando desconocido", "cmd": cmd}

    def _on_signal(self):
        self.shutdown()
        return False

    def _deferred_shutdown(self):
        self.shutdown()
        return False

    def _on_delete(self, *_):
        self.shutdown()
        return True

    def shutdown(self):
        if self._shutting:
            return
        self._shutting = True
        self.ptt_token += 1
        self._wake_token += 1
        self._wake_processing = False
        try:
            self.wake_engine.stop()
        except Exception:
            pass
        wproc = self.wake_stt_proc
        self.wake_stt_proc = None
        if wproc is not None:
            self._kill_proc(wproc, signal.SIGTERM, 0.5)
        self._clean_wake_wav()
        for tid in ("_trigger_id", "_bubble_timer", "_cancel_watchdog", "_rec_timeout"):
            val = getattr(self, tid, None)
            if val is not None:
                try:
                    GLib.source_remove(val)
                except Exception:
                    pass
                setattr(self, tid, None)
        self.recording = False
        self._manual_active = False
        self.transcribing = False
        for proc_attr in ("rec_proc", "stt_proc"):
            proc = getattr(self, proc_attr, None)
            if proc is not None:
                setattr(self, proc_attr, None)
                self._kill_proc(proc, signal.SIGTERM, 0.5)
        self._clean_wav()
        if self._socket_server is not None:
            try:
                self._socket_server.stop()
                self._socket_server.join(timeout=0.8)
            except Exception:
                pass
        self._stop_whisper_server()
        self.acp.close()
        for p in (SOCK_PATH,):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
            except Exception:
                pass
        try:
            shutil.rmtree(SHM_DIR, ignore_errors=True)
        except Exception:
            pass
        try:
            shutil.rmtree(HUD_SHM_DIR, ignore_errors=True)
        except Exception:
            pass
        try:
            Gtk.main_quit()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--stt-backend", choices=("openrouter", "local"),
                        default=DEFAULT_STT_BACKEND)
    parser.add_argument("--stt-model", default=None)
    parser.add_argument("--mode", choices=("conversational", "wake"),
                        default="conversational")
    parser.add_argument("--wake-word", default=None)
    parser.add_argument("--wake", dest="wake_on", action="store_true")
    parser.add_argument("--no-wake", dest="wake_on", action="store_false")
    parser.set_defaults(wake_on=None)
    parser.add_argument("--wake-wav", default=None, help=argparse.SUPPRESS)
    known, _unknown = parser.parse_known_args(sys.argv[1:])
    if known.stt_backend == "openrouter":
        or_model = (
            known.stt_model
            or os.environ.get("DESKTOP_LITE_OR_STT_MODEL")
            or DEFAULT_OR_STT_MODEL
        ).strip()
        model_path = resolve_stt_model(FALLBACK_STT_MODEL)
    else:
        or_model = DEFAULT_OR_STT_MODEL
        model_path = resolve_stt_model(known.stt_model)
    wake_enabled = True if known.wake_on is None else bool(known.wake_on)
    try:
        Gtk.init(sys.argv)
    except Exception:
        pass
    try:
        app = HudApp(
            stt_model_path=model_path,
            wake_enabled=wake_enabled,
            wake_wav=known.wake_wav,
            mode=known.mode,
            wake_word=known.wake_word,
            stt_backend=known.stt_backend,
            or_stt_model=or_model,
        )
    except Exception as exc:
        log(f"inicio: {exc}")
        return 1
    try:
        Gtk.main()
    finally:
        app.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
