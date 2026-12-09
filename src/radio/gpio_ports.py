"""Порты слоя кнопки: что GPIO-драйверу действительно нужно от домена.

Кнопка и LED - периферия. Им нужен узкий набор операций, а не весь
:class:`~radio.control.RadioController` (девять методов и прямой доступ к
``mpd``). Протоколы ниже фиксируют этот контракт: домен можно менять, пока он
их выполняет, а тесты кнопки обходятся маленьким фейком без MPD и gTTS
(принцип разделения интерфейсов).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Protocol


class ButtonActions(Protocol):
    """Действия, которые кнопка запрашивает у домена."""

    @property
    def volume(self) -> Optional[int]:
        """Текущая громкость плеера (0..100) или ``None``, если неизвестна."""
        ...

    def play_pause(self) -> None:
        """Пауза/воспроизведение."""
        ...

    def next(self) -> None:
        """Следующий трек (плейлист) или станция (радио)."""
        ...

    def toggle_source(self) -> None:
        """Переключить источник радио ↔ плейлист."""
        ...

    def poweroff(self) -> None:
        """Выключить питание устройства."""
        ...

    def volume_step(self, delta: int) -> int:
        """Изменить громкость на ``delta`` и вернуть новое значение."""
        ...

    def speak(self, text: str) -> None:
        """Озвучить текст (объявление)."""
        ...

    def speak_current(self) -> None:
        """Озвучить текущую станцию/трек."""
        ...

    def speak_volume(self) -> None:
        """Озвучить текущую громкость."""
        ...

    def source_target_label(self) -> str:
        """Подпись источника, на который переключит удержание."""
        ...

    def prepare_phrase(self, text: str) -> Optional[Path]:
        """Синтезировать фразу заранее (``None`` при сбое)."""
        ...

    def play_phrase(self, path: Any, duck: bool = True) -> None:
        """Проиграть заранее подготовленную фразу."""
        ...


class StatusSource(Protocol):
    """Состояние для LED - без прямого доступа GPIO-слоя к MPD."""

    @property
    def source(self) -> str:
        """Текущий источник (``radio``/``playlist``)."""
        ...

    def player_status(self) -> Dict[str, Any]:
        """Статус плеера (как ``MPD status``), пустой словарь при ошибке.

        Именно «сырой» статус, а не веб-payload: LED нужны только ``state`` и
        пара полей, и опрос идёт часто - тяжёлую сборку ответа звать незачем.
        """
        ...

    def is_announcing(self) -> bool:
        """Идёт ли объявление (для ровного свечения LED)."""
        ...
