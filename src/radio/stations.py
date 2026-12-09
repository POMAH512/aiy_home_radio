"""Курированный каталог радиостанций РФ, сгруппированный по жанрам.

Список намеренно небольшой («как в приложении», без тысяч станций). Потоки
проверены воспроизведением через MPD на самом Raspberry Pi.

При старте веб-приложения каталог читается из hand-editable файла
``data/stations.txt`` (см. :func:`load` и README). Значения ниже - встроенные
значения по умолчанию: они используются, если файл отсутствует/нечитаем/пуст.
Если станция перестала играть - поправьте файл (или это значение по умолчанию)
и перезапустите сервис.

Источники: Radio Record (https://www.radiorecord.ru), открытые потоки
hostingradio.ru / streamr.ru.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Station",
    "GENRE_NAMES",
    "STATIONS",
    "load",
    "genres_payload",
    "by_id",
    "by_url",
    "neighbour",
]

log = logging.getLogger(__name__)

#: Отображаемые имена и порядок жанров ПО УМОЛЧАНИЮ. Живой каталог может
#: переопределить их из файла (см. :func:`load`); словарь меняется на месте.
GENRE_NAMES: dict[str, str] = {
    "pop": "Поп и хиты",
    "retro": "Ретро и 90-е",
    "rock": "Рок",
    "chanson": "Шансон и дорога",
    "dance": "Танцевальное",
    "rap": "Рэп и хип-хоп",
    "chill": "Спокойное",
    "kids": "Детям",
}


@dataclass(frozen=True)
class Station:
    id: str
    name: str
    url: str
    genre: str


_RR = "https://radiorecord.hostingradio.ru/"

STATIONS: list[Station] = [
    # Поп и хиты
    Station("europa-plus", "Европа Плюс", "http://ep128.hostingradio.ru:8030/ep128", "pop"),
    Station("russkoe-radio", "Русское Радио", "https://rusradio.hostingradio.ru/rusradio96.aacp", "pop"),
    Station("hit-fm", "Хит FM", "https://hitfm.hostingradio.ru/hitfm96.aacp", "pop"),
    Station("dfm", "DFM", "https://dfm.hostingradio.ru/dfm96.aacp", "pop"),
    Station("record", "Record", _RR + "rr_main96.aacp", "pop"),
    Station("record-bighits", "Record Big Hits", _RR + "bighits96.aacp", "pop"),
    Station("record-russian-hits", "Record Русские хиты", _RR + "russianhits96.aacp", "pop"),
    # Ретро и 90-е
    Station("retro-fm", "Ретро FM", "http://retroserver.streamr.ru:8043/retro256.mp3", "retro"),
    Station("sd90", "Супердискотека 90-х", _RR + "sd9096.aacp", "retro"),
    Station("record-gold", "Record Gold", _RR + "gold96.aacp", "retro"),
    Station("eurodance", "Eurodance", _RR + "eurodance96.aacp", "retro"),
    Station("dancecore", "Dancecore", _RR + "dc96.aacp", "retro"),
    Station("record-80", "Record 80-е", _RR + "198096.aacp", "retro"),
    # Рок
    Station("nashe-radio", "Наше Радио", "http://nashe1.hostingradio.ru/nashe-128.mp3", "rock"),
    Station("maximum", "Радио Максимум", "http://maximum.hostingradio.ru/maximum128.mp3", "rock"),
    Station("record-rock", "Record Rock", _RR + "rock96.aacp", "rock"),
    # Шансон и дорога
    Station("chanson", "Радио Шансон", "http://chanson.hostingradio.ru:8041/chanson256.mp3", "chanson"),
    Station("dorozhnoe", "Дорожное радио", "http://dorognoe.hostingradio.ru:8000/dorognoe", "chanson"),
    # Танцевальное
    Station("record-deep", "Record Deep", _RR + "deep96.aacp", "dance"),
    Station("house-hits", "House Hits", _RR + "househits96.aacp", "dance"),
    Station("club-edm", "Club (EDM)", _RR + "club96.aacp", "dance"),
    Station("techno", "Techno", _RR + "techno96.aacp", "dance"),
    Station("trance-classics", "Trance Classics", _RR + "trancehits96.aacp", "dance"),
    Station("lofi", "Lo-Fi", _RR + "lofi96.aacp", "dance"),
    # Рэп и хип-хоп
    Station("rap-hits", "Rap Hits", _RR + "rap96.aacp", "rap"),
    Station("rap-classics", "Rap Classics", _RR + "rapclassics96.aacp", "rap"),
    Station("phonk", "Phonk", _RR + "phonk96.aacp", "rap"),
    Station("gop-fm", "Гоп FM", _RR + "gop96.aacp", "rap"),
    # Спокойное
    Station("chill-out", "Chill-Out", _RR + "chil96.aacp", "chill"),
    Station("dream-pop", "Dream Pop", _RR + "dreampop96.aacp", "chill"),
    Station("ambient", "Ambient", _RR + "ambient96.aacp", "chill"),
    # Детям
    Station("kids-record", "Детское (Record)", _RR + "deti96.aacp", "kids"),
    Station("skazki", "Сказки (Record)", _RR + "skazki96.aacp", "kids"),
]

#: Встроенные значения по умолчанию - используются, если файл каталога
#: отсутствует, нечитаем или не содержит ни одной станции.
_BUILTIN_GENRE_NAMES: dict[str, str] = dict(GENRE_NAMES)
_BUILTIN_STATIONS: list[Station] = list(STATIONS)

_BY_ID: dict[str, Station] = {}
_BY_URL: dict[str, Station] = {}


def _install(stations: list[Station], genre_names: dict[str, str]) -> None:
    """Атомарно подменяет модульный каталог (станции + индексы + жанры)."""
    global STATIONS, _BY_ID, _BY_URL
    STATIONS = list(stations)
    _BY_ID = {s.id: s for s in STATIONS}
    _BY_URL = {s.url: s for s in STATIONS}
    # GENRE_NAMES меняем на месте: внешние ссылки остаются валидными.
    GENRE_NAMES.clear()
    GENRE_NAMES.update(genre_names)


# Первичная инициализация - встроенный каталог (до любого вызова load()).
_install(_BUILTIN_STATIONS, _BUILTIN_GENRE_NAMES)


def load(path: str | Path) -> list[Station]:
    """Загружает каталог станций из hand-editable текстового файла.

    Формат - по одной записи на строку; поля разделены ``|``:

    * станция: ``id | Название | URL | жанр``;
    * жанр: ``genre: id | Отображаемое название`` (задаёт порядок в интерфейсе
      и отображаемое имя). Порядок genre-строк = порядок жанров.

    Пустые строки и строки, начинающиеся с ``#``, игнорируются. Строки с
    неверным числом полей пропускаются с предупреждением в лог.

    Поведение-предохранитель: если файл отсутствует, нечитаем или не содержит
    ни одной станции - каталог сбрасывается на встроенные значения по
    умолчанию, а в лог пишется предупреждение. Функция никогда не бросает
    исключение и не оставляет каталог пустым.

    Жанр станции, не описанный ни ``genre``-строкой, ни встроенными
    значениями, регистрируется автоматически (именем служит сам id), чтобы
    ничего не потерять.

    :param path: путь к файлу каталога (может быть ``str`` или :class:`Path`).
    :returns: актуальный список станций (то же, что :data:`STATIONS`).
    """
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log.warning(
            "Не удалось прочитать каталог станций %s (%s) - беру встроенный список",
            file_path,
            exc,
        )
        _install(_BUILTIN_STATIONS, _BUILTIN_GENRE_NAMES)
        return list(STATIONS)

    genre_defs: list[tuple[str, str]] = []
    rows: list[tuple[str, str, str, str]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("genre:"):
            rest = line[len("genre:") :].strip()
            parts = [part.strip() for part in rest.split("|")]
            if len(parts) != 2 or not parts[0] or not parts[1]:
                log.warning("stations: строка %d - неверный формат жанра: %r", lineno, raw)
                continue
            genre_defs.append((parts[0], parts[1]))
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not all(parts):
            log.warning("stations: строка %d - неверный формат станции: %r", lineno, raw)
            continue
        rows.append((parts[0], parts[1], parts[2], parts[3]))

    if not rows:
        log.warning("Каталог станций %s пуст - беру встроенный список", file_path)
        _install(_BUILTIN_STATIONS, _BUILTIN_GENRE_NAMES)
        return list(STATIONS)

    # Порядок и имена жанров: сначала из genre-строк, затем недостающие из
    # встроенных значений (чтобы все 8 жанров по умолчанию оставались живыми).
    order: list[str] = []
    names: dict[str, str] = {}
    for genre_id, genre_name in genre_defs:
        if genre_id not in names:
            order.append(genre_id)
        names[genre_id] = genre_name

    stations: list[Station] = []
    seen_ids: set[str] = set()
    for station_id, name, url, genre in rows:
        if station_id in seen_ids:
            log.warning("stations: дубликат id %r - строка пропущена", station_id)
            continue
        seen_ids.add(station_id)
        if genre not in names:
            names[genre] = _BUILTIN_GENRE_NAMES.get(genre, genre)
            order.append(genre)
        stations.append(Station(station_id, name, url, genre))

    for genre_id, genre_name in _BUILTIN_GENRE_NAMES.items():
        if genre_id not in names:
            names[genre_id] = genre_name
            order.append(genre_id)

    _install(stations, {genre_id: names[genre_id] for genre_id in order})
    log.info(
        "Каталог станций загружен из %s: %d станций, %d жанров",
        file_path,
        len(stations),
        len(order),
    )
    return list(STATIONS)


def by_id(station_id: str) -> Station | None:
    return _BY_ID.get(station_id)


def by_url(url: str) -> Station | None:
    return _BY_URL.get(url)


def neighbour(station_id: str, step: int) -> Station | None:
    """Соседняя станция в ПЛОСКОМ порядке каталога (жанр за жанром), с зацикливанием.

    Если ``station_id`` неизвестен (напр. поток вне каталога), ``step > 0`` даёт
    первую станцию, ``step < 0`` - последнюю.
    """
    if not STATIONS:
        return None
    ids = [s.id for s in STATIONS]
    try:
        index = ids.index(station_id)
    except ValueError:
        return STATIONS[0] if step >= 0 else STATIONS[-1]
    return STATIONS[(index + step) % len(STATIONS)]


def genres_payload() -> list[dict]:
    """Данные для /api/radio: жанры в порядке GENRE_NAMES, внутри - станции."""
    out: list[dict] = []
    for genre_id, genre_name in GENRE_NAMES.items():
        items = [s for s in STATIONS if s.genre == genre_id]
        if not items:
            continue
        out.append(
            {
                "id": genre_id,
                "name": genre_name,
                "stations": [{"id": s.id, "name": s.name} for s in items],
            }
        )
    return out
