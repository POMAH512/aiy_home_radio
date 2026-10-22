"""Инвариант «один писатель на ручку громкости».

Проверка статическая: сканируем исходники на команды, которые меняют
громкость. У каждой ручки ровно один владелец (см. ``docs/AUDIO.md``):

- **ручка MPD** — ``setvol``; пишет только клиент MPD (``mpdctl``), а
  пользовательские пути (кнопка, веб) идут через ``control.set_volume``;
- **громкость sink** — константа железа, ставится один раз при загрузке
  (``init.p5_volume``), в рантайме не меняется;
- **громкость sink-input** — принадлежит ducking'у (через ``mixer``);
  исключения: стартовое 100% в ``init`` и поток бипа в ``tone``.

Если тест упал — появился новый писатель. Это осознанное решение: либо
перенеси владение, либо добавь файл в список и объясни в docs/AUDIO.md.
"""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "radio"

#: Литерал команды -> файлы, которым разрешено его содержать.
OWNERS = {
    '"setvol"': {"mpdctl.py"},
    '"set-sink-volume"': {"init.py"},
    '"set-sink-mute"': {"init.py"},
    '"set-sink-input-volume"': {"mixer.py", "init.py", "tone.py"},
}


def _files_with(literal: str) -> set:
    """Имена файлов в ``src/radio``, где встречается литерал команды."""
    found = set()
    for path in SRC.rglob("*.py"):
        if literal in path.read_text(encoding="utf-8"):
            found.add(path.name)
    return found


def test_each_volume_knob_has_one_writer() -> None:
    """Новый писатель громкости ломает тест — владение меняют осознанно."""
    problems = []
    for literal, allowed in OWNERS.items():
        actual = _files_with(literal)
        if actual != allowed:
            problems.append(
                f"{literal}: ожидалось {sorted(allowed)}, фактически "
                f"{sorted(actual)}"
            )
    assert not problems, "; ".join(problems)


def test_ducking_does_not_write_pactl_directly() -> None:
    """Ducking ходит через PulseMixer, а не через свои команды pactl."""
    text = (SRC / "audio" / "ducking.py").read_text(encoding="utf-8")
    assert "pactl" not in text.replace("``pactl``", "")
