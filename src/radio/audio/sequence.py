"""Пофразовое воспроизведение объявления с предзагрузкой синтеза.

Фразы синтезируются по одной в фоновой нити: пока звучит текущая фраза,
следующая уже готовится. Это убирает паузу «тишина на всё объявление» -
речь начинается сразу после синтеза первой фразы.

Сбои:

- не удался синтез ЛЮБОЙ фразы - объявление прерывается: пробрасываем исходное
  исключение с номером фразы, остаток не читаем (пользователь: «если нет фразы,
  дальше идти нет смысла, включаем р2д2»); уже синтезированные, но не
  проигранные файлы отдаются ``discard``;
- не удалось проиграть готовый файл (звук пропал, но текст синтезирован) -
  пишем warning и идём дальше: это сбой вывода, а не смысла объявления.

Аборт не ждёт синтез: ``executor.shutdown(wait=False, cancel_futures=True)``
отменяет ещё не запущенные задачи, а уже идущие не блокируют вызывающего.
Поэтому сигнал отказа (Р2Д2) звучит сразу, а не через секунды сети.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Iterable, List, Optional, Set

log = logging.getLogger(__name__)

#: Пауза между фразами по умолчанию, миллисекунды.
DEFAULT_GAP_MS = 0.0

#: Сколько фраз держим впереди: синтез идёт в 3 нити (gTTS это терпит, замер -
#: 3 фразы параллельно за 0.5 с). Глубина 3 закрывает фразу, которая
#: синтезируется дольше, чем звучит предыдущая.
PREFETCH_WINDOW = 3

#: Маркер «first_path не передан» (``None`` - допустимое значение пути).
_UNSET = object()


def run_sequence(
    phrases: Iterable[str],
    synthesize: Callable[[str], Any],
    play: Callable[[Any], None],
    *,
    gap_ms: float = DEFAULT_GAP_MS,
    sleep: Callable[[float], None] = time.sleep,
    separator: Optional[Callable[[], None]] = None,
    first_path: Any = _UNSET,
    discard: Optional[Callable[[Any], None]] = None,
    log: logging.Logger = log,
) -> None:
    """Синтезирует и проигрывает фразы по очереди с предзагрузкой.

    :param phrases: фразы в порядке произнесения.
    :param synthesize: ``synthesize(text) -> path`` (сетевой gTTS).
    :param play: ``play(path)`` - блокирующее воспроизведение одной фразы.
    :param gap_ms: пауза между фразами (после последней не выдерживается).
    :param sleep: функция паузы (подменяется в тестах).
    :param separator: если задан - вызывается ВМЕСТО ``sleep(gap)`` между
        фразами (после последней не вызывается). Нужен единому PCM-потоку:
        тишина пишется в уже открытый ``pacat``, без ``sleep``.
    :param first_path: уже готовый путь ПЕРВОЙ фразы. Передаётся вызывающим
        явно (``speak_text``), а не угадывается по тому, какая
        нить первой вызвала ``synthesize``.
    :param discard: уборка синтезированного, но не проигранного файла при
        аборте. Для ещё идущей задачи колбэк навешивается на future - файл
        удалится, когда синтез всё-таки закончится.
    :param log: логгер для предупреждений.

    Синтез идёт на ``PREFETCH_WINDOW`` фраз вперёд в пуле из стольких же нитей:
    пока звучит фраза N, уже готовы N+1..N+3. Длинная фраза (gTTS на 200
    символов - до 6 с) перестаёт быть узким местом. Ошибка синтеза любой
    фразы пробрасывается наружу (вызывающий играет сигнал отказа и снимает
    ducking).
    """
    items: List[str] = list(phrases)
    if not items:
        return

    gap = max(0.0, float(gap_ms) / 1000.0)
    total = len(items)
    window = max(1, min(PREFETCH_WINDOW, total))

    executor = ThreadPoolExecutor(max_workers=window)
    futures: List[Optional[Future]] = [None] * total
    consumed: Set[int] = set()

    if first_path is not _UNSET:
        ready: Future = Future()
        ready.set_result(first_path)
        futures[0] = ready

    def submit(upto_index: int) -> None:
        """Держит в очереди окно: индексы до ``upto_index + window`` включительно."""
        last = min(total - 1, upto_index + window)
        for following in range(upto_index, last + 1):
            if futures[following] is None:
                futures[following] = executor.submit(synthesize, items[following])

    def _discard_later(future: Future) -> None:
        """Удаляет путь, который синтезировался уже ПОСЛЕ аборта."""
        if discard is None or future.cancelled():
            return
        try:
            path = future.result()
        except Exception:  # noqa: BLE001 - сбой синтеза уборки не требует
            return
        try:
            discard(path)
        except Exception as exc:  # noqa: BLE001 - уборка не должна ронять аборт
            log.debug("Не удалось убрать несыгранный файл %s: %s", path, exc)

    def _discard_unplayed(from_index: int) -> None:
        """Убирает готовые/досинтезируемые фразы, которые не успели сыграть."""
        if discard is None:
            return
        for index in range(from_index, total):
            future = futures[index]
            if future is None or index in consumed:
                continue
            if future.done():
                _discard_later(future)
            elif future.cancel():
                # Задача ещё не стартовала - файла нет, убирать нечего.
                # Отменяем явно здесь, а не в ``shutdown(cancel_futures=True)``:
                # иначе отмена могла произойти уже ПОСЛЕ подписки на колбэк, и
                # ``_discard_later`` молча выходил бы на ``cancelled()``.
                continue
            else:
                future.add_done_callback(_discard_later)

    try:
        submit(0)
        for index, phrase in enumerate(items):
            try:
                path = futures[index].result()  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001 - прерываем объявление
                log.warning(
                    "Не удалось синтезировать фразу %d/%d %r - объявление "
                    "прервано: %s",
                    index + 1,
                    total,
                    phrase,
                    exc,
                )
                raise

            # Предзагрузка следующих - ДО проигрывания текущей.
            submit(index + 1)
            consumed.add(index)
            try:
                play(path)
            except Exception as exc:  # noqa: BLE001 - сбой вывода не фатален
                log.warning(
                    "Не удалось проиграть фразу %d/%d %r: %s",
                    index + 1,
                    total,
                    phrase,
                    exc,
                )

            if index + 1 < total:
                if separator is not None:
                    separator()
                else:
                    sleep(gap)
    except BaseException:
        # Любой аборт (ошибка synth, separator/writer, sleep) убирает всё, что
        # уже синтезировано, но не сыграно. ``consumed`` не даёт тронуть
        # прозвучавшие фразы.
        _discard_unplayed(0)
        raise
    finally:
        # Аборт не должен ждать сеть: отменяем очередь и не блокируемся на
        # уже работающих synth-нитях. Их файлы уберёт ``discard``-колбэк.
        executor.shutdown(wait=False, cancel_futures=True)
