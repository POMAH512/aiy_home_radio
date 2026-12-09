"""Фасад управления радио.

:class:`RadioController` - ЕДИНСТВЕННАЯ публичная точка входа: ``webapp``,
``gpio_io``, ``wave_worker``, ``init`` и тесты вызывают ``controller.<method>``.
Внутри фасад держит два сервиса и делегирует им свою работу:

* :class:`radio.announcer.Announcer` - речь и писк (TTS, ducking/пауза,
  межпроцессный замок объявлений);
* :class:`radio.tracklog.TrackLog` - история прослушиваний и транзитные
  удаления файлов (обслуживается серверным тактом, а не GET-запросами).

Здесь остаются плейлист/станции/источник, очередь для топ-апа, громкость MPD,
сводный статус и выключение питания.

Важно: ``radio-web`` и ``radio-gpio`` - РАЗНЫЕ процессы, каждый создаёт свой
``RadioController``. Поэтому объявления (:meth:`RadioController.speak`,
:meth:`RadioController.play_sample`) сериализуются не только замком сессии, но
и межпроцессным файловым замком ``/run/radio/audio.lock`` (см.
:mod:`radio.audio.lock`): одновременно в системе звучит ровно одно объявление.
"""

from __future__ import annotations

import logging
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import library
from . import stations as station_catalog
from .announcer import Announcer
from .audio.ducking import AnnouncingFlag, MusicPauser
from .audio.lock import AudioLock
from .audio.session import AudioSession
from .autoplay import set_user_paused
from .config import Config
from .mpdctl import MPDController
from .playlist import PlaylistError, PlaylistManager
from .tracklog import TrackLog
from .tts import TTS

log = logging.getLogger(__name__)

SOURCE_RADIO = "radio"
SOURCE_PLAYLIST = "playlist"
VALID_SOURCES = (SOURCE_RADIO, SOURCE_PLAYLIST)


def _queue_pos(entry: Dict[str, Any]) -> int:
    """Позиция записи очереди для сортировки (``-1``, если неизвестна)."""
    pos = entry.get("pos")
    return pos if isinstance(pos, int) else -1


def _station_host(url: str) -> str:
    """Хост потока станции (для группировки по вещателю)."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _station_after(station_id: Optional[str], step: int):
    """Соседняя станция каталога, по возможности от ДРУГОГО вещателя.

    ``step`` = +1 (вперёд) или -1 (назад). Если у текущей станции сменить
    вещателя нельзя (каталог из одного хоста), возвращается обычный сосед, то
    есть поведение остаётся прежним.
    """
    first = station_catalog.neighbour(station_id or "", step)
    current = station_catalog.by_id(station_id) if station_id else None
    if first is None or current is None:
        return first
    host = _station_host(current.url)
    candidate = first
    for _ in range(len(station_catalog.STATIONS)):
        if _station_host(candidate.url) != host:
            return candidate
        nxt = station_catalog.neighbour(candidate.id, step)
        if nxt is None:
            break
        candidate = nxt
    return first


class Controller(ABC):
    """Интерфейс управления, на который завязан GPIO-контроллер кнопки."""

    @abstractmethod
    def play_pause(self) -> None:
        """Пауза/воспроизведение."""

    @abstractmethod
    def next(self) -> None:
        """Следующий трек/станция."""

    @abstractmethod
    def prev(self) -> None:
        """Предыдущий трек/станция."""

    @abstractmethod
    def toggle_source(self) -> None:
        """Переключить источник радио/плейлист."""

    @abstractmethod
    def volume_step(self, delta: int) -> int:
        """Изменить громкость на ``delta``; вернуть новую громкость."""

    @abstractmethod
    def speak_volume(self) -> None:
        """Озвучить текущую громкость."""

    @abstractmethod
    def poweroff(self) -> None:
        """Выключить питание устройства."""

    @abstractmethod
    def beep(self) -> None:
        """Короткий звуковой сигнал нажатия."""


class RadioController(Controller):
    """Реализация управления радио поверх MPD/TTS/плейлиста."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.mpd = MPDController(config.mpd)
        self.tts = TTS(config.audio, config.paths.voice_cache_dir, config.net)
        self.playlist = PlaylistManager(config.paths.music_dir)
        self.source = SOURCE_RADIO
        #: id текущей станции в плоском каталоге (см. radio.stations).
        self.station_id: Optional[str] = (
            station_catalog.STATIONS[0].id if station_catalog.STATIONS else None
        )
        #: История прослушиваний для LRU-вытеснения локальной библиотеки.
        self.history_path = library.history_path(config.paths.data_dir)
        #: Флаг «идёт объявление» (счётчик, общий для speak/play_sample).
        self._announcer = AnnouncingFlag()
        #: Пауза MPD только для локального плейлиста (семантика прежнего _with_pause).
        self._pauser = MusicPauser(self.mpd, lambda: self.source)
        #: Единый порядок «объявление → пауза/duck → игра».
        self._session = AudioSession(self.tts, self._pauser, self._announcer)
        #: Речь и писк: TTS, ducking/пауза, межпроцессный замок объявлений.
        #: Писк нажатия - один короткий процесс pacat без ducking: при
        #: зафиксированной латентности sink'а провала нет, а приглушение музыки
        #: было бы слышимой дырой на каждом нажатии.
        self.announcer = Announcer(
            config,
            self.tts,
            self.mpd,
            self._session,
            label_provider=self._current_source_label,
        )
        #: История и транзитные удаления. Читатели очереди/текущего трека -
        #: методы фасада, поэтому подмена ``mpd`` в тестах видна сервису.
        self.tracklog = TrackLog(
            config,
            self.mpd,
            queue_files=self.queue_files,
            current_file_name=self.current_file_name,
            music_dir=config.paths.music_dir,
            history_path=self.history_path,
        )

    # --- источники -------------------------------------------------------

    def current_station(self) -> Optional["station_catalog.Station"]:
        """Текущая станция каталога (или первая, если id неизвестен)."""
        station = station_catalog.by_id(self.station_id) if self.station_id else None
        if station is None and station_catalog.STATIONS:
            station = station_catalog.STATIONS[0]
            self.station_id = station.id
        return station

    def actual_source(self) -> str:
        """Источник по факту MPD: поток → radio, локальный файл → playlist.

        ``self.source`` - это лишь последнее НАМЕРЕНИЕ (его выставляет UI/жесты),
        а после сбоя ``play_stream`` оно может разойтись с реальностью. При
        пустом/недоступном ``current()`` возвращаем текущий флаг, ничего не ломая.
        """
        try:
            current = self.mpd.current() or {}
            file = str(current.get("file") or "")
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось определить фактический источник: %s", exc)
            return self.source
        if not file:
            return self.source
        if file.startswith(("http://", "https://")):
            return SOURCE_RADIO
        return SOURCE_PLAYLIST

    def sync_source(self) -> str:
        """Приводит ``self.source`` к фактическому источнику MPD."""
        actual = self.actual_source()
        if actual != self.source:
            log.info("Источник приведён к факту: %s → %s", self.source, actual)
            self.source = actual
        return self.source


    def _apply_consume(self) -> None:
        """Включает MPD ``consume`` (идемпотентно): проигранное само уходит.

        Как в rpi ``service._apply_consume``: ``consume`` держим ВКЛЮЧЁННЫМ всегда.
        Станция-поток при этом не «съедается» (она не заканчивается), а сменённые
        потоки уходят сами; локальный проигранный трек тоже покидает очередь, из-за
        чего топ-ап видит свободное место и двигает волну. Ошибки не критичны.
        """
        try:
            self.mpd.consume(True)
        except Exception as exc:  # noqa: BLE001 - consume не должен ломать вызов
            log.debug("Не удалось включить consume: %s", exc)

    def begin_playlist(self) -> None:
        """Переводит источник в «Мой плейлист» и (вновь) включает ``consume``."""
        self.source = SOURCE_PLAYLIST
        self._apply_consume()

    def play_station(self, station_id: Optional[str] = None) -> None:
        """Включает станцию по id (или текущую) и переводит источник в radio.

        Неизвестный id игнорируется - остаётся текущая станция.
        """
        if station_id is not None and station_catalog.by_id(station_id) is not None:
            self.station_id = station_id
        station = self.current_station()
        if station is None:
            log.warning("Каталог станций пуст - включать нечего")
            return
        self.source = SOURCE_RADIO
        # ``consume`` ОСТАЁТСЯ включённым (rpi держит его всегда): поток-станция не
        # «съедается», т.к. никогда не заканчивается, а сменённые потоки уходят
        # сами. Выключать его нельзя - иначе проигранные локальные треки навсегда
        # застревают в живой очереди и топ-ап волны не двигается.
        self._apply_consume()
        # Станция ДОПИСЫВАЕТСЯ в очередь, НЕ стирая локальные треки «Моего
        # плейлиста» (rpi ``queue_ops.play_station``): прежние потоки уходят,
        # локальные остаются и продолжатся после станции.
        # Станция переключается в эфире, но очередь очищаем «Мой
        # плейлист» (rpi ``queue_ops.play_station``): удалять поток
        # бессмысленно, а текущий трек останется в очереди до топ-апа.
        try:
            self.mpd.play_stream(station.url)
        except Exception:
            # play_stream не сработал (сеть/хост): флаг radio больше не
            # соответствует факту - возвращаем его к тому, что реально играет,
            # и пробрасываем ошибку вызывающей стороне.
            self.sync_source()
            raise
        self._set_user_paused(False)
        log.info("Играет станция: %s", station.name)
        self._repair_music_volume()

    def _repair_music_volume(self) -> None:
        """Страховка после ducking: поток MPD не должен остаться на 0%.

        Пользовательская ручка громкости - только MPD (кнопка, веб). Громкость
        sink-input в PulseAudio принадлежит ducking'у; если пара duck/unduck
        разошлась (поток пересоздан во время объявления), новый поток
        наследует 0% и музыка играет «в тишину». Здесь - ремонт, не регулировка.
        """
        try:
            self.tts.repair_music_volume()
        except Exception as exc:  # noqa: BLE001 - звук не должен ломать жест
            log.debug("Громкость MPD-потока не проверена: %s", exc)

    def _set_user_paused(self, paused: bool) -> None:
        """Запоминает ручной стоп/паузу (автопродление не спорит с человеком)."""
        try:
            set_user_paused(self.config.paths.data_dir, paused)
        except Exception as exc:  # noqa: BLE001 - флаг не критичен
            log.debug("Не удалось сохранить user_paused: %s", exc)

    def _cycle_station(self, step: int) -> None:
        """Переходит к соседней станции каталога, по возможности меняя вещателя.

        У одной сети (напр. ``radiorecord.hostingradio.ru``) рекламные блоки идут
        синхронно: несколько нажатий подряд попадали в ту же рекламу. Поэтому
        ищем ближайшего соседа с ДРУГИМ хостом; если весь каталог от одного
        вещателя - берём обычного соседа.
        """
        station = _station_after(self.station_id, step)
        if station is None:
            log.warning("Каталог станций пуст - переключать нечего")
            return
        self.station_id = station.id
        self.play_station()

    def next_station(self) -> None:
        """Следующая станция по кругу (плоский порядок каталога)."""
        self._cycle_station(1)

    def prev_station(self) -> None:
        """Предыдущая станция по кругу (плоский порядок каталога)."""
        self._cycle_station(-1)

    def play_playlist(self, name: Optional[str] = None) -> None:
        """Возврат к «Моему плейлисту»: снять потоки и играть локальные треки.

        Очередь НЕ стирается и НЕ перезагружается из библиотеки: локальные треки
        уже живут в живой очереди MPD (их держит фоновый топ-ап). Проигранное
        уходит само (``consume``). Без имени играем первый локальный трек; имя
        переводит названный трек в начало очереди. Если локальных нет - озвучиваем
        «Мой плейлист пуст» (как раньше).
        """
        if name is not None:
            self.begin_playlist()
            self.mpd.purge_streams()
            self._play_named_local(name)
            self._set_user_paused(False)
            self._repair_music_volume()
            return

        if not self.queue_files():
            self.speak("Мой плейлист пуст")
            return
        self.begin_playlist()
        self.mpd.purge_streams()
        # Играем первый ЛОКАЛЬНЫЙ трек очереди (потоки уже сняты).
        with self.mpd.locked():
            for item in self.mpd.queue():
                file = str(item.get("file") or "")
                pos = item.get("pos")
                if file and not file.startswith(("http://", "https://")) and pos is not None:
                    self.mpd.play_pos(pos)
                    break
        self._set_user_paused(False)
        log.info("Играет «Мой плейлист»")
        self._repair_music_volume()

    def _play_named_local(self, name: str) -> None:
        """Переводит названный локальный трек в начало очереди и играет его.

        Если трека в очереди нет, но он есть в библиотеке - дописываем и играем
        (как rpi ``queue_ops.play_local_now``); иначе :class:`PlaylistError`.
        """
        base = Path(str(name)).name
        with self.mpd.locked():
            pos = self._local_pos(base)
            if pos is None:
                if not self.playlist.exists(base):
                    raise PlaylistError(f"Трек не найден: {name}")
                self.mpd.add(base)
                pos = self._local_pos(base)
            if pos is None:
                raise PlaylistError(f"Трек не найден: {name}")
            if pos != 0:
                self.mpd.move(pos, 0)
            self.mpd.play_pos(0)
        library.mark_played(self.history_path, base)
        log.info("Играет «Мой плейлист» с трека: %s", base)

    def _local_pos(self, base: str) -> Optional[int]:
        """Позиция локального трека с именем ``base`` в очереди (или ``None``)."""
        for item in self.mpd.queue():
            if Path(str(item.get("file") or "")).name == base:
                pos = item.get("pos")
                if pos is not None:
                    return pos
        return None

    def toggle_source(self) -> None:
        """Переключает источник: radio <-> playlist."""
        self.sync_source()
        if self.source == SOURCE_RADIO:
            self.play_playlist()
        else:
            self.play_station()

    def source_target_label(self) -> str:
        """Что заиграет после :meth:`toggle_source`, словами для озвучки.

        Из радио переключаемся на «Мой плейлист», из плейлиста - на станцию,
        которую выберет ``play_station()`` (``current_station()``: текущий id
        либо первая станция каталога). Выбор не меняет состояние, кроме той же
        нормализации ``station_id``, что делает и сам ``play_station()``.
        """
        self.sync_source()
        if self.source == SOURCE_RADIO:
            return "Мой плейлист"
        station = self.current_station()
        name = getattr(station, "name", None) if station is not None else None
        return f"Радио {name}" if name else "Радио"

    def _current_source_label(self) -> str:
        """Что играет сейчас, словами для :meth:`speak_current`.

        Приводит флаг источника к факту MPD и называет текущую станцию; это
        состояние фасада, поэтому провайдер текста передаётся в
        :class:`radio.announcer.Announcer` явно (без обратной ссылки).
        """
        self.sync_source()
        if self.source == SOURCE_RADIO:
            station = self.current_station()
            name = getattr(station, "name", None) if station is not None else None
            return f"Радио {name}" if name else "Радио"
        return "Плейлист"

    # --- базовое управление ---------------------------------------------

    def play_pause(self) -> None:
        """Пауза/воспроизведение (ручное действие - фиксируем ``user_paused``)."""
        self.mpd.toggle()
        try:
            playing = self.mpd.status().get("state") == "play"
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось узнать состояние MPD: %s", exc)
            return
        self._set_user_paused(not playing)
        if playing:
            self._repair_music_volume()

    def next(self) -> None:
        """Следующий трек (плейлист) или станция (радио).

        Для плейлиста - семантика «пропустить»: уходим вперёд и убираем из
        очереди покинутый трек (как ``next_local`` в rpi-radio); файл в кэше
        остаётся.
        """
        self.sync_source()
        if self.source == SOURCE_PLAYLIST:
            self._skip_playlist()
        else:
            self.next_station()

    def _skip_playlist(self) -> None:
        """Переход вперёд с удалением покинутого трека - ОДНОЙ атомарной операцией.

        Чтение статуса/очереди ≥ ``next()`` ≥ чтение текущего ≥ ``delete_file(left)``
        идут под одним замком, чтобы параллельный фоновый такт не вклинился между
        ними. В состоянии ``stop`` MPD-команда ``next`` отвечает ошибкой (нет
        текущей песни), поэтому «следующий» там - просто запуск первого локального
        трека. На паузе после ``next`` включаем воспроизведение.
        """
        with self.mpd.locked():
            status = self.mpd.status()
            state = status.get("state", "stop")
            local = [
                (item.get("pos"), str(item.get("file") or ""))
                for item in self.mpd.queue()
                if str(item.get("file") or "")
                and not str(item.get("file") or "").startswith(("http://", "https://"))
            ]
            if state == "stop":
                # В ``stop`` у MPD нет текущей песни, и команда ``next``
                # отвечает ошибкой. «Следующий» здесь - просто запуск первого
                # локального трека. Пустую очередь молча пропускаем -
                # вызывающий слой сам решит, что играть.
                pos = next((p for p, _ in local if p is not None), None)
                if pos is not None:
                    self.mpd.play_pos(pos)
                return
            if len(local) < 2:
                # В буфере меньше двух локальных записей: «вперёд» некуда -
                # ничего не удаляем и источник не трогаем (иначе последняя
                # песня пропадала бы из очереди).
                return
            left = self._current_basename()
            self.mpd.next()
            if state == "pause":
                # Жест «следующий» должен реально включить воспроизведение, а
                # не оставить MPD на паузе.
                self.mpd.play()
            if not left:
                return
            if left != self._current_basename():
                self.mpd.delete_file(left)

    def prev(self) -> None:
        """Предыдущий трек (плейлист) или станция (радио)."""
        if self.source == SOURCE_PLAYLIST:
            self._rewind_playlist()
        else:
            self.prev_station()

    def _rewind_playlist(self) -> None:
        """«Назад» в плейлисте: последний трек буфера переезжает в начало.

        Буфер кольцевой, поэтому «предыдущий» - последняя локальная запись после
        играющей. Прежний играющий трек убираем (файл исчезает сразу), как при
        переходе вперёд. Если позади играющей записи нет (в буфере одна песня) -
        ничего не делаем: кнопка «назад» в этом состоянии неактивна. Всё - под
        одним замком, без MPD-команды ``previous``.
        """
        with self.mpd.locked():
            entries = self.playlist_queue()
            playing_index = next(
                (i for i, entry in enumerate(entries) if entry.get("playing")),
                None,
            )
            if playing_index is None:
                return
            after = entries[playing_index + 1 :]
            if not after:
                # В буфере одна песня: перематывать некуда, ничего не трогаем
                # (иначе при consume=1 MPD удалит её из очереди).
                return
            target = after[-1]
            target_file = target["file"]
            target_pos = next(
                (
                    item.get("pos")
                    for item in self.mpd.queue()
                    if str(item.get("file") or "") == target_file
                    and item.get("pos") is not None
                ),
                None,
            )
            if target_pos is None:
                return
            prev = self._current_basename()
            self.mpd.move(int(target_pos), 0)
            self.mpd.play_pos(0)
            if prev and prev != self._current_basename():
                self.mpd.delete_file(prev)
                self.tracklog.unlink_local(prev)
                log.info("Назад: играет последний трек буфера: %s", target["name"])

    def _current_basename(self) -> str:
        """Имя файла текущего трека MPD (поток тоже; ``""`` если неизвестно)."""
        try:
            current = self.mpd.current() or {}
        except Exception:  # noqa: BLE001 - MPD может быть недоступен
            return ""
        return Path(str(current.get("file") or "")).name

    def playlist_queue(self) -> List[Dict[str, Any]]:
        """Локальные (не потоковые) записи очереди MPD в порядке проигрывания.

        :returns: ``[{name, file, playing}]``; ``playing`` - текущий трек.
        """
        current_file = str((self.mpd.current() or {}).get("file") or "")
        entries: List[Dict[str, Any]] = []
        for item in self.mpd.queue():
            file = str(item.get("file") or "")
            if not file or file.startswith(("http://", "https://")):
                continue
            entries.append(
                {
                    "name": Path(file).name,
                    "file": file,
                    "playing": bool(current_file) and file == current_file,
                }
            )
        return entries

    def remove_from_queue(self, name: str) -> bool:
        """Убирает трек из живой очереди MPD (файл в кэше остаётся)."""
        base = Path(str(name)).name
        if not base:
            return False
        return bool(self.mpd.delete_file(base))

    def purge_streams(self) -> int:
        """Убирает из очереди все потоковые (радио) записи; возвращает счёт.

        Станция - транзитная запись: она нужна MPD, чтобы «сыграть» поток, но не
        должна оставаться в списке между локальными треками. Вызывается перед
        тем, как включить трек «Моего плейлиста», чтобы MPD не ушёл в поток
        после последнего локального трека.
        """
        removed = 0
        with self.mpd.locked():
            for entry in sorted(self.mpd.queue(), key=_queue_pos, reverse=True):
                file = str(entry.get("file") or "")
                pos = entry.get("pos")
                if pos is None or not file.startswith(("http://", "https://")):
                    continue
                self.mpd.delete_pos(pos)
                removed += 1
        return removed

    # --- живая очередь: адаптер для топ-апа ------------------------------

    def queue_files(self) -> List[str]:
        """Имена непотоковых треков очереди MPD в порядке проигрывания."""
        return [
            Path(str(entry.get("file") or "")).name
            for entry in self.mpd.queue()
            if entry.get("file")
            and not str(entry.get("file")).startswith(("http://", "https://"))
        ]

    def add_local(self, name: str) -> bool:
        """Дописывает локальный трек в КОНЕЦ очереди (без дублей).

        Замок MPD держим ТОЛЬКО вокруг самих команд: обновление базы MPD
        (``update`` + ``wait_update``, полная переиндексация - секунды) выполняется
        ВНЕ замка. Иначе фоновый такт держал бы замок долго и стопорил управляющие
        запросы (``/api/next``/``/api/pause``), накапливая их в очередь.

        :returns: ``True``, если трек действительно добавлен.
        """
        base = Path(str(name)).name
        if not base:
            return False

        def present() -> bool:
            return base in {
                Path(str(entry.get("file") or "")).name for entry in self.mpd.queue()
            }

        with self.mpd.locked():
            if present():
                return False
            try:
                self.mpd.add(base)
                return True
            except Exception:
                pass  # база могла ещё не знать файл - обновим БЕЗ удержания замка

        # Долгая операция - без замка (иначе стопорит next/pause).
        try:
            self.after_download()
        except Exception as exc:  # noqa: BLE001 - обновление не критично
            log.debug("Не удалось обновить базу MPD: %s", exc)

        with self.mpd.locked():
            if present():
                return False
            try:
                self.mpd.add(base)
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("Не удалось добавить в очередь %s: %s", base, exc)
                return False

    def after_download(self) -> None:
        """Обновляет базу MPD, чтобы свежескачанный трек стал доступен в очереди."""
        self.mpd.update("")
        self.mpd.wait_update()

    def clear_pending(self, keep_ahead: int = 1) -> int:
        """Смена волны: оставить играющий трек и ``keep_ahead`` следом, убрать прочее.

        Возвращает число удалённых записей. Если ничего не играет - очередь
        очищается полностью (как rpi ``queue_ops.clear_pending``).
        """
        removed = 0
        with self.mpd.locked():
            entries = self.mpd.queue()
            try:
                raw_song = self.mpd.status().get("song")
                cur_pos = int(raw_song) if raw_song is not None else None
            except (TypeError, ValueError):
                cur_pos = None
            keep: set = set()
            if cur_pos is not None:
                keep.add(cur_pos)
                for step in range(1, max(0, int(keep_ahead)) + 1):
                    keep.add(cur_pos + step)
            for entry in sorted(entries, key=_queue_pos, reverse=True):
                pos = entry.get("pos")
                if pos is None or pos in keep:
                    continue
                self.mpd.delete_pos(pos)
                removed += 1
        return removed

    def removal_plan(self, requested: List[str]) -> Dict[str, Any]:
        """Что из ``requested`` реально можно убрать из живой очереди.

        Правила: НЕ убираем текущий/загруженный трек (в т.ч. на паузе/стопе, где
        ``song == -1``) и НЕ отдаём буфер локальных треков в ноль - минимум один
        локальный остаётся.

        :returns: ``{"positions": [pos...], "names": [...], "kept": [...],
        "blocked": [...], "current_hit": bool, "total": int}``. ``kept`` - то, что
        оставлено ради буфера; ``blocked`` - текущий/отсутствующие/потоки.
        """
        try:
            entries = self.mpd.queue()
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось прочитать очередь: %s", exc)
            return {
                "positions": [],
                "names": [],
                "kept": [],
                "blocked": [str(x) for x in requested],
                "current_hit": False,
                "total": 0,
            }

        current = self.current_file_name()
        local: List[Dict[str, Any]] = []
        by_name: Dict[str, int] = {}
        for entry in entries:
            pos = entry.get("pos")
            raw = str(entry.get("file") or "")
            if pos is None or not raw or raw.startswith(("http://", "https://")):
                continue
            name = Path(raw).name
            local.append({"pos": pos, "name": name})
            by_name.setdefault(name, pos)
        total = len(local)

        candidates: Dict[str, int] = {}
        kept: List[str] = []
        blocked: List[str] = []
        current_hit = False
        for raw in requested:
            name = Path(str(raw)).name
            if not name:
                continue
            if current and name == current:
                current_hit = True
                blocked.append(name)
                continue
            pos = by_name.get(name)
            if pos is None:
                blocked.append(name)
                continue
            candidates[name] = pos

        # Не оставляем буфер пустым: если уборка снесла бы все локальные - держим один.
        if candidates and total - len(candidates) < 1:
            keep = min(candidates, key=lambda n: candidates[n])
            kept.append(keep)
            del candidates[keep]

        return {
            "positions": list(candidates.values()),
            "names": list(candidates.keys()),
            "kept": kept,
            "blocked": blocked,
            "current_hit": current_hit,
            "total": total,
        }

    def set_volume(self, value: int) -> int:
        """Устанавливает громкость с учётом границ конфигурации."""
        clamped = max(self.config.audio.volume_min, min(self.config.audio.volume_max, int(value)))
        applied = self.mpd.set_volume(clamped)
        # Атрибуция: по журналам radio-gpio/radio-web видно, кто меняет громкость.
        log.info("Громкость: set_volume(%s) → применено %s", value, applied)
        return applied

    def volume_step(self, delta: int) -> int:
        """Меняет громкость на шаг и привязывает результат к сетке шага.

        Кнопка приводит громкость к сетке шага (5): если MPD стоит на
        «некруглом» значении (17 - выставили из веба или другим клиентом),
        то «вверх» даёт 20, «вниз» - 15 (а не 22/12). Иначе озвучка просит
        незакешированную фразу «Громкость 22» и отвечает с задержкой синтеза.
        """
        step = abs(int(delta))
        current = self.mpd.volume()
        if step <= 1:
            target = current + int(delta)
        elif delta > 0:
            target = -(-current // step) * step
            if target <= current:
                target += step
        else:
            target = (current // step) * step
            if target >= current:
                target -= step
        applied = self.set_volume(target)
        log.info("Громкость: volume_step(%+d) от %s → %s", delta, current, applied)
        return applied

    # --- узкий интерфейс для периферии (см. radio.gpio_ports) -------------

    @property
    def volume(self) -> Optional[int]:
        """Текущая громкость плеера для кнопки (``None``, если не прочитать)."""
        try:
            return int(self.mpd.volume())
        except Exception as exc:  # noqa: BLE001 - кнопке нельзя падать
            log.debug("Не удалось прочитать громкость: %s", exc)
            return None

    def player_status(self) -> Dict[str, Any]:
        """«Сырой» статус MPD для LED (без сборки веб-payload)."""
        return self.mpd.status()

    def prepare_phrase(self, text: str) -> Optional[Path]:
        """Синтезирует фразу заранее (делегирует в :class:`Announcer`)."""
        return self.announcer.prepare_phrase(text)

    def play_phrase(self, path: Any, duck: bool = True) -> None:
        """Проигрывает заранее подготовленную фразу (делегирует в :class:`Announcer`)."""
        self.announcer.play_phrase(path, duck=duck)

    def speak_volume(self) -> None:
        """Озвучивает текущую громкость (после длинного нажатия)."""
        self.announcer.speak_volume()

    def speak_current(self) -> None:
        """Озвучивает источник: «Радио <станция>» или «Плейлист»."""
        self.announcer.speak_current()

    def beep(self) -> None:
        """Звуковой сигнал нажатия (делегирует в :class:`Announcer`)."""
        self.announcer.beep()

    def poweroff(self) -> None:
        """Озвучивает прощание и выключает питание."""
        # Announcer сам берёт межпроцессный замок; при занятом замке фраза
        # пропускается (INFO), но выключение всё равно выполняется.
        self.announcer.speak("Выключаюсь")
        try:
            result = subprocess.run(
                ["sudo", "systemctl", "poweroff"], check=False, timeout=15
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.error("Не удалось выключить питание: %s", exc)
            return
        if result.returncode != 0:
            log.error(
                "Выключение не удалось: rc=%s (проверьте sudoers для systemctl poweroff)",
                result.returncode,
            )

    # --- объявления ------------------------------------------------------

    def is_announcing(self) -> bool:
        """``True``, пока синтез/воспроизведение объявления не завершены.

        Используется сервисом ``radio-gpio``: пока играет объявление, LED светит
        ровным ярким светом (:data:`radio.led.STATE_ANNOUNCEMENT`), а не мигает
        состоянием плеера. Флаг - общий рефкаунт :class:`AnnouncingFlag`.
        """
        return self.announcer.is_announcing()

    def _new_audio_lock(self, timeout: Optional[float] = None) -> AudioLock:
        """Замок объявления: межпроцессный файл + настроенный таймаут.

        Оставлен на фасаде для ``gpio_io`` (он ищет фабрику через
        ``getattr(actions, "_new_audio_lock")``): ``radio-web`` и ``radio-gpio`` -
        разные процессы, файловый замок сериализует их между собой. Реализация -
        в :meth:`radio.announcer.Announcer.new_audio_lock`.
        """
        return self.announcer.new_audio_lock(timeout)

    def speak(self, text: str) -> None:
        """Озвучивает текст поверх радио пофразово (делегирует в :class:`Announcer`)."""
        self.announcer.speak(text)

    def play_sample(self, path: Path) -> None:
        """Проигрывает звуковой образец как объявление (делегирует в :class:`Announcer`)."""
        self.announcer.play_sample(path)

    # --- информация для UI ----------------------------------------------

    def status(self) -> Dict[str, Any]:
        """Сводный статус для веб-интерфейса.

        Только чтение: историю и удаления обслуживает серверный такт
        (:meth:`poll_track_change`), а не GET-запросы браузера.
        """
        status = self.mpd.status()
        current = self.mpd.current() or {}
        station = self.current_station()
        station_payload = (
            {
                "id": station.id,
                "name": station.name,
                "url": station.url,
                "genre": station.genre,
            }
            if station is not None
            else None
        )
        return {
            "source": self.source,
            "state": status.get("state", "stop"),
            "volume": status.get("volume"),
            "station": station_payload,
            "current": current,
        }

    def current_file_name(self) -> str:
        """Имя текущего/загруженного ЛОКАЛЬНОГО трека (устойчиво к ``song == -1``).

        Берём ``currentsong`` (он остаётся валидным на паузе/стопе), а не числовой
        индекс ``song`` - в этих состояниях он часто ``-1``. Потоки → ``""``.
        """
        try:
            current = self.mpd.current() or {}
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось прочитать текущий трек: %s", exc)
            return ""
        raw = str(current.get("file") or "")
        if not raw or raw.startswith(("http://", "https://")):
            return ""
        return Path(raw).name

    def note_current(self, current: Dict[str, Any]) -> None:
        """Помечает текущий трек проигранным (делегирует в :class:`TrackLog`).

        Публичная обёртка сохранена для совместимости; веб-слой её больше не
        вызывает - историю ведёт серверный такт через :meth:`poll_track_change`.
        """
        self.tracklog.note_current(current)

    def flush_pending_deletes(self) -> None:
        """Обслуживает отложенные удаления (делегирует в :class:`TrackLog`)."""
        self.tracklog.flush_pending_deletes()

    def poll_track_change(self) -> None:
        """Серверный такт: пометить смену трека и дожать отложенные удаления.

        Вызывается :class:`radio.wave_worker.WaveSyncWorker` до сетевых
        операций такта. GET-запросы состояние не меняют. Сбой MPD только
        логируется; саму историю/удаления ведёт :class:`TrackLog`.
        """
        try:
            current = self.mpd.current() or {}
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось прочитать текущий трек для истории: %s", exc)
            current = {}
        self.tracklog.note_current(current)
