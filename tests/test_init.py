"""Тесты инициализации при загрузке (radio.init): greet/amp/фазы/проверки.

Без реальных subprocess/PulseAudio/GPIO: команды, клиенты и часы инъектируются.
"""

from __future__ import annotations

import logging
from pathlib import Path

from radio import init
from radio.config import Config

# --- вспомогательные заглушки --------------------------------------------

class FakeResult:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode


class FakeRun:
    """Раннер команд: сопоставляет argv по префиксу, пишет все вызовы."""

    def __init__(self, responses=None, default=None):
        self.responses = responses or {}
        self.default = default or FakeResult()
        self.calls = []

    def __call__(self, args, timeout=None):
        self.calls.append(list(args))
        key = " ".join(args)
        for prefix, value in self.responses.items():
            if key.startswith(prefix):
                return value if isinstance(value, FakeResult) else FakeResult(**value)
        return self.default

    def called_with(self, prefix):
        return any(" ".join(c).startswith(prefix) for c in self.calls)


class FakeMPD:
    def __init__(self, state="stop", volume=40):
        self._state = state
        self._volume = volume
        self.paused = 0
        self.set_volumes = []

    def status(self):
        return {"state": self._state}

    def pause(self):
        self.paused += 1

    def volume(self):
        return self._volume

    def set_volume(self, value):
        self.set_volumes.append(value)
        self._volume = value


class FakeClock:
    """Монотонные часы с ручным сдвигом (для проверки бюджета init)."""

    def __init__(self, now: float = 0.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += float(seconds)

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeTTS:
    def __init__(self):
        self.calls = []

    def play_file(self, path, duck=False, volume=None, wait_pad=True, pad_ms=None):
        self.calls.append(("play", str(path), volume, wait_pad, pad_ms))

    def synthesize(self, text):
        self.calls.append(("synthesize", text))
        return Path("/tmp/speech.mp3")

    def speak(self, *args, **kwargs):
        raise AssertionError("TTS.speak удалён: речь идёт через AudioSession.speak_text")


# Реальные образцы вывода (PA 12.2 / Debian Buster).
_INFO_TEMPLATE = (
    "Server String: /run/user/1000/pulse/native\n"
    "Library Protocol Version: 32\n"
    "Server Protocol Version: 32\n"
    "Is Local: yes\n"
    "Client Index: 42\n"
    "Tile Size: 65472\n"
    "User Name: pi\n"
    "Host Name: raspberrypi\n"
    "Server Name: pulseaudio\n"
    "Server Version: 12.2\n"
    "Default Sample Specification: s16le 2ch 44100Hz\n"
    "Default Channel Map: front-left,front-right\n"
    "Default Sink: {default}\n"
    "Default Source: alsa_input.platform-soc_sound.stereo-fallback\n"
    "Cookie: 1a2b:3c4d\n"
)

_LIST_SINKS_TEMPLATE = (
    "Sink #0\n"
    "\tState: SUSPENDED\n"
    "\tName: alsa_output.platform-bcm2835_audio.analog-stereo\n"
    "\tDescription: bcm2835 Headphones\n"
    "\tDriver: module-alsa-card.c\n"
    "\tSample Specification: s16le 2ch 44100Hz\n"
    "\tChannel Map: front-left,front-right\n"
    "\tOwner Module: 7\n"
    "\tMute: no\n"
    "\tVolume: front-left: 65536 / 100% / 0.00 dB,   "
    "front-right: 65536 / 100% / 0.00 dB\n"
    "\t        balance 0.00\n"
    "\tBase Volume: 65536 / 100% / 0.00 dB\n"
    "Sink #1\n"
    "\tState: RUNNING\n"
    "\tName: {sink}\n"
    "\tDescription: voiceHAT\n"
    "\tDriver: module-alsa-card.c\n"
    "\tSample Specification: s16le 2ch 48000Hz\n"
    "\tChannel Map: front-left,front-right\n"
    "\tOwner Module: 9\n"
    "\tMute: {mute}\n"
    "\tVolume: front-left: 65536 / {volume}% / 0.00 dB,   "
    "front-right: 65536 / {volume}% / 0.00 dB\n"
    "\t        balance 0.00\n"
    "\tBase Volume: 65536 / 100% / 0.00 dB\n"
)


def _ready_responses(sink=None, default=None, muted=False, volume=100):
    sink = sink or init.VOICEHAT_SINK
    if default is None:
        default = sink
    return {
        "pactl info": FakeResult(
            stdout=_INFO_TEMPLATE.format(default=default)
        ),
        "pactl list short sinks": FakeResult(
            stdout=f"0\talsa_output.platform-bcm2835_audio.analog-stereo\tmodule\n"
            f"1\t{sink}\tmodule\n"
        ),
        "pactl list sinks": FakeResult(
            stdout=_LIST_SINKS_TEMPLATE.format(
                sink=sink, mute="yes" if muted else "no", volume=volume
            )
        ),
    }


# --- перенесённые из test_boot -------------------------------------------

def test_spell_ip_replaces_dots() -> None:
    assert init.spell_ip("192.168.2.224") == "192 168 2 224"


def test_spell_ip_unknown_without_dots() -> None:
    assert init.spell_ip("неизвестен") == "неизвестен"


def test_greeting_text_includes_spelled_ip() -> None:
    text = init.greeting_text("10.0.0.5", hour=9)
    assert "10 0 0 5" in text
    assert "Я домашнее радио." in text
    assert text.endswith("Мой адрес: 10 0 0 5")


def test_greeting_text_windows() -> None:
    assert init.greeting_text("1.2.3.4", hour=4).startswith("Доброй ночи!")
    assert init.greeting_text("1.2.3.4", hour=5).startswith("Доброе утро!")
    assert init.greeting_text("1.2.3.4", hour=11).startswith("Доброе утро!")
    assert init.greeting_text("1.2.3.4", hour=12).startswith("Добрый день!")
    assert init.greeting_text("1.2.3.4", hour=16).startswith("Добрый день!")
    assert init.greeting_text("1.2.3.4", hour=17).startswith("Добрый вечер!")
    assert init.greeting_text("1.2.3.4", hour=22).startswith("Добрый вечер!")
    assert init.greeting_text("1.2.3.4", hour=23).startswith("Доброй ночи!")
    assert init.greeting_text("1.2.3.4", hour=0).startswith("Доброй ночи!")


def test_greeting_text_default_hour_uses_now() -> None:
    assert init.greeting_text("1.2.3.4").endswith("1 2 3 4")


def test_greeting_text_with_city() -> None:
    """Город встаёт перед IP в «Мой адрес: …»."""
    text = init.greeting_text("192.168.2.224", hour=9, city="Пенза")
    assert text.endswith("Мой адрес: Пенза, 192 168 2 224")


def test_greeting_text_blank_city_is_ignored() -> None:
    """Пустой город не добавляет лишнюю запятую."""
    assert init.greeting_text("1.2.3.4", hour=9, city="  ").endswith(
        "Мой адрес: 1 2 3 4"
    )


def _geo_runner(tmp_path, cfg) -> "init.InitRunner":
    """InitRunner с минимумом заглушек — для проверки чтения geo.json."""
    return init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="GEO",
        report_path=tmp_path / "init_report.json",
        tts=FakeTTS(),
        mpd=FakeMPD(),
    )


def test_geo_city_reads_geo_json(tmp_path) -> None:
    """Город для приветствия берётся из geo.json."""
    import json

    cfg = Config()
    cfg.geo.out_file = tmp_path / "geo.json"
    cfg.geo.out_file.write_text(
        json.dumps({"city": "Пенза"}), encoding="utf-8"
    )
    assert _geo_runner(tmp_path, cfg)._geo_city() == "Пенза"


def test_geo_city_missing_file(tmp_path) -> None:
    """Нет geo.json -> город не называем, без исключения."""
    cfg = Config()
    cfg.geo.out_file = tmp_path / "nope.json"
    assert _geo_runner(tmp_path, cfg)._geo_city() is None


def test_geo_city_disabled(tmp_path) -> None:
    """geo.enabled=false -> город не читаем."""
    import json

    cfg = Config()
    cfg.geo.enabled = False
    cfg.geo.out_file = tmp_path / "geo.json"
    cfg.geo.out_file.write_text(json.dumps({"city": "Пенза"}), encoding="utf-8")
    assert _geo_runner(tmp_path, cfg)._geo_city() is None


def test_ensure_amp_best_effort(monkeypatch) -> None:
    monkeypatch.setattr(init.amp, "ensure_amp", lambda pin: True)
    assert init.ensure_amp(Config()) is True

    def boom(pin):
        raise RuntimeError("нет GPIO")

    monkeypatch.setattr(init.amp, "ensure_amp", boom)
    assert init.ensure_amp(Config()) is False


def test_resolve_ip_returns_non_empty_string() -> None:
    address = init.resolve_ip()
    assert isinstance(address, str) and address


def test_resolve_ip_prefers_default_route(monkeypatch) -> None:
    """Адрес для приветствия — тот, через который есть интернет (SSH/веб)."""
    monkeypatch.setattr(init, "_route_source_ipv4", lambda: "192.168.1.109")
    monkeypatch.setattr(init, "interface_ipv4", lambda iface: "192.168.4.1")
    assert init.resolve_ip() == "192.168.1.109"


def test_resolve_ip_skips_ap_address(monkeypatch) -> None:
    """192.168.4.1 — шлюз точки доступа, из домашней сети он недоступен."""
    monkeypatch.setattr(init, "_route_source_ipv4", lambda: None)

    def fake_iface(name: str):
        return {"wlan0": "192.168.4.1", "eth0": "192.168.1.109"}.get(name)

    monkeypatch.setattr(init, "interface_ipv4", fake_iface)
    assert init.resolve_ip() == "192.168.1.109"


def test_resolve_ip_falls_back_to_ap_when_nothing_else(monkeypatch) -> None:
    monkeypatch.setattr(init, "_route_source_ipv4", lambda: None)
    monkeypatch.setattr(init, "interface_ipv4", lambda iface: "192.168.4.1" if iface == "wlan0" else None)
    monkeypatch.setattr(init, "_hostname_ipv4", lambda: None)
    assert init.resolve_ip() == "192.168.4.1"


def test_route_source_ipv4_parses_src(monkeypatch) -> None:
    class _Res:
        stdout = "1.1.1.1 via 192.168.1.1 dev eth0 src 192.168.1.109 uid 1000\n"

    monkeypatch.setattr(init.subprocess, "run", lambda *a, **k: _Res())
    assert init._route_source_ipv4() == "192.168.1.109"


def test_target_sink_default_and_explicit() -> None:
    cfg = Config()
    assert init.target_sink(cfg) == init.VOICEHAT_SINK  # @DEFAULT_SINK@ → voiceHAT
    cfg.audio.sink = "alsa_output.explicit"
    assert init.target_sink(cfg) == "alsa_output.explicit"


# --- парсеры --------------------------------------------------------------

def test_parse_helpers() -> None:
    assert init.parse_cards(" 1 [sndrpigooglevoi]: RPi-simple\n") == [(1, "sndrpigooglevoi")]
    assert init.parse_short_sinks("0\talsa_output.x\tmod\n") == ["alsa_output.x"]
    assert init.parse_default_sink("alsa_output.x\n") == "alsa_output.x"
    assert init.parse_hw_ptr("state: RUNNING\nhw_ptr: 12345\n") == 12345
    assert init.parse_pcm_state("state: RUNNING\n") == "RUNNING"
    assert init.parse_percent("Volume: 75%") == 75
    assert init.parse_mute("Mute: no") is False
    assert init.parse_mute("Mute: yes") is True
    assert init.parse_hw_ptr("нет") is None


def test_sink_input_running() -> None:
    text = (
        "Sink Input #7\n\tState: RUNNING\n\tProperties:\n"
        '\t\tapplication.name = "ffmpeg"\n'
    )
    assert init.sink_input_running(text, "ffmpeg") is True
    assert init.sink_input_running(text, "mpd") is False


# --- PA 12.2: парсеры pactl info / list sinks ----------------------------

def test_parse_default_sink_info_real_sample() -> None:
    """``Default Sink:`` из реального ``pactl info`` (PA 12.2)."""
    text = _INFO_TEMPLATE.format(default=init.VOICEHAT_SINK)
    assert init.parse_default_sink_info(text) == init.VOICEHAT_SINK
    assert init.parse_default_sink_info("Default Sink: other\n") == "other"


def test_parse_default_sink_info_failed_command_is_none() -> None:
    """Провал команды не должен давать ложное имя."""
    assert init.parse_default_sink_info("No valid command specified.\n") is None
    assert init.parse_default_sink_info("") is None


def test_parse_sink_mute_second_block() -> None:
    """``Mute:`` берём из блока ИМЕННО нужного sink'а (он второй)."""
    text = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="no", volume=100
    )
    assert init.parse_sink_mute(text, init.VOICEHAT_SINK) is False
    assert init.parse_sink_mute(text, "alsa_output.platform-bcm2835_audio.analog-stereo") is False

    muted = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="yes", volume=100
    )
    assert init.parse_sink_mute(muted, init.VOICEHAT_SINK) is True


def test_parse_sink_mute_missing_is_none() -> None:
    text = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="no", volume=100
    )
    assert init.parse_sink_mute(text, "alsa_output.unknown") is None
    assert init.parse_sink_mute("No valid command specified.\n", init.VOICEHAT_SINK) is None
    assert init.parse_sink_mute("", init.VOICEHAT_SINK) is None


def test_parse_sink_volume_percent_second_block() -> None:
    text = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="no", volume=100
    )
    assert init.parse_sink_volume_percent(text, init.VOICEHAT_SINK) == 100

    quiet = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="no", volume=0
    )
    assert init.parse_sink_volume_percent(quiet, init.VOICEHAT_SINK) == 0


def test_parse_sink_volume_percent_missing_is_none() -> None:
    text = _LIST_SINKS_TEMPLATE.format(
        sink=init.VOICEHAT_SINK, mute="no", volume=100
    )
    assert init.parse_sink_volume_percent(text, "alsa_output.unknown") is None
    assert (
        init.parse_sink_volume_percent(
            "No valid command specified.\n", init.VOICEHAT_SINK
        )
        is None
    )


# --- classify_probe -------------------------------------------------------

def test_classify_probe_delta() -> None:
    assert init.classify_probe([100, 150], True) == "ok"     # растёт
    assert init.classify_probe([100, 100], True) == "fail"   # замер
    assert init.classify_probe([None, None], None) == "ambiguous"
    assert init.classify_probe([None, None], False) == "fail"  # sink-input не создан


def test_verify_played_ok(monkeypatch) -> None:
    """Положительный прирост hw_ptr → ok."""
    runner = init.InitRunner(
        Config(),
        run=FakeRun(),
        boot_id="b",
        card_indexer=lambda: 0,
        player_resolver=lambda p: "ffmpeg",
    )
    seq = iter([100, 150])
    outcome = runner.verify_played(
        Path("/tmp/_probe.wav"),
        play=lambda: None,
        hw_ptr=lambda: next(seq),
        sink_inputs=lambda: (
            'Sink Input #7\n\tState: RUNNING\n\t\tapplication.name = "ffmpeg"\n'
        ),
        sleep=lambda s: None,
    )
    assert outcome["result"] == "ok"


def test_verify_played_flat_is_fail(monkeypatch) -> None:
    runner = init.InitRunner(Config(), run=FakeRun(), boot_id="b", card_indexer=lambda: 0)
    seq = iter([100, 100])
    outcome = runner.verify_played(
        Path("/tmp/_probe.wav"),
        play=lambda: None,
        hw_ptr=lambda: next(seq),
        sink_inputs=lambda: (
            'Sink Input #7\n\tState: RUNNING\n\t\tapplication.name = "ffmpeg"\n'
        ),
        sleep=lambda s: None,
    )
    assert outcome["result"] == "fail"


def test_verify_played_ambiguous_is_done(monkeypatch) -> None:
    """Нет данных (hw_ptr недоступен, sink-input всё же был) → ambiguous."""
    runner = init.InitRunner(
        Config(),
        run=FakeRun(),
        boot_id="b",
        # Плеер задаём явно: тест не должен зависеть от ffmpeg в окружении.
        player_resolver=lambda path: "ffmpeg",
        card_indexer=lambda: None,
    )
    outcome = runner.verify_played(
        Path("/tmp/_probe.wav"),
        play=lambda: None,
        hw_ptr=lambda: None,
        sink_inputs=lambda: (
            'Sink Input #7\n\tState: RUNNING\n\t\tapplication.name = "ffmpeg"\n'
        ),
        sleep=lambda s: None,
    )
    assert outcome["result"] == "ambiguous"


# --- chain_ready ----------------------------------------------------------

def test_chain_ready_all_good() -> None:
    runner = init.InitRunner(
        Config(),
        run=FakeRun(_ready_responses()),
        boot_id="b",
        card_indexer=lambda: 0,
        player_resolver=lambda p: "ffmpeg",
        amp_reader=lambda pin: 1,
    )
    result = runner.chain_ready()
    assert result["ok"] is True
    assert all(result["checks"].values())


def test_chain_ready_detects_bad_amp() -> None:
    runner = init.InitRunner(
        Config(),
        run=FakeRun(_ready_responses()),
        boot_id="b",
        card_indexer=lambda: 0,
        player_resolver=lambda p: "ffmpeg",
        amp_reader=lambda pin: 0,
    )
    result = runner.chain_ready()
    assert result["ok"] is False
    assert result["checks"]["amp"] is False


def _chain(cfg=None, **responses):
    run = FakeRun(_ready_responses(**responses))
    runner = init.InitRunner(
        cfg or Config(),
        run=run,
        boot_id="b",
        card_indexer=lambda: 0,
        player_resolver=lambda p: "ffmpeg",
        amp_reader=lambda pin: 1,
    )
    return run, runner


def test_chain_ready_uses_only_pa12_commands() -> None:
    """На PA 12.2 нет ``get-default-sink``/``get-sink-*`` — их не должно быть."""
    run, runner = _chain()
    result = runner.chain_ready()

    assert result["ok"] is True
    assert not any(" ".join(c).startswith("pactl get-") for c in run.calls)
    assert run.called_with("pactl info")
    assert run.called_with("pactl list short sinks")
    assert run.called_with("pactl list sinks")


def test_chain_ready_missing_default_sink() -> None:
    _, runner = _chain(default="alsa_output.platform-bcm2835_audio.analog-stereo")
    result = runner.chain_ready()
    assert result["ok"] is False
    assert result["checks"]["default_sink"] is False


def test_chain_ready_muted_sink() -> None:
    _, runner = _chain(muted=True)
    result = runner.chain_ready()
    assert result["ok"] is False
    assert result["checks"]["unmuted"] is False
    assert result["checks"]["volume"] is True


def test_chain_ready_zero_volume() -> None:
    _, runner = _chain(volume=0)
    result = runner.chain_ready()
    assert result["ok"] is False
    assert result["checks"]["volume"] is False


# --- volume policy --------------------------------------------------------

def test_volume_sets_sink_and_leaves_mpd(tmp_path) -> None:
    """sink → sink_volume; MPD не трогаем, если громкость при старте не задана."""
    cfg = Config()
    cfg.audio.sink_volume = 80
    cfg.audio.boot_volume = None
    cfg.boot.volume = None
    run = FakeRun(
        {"pactl list sink-inputs": FakeResult(stdout='Sink Input #7\n\t\tapplication.name = "Music Player Daemon"\n')}
    )
    mpd = FakeMPD()
    runner = init.InitRunner(cfg, run=run, boot_id="b", mpd=mpd)

    runner.p5_volume()

    assert run.called_with("pactl set-sink-volume " + init.VOICEHAT_SINK + " 80%")
    assert run.called_with("pactl set-sink-mute " + init.VOICEHAT_SINK + " 0")
    assert run.called_with("pactl set-sink-input-volume 7 100%")
    assert mpd.set_volumes == []  # boot_volume is None → MPD не трогаем


def test_volume_sets_mpd_when_boot_volume(tmp_path) -> None:
    cfg = Config()
    cfg.audio.boot_volume = 55
    run = FakeRun()
    mpd = FakeMPD()
    runner = init.InitRunner(cfg, run=run, boot_id="b", mpd=mpd)

    runner.p5_volume()

    assert mpd.set_volumes == [55]


def test_volume_uses_boot_volume_when_audio_boot_none() -> None:
    """Нет audio.boot_volume — громкость MPD берётся из boot.volume (20 при включении)."""
    cfg = Config()
    cfg.audio.boot_volume = None
    cfg.boot.volume = 20
    run = FakeRun()
    mpd = FakeMPD()
    runner = init.InitRunner(cfg, run=run, boot_id="b", mpd=mpd)

    runner.p5_volume()

    assert mpd.set_volumes == [20]


# --- greeting volume + idempotency ---------------------------------------

def test_greeting_volume_explicit() -> None:
    cfg = Config()
    cfg.boot.volume = 70
    runner = init.InitRunner(cfg, run=FakeRun(), boot_id="b", mpd=FakeMPD())
    assert runner._greeting_volume() == 70


def test_greeting_volume_from_mpd_headroom() -> None:
    cfg = Config()
    cfg.audio.announce_headroom = 10
    runner = init.InitRunner(cfg, run=FakeRun(), boot_id="b", mpd=FakeMPD(volume=40))
    assert runner._greeting_volume() == 50
    runner2 = init.InitRunner(cfg, run=FakeRun(), boot_id="b", mpd=FakeMPD(volume=-1))
    assert runner2._greeting_volume() is None


def test_greeting_is_idempotent_within_boot(tmp_path) -> None:
    """Повторный запуск в том же boot_id не озвучивает приветствие снова."""
    report = tmp_path / "init_report.json"
    cfg = Config()
    cfg.paths.sounds_dir = tmp_path
    (tmp_path / "r2d2.mp3").write_bytes(b"x")  # джингл на месте

    tts1 = FakeTTS()
    runner1 = init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="BOOT1",
        report_path=report,
        tts=tts1,
        mpd=FakeMPD(),
        network_wait=lambda **k: True,
        ip_resolver=lambda: "1.2.3.4",
    )
    runner1.p7_greeting()
    runner1._write_report()
    synth_calls = [c for c in tts1.calls if c[0] == "synthesize"]
    play_calls = [c for c in tts1.calls if c[0] == "play"]
    assert synth_calls  # приветствие синтезировано через AudioSession.speak_text
    assert len(play_calls) == len(synth_calls) + 2  # речь + два джингла
    assert all(c[0] != "speak" for c in tts1.calls)

    tts2 = FakeTTS()
    runner2 = init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="BOOT1",  # тот же загруз
        report_path=report,
        tts=tts2,
        mpd=FakeMPD(),
        network_wait=lambda **k: True,
        ip_resolver=lambda: "1.2.3.4",
    )
    runner2.p7_greeting()
    assert tts2.calls == []  # уже озвучено в этом загрузе

    # Новый загруз — снова озвучиваем.
    tts3 = FakeTTS()
    runner3 = init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="BOOT2",
        report_path=report,
        tts=tts3,
        mpd=FakeMPD(),
        network_wait=lambda **k: True,
        ip_resolver=lambda: "1.2.3.4",
    )
    runner3.p7_greeting()
    assert [c[0] for c in tts3.calls].count("synthesize") == len(synth_calls)


def test_greeting_wait_pad_only_on_final_jingle(tmp_path) -> None:
    """jingle1 и речь — без ожидания пада; финальный jingle2 — с полным."""
    cfg = Config()
    cfg.paths.sounds_dir = tmp_path
    (tmp_path / "r2d2.mp3").write_bytes(b"x")
    tts = FakeTTS()
    runner = init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="b",
        report_path=tmp_path / "r.json",
        tts=tts,
        mpd=FakeMPD(),
        network_wait=lambda **k: True,
        ip_resolver=lambda: "1.2.3.4",
    )
    runner.p7_greeting()
    assert tts.calls[0][0] == "play"
    assert tts.calls[-1][0] == "play"
    assert tts.calls[0][3] is False  # jingle1: wait_pad=False
    assert tts.calls[-1][3] is True  # jingle2: полный пад (хвост защищён)
    speech_plays = [c for c in tts.calls if c[0] == "play" and c[1] == str(Path("/tmp/speech.mp3"))]
    assert speech_plays  # речь сыграна
    assert all(c[3] is False and c[4] == 0 for c in speech_plays)  # pad_ms=0, без пада


def test_greeting_goes_through_audio_session_speak_text(tmp_path, monkeypatch) -> None:
    """Приветствие init идёт единым путём AudioSession.speak_text (не TTS.speak)."""
    cfg = Config()
    cfg.paths.sounds_dir = tmp_path
    tts = FakeTTS()
    seen = []

    class SpySession(init.AudioSession):
        def speak_text(self, synthesize, text, volume=None, **kwargs):
            seen.append((synthesize, text, volume, kwargs))
            return super().speak_text(synthesize, text, volume=volume, **kwargs)

    monkeypatch.setattr(init, "AudioSession", SpySession)
    runner = init.InitRunner(
        cfg,
        run=FakeRun(),
        boot_id="b",
        report_path=tmp_path / "r.json",
        tts=tts,
        mpd=FakeMPD(),
        network_wait=lambda **k: True,
        ip_resolver=lambda: "1.2.3.4",
    )

    runner.p7_greeting()

    assert len(seen) == 1
    synthesize, text, volume, kwargs = seen[0]
    assert synthesize.__self__ is tts
    assert "Я домашнее радио." in text and text.endswith("1 2 3 4")
    assert volume == runner._greeting_volume()
    assert kwargs["duck"] is False
    assert [c[0] for c in tts.calls].count("synthesize") > 0


# --- greeting budget ------------------------------------------------------


def _greeting_runner(tmp_path, clock, tts, network_wait=None):
    """Раннер для P7 с ручными часами и временным отчётом."""
    cfg = Config()
    cfg.paths.sounds_dir = tmp_path
    return init.InitRunner(
        cfg,
        run=FakeRun(),
        clock=clock,
        sleep=clock.sleep,
        boot_id="b",
        report_path=tmp_path / "r.json",
        tts=tts,
        mpd=FakeMPD(),
        network_wait=network_wait or (lambda **k: True),
        ip_resolver=lambda: "1.2.3.4",
    )


def test_greeting_skipped_when_budget_exhausted(tmp_path, caplog) -> None:
    """Остаток < минимума: WARNING, никакого TTS/сети, фаза завершается штатно."""
    clock = FakeClock(100.0)
    tts = FakeTTS()
    waits = []
    runner = _greeting_runner(
        tmp_path, clock, tts, network_wait=lambda **k: waits.append(k)
    )
    deadline = clock.now + init._GREETING_MIN_BUDGET - 1.0

    with caplog.at_level(logging.WARNING):
        status = runner.p7_greeting(deadline=deadline)

    assert status == "skipped"
    assert waits == []  # сеть даже не трогали
    assert tts.calls == []  # ни джинглов, ни синтеза
    assert "приветствие пропущено: бюджет инициализации исчерпан" in caplog.text
    greeting = runner.report["greeting"]
    assert greeting["skipped"] is True
    assert greeting["reason"] == "budget"


def test_greeting_network_wait_capped_by_budget(tmp_path) -> None:
    """Ожидание сети ограничено остатком бюджета за вычетом резерва на речь."""
    clock = FakeClock(0.0)
    waits = []
    runner = _greeting_runner(
        tmp_path, clock, FakeTTS(), network_wait=lambda **k: waits.append(k)
    )

    # Остаток 40 с: 10 с резервируем на фразу → ждём не 45, а 30 с.
    runner.p7_greeting(deadline=clock.now + 40.0)

    assert waits == [{"timeout": 30.0}]
    assert runner.report["greeting"]["skipped"] is False


def test_greeting_does_not_extend_budget_and_completes(tmp_path) -> None:
    """Медленные синтез/проигрывание не продлевают бюджет, но фаза завершается."""
    clock = FakeClock(0.0)
    waits = []

    class SlowTTS(FakeTTS):
        """Каждый шаг «съедает» 16 с — больше остатка после старта P7."""

        def play_file(
            self, path, duck=False, volume=None, wait_pad=True, pad_ms=None
        ):
            clock.advance(16.0)
            return super().play_file(
                path,
                duck=duck,
                volume=volume,
                wait_pad=wait_pad,
                pad_ms=pad_ms,
            )

        def synthesize(self, text):
            clock.advance(16.0)
            return super().synthesize(text)

    cfg = Config()
    cfg.paths.sounds_dir = tmp_path
    (tmp_path / "r2d2.mp3").write_bytes(b"x")  # джингл на месте
    runner = _greeting_runner(
        tmp_path, clock, SlowTTS(), network_wait=lambda **k: waits.append(k)
    )

    status = runner.p7_greeting(deadline=clock.now + init._GREETING_MIN_BUDGET + 1.0)

    assert status == "ok"  # бюджет кончился, но фазу не обрываем
    assert waits == []  # сеть уже не ждём: остаток ушёл на джингл
    assert runner.report["greeting"]["skipped"] is False
    assert runner.report["greeting"]["jingle2"] is True  # приветствие доиграно


def test_run_passes_absolute_deadline_to_greeting(tmp_path, monkeypatch) -> None:
    """run() передаёт P7 абсолютный дедлайн всего init (бюджет не продлевается)."""
    clock = FakeClock(0.0)
    runner = _greeting_runner(tmp_path, clock, FakeTTS())
    for name in (
        "p0_preflight",
        "p1_card",
        "p2_pa_sink",
        "p3_amp",
        "p4_mpd",
        "p5_volume",
        "p6_verify",
    ):
        monkeypatch.setattr(runner, name, lambda: "ok")
    captured = {}

    def fake_greeting(deadline=None):
        captured["deadline"] = deadline
        return "ok"

    monkeypatch.setattr(runner, "p7_greeting", fake_greeting)

    report = runner.run()

    assert captured["deadline"] == runner._total_deadline
    assert report["phases"]["p7"] == "ok"


def test_probe_is_silent_without_pad_wait() -> None:
    """Проба: volume=0, pad_ms=0, wait_pad=False (без бипа и 3-с зазора)."""
    tts = FakeTTS()
    runner = init.InitRunner(
        Config(),
        run=FakeRun(),
        boot_id="b",
        tts=tts,
        card_indexer=lambda: 0,
        player_resolver=lambda p: "ffmpeg",
    )
    runner.verify_played(
        Path("/tmp/_probe.wav"),
        hw_ptr=lambda: None,
        sink_inputs=lambda: "",
        sleep=lambda s: None,
    )
    assert tts.calls == [("play", str(Path("/tmp/_probe.wav")), 0, False, 0)]


# --- stage gating ---------------------------------------------------------

def test_stage_audio_skips_mpd_volume_greeting() -> None:
    """--stage audio делает только P0..P3, не трогая MPD/TTS."""
    cfg = Config()
    run = FakeRun(_ready_responses())
    mpd = FakeMPD()
    tts = FakeTTS()
    runner = init.InitRunner(
        cfg,
        stage="audio",
        run=run,
        boot_id="b",
        mpd=mpd,
        tts=tts,
        card_indexer=lambda: 0,
        ensure_amp_fn=lambda config: True,
        amp_reader=lambda pin: 1,
        player_resolver=lambda p: "ffmpeg",
    )

    report = runner.run()

    assert set(report["phases"]) == {"p0", "p1", "p2", "p3"}
    assert mpd.set_volumes == []
    assert tts.calls == []


def test_parse_args_stage() -> None:
    assert init._parse_args([]).stage == "all"
    assert init._parse_args(["--stage", "audio"]).stage == "audio"


def test_main_never_raises(monkeypatch) -> None:
    """main всегда возвращает 0, даже если конфиг/фазы падают."""
    monkeypatch.setattr(init, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("no")))
    assert init.main(["--stage", "audio"]) == 0


def test_default_run_forces_c_locale(monkeypatch) -> None:
    """LC_ALL/LANG принудительно C, даже если среда уже задала ru_RU.

    На Pi наследуется ``LC_ALL=ru_RU.UTF-8``; ``setdefault`` этого не
    перебивает, и ``pactl`` печатает русские ключи ("Имя:", "Аудиоприёмник №0"),
    из-за чего парсеры на английских ключах молча давали False.
    """
    import subprocess as sp

    captured = {}

    def fake_run(args, **kwargs):
        captured["env"] = kwargs.get("env")
        return FakeResult(stdout="", returncode=0)

    monkeypatch.setenv("LC_ALL", "ru_RU.UTF-8")
    monkeypatch.setenv("LANG", "ru_RU.UTF-8")
    monkeypatch.setattr(sp, "run", fake_run)

    init._default_run(["pactl", "info"], timeout=1.0)

    assert captured["env"]["LC_ALL"] == "C"
    assert captured["env"]["LANG"] == "C"
