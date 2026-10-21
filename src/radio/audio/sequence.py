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
from typing import Any, Callable, Iterable, List

log = logging.getLogger(__name__)

#: Пауза между фразами по умолчанию, миллисекунды.
DEFAULT_GAP_MS = 200.0


def run_sequence(
    phrases: Iterable[str],
    synthesize: Callable[[str], Any],
    play: Callable[[Any], None],
    *,
    gap_ms: float = DEFAULT_GAP_MS,
    sleep: Callable[[float], None] = time.sleep,
    log: logging.Logger = log,
) -> None:
    """Синтезирует и проигрывает фразы по очереди с предзагрузкой.

    :param phrases: фразы в порядке произнесения.
    :param synthesize: ``synthesize(text) -> path`` (сетевой gTTS).
    :param play: ``play(path)`` — блокирующее воспроизведение одной фразы.
    :param gap_ms: пауза между фразами (после последней не выдерживается).
    :param sleep: функция паузы (подменяется в тестах).
    :param log: логгер для предупреждений.

    Синтез первой фразы выполняется сразу, синтез N+1 ставится в очередь
    ДО проигрывания N. Ошибка синтеза любой фразы пробрасывается наружу
    (вызывающий играет сигнал отказа и снимает ducking).
    """
    items: List[str] = list(phrases)
    if not items:
        return

    gap = max(0.0, float(gap_ms) / 1000.0)
    total = len(items)

    executor = ThreadPoolExecutor(max_workers=1)
    futures: List[Any] = [None] * total
    try:
        futures[0] = executor.submit(synthesize, items[0])
        for index, phrase in enumerate(items):
            def schedule_next() -> None:
                """Ставит в очередь синтез следующей фразы (один раз)."""
                following = index + 1
                if following < total and futures[following] is None:
                    futures[following] = executor.submit(
                        synthesize, items[following]
                    )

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

            # Предзагрузка следующей — ДО проигрывания текущей.
            schedule_next()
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
                sleep(gap)
    finally:
        executor.shutdown(wait=True)
