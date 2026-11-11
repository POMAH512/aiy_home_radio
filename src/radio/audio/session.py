"""Аудио-сессия объявления: «объявление → пауза/duck → игра».

Одновременно в системе может звучать только ОДНО объявление: у voiceHAT один
ALSA-буфер и один sink-input ``pacat``, поэтому :meth:`AudioSession.speak`,
:meth:`AudioSession.speak_text` и :meth:`AudioSession.play_sample` сериализуются
общим замком. Ожидание замка ограничено: если предыдущее объявление не
закончилось за :data:`DEFAULT_ANNOUNCE_LOCK_TIMEOUT`, новый запрос пишет warning
и тихо отказывается — фоновые нити (GPIO, расписание, Flask) не должны
зависать навсегда.

Писк кнопки (:class:`radio.audio.beep.BeepService`) не участвует в этой
сериализации: он не открывает второй ``pacat``, пока идёт объявление. Выбран
минимальный вариант — писк ПРОПУСКАЕТСЯ (а не ставится в очередь): обратная
связь нажатия не критична, а очередь писков после длинного объявления звучала
бы пачкой.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from ..text_split import split_sentences
from .sequence import DEFAULT_GAP_MS, run_sequence
from .stream import PcmStreamError

log = logging.getLogger(__name__)

#: Сколько ждать освобождения замка объявления, сек. Дольше любого разумного
#: объявления (погода ~30 с), но гарантированно не «навсегда».
DEFAULT_ANNOUNCE_LOCK_TIMEOUT = 30.0

#: Сколько раз переоткрывать PCM-поток на одну фразу после зависшей записи.
#: Один раз: повтор чинит редкое залипание sink'а, но не превращает сломанный
#: вывод в бесконечную серию 10-секундных ожиданий.
STREAM_RESTART_TRIES = 1

#: Пауза перед переоткрытием потока, сек: даём PulseAudio разобрать убитый
#: ``pacat`` и вернуть sink в рабочее состояние.
STREAM_RESTART_PAUSE = 0.2


class _RestartableStream:
    """Единый PCM-поток объявления, переоткрываемый после зависшей записи.

    На железе (voiceHAT) ALSA-sink иногда залипает: ``pacat`` перестаёт читать
    stdin (``alsa-sink.c: woken up with POLLOUT ... snd_pcm_avail() returned 0``)
    и запись встаёт. После убийства зависшего процесса следующий поток звучит
    нормально, поэтому фразу не теряем, а повторяем в НОВОМ потоке.

    ``dead`` выставляется вызывающим, когда повтор тоже не удался: дальше поток
    не поднимаем — иначе каждая фраза стоила бы ещё одного ожидания.
    """

    def __init__(self, opener: Callable[[], Any]) -> None:
        self._opener = opener
        self._writer: Any = None
        self.dead = False

    def writer(self) -> Any:
        """Текущий поток (открывает при первом обращении)."""
        if self.dead:
            raise PcmStreamError("PCM-поток объявления сломан")
        if self._writer is None:
            self._writer = self._opener()
        return self._writer

    def drop(self) -> None:
        """Закрывает мёртвый поток (повторная запись в него запрещена)."""
        writer, self._writer = self._writer, None
        if writer is None:
            return
        try:
            writer.close()
        except Exception as exc:  # noqa: BLE001 - закрытие не критично
            log.debug("Объявление: закрытие оборванного PCM-потока: %s", exc)

    def restart(self) -> None:
        """Закрывает мёртвый поток и даёт PulseAudio прийти в себя."""
        self.drop()
        if STREAM_RESTART_PAUSE > 0:
            time.sleep(STREAM_RESTART_PAUSE)

    def close(self) -> None:
        """Закрывает текущий поток (идемпотентно)."""
        self.drop()


class _NoDuck:
    """Пустой контекст: игрок не умеет ducking (тесты, фолбэки)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class NullPauser:
    """Пустая «пауза»: MPD не играет (например, во время boot).

    Нужна там, где :class:`AudioSession` используется без музыкального
    транспорта: во время загрузки озвучка идёт поверх тишины, паузить нечего.
    """

    def __init__(self) -> None:
        self.paused = False

    def __enter__(self) -> "NullPauser":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class AudioSession:
    """Обёртка объявления: announcer → pauser → проигрывание с ducking'ом.

    :attr:`_lock` гарантирует ОДНО объявление: параллельные вызовы из GPIO,
    расписания, Flask и boot не открывают второй ``PcmWriter`` и не накладывают
    ducking друг на друга. Ожидание ограничено ``lock_timeout``; при неудаче
    объявление/сэмпл пропускается (warning), исключение наружу не выходит.

    Длинный текст озвучивается пофразово (:meth:`speak_text`): первая фраза
    синтезируется, пока музыка ещё играет, затем музыка паузится/глушится
    ОДИН раз на всё объявление и фразы идут подряд с короткой паузой.
    """

    def __init__(
        self,
        player: Any,
        pauser: Any,
        announcer: Any,
        *,
        lock_timeout: float = DEFAULT_ANNOUNCE_LOCK_TIMEOUT,
    ) -> None:
        self._player = player
        self._pauser = pauser
        self._announcer = announcer
        self._lock = threading.Lock()
        self._lock_timeout = max(0.0, float(lock_timeout))

    @property
    def is_announcing(self) -> bool:
        """True, пока идёт объявление (для LED)."""
        return bool(self._announcer.active)

    def _acquire(self, action: str) -> bool:
        """Пробует занять замок объявления; ``False`` — занят слишком долго."""
        if self._lock.acquire(timeout=self._lock_timeout):
            return True
        log.warning(
            "Аудио: %s пропущено — другое объявление не завершилось за %.0f с",
            action,
            self._lock_timeout,
        )
        return False

    def ducked(self):
        """Контекст общего приглушения музыки (для писка поверх эфира).

        Писк идёт в отдельный поток, но voiceHAT не смешивает два sink-input:
        пока музыка звучит на своей громкости, появление писка даёт провал
        ~0.5 с. Поэтому на время писка музыку приглушаем так же, как на
        объявлении, — провал становится неслышимым.
        """
        ducked = getattr(self._player, "ducked", None)
        if ducked is None:
            return _NoDuck()
        return ducked()

    def speak(self, path: Any, volume: Optional[int] = None) -> None:
        """Озвучивает готовый файл: пауза (если плейлист), ducking, игра."""
        if not self._acquire("объявление файла"):
            return
        try:
            self._play(path, volume)
        finally:
            self._lock.release()

    def play_sample(self, path: Any, volume: Optional[int] = None) -> None:
        """Играет звуковой образец как объявление (та же обёртка)."""
        if not self._acquire("звуковой образец"):
            return
        try:
            self._play(path, volume)
        finally:
            self._lock.release()

    def _play(self, path: Any, volume: Optional[int]) -> None:
        with self._announcer:
            with self._pauser:
                self._player.play_file(path, duck=True, volume=volume)

    def speak_text(
        self,
        synthesize: Callable[[str], Any],
        text: str,
        volume: Optional[int] = None,
        *,
        gap_ms: float = DEFAULT_GAP_MS,
        duck: bool = True,
        error_sound: Any = None,
        discard: Optional[Callable[[Any], None]] = None,
        use_stream: bool = True,
    ) -> None:
        """Озвучивает текст пофразово, удерживая ducking на всё объявление.

        Фразы идут в ОДИН поток ``pacat`` (если плеер умеет ``stream_file`` +
        ``open_writer``): ``--latency-msec`` больше не добавляется к стыку фраз,
        пауза между ними — тишина в том же потоке. Плеер без потока (тесты,
        фолбэк) играет прежним пофразовым путём.

        Порядок важен: announcer поднимается сразу (LED «объявление» с начала
        синтеза), ПЕРВАЯ фраза синтезируется, пока музыка ещё играет, и только
        после её готовности музыка паузится/глушится. Ducking/пауза держатся
        до конца последней фразы, поэтому для пользователя объявление выглядит
        единым целым.

        :param synthesize: ``synthesize(text) -> path`` (обычно gTTS).
        :param text: текст объявления.
        :param volume: громкость объявления (``None`` — плеер по умолчанию).
        :param gap_ms: пауза между фразами, миллисекунды.
        :param duck: приглушать ли музыку через ``player.ducked()``.
        :param error_sound: файл-сигнал при отказе синтеза (``None`` — молча).
        :param discard: уборка синтезированного, но не проигранного файла при
            аборте (обычно ``TTS.discard_transient``).
        :param use_stream: играть фразы ОДНИМ потоком ``pacat`` (быстро, без
            лишней латентности). ``False`` — пофразово пайплайном
            ``ffmpeg|pacat``. Нужно для приветствия: на «холодном» старте
            звука длинный поток залипает после паузы между фразами, и
            приветствие повторялось бы целиком (проверено на Pi 3).

        Отказ синтеза на ЛЮБОЙ фразе прерывает объявление и играет сигнал:
        для первой фразы музыка ещё не тронута (сигнал идёт под коротким
        duck'ом), для середины — под уже открытым общим duck'ом. Исключение
        пробрасывается вызывающему, который только логирует его.
        """
        phrases = split_sentences(text)
        if not phrases:
            return

        if not self._acquire("объявление текста"):
            return
        try:
            self._speak_phrases(
                synthesize,
                phrases,
                volume,
                gap_ms=gap_ms,
                duck=duck,
                error_sound=error_sound,
                discard=discard,
                use_stream=use_stream,
            )
        finally:
            self._lock.release()

    def _speak_phrases(
        self,
        synthesize: Callable[[str], Any],
        phrases: Any,
        volume: Optional[int],
        *,
        gap_ms: float,
        duck: bool,
        error_sound: Any,
        discard: Optional[Callable[[Any], None]],
        use_stream: bool = True,
    ) -> None:
        """Тело :meth:`speak_text` под уже взятым замком объявления."""
        with self._announcer:
            # Первая фраза — до паузы/duck: пока gTTS работает, музыка играет.
            try:
                first_path = synthesize(phrases[0])
            except Exception as exc:
                log.warning("Объявление не начато (первая фраза): %s", exc)
                self._play_error_sound(error_sound, volume)
                raise

            with self._pauser:
                duck_context = self.ducked() if duck else _NoDuck()
                with duck_context:
                    try:
                        self._run_phrases(
                            phrases,
                            synthesize,
                            first_path,
                            volume,
                            gap_ms,
                            discard,
                            use_stream=use_stream,
                        )
                    except Exception as exc:
                        log.warning("Объявление прервано: %s", exc)
                        self._play_error_sound(error_sound, volume)
                        raise

    def _can_stream(self) -> bool:
        """Умеет ли плеер писать всё объявление в один PCM-поток."""
        return callable(getattr(self._player, "stream_file", None)) and callable(
            getattr(self._player, "open_writer", None)
        )

    def _run_phrases(
        self,
        phrases: Any,
        synth: Callable[[str], Any],
        first_path: Any,
        volume: Optional[int],
        gap_ms: float,
        discard: Optional[Callable[[Any], None]],
        use_stream: bool = True,
    ) -> None:
        """Играет фразы: единым потоком, если плеер это умеет, иначе пофразово.

        Единый поток открывается уже под duck/паузой MPD (до первой фразы).
        Закрывается в ``finally`` — ДО того, как вызывающий сыграет сигнал
        отказа: иначе сигнал встал бы в очередь за оборванным потоком.
        Если поток не открылся, объявление не теряем — прежний пофразовый
        путь с ``pad_ms=0``/``wait_pad=False``. ``use_stream=False`` принудительно
        идёт пофразово (приветствие на холодном старте).

        ``first_path`` передаётся в :func:`run_sequence` явно: первая фраза не
        участвует в гонке «кто первый позвал synth».
        """
        stream: Optional[_RestartableStream] = None
        if use_stream and self._can_stream():
            stream = _RestartableStream(self._player.open_writer)
            try:
                stream.writer()
            except Exception as exc:  # noqa: BLE001 - фолбэк важнее причины
                log.warning(
                    "Объявление: PCM-поток не открылся (%s) — "
                    "пофразовый фолбэк",
                    exc,
                )
                stream = None

        if stream is None:
            run_sequence(
                phrases,
                synth,
                lambda path: self._player.play_file(
                    path,
                    duck=False,
                    volume=volume,
                    # Фраза — часть последовательности: хвостовой пад
                    # (1200 мс) и sample_tail_ms здесь не нужны, иначе
                    # между фразами получается пауза в 1.5 с вместо
                    # заданных gap_ms. Тишину между фразами задаёт
                    # run_sequence, а конец объявления — duck.
                    pad_ms=0,
                    wait_pad=False,
                ),
                gap_ms=gap_ms,
                first_path=first_path,
                discard=discard,
            )
            return

        def play_phrase(path: Any) -> None:
            """Пишет фразу в поток; зависшую запись чинит переоткрытием."""
            for attempt in range(STREAM_RESTART_TRIES + 1):
                try:
                    self._player.stream_file(path, stream.writer(), volume)
                    return
                except PcmStreamError as exc:
                    if attempt >= STREAM_RESTART_TRIES:
                        stream.dead = True
                        raise
                    log.warning(
                        "Объявление: PCM-поток оборван на фразе %r (%s) — "
                        "переоткрываю и повторяю",
                        path,
                        exc,
                    )
                    stream.restart()

        def gap() -> None:
            """Тишина между фразами в том же потоке."""
            if stream.dead:
                # Поток не восстановился: писать некуда, объявление идёт
                # дальше «в пустоту» — вызывающий получил warning по фразам.
                return
            stream.writer().write_silence(gap_ms)

        try:
            run_sequence(
                phrases,
                synth,
                play_phrase,
                gap_ms=gap_ms,
                first_path=first_path,
                discard=discard,
                # Пауза между фразами — тишина в том же потоке: без sleep и
                # без перезапуска pacat (латентность вывода не добавляется).
                separator=gap,
            )
        finally:
            stream.close()

    def _play_error_sound(self, path: Any, volume: Optional[int]) -> None:
        """Короткий сигнал отказа (под своим duck'ом; ошибки не пробрасывает)."""
        if not path:
            return
        try:
            with self.ducked():
                self._player.play_file(path, duck=False, volume=volume)
        except Exception as exc:  # noqa: BLE001 - сигнал не критичен
            log.debug("Сигнал отказа не сыграл: %s", exc)
