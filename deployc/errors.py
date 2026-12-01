"""Error types with stable process exit codes."""

from __future__ import annotations

from typing import Any, Iterable


class DeploycError(Exception):
    """Base class for all expected deployc failures."""

    exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        file: str | None = None,
        line: int | None = None,
        col: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.file = file
        self.line = line
        self.col = col
        self.details = details or {}
        super().__init__(self.render())

    def location(self) -> str:
        if self.file is None:
            return ""
        if self.line is None:
            return self.file
        if self.col is None:
            return f"{self.file}:{self.line}"
        return f"{self.file}:{self.line}:{self.col}"

    def render(self) -> str:
        loc = self.location()
        prefix = f"{loc}: " if loc else ""
        return f"{prefix}{self.message}"


class InputError(DeploycError):
    """The template, overlay, or ledger is not usable as given."""

    exit_code = 2


class ConflictError(DeploycError):
    """A strict-policy render stopped because conflicts need a decision."""

    exit_code = 2

    def __init__(self, conflicts: Iterable[dict[str, Any]], message: str | None = None) -> None:
        self.conflicts = list(conflicts)
        if message is None:
            paths = ", ".join(sorted({c["path"] for c in self.conflicts})) or "<none>"
            message = f"{len(self.conflicts)} merge conflict(s) under strict policy: {paths}"
        super().__init__(message, details={"conflicts": self.conflicts})


class StoreError(DeploycError):
    """The artifact/release ledger is missing or inconsistent."""

    exit_code = 2


class TargetError(DeploycError):
    """The deployment target rejected a request or could not be reached."""

    exit_code = 5


class VerificationError(DeploycError):
    """Readback from the deployment target does not match the preview."""

    exit_code = 4

    def __init__(self, message: str, *, report: dict[str, Any] | None = None) -> None:
        self.report = report or {}
        super().__init__(message, details={"report": self.report})
