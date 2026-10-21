"""Межпроцессный замок объявлений.

``radio-web`` и ``radio-gpio`` — ДВА независимых процесса, каждый со своим
:class:`~radio.control.RadioController`. Внутрипроцессного ``threading.Lock`` в
:class:`~radio.audio.session.AudioSession` недостаточно: два процесса могут
одновременно открыть ``pacat`` на одну ALSA-карту и наложить объявления друг
на друга. Поэтому объявления сериализуются ещё и файловым advisory-замком.

Где живёт замок:

* путь по умолчанию — ``/run/radio/audio.lock``;
* если каталог не создаётся или недоступен (локальная разработка, Windows) —
  ``data/audio.lock`` рядом с корнем проекта;
* переменная окружения ``RADIO_AUDIO_LOCK`` переопределяет путь (удобно тестам).

Замок межпроцессный и переживает падение процесса: на POSIX используется
``fcntl.flock``, на Windows — эквивалент ``msvcrt.locking``. ОС снимает
блокировку при завершении процесса (в том числе аварийном), поэтому «протухших»
замков не бывает. Сам файл-замок НЕ удаляется при освобождении: удаление
создавало бы гонку на inode (новый процесс открыл бы новый файл, пока старый
держит старый).

Каждое взятие открывает СВОЙ файловый дескриптор. Это важно: ``flock``
привязан к открытому файлу, а не к процессу, поэтому два потока/экземпляра
одного процесса конфликтуют так же, как два процесса. Замок НЕ реентерабелен:
повторное взятие из того же потока упрётся в себя же и вернёт ``False`` по
таймауту, поэтому вложенных объявлений в коде быть не должно — владелец
объявления один (``RadioController.speak/play_sample/play_phrase``), а
вызывающий не берёт замок повторно.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional, Union

log = logging.getLogger(__name__)

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - ветка Windows/mac-без-fcntl
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


#: Путь по умолчанию на POSIX (tmpfs, доступен обоим сервисам).
DEFAULT_AUDIO_LOCK_PATH = Path("/run/radio/audio.lock")

#: Резервный путь рядом с проектом, если ``/run/radio`` недоступен.
FALLBACK_AUDIO_LOCK_PATH = Path(__file__).resolve().parents[3] / "data" / "audio.lock"

#: Переменная окружения для переопределения пути (тесты, нестандартная схема).
ENV_AUDIO_LOCK = "RADIO_AUDIO_LOCK"

_warned_no_backend = False
_warned_unavailable = False


def _warn_no_backend() -> None:
    """Однократный WARNING: ОС не умеет advisory-замки — работаем без них."""
    global _warned_no_backend
    if _warned_no_backend:
        return
    _warned_no_backend = True
    log.warning(
        "Межпроцессный замок аудио недоступен (нет fcntl/msvcrt) — "
        "объявления сериализуются только внутри процесса"
    )


def _warn_unavailable() -> None:
    """Однократный WARNING: не удалось открыть файл-замок ни по одному пути."""
    global _warned_unavailable
    if _warned_unavailable:
        return
    _warned_unavailable = True
    log.warning(
        "Межпроцессный замок аудио не открылся — объявления сериализуются "
        "только внутри процесса"
    )


def _try_lock(fd: int) -> bool:
    """Пробует взять неблокирующий замок; ``False`` — занят."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    if msvcrt is not None:  # pragma: no cover - выполняется на Windows
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return False


def _unlock(fd: int) -> None:
    """Снимает замок (ошибки не пробрасывает — закрытие fd всё равно снимет)."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - выполняется на Windows
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError as exc:  # noqa: BLE001 - освобождение не должно падать
        log.debug("Не удалось явно снять замок аудио: %s", exc)


class AudioLock:
    """Межпроцессный advisory-замок объявления.

    :param path: путь к файлу-замку; ``None`` — ``RADIO_AUDIO_LOCK`` либо путь
        по умолчанию (``/run/radio/audio.lock`` с фолбэком ``data/audio.lock``).
    :param timeout: сколько ждать освобождения, сек. ``0`` — не ждать.
    """

    def __init__(
        self, path: Optional[Union[str, Path]] = None, timeout: float = 0.0
    ) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self.timeout = max(0.0, float(timeout))
        self._fd: Optional[int] = None

    @property
    def path(self) -> Path:
        """Фактический путь первой попытки (для логов/диагностики)."""
        return self._candidates()[0]

    def _candidates(self) -> tuple:
        """Пути-кандидаты: явный/переменная окружения, иначе дефолт + фолбэк."""
        if self._explicit_path is not None:
            return (self._explicit_path,)
        env = os.environ.get(ENV_AUDIO_LOCK)
        if env and env.strip():
            return (Path(env).expanduser(),)
        if os.name == "nt":
            # /run — понятие POSIX; на Windows сразу берём путь рядом с проектом.
            return (FALLBACK_AUDIO_LOCK_PATH,)
        return (DEFAULT_AUDIO_LOCK_PATH, FALLBACK_AUDIO_LOCK_PATH)

    def _open_fd(self) -> Optional[int]:
        """Открывает файл-замок (создавая каталог); ``None`` — недоступен.

        Файл не удаляется и не обрезается: содержимое не важно, важен inode,
        на который навешивается advisory-блокировка.
        """
        for candidate in self._candidates():
            try:
                candidate.parent.mkdir(parents=True, exist_ok=True)
                return os.open(str(candidate), os.O_RDWR | os.O_CREAT, 0o666)
            except OSError as exc:
                log.debug("Замок аудио: путь %s недоступен: %s", candidate, exc)
        return None

    @property
    def locked(self) -> bool:
        """Взят ли замок этим экземпляром."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Пробует взять замок, ожидая не дольше :attr:`timeout`.

        Замок не реентерабелен (см. модульный докстринг).

        :returns: ``True`` — замок взят (или ОС не поддерживает замки — честный
            no-op); ``False`` — замок занят дольше таймаута.
        """
        if self._fd is not None:
            return True
        if fcntl is None and msvcrt is None:  # pragma: no cover - экзотическая ОС
            _warn_no_backend()
            return True

        fd = self._open_fd()
        if fd is None:
            _warn_unavailable()
            return True  # не блокируем объявления из-за проблем с путём

        deadline = time.monotonic() + self.timeout
        while True:
            if _try_lock(fd):
                self._fd = fd
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.close(fd)
                return False
            # Короткий шаг: не крутим CPU и быстро замечаем освобождение.
            time.sleep(min(0.05, remaining))

    def release(self) -> None:
        """Освобождает замок; повторный вызов безопасен."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            _unlock(fd)
        finally:
            try:
                os.close(fd)
            except OSError as exc:  # noqa: BLE001 - закрытие не критично
                log.debug("Замок аудио: ошибка закрытия fd: %s", exc)

    def __enter__(self) -> bool:
        """Входит в контекст; результат — удалось ли взять замок."""
        return self.acquire()

    def __exit__(self, *exc_info) -> bool:
        """Всегда отпускает замок; исключения не подавляет."""
        self.release()
        return False
