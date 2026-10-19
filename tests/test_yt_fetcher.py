"""Тесты атомарного писателя контракта (``request.txt`` / ``known.txt``)."""

from __future__ import annotations

import errno
import logging
from pathlib import Path

import pytest

from radio.config import NetConfig, YoutubotConfig
from radio.yt_fetcher import YtFetcher


class FakeSFTP:
    """Заглушка SFTP: записывает вызовы; ``rename`` может падать."""

    def __init__(self, fail_rename: bool = False):
        self.calls = []
        self.files = {}
        self.fail_rename = fail_rename

    def put(self, local, remote):
        self.calls.append(("put", remote))
        self.files[remote] = Path(local).read_bytes()

    def posix_rename(self, src, dst):
        self.calls.append(("posix_rename", src, dst))
        if self.fail_rename:
            raise OSError("rename failed")
        self.files[dst] = self.files.pop(src)

    def rename(self, src, dst):
        self.calls.append(("rename", src, dst))
        self.files[dst] = self.files.pop(src)

    def remove(self, remote):
        self.calls.append(("remove", remote))
        self.files.pop(remote, None)


class FakeSFTPPlain:
    """Заглушка без ``posix_rename`` — проверяем запасной ``rename``."""

    def __init__(self):
        self.calls = []
        self.files = {}

    def put(self, local, remote):
        self.calls.append(("put", remote))
        self.files[remote] = Path(local).read_bytes()

    def rename(self, src, dst):
        self.calls.append(("rename", src, dst))
        self.files[dst] = self.files.pop(src)


def _fetcher() -> YtFetcher:
    return YtFetcher(
        YoutubotConfig(channel_dir="downloads/pi"),
        NetConfig(attempts=1, backoff=0.0, timeout=5.0),
    )


def _patch(monkeypatch, fetcher, fake):
    """Подменяет ``_sftp_call``: выполняет операцию на заглушке один раз (без сети)."""
    monkeypatch.setattr(fetcher, "_sftp_call", lambda fn, description: fn(fake))


# --- request.txt: пустой запрос ------------------------------------------

def test_write_request_empty_raises_without_sftp(monkeypatch) -> None:
    """Пустой/пробельный запрос → ValueError, сервер не трогаем."""
    fetcher = _fetcher()
    fake = FakeSFTP()
    _patch(monkeypatch, fetcher, fake)

    with pytest.raises(ValueError):
        fetcher.write_request("")
    with pytest.raises(ValueError):
        fetcher.write_request("   ")

    assert fake.calls == []  # sftp не тронут


def test_write_request_uploads_trimmed_with_newline(monkeypatch) -> None:
    """Непустой запрос обрезается и загружается с завершающим переводом строки."""
    fetcher = _fetcher()
    fake = FakeSFTP()
    _patch(monkeypatch, fetcher, fake)

    fetcher.write_request("  Dolphin  ")

    remote = fetcher._remote_path("request.txt")
    assert fake.files[remote] == b"Dolphin\n"


# --- атомарность: temp + rename ------------------------------------------

def test_write_request_atomic_tmp_then_rename(monkeypatch) -> None:
    """Сначала ``put`` в ``<name>.tmp``, затем ``posix_rename`` в целевое имя."""
    fetcher = _fetcher()
    fake = FakeSFTP()
    _patch(monkeypatch, fetcher, fake)

    fetcher.write_request("Dolphin")

    remote = fetcher._remote_path("request.txt")
    remote_tmp = remote + ".tmp"
    assert ("put", remote_tmp) in fake.calls
    assert ("posix_rename", remote_tmp, remote) in fake.calls
    assert fake.files[remote] == b"Dolphin\n"


def test_write_known_atomic_tmp_then_rename(monkeypatch) -> None:
    """``known.txt`` пишется так же атомарно (temp + rename)."""
    fetcher = _fetcher()
    fake = FakeSFTP()
    _patch(monkeypatch, fetcher, fake)

    fetcher.write_known(["a", "b"])

    remote = fetcher._remote_path("known.txt")
    remote_tmp = remote + ".tmp"
    assert ("put", remote_tmp) in fake.calls
    assert ("posix_rename", remote_tmp, remote) in fake.calls
    assert fake.files[remote] == b"a\nb\n"


def test_write_request_falls_back_to_rename(monkeypatch) -> None:
    """Без ``posix_rename`` используется обычный ``rename``."""
    fetcher = _fetcher()
    fake = FakeSFTPPlain()
    _patch(monkeypatch, fetcher, fake)

    fetcher.write_request("Dolphin")

    remote = fetcher._remote_path("request.txt")
    remote_tmp = remote + ".tmp"
    assert ("put", remote_tmp) in fake.calls
    assert ("rename", remote_tmp, remote) in fake.calls
    assert fake.files[remote] == b"Dolphin\n"


def test_write_request_rename_failure_cleans_temp(monkeypatch) -> None:
    """Сбой rename: ``.tmp`` удаляется, целевой файл не публикуется."""
    fetcher = _fetcher()
    fake = FakeSFTP(fail_rename=True)
    _patch(monkeypatch, fetcher, fake)

    with pytest.raises(OSError):
        fetcher.write_request("Dolphin")

    remote = fetcher._remote_path("request.txt")
    remote_tmp = remote + ".tmp"
    assert ("remove", remote_tmp) in fake.calls
    assert remote_tmp not in fake.files
    assert remote not in fake.files


def test_write_request_put_failure_cleans_temp(monkeypatch) -> None:
    """Обрыв ``put`` (усечение + частичная запись): ``.tmp`` не остаётся."""
    fetcher = _fetcher()
    fake = FakeSFTP()
    real_put = fake.put

    def boom(local, remote):
        real_put(local, remote)  # успели частично записать
        raise OSError("upload aborted")

    fake.put = boom
    _patch(monkeypatch, fetcher, fake)

    with pytest.raises(OSError):
        fetcher.write_request("Dolphin")

    remote_tmp = fetcher._remote_path("request.txt") + ".tmp"
    assert ("remove", remote_tmp) in fake.calls
    assert remote_tmp not in fake.files


# --- контракт: клиент НЕ удаляет request.txt -----------------------------

def test_legacy_removers_absent() -> None:
    """``sync()``/``delete_request()`` удалены: ``request.txt`` удаляет воркер."""
    assert not hasattr(YtFetcher, "sync")
    assert not hasattr(YtFetcher, "delete_request")


# --- request.txt: отсутствие файла — не ошибка --------------------------

def _fetcher_retries(attempts: int = 3) -> YtFetcher:
    """Fetcher с несколькими попытками — проверяем, ретраится ли вызов."""
    return YtFetcher(
        YoutubotConfig(channel_dir="downloads/pi"),
        NetConfig(attempts=attempts, backoff=0.0, timeout=5.0),
    )


def test_request_pending_missing_file_no_retry_no_warning(monkeypatch, caplog) -> None:
    """Нет ``request.txt`` → одна попытка, ``False``, без WARNING (не ретраим)."""
    fetcher = _fetcher_retries(attempts=3)
    calls = []

    class Missing:
        def stat(self, remote):
            calls.append(remote)
            raise FileNotFoundError(errno.ENOENT, "No such file", remote)

    monkeypatch.setattr(fetcher, "connect", lambda: Missing())

    with caplog.at_level(logging.WARNING):
        assert fetcher.request_pending() is False

    assert calls == [fetcher._remote_path("request.txt")]  # ровно одна попытка
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_request_pending_network_error_still_retries(monkeypatch) -> None:
    """Настоящий сетевой сбой по-прежнему ретраится (не ENOENT)."""
    fetcher = _fetcher_retries(attempts=3)
    calls = []

    class Broken:
        def stat(self, remote):
            calls.append(remote)
            raise OSError(errno.ECONNRESET, "Connection reset")

    monkeypatch.setattr(fetcher, "connect", lambda: Broken())

    assert fetcher.request_pending() is False
    assert len(calls) == 3  # все попытки израсходованы


