"""Browser-run interfaces and in-memory implementations for local use."""

from __future__ import annotations

import copy
import threading
import uuid
from typing import Any, Protocol

TERMINAL_RUN_STATUSES = frozenset({"placed", "dry_run_complete", "cancelled", "expired", "failed"})


def is_terminal_status(status: str | None) -> bool:
    return status in TERMINAL_RUN_STATUSES


class BrowserRunner(Protocol):
    def start(self, run_id: str, checkout_id: str, items: list[dict], dry_run: bool, guest: bool = False) -> None: ...


class RunStore(Protocol):
    def get(self, key: str) -> Any: ...

    def put(self, key: str, value: Any) -> None: ...

    def push_command(self, run_id: str, command: dict[str, Any]) -> None: ...


class MemoryRunStore:
    def __init__(self):
        self._values: dict[str, Any] = {}
        self._lock = threading.RLock()

    def get(self, key: str) -> Any:
        with self._lock:
            return copy.deepcopy(self._values.get(key))

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._values[key] = copy.deepcopy(value)

    def push_command(self, run_id: str, command: dict[str, Any]) -> None:
        with self._lock:
            key = f"{run_id}:cmd"
            commands = list(self._values.get(key, []))
            commands.append({**command, "command_id": command.get("command_id") or uuid.uuid4().hex})
            self._values[key] = commands

    def pop_commands(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._values.pop(f"{run_id}:cmd", []))


class MemoryBrowserRunner:
    def __init__(self):
        self.calls: list[tuple[str, str, list[dict], bool, bool]] = []

    def start(self, run_id: str, checkout_id: str, items: list[dict], dry_run: bool, guest: bool = False) -> None:
        self.calls.append((run_id, checkout_id, copy.deepcopy(items), dry_run, guest))
