"""Тесты каталога станций (чистая логика, без сети)."""

from __future__ import annotations

from pathlib import Path

import pytest

from radio import stations


@pytest.fixture(autouse=True)
def _restore_builtin_catalog(tmp_path):
    """Снимок/восстановление модульного каталога вокруг теста.

    :func:`radio.stations.load` меняет глобальное состояние модуля (STATIONS,
    GENRE_NAMES, индексы), поэтому после каждого теста возвращаем встроенные
    значения: загрузка несуществующего пути как раз их и восстанавливает.
    """
    builtin = tmp_path / "no-such-stations.txt"
    stations.load(builtin)
    yield
    stations.load(builtin)


def _write_stations(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "stations.txt"
    path.write_text(text, encoding="utf-8")
    return path


# --- встроенный каталог (значения по умолчанию) --------------------------

def test_catalog_not_empty() -> None:
    """Каталог содержит достаточный набор станций."""
    assert len(stations.STATIONS) >= 30


def test_genre_names_count() -> None:
    """Каталог описывает восемь жанров."""
    assert len(stations.GENRE_NAMES) == 8
    assert "pop" in stations.GENRE_NAMES


def test_by_id_returns_station() -> None:
    """Станция находится по идентификатору."""
    station = stations.by_id("europa-plus")
    assert station is not None
    assert station.name == "Европа Плюс"
    assert station.url.startswith("http")
    assert station.genre == "pop"


def test_by_id_unknown_returns_none() -> None:
    """Неизвестный идентификатор даёт ``None``."""
    assert stations.by_id("нет-такой") is None


def test_by_url_returns_station() -> None:
    """Станция находится по URL потока."""
    station = stations.by_url("https://dfm.hostingradio.ru/dfm96.aacp")
    assert station is not None
    assert station.id == "dfm"


def test_by_url_unknown_returns_none() -> None:
    """Неизвестный URL даёт ``None``."""
    assert stations.by_url("http://example.invalid/stream") is None


def test_neighbour_flat_order() -> None:
    """``neighbour`` двигается по плоскому порядку каталога."""
    first, second = stations.STATIONS[0], stations.STATIONS[1]
    assert stations.neighbour(first.id, 1) == second
    assert stations.neighbour(second.id, -1) == first


def test_neighbour_wraps_around() -> None:
    """``neighbour`` зацикливает каталог в обе стороны."""
    first, last = stations.STATIONS[0], stations.STATIONS[-1]
    assert stations.neighbour(last.id, 1) == first
    assert stations.neighbour(first.id, -1) == last


def test_neighbour_unknown_id() -> None:
    """Неизвестный id: вперёд - первая станция, назад - последняя."""
    assert stations.neighbour("нет-такой", 1) == stations.STATIONS[0]
    assert stations.neighbour("нет-такой", -1) == stations.STATIONS[-1]


def test_ids_and_urls_unique() -> None:
    """Идентификаторы и URL станций уникальны."""
    ids = [s.id for s in stations.STATIONS]
    urls = [s.url for s in stations.STATIONS]
    assert len(ids) == len(set(ids))
    assert len(urls) == len(set(urls))


def test_genres_payload_covers_catalog() -> None:
    """``genres_payload`` отдаёт все станции, сгруппированные по GENRE_NAMES."""
    payload = stations.genres_payload()
    assert [genre["id"] for genre in payload] == list(stations.GENRE_NAMES)
    total = sum(len(genre["stations"]) for genre in payload)
    assert total == len(stations.STATIONS)
    known_ids = {s.id for s in stations.STATIONS}
    for genre in payload:
        assert genre["name"] == stations.GENRE_NAMES[genre["id"]]
        for item in genre["stations"]:
            assert set(item) == {"id", "name"}
            assert item["id"] in known_ids


@pytest.mark.parametrize("station", stations.STATIONS)
def test_station_fields(station) -> None:
    """У каждой станции заполнены поля, жанр известен каталогу."""
    assert station.id and station.name and station.url
    assert station.genre in stations.GENRE_NAMES


# --- load(): чтение hand-editable файла ----------------------------------

_SAMPLE = """\
# Каталог станций
genre: pop | Поп и хиты
genre: rock | Рок

# станции
alpha | Альфа | http://example.invalid/a | pop

beta | Бета | http://example.invalid/b | rock
"""


def test_load_valid_parses_file(tmp_path) -> None:
    """Валидный файл замещает каталог: станции, жанры и порядок."""
    loaded = stations.load(_write_stations(tmp_path, _SAMPLE))

    assert [s.id for s in loaded] == ["alpha", "beta"]
    assert [s.id for s in stations.STATIONS] == ["alpha", "beta"]
    assert stations.GENRE_NAMES["pop"] == "Поп и хиты"
    assert stations.GENRE_NAMES["rock"] == "Рок"
    assert loaded[0] == stations.Station("alpha", "Альфа", "http://example.invalid/a", "pop")


def test_load_ignores_comments_and_blank_lines(tmp_path) -> None:
    """Комментарии и пустые строки не мешают разбору."""
    text = (
        "# заголовок\n"
        "\n"
        "   \n"
        "alpha | Альфа | http://example.invalid/a | pop\n"
        "# ещё комментарий\n"
        "beta | Бета | http://example.invalid/b | pop\n"
        "\n"
    )
    stations.load(_write_stations(tmp_path, text))

    assert [s.id for s in stations.STATIONS] == ["alpha", "beta"]


def test_load_malformed_station_line_skipped(tmp_path) -> None:
    """Строка с неверным числом полей пропускается, остальные читаются."""
    text = (
        "alpha | Альфа | http://example.invalid/a | pop\n"
        "broken | only-two-fields\n"
        "beta | Бета | http://example.invalid/b | pop\n"
    )
    stations.load(_write_stations(tmp_path, text))

    assert [s.id for s in stations.STATIONS] == ["alpha", "beta"]


def test_load_unknown_genre_autoregisters(tmp_path) -> None:
    """Неизвестный жанр не теряет станцию и регистрируется с именем = id."""
    text = "gamma | Гамма | http://example.invalid/g | newage\n"
    stations.load(_write_stations(tmp_path, text))

    station = stations.by_id("gamma")
    assert station is not None
    assert station.genre == "newage"
    assert stations.GENRE_NAMES["newage"] == "newage"
    # Жанр попал в payload, станция не потерялась.
    genres = {genre["id"] for genre in stations.genres_payload()}
    assert "newage" in genres


def test_load_duplicate_id_keeps_first(tmp_path) -> None:
    """Дубликат id: сохраняется первая запись, последняя пропускается."""
    text = (
        "same | Первая | http://example.invalid/1 | pop\n"
        "same | Вторая | http://example.invalid/2 | pop\n"
    )
    stations.load(_write_stations(tmp_path, text))

    assert [s.id for s in stations.STATIONS] == ["same"]
    first = stations.by_id("same")
    assert first is not None
    assert first.name == "Первая"


def test_load_missing_file_keeps_builtin(tmp_path) -> None:
    """Отсутствующий файл → встроенный каталог (не падаем, не пусто)."""
    before = [s.id for s in stations.STATIONS]
    loaded = stations.load(tmp_path / "нет-такого.txt")

    assert [s.id for s in loaded] == before
    assert len(stations.STATIONS) >= 30
    assert stations.by_id("europa-plus") is not None


def test_load_empty_file_keeps_builtin(tmp_path) -> None:
    """Файл без станций → встроенный каталог (каталог не остаётся пустым)."""
    loaded = stations.load(_write_stations(tmp_path, "# только комментарий\n"))

    assert len(loaded) >= 30
    assert stations.by_id("europa-plus") is not None


def test_load_populates_helpers(tmp_path) -> None:
    """После load() работают by_id/by_url/neighbour/genres_payload."""
    text = (
        "genre: pop | Поп и хиты\n"
        "genre: rock | Рок\n"
        "alpha | Альфа | http://example.invalid/a | pop\n"
        "beta | Бета | http://example.invalid/b | rock\n"
    )
    stations.load(_write_stations(tmp_path, text))

    alpha = stations.by_id("alpha")
    beta = stations.by_url("http://example.invalid/b")
    assert alpha is not None and alpha.name == "Альфа"
    assert beta is not None and beta.id == "beta"
    assert stations.neighbour("alpha", 1) == beta
    assert stations.neighbour("beta", 1) == alpha  # зацикливание
    first = stations.neighbour("нет", 1)
    assert first is not None and first.id == "alpha"

    payload = stations.genres_payload()
    assert [genre["id"] for genre in payload] == ["pop", "rock"]
    assert payload[0]["stations"] == [{"id": "alpha", "name": "Альфа"}]

