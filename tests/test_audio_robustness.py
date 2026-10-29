"""Тесты устойчивости аудио-слоя: сериализация, дедлайны, атомарный кеш.

Каждый тест воспроизводит архитектурную дыру из ревью: старый код не
укладывался в дедлайн, открывал второй writer или терял временные файлы.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

import radio.tts as tts_module
from radio.audio import beep as beep_mod
from radio.audio import session as session_module
from radio.audio import stream as stream_module
from radio.audio.beep import BeepService
from radio.audio.ducking import AnnouncingFlag
from radio.audio.session import AudioSession
from radio.audio.stream import PcmWriter
from radio.config import AudioConfig, NetConfig
from radio.tts import TTS


class _Counter:
    """Контекстный менеджер со счётчиками входов/выходов."""

    def __init__(self) -> None:
        self.enters = 0
        self.exits = 0

    def __enter__(self):
        self.enters += 1
        return self

    def __exit__(self, *exc_info) -> bool:
        self.exits += 1
        return False


class _Writer:
    """Фейковый PcmWriter, уменьшающий счётчик открытых потоков."""

    def __init__(self, player: "_SerialPlayer") -> None:
        self._player = player

    def write(self, data) -> None:
        pass

    def write_silence(self, ms) -> None:
        pass

    def close(self) -> int:
        with self._player.lock:
            self._player.open -= 1
        return 0


class _SerialPlayer:
    """Плеер, замечающий ОДНОВРЕМЕННО открытые writer'ы."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.duck = _Counter()
        self.open = 0
        self.max_open = 0
        self.overlap = False
        self.opened = threading.Event()

    def ducked(self):
        return self.duck

    def open_writer(self) -> _Writer:
        with self.lock:
            self.open += 1
            self.max_open = max(self.max_open, self.open)
            if self.open > 1:
                self.overlap = True
            self.opened.set()
        return _Writer(self)

    def stream_file(self, path, writer, volume=None) -> None:
        # Первый writer ждёт второй: на старом коде (без замка объявления)
        # второй действительно откроется и тест увидит overlap.
        self.opened.wait(0.7)
        writer.write(b"pcm")

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        pass


def test_concurrent_speak_text_opens_at_most_one_writer() -> None:
    """Два потока не должны одновременно открывать второй pacat/writer."""
    player = _SerialPlayer()
    session = AudioSession(
        player, _Counter(), AnnouncingFlag(), lock_timeout=5.0
    )
    barrier = threading.Barrier(3)

    def run() -> None:
        barrier.wait(timeout=2.0)
        session.speak_text(
            lambda phrase: f"path:{phrase}", "Одна короткая фраза.", 40
        )

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=2.0)
    for thread in threads:
        thread.join(timeout=5.0)
        assert not thread.is_alive()

    assert player.max_open == 1
    assert player.overlap is False


class _HungProcess:
    """``pacat``, чей ``wait`` зависает и игнорирует timeout."""

    def __init__(self) -> None:
        self.stdin = _NullStdin()
        self.stdout = None
        self.stderr = _EmptyReader()
        self.returncode = None
        self.killed = False

    def wait(self, timeout=None):
        time.sleep(0.8)
        self.returncode = -9 if self.killed else 0
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class _NullStdin:
    def write(self, data) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _EmptyReader:
    def read(self):
        return b""

    def close(self) -> None:
        pass


def test_writer_close_is_bounded_and_kills_hung_process(monkeypatch) -> None:
    """``close(timeout=...)`` возвращается по дедлайну и убивает зависший pacat."""
    process = _HungProcess()
    monkeypatch.setattr(
        stream_module.subprocess, "Popen", lambda command, **kwargs: process
    )
    writer = PcmWriter()

    began = time.monotonic()
    code = writer.close(timeout=0.15)
    elapsed = time.monotonic() - began

    assert elapsed < 0.6, f"close завис на {elapsed:.2f} с"
    assert process.killed is True
    assert code != 0


class _StuckReader:
    """Отдаёт ОДИН блок PCM и замолкает (ffmpeg «висит»)."""

    def __init__(self) -> None:
        self.reads = 0
        self.release = threading.Event()
        self.closed = False

    def read(self, size=-1):
        self.reads += 1
        if self.reads == 1:
            return b"one"
        self.release.wait(3.0)
        return b""

    def close(self) -> None:
        self.closed = True
        self.release.set()


class _StuckFfmpeg:
    def __init__(self) -> None:
        self.stdout = _StuckReader()
        self.stderr = _EmptyReader()
        self.returncode = None
        self.killed = False
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        self.returncode = -9 if self.killed else 0
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.stdout.release.set()


class _CollectWriter:
    def __init__(self) -> None:
        self.chunks = []

    def write(self, data) -> None:
        self.chunks.append(data)


def test_stream_file_has_read_deadline_for_silent_ffmpeg(
    tmp_path, monkeypatch
) -> None:
    """Молчащий ffmpeg не держит объявление: выход по дедлайну и False."""
    path = tmp_path / "phrase.mp3"
    path.write_bytes(b"mp3")
    process = _StuckFfmpeg()
    monkeypatch.setattr(
        tts_module.subprocess,
        "Popen",
        lambda command, **kwargs: process,
    )
    monkeypatch.setattr(
        tts_module._DURATION_CACHE, "duration", lambda _path: None
    )
    monkeypatch.setattr(tts_module, "STREAM_MIN_TIMEOUT", 0.15)
    monkeypatch.setattr(tts_module, "STREAM_READ_MARGIN", 0.15)
    monkeypatch.setattr(tts_module, "STREAM_EXIT_TIMEOUT", 0.15)
    engine = TTS(AudioConfig(play_timeout=0.15), tmp_path)
    writer = _CollectWriter()

    began = time.monotonic()
    result = engine.stream_file(path, writer, 40)
    elapsed = time.monotonic() - began

    assert result is False
    assert elapsed < 1.0, f"stream_file завис на {elapsed:.2f} с"
    assert process.killed is True
    assert writer.chunks == [b"one"]


def test_stderr_flood_does_not_block_writer_close(monkeypatch) -> None:
    """200 КБ в stderr вычерпываются: ``close`` не ждёт переполненной трубы."""
    script = (
        "import sys; "
        "sys.stderr.buffer.write(b'x' * 200000); "
        "sys.stderr.buffer.flush()"
    )
    monkeypatch.setattr(
        stream_module,
        "build_stream_command",
        lambda *args, **kwargs: [sys.executable, "-c", script],
    )
    writer = PcmWriter()
    finished = []

    def close() -> None:
        finished.append(writer.close())

    thread = threading.Thread(target=close, daemon=True)
    thread.start()
    try:
        thread.join(timeout=3.0)
        assert not thread.is_alive(), "close завис на stderr-флуде"
        assert finished == [0]
    finally:
        writer._kill_process()


class _TimePlayer:
    """Плеер с временем каждого play_file (для замера сигнала отказа)."""

    def __init__(self) -> None:
        self.duck = _Counter()
        self.played = []
        self.times = {}

    def ducked(self):
        return self.duck

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        self.played.append(str(path))
        self.times[str(path)] = time.monotonic()


def test_abort_does_not_wait_for_running_synthesis() -> None:
    """Сбой фразы: сигнал отказа < 2 с, синтез соседа не блокирует, duck снят."""
    player = _TimePlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())
    release = threading.Event()
    second = "Вторая длинная фраза объявления для проверки."
    third = "Третья длинная фраза объявления для проверки."
    text = (
        "Первая длинная фраза объявления для проверки.\n"
        f"{second}\n{third}"
    )

    def synth(phrase: str) -> str:
        if phrase == second:
            raise RuntimeError("429")
        if phrase == third:
            release.wait(2.5)
            return f"path:{phrase}"
        return f"path:{phrase}"

    began = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="429"):
            session.speak_text(
                synth, text, 50, gap_ms=0, error_sound="r2d2.mp3"
            )
    finally:
        release.set()

    assert "r2d2.mp3" in player.times
    signal_at = player.times["r2d2.mp3"] - began
    assert signal_at < 2.0, f"сигнал отказа через {signal_at:.2f} с"
    assert (pauser.enters, pauser.exits) == (1, 1)
    # Duck объявления + короткий duck сигнала отказа: оба сняты.
    assert player.duck.enters == player.duck.exits
    assert player.duck.exits == 2


def test_speak_text_passes_explicit_first_path(tmp_path, monkeypatch) -> None:
    """Фраза 1, синтезированная первой, не получает путь фразы 0."""
    phrases = ["Первая фраза.", "Вторая фраза."]
    monkeypatch.setattr(
        session_module,
        "split_sentences",
        lambda text, limit=200: list(phrases),
    )

    def synth(text: str) -> Path:
        return tmp_path / f"{text}.mp3"

    captured = {}

    def fake_run(sequence, synthesize, play, **kwargs):
        captured.update(kwargs)
        # Обратный порядок: фраза 1 синтезируется РАНЬШЕ фразы 0.
        captured["second"] = synthesize(sequence[1])
        captured["first"] = synthesize(sequence[0])

    monkeypatch.setattr(session_module, "run_sequence", fake_run)

    class _PhrasePlayer:
        def __init__(self) -> None:
            self.duck = _Counter()

        def ducked(self):
            return self.duck

        def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
            pass

    session = AudioSession(_PhrasePlayer(), _Counter(), AnnouncingFlag())

    session.speak_text(synth, "Длинный текст.", duck=False)

    assert captured["second"] == tmp_path / f"{phrases[1]}.mp3"
    assert captured["first"] == tmp_path / f"{phrases[0]}.mp3"
    assert captured["first_path"] == tmp_path / f"{phrases[0]}.mp3"


def test_concurrent_synthesis_of_same_text_publishes_one_file(
    tmp_path, monkeypatch
) -> None:
    """Два потока на один текст: один синтез, целый файл, без ``.part``."""
    engine = TTS(AudioConfig(speech_attempts=1), tmp_path, NetConfig(backoff=0.0))
    calls = {"n": 0}
    guard = threading.Lock()
    second_started = threading.Event()

    def fake_attempt(text, lang, target) -> None:
        with guard:
            calls["n"] += 1
            number = calls["n"]
        if number == 1:
            # На старом коде второй поток войдёт в synth и разбудит первый;
            # на новом (per-key lock) он ждёт кеш, поэтому первый идёт дальше
            # по таймауту.
            second_started.wait(0.5)
        else:
            second_started.set()
        time.sleep(0.05)
        target.write_bytes(b"whole-mp3")

    monkeypatch.setattr(engine, "_synthesize_attempt", fake_attempt)
    barrier = threading.Barrier(3)
    results = []

    def run() -> None:
        barrier.wait(timeout=2.0)
        results.append(engine.synthesize("Погода"))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=2.0)
    for thread in threads:
        thread.join(timeout=5.0)
        assert not thread.is_alive()

    assert calls["n"] == 1
    target = engine.cache_path("Погода")
    assert target.read_bytes() == b"whole-mp3"
    assert results and all(path == target for path in results)
    assert list(tmp_path.glob("*.part")) == []


def test_beep_is_skipped_during_announcement(tmp_path, monkeypatch) -> None:
    """Писк не открывает второй pacat, пока идёт объявление."""
    spawned = []

    def popen(command, **kwargs):
        spawned.append(list(command))
        return _HungProcess()

    monkeypatch.setattr(beep_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(beep_mod.subprocess, "Popen", popen)
    service = BeepService(
        path=tmp_path / "beep.wav", announcing=lambda: True
    )

    service.play(50)

    assert spawned == []
    service.close()


def test_abort_discards_prefetched_transient_files(tmp_path, monkeypatch) -> None:
    """Прерванное объявление удаляет синтезированные, но не сыгранные файлы."""
    engine = TTS(AudioConfig(), tmp_path)
    paths = {}
    started_three = threading.Event()
    release_three = threading.Event()

    def synth(text: str) -> Path:
        # Файл появляется именно в момент синтеза (как в жизни). Если создавать
        # его заранее, тест начнёт «убирать» файл задачи, которая вообще не
        # стартовала, — и будет зависеть от скорости запуска потоков.
        if text == "three":
            started_three.set()
            release_three.wait(timeout=5.0)
        if text == "two":
            # «Два» падает, когда «три» уже в работе: prefetch не отменяем.
            assert started_three.wait(timeout=5.0)
            raise RuntimeError("429")
        path = tmp_path / f"{text}.mp3"
        path.write_bytes(b"mp3")
        engine._transient.add(path)
        paths[text] = path
        return path

    monkeypatch.setattr(
        session_module,
        "split_sentences",
        lambda text, limit=200: ["one", "two", "three"],
    )

    monkeypatch.setattr(engine, "synthesize", synth)

    class _PhrasePlayer:
        def __init__(self) -> None:
            self.duck = _Counter()

        def ducked(self):
            return self.duck

        def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
            pass

    session = AudioSession(_PhrasePlayer(), _Counter(), AnnouncingFlag())
    discarded = threading.Event()

    def discard(path) -> None:
        engine.discard_transient(path)
        if Path(path).name == "three.mp3":
            discarded.set()

    with pytest.raises(RuntimeError, match="429"):
        session.speak_text(
            engine.synthesize,
            "Длинный текст.",
            duck=False,
            discard=discard,
        )

    # Отпускаем синтез «три» уже после аборта: колбэк уборки обязан сработать.
    release_three.set()
    assert discarded.wait(2.0), "файл несыгранной фразы остался на диске"
    assert "three" in paths, "«три» не синтезировалась — уборку проверить нечем"
    assert not paths["three"].exists()
    assert paths["three"] not in engine._transient

