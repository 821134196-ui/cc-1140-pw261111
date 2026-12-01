"""A standard-library HTTP deployment target.

The target is deliberately independent of the compiler's merge logic: it
accepts a config document, stores it under an environment, and on *every*
readback recomputes the canonical SHA-256 from the stored document.  That
makes readback a genuine proof of what is effective, not an echo of what
the client claimed.

Endpoints:

    GET  /v1/health
    POST /v1/deploy         {"env", "config", "release", "expected_sha256"?}
    GET  /v1/envs/<env>     readback: config + server-recomputed SHA
    GET  /v1/envs
    GET  /v1/history/<env>
    POST /v1/reset          (test/demo convenience, clears state)

``expected_sha256`` is optional and, when given, is *verified before* the
deploy is stored: a client cannot deploy something whose hash differs from
its preview.  Persistent state lives in a JSON file so the target survives
process restarts; writes are atomic.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse


def canonical_bytes(tree: Any) -> bytes:
    return json.dumps(
        tree, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def tree_sha(tree: Any) -> str:
    return hashlib.sha256(canonical_bytes(tree)).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class _State:
    """Thread-safe state for one target instance."""

    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {"envs": {}, "history": {}}
        if self.path and self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))

    def _persist(self) -> None:
        if not self.path:
            return
        payload = json.dumps(self.data, sort_keys=True, indent=2) + "\n"
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def deploy(
        self, env: str, config: Any, release: str | None, expected: str | None
    ) -> dict[str, Any]:
        computed = tree_sha(config)
        with self.lock:
            current = self.data["envs"].get(env)
            if current and release and current.get("release") == release:
                raise ValueError(f"release {release} is already live on {env}")
            if expected is not None and expected != computed:
                raise _ShaMismatch(
                    f"expected {expected[:16]} but the submitted config hashes to "
                    f"{computed[:16]}"
                )
            entry = {
                "env": env,
                "release": release,
                "config": config,
                "sha256": computed,
                "deployed_at": _now(),
                "previous_sha256": current["sha256"] if current else None,
            }
            self.data["envs"][env] = entry
            self.data["history"].setdefault(env, []).append(
                {
                    "at": entry["deployed_at"],
                    "action": "deploy",
                    "release": release,
                    "sha256": computed,
                    "previous_sha256": entry["previous_sha256"],
                }
            )
            self._persist()
            return entry

    def readback(self, env: str) -> dict[str, Any]:
        with self.lock:
            entry = self.data["envs"].get(env)
            if entry is None:
                raise KeyError(env)
            # Recompute from the *stored* document every time.
            computed = tree_sha(entry["config"])
            out = dict(entry)
            out["sha256"] = computed
            out["verified_at"] = _now()
            out["server_recomputed"] = True
            return out

    def envs(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                {
                    "env": env,
                    "release": entry.get("release"),
                    "sha256": tree_sha(entry["config"]),
                    "deployed_at": entry.get("deployed_at"),
                }
                for env, entry in sorted(self.data["envs"].items())
            ]

    def history(self, env: str) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.data["history"].get(env, []))

    def reset(self) -> None:
        with self.lock:
            self.data = {"envs": {}, "history": {}}
            self._persist()


class _ShaMismatch(ValueError):
    pass


def _make_handler(state: _State, token: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "deployc-target/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if getattr(self.server, "quiet", False):
                return
            super().log_message(format, *args)

        # -- helpers -----------------------------------------------------

        def _send(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, code: str, message: str, **extra: Any) -> None:
            self._send(status, {"error": {"code": code, "message": message, **extra}})

        def _authorized(self) -> bool:
            if token is None:
                return True
            header = self.headers.get("Authorization", "")
            return header == f"Bearer {token}"

        def _body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                return json.loads(raw or b"null")
            except json.JSONDecodeError as exc:
                raise ValueError(f"request body is not JSON: {exc}") from None

        def _route(self, method: str) -> None:
            if not self._authorized():
                self._error(401, "unauthorized", "missing or invalid bearer token")
                return
            parsed = urlparse(self.path)
            parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]

            if method == "GET" and parts == ["v1", "health"]:
                self._send(200, {"ok": True, "service": "deployc-target", "time": _now()})
                return
            if method == "GET" and parts == ["v1", "envs"]:
                self._send(200, {"envs": state.envs()})
                return
            if method == "POST" and parts == ["v1", "reset"]:
                state.reset()
                self._send(200, {"ok": True, "reset": True})
                return
            if method == "POST" and parts == ["v1", "deploy"]:
                self._deploy(parsed)
                return
            if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "envs"]:
                self._readback(parts[2])
                return
            if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "history"]:
                self._send(200, {"env": parts[2], "history": state.history(parts[2])})
                return
            self._error(404, "not_found", f"no route for {method} {parsed.path}")

        def _deploy(self, parsed) -> None:
            try:
                body = self._body()
            except ValueError as exc:
                self._error(400, "bad_request", str(exc))
                return
            if not isinstance(body, dict):
                self._error(400, "bad_request", "body must be a JSON object")
                return
            env = body.get("env")
            if not isinstance(env, str) or not env:
                self._error(400, "bad_request", "missing or invalid 'env'")
                return
            if "config" not in body or not isinstance(body["config"], dict):
                self._error(400, "bad_request", "missing or invalid 'config'")
                return
            release = body.get("release")
            if release is not None and not isinstance(release, str):
                self._error(400, "bad_request", "'release' must be a string")
                return
            expected = body.get("expected_sha256")
            if expected is not None and not isinstance(expected, str):
                self._error(400, "bad_request", "'expected_sha256' must be a string")
                return
            try:
                entry = state.deploy(env, body["config"], release, expected)
            except _ShaMismatch as exc:
                self._error(409, "sha_mismatch", str(exc))
                return
            except ValueError as exc:
                self._error(409, "conflict", str(exc))
                return
            computed = entry["sha256"]
            self._send(200, {
                "ok": True,
                "env": env,
                "release": release,
                "sha256": computed,
                "config": entry["config"],
                "deployed_at": entry["deployed_at"],
            })

        def _readback(self, env: str) -> None:
            try:
                entry = state.readback(env)
            except KeyError:
                self._error(404, "unknown_env", f"environment {env!r} has no deployed config")
                return
            self._send(200, entry)

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._route("GET")
            except Exception as exc:  # pragma: no cover - defensive
                self._error(500, "internal", f"{type(exc).__name__}: {exc}")

        def do_POST(self) -> None:  # noqa: N802
            try:
                self._route("POST")
            except Exception as exc:  # pragma: no cover - defensive
                self._error(500, "internal", f"{type(exc).__name__}: {exc}")

    return Handler


@dataclass
class TargetServer:
    host: str = "127.0.0.1"
    port: int = 0
    state_path: str | None = None
    token: str | None = None
    quiet: bool = True

    _server: ThreadingHTTPServer | None = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)

    def start(self) -> "TargetServer":
        state = _State(self.state_path)
        handler = _make_handler(state, self.token)
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.quiet = self.quiet  # type: ignore[attr-defined]
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="deployc-target", daemon=True
        )
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._server = None
        self._thread = None

    def __enter__(self) -> "TargetServer":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="deployc deployment target")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--state", default=None, help="JSON state file (default: in-memory)")
    parser.add_argument("--token", default=os.environ.get("DEPLOYC_TOKEN"))
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    server = TargetServer(
        host=args.host, port=args.port, state_path=args.state, token=args.token, quiet=args.quiet
    )
    server.start()
    print(f"deployc target listening on {server.url}", flush=True)
    try:
        if server._thread is not None:
            server._thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
