# Архитектура aiy_home_radio

Домашнее интернет-радио на Raspberry Pi с AIY voiceHAT: одна кнопка/веб-интерфейс,
два источника звука (радиостанция из каталога и «Мой плейлист» — живая очередь
локальных файлов) и озвучка (TTS-объявления, погода, праздники, расписание).

Проект живёт в `/home/pi/radio`, код — в `src/radio`, данные — в `data/`,
локальная музыка «Моего плейлиста» — в `library/`.

---

## 1. Обзор

```
                  ┌──────────────────────────────────────────────┐
   браузер  ──── ▶│  radio-web (Flask, threaded HTTP)             │
                  │  ├─ RadioController (MPD/TTS/плейлист)        │
                  │  └─ WaveSyncWorker (4 фоновых цикла)          │
                  └───────────────┬──────────────────────────────┘
                                  │ MPD protocol (localhost:6600)
                                  ▼
                  ┌──────────────────────────────────────────────┐
                  │  MPD  ──pulse──▶  PulseAudio ──▶ DAC voiceHAT │
                  └──────────────────────────────────────────────┘
                                  ▲
                      TTS/объявления (ffmpeg | pacat, ducking)
```

Ключевая идея: **медленные сетевые операции никогда не выполняются в потоке
HTTP-запроса**. Их делают долгоживущие фоновые циклы `WaveSyncWorker` (все
зарегистрированы в едином `Workers`), а Flask лишь отдаёт команды и статус.

---

## 2. systemd-юниты

Проект запускается набором сервисов. Часть — пользовательские (`systemctl --user`,
работают от пользователя `pi`), часть — системные.

### Пользовательские (user)

| Юнит | Тип | Назначение |
|------|-----|------------|
| `radio-mpd.service` | simple | MPD как user-сервис (`mpd --no-daemon deploy/mpd.conf`), отдаёт звук в PulseAudio. `After=sound.target radio-audio-init.service`, `Wants=radio-audio-init.service`, `LimitRTPRIO=95`, `Restart=on-failure`. |
| `radio-web.service` | simple | Flask-веб-интерфейс и API (`python -m radio.webapp`) + фоновый `WaveSyncWorker`. `After=network-online.target radio-mpd.service radio-init.service`; `Restart=on-failure`. |
| `radio-audio-init.service` | oneshot | Аудио-инициализация (`python -m radio.init --stage audio`): карта voiceHAT ПО ИМЕНИ (не `card0`), реальный sink (не `auto_null`), усилитель GPIO16. `After=sound.target pulseaudio.service`, **`Before=radio-mpd.service`**, `RemainAfterExit=yes`. |
| `radio-init.service` | oneshot | Полная инициализация (`python -m radio.init`): MPD, политика громкости, проверка звуковой цепочки (тест-сигнал), приветствие (джингл → речь → джингл). `After=radio-mpd.service radio-audio-init.service network-online.target pulseaudio.service`, **`Before=radio-web.service`**, `TimeoutStartSec=180`, `RemainAfterExit=yes`. |
| `radio-gpio.service` | simple | Кнопка и LED на GPIO (`python -m radio.gpio_io`): жесты (1/2/3/4 клика — next, play/pause, громкость ±5; удержание 2/20/30 с — источник, предупреждение, выключение) и индикация состояния. `After=radio-mpd.service radio-init.service`, `Wants=radio-mpd.service`, `Restart=on-failure`, `RestartSec=5`. При `gpio.enabled=false` не трогает GPIO. |

### Системные (system)

| Юнит | Тип | Назначение |
|------|-----|------------|
| `radio-inetmonitor.service` | simple | Супервизор Wi-Fi: AP-режим или клиент в зависимости от наличия uplink (`tools/network/inetmonitor.py`); `Restart=always`, `RestartSec=10`. |
| `wifi-powersave-off.service` | oneshot | Отключает энергосбережение Wi-Fi (power save off), чтобы поток не засыпал и эфир не заикался. Host-level юнит, вне git-дерева проекта. |

Порядок загрузки согласован через `After=`/`Wants=`: аудио-инициализация
(`radio-audio-init`) собирает карту/sink и включает усилитель РАНЬШЕ, чем стартует
MPD; затем `radio-init` доводит MPD, громкость, проверку цепочки и приветствие, и
только после этого поднимается веб-интерфейс (`radio-web`).

### Инициализация при загрузке (`radio.init`)

Одна упорядоченная проверяемая последовательность заменила прежний набор скриптов
(`tools/audio/ensure_sink.sh`, `boot_setup.sh`, `python -m radio.boot`). Фазы
(`radio.init`, файл `src/radio/init.py`):

| Фаза | stage | Что делает |
|------|-------|------------|
| P0 preflight | audio+all | env `XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS`, логирование, `boot_id`, uptime, `vcgencmd get_throttled` (с таймаутом), `/proc/asound/cards`. |
| P1 card | audio+all | ждём ALSA-карту voiceHAT **по имени** (`sndrpigooglevoi`/`googlevoicehat`); при отсутствии — `sudo modprobe` трёх модулей (CPU-DAI → кодек → машина) и повторное ожидание. |
| P2 PA+sink | audio+all | `pactl info`; настроенный voiceHAT-sink присутствует; при только `auto_null` — рестарт PulseAudio (≤2); `pactl set-default-sink`. |
| P3 amp | audio+all | `ensure_amp`: включаем усилитель GPIO16, при неэффективности — форсируем PCM STOP→START. |
| P4 MPD | all | ждём MPD; если играет — пауза; `boot.silent` → флаг `user_paused` (тот же механизм, что в autoplay). |
| P5 volume | all | sink = `audio.sink_volume` (по умолчанию 100) + unmute; sink-input MPD = 100 %; программная громкость MPD = `audio.boot_volume`, ТОЛЬКО если задана. В лог — цепочка `mpd=…% sink=…% stream=…%`. |
| P6 verify | all | `chain_ready()` (карта/sink/default/unmute/volume/плеер/усилитель) и, при `boot.probe`, короткий тест-сигнал: sink-input RUNNING + рост `hw_ptr`. |
| P7 greeting | all | `probe → jingle1 → речь → jingle2`; идемпотентно в пределах `boot_id`. |

**Политика громкости (устранение двойного затухания).** Пресеты не «приглушают»
звук: voiceHAT-sink ставится на `audio.sink_volume` (100 %), а громкость MPD
остаётся сохранённой (`audio.boot_volume` по умолчанию `null` — не трогаем; было
50 % и снизу ещё 50 % sink = вдвое тише). Громкость приветствия задаётся явно:
`boot.volume`, иначе `min(100, громкость MPD + audio.announce_headroom)`.

**Владение громкостью.** У каждой ручки ровно один писатель: MPD — ручка
пользователя (кнопка, веб); sink — константа при загрузке; громкость потока
MPD — только ducking (пол `audio.duck_level: 10`) плюс ремонт
`repair_music_volume` (0→100) после воспроизведения/объявления. Полная таблица,
правила и диагностика (`GET /api/audio`) — `docs/AUDIO.md`; инвариант закреплён
`tests/test_volume_ownership.py`.

**Тишина после загрузки.** При `boot.silent: true` `radio.init` ставит флаг
`user_paused` (persist в `data/autoplay_state.json`) — эфир молчит, пока
пользователь не нажмёт «play» (ручное действие снимает флаг). Это replaced прежний
`boot_setup.sh`, который просто выставлял 50 %.

**Проверка и отчёт.** P6 проверяет, что звук РЕАЛЬНО идёт: (a) корроборация —
`sink-input` плеера в состоянии `RUNNING`; (b) авторитетно — `hw_ptr` из
`/proc/asound/card<idx>/pcm0p/sub0/status` растёт между двумя отсчётами (~300 мс).
Повтор — только на ЯВНОМ провале (rc≠0, нет плеера, sink-input так и не создан,
`hw_ptr` замер); неоднозначность трактуем как успех, чтобы не озвучивать дважды.
Результат фаз — машинный отчёт `data/logs/init_report.json` (его читает
`GET /api/boot`); лог — `data/logs/init.log`.

Все фазы best-effort: любая ошибка логируется и не роняет процесс (`main` всегда
возвращает 0). Все операции инъектируемы (раннер команд, MPD/TTS, часы), поэтому
фазы покрыты юнит-тестами без реальных subprocess/PA/GPIO.

---

## 3. Звуковая цепочка

```
MPD (audio_output type=pulse)
      │  PCM поток (микс «Моего плейлиста» / радиостанций)
      ▼
PulseAudio  ── sink по умолчанию = ALSA-карта voiceHAT
      │
      ▼
voiceHAT DAC:  48000 Hz, S32_LE
      │
      ▼
Усилитель voiceHAT,   включение пином GPIO16 (SDMODE)
      │
      ▼
Динамик
```

Особенности:

- **Программная громкость MPD.** На voiceHAT нет аппаратного микшера, поэтому в
  `deploy/mpd.conf` задано `mixer_type "software"`.
- **Большой буфер MPD.** `audio_buffer_size "16384"` (KiB) — на слабом Pi под
  нагрузкой дефолтный буфер пустел и эфир заикался.
- **Усилитель GPIO16.** Драйвер `googlevoicehat-codec` включает усилитель только
  на ALSA PCM trigger `START`/`RESUME`/`PAUSE_RELEASE`. PulseAudio держит PCM
  открытым, поэтому после остановок усилитель может остаться выключенным —
  модуль `radio.amp` best-effort выставляет пин (`raspi-gpio set 16 op dh`) и, если
  не помогло, форсирует свежий PCM STOP→START.

### Объявления: один PCM-поток + ducking

Озвучка и образцы (TTS, джинглы, бипы, расписание) **не идут через MPD**. Их
играет отдельный движок: `ffmpeg` декодирует файл (громкость, ресемплинг в
48 кГц s16le) и пишет в общий `pacat`, открытый на sink с фиксированной
латентностью `audio.sample_latency_ms`.

- **Один поток на объявление.** Текст режется на фразы, каждая синтезируется
  (gTTS, кеш по sha256) и пишется в **уже открытый** `pacat`; пауза между
  фразами — нули в том же потоке, а не перезапуск процесса. Перезапуск менял
  `max_latency` sink'а, а это пересборка единственного аппаратного буфера
  (провал 0.4–0.5 с), поэтому запрещён. Следующая фраза синтезируется, пока
  звучит текущая (`run_sequence`, три нити, окно 3).
- **Латентность фиксирована** (200 мс, `default-fragments = 8` в
  `daemon.conf`): все клиенты просят не меньше `L`, значит
  `min(max_latency) = L` и reconfig'а не происходит.
- **Сериализация — в двух уровнях, и это важно различать.** Внутри процесса
  `AudioSession` держит `threading.Lock` на объявление. Между процессами
  (`radio-web` и `radio-gpio` — два разных интерпретатора со своими
  контроллерами) работает файловый advisory-замок `radio.audio.lock`
  (`/run/radio/audio.lock`, фолбэк `data/audio.lock`): его берут
  `RadioController.speak`, `play_sample`, `play_phrase` и `beep`. Занят —
  объявление пропускается с INFO, писк — с DEBUG; ожидание ограничено
  (`audio.lock_timeout`, для реакции на кнопку — не больше 2 с). Замок
  не реентерабелен: владелец объявления один, вызывающий его не перебирает.
  Не покрыто намеренно: приветствие в `radio-init` — оно играет до старта
  `radio-web`/`radio-gpio`.
- **Дедлайны.** Запись, закрытие `pacat` и чтение ffmpeg ограничены по времени;
  зависший процесс убивается. Инвариант: объявление не может висеть вечно и
  держать музыку приглушённой.
- **Ducking.** Живой поток (радио) на паузу НЕ ставим — ICY-сервер рвёт
  соединение. Вместо этого приглушается **sink-ВХОД** MPD
  (`pactl set-sink-input-volume <application.name=mpd> <duck_level>%`) и
  восстанавливается после объявления. Глобальный sink не трогаем: громкостью
  трека владеет MPD. Если во время объявления громкость изменил кто-то ещё,
  восстановление не затирает его значение (INFO, а не set).
- **Локальный плейлист** ставится на паузу (`MusicPauser`), затем возобновляется;
  ducking и пауза держатся один раз на всё объявление, снимаются в `finally`.
- **Отказ фразы** прерывает объявление (остаток не читается) и играет сигнал
  `audio.error_sound`; синтез повторяется (5 попыток, сетевые — 5 с длинными
  паузами), таймаут попытки `audio.speech_timeout`.
- **Громкость объявления** = текущая громкость MPD + `audio.announce_headroom`
  (по умолчанию +10), а не 100 % — чуть громче музыки, но не режет слух.

---

## 4. Два движка внутри `radio-web`

Один процесс `radio-web` содержит **два независимых потока**:

1. **Фласк уникастный HTTP-сервер** (`app.run(..., threaded=True)`) — браузер:
   статус `/api/now`, управление воспроизведением, заказы, погода/праздники.
   Обработчики быстрые: любые медленные операции делегируются воркеру.

2. **`WaveSyncWorker`** — четыре независимых долгоживущих цикла (`os.nice(19)`,
   все потоки заводятся через `Workers.spawn`, стоппер — `Workers.register`).
   Разделение сделано, чтобы медленная работа не задерживала чувствительные ко
   времени:

   | Поток | Период | Работа |
   |-------|--------|--------|
   | `wave-schedule` | `autoplay.schedule_interval` ≈ 10 с | `poll_track_change()` (история/удаления) + `scheduler dispatch` (погода/праздник/образец) |
   | `wave-sync` | `autoplay.poll_interval` ≈ 30 с + `kick` | `top_up_tick()` (живая очередь MPD) → `flush_pending_orders` → `autoplay.tick()` |
   | `wave-amp` | `autoplay.amp_interval` ≈ 30 с | `_ensure_amp()` — страховка усилителя voiceHAT (дополнительно разрежается `AmpBackoff`) |
   | `wave-maintenance` | `autoplay.consume_interval` ≈ 30 с | `_reassert_consume()` — страховка consume/обслуживание очереди |

   Расписание и пометка смены трека больше не ждут SFTP-добор и autoplay:
   зависший SFTP-такт живёт в `wave-sync` и не сдвигает окно догона. `consume`
   не зависит от сети. Ошибка любой работы логируется и не завершает её цикл и
   не валит остальные.

Гарантии воркера: ровно один сетевой такт одновременно (замок + флаг `running`),
`kick()` не блокирует вызывающий поток и будит только `wave-sync`, любой сбой
сетевого такта логируется и попадает в снимок (`error`), но не роняется наружу.
`kick()` используется веб-слоем, чтобы не ждать следующего периода (после
заказа, `sftp`-докачки и т.п.). При остановке `stop()`/`Workers.stop_all`
завершаются все четыре цикла.

Весь обмен с MPD из управляющих запросов идёт под замком (`mpd.locked()`), чтобы
фоновый такт не вклинился в атомарные операции (например, `next` + удаление
покинутого трека).

---

## 5. Таблица модулей

| Модуль | Ответственность |
|--------|-----------------|
| `config` | Загрузка `config.yaml`/env в датаклассы (`Config`, `PathsConfig`, `AudioConfig`, `NetConfig`, …). `ensure_dirs()`, разрешение относительных путей, значения по умолчанию. |
| `mpdctl` | Низкоуровневый клиент MPD поверх python-mpd2: очередь, статус, громкость, `pause`/`play`/`next`, `consume`, `update`/`wait_update`, замок `locked()` и ошибка `MPDBusyError`. |
| `control` | `RadioController` — единственный публичный фасад управления: станции/плейлист, источник, очередь для топ-апа, громкость MPD, `status`, `poweroff`. Внутри держит `Announcer` и `TrackLog` и делегирует им речь/писк и историю; публичные методы (`speak`, `play_sample`, `note_current`, `poll_track_change`, `is_announcing`, …) остаются на фасаде. |
| `announcer` | `Announcer` — речь и писк: синтез TTS поверх эфира, ducking/пауза MPD (только локальный плейлист), межпроцессный замок объявлений (`audio.lock`) и писк нажатия; `is_announcing()` для LED `radio-gpio`. Зависимости (config, TTS, MPD, `AudioSession`) передаются явно. |
| `tracklog` | `TrackLog` — история прослушиваний (`play_history.json`) и транзитные удаления файлов: `note_current`, `flush_pending_deletes`; последний локальный файл держится, пока в очереди нет замены. Обслуживается серверным тактом, а не GET-запросами. |
| `webapp` | Flask-приложение: страница, REST API, сборка `RadioController`, `WaveState`, `Autoplay`, `WaveSyncWorker`; запуск фонового потока. |
| `order` | «Волна»: разбор манифеста `playlist.txt`, сопоставление названий, `top_up_tick` (порт `replenish`), `submit_order`, `wave_payload`. |
| `autoplay` | Автопродление: не оставить тишину (resume/fallback), отправить `request.txt` с сидом, когда волна/сервер исчерпаны. Состояние в `data/autoplay_state.json`. |
| `wave` | `WaveState` — курсор волны и флаг «грузится волна» в `data/wave_state.json` (атомарная запись под замком). |
| `yt_fetcher` | SFTP-клиент сервера youtubot: `list_remote_media`, `download`/`delete_remote`, `read_playlist_raw`, `request`/`write_request`, `write_known`; retry/timeout через `netutil`. |
| `wave_worker` | `WaveSyncWorker` — четыре фоновых цикла (`wave-schedule`, `wave-sync`, `wave-amp`, `wave-maintenance`) через `Workers`; расписание/история, сетевой добор, страховка усилителя и consume разведены по своим периодам; ленивая загрузка расписания; `kick`/`snapshot`/`wait_idle`. |
| `tts` | Синтез gTTS с кешем по sha256 и robust-плеер (``ffmpeg`` → PulseAudio по умолчанию; цепочка `volume → aresample=48000 → areverse/afade → apad=pad_len`) + PulseAudio-ducking sink-входа MPD. |
| `weather` | Погода через wttr.in и rule-based фраза о погоде/одежде (`get_weather_text`). |
| `geo` | Геоданные в процессе радио (внешнего `geoaddr` нет): `detect_public_ip`, `query_providers` (ipwho.is / ip-api.com / ipinfo.io), `build_clusters` + `accuracy_stats`, `refresh_geo` (пишет `geo.json`), `resolve_coordinates` (geo.json → `weather.latitude/longitude`), `city_for_greeting` (смена IP → обновление до приветствия), `GeoRefresher` (фон в `radio-web`). CLI: `python -m radio.geo`. |
| `holidays` | Праздники/дни рождения/Пасха: разбор файлов и `get_holiday_text` («Сегодня/Завтра …»). |
| `scheduler` | Расписание: `parse_schedule` (`schedule.txt`), `resolve_sound` (образец в `sounds_dir`), `Scheduler.poll` (совпадение `HH:MM`, дедуп раз в сутки, кулдаун). |
| `amp` | Best-effort управление усилителем voiceHAT: поиск ALSA-карты voiceHAT ПО ИМЕНИ (`card_index_by_name`), чтение/установка GPIO16, форсирование PCM STOP→START, `ensure_amp`. |
| `init` | Оркестратор инициализации при загрузке (`python -m radio.init`): фазы P0..P7 (карта/sink/усилитель → MPD → громкость → проверка цепочки → приветствие), отчёт `init_report.json`, всё best-effort/инъектируемо. |
| `logsetup` | Единая настройка логирования: `RotatingFileHandler` в `<log_dir>/<name>.log` + stderr, идемпотентно. |
| `boot` | Тонкая совместимость: `python -m radio.boot` → `radio.init.main` (логика в `init`). |
| `stations` | Каталог радиостанций: загрузка из `stations.txt`/встроенного списка, поиск `by_id`/`by_url`, сосед `neighbour`, жанры. |
| `playlist` | Локальная музыка «Моего плейлиста»: список/добавление/удаление, `exists`, `add_bytes` (загрузка файла), ошибка `PlaylistError`. |
| `gpio_io` | Кнопка на GPIO: `GestureController` (опрос пина `_watch_pin`, 1/2/3/4 клика → next, play/pause, громкость ±5; удержание 2/20/30 с → источник, предупреждение, выключение), общий `LED` для обратной связи, `make_state_provider` (состояние → имя для LED) и точка входа сервиса `run()` (`python -m radio.gpio_io`). |
| `led` | Индикация: `PATTERNS`/`pattern_for` (состояние → шаблон) и `LedIndicator` — фоновый поток, переутверждающий состояние каждый тик. |

Дополнительно: `library` (история/`known.json`), `wave_store`, `netutil` —
вспомогательные.

---

## 6. Раскладка данных

```
data/
  schedule/
    schedule.txt        # расписание объявлений: пары «HH:MM» / действие
    holidays.txt        # праздники (DD:MM … / M:W:D …)
    birthdays.txt       # дни рождения (Имя<TAB>DD.MM.YYYY)
  sounds/               # образцы объявлений/джинглов (08.mp3, xvatit.mp3, …)
  voice_cache/          # кеш TTS-сэмплов: <sha256(текст)>.mp3
  logs/
    init.log            # лог инициализации при загрузке (radio.init, ротация)
    init_report.json    # машинный отчёт фаз инициализации (читает /api/boot)
    webapp.log          # лог веб-интерфейса (ротация)
  wave_state.json       # курсор волны + флаг «грузится волна»
  autoplay_state.json   # сид, cooldown, fallback_active, user_paused
  known.json            # персистентный дедуп: все виденные названия
library/                # локальная музыка «Моего плейлиста» (транзитный буфер)
```

- `data/sounds/` и `data/schedule/` — hand-editable: правки применяются без
  перезапуска (расписание перечитывается при смене mtime/size).
- `library/` — источник `music_dir` MPD; файлы транзитны (удаляются после
  проигрывания при наличии замены).
- `known.json` выкладывается на сервер как `known.txt`, чтобы уже проигранное не
  скачивалось заново.

---

## 7. Поток данных «Мой плейлист»

```
браузер ── POST /api/order {query}
   │
   ├─ 1. локальные совпадения из library/ тотчас ставятся в очередь MPD
   ├─ 2. submit_order → request.txt на SFTP-сервере (новая волна), флаг pending
   └─ 3. kick() фонового воркера (не ждать период)
                                   │
                                   ▼
        WaveSyncWorker: top_up_tick по манифесту playlist.txt
            • держит очередь MPD в размере 3 треков (list_target)
            • скачивает нужный трек SFTP → library/ → mpd.update → add
            • уже скачанный («известный») подставляет локально
                                   │
                                   ▼
        MPD играет локальный трек (consume) ──▶ PulseAudio ──▶ voiceHAT
                                   │
                                   ▼
        сменившийся трек: poll_track_change → TrackLog.note_current → mark_played
            • удаляем покинутый файл, НО только если в очереди есть замена
            • последний локальный держим (буфер не должен опустеть)
            • отложенные удаления (pending_delete) сбрасываются по появлении замены
```

- **3-трековый буфер.** `autoplay.list_target` (по умолчанию 3) — очередь MPD
  держится заполненной; `consume` убирает проигранное автоматически.
- **Дедуп.** Скачанные названия попадают в `known.json` → `known.txt`; сервер не
  отдаёт повторно. Локальный файл после проигрывания можно удалить — дедуп
  сохраняется.
- **Fallback.** Если локальных треков нет (волна ещё едет), `autoplay` включает
  `autoplay.fallback_station`, чтобы не было тишины, и возвращается к «Моему
  плейлисту», когда треки появились.
- **`user_paused`.** Ручной стоп/пауза отключает автоматическое возбуждение до
  ручного «play».

---

## 8. Где и почему работает планировщик объявлений

Планировщик расписания (`radio.scheduler`) **выполняется в отдельном цикле
`wave-schedule` внутри `WaveSyncWorker`** — в фоновом потоке `radio-web`, вместе
с обслуживанием истории треков. **Он НЕ живёт в Flask-обработчиках и не зависит
от сетевого цикла.**

Почему так:

- **Один владелец фоновых действий.** Все объявления (погода, праздники, образцы)
  проходят через тот же `RadioController`, что и топ-ап/автопродление — под
  контролем замков MPD и межпроцессного замка объявлений.
- **Нет просрочек из-за HTTP.** Flask запускается только по запросу браузера;
  расписание должно срабатывать и когда никто не открыл страницу. Цикл
  `wave-schedule` тикает всегда (период `schedule_interval`), а кулдаун/дедуп
  `Scheduler` не даёт объявлению выстрелить дважды.
- **Медленная сеть не сдвигает окно.** SFTP-добор и autoplay живут в
  `wave-sync`; зависший на `operation_timeout` SFTP не задерживает опрос
  расписания. Страховка усилителя — свой `wave-amp`, consume — свой
  `wave-maintenance`.
- **Дёшево и best-effort.** Планировщик лениво собирается из
  `cfg.paths.schedule_file` и перечитывается при изменении mtime/size (правки
  руками применяются без рестарта). Отсутствующий/пустой файл — no-op. Любая
  ошибка (разбор файла, сеть погоды, воспроизведение) логируется и **не ломает
  цикл**: сначала может отказать одно объявление, остальные и следующие такты
  всё равно выполнятся.
- **Окно догона.** Такт опроса ≈ 10 с (`autoplay.schedule_interval`). Событие
  считается наступившим, если опрос попал в
  `[due, due + autoplay.catch_up_minutes]` (по умолчанию 15 мин), и срабатывает
  один раз в сутки. Опоздание сверх окна не играется, но логируется — один раз
  на дату события. Флаг «сработало» ставится только после успешного
  проигрывания: сбой синтеза в пределах окна повторяется следующим тактом.
