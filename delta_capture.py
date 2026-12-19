#!/usr/bin/env python3
"""delta_capture.py - Captura rápida KWin Wayland con recortes delta (RAM /dev/shm)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageChops

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

SHM_DIR = Path("/dev/shm/desktop-lite")
PREV_PATH = SHM_DIR / "prev.png"
RAW_PATH = SHM_DIR / "raw.png"
STOP_FILE = Path("/tmp/mcp_stop")
TOKEN_PATH = Path.home() / ".config" / "desktop-lite" / "token.json"
PORTAL_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREEN_W, SCREEN_H = 1920, 1080
THRESH_LUT = [0 if i < 12 else 255 for i in range(256)]


class StopRequested(Exception):
    pass


def check_stop() -> None:
    if STOP_FILE.exists():
        raise StopRequested()


def unwrap(value):
    return value.value if isinstance(value, Variant) else value


def fmt_num(v: float) -> str:
    s = f"{v:.3f}".rstrip("0")
    if s.endswith(".") or "." not in s:
        s += "0"
    return s


def save_atomic(img: Image.Image, path: Path, fmt: str) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if fmt == "jpeg":
        img.save(tmp, format="JPEG", quality=85)
    else:
        img.save(tmp, format="PNG", compress_level=3)
    os.replace(tmp, path)


def load_prev() -> Image.Image | None:
    try:
        with Image.open(PREV_PATH) as im:
            im.load()
            return im.convert("RGB")
    except Exception:
        return None


def gray_diff_pct(g1: Image.Image, g2: Image.Image) -> float:
    if g1.size != g2.size:
        return 100.0
    mask = ImageChops.difference(g1, g2).point(THRESH_LUT)
    changed = mask.histogram()[255]
    return changed * 100.0 / (g1.width * g1.height)


def compute_diff(cur: Image.Image, prev: Image.Image):
    if cur.size != prev.size:
        return (0, 0, cur.width, cur.height), 100.0
    cg = cur.convert("L")
    pg = prev.convert("L")
    mask = ImageChops.difference(cg, pg).point(THRESH_LUT)
    bbox = mask.getbbox()
    if not bbox:
        return None, 0.0
    changed = mask.histogram()[255]
    pct = changed * 100.0 / (cg.width * cg.height)
    return bbox, pct


def load_token() -> str | None:
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
        token = data.get("restore_token")
        return token if isinstance(token, str) and token else None
    except Exception:
        return None


def save_token(token: str, session_handle: str) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    payload = {
        "restore_token": token,
        "session_handle": session_handle,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = TOKEN_PATH.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, TOKEN_PATH)


async def portal_request(bus: MessageBus, sender: str, handle_token: str, call_coro, timeout: float = 120.0):
    request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"
    fut = asyncio.get_running_loop().create_future()

    def handler(msg):
        if (
            msg.message_type == MessageType.SIGNAL
            and msg.member == "Response"
            and msg.interface == "org.freedesktop.portal.Request"
            and msg.path == request_path
        ):
            if not fut.done():
                fut.set_result(msg.body)
            return True
        return False

    bus.add_message_handler(handler)
    try:
        await call_coro()
        body = await asyncio.wait_for(fut, timeout=timeout)
    finally:
        bus.remove_message_handler(handler)
    response = body[0]
    results = {k: unwrap(v) for k, v in (body[1] or {}).items()}
    if response == 1:
        raise RuntimeError("diálogo del portal cancelado")
    if response != 0:
        raise RuntimeError(f"portal respondió error {response}: {results}")
    return results


class PipeWireBackend:
    name = "pw"

    def __init__(self, args):
        self.args = args
        self.bus: MessageBus | None = None
        self.session_handle: str | None = None
        self.fd: int | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.reader_task: asyncio.Task | None = None
        self.width, self.height = SCREEN_W, SCREEN_H
        self._latest: bytes | None = None
        self._frame_no = 0
        self._last_returned = 0
        self._cond = asyncio.Condition()
        self._err: Exception | None = None

    async def start(self) -> None:
        self.bus = await MessageBus(bus_type=BusType.SESSION, negotiate_unix_fd=True).connect()
        sender = self.bus.unique_name.lstrip(":").replace(".", "_")
        intro = await self.bus.introspect(PORTAL_NAME, PORTAL_PATH)
        portal = self.bus.get_proxy_object(PORTAL_NAME, PORTAL_PATH, intro)
        remote = portal.get_interface("org.freedesktop.portal.RemoteDesktop")
        screencast = portal.get_interface("org.freedesktop.portal.ScreenCast")

        restore_token = load_token()
        session_token = f"dl_sess_{uuid.uuid4().hex[:10]}"
        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        results = await portal_request(
            self.bus, sender, htok,
            lambda: remote.call_create_session({
                "handle_token": Variant("s", htok),
                "session_handle_token": Variant("s", session_token),
            }),
        )
        self.session_handle = results.get("session_handle") or (
            f"/org/freedesktop/portal/desktop/session/{sender}/{session_token}"
        )

        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        opts = {
            "handle_token": Variant("s", htok),
            "types": Variant("u", 3),
            "persist_mode": Variant("u", 2),
        }
        if restore_token:
            opts["restore_token"] = Variant("s", restore_token)
        await portal_request(
            self.bus, sender, htok,
            lambda: remote.call_select_devices(self.session_handle, opts),
        )

        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        await portal_request(
            self.bus, sender, htok,
            lambda: screencast.call_select_sources(self.session_handle, {
                "handle_token": Variant("s", htok),
                "types": Variant("u", 1),
                "multiple": Variant("b", False),
                "cursor_mode": Variant("u", 1),
            }),
        )

        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        results = await portal_request(
            self.bus, sender, htok,
            lambda: remote.call_start(self.session_handle, "", {
                "handle_token": Variant("s", htok),
            }),
        )
        new_token = results.get("restore_token")
        if isinstance(new_token, bytes):
            new_token = new_token.decode()
        if new_token:
            save_token(new_token, self.session_handle)

        streams = results.get("streams") or []
        if not streams:
            raise RuntimeError("RemoteDesktop.Start sin streams")
        node_id = int(streams[0][0])
        props = streams[0][1] if len(streams[0]) > 1 else {}
        size = unwrap(props.get("size")) if isinstance(props, dict) else None
        if isinstance(size, (list, tuple)) and len(size) == 2:
            self.width, self.height = int(size[0]), int(size[1])

        self.fd = await screencast.call_open_pipe_wire_remote(self.session_handle, {})
        if not isinstance(self.fd, int):
            raise RuntimeError(f"OpenPipeWireRemote devolvió {self.fd!r}")

        pipeline = (
            f"pipewiresrc path={node_id} fd={self.fd} ! "
            "videoconvert ! video/x-raw,format=RGB ! fdsink fd=1"
        ).split()
        self.proc = await asyncio.create_subprocess_exec(
            "gst-launch-1.0", "-q", *pipeline,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=(self.fd,),
        )
        self._frame_bytes = self.width * self.height * 3
        self.reader_task = asyncio.create_task(self._reader())
        await self._wait_frame(1, timeout=3.0)
        self._last_returned = self._frame_no

    async def _reader(self) -> None:
        try:
            while True:
                data = await self.proc.stdout.readexactly(self._frame_bytes)
                async with self._cond:
                    self._latest = data
                    self._frame_no += 1
                    self._cond.notify_all()
        except Exception as exc:
            async with self._cond:
                self._err = exc
                self._cond.notify_all()

    async def _wait_frame(self, target: int, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        async with self._cond:
            while self._frame_no < target:
                if self._err is not None:
                    raise RuntimeError(f"pipewire/gst terminó: {self._err}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timeout esperando frame PipeWire")
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise TimeoutError("timeout esperando frame PipeWire")

    async def capture(self) -> Image.Image:
        target = self._last_returned + 1
        if self._frame_no < target:
            await self._wait_frame(target, timeout=2.0)
        data = self._latest
        self._last_returned = self._frame_no
        return Image.frombytes("RGB", (self.width, self.height), data)

    async def close(self) -> None:
        if self.reader_task:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except BaseException:
                pass
            self.reader_task = None
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=1.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                transport = self.proc._transport
                if transport is not None:
                    transport.close()
            except Exception:
                pass
            self.proc = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None
        if self.bus and self.session_handle:
            try:
                await asyncio.wait_for(
                    self.bus.call(Message(
                        destination=PORTAL_NAME,
                        path=self.session_handle,
                        interface="org.freedesktop.portal.Session",
                        member="Close",
                    )),
                    timeout=0.5,
                )
            except Exception:
                pass
        if self.bus:
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None


class KWinBackend:
    name = "kwin"

    def __init__(self, args):
        self.args = args
        self.bus: MessageBus | None = None

    async def start(self) -> None:
        self.bus = await MessageBus(bus_type=BusType.SESSION, negotiate_unix_fd=True).connect()
        intro = await self.bus.introspect("org.kde.KWin", "/org/kde/KWin/ScreenShot2")
        iface = next((i for i in intro.interfaces if i.name == "org.kde.KWin.ScreenShot2"), None)
        if not iface or not any(m.name == "CaptureWorkspace" for m in iface.methods):
            raise RuntimeError("KWin ScreenShot2 no disponible")
        await self.capture()

    @staticmethod
    def _read_all(fd: int) -> bytes:
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    async def capture(self) -> Image.Image:
        r, w = os.pipe()
        msg = Message(
            destination="org.kde.KWin",
            path="/org/kde/KWin/ScreenShot2",
            interface="org.kde.KWin.ScreenShot2",
            member="CaptureWorkspace",
            signature="a{sv}h",
            body=[{"include-cursor": Variant("b", False)}, 0],
            unix_fds=[w],
        )
        reader = asyncio.create_task(asyncio.to_thread(self._read_all, r))
        try:
            reply = await asyncio.wait_for(self.bus.call(msg), timeout=2.0)
            os.close(w)
            w = -1
            if reply.message_type == MessageType.ERROR:
                detail = reply.body[0] if reply.body else ""
                raise RuntimeError(f"ScreenShot2 rechazado: {reply.error_name}: {detail}")
            data = await asyncio.wait_for(reader, timeout=2.0)
        finally:
            if w >= 0:
                try:
                    os.close(w)
                except Exception:
                    pass
            try:
                os.close(r)
            except Exception:
                pass
            if not reader.done():
                reader.cancel()
        meta = {k: unwrap(v) for k, v in (reply.body[0] or {}).items()}
        width = int(meta.get("width", SCREEN_W))
        height = int(meta.get("height", SCREEN_H))
        stride = int(meta.get("stride", width * 4))
        kind = str(meta.get("type", "raw"))
        if kind != "raw":
            raise RuntimeError(f"ScreenShot2 formato no soportado: {kind}")
        rgba = Image.frombuffer("RGBA", (width, height), data, "raw", "RGBX", stride, 1)
        return rgba.convert("RGB")

    async def close(self) -> None:
        if self.bus:
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None


class SpectacleBackend:
    name = "spectacle"

    def __init__(self, args):
        self.args = args
        self.last_duration = 0.0

    async def start(self) -> None:
        if not shutil.which("spectacle"):
            raise RuntimeError("spectacle no instalado")
        SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)

    async def capture(self) -> Image.Image:
        t0 = time.perf_counter()
        try:
            RAW_PATH.unlink()
        except FileNotFoundError:
            pass
        proc = await asyncio.create_subprocess_exec(
            "spectacle", "-b", "-n", "-f", "-o", str(RAW_PATH),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 2.5
        img = None
        try:
            while time.monotonic() < deadline:
                if RAW_PATH.exists():
                    try:
                        size = RAW_PATH.stat().st_size
                        if size > 12:
                            with open(RAW_PATH, "rb") as fh:
                                fh.seek(-12, os.SEEK_END)
                                if b"IEND" in fh.read():
                                    with Image.open(RAW_PATH) as im:
                                        im.load()
                                        img = im.convert("RGB")
                                    break
                    except Exception:
                        pass
                await asyncio.sleep(0.02)
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                await proc.wait()
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        if img is None:
            raise RuntimeError("spectacle no generó PNG completo")
        self.last_duration = time.perf_counter() - t0
        return img

    async def close(self) -> None:
        pass


async def gst_pipewire_available() -> bool:
    if not shutil.which("gst-launch-1.0"):
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            "gst-inspect-1.0", "pipewiresrc",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        return proc.returncode == 0
    except Exception:
        return False


async def create_backend(args):
    if await gst_pipewire_available():
        backend = PipeWireBackend(args)
        try:
            await asyncio.wait_for(backend.start(), timeout=4.0)
            return backend
        except Exception as exc:
            print(f"[aviso] backend pw falló: {exc}", file=sys.stderr)
            await backend.close()
    backend = KWinBackend(args)
    try:
        await asyncio.wait_for(backend.start(), timeout=3.0)
        return backend
    except Exception as exc:
        print(f"[aviso] backend kwin falló: {exc}", file=sys.stderr)
        await backend.close()
    backend = SpectacleBackend(args)
    try:
        await backend.start()
        return backend
    except Exception:
        await backend.close()
        raise RuntimeError("sin backend de captura disponible")


def resize_if_needed(img: Image.Image, max_width: int = 1280):
    w, h = img.size
    if w > max_width:
        new_w = max_width
        new_h = max(1, int(round(h * new_w / w)))
        return img.resize((new_w, new_h), Image.Resampling.LANCZOS), w / new_w
    return img, 1.0


async def wait_stable(backend, args, prev_img: Image.Image | None):
    poll_s = max(args.poll_ms / 1000.0, 0.001)
    stable_s = max(args.stable_ms / 1000.0, 0.0)
    started = time.monotonic()
    deadline = started + max(args.timeout, 0.0)
    prev_gray = prev_img.convert("L") if prev_img is not None else None
    changed_seen = prev_img is None or not args.wait_change
    last_frame = None
    last_gray = None
    stable_since = None
    stable = False
    timed_out = False

    while True:
        check_stop()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        cap_start = time.perf_counter()
        try:
            frame = await asyncio.wait_for(backend.capture(), timeout=max(remaining, 0.05))
        except asyncio.TimeoutError:
            timed_out = True
            break
        cap_dur = time.perf_counter() - cap_start
        cur_gray = frame.convert("L")
        now = time.monotonic()

        if prev_gray is not None and args.wait_change and not changed_seen:
            if gray_diff_pct(cur_gray, prev_gray) >= args.min_diff_pct:
                changed_seen = True
                last_frame = frame
                last_gray = cur_gray
                stable_since = now
            last_frame = frame
        elif changed_seen:
            if last_gray is None:
                last_gray = cur_gray
                last_frame = frame
                stable_since = now
            else:
                pct = gray_diff_pct(cur_gray, last_gray)
                if pct >= args.min_diff_pct:
                    stable_since = now
                last_frame = frame
                last_gray = cur_gray
                if stable_since is not None and (now - stable_since) * 1000.0 >= stable_s * 1000.0:
                    stable = True
                    break

        sleep_s = poll_s
        if backend.name == "spectacle":
            sleep_s = max(sleep_s, cap_dur)
        elapsed = time.perf_counter() - cap_start
        to_sleep = sleep_s - elapsed
        if to_sleep > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            await asyncio.sleep(min(to_sleep, rem))

    if last_frame is None:
        try:
            last_frame = await asyncio.wait_for(backend.capture(), timeout=0.8)
        except Exception:
            pass
    return last_frame, stable, timed_out


def build_result(frame: Image.Image, prev_img, args):
    W, H = frame.size
    mode = args.mode
    diff_pct = 0.0
    out_img = None
    scale = 1.0

    if mode == "window":
        if not args.crop:
            raise ValueError("--mode window requiere --crop x,y,w,h")
        cx, cy, cw, ch = args.crop
        x0 = max(0, cx)
        y0 = max(0, cy)
        x1 = min(W, cx + cw)
        y1 = min(H, cy + ch)
        if x1 <= x0 or y1 <= y0:
            raise ValueError("--crop fuera de pantalla")
        box = (x0, y0, x1 - x0, y1 - y0)
        if prev_img is not None:
            _, diff_pct = compute_diff(frame, prev_img)
        crop = frame.crop((x0, y0, x1, y1))
        out_img, scale = resize_if_needed(crop)
        out_mode = "window"
        no_change = False
    elif mode == "full":
        box = (0, 0, W, H)
        if prev_img is not None:
            _, diff_pct = compute_diff(frame, prev_img)
        out_img, scale = resize_if_needed(frame)
        out_mode = "full"
        no_change = False
    elif mode == "delta":
        out_mode = "delta"
        no_change = False
        if prev_img is None:
            box = (0, 0, W, H)
            out_img, scale = resize_if_needed(frame)
            diff_pct = 100.0
            out_mode = "full"
        else:
            bbox, diff_pct = compute_diff(frame, prev_img)
            if bbox is None:
                box = (0, 0, 0, 0)
                diff_pct = 0.0
                no_change = True
            else:
                x0 = max(0, bbox[0] - 24)
                y0 = max(0, bbox[1] - 24)
                x1 = min(W, bbox[2] + 24)
                y1 = min(H, bbox[3] + 24)
                bw, bh = x1 - x0, y1 - y0
                if (bw * bh) / (W * H) > 0.60:
                    box = (0, 0, W, H)
                    out_img, scale = resize_if_needed(frame)
                    out_mode = "full"
                else:
                    box = (x0, y0, bw, bh)
                    crop = frame.crop((x0, y0, x1, y1))
                    out_img, scale = resize_if_needed(crop)
    else:
        raise ValueError(f"modo desconocido: {mode}")

    file_path = None
    if not no_change and out_img is not None:
        SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
        ext = "jpg" if args.fmt == "jpeg" else "png"
        file_path = SHM_DIR / f"latest.{ext}"
        save_atomic(out_img, file_path, args.fmt)
        if args.update_prev:
            save_atomic(frame, PREV_PATH, "png")
    return {
        "mode": out_mode,
        "box": box,
        "out_size": out_img.size if out_img is not None else (0, 0),
        "scale": scale,
        "diff_pct": diff_pct,
        "file": str(file_path) if file_path else None,
        "no_change": no_change,
    }


async def run_benchmark(args, t0: float) -> int:
    check_stop()
    backend = await create_backend(args)
    try:
        times = []
        for _ in range(5):
            check_stop()
            t1 = time.perf_counter()
            await backend.capture()
            times.append((time.perf_counter() - t1) * 1000.0)
        avg = sum(times) / len(times)
        total_ms = int(round((time.perf_counter() - t0) * 1000))
        if args.json:
            print(json.dumps({
                "backend": backend.name,
                "mode": "benchmark",
                "captures_ms": [round(x, 2) for x in times],
                "avg_ms": round(avg, 2),
                "ms": total_ms,
            }, ensure_ascii=False))
        else:
            caps = ",".join(f"{x:.1f}" for x in times)
            print(f"#backend:{backend.name} | mode:benchmark | captures_ms:{caps} | avg_ms:{avg:.1f}")
        return 0
    finally:
        await backend.close()


async def run_capture(args, t0: float) -> int:
    check_stop()
    SHM_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    backend = await create_backend(args)
    try:
        prev_img = load_prev()
        if args.wait_stable:
            frame, stable, timed_out = await wait_stable(backend, args, prev_img)
            if frame is None:
                raise RuntimeError("sin frame durante wait-stable")
        else:
            check_stop()
            frame = await backend.capture()
            stable = True
            timed_out = False
        check_stop()
        result = build_result(frame, prev_img, args)
        ms = int(round((time.perf_counter() - t0) * 1000))
        x, y, w, h = result["box"]
        ow, oh = result["out_size"]
        if args.json:
            print(json.dumps({
                "backend": backend.name,
                "mode": result["mode"],
                "box": {"x": x, "y": y, "w": w, "h": h},
                "out": {"w": ow, "h": oh},
                "scale": result["scale"],
                "diff_pct": round(result["diff_pct"], 3),
                "ms": ms,
                "file": result["file"],
                "stable": stable,
                "timed_out": timed_out,
            }, ensure_ascii=False))
        else:
            print(
                f"#backend:{backend.name} | mode:{result['mode']} | "
                f"box:{x},{y},{w},{h} | out:{ow}x{oh} | "
                f"scale:{fmt_num(result['scale'])} | "
                f"diff_pct:{fmt_num(result['diff_pct'])} | ms:{ms} | "
                f"file:{result['file'] or ''}"
            )
        return 0
    finally:
        await backend.close()


def parse_crop(value: str):
    try:
        parts = [int(p) for p in value.split(",")]
    except Exception:
        raise argparse.ArgumentTypeError("crop debe ser x,y,w,h")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("crop debe ser x,y,w,h")
    return tuple(parts)


def main() -> int:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(description="Captura delta rápida KWin Wayland")
    ap.add_argument("--mode", choices=("full", "delta", "window"), default="full")
    ap.add_argument("--crop", type=parse_crop, default=None)
    ap.add_argument("--fmt", choices=("png", "jpeg"), default="png")
    ap.add_argument("--update-prev", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--benchmark", action="store_true")
    ap.add_argument("--wait-stable", action="store_true")
    ap.add_argument("--wait-change", action="store_true")
    ap.add_argument("--poll-ms", type=int, default=60)
    ap.add_argument("--stable-ms", type=int, default=150)
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--min-diff-pct", type=float, default=0.05)
    args = ap.parse_args()

    try:
        check_stop()
        if args.benchmark:
            return asyncio.run(coro_wrapper(run_benchmark(args, t0)))
        return asyncio.run(coro_wrapper(run_capture(args, t0)))
    except StopRequested:
        print("abortado: existe /tmp/mcp_stop", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


async def coro_wrapper(coro):
    return await coro


if __name__ == "__main__":
    raise SystemExit(main())
