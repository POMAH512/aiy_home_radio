"""Волна «Моего плейлиста»: заказ, манифест и топ-ап ЖИВОЙ очереди.

«Мой плейлист» — это живая очередь MPD (буфер) размером ``autoplay.list_target``.
Треки ТРАНЗИТНЫ: после проигрывания (или пропуска) они уходят из очереди (MPD
``consume``/``next``), а их локальные файлы удаляются (см. :mod:`radio.control`).

Топ-ап (порт rpi ``wave_fetcher._replenish``) держит очередь заполненной по
манифесту волны ``playlist.txt``: пункт берётся с сервера (скачивается в
``music_dir``) или из уже скачанного локального файла; недоступный пункт ждёт
ограниченно (``wave_stall_seconds``), затем пропускается — зависнуть нельзя.

Дедуп: персистентный список ``known.json`` (см. :mod:`radio.library`) хранит ВСЕ
названия, когда-либо скачанные, и выкладывается на сервер как ``known.txt`` — уже
виденное не качается повторно, даже если файл удалён после проигрывания.

Все SFTP-вызовы идут через :class:`radio.yt_fetcher.YtFetcher` (retry/timeout из
:mod:`radio.netutil`), поэтому ни один шаг не может висеть бесконечно.
"""

from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
    titles = [line.strip() for line in text.splitlines() if line.strip()]
    if wave_size and wave_size > 0:
        titles = titles[: int(wave_size)]
    return sig, titles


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


def known_titles(playlist) -> List[str]:
    """Нормализованные названия текущих локальных треков (для ``known.txt``)."""
    names: List[str] = []
    for path in playlist.list_tracks():
        title = normalize_title(Path(path).stem)
        if title:
            names.append(title)
    return names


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

    q_tokens = q.split()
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
        elif q_tokens and all(token in norm for token in q_tokens):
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


def wave_payload(config, wave: WaveState) -> List[Dict[str, str]]:
    """Хвост волны для UI: только пункты, для которых реально есть файл.

    Пункт попадает в список, только если его файл существует локально или в
    серверном листинге последнего такта (``wave.available()``). Пункты-обещания
    без файла не показываем.
    """
    _sig, titles, cursor, _stall = wave.read()
    local_names = local_audio_names(config.paths.music_dir)
    server_audio = wave.available()
    out: List[Dict[str, str]] = []
    for title in titles[cursor:]:
        resolved = resolve_title(title, server_audio, local_names)
        if resolved is None:
            continue
        kind, _name = resolved
        out.append({"title": title, "source": kind})
    return out


# --- топ-ап ЖИВОЙ ОЧЕРЕДИ (порт rpi wave_fetcher._replenish) ---------------

def _later_file_exists(
    titles_list: List[str], cursor: int, server_files: List[str]
) -> bool:
    """Есть ли на сервере файл ЛЮБОГО пункта волны после текущего.

    Сервер качает отобранные треки по порядку манифеста, поэтому такой файл
    означает: текущий пункт он пропустил (неизвестен/сбой) — ждать бессмысленно.
    """
    for title in titles_list[cursor + 1:]:
        want = normalize_title(title)
        if not want:
            continue
        for name in server_files:
            if want in normalize_title(Path(name).stem):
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


def _known_set(config) -> set:
    """Персистентный набор «известных» (нормализованных) названий."""
    try:
        return set(library.load_known(library.known_path(config.paths.data_dir)))
    except Exception:  # noqa: BLE001 - дедуп не критичен
        return set()


def _title_is_known(known: set, title: str) -> bool:
    """Есть ли название волны в персистентном ``known`` (сервер его не отдаст)."""
    want = normalize_title(title)
    return bool(want) and want in known


def _push_known(config, fetcher) -> None:
    """Выкладывает на сервер ПЕРСИСТЕНТНЫЙ ``known.txt`` (все виденные названия).

    Список переживает удаление файлов (см. :func:`radio.library.add_known`), поэтому
    сервер не скачивает заново уже проигранное. Сбой выкладки не ломает добор.
    """
    writer = getattr(fetcher, "write_known", None)
    if writer is None:
        return
    try:
        names = library.load_known(library.known_path(config.paths.data_dir))
        if names:
            writer(names)
    except Exception:  # noqa: BLE001 - служебный файл не критичен
        log.debug("Не удалось обновить known.txt", exc_info=True)


def _remember_known(config, name: str) -> None:
    """Добавляет название в персистентный «известный» список (для ``known.txt``)."""
    try:
        title = normalize_title(Path(name).stem)
        if title:
            library.add_known(library.known_path(config.paths.data_dir), title)
    except Exception:  # noqa: BLE001 - дедуп не критичен для добора
        log.debug("Не удалось запомнить %r", name, exc_info=True)


def _download_to_library(
    config,
    fetcher,
    music_dir: Path,
    name: str,
    local_names: List[str],
    delete_remote: bool,
) -> Optional[str]:
    """Скачивает файл в библиотеку (и удаляет на сервере); ``None`` при сбое."""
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
    _remember_known(config, path.name)
    return path.name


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
    - есть в библиотеке («известен» серверу) → подставляем оттуда;
    - нет нигде → ждём волну, но не дольше ``wave_stall_seconds``; если сервер
      уже перешагнул пункт (есть файл следующего) — пропускаем сразу.

    Когда очередь полна — ``_drain_when_full`` сохраняет готовые файлы сервера в
    библиотеку, чтобы новый заказ их не стёр. Скачанные названия попадают в
    персистентный ``known.json`` (дедуп на сервере), а файлы удаляются после
    проигрывания вне этого модуля.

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

    text = fetcher.read_playlist_raw() or ""
    sig, titles = manifest_from_text(text, int(config.youtubot.wave_size))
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

    local_names = local_audio_names(music_dir)
    known = _known_set(config)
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
        _finish_pending(wave, fetcher, config, added, new_wave)
        return {
            "added": added,
            "new_wave": new_wave,
            "pending": wave.is_pending(),
            "drained": drained,
        }

    incoming_cache: Optional[bool] = None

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
        resolved = resolve_title(title, server_audio, local_names)

        if resolved is None:
            if _title_is_known(known, title):
                # Пункт уже был скачан ранее (дедуп известен серверу) — повторно
                # он не приедет: ждать бесполезно, пропускаем сразу, чтобы волна
                # дошла до конца и автопродление запросило новую.
                log.info("Пункт волны пропущен (уже известен серверу): %r", title)
                if _floor_blocked():
                    _hold()
                    break
                _advance()
                continue
            if _later_file_exists(titles_list, cursor, server_audio):
                # Файл следующего пункта уже приехал — текущий сервер пропустил.
                log.info("Пункт волны пропущен (сервер его не качал): %r", title)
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
            _advance()
            continue

        if kind == "disk":
            ok = bool(queue.add_local(local_name))
        else:
            saved = _download_to_library(
                config, fetcher, music_dir, name, local_names, delete_remote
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
            saved = _download_to_library(
                config, fetcher, music_dir, name, local_names, delete_remote
            )
            if saved is None:
                continue
            queue.after_download()
            if queue.add_local(saved):
                added.append(saved)
                need -= 1
                _push_known(config, fetcher)

    _finish_pending(wave, fetcher, config, added, new_wave)
    return {
        "added": added,
        "new_wave": new_wave,
        "pending": wave.is_pending(),
        "drained": drained,
    }
