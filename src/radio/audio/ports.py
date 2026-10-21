"""Протоколы аудио-движков (используются на следующей стадии)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class SamplePlayer(Protocol):
    def play(
        self,
        path: Path,
        *,
        volume: int | None = None,
        duration: float | None = None,
    ) -> bool: ...


class MusicTransport(Protocol):
    def status(self) -> dict: ...

    def pause(self) -> None: ...

    def play(self) -> None: ...
