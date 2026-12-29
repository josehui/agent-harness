"""HTTP handler for `harness dash`: read-only GETs + guarded POST /api/action/{name}.

POST check order: 404 unknown action → 403 Host → 403 Origin → 403 token → 400 body → 429 rate → run.
404/403/400 don't use the rate slot; anything that reaches `run` does (incl. 409 and failures).
"""

from __future__ import annotations

import gzip
import json
import secrets
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from harness import graph
from harness.config import load_runtime_config
from harness.dash import INDEX, Cache, actions, loop_log, sse_events
from harness.dash.looplog import waste_from_log, waste_table

GZIP_MIN = 1024  # smaller bodies aren't worth a gzip header


def gzip_ok(accept: str) -> bool:
    """`Accept-Encoding` lists gzip (or `*`) without `q=0`."""
    for part in accept.lower().split(","):
        enc, _, q = part.partition(";")
        if enc.strip() in ("gzip", "*"):
            q = q.strip().removeprefix("q=")
            return q.rstrip("0.") != "" if q else True  # "0", "0.0", "0.000" → refused
    return False


def task_detail(task_id: str, graph_path: Path | None = None) -> dict | None:
    """One task with every graph field (side panel); None if unknown."""
    return next((t for t in graph.load_all(graph_path)["tasks"] if t["id"] == task_id), None)


LOOPBACK = ("127.0.0.1", "localhost")
MAX_BODY = 4096
RATE_SECONDS = 5.0


class Gate:
    """Per-process token + 1-action-per-5s limit. `lock` is held from the rate check through the action."""

    def __init__(
        self, port: int, clock: Callable[[], float] = time.monotonic, tailnet_hosts: tuple[str, ...] = ()
    ) -> None:
        self.token = secrets.token_urlsafe(32)
        # host -> required Origin scheme: loopback is plain http; `tailscale serve` terminates TLS
        # and forwards the browser's Host (tailnet name, no port) with an https Origin.
        self.hosts = {f"{h}:{port}": "http" for h in LOOPBACK} | {h: "https" for h in tailnet_hosts}
        self.clock, self.lock, self.last = clock, threading.Lock(), float("-inf")

    def check(self, headers: Any) -> str | None:
        """403 reason, or None. Fail closed: missing Host/Origin/token is a refusal."""
        host = headers.get("Host") or ""
        if host not in self.hosts:
            return f"bad Host {host!r}"
        origin = headers.get("Origin") or ""
        if urlsplit(origin).netloc != host or urlsplit(origin).scheme != self.hosts[host]:
            return f"bad Origin {origin!r}"
        # bytes: compare_digest raises TypeError on non-ASCII str.
        if not secrets.compare_digest((headers.get("X-Harness-Token") or "").encode(), self.token.encode()):
            return "bad token"
        return None


def tailnet_hosts(runner: Callable[[list[str]], str]) -> tuple[str, ...]:
    """This machine's MagicDNS name (e.g. box.tailXXXX.ts.net), or () if tailscale is absent."""
    try:
        name = json.loads(runner(["tailscale", "status", "--json"]))["Self"]["DNSName"].rstrip(".")
    except Exception:  # noqa: BLE001 - no tailscale → loopback only (fail closed)
        return ()
    return (name,) if name else ()


def make_handler(
    cache: Cache,
    gate: Gate | None = None,
    runner: actions.Runner = actions.run,
    log: Path | None = None,
    graph_path: Path | None = None,
) -> type[BaseHTTPRequestHandler]:
    gate = gate or Gate(0)
    page = INDEX.read_text().replace("__HARNESS_TOKEN__", gate.token).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # quiet by default
            pass

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if len(body) >= GZIP_MIN and gzip_ok(self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, 6)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, body: dict) -> None:
            self._send(code, "application/json", json.dumps(body, default=str).encode())

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            if path == "/":
                self._send(200, "text/html; charset=utf-8", page)
            elif path == "/api/state":
                self._json(200, cache.state | {"hash": cache.hash})
            elif path == "/api/waste":  # computed by the poller (collect), like /api/state
                self._json(200, {"days": cache.state.get("waste", [])})
            elif path.startswith("/api/task/"):
                t = task_detail(unquote(path.removeprefix("/api/task/")), graph_path)
                if t is None:
                    self._json(404, {"error": "unknown task"})
                else:
                    self._json(200, t)
            elif path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    for frame in sse_events(cache):
                        self.wfile.write(frame.encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self._send(404, "text/plain", b"not found")

        def _refuse(self, code: int, name: str, why: str, args: dict | None = None) -> None:
            if log is not None:
                actions.audit(name, args or {}, f"refused: {why}", log)
            self._json(code, {"error": why})

        def do_POST(self) -> None:
            path = self.path.split("?")[0]
            name = path.removeprefix("/api/action/")
            if not path.startswith("/api/action/") or name not in actions.ACTIONS:
                return self._send(404, "text/plain", b"not found")
            if why := gate.check(self.headers):
                return self._refuse(403, name, why)
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= MAX_BODY:
                    raise ValueError(f"body over {MAX_BODY} bytes")
                args = actions.parse_args(name, json.loads(self.rfile.read(size) or b"{}"))
            except actions.Refused as r:
                return self._refuse(r.code, name, r.reason)
            except ValueError as e:  # bad Content-Length / JSON
                return self._refuse(400, name, f"bad body: {e}"[:200])
            if not gate.lock.acquire(blocking=False):
                return self._refuse(429, name, "another action is running", args)
            if gate.clock() - gate.last < RATE_SECONDS:
                gate.lock.release()  # before replying: a client acting on the reply must not find it held
                return self._refuse(429, name, f"rate limit: 1 action / {RATE_SECONDS:g} s", args)
            try:
                gate.last = gate.clock()
                code, res = actions.run_action(name, args, runner, log)
            finally:
                gate.lock.release()
            self._json(code, res)

    return Handler


if __name__ == "__main__":  # python3 -m harness.dash.server --waste [log] [days]: markdown table for a PR body
    if sys.argv[1:2] != ["--waste"]:
        sys.exit("usage: python3 -m harness.dash.server --waste [merge_loop.log] [days]")
    print(
        waste_table(
            waste_from_log(
                Path(sys.argv[2]) if len(sys.argv) > 2 else loop_log(load_runtime_config(graph.ROOT).project.name),
                int(sys.argv[3]) if len(sys.argv) > 3 else 7,
            )
        )
    )
