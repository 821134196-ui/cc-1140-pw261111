"""HTTP client for the deployment target, plus readback verification."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .errors import TargetError, VerificationError
from .model import diff_trees, tree_sha


@dataclass
class TargetResponse:
    status: int
    payload: dict[str, Any]


class TargetClient:
    def __init__(self, base_url: str, *, token: str | None = None, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None) -> TargetResponse:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, sort_keys=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read() or b"{}")
                return TargetResponse(status=response.status, payload=payload)
        except HTTPError as exc:
            raw = exc.read() or b"{}"
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": {"code": "http_error", "message": raw.decode("utf-8", "replace")}}
            return TargetResponse(status=exc.code, payload=payload)
        except URLError as exc:
            raise TargetError(
                f"cannot reach deployment target {self.base_url}: {exc.reason}"
            ) from None

    def health(self) -> dict[str, Any]:
        response = self._request("GET", "/v1/health")
        if response.status != 200:
            raise TargetError(_message(response))
        return response.payload

    def deploy(
        self,
        *,
        env: str,
        config: dict[str, Any],
        release: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"env": env, "config": config}
        if release is not None:
            body["release"] = release
        if expected_sha256 is not None:
            body["expected_sha256"] = expected_sha256
        response = self._request("POST", "/v1/deploy", body)
        if response.status != 200:
            raise TargetError(_message(response))
        return response.payload

    def readback(self, env: str) -> dict[str, Any]:
        response = self._request("GET", f"/v1/envs/{env}")
        if response.status != 200:
            raise TargetError(_message(response))
        return response.payload

    def envs(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/v1/envs")
        if response.status != 200:
            raise TargetError(_message(response))
        return response.payload["envs"]

    def history(self, env: str) -> list[dict[str, Any]]:
        response = self._request("GET", f"/v1/history/{env}")
        if response.status != 200:
            raise TargetError(_message(response))
        return response.payload["history"]

    def reset(self) -> None:
        response = self._request("POST", "/v1/reset")
        if response.status != 200:
            raise TargetError(_message(response))


@dataclass
class VerificationReport:
    env: str
    release: str
    artifact: str
    preview_sha256: str
    deployed_sha256: str | None
    readback_sha256: str
    recomputed_sha256: str
    config_matches: bool
    release_matches: bool
    diff: list[dict[str, Any]]

    @property
    def ok(self) -> bool:
        return (
            self.config_matches
            and self.release_matches
            and self.preview_sha256 == self.readback_sha256
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "env": self.env,
            "release": self.release,
            "artifact": self.artifact,
            "preview_sha256": self.preview_sha256,
            "deployed_sha256": self.deployed_sha256,
            "readback_sha256": self.readback_sha256,
            "recomputed_sha256": self.recomputed_sha256,
            "config_matches": self.config_matches,
            "release_matches": self.release_matches,
            "diff": self.diff,
        }

    def to_human(self) -> str:
        lines = [
            f"env {self.env}  release {self.release}  artifact {self.artifact}",
            f"  preview  sha256 {self.preview_sha256}",
            f"  deployed sha256 {self.deployed_sha256}",
            f"  readback sha256 {self.readback_sha256}  (target-recomputed {self.recomputed_sha256})",
        ]
        if self.ok:
            lines.append("  RESULT: preview and effective config are IDENTICAL")
        else:
            lines.append("  RESULT: MISMATCH")
            for change in self.diff:
                lines.append(f"    {change}")
        return "\n".join(lines)


def verify_readback(
    client: TargetClient,
    *,
    env: str,
    expected_config: dict[str, Any],
    expected_sha256: str,
    release: str,
    artifact: str,
    deployed_sha256: str | None = None,
    retries: int = 0,
    retry_delay: float = 0.2,
) -> VerificationReport:
    """Fetch the target's effective config and prove it equals the preview.

    The target recomputes the SHA from its own stored document on readback;
    we also recompute it locally from the returned config so a compromised or
    buggy target cannot simply echo a matching hash.
    """
    attempts = retries + 1
    last_error: Exception | None = None
    readback: dict[str, Any] | None = None
    for attempt in range(attempts):
        try:
            readback = client.readback(env)
            break
        except TargetError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                raise
            time.sleep(retry_delay)
    if readback is None:  # pragma: no cover
        raise TargetError(str(last_error))

    readback_sha = readback.get("sha256")
    config = readback.get("config")
    if not isinstance(config, dict):
        raise VerificationError(
            f"target readback for {env!r} did not include a config document",
            report={"payload": readback},
        )
    recomputed = tree_sha(config)
    diff = diff_trees(expected_config, config)
    report = VerificationReport(
        env=env,
        release=release,
        artifact=artifact,
        preview_sha256=expected_sha256,
        deployed_sha256=deployed_sha256 or readback.get("deployed_sha256"),
        readback_sha256=readback_sha if isinstance(readback_sha, str) else "",
        recomputed_sha256=recomputed,
        config_matches=not diff,
        release_matches=readback.get("release") == release,
        diff=diff,
    )
    if not report.ok:
        raise VerificationError(
            f"readback for {env!r} release {release} does not match the preview",
            report=report.to_dict(),
        )
    return report


def _message(response: TargetResponse) -> str:
    error = response.payload.get("error") if isinstance(response.payload, dict) else None
    if isinstance(error, dict):
        return f"{error.get('code', 'error')}: {error.get('message', '')}".strip()
    return f"target returned HTTP {response.status}"
