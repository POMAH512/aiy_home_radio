"""Сетевые утилиты: повторы с backoff и жёсткий лимит времени вызова.

Используется для внешних вызовов (gTTS, SFTP), чтобы ни один шаг не мог
«зависнуть» навсегда: каждая попытка ограничена таймаутом, а неудачи
повторяются с экспоненциальной задержкой.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional, Tuple, Type, TypeVar, cast

log = logging.getLogger(__name__)

T = TypeVar("T")

#: Значения по умолчанию (совпадают с radio.config.NetConfig).
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 1.5
DEFAULT_TIMEOUT = 15.0


class RetryError(RuntimeError):
    """Все попытки сетевого вызова исчерпаны."""


def call_with_timeout(fn: Callable[[], T], timeout: Optional[float]) -> T:
    """Вызывает ``fn()``, ожидая не дольше ``timeout`` секунд.

    Вызов идёт в отдельном daemon-потоке: если он не завершился вовремя,
    поднимается :class:`TimeoutError` и основной поток не блокируется.
    При ``timeout=None`` вызов выполняется синхронно.
    """
    if timeout is None:
        return fn()

    result: dict = {}
    error: dict = {}

    def runner() -> None:
        """Выполняет ``fn`` и складывает результат/исключение в словари."""
        try:
            result["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - переносим в основной поток
            error["exc"] = exc

    thread = threading.Thread(target=runner, name="net-call", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"превышен таймаут {timeout:.0f} с")
    if "exc" in error:
        raise error["exc"]
    return cast(T, result.get("value"))


def retry(
    fn: Callable[[], T],
    attempts: int = DEFAULT_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    timeout: Optional[float] = DEFAULT_TIMEOUT,
    exceptions: Tuple[Type[BaseException], ...] = (Exception,),
    description: str = "сетевой вызов",
) -> T:
    """Повторяет ``fn`` при ошибках с экспоненциальной задержкой.

    :param attempts: всего попыток (не меньше одной);
    :param backoff: база задержки; перед повтором N ждём ``backoff ** (N - 1)``;
    :param timeout: лимит на одну попытку в секундах (``None`` — без лимита,
        но тогда за ограничение времени отвечает сам вызов, напр. таймауты
        сокета paramiko);
    :param exceptions: какие исключения считать временными;
    :param description: текст для логов;
    :raises RetryError: если все попытки исчерпаны.
    """
    total = max(1, int(attempts))
    last_exc: Optional[BaseException] = None
    for attempt in range(1, total + 1):
        try:
            return call_with_timeout(fn, timeout)
        except exceptions as exc:
            last_exc = exc
            if attempt >= total:
                break
            delay = float(backoff) ** (attempt - 1)
            log.warning(
                "%s: попытка %d/%d не удалась (%s), повтор через %.1f с",
                description,
                attempt,
                total,
                exc,
                delay,
            )
            time.sleep(delay)
    raise RetryError(f"{description}: не удалось за {total} попыток") from last_exc
