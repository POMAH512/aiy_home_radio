"""Пофразовое воспроизведение объявления с предзагрузкой синтеза.

Фразы синтезируются по одной в фоновой нити: пока звучит текущая фраза,
следующая уже готовится. Это убирает паузу «тишина на всё объявление» —
речь начинается сразу после синтеза первой фразы.

Сбои:

- не удался синтез ЛЮБОЙ фразы — объявление прерывается: пробрасываем исходное
  исключение с номером фразы, остаток не читаем (пользователь: «если нет фразы,
  дальше идти нет смысла, включаем р2д2»);
- не удалось проиграть готовый файл (звук пропал, но текст синтезирован) —
  пишем warning и идём дальше: это сбой вывода, а не смысла объявления.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable, List, Optional

log = logging.getLogger(__name__)

#: Пауза между фразами по умолчанию, миллисекунды.
DEFAULT_GAP_MS = 0.0

#: Сколько фраз держим впереди: синтез идёт в 3 нити (gTTS это терпит, замер —
#: 3 фразы параллельно за 0.5 с). Глубина 3 закрывает фразу, которая
#: синтезируется дольше, чем звучит предыдущая.
PREFETCH_WINDOW = 3


def run_sequence(
    phrases: Iterable[str],
    synthesize: Callable[[str], Any],
    play: Callable[[Any], None],
    *,
    gap_ms: float = DEFAULT_GAP_MS,
    sleep: Callable[[float], None] = time.sleep,
    separator: Optional[Callable[[], None]] = None,
    log: logging.Logger = log,
) -> None:
    """Синтезирует и проигрывает фразы по очереди с предзагрузкой.

    :param phrases: фразы в порядке произнесения.
    :param synthesize: ``synthesize(text) -> path`` (сетевой gTTS).
    :param play: ``play(path)`` — блокирующее воспроизведение одной фразы.
    :param gap_ms: пауза между фразами (после последней не выдерживается).
    :param sleep: функция паузы (подменяется в тестах).
    :param separator: если задан — вызывается ВМЕСТО ``sleep(gap)`` между
        фразами (после последней не вызывается). Нужен единому PCM-потоку:
        тишина пишется в уже открытый ``pacat``, без ``sleep``.
    :param log: логгер для предупреждений.

    Синтез идёт на ``PREFETCH_WINDOW`` фраз вперёд в пуле из стольких же нитей:
    пока звучит фраза N, уже готовы N+1..N+3. Длинная фраза (gTTS на 200
    символов — до 6 с) перестаёт быть узким местом. Ошибка синтеза любой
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
    futures: List[Any] = [None] * total

    def submit(upto_index: int) -> None:
        """Держит в очереди окно: индексы до ``upto_index + window`` включительно."""
        last = min(total - 1, upto_index + window)
        for following in range(upto_index, last + 1):
            if futures[following] is None:
                futures[following] = executor.submit(synthesize, items[following])

    try:
        submit(0)
        for index, phrase in enumerate(items):
            try:
                path = futures[index].result()
            except Exception as exc:  # noqa: BLE001 - прерываем объявление
                log.warning(
                    "Не удалось синтезировать фразу %d/%d %r — объявление "
                    "прервано: %s",
                    index + 1,
                    total,
                    phrase,
                    exc,
                )
                raise

            # Предзагрузка следующих — ДО проигрывания текущей.
            submit(index + 1)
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
    finally:
        executor.shutdown(wait=True)
