"""Речь и писк поверх эфира.

:class:`Announcer` - сервис объявлений: синтез TTS, ducking/пауза MPD,
межпроцессный замок и короткий писк нажатия. Он не знает про
:class:`radio.control.RadioController`: конфиг, TTS, MPD и готовая
:class:`~radio.audio.session.AudioSession` передаются в конструктор явно.

Межпроцессный замок обязателен: ``radio-web`` и ``radio-gpio`` - РАЗНЫЕ
процессы, каждый со своим ``Announcer``. Файловый замок
(``/run/radio/audio.lock``, см. :mod:`radio.audio.lock`) гарантирует, что
одновременно в системе звучит ровно одно объявление.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional

from .audio.beep import BeepService
from .audio.lock import AudioLock
from .audio.session import AudioSession
from .config import Config

log = logging.getLogger(__name__)

#: Значение по умолчанию для ``audio.lock_timeout`` (секунды).
DEFAULT_LOCK_TIMEOUT = 30.0


class Announcer:
    """Объявления и писк: единая точка речи поверх музыки.

    :param config: конфигурация (громкости объявлений, путь/таймаут замка).
    :param tts: синтезатор/плеер (см. :class:`radio.tts.TTS`).
    :param mpd: транспорт MPD - нужен только для чтения громкости.
    :param session: :class:`~radio.audio.session.AudioSession` - общий порядок
        «объявление → пауза/ducking → игра» и флаг ``is_announcing``.
    :param label_provider: необязательный поставщик текста для
        :meth:`speak_current` (владелец сервиса знает станцию/источник).
    :param beep: сервис писка (по умолчанию общий на процесс).
    :param lock_factory: фабрика межпроцессного замка; по умолчанию -
        :class:`AudioLock` с путём/таймаутом из конфига.
    """

    def __init__(
        self,
        config: Config,
        tts: Any,
        mpd: Any,
        session: AudioSession,
        *,
        label_provider: Optional[Callable[[], str]] = None,
        beep: Any = None,
        lock_factory: Optional[Callable[[Optional[float]], AudioLock]] = None,
    ) -> None:
        self.config = config
        self.tts = tts
        self.mpd = mpd
        #: Единый порядок «объявление → пауза/duck → игра» (владелец - фасад).
        self.session = session
        #: Писк нажатия (по умолчанию общий на процесс).
        self.beep_service = beep if beep is not None else BeepService.shared()
        self._label_provider = label_provider
        self._lock_factory = lock_factory or self._default_lock
        # Писк не должен открывать второй pacat во время объявления: сервис
        # спрашивает сессию и в этом случае просто пропускает писк.
        try:
            self.beep_service.announcing = self.is_announcing
        except AttributeError:
            pass
        # Прогрев: готовим PCM/WAV заранее, чтобы первое нажатие не тратило
        # время на генерацию (см. BeepService.warm).
        warm = getattr(self.beep_service, "warm", None)
        if callable(warm):
            warm()
        legacy_beep = getattr(config.audio, "beep_file", None)
        if legacy_beep:
            log.warning(
                "audio.beep_file устарел, используется единый писк (%s)",
                legacy_beep,
            )

    # --- замок ------------------------------------------------------------

    def _default_lock(self, timeout: Optional[float]) -> AudioLock:
        """Межпроцессный файл-замок с таймаутом из аргумента или конфига."""
        path = getattr(self.config.audio, "lock_path", None)
        value = (
            getattr(self.config.audio, "lock_timeout", DEFAULT_LOCK_TIMEOUT)
            if timeout is None
            else timeout
        )
        return AudioLock(path, timeout=float(value))

    def new_audio_lock(self, timeout: Optional[float] = None) -> AudioLock:
        """Новый замок объявления (на каждое взятие - свой fd).

        ``radio-web`` и ``radio-gpio`` - разные процессы со своими
        ``Announcer``; файловый замок сериализует их между собой, а
        внутрипроцессный ``threading.Lock`` сессии остаётся как есть.
        """
        return self._lock_factory(timeout)

    # --- речь -------------------------------------------------------------

    def is_announcing(self) -> bool:
        """``True``, пока синтез/воспроизведение объявления не завершены."""
        return self.session.is_announcing

    def prepare_phrase(self, text: str) -> Optional[Path]:
        """Синтезирует фразу заранее (для мгновенного проигрывания кнопкой)."""
        return self.tts.prepare(text)

    def play_phrase(self, path: Any, duck: bool = True) -> None:
        """Проигрывает заранее подготовленную фразу.

        Замок здесь НЕ берётся: его держит вызывающий (``gpio_io`` берёт
        межпроцессный замок на всю фразу удержания). ``AudioLock``
        не реентерабелен, повторное взятие из того же потока просто истекло бы
        по таймауту и фраза бы пропала.
        """
        self.tts.play_prepared(path, duck=duck)

    def speak_volume(self) -> None:
        """Озвучивает текущую громкость (после длинного нажатия)."""
        self.speak(f"Громкость {self.mpd.volume()}")

    def speak_current(self) -> None:
        """Озвучивает источник: «Радио <станция>» или «Плейлист»."""
        label = self._label_provider() if self._label_provider else "Радио"
        self.speak(label)

    def speak(self, text: str) -> None:
        """Озвучивает текст поверх радио пофразово.

        Громкость объявления = текущая громкость MPD + ``audio.announce_headroom``
        (по умолчанию +10), а НЕ 100% - чтобы объявление было чуть громче музыки,
        но не било по ушам. Для локального плейлиста MPD ставится на паузу (музыка
        не мешает), для живого потока MPD НЕ паузим (ICY рвёт соединение) - звук
        станции глушится PulseAudio-ducking'ом её sink-input.

        Порядок: СНАЧАЛА синтез ПЕРВОЙ фразы (музыка продолжает играть - нет
        долгой тишины), и только ЗАТЕМ пауза/дукинг; следующие фразы
        синтезируются во время речи. Ducking/пауза держатся до конца последней
        фразы, поэтому для пользователя объявление выглядит единым.

        Сбой синтеза первой фразы музыку не трогает: пауза/дукинг не
        применяются, ошибка только логируется. На всё объявление (включая
        синтез) :meth:`is_announcing` возвращает ``True``.

        Замок МЕЖПРОЦЕССНЫЙ (``/run/radio/audio.lock``, см.
        :mod:`radio.audio.lock`): ``radio-web`` и ``radio-gpio`` не накладывают
        объявления друг на друга. Замок берётся на всё объявление целиком -
        синтез, паузу/ducking и проигрывание - и отпускается в ``finally``.
        Если чужое объявление не закончилось за ``audio.lock_timeout``, текущее
        пропускается без исключения: вызывают GPIO-таймеры и Flask.
        """
        lock = self.new_audio_lock()
        if not lock.acquire():
            log.info("Объявление уже идёт в другом процессе, пропуск: %s", text)
            return
        try:
            try:
                self.session.speak_text(
                    self.tts.synthesize,
                    text,
                    self._announce_volume(),
                    error_sound=getattr(self.tts, "error_sound_path", None),
                    discard=getattr(self.tts, "discard_transient", None),
                )
            except Exception as exc:  # noqa: BLE001 - аудио-слой не должен ронять нить
                # Не только TTSError: PCM-поток может упасть (PcmStreamError,
                # OSError, timeout), а вызывающие - Flask/GPIO/таймеры - не должны
                # получать исключение аудио-слоя.
                log.warning("Озвучка не удалась: %s", exc)
        finally:
            lock.release()
            # Ducking мог не восстановить громкость потока MPD (поток
            # пересоздан во время озвучки) - ремонтируем сразу, а не при
            # следующем «плей».
            self._repair_music_volume()

    def play_sample(self, path: Path) -> None:
        """Проигрывает звуковой образец как объявление (для расписания).

        Громкость - ``audio.sample_volume`` (по умолчанию 40%), а НЕ громкость
        объявления: образцы (джинглы/звуки) не должны бить по ушам. Голосовые
        объявления по-прежнему идут через :meth:`_announce_volume`
        (MPD + ``announce_headroom``, потолок ``announce_max``). Ducking/пауза -
        общая :class:`AudioSession`. Никогда не поднимает исключений - сбой
        только логируется, чтобы фоновая нить не падала.

        Джингл расписания - такое же объявление: берёт тот же межпроцессный
        замок, что и :meth:`speak`, и при занятом замке тихо пропускается.
        """
        target = Path(path)
        if not target.is_file():
            log.debug("Образец объявления не найден: %s", target)
            return
        volume = max(
            0,
            min(
                100,
                int(getattr(self.config.audio, "sample_volume", 40) or 0),
            ),
        )
        lock = self.new_audio_lock()
        if not lock.acquire():
            log.info(
                "Объявление уже идёт в другом процессе, пропуск образца: %s",
                target,
            )
            return
        try:
            try:
                self.session.play_sample(target, volume)
            except Exception as exc:  # noqa: BLE001 - объявление не критично
                log.warning("Образец объявления не сыграл: %s", exc)
        finally:
            lock.release()
            self._repair_music_volume()

    def _repair_music_volume(self) -> None:
        """Ремонт громкости потока MPD после ducking (не регулировка).

        Громкость sink-input принадлежит ducking'у; если пара duck/unduck
        разошлась (поток пересоздан во время озвучки), следующий поток
        унаследует 0% и музыка останется без звука. Один ``pactl list``.
        """
        repair = getattr(self.tts, "repair_music_volume", None)
        if repair is None:
            return
        try:
            repair()
        except Exception as exc:  # noqa: BLE001 - объявление не критично
            log.debug("Громкость потока MPD не проверена: %s", exc)

    # --- писк -------------------------------------------------------------

    def beep(self) -> None:
        """Звуковой сигнал нажатия: единый WAV поверх эфира.

        Без паузы MPD и без TTS/ducking: писк идёт параллельно музыке.
        Во время объявления писк пропускается: второй ``pacat`` сломал бы
        единый ALSA-буфер и наложился бы на речь. Проверяется и объявление
        в ДРУГОМ процессе: замок берётся без ожидания (``timeout=0``), занят -
        писк тихо пропускается, чтобы не вклиниваться в чужую речь.
        """
        lock = self.new_audio_lock(0.0)
        if not lock.acquire():
            log.debug("Писк пропущен: объявление идёт в другом процессе")
            return
        try:
            if self.is_announcing():
                log.debug("Писк пропущен: идёт объявление")
                return
            self.beep_service.play(self._beep_volume())
        finally:
            lock.release()

    def _beep_volume(self) -> int:
        """Громкость писка: текущая громкость MPD (0..100)."""
        try:
            base = int(self.mpd.volume())
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось узнать громкость MPD для писка: %s", exc)
            return 50
        if base < 0:  # MPD отдаёт -1, когда микшер недоступен
            return 50
        return max(0, min(100, base))

    # --- громкость объявления --------------------------------------------

    def _announce_volume(self) -> Optional[int]:
        """Громкость объявления: текущая громкость MPD + headroom (0..100).

        Верхний предел - ``audio.announce_max`` (дефолт 60): даже на громкости 100
        объявление не бьёт в ухо. Если громкость MPD недоступна - безопасный
        дефолт, а НЕ полная шкала (``None`` превращался в плеер без усиления).
        """
        try:
            base = int(self.mpd.volume())
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось узнать громкость MPD: %s", exc)
            return self._safe_announce_volume()
        if base < 0:  # MPD отдаёт -1, когда микшер недоступен
            return self._safe_announce_volume()
        headroom = int(getattr(self.config.audio, "announce_headroom", 10) or 0)
        limit = int(getattr(self.config.audio, "announce_max", 60) or 100)
        return max(0, min(limit, base + headroom))

    def _safe_announce_volume(self) -> int:
        """Громкость объявления, когда громкость MPD прочитать нельзя."""
        limit = int(getattr(self.config.audio, "announce_max", 60) or 60)
        return max(0, min(100, min(limit, 40)))
