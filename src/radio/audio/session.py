"""Аудио-сессия объявления: «объявление → пауза/duck → игра»."""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from ..text_split import split_sentences
from .sequence import DEFAULT_GAP_MS, run_sequence

log = logging.getLogger(__name__)


class _NoDuck:
    """Пустой контекст: игрок не умеет ducking (тесты, фолбэки)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class AudioSession:
    """Обёртка объявления: announcer → pauser → проигрывание с ducking'ом.

    Никакой сериализации/очереди нет: параллельные сэмплы разрешены, а
    корректность общего приглушения обеспечивает :class:`SharedDuck` внутри
    ``player.play_file(duck=True)``.

    Длинный текст озвучивается пофразово (:meth:`speak_text`): первая фраза
    синтезируется, пока музыка ещё играет, затем музыка паузится/глушится
    ОДИН раз на всё объявление и фразы идут подряд с короткой паузой.
    """

    def __init__(self, player: Any, pauser: Any, announcer: Any) -> None:
        self._player = player
        self._pauser = pauser
        self._announcer = announcer

    @property
    def is_announcing(self) -> bool:
        """True, пока идёт объявление (для LED)."""
        return bool(self._announcer.active)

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
        self._play(path, volume)

    def play_sample(self, path: Any, volume: Optional[int] = None) -> None:
        """Играет звуковой образец как объявление (та же обёртка)."""
        self._play(path, volume)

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

        Отказ синтеза на ЛЮБОЙ фразе прерывает объявление и играет сигнал:
        для первой фразы музыка ещё не тронута (сигнал идёт под коротким
        duck'ом), для середины — под уже открытым общим duck'ом. Исключение
        пробрасывается вызывающему, который только логирует его.
        """
        phrases = split_sentences(text)
        if not phrases:
            return

        with self._announcer:
            # Первая фраза — до паузы/duck: пока gTTS работает, музыка играет.
            try:
                first_path = synthesize(phrases[0])
            except Exception as exc:
                log.warning("Объявление не начато (первая фраза): %s", exc)
                self._play_error_sound(error_sound, volume)
                raise

            prepared = {"done": False}

            def synth(phrase: str) -> Any:
                """Отдаёт заранее готовую первую фразу, остальные — синтезирует."""
                if not prepared["done"]:
                    prepared["done"] = True
                    return first_path
                return synthesize(phrase)

            with self._pauser:
                duck_context = self.ducked() if duck else _NoDuck()
                with duck_context:
                    try:
                        self._run_phrases(phrases, synth, volume, gap_ms)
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
        volume: Optional[int],
        gap_ms: float,
    ) -> None:
        """Играет фразы: единым потоком, если плеер это умеет, иначе пофразово.

        Единый поток открывается уже под duck/паузой MPD (до первой фразы).
        Закрывается в ``finally`` — ДО того, как вызывающий сыграет сигнал
        отказа: иначе сигнал встал бы в очередь за оборванным потоком.
        Если поток не открылся, объявление не теряем — прежний пофразовый
        путь с ``pad_ms=0``/``wait_pad=False``.
        """
        writer = None
        if self._can_stream():
            try:
                writer = self._player.open_writer()
            except Exception as exc:  # noqa: BLE001 - фолбэк важнее причины
                log.warning(
                    "Объявление: PCM-поток не открылся (%s) — "
                    "пофразовый фолбэк",
                    exc,
                )
                writer = None

        if writer is None:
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
            )
            return

        try:
            run_sequence(
                phrases,
                synth,
                lambda path: self._player.stream_file(path, writer, volume),
                gap_ms=gap_ms,
                # Пауза между фразами — тишина в том же потоке: без sleep и
                # без перезапуска pacat (латентность вывода не добавляется).
                separator=lambda: writer.write_silence(gap_ms),
            )
        finally:
            try:
                writer.close()
            except Exception as exc:  # noqa: BLE001 - закрытие не критично
                log.debug("Объявление: закрытие PCM-потока: %s", exc)

    def _play_error_sound(self, path: Any, volume: Optional[int]) -> None:
        """Короткий сигнал отказа (под своим duck'ом; ошибки не пробрасывает)."""
        if not path:
            return
        try:
            with self.ducked():
                self._player.play_file(path, duck=False, volume=volume)
        except Exception as exc:  # noqa: BLE001 - сигнал не критичен
            log.debug("Сигнал отказа не сыграл: %s", exc)
