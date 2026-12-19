#!/usr/bin/env python3
"""atspi_tree.py - Árbol AT-SPI2 compacto vía D-Bus (solo dbus-fast + stdlib)."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field

from dbus_fast import BusType
from dbus_fast.aio import MessageBus

# Índices verificados con libatspi/pyatspi del sistema (Atspi-2.0.typelib):
# INVALID=0 ACTIVE=1 ARMED=2 BUSY=3 CHECKED=4 ... ENABLED=8 FOCUSABLE=11
# FOCUSED=12 ... SENSITIVE=24 SHOWING=25 ... VISIBLE=30
STATE_ACTIVE = 1
STATE_ENABLED = 8
STATE_FOCUSED = 12
STATE_SENSITIVE = 24
STATE_SHOWING = 25
STATE_VISIBLE = 30

SCREEN_W = 1920
SCREEN_H = 1080

# GetRole() numérico -> nombre canónico (verificado contra pyatspi/libatspi).
ROLE_BY_ID = {
    2: "alert",
    7: "check box",
    8: "check box",
    9: "color chooser",
    11: "combo box",
    16: "dialog",
    19: "file chooser",
    23: "frame",
    32: "list item",
    35: "menu item",
    37: "page tab",
    40: "password text",
    43: "push button",
    44: "radio button",
    45: "radio button",
    51: "slider",
    61: "text",
    62: "toggle button",
    69: "window",
    79: "entry",
    88: "link",
    95: "document web",
    129: "push button",  # Qt "button menu"
}
PREFIX_BY_ROLE = {
    "push button": "b",
    "toggle button": "b",
    "check box": "c",
    "radio button": "c",
    "entry": "t",
    "password text": "t",
    "text": "t",
    "combo box": "t",
    "link": "l",
    "page tab": "l",
    "menu item": "m",
    "list item": "m",
    "slider": "e",
    "document web": "e",
}
WINDOW_ROLES = {"frame", "window", "dialog", "alert", "file chooser", "color chooser"}


def has_state(states, index: int) -> bool:
    word = index // 32
    return len(states) > word and bool(states[word] & (1 << (index % 32)))


def clean_text(value, limit: int = 60) -> str:
    if not value:
        return ""
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = text[:limit]
    return text


@dataclass
class TreeState:
    max_depth: int
    max_nodes: int
    max_items: int
    nodes_read: int = 0
    truncated: bool = False
    stopped: bool = False
    items: list[dict] = field(default_factory=list)
    seen: set[tuple[str, str]] = field(default_factory=set)


class AtspiTree:
    def __init__(self, window_filter: str | None, args, t0: float):
        self.window_filter = window_filter.lower() if window_filter else None
        self.args = args
        self.t0 = t0
        self.state = TreeState(args.max_depth, args.max_nodes, args.max_items)
        self.sem = asyncio.Semaphore(64)
        self.sess_bus: MessageBus | None = None
        self.a11y_bus: MessageBus | None = None
        self.intro = None
        self.window_title = ""

    async def connect(self) -> None:
        self.sess_bus = await MessageBus(bus_type=BusType.SESSION).connect()
        intro = await self.sess_bus.introspect("org.a11y.Bus", "/org/a11y/bus")
        obj = self.sess_bus.get_proxy_object("org.a11y.Bus", "/org/a11y/bus", intro)
        address = await obj.get_interface("org.a11y.Bus").call_get_address()
        if not address:
            raise RuntimeError("AT-SPI bus sin dirección")
        self.a11y_bus = await MessageBus(bus_address=address).connect()
        self.intro = await self.a11y_bus.introspect(
            "org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root"
        )

    def _accessible(self, bus_name: str, path: str):
        obj = self.a11y_bus.get_proxy_object(bus_name, path, self.intro)
        return (
            obj.get_interface("org.a11y.atspi.Accessible"),
            obj.get_interface("org.a11y.atspi.Component"),
        )

    async def _windows(self) -> list[dict]:
        root_obj = self.a11y_bus.get_proxy_object(
            "org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root", self.intro
        )
        root = root_obj.get_interface("org.a11y.atspi.Accessible")
        apps = await root.call_get_children()

        async def app_children(ref):
            bus_name, path = ref[0], ref[1]
            try:
                acc, _ = self._accessible(bus_name, path)
                kids = await acc.call_get_children()
                return bus_name, kids
            except Exception:
                return bus_name, []

        app_results = await asyncio.gather(
            *(app_children(ref) for ref in apps), return_exceptions=True
        )
        window_refs: list[tuple[str, str]] = []
        for result in app_results:
            if isinstance(result, Exception):
                continue
            bus_name, kids = result
            for kb, kp in kids:
                window_refs.append((kb or bus_name, kp))

        async def window_meta(ref):
            bus_name, path = ref
            try:
                acc, _ = self._accessible(bus_name, path)
                name, role_id, states = await asyncio.gather(
                    acc.get_name(),
                    acc.call_get_role(),
                    acc.call_get_state(),
                    return_exceptions=True,
                )
                if isinstance(name, Exception):
                    name = ""
                if isinstance(role_id, Exception):
                    role_id = -1
                if isinstance(states, Exception):
                    states = []
                return {
                    "bus": bus_name,
                    "path": path,
                    "title": clean_text(name, 200) or "",
                    "role": ROLE_BY_ID.get(role_id, f"role{role_id}"),
                    "states": states,
                }
            except Exception:
                return None

        metas = await asyncio.gather(*(window_meta(ref) for ref in window_refs))
        windows = []
        for meta in metas:
            if not meta:
                continue
            if meta["role"] and meta["role"] not in WINDOW_ROLES:
                continue
            windows.append(meta)
        return windows

    def _choose_windows(self, windows: list[dict]) -> list[dict]:
        if self.window_filter is not None:
            matches = [w for w in windows if self.window_filter in w["title"].lower()]
            matches.sort(key=lambda w: not has_state(w["states"], STATE_ACTIVE))
            return matches
        active = [w for w in windows if has_state(w["states"], STATE_ACTIVE)]
        others = [w for w in windows if w not in active]
        # Preferir ventanas visibles/con título antes que frames auxiliares vacíos.
        others.sort(
            key=lambda w: (
                not has_state(w["states"], STATE_SHOWING)
                or not has_state(w["states"], STATE_VISIBLE),
                not bool(w["title"]),
            )
        )
        return active + others

    async def _visit(self, bus_name: str, path: str, depth: int, root: bool = False) -> None:
        st = self.state
        if st.stopped:
            return
        if (bus_name, path) in st.seen:
            return
        if st.nodes_read >= st.max_nodes:
            st.truncated = True
            st.stopped = True
            return
        st.seen.add((bus_name, path))
        st.nodes_read += 1

        try:
            acc, comp = self._accessible(bus_name, path)
        except Exception:
            return

        async with self.sem:
            results = await asyncio.gather(
                acc.get_name(),
                acc.get_description(),
                acc.call_get_role(),
                acc.call_get_state(),
                comp.call_get_extents(0),
                acc.call_get_children(),
                return_exceptions=True,
            )
        name, desc, role_id, states, extents, children = results
        if isinstance(name, Exception):
            name = ""
        if isinstance(desc, Exception):
            desc = ""
        if isinstance(role_id, Exception):
            role_id = -1
        role = ROLE_BY_ID.get(role_id, "")
        if isinstance(states, Exception):
            states = []
        if isinstance(extents, Exception):
            extents = None
        if isinstance(children, Exception):
            children = []

        showing = has_state(states, STATE_SHOWING)
        visible = has_state(states, STATE_VISIBLE)
        is_visible = showing and visible
        if not root and not (showing or visible):
            return

        if is_visible and role in PREFIX_BY_ROLE and extents:
            try:
                x, y, w, h = (int(v) for v in extents)
            except Exception:
                x = y = w = h = 0
            text = clean_text(name) or clean_text(desc)
            if (
                text
                and w > 0
                and h > 0
                and x >= 0
                and y >= 0
                and x < SCREEN_W
                and y < SCREEN_H
            ):
                if len(st.items) >= st.max_items:
                    st.truncated = True
                    st.stopped = True
                    return
                st.items.append(
                    {
                        "role": role,
                        "text": text,
                        "x": x,
                        "y": y,
                        "w": w,
                        "h": h,
                    }
                )
                if len(st.items) >= st.max_items:
                    st.truncated = True
                    st.stopped = True
                    return

        if not children:
            return
        if depth >= st.max_depth:
            st.truncated = True
            return
        if st.stopped:
            return

        tasks = []
        for ref in children:
            cb, cp = ref[0] or bus_name, ref[1]
            tasks.append(self._visit(cb, cp, depth + 1))
        await asyncio.gather(*tasks)

    async def run(self) -> None:
        windows = await self._windows()
        if not windows:
            return
        candidates = self._choose_windows(windows)
        for win in candidates:
            if self.state.stopped:
                break
            self.state.items.clear()
            self.window_title = win["title"]
            await self._visit(win["bus"], win["path"], 0, root=True)
            if self.state.items:
                break

    def close(self) -> None:
        for bus in (self.a11y_bus, self.sess_bus):
            if bus is not None:
                try:
                    bus.disconnect()
                except Exception:
                    pass

    def final_output(self) -> tuple[dict, list[str]]:
        # Orden estable de lectura y asignación de ids por prefijo.
        items = sorted(self.state.items, key=lambda it: (it["y"], it["x"], it["w"], it["h"]))
        counters: dict[str, int] = {}
        out_items = []
        lines = []
        for item in items:
            prefix = PREFIX_BY_ROLE.get(item["role"], "e")
            counters[prefix] = counters.get(prefix, 0) + 1
            ident = f"{prefix}{counters[prefix]}"
            out_item = {"id": ident, "prefix": prefix, **item}
            out_items.append(out_item)
            lines.append(
                f"{ident}|{item['role']}|{item['text']}|"
                f"{item['x']},{item['y']},{item['w']},{item['h']}"
            )
        ms = int(round((time.perf_counter() - self.t0) * 1000))
        result = {
            "window": self.window_title,
            "nodes_read": self.state.nodes_read,
            "ms": ms,
            "truncated": self.state.truncated,
            "items": out_items,
        }
        return result, lines


async def run_with_timeout(parser: AtspiTree, timeout: float) -> None:
    try:
        await asyncio.wait_for(parser.run(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        parser.state.truncated = True
    except Exception:
        # Fallo limpio: el caller pasará a captura visual.
        parser.state.truncated = False


def main() -> int:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(description="Árbol AT-SPI2 compacto")
    ap.add_argument("--window", default=None, help="Subcadena del título de ventana")
    ap.add_argument("--json", action="store_true", help="Salida JSON")
    ap.add_argument("--max-depth", type=int, default=14)
    ap.add_argument("--max-nodes", type=int, default=2500)
    ap.add_argument("--max-items", type=int, default=120)
    ap.add_argument("--timeout", type=float, default=2.0)
    args = ap.parse_args()

    tree = AtspiTree(args.window, args, t0)
    try:
        try:
            asyncio.run(_async_main(tree, args))
        except Exception:
            pass
    finally:
        tree.close()

    result, lines = tree.final_output()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        title = result["window"] or "(sin ventana)"
        print(
            f"#win: {title} | nodos_leidos:{result['nodes_read']} | "
            f"ms:{result['ms']} | truncado:{1 if result['truncated'] else 0}"
        )
        for line in lines:
            print(line)
    return 0


async def _async_main(tree: AtspiTree, args) -> None:
    try:
        await asyncio.wait_for(tree.connect(), timeout=min(args.timeout, 1.0))
    except Exception:
        return
    await run_with_timeout(tree, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
