"""Совместимость: приветствие/инициализация при загрузке теперь в :mod:`radio.init`.

``python -m radio.boot`` оставлен тонкой обёрткой (например, для прежних
systemd-юнитов или внешних скриптов) - вся логика живёт в ``radio.init``.
"""

from __future__ import annotations

import sys

from .init import main  # noqa: F401 - публичный алиас для обратной совместимости

__all__ = ["main"]


if __name__ == "__main__":
    sys.exit(main())
