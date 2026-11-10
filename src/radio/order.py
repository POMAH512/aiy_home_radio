"""Волна «Моего плейлиста»: заказ, манифест и топ-ап ЖИВОЙ очереди.

«Мой плейлист» — это живая очередь MPD (буфер) размером ``autoplay.list_target``.
Треки ТРАНЗИТНЫ: после проигрывания (или пропуска) они уходят из очереди (MPD
``consume``/``next``), а их локальные файлы удаляются (см. :mod:`radio.control`).

Топ-ап (порт rpi ``wave_fetcher._replenish``) держит очередь заполненной по
манифесту волны ``playlist.txt``: пункт берётся с сервера (скачивается в
``music_dir``) или из уже скачанного локального файла; недоступный пункт ждёт
ограниченно (``wave_stall_seconds``), затем пропускается — зависнуть нельзя.

Режим A «диск = часть хранилища»: на сервер выкладывается СНИМОК локальной
библиотеки (``disk_known_titles`` → ``known.txt``). Сервер не качает то, что у
нас лежит прямо сейчас; удаление файла убирает имя из снимка, и сервер снова
может его прислать.

Все SFTP-вызовы идут через :class:`radio.yt_fetcher.YtFetcher` (retry/timeout из
:mod:`radio.netutil`), поэтому ни один шаг не может висеть бесконечно.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import library
from .wave import WaveState
from .yt_fetcher import normalize_title, server_request_pending

log = logging.getLogger(__name__)

#: Аудио-расширения, которые считаем локальным буфером и серверными треками.
AUDIO_EXTS = frozenset(
    {".ogg", ".oga", ".opus", ".mp3", ".flac", ".m4a", ".aac", ".wav"}
)

#: Сколько треков максимум забираем за один такт (``0`` — без ограничения).
#: Малый размер щадит MPD/сеть на слабом Pi: большой SFTP-забор «звёзд» MPD.
DEFAULT_MAX_FILES = 2

#: Пауза между скачиваниями внутри такта, сек (только при ограничении).
BATCH_SLEEP_SECONDS = 0.5

#: Сколько локальных совпадений максимум ставим в очередь при заказе.
ORDER_MATCH_LIMIT = 5

#: Отложенные заказы (канал занят): сколько хранить и сколько живут, сек.
PENDING_ORDERS_LIMIT = 5
PENDING_ORDER_TTL = 1800.0

#: Маркеры ветки ошибки сервера в ``playlist.txt`` (U+1F6AB — символ запрета).
_ERROR_MARKERS = ("не найдено", "not found", "\U0001F6AB")


def is_error_manifest(text: str) -> bool:
    """Похоже ли содержимое ``playlist.txt`` на сообщение об ошибке сервера."""
    head = (text or "")[:400].lower()
    return any(marker in head for marker in _ERROR_MARKERS)


def manifest_from_text(text: str, wave_size: int = 0) -> Tuple[str, List[str]]:
    """Разбирает текст манифеста в ``(sig, titles)``.

    ``sig`` — sha256 содержимого (по нему хранилище понимает смену волны). Ветку
    ошибки сервера и пустой текст считаем пустым манифестом. ``wave_size > 0``
    ограничивает число пунктов (контракт сервера: 1 сид + 5 = 6).
    """
    sig = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
    if not text or is_error_manifest(text):
        return sig, []
    titles = []
    for line in text.splitlines():
        title = line.split("\t", 1)[0].strip()  # v2: «название<TAB>id<TAB>длительность"
        if title:
            titles.append(title)
    if wave_size and wave_size > 0:
        titles = titles[: int(wave_size)]
    return sig, titles


def manifest_entries(
    text: str, wave_size: int = 0
) -> Tuple[str, List[str], Dict[str, str]]:
    """Разбирает манифест в ``(sig, titles, ids)``.

    Понимает обе формы строки: legacy ``название`` и v2
    ``название<TAB>video_id<TAB>длительность``. ``ids`` — ``{норма: video_id}``;
    нужен, чтобы после скачивания запомнить стабильный идентификатор трека.
    """
    sig, titles = manifest_from_text(text, wave_size)
    ids: Dict[str, str] = {}
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        title = parts[0].strip()
        video_id = parts[1].strip()
        if not title or not video_id:
            continue
        norm = normalize_title(title)
        if norm:
            ids[norm] = video_id
    return sig, titles, ids


# --- локальный буфер ------------------------------------------------------

def local_audio_names(music_dir: Path) -> List[str]:
    """Отсортированные имена аудиофайлов локального буфера."""
    music_dir = Path(music_dir)
    if not music_dir.is_dir():
        return []
    return sorted(
        path.name
        for path in music_dir.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_EXTS
    )


def _has_audio_data(path: Path) -> bool:
    """Есть ли в файле данные: MPD не принимает нулевые файлы (No such directory)."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def local_refill_names(
    music_dir: Path,
    queued: Iterable[str],
    history: Dict[str, float],
    limit: int,
    exclude_norms: Optional[set] = None,
) -> List[str]:
    """Файлы библиотеки для добора в буфер: сначала самые «забытые» (LRU).

    ``queued`` — имена, которые уже стоят в очереди MPD (их не предлагаем),
    ``history`` — {имя: ts} из play_history.json; при отсутствии метки берём mtime.
    ``exclude_norms`` — нормализованные названия, которые не предлагаем вовсе
    (антиповтор: недавно игравшие треки).
    """
    if limit <= 0:
        return []
    queued_names = {Path(str(name)).name for name in queued}
    skip = exclude_norms or set()
    names = []
    for name in local_audio_names(music_dir):
        base = Path(str(name)).name
        if base in queued_names:
            continue
        if skip and normalize_title(Path(str(name)).stem) in skip:
            continue
        if not _has_audio_data(Path(music_dir) / base):
            # Нулевой/битый файл: MPD его не примет (No such directory), и мы бы
            # бесконечно пытались ставить его каждый такт (423 попытки за ночь 10.11).
            continue
        names.append(name)

    def sort_key(name: str) -> Tuple[float, str]:
        base = Path(str(name)).name
        ts = history.get(base)
        if ts is None:
            try:
                ts = (Path(music_dir) / base).stat().st_mtime
            except OSError:
                ts = 0.0
        return (float(ts), base)

    names.sort(key=sort_key)
    return names[: int(limit)]


def known_titles(playlist) -> List[str]:
    """Нормализованные названия текущих локальных треков (для ``known.txt``)."""
    names: List[str] = []
    for path in playlist.list_tracks():
        title = normalize_title(Path(path).stem)
        if title:
            names.append(title)
    return names


def disk_known_titles(music_dir: Path) -> List[str]:
    """Нормализованные названия аудиофайлов, лежащих на диске ПРЯМО СЕЙЧАС.

    Режим A «диск = часть хранилища»: ``known.txt`` на сервере — это снимок
    локальной библиотеки. Сервер не качает то, что у нас уже есть; остальное
    обязан прислать. Удаление файла (см. ``tracklog.TrackLog.unlink_local``) убирает имя
    из снимка, поэтому оно снова становится «неизвестным» серверу.
    """
    names: List[str] = []
    for name in local_audio_names(music_dir):
        title = normalize_title(Path(name).stem)
        if title:
            names.append(title)
    return names


#: Файл клиентского индекса «норма названия → video_id» (контракт v2).
KNOWN_IDS_FILENAME = "known_ids.json"

#: Маркер версии контракта в первой строке ``known.txt``.
KNOWN_V2_MARKER = "#v2"


def known_ids_path(data_dir: Path) -> Path:
    """Путь к клиентскому индексу идентификаторов треков."""
    return Path(data_dir) / KNOWN_IDS_FILENAME


def load_known_ids(data_dir: Path) -> Dict[str, str]:
    """Индекс ``{норма названия: video_id}``; при ошибке/отсутствии — пусто."""
    try:
        data = json.loads(known_ids_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in data.items()
        if str(key).strip() and str(value).strip()
    }


def save_known_ids(data_dir: Path, ids: Dict[str, str]) -> None:
    """Атомарно сохраняет индекс (tmp + ``os.replace``)."""
    path = known_ids_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(
            json.dumps(ids, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError:
        log.debug("known_ids: не удалось сохранить индекс", exc_info=True)


def record_known_id(config, file_name: str, video_id: str) -> None:
    """Связывает локальный файл с ``video_id`` (дедуп по id на сервере).

    Названия в миксе YouTube приходят локализованными (``Grigory Leps -
    Waterfall``), а файл yt-dlp сохраняет с оригинальным титулом
    (``Григорий Лепс - Водопадом``). Строкой их не свести, поэтому как только
    сервер прислал ``id``, запоминаем связку — дальше трек отсекается по id.
    """
    video_id = str(video_id or "").strip()
    name = Path(str(file_name)).name
    if not video_id or not name:
        return
    norm = normalize_title(Path(name).stem)
    if not norm:
        return
    ids = load_known_ids(config.paths.data_dir)
    if ids.get(norm) == video_id:
        return
    ids[norm] = video_id
    save_known_ids(config.paths.data_dir, ids)


def known_snapshot_lines(config) -> List[str]:
    """Строки ``known.txt`` v2: маркер ``#v2`` + ``id|norm`` (или просто ``norm``).

    Маркер шлём ВСЕГДА — он говорит серверу, что клиент понимает манифест с
    ``id``/``длительностью``; до первого такого клиента сервер отвечает старым
    форматом. Пока индекс пуст, строки идут как раньше (только норма).
    """
    ids = load_known_ids(config.paths.data_dir)
    lines = [KNOWN_V2_MARKER]
    for name in local_audio_names(config.paths.music_dir):
        norm = normalize_title(Path(name).stem)
        if not norm:
            continue
        video_id = ids.get(norm)
        lines.append(f"{video_id}|{norm}" if video_id else norm)
    return lines


def recent_play_norms(config, now: Optional[float] = None) -> set:
    """Нормализованные названия треков, игравших в окне антиповтора.

    Сервер строит волну вокруг текущего трека (сида) и не всегда исключает то,
    что уже лежит у клиента: в манифест попадают и текущая песня, и только что
    скачанные пункты. Здесь собираем «уже звучало недавно», чтобы не ставить это
    в очередь второй раз.

    Окно — ``autoplay.repeat_guard_minutes`` (``0`` — выключено). История —
    ``data/play_history.json``, её пишет :mod:`radio.tracklog`.
    """
    try:
        minutes = int(
            getattr(getattr(config, "autoplay", None), "repeat_guard_minutes", 240) or 0
        )
    except (TypeError, ValueError):
        minutes = 240
    if minutes <= 0:
        return set()
    try:
        history = library.load_play_history(
            library.history_path(config.paths.data_dir)
        )
    except Exception as exc:  # noqa: BLE001 - история не критична для такта
        log.debug("Не удалось прочитать историю для антиповтора: %s", exc)
        return set()
    moment = float(now) if now is not None else time.time()
    cutoff = moment - minutes * 60
    recent = set()
    for name, ts in history.items():
        if not isinstance(ts, (int, float)):
            continue
        if float(ts) < cutoff:
            continue
        title = normalize_title(Path(str(name)).stem)
        if title:
            recent.add(title)
    return recent


# --- сопоставление названий волны ----------------------------------------

def _library_match(title: str, local_names: List[str]) -> Optional[str]:
    """Локальный файл, соответствующий названию волны (равенство, затем вхождение)."""
    want = normalize_title(title)
    if not want:
        return None
    for name in local_names:
        if normalize_title(Path(name).stem) == want:
            return name
    for name in local_names:
        stem = normalize_title(Path(name).stem)
        if stem and (want in stem or stem in want):
            return name
    return None


def resolve_title(
    title: str, server_files: List[str], local_names: List[str]
) -> Optional[Tuple[str, str]]:
    """Откуда взять пункт волны: ``("server", файл)`` / ``("disk", файл)`` / ``None``.

    Порядок: точное совпадение с серверным файлом → локальный «диск» → вхождение
    в серверное имя.
    """
    want = normalize_title(title)
    if not want:
        return None
    for name in server_files:
        if normalize_title(Path(name).stem) == want:
            return ("server", name)
    local = _library_match(title, local_names)
    if local:
        return ("disk", local)
    for name in server_files:
        if want in normalize_title(Path(name).stem):
            return ("server", name)
    return None


def playable_tail(wave, server_files: List[str], local_names: List[str]) -> List[str]:
    """Незабранные пункты волны, для которых реально есть играбельный файл.

    В отличие от :meth:`WaveState.remaining` считает ТОЛЬКО пункты, которые
    можно взять прямо сейчас (локально или с сервера). Это «резерв»
    автопродления: пока он не исчерпан, новую волну не заказываем.
    """
    _sig, titles, cursor, _stall = wave.read()
    return [
        title
        for title in titles[cursor:]
        if resolve_title(title, server_files, local_names) is not None
    ]


def disk_first_titles(titles: List[str], local_names: List[str]) -> List[str]:
    """Переставить пункты НОВОЙ волны: сначала резолвимые из локальной библиотеки.

    Порядок внутри групп «диск» и «остальные» сохраняется. Применять только при
    новом ``sig`` (курсор при этом всё равно сбрасывается): при неизменном
    ``sig`` перестановка сдвинула бы курсор. Так диск-совпадения (матч манифеста
    с локальной библиотекой) стоят в начале хвоста и забираются первыми.
    """
    on_disk: List[str] = []
    rest: List[str] = []
    for title in titles:
        if _library_match(title, local_names) is not None:
            on_disk.append(title)
        else:
            rest.append(title)
    return on_disk + rest


#: Свёртка для «мягкого» сравнения названий (э/ё → е). Только для матчинга:
#: канон ``normalize_title`` (общий с сервером) не меняем.
_FOLD_MAP = str.maketrans({"э": "е", "ё": "е"})


def _fold(text: str) -> str:
    """Свёртка э/ё → е в нормализованной строке (нижний регистр)."""
    return str(text or "").lower().translate(_FOLD_MAP)


def _query_tokens(norm: str) -> List[str]:
    """Токены запроса с разрезом «буквы|цифры» и свёрткой э/ё.

    ``"ак47 александр"`` → ``["ак", "47", "александр"]``: слитно набранный
    запрос сопоставляется с нормой «ак 47 триагрутрика …», где цифры — отдельный
    токен (иначе «ак47» не находил трек и заказ молча уходил в случайную волну).
    """
    out: List[str] = []
    for tok in _fold(norm).split():
        cur = ""
        prev_digit: Optional[bool] = None
        for ch in tok:
            digit = ch.isdigit()
            if cur and digit is not prev_digit:
                out.append(cur)
                cur = ""
            cur += ch
            prev_digit = digit
        if cur:
            out.append(cur)
    return out


def match_library(query: str, names: List[str], limit: int = 0) -> List[str]:
    """Подбирает имена локальных аудиофайлов под текст заказа.

    Приоритет совпадений: точное равенство нормализованных названий, затем
    вхождение запроса как подстроки, затем наличие всех токенов запроса.
    Результат дедуплицирован с сохранением порядка (exact → substring → tokens).
    Пустой запрос → ``[]``. ``limit > 0`` ограничивает число результатов.

    :param query: текст заказа (может содержать пунктуацию/длительности);
    :param names: имена файлов локальной библиотеки (с расширением);
    :param limit: максимум результатов (``0`` — без ограничения).
    """
    q = normalize_title(query)
    if not q:
        return []

    q_tokens = _query_tokens(q)
    exact: List[str] = []
    substring: List[str] = []
    tokens: List[str] = []
    for name in names:
        if Path(name).suffix.lower() not in AUDIO_EXTS:
            continue
        norm = normalize_title(Path(name).stem)
        if not norm:
            continue
        if norm == q:
            exact.append(name)
        elif q in norm:
            substring.append(name)
        elif q_tokens and all(token in _fold(norm) for token in q_tokens):
            tokens.append(name)

    result: List[str] = []
    seen: set = set()
    for group in (exact, substring, tokens):
        for name in group:
            if name not in seen:
                seen.add(name)
                result.append(name)
    if limit and limit > 0:
        return result[:limit]
    return result


# --- заказ и такт ---------------------------------------------------------

def submit_order(wave: WaveState, fetcher, playlist, query: str, pending_seconds: float) -> None:
    """Отправляет запрос на сервер и поднимает флаг «грузится волна» (TTL).

    :raises ValueError: пустой запрос;
    :raises Exception: сетевые сбои пробрасываются (веб-слой → 502).
    """
    query = str(query).strip()
    if not query:
        raise ValueError("Пустой запрос")
    fetcher.request(query, known_titles=known_titles(playlist))
    wave.set_pending(True, ttl=pending_seconds)


def place_order_now(cfg, controller, wave, fetcher, query: str) -> List[str]:
    """Смена волны + локальные совпадения в очередь + ``request.txt`` на сервер.

    Ядро ``POST /api/order``, вынесено из веб-слоя, чтобы его мог звать и воркер
    при отправке ОТЛОЖЕННОГО заказа (когда канал освободился).

    :returns: имена, поставленные в очередь из локальной библиотеки.
    :raises ValueError: пустой запрос;
    :raises Exception: сетевые сбои пробрасываются (веб-слой → 502).
    """
    # 0) Смена волны: старая не проигранная очередь уходит (играющий и
    #    следующий за ним остаются «дождаться волны»).
    try:
        controller.clear_pending()
    except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
        log.warning("Заказ: не удалось подрезать очередь: %s", exc)

    # 1) Сразу ставим в очередь совпадения из локальной библиотеки.
    queued: List[str] = []
    try:
        names = [path.name for path in controller.playlist.list_tracks()]
        present = set(controller.queue_files())
        for name in match_library(query, names, ORDER_MATCH_LIMIT):
            if name in present:
                continue
            if controller.add_local(name):
                queued.append(name)
                present.add(name)
    except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
        log.warning("Заказ: не удалось поставить локальные совпадения: %s", exc)

    # 2) Отправляем запрос на внешний сервер (новая волна).
    submit_order(wave, fetcher, controller.playlist, query, cfg.youtubot.pending_seconds)
    return queued


# --- отложенные заказы (канал занят) --------------------------------------

def _pending_orders_path(data_dir) -> Path:
    """Путь к файлу отложенных заказов."""
    return Path(data_dir) / "pending_orders.json"


def _as_ts(value: Any) -> float:
    """Метка времени из JSON; невалидная/отсутствующая → ``0.0``."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def load_pending_orders(data_dir) -> List[dict]:
    """Отложенные заказы: ``[{"query": str, "ts": float}]``.

    Битый или отсутствующий файл — пустой список (не падаем).
    """
    try:
        data = json.loads(_pending_orders_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    items: List[dict] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        query = str(entry.get("query") or "").strip()
        if not query:
            continue
        items.append({"query": query, "ts": _as_ts(entry.get("ts"))})
    return items


def save_pending_orders(data_dir, items) -> None:
    """Атомарно сохраняет отложенные заказы (tmp + ``os.replace``)."""
    path = _pending_orders_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(list(items), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("Не удалось сохранить отложенные заказы: %s", exc)


def _prune_pending_orders(items: List[dict], now: float) -> List[dict]:
    """Оставляет только не протухшие (моложе ``PENDING_ORDER_TTL``) заказы."""
    alive: List[dict] = []
    for entry in items:
        ts = _as_ts(entry.get("ts"))
        if now - ts < PENDING_ORDER_TTL:
            alive.append(entry)
    return alive


def enqueue_pending_order(cfg, query: str, now: Optional[float] = None) -> int:
    """Добавляет отложенный заказ: дедуп по нормализованному query, prune TTL, cap.

    :returns: длина очереди после добавления.
    """
    query = str(query or "").strip()
    data_dir = cfg.paths.data_dir
    if not query:
        return len(_prune_pending_orders(load_pending_orders(data_dir), time.time()))
    now = time.time() if now is None else float(now)
    items = _prune_pending_orders(load_pending_orders(data_dir), now)
    key = normalize_title(query)
    if any(normalize_title(entry["query"]) == key for entry in items):
        save_pending_orders(data_dir, items)  # дубль: только фиксируем prune
        return len(items)
    items.append({"query": query, "ts": now})
    if len(items) > PENDING_ORDERS_LIMIT:
        items = items[-PENDING_ORDERS_LIMIT:]  # старые вон
    save_pending_orders(data_dir, items)
    return len(items)


def pop_pending_order(cfg, now: Optional[float] = None) -> Optional[str]:
    """Снимает ПЕРВЫЙ отложенный заказ (с prune TTL), сохраняет файл."""
    now = time.time() if now is None else float(now)
    data_dir = cfg.paths.data_dir
    items = _prune_pending_orders(load_pending_orders(data_dir), now)
    if not items:
        save_pending_orders(data_dir, [])
        return None
    first = items.pop(0)
    save_pending_orders(data_dir, items)
    return str(first.get("query") or "").strip() or None


def push_back_pending_order(cfg, query: str) -> None:
    """Возвращает заказ в НАЧАЛО очереди (неудачная отправка)."""
    query = str(query or "").strip()
    if not query:
        return
    items = load_pending_orders(cfg.paths.data_dir)
    items.insert(0, {"query": query, "ts": time.time()})
    save_pending_orders(cfg.paths.data_dir, items)


def flush_pending_orders(cfg, controller, wave, fetcher) -> Optional[str]:
    """Если канал свободен — отправляет первый отложенный заказ.

    :returns: отправленный ``query`` или ``None`` (канал занят / очередь пуста /
        отправка не удалась — тогда заказ возвращается в начало очереди).
    """
    if _wave_incoming(wave, fetcher, cfg):
        return None
    query = pop_pending_order(cfg)
    if not query:
        return None
    try:
        queued = place_order_now(cfg, controller, wave, fetcher, query)
    except Exception as exc:  # noqa: BLE001 - сервер/MPD могут отказать
        log.warning("Отложенный заказ %r не отправлен: %s", query, exc)
        push_back_pending_order(cfg, query)
        return None
    log.info(
        "Заказ из формы отправлен отложенно: %r (локально в очередь: %s)",
        query,
        len(queued),
    )
    return query


def _replenish(
    config,
    wave: WaveState,
    fetcher,
    music_dir: Path,
    server_audio: List[str],
    max_files: int = DEFAULT_MAX_FILES,
) -> List[str]:
    """Забирает доступные пункты волны, пополняя библиотеку.

    Перед добавлением сверх ``buffer_size`` вытесняет самые давно использованные
    треки (LRU). Недоступный пункт ждёт ограниченно, затем пропускается.

    ``max_files`` ограничивает число СКАЧИВАНИЙ за такт (``0`` — без ограничения).
    Ограничение бережёт MPD и сеть на слабом Pi: за один проход (и веб-запрос)
    забирается лишь небольшая порция; между скачиваниями делается короткая
    пауза :data:`BATCH_SLEEP_SECONDS`.
    """
    buffer_size = max(0, int(config.youtubot.buffer_size))
    stall_limit = max(1.0, float(config.youtubot.wave_stall_seconds))
    delete_remote = bool(config.youtubot.delete_remote_after_download)
    history = library.load_play_history(library.history_path(config.paths.data_dir))

    local_names = local_audio_names(music_dir)
    _sig, titles, cursor, stall_since = wave.read()
    present = set(local_names)
    server = list(server_audio)
    added: List[str] = []
    now = time.time()
    limit = max(0, int(max_files))

    while cursor < len(titles):
        if limit and len(added) >= limit:
            break

        title = titles[cursor]
        resolved = resolve_title(title, server, local_names)

        if resolved is None:
            # Пункта пока нет ни на сервере, ни локально — ждём волну, но не вечно.
            if stall_since is None:
                wave.set_stall(now)
                break
            if now - stall_since < stall_limit:
                break
            log.info("Пункт волны пропущен (нет нигде): %r", title)
            cursor += 1
            wave.advance(1)
            wave.set_stall(None)
            stall_since = None
            continue

        kind, name = resolved
        if kind == "disk" or name in present:
            # Уже есть локально — просто идём дальше по манифесту.
            cursor += 1
            wave.advance(1)
            wave.set_stall(None)
            stall_since = None
            continue

        # Место в буфере: вытесняем LRU ПЕРЕД добавлением нового трека.
        if buffer_size > 0 and len(local_names) >= buffer_size:
            removed = library.evict_to_fit(music_dir, buffer_size - 1, history)
            for old in removed:
                present.discard(old)
                if old in local_names:
                    local_names.remove(old)

        path = fetcher.download(name, music_dir)
        if path is None:
            if stall_since is None:
                wave.set_stall(now)
                break
            if now - stall_since < stall_limit:
                break
            log.warning("Не удалось забрать %r — пропускаю пункт", name)
            cursor += 1
            wave.advance(1)
            wave.set_stall(None)
            stall_since = None
            continue

        if delete_remote:
            fetcher.delete_remote(name)
        present.add(path.name)
        local_names.append(path.name)
        if name in server:
            server.remove(name)
        added.append(path.name)
        cursor += 1
        wave.advance(1)
        wave.set_stall(None)
        stall_since = None

        # Дошли до предела порции — выходим; иначе даём MPD передохнуть.
        if limit and len(added) >= limit:
            break
        if limit:
            time.sleep(BATCH_SLEEP_SECONDS)

    # Финальная страховка: библиотека не должна превышать buffer_size.
    if buffer_size > 0 and len(local_audio_names(music_dir)) > buffer_size:
        library.evict_to_fit(music_dir, buffer_size, history)

    return added


def sync_tick(
    config,
    wave: WaveState,
    fetcher,
    max_files: int = DEFAULT_MAX_FILES,
) -> Dict[str, object]:
    """Один такт: манифест → волна → добор → снятие флага загрузки.

    ``max_files`` ограничивает число скачиваний за такт (``0`` — без ограничения);
    такт вызывается из фонового воркера, поэтому небольшой размер порции не
    блокирует ни MPD, ни веб-поток.

    :returns: ``{"added": [имена], "new_wave": bool, "pending": bool}``.
    """
    music_dir = Path(config.paths.music_dir)
    music_dir.mkdir(parents=True, exist_ok=True)

    server_media = fetcher.list_remote_media() or []
    server_audio = [n for n in server_media if Path(n).suffix.lower() in AUDIO_EXTS]

    text = fetcher.read_playlist_raw() or ""
    sig, titles = manifest_from_text(text, int(config.youtubot.wave_size))
    new_wave = wave.set_wave(sig, titles)

    added = _replenish(config, wave, fetcher, music_dir, server_audio, max_files=max_files)

    # Флаг «грузится волна» НЕ может залипнуть: снимаем, если волна пришла
    # (новый манифест), что-то добавилось, или сервер уже скушал request.txt
    # (пустой файл считаем съеденным). Остаточную страховку даёт TTL.
    request_gone = not server_request_pending(fetcher, config.youtubot.request_filename)
    if added or new_wave or request_gone:
        wave.set_pending(False)

    return {"added": added, "new_wave": new_wave, "pending": wave.is_pending()}


def wave_payload(
    config, wave: WaveState, queue_names: Optional[List[str]] = None
) -> List[Dict[str, str]]:
    """Хвост волны для UI: только пункты, для которых реально есть файл.

    Пункт попадает в список, только если его файл существует локально или в
    серверном листинге последнего такта (``wave.available()``). Пункты-обещания
    без файла не показываем. Дополнительно исключаем «зомби»: пункт, чей
    разрешённый файл уже стоит в живой очереди MPD (``queue_names``).
    """
    _sig, titles, cursor, _stall = wave.read()
    local_names = local_audio_names(config.paths.music_dir)
    server_audio = wave.available()
    queued = {Path(str(n)).name for n in (queue_names or []) if str(n).strip()}
    out: List[Dict[str, str]] = []
    for title in titles[cursor:]:
        resolved = resolve_title(title, server_audio, local_names)
        if resolved is None:
            continue
        kind, name = resolved
        if Path(name).name in queued:
            continue  # уже в очереди — не дублируем серой строкой «с диска»
        out.append({"title": title, "source": kind})
    return out


# --- топ-ап ЖИВОЙ ОЧЕРЕДИ (порт rpi wave_fetcher._replenish) ---------------

def _later_file_exists(
    titles_list: List[str],
    cursor: int,
    server_files: List[str],
    local_names: List[str],
) -> bool:
    """Есть ли ПОСЛЕ текущего пункт с реальным файлом (сервер ИЛИ диск).

    Сервер качает отобранные треки по порядку манифеста, а локальная библиотека
    уже лежит на диске. Поэтому файл любого следующего пункта означает: текущий
    пункт пропущен (неизвестен/сбой) — ждать его бессмысленно. В режиме A сервер
    обычно пуст, и именно диск-совпадение разблокирует хвост.
    """
    for title in titles_list[cursor + 1:]:
        want = normalize_title(title)
        if not want:
            continue
        for name in server_files:
            if want in normalize_title(Path(name).stem):
                return True
        if _library_match(title, local_names) is not None:
            return True
    return False


def _wave_incoming(wave: WaveState, fetcher, config) -> bool:
    """Волна ещё в пути: поднят флаг загрузки или на сервере висит ``request.txt``.

    Пустой (0-байтный) ``request.txt`` — мусор от оборванной загрузки (сервер его
    удаляет сам), поэтому считаем его отсутствующим: иначе он бы навсегда
    блокировал и добор волны, и автозапрос новой.
    """
    if wave.is_pending():
        return True
    return server_request_pending(fetcher, config.youtubot.request_filename)


#: Последний выложенный снимок диска по ``data_dir`` (в памяти процесса).
_KNOWN_PUSHED: Dict[str, List[str]] = {}


def _push_known(config, fetcher) -> None:
    """Выкладывает на сервер ``known.txt`` — СНИМОК диска прямо сейчас.

    Пишем только когда снимок изменился (в т.ч. при удалении файлов): иначе
    каждый такт дёргали бы SFTP впустую. Пустой диск выкладывает ПУСТОЙ
    ``known.txt`` (удаления обязаны доезжать до сервера). Сбой выкладки не
    ломает добор.
    """
    writer = getattr(fetcher, "write_known", None)
    if writer is None:
        return
    try:
        names = known_snapshot_lines(config)
        key = str(Path(config.paths.data_dir))
        if _KNOWN_PUSHED.get(key) == names:
            return
        writer(names)
        _KNOWN_PUSHED[key] = list(names)
    except Exception:  # noqa: BLE001 - служебный файл не критичен
        log.debug("Не удалось обновить known.txt", exc_info=True)


def _download_to_library(
    config,
    fetcher,
    music_dir: Path,
    name: str,
    local_names: List[str],
    delete_remote: bool,
    video_id: Optional[str] = None,
) -> Optional[str]:
    """Скачивает файл в библиотеку (и удаляет на сервере); ``None`` при сбое.

    Если файл с таким именем уже лежит в библиотеке — НЕ качаем его заново
    (сервер иногда присылает пункт, который у нас уже есть: он не знал о
    скачивании на момент формирования манифеста). Иначе текущий трек
    перезаписывался бы прямо во время проигрывания.

    ``video_id`` (контракт v2) запоминается в клиентском индексе, чтобы
    сервер дальше отсекал трек по id, а не по локализованному названию.
    """
    existing = Path(music_dir) / Path(str(name)).name
    if existing.is_file():
        base = existing.name
        if base not in local_names:
            local_names.append(base)
        log.info("Пункт уже на диске — скачивание не нужно: %s", base)
        record_known_id(config, base, video_id or "")
        if delete_remote:
            try:
                fetcher.delete_remote(name)
            except Exception:  # noqa: BLE001
                log.debug("Не удалось удалить %r на сервере", name, exc_info=True)
        return base

    path = fetcher.download(name, music_dir)
    if path is None:
        return None
    if delete_remote:
        try:
            fetcher.delete_remote(name)
        except Exception:  # noqa: BLE001
            log.debug("Не удалось удалить %r на сервере", name, exc_info=True)
    if path.name not in local_names:
        local_names.append(path.name)
    record_known_id(config, path.name, video_id or "")
    return path.name


def _local_name_by_norm(local_names: List[str], norm: str) -> Optional[str]:
    """Локальный файл с такой же нормализованной формой названия (или ``None``)."""
    if not norm:
        return None
    for name in local_names:
        if normalize_title(Path(str(name)).stem) == norm:
            return Path(str(name)).name
    return None


def _trim_library(
    config,
    music_dir: Path,
    keep: Any = None,
    reserve: int = 0,
) -> List[str]:
    """Держит библиотеку в пределах ``youtubot.buffer_size`` (LRU, с защитой ``keep``).

    Живой путь (``top_up_tick``) раньше не проверял размер вовсе: файлы копились
    безгранично (на 09.11.2026 — 804 при дефолтном лимите 500). Здесь вызываем
    вытеснение там, где реально происходит скачивание.

    :param keep: имена, которые удалять нельзя (текущий трек и очередь MPD).
    :param reserve: сколько свободных слотов оставить (перед скачиванием — 1).
    """
    try:
        limit = max(
            0,
            int(getattr(getattr(config, "youtubot", None), "buffer_size", 0) or 0),
        )
    except (TypeError, ValueError):
        return []
    if limit <= 0:
        return []
    goal = max(0, limit - max(0, int(reserve)))
    try:
        total = len(local_audio_names(music_dir))
    except OSError as exc:
        log.debug("Потолок библиотеки: не удалось посчитать файлы: %s", exc)
        return []
    if total <= goal:
        return []
    history = library.load_play_history(library.history_path(config.paths.data_dir))
    removed = library.evict_to_fit(music_dir, goal, history, keep=keep)
    if removed:
        log.info(
            "Вытеснено из библиотеки: %d (потолок %d, было файлов %d)",
            len(removed),
            limit,
            total,
        )
    return removed


def _finish_pending(wave: WaveState, fetcher, config, added: List[str], new_wave: bool) -> None:
    """Снимает «Загружаю волну…», если пришла волна/добавился трек/исчез request.txt."""
    request_gone = not server_request_pending(fetcher, config.youtubot.request_filename)
    if added or new_wave or request_gone:
        wave.set_pending(False)


def _drain_when_full(
    config,
    wave: WaveState,
    fetcher,
    music_dir: Path,
    server_audio: List[str],
    local_names: List[str],
) -> List[str]:
    """Очередь полна: «спасаем» готовые файлы сервера в библиотеку.

    Пока очередь заполнена до ``list_target``, добор их не возьмёт, а любой новый
    заказ заставит сервер СТЕРЕТЬ папку — готовое пропало бы. Скачиваем файлы в
    библиотеку (и удаляем на сервере), очередь и курсор не трогаем.
    """
    if _wave_incoming(wave, fetcher, config):
        return []  # волна ещё едет — не трогаем возможные недокачанные файлы
    _sig, titles, _cursor, _stall = wave.read()
    if not titles:
        return []  # нет манифеста — чужие файлы не трогаем

    delete_remote = bool(config.youtubot.delete_remote_after_download)
    saved: List[str] = []
    for name in sorted(server_audio):
        local = Path(name).name
        try:
            if local in local_names or (music_dir / local).is_file():
                if delete_remote:
                    try:
                        fetcher.delete_remote(name)
                    except Exception:  # noqa: BLE001
                        pass
                continue
            result = _download_to_library(
                config, fetcher, music_dir, name, local_names, delete_remote
            )
            if result is not None:
                saved.append(result)
                _push_known(config, fetcher)
        except Exception:  # noqa: BLE001 - один сбойный файл не рвёт такт
            log.debug("Не удалось «спасти» %r", name, exc_info=True)
    return saved


def top_up_tick(
    config,
    wave: WaveState,
    fetcher,
    queue,
    list_target: Optional[int] = None,
) -> Dict[str, object]:
    """Один такт топ-апа ЖИВОЙ очереди до ``list_target`` по манифесту волны.

    Порт rpi ``WaveFetcher._replenish``: держим очередь MPD в размере
    ``list_target`` строго в порядке манифеста. Для пункта волны:

    - есть на сервере → качаем в библиотеку (``mpd.update``), ставим в очередь;
    - есть на диске → подставляем оттуда;
    - нет нигде → ждём волну, но не дольше ``wave_stall_seconds``; если сервер
      уже перешагнул пункт (есть файл следующего) — пропускаем сразу.

    Когда очередь полна — ``_drain_when_full`` сохраняет готовые файлы сервера в
    библиотеку, чтобы новый заказ их не стёр. На сервер выкладывается СНИМОК
    диска (``known.txt``, режим A) — сервер не качает то, что у нас уже есть.

    ``queue`` — адаптер с методами ``queue_files()`` (имена непотоковых треков
    очереди), ``add_local(name)`` (дописать в конец) и ``after_download()``
    (обновить базу MPD после скачивания).

    :returns: ``{"added": [...], "new_wave": bool, "pending": bool, "drained": [...]}``.
    """
    music_dir = Path(config.paths.music_dir)
    music_dir.mkdir(parents=True, exist_ok=True)
    delete_remote = bool(config.youtubot.delete_remote_after_download)

    server_media = fetcher.list_remote_media() or []
    server_audio = [n for n in server_media if Path(n).suffix.lower() in AUDIO_EXTS]
    # Хвост UI показывает только то, для чего файл реально есть (локально или
    # на сервере) — сохраняем серверный листинг последнего такта.
    wave.set_available(server_audio)

    local_names = local_audio_names(music_dir)
    # Антиповтор: пункты волны, звучавшие недавно (включая текущий трек — он же
    # сид запроса), повторно не ставим и не качаем. Без этого сервер, который
    # строит волну вокруг сида, присылал ту же песню вторым кругом.
    recent_norms = recent_play_norms(config)
    text = fetcher.read_playlist_raw() or ""
    sig, titles, ids_by_norm = manifest_entries(text, int(config.youtubot.wave_size))
    # НОВАЯ волна: диск-совпадения (матч манифеста с локальной библиотекой) — в
    # начало хвоста, чтобы забрать их первыми. При смене ``sig`` курсор и так
    # сбрасывается. При НЕизменном ``sig`` порядок НЕ трогаем (иначе поедет курсор).
    if sig != wave.read()[0]:
        titles = disk_first_titles(titles, local_names)
    new_wave = wave.set_wave(sig, titles)

    target_raw = list_target
    if target_raw is None:
        target_raw = getattr(getattr(config, "autoplay", None), "list_target", 3)
    target = max(0, int(target_raw))
    stall_limit = max(
        1.0, float(getattr(getattr(config, "autoplay", None), "wave_stall_seconds", 120.0))
    )
    stale_limit = max(
        stall_limit,
        float(
            getattr(
                getattr(config, "autoplay", None),
                "request_stale_seconds",
                1800.0,
            )
        ),
    )

    # Режим A: серверу выкладываем снимок диска (пишем только при отличии).
    # Так до сервера доходят УДАЛЕНИЯ из tracklog.unlink_local/flush_pending_deletes.
    _push_known(config, fetcher)
    _sig, titles_list, cursor, stall_since = wave.read()
    queue_names = [Path(n).name for n in queue.queue_files()]
    present = set(queue_names)
    need = target - len(queue_names)
    added: List[str] = []
    drained: List[str] = []
    now = time.time()

    if need <= 0:
        drained = _drain_when_full(
            config, wave, fetcher, music_dir, server_audio, local_names
        )
        _trim_library(config, music_dir, keep=set(present) | set(drained))
        _finish_pending(wave, fetcher, config, added, new_wave)
        return {
            "added": added,
            "new_wave": new_wave,
            "pending": wave.is_pending(),
            "drained": drained,
        }

    incoming_cache: Optional[bool] = None

    # Локальная библиотека — ПЕРВЫЙ источник. Пока в ней есть треки, которые
    # давно не играли, волну не трогаем: скачиваний нет вообще, играем с диска.
    # К серверу обращаемся, только когда кандидатов в библиотеке не осталось
    # (всё проиграно в окне антиповтора).
    if getattr(getattr(config, "autoplay", None), "local_first", True):
        history = library.load_play_history(
            library.history_path(config.paths.data_dir)
        )
        picks = local_refill_names(
            music_dir, set(present), history, need, exclude_norms=recent_norms
        )
        for name in picks:
            try:
                placed = bool(queue.add_local(name))
            except Exception as exc:  # noqa: BLE001 - один сбойный файл не рвёт такт
                log.warning("С диска: не удалось поставить %r: %s", name, exc)
                break
            if not placed:
                # MPD отказал (битый/нулевой файл) — не считаем пункт забранным.
                log.warning("С диска: MPD не принял %r — пропускаю", name)
                continue
            present.add(name)
            added.append(name)
            need -= 1
            log.info("С диска: %s", name)
        if need <= 0:
            return {
                "added": added,
                "new_wave": new_wave,
                "pending": wave.is_pending(),
                "drained": drained,
            }

    def _incoming() -> bool:
        """Дешёвая проверка «волна едет» с кэшем на такт (SFTP не дёргаем зря)."""
        nonlocal incoming_cache
        if incoming_cache is None:
            incoming_cache = _wave_incoming(wave, fetcher, config)
        return incoming_cache

    def _floor_blocked(n: int = 1) -> bool:
        """«Пол»: сдвиг опустошил бы хвост, а волна не едет (нет request/pending).

        Последний пункт манифеста держим в хвосте — это «приглашение»
        автопродлению заказать новую волну. Входящая волна пол снимает.
        """
        return cursor + n >= len(titles_list) and not _incoming()

    def _hold() -> None:
        """Отмечает момент «упёрлись в пол» (если ещё не отмечен)."""
        if stall_since is None:
            wave.set_stall(now)

    def _advance(n: int = 1, reset_stall: bool = True) -> None:
        """Безусловно двигает курсор на ``n`` (вызывать, только если пол не мешает)."""
        nonlocal cursor, stall_since
        cursor += n
        wave.advance(n)
        if reset_stall:
            stall_since = None

    while need > 0 and cursor < len(titles_list):
        title = titles_list[cursor]
        want = normalize_title(title)
        if want and want in recent_norms:
            # Уже звучало в окне антиповтора (текущий трек/недавний пункт) —
            # повтор не нужен ни с диска, ни с сервера. Если сервер прислал id,
            # запоминаем его для локального файла: тогда в следующий раз сервер
            # отсечёт трек по id, даже если название в миксе было другим.
            video_id = ids_by_norm.get(want, "")
            if video_id:
                local = _local_name_by_norm(local_names, want)
                if local:
                    record_known_id(config, local, video_id)
            log.info("Пункт волны уже играл недавно — пропускаю: %r", title)
            if _floor_blocked():
                _hold()
                break
            _advance()
            continue
        resolved = resolve_title(title, server_audio, local_names)

        if resolved is None:
            if _later_file_exists(titles_list, cursor, server_audio, local_names):
                # Файл следующего пункта уже есть (сервер/диск) — текущий пропущен.
                log.info("Пункт волны пропущен (файла текущего нет): %r", title)
                if _floor_blocked():
                    _hold()
                    break
                _advance()
                continue
            if _incoming():
                # Волна «едет» (pending или висит request.txt) — ждём, но не
                # бесконечно: сервер, молчащий дольше stale_limit (например
                # «ничего не скачал; keeping request for retry»), считаем
                # протухшим и обрабатываем пункт как «нет нигде» ниже.
                if stall_since is None:
                    wave.set_stall(now)
                    break
                if now - stall_since < stale_limit:
                    break
                log.warning(
                    "Волна молчит > %.0f c — считаю request протухшим", stale_limit
                )
                # fall through (без continue): ниже сработает ветка stall/пропуска,
                # где stall_since уже стар и окно истекло немедленно.
            if not server_audio:
                # Файлов сервера нет: ждём окно, затем пропускаем ПО ОДНОМУ
                # пункту (весь остаток разом не вычищаем — волна не опустеет).
                if stall_since is None:
                    wave.set_stall(now)
                    break
                if now - stall_since < stall_limit:
                    break
                if _floor_blocked():
                    _hold()
                    break
                # stall_since НЕ сбрасываем: если волна едет — за такт дойдём до
                # конца манифеста; если нет — пол удержит последний пункт.
                _advance(reset_stall=False)
                continue
            if stall_since is None:
                wave.set_stall(now)
                break
            if now - stall_since < stall_limit:
                break
            log.info("Пункт волны пропущен (нет нигде): %r", title)
            if _floor_blocked():
                _hold()
                break
            _advance(reset_stall=False)
            continue

        kind, name = resolved
        local_name = Path(name).name
        if local_name in present or name in present:
            # Уже стоит в очереди — добавлять нечего. Пункт забран: пол не мешает.
            if ids_by_norm.get(want):
                record_known_id(config, local_name, ids_by_norm[want])
            _advance()
            continue

        if kind == "disk":
            ok = bool(queue.add_local(local_name))
            if ok:
                record_known_id(config, local_name, ids_by_norm.get(want, ""))
        else:
            _trim_library(
                config,
                music_dir,
                keep=set(present) | set(added),
                reserve=1,
            )
            saved = _download_to_library(
                config,
                fetcher,
                music_dir,
                name,
                local_names,
                delete_remote,
                video_id=ids_by_norm.get(want, ""),
            )
            if saved is None:
                ok = False
            else:
                queue.after_download()
                ok = bool(queue.add_local(saved))
                if ok:
                    _push_known(config, fetcher)
                if name in server_audio:
                    server_audio.remove(name)
                local_name = saved

        if not ok:
            if local_name in [Path(n).name for n in queue.queue_files()]:
                present.add(local_name)  # трек уже в очереди — не сбой
                _advance()
                continue
            wave.set_stall(now)
            break

        present.add(local_name)
        added.append(local_name)
        need -= 1
        _advance()

    # Страховка: на сервере остались готовые файлы, а очередь не полна — забираем
    # (в т.ч. когда хвост удержан «полом» и курсор не дошёл до конца манифеста).
    if need > 0 and (cursor >= len(titles_list) or server_audio):
        for name in sorted(server_audio):
            if need <= 0:
                break
            leftover_norm = normalize_title(Path(str(name)).stem)
            if leftover_norm and leftover_norm in recent_norms:
                # Файл сервера — повтор из окна антиповтора: в очередь не берём.
                log.info("Файл сервера уже играл недавно — пропускаю: %r", name)
                continue
            _trim_library(
                config,
                music_dir,
                keep=set(present) | set(added),
                reserve=1,
            )
            saved = _download_to_library(
                config,
                fetcher,
                music_dir,
                name,
                local_names,
                delete_remote,
                video_id=ids_by_norm.get(
                    normalize_title(Path(str(name)).stem), ""
                ),
            )
            if saved is None:
                continue
            queue.after_download()
            if queue.add_local(saved):
                added.append(saved)
                need -= 1
                _push_known(config, fetcher)

    # Третий приоритет: манифест исчерпан и сервер молчит — добираем буфер из
    # локальной библиотеки (самые «забытые» первыми). Курсор волны не двигаем.
    if need > 0 and getattr(
        getattr(config, "autoplay", None), "local_refill", True
    ):
        history = library.load_play_history(
            library.history_path(config.paths.data_dir)
        )
        picks = local_refill_names(
            music_dir,
            set(present) | set(added),
            history,
            need,
            exclude_norms=recent_norms,
        )
        for name in picks:
            try:
                placed = bool(queue.add_local(name))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Добор из библиотеки: не удалось добавить %r: %s", name, exc
                )
                break
            if not placed:
                log.warning("Добор из библиотеки: MPD не принял %r — пропускаю", name)
                continue
            present.add(name)
            added.append(name)
            need -= 1
            log.info("Добор из библиотеки: %s", name)

    # Страховка по размеру: библиотека не должна превышать buffer_size.
    # keep — всё, что стоит в очереди (включая текущий трек), не удаляем.
    _trim_library(config, music_dir, keep=set(present) | set(added))

    _finish_pending(wave, fetcher, config, added, new_wave)
    return {
        "added": added,
        "new_wave": new_wave,
        "pending": wave.is_pending(),
        "drained": drained,
    }
