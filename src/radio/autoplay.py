"""Автопродление «бесконечного радио» (порт rpi ``autoplay``).

Идея: когда обменная папка сервера почти пуста (нет незабранных ``.ogg``), а
текущая волна исчерпана (осталось ``<= autoplay.server_refill_at`` непройденных
пунктов), мы сами отправляем ``request.txt`` с сидом — «исполнитель + название»
текущего трека. Сервер делает по нему новый микс (новую волну).

Правила запроса (важно!): сервер при новой пачке СТИРАЕТ обменную папку, поэтому
запрос шлём ТОЛЬКО когда:

- незабранных аудиофайлов на сервере ``== 0``;
- остаток текущей волны ``<= autoplay.server_refill_at`` (1);
- нет висящего ``request.txt`` (нашего или Telegram-бота);
- не истёк cooldown автозапроса (``cooldown_seconds``) и cooldown сида
  (``seed_cooldown_seconds``).

Поведение при пустой очереди:

- сид, кулдауны и флаг fallback помнятся в ``data/autoplay_state.json``;
- пока пачка едет, включается ``autoplay.fallback_station`` (без тишины);
- как только локальные треки появились — возвращаемся к «Моему плейлисту»;
- ``user_paused``: ручной стоп/пауза отключает автовозбуждение (resume) до
  ручного «play».

Все внешние сбои логируются и не пробрасываются наружу.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import stations as station_catalog
from .config import Config
from .order import known_snapshot_lines, local_audio_names, playable_tail
from .yt_fetcher import YtFetcher, server_request_pending

log = logging.getLogger(__name__)

_HTTP_PREFIXES = ("http://", "https://")
#: Аудио-расширения, которые считаем «незабранными» на сервере.
_SERVER_AUDIO_EXTS = (".ogg", ".opus")
_STATE_NAME = "autoplay_state.json"


# --- состояние (data/autoplay_state.json) ---------------------------------

def state_path(data_dir: Any) -> Path:
    """Путь к файлу состояния автопродления."""
    return Path(data_dir) / _STATE_NAME


def _read_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(path: Path, data: Dict[str, Any]) -> None:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("autoplay: не удалось сохранить состояние", exc_info=True)


def set_user_paused(data_dir: Any, paused: bool) -> None:
    """Запомнить ручной стоп/паузу — автовозбуждение не должно с ним спорить."""
    path = state_path(data_dir)
    data = _read_state(path)
    data["user_paused"] = bool(paused)
    _write_state(path, data)


def is_user_paused(data_dir: Any) -> bool:
    """``True``, если пользователь сам поставил на паузу/стоп (ждём «play»)."""
    return bool(_read_state(state_path(data_dir)).get("user_paused"))


def _tag(song: Dict[str, Any], *keys: str) -> str:
    """Первое непустое значение тега (регистр ключей у MPD различается)."""
    for key in keys:
        value = song.get(key)
        if value:
            return str(value)
    return ""


class Autoplay:
    """Дозаказывает «похожее» и не даёт эфиру замолчать."""

    def __init__(
        self,
        cfg: Config,
        wave: Any,
        controller: Any,
        *,
        fetcher_factory: Optional[Callable[[], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._wave = wave
        self._controller = controller
        self._fetcher_factory = fetcher_factory or (
            lambda: YtFetcher(cfg.youtubot, cfg.net)
        )
        self._clock = clock
        self._path = state_path(cfg.paths.data_dir)

        self._last_request_at = 0.0
        self._pending_until = 0.0
        self._seeds: Dict[str, float] = {}
        self._seed: Optional[str] = None
        self._fallback_active = False
        self._last_channel_mtime: Optional[float] = None
        self._last_progress_at = 0.0
        #: Когда впервые заметили незабранные серверные файлы (для форс-запроса).
        self._last_untaken_at: Optional[float] = None
        #: ``sig`` волны на момент последнего отправленного запроса (``None`` —
        #: запроса ещё не было). Смена sig = сервер ответил, окно снимаем.
        self._request_sig: Optional[str] = None
        self._load_state()

    # --- одна проверка ----------------------------------------------------

    def tick(self, fetcher: Any = None) -> None:
        """Один такт автопродления (resume → fallback → новый запрос).

        ``fetcher`` — уже открытая сессия такта (её даёт ``WaveSyncWorker``).
        Тогда второй SSH не открывается и чужая сессия не закрывается: замер
        26.10.2026 показал две сессии на каждый такт в ожидании волны.
        """
        if not self._cfg.autoplay.enabled:
            return
        self._maybe_resume()
        self._maybe_fallback()
        self._maybe_request(fetcher=fetcher)

    # --- не оставляем тишину при непустой очереди -------------------------

    def _maybe_resume(self) -> None:
        """Плеер стоит — вернуть звук, не меняя выбранный пользователем источник.

        Не срабатывает, если пользователь сам нажал «стоп»/«пауза»
        (``user_paused``), иначе автоматика спорила бы с человеком. Для радио
        переподключаем ту же станцию (поток мог умереть из-за сети), для
        плейлиста — возобновляем непустую очередь.
        """
        sync = getattr(self._controller, "sync_source", None)
        if callable(sync):
            try:
                sync()
            except Exception as exc:  # noqa: BLE001 - фейки/MPD могут не уметь
                log.debug("autoplay: синхронизация источника: %s", exc)
        if is_user_paused(self._cfg.paths.data_dir):
            return
        try:
            if self._controller.mpd.status().get("state") != "stop":
                return
            # Локальный импорт: control сам импортирует autoplay (нет цикла на старте).
            from .control import SOURCE_RADIO

            if getattr(self._controller, "source", None) == SOURCE_RADIO:
                station_id = getattr(self._controller, "station_id", None)
                if station_id is None:
                    self._controller.play_station()
                else:
                    self._controller.play_station(station_id)
                log.info("autoplay: радио стояло — переподключаю станцию")
                return
            if not self._controller.queue_files():
                return
            self._controller.play_playlist()
            log.info("autoplay: плеер стоял, а очередь не пуста — возобновляю")
        except Exception as exc:  # noqa: BLE001 - MPD/плейлист могут отказать
            log.debug("autoplay: возобновление: %s", exc)

    # --- не даём эфиру замолчать -----------------------------------------

    def _maybe_fallback(self) -> None:
        """Очередь пуста — играть станцию, чтобы не было тишины.

        Когда локальные треки снова появились, возвращаемся к «Моему плейлисту».
        """
        cfg = self._cfg
        if not cfg.autoplay.fallback_enabled:
            return
        try:
            local = self._controller.queue_files()
            file = str((self._controller.mpd.current() or {}).get("file") or "")
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("autoplay: fallback: %s", exc)
            return

        if local:
            if self._fallback_active and file.startswith(_HTTP_PREFIXES):
                try:
                    self._controller.play_playlist()
                except Exception as exc:  # noqa: BLE001
                    log.debug("autoplay: возврат к списку: %s", exc)
                    return
                self._fallback_active = False
                self._save_state()
                log.info("autoplay: локальные треки появились — возвращаюсь к списку")
            return

        if self._fallback_active:
            return
        if file:
            return  # что-то играет (выбор пользователя и т.п.)
        self._play_fallback()

    def _play_fallback(self) -> None:
        """Включает ``autoplay.fallback_station`` из каталога станций."""
        station = station_catalog.by_id(self._cfg.autoplay.fallback_station)
        if station is None:
            log.warning(
                "autoplay: fallback-станция %r не найдена",
                self._cfg.autoplay.fallback_station,
            )
            return
        try:
            self._controller.play_station(station.id)
        except Exception as exc:  # noqa: BLE001
            log.debug("autoplay: не удалось включить станцию: %s", exc)
            return
        self._fallback_active = True
        self._save_state()
        log.info("autoplay: список пуст — включаю станцию %s", station.name)

    # --- запрос продолжения ----------------------------------------------

    def _stale_request(self, fetcher, now: float) -> bool:
        """``True`` — непустой ``request.txt`` висит, а сервер давно молчит.

        Молчание меряем по свежести ЛЮБОГО файла канала: если ``newest`` не
        меняется ``request_stale_seconds`` — запрос протух, его можно
        перезаписать новым сидом.
        """
        probe = getattr(fetcher, "channel_newest_mtime", None)
        if not callable(probe):
            return False  # нечем измерить прогресс — запрос не трогаем
        try:
            raw = probe()
        except Exception:  # noqa: BLE001 - сервер внешний
            return False
        if raw is None:
            return False
        try:
            newest = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        if newest != self._last_channel_mtime:
            self._last_channel_mtime = newest
            self._last_progress_at = now
            return False
        limit = float(getattr(self._cfg.autoplay, "request_stale_seconds", 1800.0))
        return now - self._last_progress_at >= limit

    def _maybe_request(self, fetcher: Any = None) -> None:
        """Отправляет ``request.txt`` с сидом, когда волна/сервер исчерпаны."""
        cfg = self._cfg
        now = self._clock()

        # Хвост считаем ДО проверок окна ожидания и кулдауна. Если волна принесла
        # играбельные пункты (``playable`` непусто) — значит она ПРИШЛА, снимаем
        # окно ``_pending_until`` сразу, иначе следующий заказ запаздывает на
        # ``pending_seconds``. Если сервер молчит и хвост не наполняется — окно
        # остаётся (повтор не раньше ``pending_seconds``, не по таймеру).
        try:
            local_names = local_audio_names(cfg.paths.music_dir)
        except Exception as exc:  # noqa: BLE001 - каталог может отсутствовать
            log.debug("autoplay: не удалось прочитать библиотеку: %s", exc)
            local_names = []
        playable = playable_tail(self._wave, self._wave.available(), local_names)
        remaining = self._wave.remaining()
        cur_sig = self._wave.read()[0]
        if playable:
            # Волна пришла и принесла играбельные пункты — окно больше не нужно.
            self._pending_until = 0.0
        if self._request_sig is not None and cur_sig != self._request_sig:
            # Сервер ответил: манифест сменился (``sig`` другой), даже если топ-ап
            # уже разобрал хвост в очередь (``playable`` пуст) — окно снимаем.
            self._pending_until = 0.0

        if now < self._pending_until:
            return
        if now - self._last_request_at < cfg.autoplay.cooldown_seconds:
            return

        seed = self._tail_seed() or self._pick_seed()
        if seed is None or not self._seed_allowed(seed, now):
            return

        # Легаси-правило: заказываем ТОЛЬКО когда хвост исчерпан — от курсора не
        # осталось ни одного пункта манифеста (в т.ч. нерезолвимых «обещаний»).
        # Пока в хвосте хоть что-то есть — не сжигаем его новым заказом (буфер
        # может опустеть и заиграет fallback — это ожидаемо).
        if remaining:
            log.debug(
                "autoplay: хвост ещё не исчерпан (%s пунктов) — жду", len(remaining)
            )
            return

        own_fetcher = fetcher is None
        try:
            if own_fetcher:
                fetcher = self._fetcher_factory()
            files = fetcher.list_remote_media() or []
            untaken = sum(
                1 for n in files if Path(n).suffix.lower() in _SERVER_AUDIO_EXTS
            )
            # сервер при новой пачке СТИРАЕТ обменную папку — обычно ждём, пока
            # разберут незабранный остаток. Но если он недоставляемый и висит
            # дольше ``request_stale_seconds`` — заказываем всё равно, иначе один
            # файл блокирует продление навсегда.
            if untaken > 0:
                if self._last_untaken_at is None:
                    self._last_untaken_at = now
                if now - self._last_untaken_at < cfg.autoplay.request_stale_seconds:
                    log.debug(
                        "autoplay: на сервере ещё %s незабранных — жду фетчер", untaken
                    )
                    return
                log.warning(
                    "autoplay: незабранные висят > %.0f c — заказываю всё равно",
                    cfg.autoplay.request_stale_seconds,
                )
            else:
                self._last_untaken_at = None
            if server_request_pending(fetcher, cfg.youtubot.request_filename):
                if not self._stale_request(fetcher, now):
                    log.debug("autoplay: request.txt уже висит — не мешаю")
                    return
                log.warning("autoplay: request.txt протух — повторяю запрос")
            # Режим A: вместе с запросом обновляем снимок диска (known.txt).
            fetcher.write_known(known_snapshot_lines(cfg))
            fetcher.write_request(seed)
        except Exception as exc:  # noqa: BLE001 - сервер внешний
            log.debug("autoplay: запрос пропущен: %s", exc)
            return
        finally:
            if own_fetcher and fetcher is not None:
                try:
                    fetcher.close()
                except Exception:  # noqa: BLE001
                    log.debug("autoplay: не удалось закрыть фетчер", exc_info=True)

        self._last_request_at = now
        self._pending_until = now + cfg.autoplay.pending_seconds
        self._request_sig = cur_sig
        self._seeds[seed] = now
        self._save_state()
        self._wave.set_pending(True, ttl=cfg.autoplay.pending_seconds)
        log.info("autoplay: отправлен запрос-сид %r", seed)

    def _pick_seed(self) -> Optional[str]:
        """Сид для запроса: текущий локальный трек или запомненный ранее."""
        remembered = self._seed
        try:
            status = self._controller.mpd.status()
            song = self._controller.mpd.current() or {}
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("autoplay: MPD недоступен: %s", exc)
            return None

        file = str(song.get("file") or "")
        state = status.get("state")
        if file.startswith(_HTTP_PREFIXES):
            # играет поток: не мешаем пользователю, если это не наш фолбэк
            return remembered if self._fallback_active else None
        if file:
            seed = self._seed_from(song, file)
            if seed and seed != self._seed:
                self._seed = seed
                self._save_state()
            if state not in ("play", "pause"):
                return remembered  # на паузе/стопе учиться нечему
            return seed
        return remembered

    @staticmethod
    def _seed_from(song: Dict[str, Any], file: str) -> Optional[str]:
        """Строит сид «Исполнитель Название» из тегов текущего трека."""
        title = _tag(song, "Title", "Name") or Path(file).name
        for ext in (".ogg", ".opus", ".mp3", ".flac", ".m4a", ".aac", ".wav"):
            if title.lower().endswith(ext):
                title = title[: -len(ext)]
                break
        artist = _tag(song, "Artist")
        seed = f"{artist} {title}".strip()
        return seed or None

    def _tail_seed(self) -> Optional[str]:
        """Сид новой волны — ПОСЛЕДНИЙ пункт текущего плейлиста (манифеста).

        Так продолжение строится от конца плейлиста, как и задумано: доиграли
        до последнего трека — новый подбор вокруг него. Раньше сидом был трек,
        случайно игравший в момент, когда хвост опустел (за 1-2 трека до конца).
        """
        try:
            _sig, titles, _cursor, _stall = self._wave.read()
        except Exception as exc:  # noqa: BLE001 - состояние может быть заглушкой
            log.debug("autoplay: не удалось прочитать хвост для сида: %s", exc)
            return None
        for title in reversed(list(titles)):
            text = str(title or "").strip()
            if text:
                return text
        return None

    def _seed_allowed(self, seed: str, now: float) -> bool:
        last = self._seeds.get(seed)
        if last is None or now - last >= self._cfg.autoplay.seed_cooldown_seconds:
            return True
        log.debug("autoplay: сид %r недавно уже заказывали — пропускаю", seed)
        return False

    # --- состояние --------------------------------------------------------

    def note_manual_source(self) -> None:
        """Пользователь сам сменил источник — снимаем флаг fallback.

        Иначе, когда в плейлисте появятся локальные треки, ``_maybe_fallback``
        вернул бы воспроизведение к списку вопреки ручному выбору радио.
        """
        self._fallback_active = False
        self._save_state()

    def _load_state(self) -> None:
        data = _read_state(self._path)
        self._seed = data.get("seed") or None
        self._fallback_active = bool(data.get("fallback_active"))
        seeds = data.get("seeds") or {}
        if isinstance(seeds, dict):
            self._seeds = {}
            for key, value in seeds.items():
                try:
                    self._seeds[str(key)] = float(value)
                except (TypeError, ValueError):
                    continue

    def _save_state(self) -> None:
        # Сохраняем поверх: чужие поля (напр. user_paused) не затираем.
        data = _read_state(self._path)
        data.update(
            {
                "seed": self._seed,
                "fallback_active": self._fallback_active,
                "seeds": self._seeds,
            }
        )
        _write_state(self._path, data)
