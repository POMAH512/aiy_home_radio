"""sudo без правил: rc≠0 логируется ERROR и не роняет поток.

Плюс проверка шаблона sudoers: только две команды, без wildcard.
"""

from __future__ import annotations

import logging
from pathlib import Path

from radio import init
from radio.config import Config

REPO_ROOT = Path(__file__).resolve().parents[1]
SUDOERS_TEMPLATE = REPO_ROOT / "deploy" / "sudoers" / "90-radio"


class FakeResult:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += float(seconds)


def _runner(clock: Clock, *, raises: bool = False):
    """``modprobe`` отвечает rc=1 (или бросает), остальные команды — rc=0."""

    def run(args, timeout=None):
        if list(args[:2]) == ["sudo", "modprobe"]:
            if raises:
                raise OSError("sudo: нет tty и не задан askpass")
            return FakeResult(returncode=1, stderr="sudo: no tty present")
        return FakeResult()

    return run


def _jacket(tmp_path: Path, clock: Clock, **kwargs) -> init.InitRunner:
    return init.InitRunner(
        Config(),
        run=_runner(clock, **kwargs),
        clock=clock,
        sleep=clock.sleep,
        boot_id="b",
        card_indexer=lambda: None,
        report_path=tmp_path / "report.json",
    )


def test_modprobe_rc_nonzero_logs_error_and_returns_fail(tmp_path, caplog) -> None:
    clock = Clock()
    runner = _jacket(tmp_path, clock)

    with caplog.at_level(logging.ERROR):
        result = runner.p1_card()  # исключение наружу не летит

    assert result == "fail"
    errors = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
        and record.getMessage().startswith("init: sudo modprobe")
    ]
    assert len(errors) == len(init._CARD_MODULES)
    assert "кодом 1" in errors[0]
    assert "no tty" in errors[0]


def test_modprobe_exception_is_logged_not_raised(tmp_path, caplog) -> None:
    clock = Clock()
    runner = _jacket(tmp_path, clock, raises=True)

    with caplog.at_level(logging.ERROR):
        result = runner.p1_card()

    assert result == "fail"
    assert any(
        record.levelno == logging.ERROR and "кодом 1" in record.getMessage()
        for record in caplog.records
    )


def test_sudoers_template_is_minimal_and_exact() -> None:
    text = SUDOERS_TEMPLATE.read_text(encoding="utf-8")
    rules = [
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert "__RADIO_USER__" in rules[0]
    assert "NOPASSWD:" in rules[0]
    # Никаких wildcard/shell: ровно poweroff и modprobe.
    assert "*" not in rules[0]
    assert "ALL" not in rules[0].split("NOPASSWD:")[1]
    assert "/bin/systemctl poweroff" in rules[0]
    assert "/sbin/modprobe" in rules[0]
    assert "shutdown" not in rules[0]
