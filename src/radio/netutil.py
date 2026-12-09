"""Сетевые утилиты: повторы с backoff и жёсткий лимит времени вызова.

Используется для внешних вызовов (gTTS, SFTP), чтобы ни один шаг не мог
«зависнуть» навсегда: каждая попытка ограничена таймаутом, а неудачи
повторяются с экспоненциальной задержкой.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable, Optional, Tuple, Type, TypeVar, cast

log = logging.getLogger(__name__)

T = TypeVar("T")

#: Значения по умолчанию (совпадают с radio.config.NetConfig).
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 1.5
DEFAULT_TIMEOUT = 15.0

#: Имена исключений, которые означают «сеть недоступна» (DNS/соединение).
#: Проверяем и по имени: ``requests``/``urllib3`` не наследуются от встроенных
#: ``ConnectionError``.
_NETWORK_ERROR_NAMES = frozenset(
    {
        "gaierror",
        "herror",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "NewConnectionError",
        "ConnectTimeout",
        "ProxyError",
        "URLError",
    }
)


def is_network_error(exc: BaseException) -> bool:
    """True, если ошибка означает недоступность сети (а не таймаут ответа).

    Сетевые сбои (DNS, отказ в соединении, обрыв) - это то, что может
    «появиться и пропасть»: Wi-Fi вернулся, и повтор сработает. Таймаут сюда
    НЕ относится: он означает, что сеть есть, но отвечает медленно.
    """
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (socket.gaierror, ConnectionError)):
            return True
        if type(current).__name__ in _NETWORK_ERROR_NAMES:
            return True
        current = current.__cause__ or current.__context__
    return False


class RetryError(RuntimeError):
    """Все попытки сетевого вызова исчерпаны.

    ``attempts`` - сколько попыток РЕАЛЬНО сделано (с учётом ``attempts_for``:
    сетевой сбой может оборвать серию на третьей попытке из пяти).
    """

    def __init__(self, message: str, attempts: int = 0) -> None:
        super().__init__(message)
        self.attempts = int(attempts)



def call_with_timeout(fn: Callable[[], T], timeout: Optional[float]) -> T:
    """Вызывает ``fn()``, ожидая не дольше ``timeout`` секунд.

    Вызов идёт в отдельном daemon-потоке: если он не завершился вовремя,
    поднимается :class:`TimeoutError` и основной поток не блокируется.
    При ``timeout=None`` вызов выполняется синхронно.

    ВНИМАНИЕ: поток НЕ отменяется - Python не умеет прерывать поток, застрявший
    в сокете. Оставленный поток держит открытое соединение (SSL/SFTP/HTTP),
    пока сам вызов не завершится ошибкой, поэтому это последний рубеж.
    Предпочитайте таймауты на уровне клиента (``requests``/``paramiko``): они
    и обрывают операцию, и освобождают сокет. Оставленный поток пишется в
    журнал WARNING, чтобы утечку было видно.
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
        log.warning(
            "netutil: вызов не уложился в %.1f с; поток %s оставлен "
            "(сокет освободится по таймауту клиента)",
            timeout,
            thread.name,
        )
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
    attempts_for: Optional[Callable[[BaseException], int]] = None,
    backoff_for: Optional[Callable[[BaseException], float]] = None,
) -> T:
    """Повторяет ``fn`` при ошибках с экспоненциальной задержкой.

    :param attempts: всего попыток (не меньше одной);
    :param backoff: база задержки; перед повтором N ждём ``backoff ** (N - 1)``;
    :param timeout: лимит на одну попытку в секундах (``None`` - без лимита,
        но тогда за ограничение времени отвечает сам вызов, напр. таймауты
        сокета paramiko);
    :param exceptions: какие исключения считать временными;
    :param description: текст для логов;
    :param attempts_for: пересчёт числа попыток по типу ошибки (например,
        сетевые ошибки повторяем 3 раза, остальные - 5). Пересчёт идёт после
        каждой неудачи; ``None`` - всегда ``attempts``.
    :param backoff_for: пересчёт базы задержки по типу ошибки (сетевой обрыв
        лечится дольше, чем 429). ``None`` - всегда ``backoff``.
    :raises RetryError: если все попытки исчерпаны.
    """
    total = max(1, int(attempts))
    attempt = 1
    last_exc: Optional[BaseException] = None
    while True:
        try:
            return call_with_timeout(fn, timeout)
        except exceptions as exc:
            last_exc = exc
            if attempts_for is not None:
                try:
                    total = max(1, int(attempts_for(exc)))
                except Exception:  # noqa: BLE001 - классификатор не должен ломать retry
                    pass
            if attempt >= total:
                break
            base = float(backoff)
            if backoff_for is not None:
                try:
                    base = max(0.0, float(backoff_for(exc)))
                except Exception:  # noqa: BLE001 - классификатор не должен ломать retry
                    base = float(backoff)
            delay = base ** (attempt - 1)
            log.warning(
                "%s: попытка %d/%d не удалась (%s), повтор через %.1f с",
                description,
                attempt,
                total,
                exc,
                delay,
            )
            time.sleep(delay)
            attempt += 1
    raise RetryError(
        f"{description}: не удалось за {attempt} попыток", attempts=attempt
    ) from last_exc
