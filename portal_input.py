#!/usr/bin/env python3
"""portal_input.py - RemoteDesktop v2 + ScreenCast persistence para KDE Plasma 6.8.4.

Uso:
    uv run python portal_input.py --test
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dbus_fast import BusType, MessageType, Variant
from dbus_fast.aio import MessageBus

TOKEN_PATH = Path.home() / ".config" / "desktop-lite" / "token.json"
STOP_FILE = Path("/tmp/mcp_stop")
PORTAL_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"

REMOTE_TYPES = 3  # KEYBOARD (1) | POINTER (2)
MONITOR_TYPE = 1


def unwrap(value):
    return value.value if isinstance(value, Variant) else value


def load_restore_token() -> str | None:
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
        token = data.get("restore_token")
        return token if isinstance(token, str) and token else None
    except Exception:
        return None


def save_restore_token(token: str, session_handle: str) -> None:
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


async def portal_request(bus: MessageBus, sender_token: str, handle_token: str,
                         call_coro, timeout: float = 600.0):
    request_path = (
        f"/org/freedesktop/portal/desktop/request/{sender_token}/{handle_token}"
    )
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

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
        raise RuntimeError("diálogo cancelado por el usuario")
    if response != 0:
        raise RuntimeError(f"portal respondió error {response}: {results}")
    return results


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    if STOP_FILE.exists():
        print("abortado: existe /tmp/mcp_stop")
        return 1

    bus = await MessageBus(bus_type=BusType.SESSION).connect()
    sender = bus.unique_name.lstrip(":").replace(".", "_")
    intro = await bus.introspect(PORTAL_NAME, PORTAL_PATH)
    portal = bus.get_proxy_object(PORTAL_NAME, PORTAL_PATH, intro)
    remote = portal.get_interface("org.freedesktop.portal.RemoteDesktop")
    screencast = portal.get_interface("org.freedesktop.portal.ScreenCast")

    restore_token = load_restore_token()
    session_handle: str | None = None

    try:
        # 1. CreateSession (RemoteDesktop es dueño de la sesión combinada).
        session_token = f"dl_sess_{uuid.uuid4().hex[:10]}"
        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        results = await portal_request(
            bus, sender, htok,
            lambda: remote.call_create_session({
                "handle_token": Variant("s", htok),
                "session_handle_token": Variant("s", session_token),
            }),
        )
        session_handle = results.get("session_handle") or (
            f"/org/freedesktop/portal/desktop/session/{sender}/{session_token}"
        )

        # 2. SelectDevices: persist_mode=2 y restore_token SOLO aquí.
        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        opts = {
            "handle_token": Variant("s", htok),
            "types": Variant("u", REMOTE_TYPES),
            "persist_mode": Variant("u", 2),
        }
        if restore_token:
            opts["restore_token"] = Variant("s", restore_token)
        await portal_request(
            bus, sender, htok,
            lambda: remote.call_select_devices(session_handle, opts),
        )

        # 3. SelectSources: monitor real (nunca Virtual), sin persistencia.
        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        await portal_request(
            bus, sender, htok,
            lambda: screencast.call_select_sources(session_handle, {
                "handle_token": Variant("s", htok),
                "types": Variant("u", MONITOR_TYPE),
                "multiple": Variant("b", False),
                "cursor_mode": Variant("u", 1),
            }),
        )

        # 4. Start RemoteDesktop: guardar el token inmediatamente al responder.
        #    El stream del monitor (ScreenCast.SelectSources) llega en esta
        #    misma respuesta; la sesión se inicia solo por RemoteDesktop.Start.
        htok = f"dl_req_{uuid.uuid4().hex[:10]}"
        results = await portal_request(
            bus, sender, htok,
            lambda: remote.call_start(session_handle, "", {
                "handle_token": Variant("s", htok),
            }),
        )
        new_token = results.get("restore_token")
        if isinstance(new_token, bytes):
            new_token = new_token.decode()
        if new_token:
            save_restore_token(new_token, session_handle)
        else:
            print("[aviso] Start no devolvió restore_token", file=sys.stderr)

        streams = results.get("streams") or []
        if not streams:
            raise RuntimeError("RemoteDesktop.Start no devolvió streams")

        if args.test:
            if importlib.util.find_spec("libei") is None:
                print("python-libei no disponible; usando NotifyPointerMotionAbsolute + NotifyPointerButton")
            else:
                print("python-libei detectado; usando fallback NotifyPointerMotionAbsolute + NotifyPointerButton")
            if STOP_FILE.exists():
                print("abortado: existe /tmp/mcp_stop")
                return 1
            stream_id = int(streams[0][0])
            await remote.call_notify_pointer_motion_absolute(
                session_handle, {}, stream_id, 960.0, 540.0
            )
            await asyncio.sleep(0.3)
            if STOP_FILE.exists():
                print("abortado: existe /tmp/mcp_stop")
                return 1
            await remote.call_notify_pointer_button(session_handle, {}, 0x110, 1)
            await remote.call_notify_pointer_button(session_handle, {}, 0x110, 0)
            print("OK")
        else:
            print("Sesión iniciada; restore_token guardado")

        return 0
    finally:
        if session_handle:
            try:
                sess_intro = await bus.introspect(PORTAL_NAME, session_handle)
                sess_obj = bus.get_proxy_object(PORTAL_NAME, session_handle, sess_intro)
                sess_iface = sess_obj.get_interface("org.freedesktop.portal.Session")
                await sess_iface.call_close()
            except Exception as exc:
                print(f"[aviso] cerrando sesión: {exc}", file=sys.stderr)
        bus.disconnect()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
