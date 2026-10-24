"""Обмен музыкой с сервером youtubot по SFTP (paramiko).

Файловый контракт канала ``<channel_dir>`` на сервере:

- ``known.txt`` — локальная библиотека (по одному названию в строке);
- ``request.txt`` — поисковый запрос (вход для воркера youtubot);
- ``playlist.txt`` — манифест волны (по одному названию в строке);
- ``*.ogg``/``*.opus`` — готовые аудиотреки (обложки не забираем).

Радио пишет ``known.txt`` и ``request.txt`` (атомарно: ``<имя>.tmp`` + rename),
сервер формирует ``playlist.txt`` и докачивает аудио; радио забирает файлы и
``САМ`` удаляет скачанное медиа. ``request.txt`` клиент НЕ удаляет — это делает
воркер (см. ``docs/CONTRACT.md``). После воспроизведения локальные файлы
удаляются (см. playlist приложения).

paramiko импортируется лениво — модуль импортируется и без него. Подключение и
операции SFTP повторяются с backoff и ограничены таймаутами
(``connect_timeout``/``operation_timeout``), поэтому вызовы не зависают.

Каноническая спецификация протокола (формат манифеста, правила удаления,
дедуп, требование атомарной записи) — ``docs/CONTRACT.md`` в репо youtubot.
"""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import re
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

from . import netutil
from .config import NetConfig, YoutubotConfig

log = logging.getLogger(__name__)

#: Расширения, которые забираем с сервера (только аудио; обложки не нужны).
MEDIA_EXTENSIONS = frozenset({".ogg", ".opus"})

#: Минимальный размер валидного аудиофайла, байт.
MIN_AUDIO_SIZE = 10 * 1024

#: Маркеры «ничего не найдено» в манифесте youtubot.
_ERROR_MARKERS = ("🚫", "не найдено", "not found")

_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_NUMBER_RE = re.compile(r"\d+")
_DURATION_RE = re.compile(r"\d+:\d+")
_BRACKET_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES_RE = re.compile(r"\s+")

#: Шумовые основы из названий YouTube (совпадение по префиксу).
_NOISE_STEMS = (
    "клип",
    "премьер",
    "качеств",
    "высок",
    "официальн",
    "ремастер",
    "видео",
    "музык",
    "аудио",
    "новинк",
    "трек",
    "premiere",
    "quality",
    "official",
    "remaster",
    "video",
    "music",
    "audio",
    "lyric",
    "skit",
    "feat",
    "clip",
    "mood",
    "live",
)
_NOISE_EXACT = frozenset({"hd", "hq", "4k", "ft", "re", "rec", "mv"})
_YEAR_WORDS = frozenset({"год", "года", "году", "годов", "годы", "г", "гг", "лет"})


def _matches_noise_word(token: str) -> bool:
    """Токен — шумовое слово из существующих списков (точное/основа/слово-год)."""
    return (
        token in _NOISE_EXACT
        or token in _YEAR_WORDS
        or any(token.startswith(stem) for stem in _NOISE_STEMS)
    )


def _is_noise_token(token: str) -> bool:
    """Шумен ли токен внутри скобочной группы: слово-шум / год / число / длительность."""
    return (
        _YEAR_RE.fullmatch(token) is not None
        or _NUMBER_RE.fullmatch(token) is not None
        or _DURATION_RE.fullmatch(token) is not None
        or _matches_noise_word(token)
    )


def _is_noise_only_group(content: str) -> bool:
    """True, только если КАЖДЫЙ токен группы шумный (тогда группу дропаем целиком)."""
    tokens = content.split()
    return all(_is_noise_token(tok) for tok in tokens)


def _strip_noise_tokens(text: str) -> str:
    out = []
    for token in text.split():
        if _YEAR_RE.fullmatch(token):
            continue
        if _matches_noise_word(token):
            continue
        out.append(token)
    return " ".join(out)


def _letters_digits_spaces(text: str) -> str:
    """Оставляет только буквы, цифры и пробелы (эмодзи/символы/пунктуация — вон)."""
    text = _NON_WORD_RE.sub(" ", text)
    text = text.replace("_", " ")
    return _SPACES_RE.sub(" ", text)


def normalize_title(title: str) -> str:
    """Консервативная нормализация названия — КАНОН сервера youtubot.

    Должна совпадать с ``youtubot/src/youtubot/library.py:normalize_title``
    **посимвольно**: по этому ключу сервер понимает ``known.txt`` (что у нас уже
    есть) и матчит названия манифеста. Расхождение хотя бы в одном правиле
    разъезжает дедуп (см. ``docs/CONTRACT.md`` в репо youtubot).

    Порядок: lower-case → скобочные группы ``(…)``/``[…]``/``{…}`` удаляются
    ЦЕЛИКОМ, только если состоят из шума (шумовые слова/годы/числа/длительности),
    иначе их внутренний текст сохраняется без скобок → обрезка хвоста после
    ``•``/``@`` → только буквы+цифры+пробелы → выкидывание шумовых токенов.

    Для непустого входа результат не пустой: если после чистки ничего не
    осталось, берём «буквы+цифры+пробелы» исходной строки — защита от пустой
    нормализованной формы, которая ломает дедуп (``"" in n`` истинно всегда).
    """
    original = (title or "").lower()
    if not original:
        return ""

    def _replace_bracket(match: re.Match) -> str:
        inner = match.group(0)[1:-1]
        return " " if _is_noise_only_group(inner) else inner

    text = _BRACKET_RE.sub(_replace_bracket, original)
    for sep in ("•", "@"):
        if sep in text:
            text = text.split(sep, 1)[0]
    text = _letters_digits_spaces(text)
    result = _SPACES_RE.sub(" ", _strip_noise_tokens(text)).strip()
    if result:
        return result
    return _letters_digits_spaces(original).strip()


class YtFetcher:
    """Клиент SFTP-обмена с сервером youtubot."""

    def __init__(
        self,
        config: YoutubotConfig,
        net: Optional[NetConfig] = None,
    ) -> None:
        self.config = config
        self.net = net or NetConfig()
        self._ssh = None  # type: ignore[assignment]
        self._sftp = None  # type: ignore[assignment]

    # --- соединение ------------------------------------------------------

    def connect(self):
        """Открывает SSH/SFTP-сессию (идемпотентно), с повторами подключения."""
        if self._sftp is not None:
            return self._sftp
        if not self.config.host or not self.config.user:
            raise ValueError("youtubot: не заданы host/user в конфигурации")
        if not self.config.key_file and not self.config.password:
            raise ValueError("youtubot: не заданы ни password, ни key_file")
        return netutil.retry(
            self._open_session,
            attempts=self.net.attempts,
            backoff=self.net.backoff,
            timeout=None,  # попытку ограничивают connect/banner/auth таймауты paramiko
            description="подключение youtubot",
        )

    def _open_session(self):
        """Одна попытка открыть SSH/SFTP-сессию с проверкой host key."""
        import paramiko

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connect_kwargs = {
            "hostname": self.config.host,
            "port": self.config.port,
            "username": self.config.user,
            "timeout": self.config.connect_timeout,
            "banner_timeout": self.config.connect_timeout,
            "auth_timeout": self.config.connect_timeout,
        }
        if self.config.key_file:
            connect_kwargs["key_filename"] = str(self.config.key_file)
        else:
            connect_kwargs["password"] = self.config.password

        ssh.connect(**connect_kwargs)
        try:
            transport = ssh.get_transport()
            if self.config.host_key and transport is not None:
                server_key = transport.get_remote_server_key()
                if self.config.host_key not in (
                    server_key.get_base64(),
                    server_key.get_fingerprint(),
                ):
                    raise ValueError("youtubot: host key не совпал с ожидаемым")
            sftp = ssh.open_sftp()
            if transport is not None:
                transport.sock.settimeout(self.config.operation_timeout)
        except Exception:
            ssh.close()
            raise
        self._ssh = ssh
        self._sftp = sftp
        return sftp

    def _sftp_call(self, fn: Callable, description: str):
        """Выполняет операцию SFTP с повторами и переподключением.

        Каждая попытка ограничена таймаутом сокета (``operation_timeout`` из
        конфигурации youtubot), поэтому вызов не может висеть бесконечно.
        """
        def attempt():
            sftp = self.connect()
            try:
                return fn(sftp)
            except Exception:
                self.close()  # следующая попытка переподключится
                raise

        return netutil.retry(
            attempt,
            attempts=self.net.attempts,
            backoff=self.net.backoff,
            timeout=None,
            description=description,
        )

    def close(self) -> None:
        """Закрывает SFTP/SSH-сессию."""
        for resource in (self._sftp, self._ssh):
            if resource is not None:
                try:
                    resource.close()
                except Exception:  # noqa: BLE001
                    pass
        self._sftp = None
        self._ssh = None

    def __enter__(self) -> "YtFetcher":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _remote_path(self, name: str) -> str:
        """Полный удалённый путь к файлу канала."""
        return posixpath.join(self.config.channel_dir, name)

    # --- запись контракта ------------------------------------------------

    def write_known(self, titles: List[str]) -> None:
        """Загружает ``known.txt`` (снимок диска) на сервер.

        Пустой список пишет ПУСТОЙ файл (``""``), а не один перевод строки: так
        удаление всех локальных файлов доходит до сервера как «ничего не знаем».
        """
        text = "\n".join(str(t) for t in titles)
        if text:
            text += "\n"
        self._upload_text(self.config.known_filename, text)

    def write_request(self, query: str) -> None:
        """Загружает ``request.txt`` с поисковым запросом.

        Пустой/пробельный запрос НЕ загружаем: иначе сервер получил бы пустой
        ``request.txt`` (а при обрыве посреди записи — 0-байтный мусор).

        :raises ValueError: если запрос пуст (согласовано с ``submit_order``/веб-слоем).
        """
        text = str(query or "").strip()
        if not text:
            raise ValueError("Пустой запрос")
        self._upload_text(self.config.request_filename, text + "\n")

    def request(self, query: str, known_titles: Optional[List[str]] = None) -> None:
        """Пишет ``known.txt`` (если передан) и ``request.txt``."""
        if known_titles is not None:
            self.write_known(known_titles)
        self.write_request(query)

    def _upload_text(self, filename: str, text: str) -> None:
        """Загружает текстовый файл на сервер АТОМАРНО (temp + rename).

        Сначала пишем в удалённый ``<name>.tmp``, затем переименовываем в целевое
        имя. ``put`` открывает файл на запись с усечением, поэтому обрыв между
        открытием и записью оставил бы 0-байтный/частичный ``request.txt``; при
        temp+rename сервер видит файл только целиком после rename, а ``.tmp`` он
        игнорирует (чужая «медиа»-чистка его не трогает). Локальный временный файл
        и обёртка повторов (``_sftp_call``) — как раньше.
        """
        fd, tmp_name = tempfile.mkstemp(prefix="aiy_home_radio-", suffix=".txt")
        os.close(fd)  # mkstemp открывает дескриптор: закрываем (иначе Windows не даёт удалить)
        tmp = Path(tmp_name)
        remote = self._remote_path(filename)
        remote_tmp = remote + ".tmp"
        try:
            # Пишем UNIX-переводы строк независимо от платформы (контракт — LF).
            with open(tmp_name, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            self._sftp_call(
                lambda sftp: self._put_then_rename(sftp, str(tmp), remote_tmp, remote),
                f"загрузка {filename}",
            )
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _put_then_rename(sftp, local_path: str, remote_tmp: str, remote: str) -> None:
        """``put`` в ``remote_tmp``, затем rename в ``remote``; чистит temp при сбое."""
        try:
            sftp.put(local_path, remote_tmp)
        except Exception:  # noqa: BLE001 - обрыв записи: не оставляем мусор
            try:
                sftp.remove(remote_tmp)
            except Exception:  # noqa: BLE001
                pass
            raise
        try:
            posix_rename = getattr(sftp, "posix_rename", None)
            if callable(posix_rename):
                posix_rename(remote_tmp, remote)
            else:
                sftp.rename(remote_tmp, remote)
        except Exception:  # noqa: BLE001 - rename не удался: чистим temp
            try:
                sftp.remove(remote_tmp)
            except Exception:  # noqa: BLE001
                pass
            raise

    # --- чтение контракта ------------------------------------------------

    def read_playlist_raw(self) -> str:
        """Читает ``playlist.txt`` как есть (нужно для подписи манифеста).

        Пустая строка — файл недоступен (сеть/сервер).
        """
        remote = self._remote_path(self.config.playlist_filename)

        def op(sftp):
            with sftp.open(remote, "r") as handle:
                return handle.read()

        try:
            raw = self._sftp_call(op, "чтение playlist.txt")
        except netutil.RetryError as exc:
            log.warning("Не удалось прочитать playlist.txt: %s", exc)
            return ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        return raw

    def read_playlist(self) -> List[str]:
        """Читает ``playlist.txt`` и возвращает список названий треков.

        Строки-маркеры «ничего не найдено» отбрасываются.
        """
        raw = self.read_playlist_raw()
        titles: List[str] = []
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            if any(marker in text.lower() for marker in _ERROR_MARKERS):
                continue
            titles.append(text)
        return titles

    def remote_exists(self, filename: str) -> Optional[bool]:
        """Есть ли файл на сервере; ``None`` — не удалось проверить."""

        def op(sftp):
            try:
                sftp.stat(self._remote_path(filename))
                return True
            except OSError:
                return False

        try:
            return bool(self._sftp_call(op, f"проверка {filename}"))
        except netutil.RetryError as exc:
            log.warning("Не удалось проверить %s: %s", filename, exc)
            return None

    def request_pending(self) -> bool:
        """Висит ли на сервере НЕПУСТОЙ ``request.txt`` (активный запрос).

        Ноль байт — это НЕ след сервера: сервер во всех терминальных ветках
        (пустой запрос, ничего не найдено, всё известно, успех) удаляет
        ``request.txt``; 0-байтный файл оставляет только наш писатель при обрыве
        между ``open(wb)`` (усечение) и записью (сервер подчищает такой мусор на
        следующем такте). Пока он лежит, считаем запрос «съеденным» (``size == 0``
        → не pending), чтобы не блокировать ни добор волны, ни автозапрос новой.
        """
        remote = self._remote_path(self.config.request_filename)

        def op(sftp):
            # Отсутствие request.txt — ШТАТНОЕ состояние (сервер удаляет файл,
            # съев заказ). Не ретраим и не шумим WARNING; настоящие сетевые
            # сбои (не ENOENT) пробрасываем — их обработает обёртка повторов.
            try:
                stat = sftp.stat(remote)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError) or getattr(
                    exc, "errno", None
                ) == errno.ENOENT:
                    return 0
                raise
            return int(getattr(stat, "st_size", 0) or 0)

        try:
            size = self._sftp_call(op, "проверка request.txt")
        except Exception:  # noqa: BLE001 - сеть: запроса считаем нет
            return False
        return bool(size and size > 0)

    def list_remote_media(self) -> List[str]:
        """Список медиафайлов канала, отсортированный от старых к новым."""
        def op(sftp):
            return sftp.listdir_attr(self.config.channel_dir)

        try:
            entries = self._sftp_call(op, "чтение каталога канала")
        except netutil.RetryError as exc:
            log.warning("Не удалось прочитать каталог %s: %s", self.config.channel_dir, exc)
            return []

        media = [
            entry
            for entry in entries
            if Path(entry.filename).suffix.lower() in MEDIA_EXTENSIONS
        ]
        media.sort(key=lambda entry: entry.st_mtime or 0)
        return [entry.filename for entry in media]

    def channel_newest_mtime(self) -> Optional[float]:
        """mtime самого свежего файла канала (любого типа) или ``None``.

        Признак «жизни» сервера: работающий youtubot пишет в канал файлы
        (превью ``.jpg``, затем ``.ogg``), поэтому время самого свежего файла
        растёт; у зависшего сервера оно замирает.
        """

        def op(sftp):
            entries = sftp.listdir_attr(self.config.channel_dir)
            times = [float(getattr(e, "st_mtime", 0) or 0) for e in entries]
            return max(times) if times else None

        try:
            return self._sftp_call(op, "проверка свежести канала")
        except netutil.RetryError as exc:
            log.warning("Не удалось проверить свежесть канала: %s", exc)
            return None

    # --- скачивание / удаление ------------------------------------------

    def download(self, filename: str, local_dir: Path) -> Optional[Path]:
        """Скачивает файл канала в ``local_dir``; ``None`` при ошибке."""
        local_dir = Path(local_dir)
        local_dir.mkdir(parents=True, exist_ok=True)
        target = local_dir / Path(filename).name
        remote = self._remote_path(filename)

        def op(sftp):
            target.unlink(missing_ok=True)
            sftp.get(remote, str(target))
            return target

        try:
            self._sftp_call(op, f"скачивание {filename}")
        except netutil.RetryError as exc:
            log.warning("Не удалось скачать %s: %s", filename, exc)
            target.unlink(missing_ok=True)
            return None

        if target.suffix.lower() in {".ogg", ".opus"} and target.stat().st_size < MIN_AUDIO_SIZE:
            log.warning("Файл %s слишком мал — считаю битым", target.name)
            target.unlink(missing_ok=True)
            return None
        return target

    def delete_remote(self, filename: str) -> None:
        """Удаляет файл из каталога канала на сервере."""
        remote = self._remote_path(filename)
        try:
            self._sftp_call(lambda sftp: sftp.remove(remote), f"удаление {filename}")
        except netutil.RetryError as exc:
            log.warning("Не удалось удалить %s на сервере: %s", filename, exc)


def server_request_pending(fetcher, request_name: str) -> bool:
    """Висит ли на сервере активный (непустой) ``request.txt``.

    Предпочитает :meth:`YtFetcher.request_pending`: 0-байтный ``request.txt`` — это
    мусор от оборванной загрузки (наш писатель усекает файл при ``open(wb)``), а
    не «съеденный» запрос; сервер сам удаляет такие файлы. Для заглушек без этого
    метода откатывается к ``remote_exists``.
    """
    fn = getattr(fetcher, "request_pending", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001 - сервер внешний
            return False
    try:
        return fetcher.remote_exists(request_name) is True
    except Exception:  # noqa: BLE001
        return False
