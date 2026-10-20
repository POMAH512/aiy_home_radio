"""Тонкая обёртка над libvlc (``python-vlc``) для проигрывания сэмплов.

libvlc отдаёт событие ``MediaPlayerEndReached`` уже после РЕАЛЬНОГО конца
звука, поэтому сэмпл не нужно «дожимать» дренажом PulseAudio и страховочным
падом: ffmpeg-путь с ``apad`` остаётся резервом (см. :mod:`radio.tts`).

Модуль импортируется всегда: без ``python-vlc``/libvlc ``vlc = None``, а
:meth:`VlcSamplePlayer.available` возвращает ``False`` — вызывающий код
спокойно уходит на ffmpeg. В колбэках событий НИЧЕГО не трогаем плеер (только
``Event.set``): libvlc вызывает их из своего потока, и любой вызов API оттуда
может привести к дедлоку.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

try:  # libvlc есть только на Pi (пакет python-vlc ставится отдельно)
    import vlc
except Exception:  # noqa: BLE001 - модуль обязан импортироваться без libvlc
    vlc = None

log = logging.getLogger(__name__)

#: Аргументы инстанса libvlc: без видео, звук через PulseAudio, без спама в stderr.
_VLC_ARGS = ("--no-video", "--aout=pulse", "--quiet")


class VlcSamplePlayer:
    """Проигрывает один файл за вызов, ожидая событие конца libvlc."""

    def __init__(self) -> None:
        #: Причина недоступности (``None`` — плеер готов).
        self._error: Optional[str] = None
        self._instance = None
        self._player = None
        self._lock = threading.RLock()
        if vlc is None:
            self._error = "python-vlc/libvlc не установлены"
            log.warning("VLC: %s — сэмплы пойдут через ffmpeg", self._error)
            return
        try:
            self._instance = vlc.Instance(*_VLC_ARGS)
            if self._instance is None:
                raise RuntimeError("vlc.Instance вернул None")
            self._player = self._instance.media_player_new()
            if self._player is None:
                raise RuntimeError("media_player_new вернул None")
        except Exception as exc:  # noqa: BLE001 - нет libvlc/не создался инстанс
            self._error = str(exc)
            log.warning("VLC: плеер недоступен: %s", exc)
            self._instance = None
            self._player = None

    # --- состояние -------------------------------------------------------

    def available(self) -> bool:
        """True, если инстанс и media player созданы."""
        return self._instance is not None and self._player is not None

    @property
    def error(self) -> Optional[str]:
        """Причина, по которой плеер неактивен (``None`` — всё в порядке)."""
        return self._error

    # --- воспроизведение -------------------------------------------------

    def play(self, path, volume: Optional[int] = None, timeout: float = 10.0) -> bool:
        """Играет файл и ждёт конца; ``True`` — доиграл, ``False`` — ошибка/таймаут.

        ``timeout`` — предел ожидания события конца, сек. Длительность файла
        можно взять подсказкой снаружи (``media.get_duration()`` внутри не
        вызываем: ``parse()`` может заблокироваться).
        """
        if not self.available():
            log.warning("VLC: play(%s) при недоступном плеере", path)
            return False

        name = Path(path).name
        end = threading.Event()
        error = threading.Event()
        done = threading.Event()

        def on_end(*_args) -> None:
            # Только Event.set: API libvlc из колбэка не трогаем.
            end.set()
            done.set()

        def on_error(*_args) -> None:
            error.set()
            done.set()

        manager = None
        with self._lock:
            started = time.monotonic()
            try:
                media = self._instance.media_new(str(path))
                self._player.set_media(media)
                if volume is not None:
                    self._player.audio_set_volume(max(0, min(100, int(volume))))
                manager = self._player.event_manager()
                manager.event_attach(vlc.EventType.MediaPlayerEndReached, on_end)
                manager.event_attach(
                    vlc.EventType.MediaPlayerEncounteredError, on_error
                )
                log.info("VLC: старт %s (громкость %s)", name, volume)
                self._player.play()
            except Exception as exc:  # noqa: BLE001 - libvlc может отвалиться
                log.warning("VLC: не удалось запустить %s: %s", name, exc)
                self._detach(manager)
                self._stop_locked()
                return False

            try:
                finished = done.wait(max(0.0, float(timeout)))
            finally:
                elapsed = time.monotonic() - started
                self._detach(manager)

            if not finished:
                log.warning(
                    "VLC: таймаут %.1f с — останавливаю %s", float(timeout), name
                )
                self._stop_locked()
                return False
            if error.is_set():
                log.warning("VLC: ошибка воспроизведения %s", name)
                self._stop_locked()
                return False
            log.info("VLC: конец за %.2f с", elapsed)
            return True

    def stop(self) -> None:
        """Останавливает текущее воспроизведение (без исключений)."""
        with self._lock:
            self._stop_locked()

    def close(self) -> None:
        """Останавливает плеер и освобождает libvlc (идемпотентно)."""
        with self._lock:
            self._stop_locked()
            player, instance = self._player, self._instance
            self._player = None
            self._instance = None
            for resource in (player, instance):
                release = getattr(resource, "release", None)
                if callable(release):
                    try:
                        release()
                    except Exception as exc:  # noqa: BLE001 - освобождение не критично
                        log.debug("VLC: release не удался: %s", exc)

    # --- внутреннее ------------------------------------------------------

    def _stop_locked(self) -> None:
        """``stop()`` под уже взятым lock (RLock — повторный захват безопасен)."""
        player = self._player
        if player is None:
            return
        try:
            player.stop()
        except Exception as exc:  # noqa: BLE001 - плеер мог уже умереть
            log.debug("VLC: stop не удался: %s", exc)

    def _detach(self, manager) -> None:
        """Снимает обработчики событий (если менеджер удалось получить)."""
        if manager is None or vlc is None:
            return
        for event_type in (
            vlc.EventType.MediaPlayerEndReached,
            vlc.EventType.MediaPlayerEncounteredError,
        ):
            try:
                manager.event_detach(event_type)
            except Exception as exc:  # noqa: BLE001 - detach не критичен
                log.debug("VLC: event_detach не удался: %s", exc)
