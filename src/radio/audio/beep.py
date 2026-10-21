"""Единый писк нажатия: короткий WAV, играющий поверх эфира.

Писк не участвует в ducking/очереди объявлений: он запускается в отдельном
потоке и звучит поверх музыки (решение пользователя). Ошибки звука не
пробрасываются — писк необязательная обратная связь.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import List, Optional

from .. import tone
from .pacat import build_pacat_command, build_play_command, run_pipeline

log = logging.getLogger(__name__)


class BeepService:
    """Генерирует и проигрывает единый WAV-писк через ``ffmpeg | pacat``."""

    def __init__(
        self,
        latency_ms: Optional[int] = None,
        path: Optional[Path] = None,
    ) -> None:
        self.path = (
            Path(path)
            if path is not None
            else tone.default_cache_dir() / tone.BEEP_FILENAME
        )
        self.latency_ms = latency_ms
        self._wav_lock = threading.Lock()
        self._lock = threading.RLock()
        self._threads: List[threading.Thread] = []
        self._closed = False

    # --- состояние -------------------------------------------------------

    @property
    def active(self) -> bool:
        """True, пока хотя бы один фоновый писк ещё играет."""
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            return bool(self._threads)

    # --- WAV -------------------------------------------------------------

    def _ensure_wav(self) -> bool:
        """Создаёт WAV, если файла нет (или он пуст); ошибки не пробрасывает."""
        try:
            if self.path.is_file() and self.path.stat().st_size > 0:
                return True
        except OSError:
            pass
        with self._wav_lock:
            try:
                if self.path.is_file() and self.path.stat().st_size > 0:
                    return True
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tone.write_tone_wav(
                    self.path,
                    seconds=tone.BEEP_SECONDS,
                    freq=tone.BEEP_FREQ,
                    amplitude=tone.BEEP_AMPLITUDE,
                )
                return True
            except Exception as exc:  # noqa: BLE001 - звук не критичен
                log.debug("Писк: не удалось создать WAV %s: %s", self.path, exc)
                return False

    # --- воспроизведение -------------------------------------------------

    def play(self, volume: Optional[int] = None) -> None:
        """Блокирующе играет писк на громкости ``volume`` (кламп 0..100)."""
        if self._closed or not self._ensure_wav():
            return
        level = _clamp_volume(volume)
        try:
            ffmpeg_command = build_play_command(
                "ffmpeg",
                self.path,
                volume=level,
                duration=None,
                pad_ms=0,
            )
            pacat_command = build_pacat_command(self.latency_ms)
            run_pipeline(ffmpeg_command, pacat_command)
        except Exception as exc:  # noqa: BLE001 - писк не должен ронять сервис
            log.debug("Писк: не удалось воспроизвести: %s", exc)

    def start(self, volume: Optional[int] = None) -> None:
        """Запускает писк в фоне (не блокирует колбэк кнопки)."""
        with self._lock:
            if self._closed:
                return
            thread = threading.Thread(
                target=self._run, args=(volume,), name="beep", daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def _run(self, volume: Optional[int]) -> None:
        try:
            self.play(volume)
        except Exception as exc:  # noqa: BLE001 - писк не должен ронять поток
            log.debug("Писк: фоновая ошибка: %s", exc)
        finally:
            with self._lock:
                try:
                    self._threads.remove(threading.current_thread())
                except ValueError:
                    pass

    def stop(self) -> None:
        """Дожидается фоновых писков (внешний пайплайн прервать нельзя)."""
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=0.5)

    def close(self) -> None:
        """Останавливает фоновые писки и больше не запускает новые."""
        with self._lock:
            self._closed = True
        self.stop()


def _clamp_volume(volume: Optional[int]) -> Optional[int]:
    """Громкость писка 0..100 (``None`` остаётся ``None`` — без усиления)."""
    if volume is None:
        return None
    try:
        return max(0, min(100, int(volume)))
    except (TypeError, ValueError):
        return None
