# aiy_home_radio

[![CI](https://github.com/POMAH512/aiy_home_radio/actions/workflows/ci.yml/badge.svg)](https://github.com/POMAH512/aiy_home_radio/actions/workflows/ci.yml)

Софт управления «интернет-радио» на Raspberry Pi 3: веб-интерфейс (Flask,
порт 8083), аудио-движок MPD (`python-mpd2`, вывод через PulseAudio на звуковую
карту voiceHAT), интернет-радиостанции, погода (wttr.in), праздники и дни
рождения (legacy-форматы), локальный «Мой плейлист» и синхронизация музыки с
сервером youtubot по SFTP.

## Возможности

- **Радио** — более 30 интернет-станций (AAC/MP3) из редактируемого каталога
  `data/stations.txt`, переключение, громкость, play/pause.
- **Мой плейлист** — локальная музыка в `library` (каталог-кэш MPD, как в
  rpi-radio), воспроизведение через MPD, загрузка/удаление файлов из веб-интерфейса.
- **Погода** — wttr.in (без ключа) + rule-based подсказка по одежде (без LLM).
- **Праздники** — `holidays.txt` (фиксированные `DD:MM` и плавающие `M:W:D`),
  `birthdays.txt` (ФИО + `DD.MM.YYYY`), православная Пасха.
- **Объявления** — расписание `schedule.txt` (`HH:MM` / действие: имя звука,
  `weather`, `holiday`), TTS через gTTS с кешем по sha256 и ducking через PulseAudio.
  Все три файла лежат в отдельном каталоге `data/schedule/` (см. раздел ниже).
- **Кнопка + LED** — жесты на GPIO (gpiozero): next, play/pause, громкость
  кликами 3/4, смена источника удержанием 2 с, выключение удержанием 30 с.
- **youtubot** — обмен по файловому контракту `known.txt` / `request.txt` /
  `playlist.txt` + скачивание `.ogg`/`.opus` по SFTP (paramiko). Каноническая
  спецификация протокола — `youtubot/docs/CONTRACT.md` (единственный источник
  истины; прежний `rpi-legacy/docs/operations/SERVER_CONTRACT.md` устарел —
  описывал старый сервер `pi.py`/`tg.py`/`y.py`).

## Рабочая конфигурация

Состояние, проверенное на устройстве 21.10.2026 (тег `known-good-2026-10-20` как
точка отката): сэмплы идут `ffmpeg → pacat` (0 провалов против 7–16 у libvlc),
латентность зафиксирована на 200 мс (`sample_latency_ms: 200` и
`default-fragments = 8` в `daemon.conf`), объявление пишется одним процессом
`pacat` в один PCM-поток. Замеры, ключевые значения конфига и порядок отката —
`docs/WORKING.md`, устройство системы — `docs/ARCHITECTURE.md`.

## Структура

```
src/radio/             код приложения
  config.py            конфиг.yaml + переопределения RADIO_*
  stations.py          каталог станций (значения по умолчанию + load data/stations.txt)
  mpdctl.py            обёртка над MPD (python-mpd2)
  control.py           высокоуровневое управление (источник, громкость и т.п.)
  weather.py           wttr.in + подсказка по одежде
  holidays.py          разбор holidays.txt / birthdays.txt
  playlist.py          локальный «Мой плейлист»
  yt_fetcher.py        SFTP-обмен с youtubot
  tts.py               gTTS + кеш + ducking
  amp.py               усилитель voiceHAT (поиск карты по имени, GPIO16)
  init.py              инициализация при загрузке (карта/sink/усилитель → MPD → громкость → проверка → приветствие)
  logsetup.py          логирование в data/logs/*.log
  scheduler.py         расписание schedule.txt (+ resolve_sound)
  gpio_io.py           кнопка/LED жесты
  led.py               индикация состояния
  webapp.py            Flask: UI + REST API
  templates/, static/  простой веб-интерфейс
deploy/systemd/        user-сервисы systemd
tests/                 pytest для логических модулей
```

## Установка (на Raspberry Pi)

Raspberry Pi OS (Buster и новее), Python 3.9+, звуковая карта voiceHAT.

```bash
git clone https://github.com/POMAH512/aiy_home_radio.git ~/radio
cd ~/radio
sh deploy/install.sh
```

Скрипт ставит системные пакеты (mpd, ffmpeg, pulseaudio, alsa-utils, venv),
создаёт `.venv`, копирует и включает user-юниты из `deploy/systemd/`, создаёт
`config.yaml` из `config.example.yaml` (дальше нужно заполнить координаты
погоды, доступ к youtubot и т.п.) и каталоги данных. Пути в юнитах
переписываются под фактический каталог чекаута, поэтому установка не обязана
жить в `/home/pi/radio`.

Вручную (если нужен контроль над каждым шагом):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
mkdir -p library data/voice_cache data/sounds data/schedule
```

## Запуск

```bash
# из корня проекта
PYTHONPATH=src .venv/bin/python -m radio.webapp
```

Веб-интерфейс: <http://<pi>:8083/>.

Как user-сервисы (автозапуск):

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/radio-audio-init.service ~/.config/systemd/user/
cp deploy/systemd/radio-init.service ~/.config/systemd/user/
cp deploy/systemd/radio-mpd.service ~/.config/systemd/user/
cp deploy/systemd/radio-web.service ~/.config/systemd/user/
cp deploy/systemd/radio-gpio.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now \
  radio-audio-init.service radio-init.service \
  radio-mpd.service radio-web.service radio-gpio.service
```

При загрузке `radio-audio-init` (фазы звука) → `radio-mpd` → `radio-init`
(громкость, проверка цепочки, приветствие) → `radio-web` и `radio-gpio`.
Порядок задан `After=`/`Before=` в юнитах. Логи инициализации: `data/logs/init.log`,
машинный отчёт `data/logs/init_report.json` (доступен как `GET /api/boot`).

## Кнопка и LED (`radio-gpio`)

Кнопка на GPIO23 и светодиод на GPIO25 (пины — `gpio.button_pin`/`gpio.led_pin`).
Сервис `radio-gpio` (`python -m radio.gpio_io`) включает жесты и индикацию.
При `gpio.enabled: false` сервис не трогает GPIO (dev-машины без gpiozero).

| Действие | Жест |
|----------|------|
| Следующий трек/станция | 1 нажатие |
| Play / Pause | 2 нажатия |
| Громкость + (шаг 5) | 3 нажатия |
| Громкость − (шаг 5) | 4 нажатия |
| Радио ↔ «Мой плейлист» | удержание 2 с (`gpio.source_hold_seconds`): сначала озвучивает источник, потом переключает |
| Предупреждение о выключении | удержание 20 с (`gpio.poweroff_warn_seconds`) |
| Выключение питания | удержание 30 с (`gpio.poweroff_hold`) |

Таблица соответствует `GESTURES` в `src/radio/gpio_io.py` (1 — `next`, 2 —
`play_pause`, 3/4 — громкость); источник и выключение живут на удержании,
а не на кликах.

На каждое нажатие — короткий бип. LED показывает состояние: ровный свет —
радио, медленная пульсация — плейлист, выключен — пауза/стоп, тройное мигание —
нет сети, ровный яркий — объявление. Поток индикации переутверждает состояние
каждый тик, поэтому короткое мигание обратной связи не «залипает».

## Объявления, праздники и дни рождения (`data/schedule/`)

Все данные об объявлениях вынесены в отдельный каталог (по умолчанию
`data/schedule/`, настраивается через `paths.schedule_dir`). Из него выводятся
три файла (`paths.schedule_file`, `paths.holiday_file`, `paths.birthday_file`);
любой из них можно переопределить явным путём в `config.yaml` или переменной
окружения `RADIO_*`.

Звуковые файлы-образцы объявлений лежат отдельно — в `paths.sounds_dir`
(по умолчанию `data/sounds`). Расписание ссылается на них по **имени файла**,
а не абсолютным путём.

### `schedule.txt` — расписание объявлений

Строки чередуются: строка времени `HH:MM`, затем строка-действие. Пустые строки
и строки, начинающиеся с `#`, игнорируются; непарный «хвост» отбрасывается.
Действие — одно из:

- ключевое слово `weather` — озвучка погоды;
- ключевое слово `holiday` (или legacy-написание `holyday`) — озвучка
  праздников и дней рождения;
- **имя файла-образца**, который ищется внутри `paths.sounds_dir`: сначала как
  есть, затем с добавленным расширением `.mp3` (запись `08` и `08.mp3`
  эквивалентны). Абсолютные пути не используются: от legacy-пути берётся только
  имя файла (`/home/pi/internet_radio/sounds/08.mp3` → образец `08.mp3`).
  Если файл не найден — предупреждение в лог, событие пропускается.

Пример:

```
# время, затем действие
08:00
08.mp3
08:35
holyday
11:55
weather
16:55
xvatit.mp3
```

### `holidays.txt` — праздники

По одной записи на строку, имя — всё, что идёт после первого пробела. Пустые
строки и строки, начинающиеся с `#`, игнорируются. Две формы:

- фиксированная дата: `DD:MM Название` (день:месяц);
- плавающий праздник: `M:W:D Название`, где `M` — месяц (1–12), `W` — неделя
  (1–5, либо `0` = последняя неделя месяца), `D` — день недели (`0`=Пн … `6`=Вс).

Пример:

```
# фиксированные: ДД:ММ Название
07:01 Рождество
09:05 День Победы
# плавающие: М:Н:Д Название (Н: 1-5 или 0=последняя; Д: 0=Пн … 6=Вс)
2:2:0 День защитника Отечества
```

### `birthdays.txt` — дни рождения

По одной записи на строку: имя, затем дата рождения `DD.MM.YYYY`. Разделитель —
таб или пробелы; дата — последний токен строки, имя — все токены до неё.
Строки без корректной даты и строки, начинающиеся с `#`, игнорируются.

Пример:

```
# Имя ДД.ММ.ГГГГ
Иван Иванов 15.03.1990
Пётр Петров	01.01.2000
```

## Радиостанции (`data/stations.txt`)

Каталог станций вынесен в hand-editable текстовый файл (по умолчанию
`data/stations.txt`, настраивается через `paths.stations_file` или переменную
окружения `RADIO_STATIONS_FILE`). При старте веб-приложения каталог читается
из файла **до** создания контроллера. Готовый пример формата с полным набором
станций лежит в корне репозитория — `stations.example.txt`.

### Формат

Файл — построчный, поля разделены символом `|`. Пустые строки и строки,
начинающиеся с `#`, игнорируются. Две разновидности записей:

- **станция** — `id | Название | URL | жанр`;
- **жанр** — `genre: id | Отображаемое название`.

Строки `genre:` задают **порядок** жанров в интерфейсе и их отображаемые
имена, поэтому файл самодостаточен. Жанры, упомянутые в станциях, но не
описанные строкой `genre:` и отсутствующие среди встроенных, регистрируются
автоматически (отображаемым именем служит сам id), чтобы ничего не потерять.

Пример:

```
# --- Жанры (порядок и отображаемые имена) ---
genre: pop | Поп и хиты
genre: rock | Рок

# --- Станции ---
europa-plus | Европа Плюс | http://ep128.hostingradio.ru:8030/ep128 | pop
nashe-radio | Наше Радио | http://nashe1.hostingradio.ru/nashe-128.mp3 | rock
```

### Как править

1. Отредактируйте `data/stations.txt`: правьте существующие строки, удаляйте
   ненужные, добавляйте новые. **Идентификаторы станций должны быть
   уникальны** — при дубликате сохраняется первая запись, остальные
   пропускаются с предупреждением в лог.
2. Перезапустите сервис (`systemctl --user restart radio-web.service`):
   каталог читается один раз при старте, «на лету» изменения не подхватываются.
3. При ошибках смотрите журнал сервиса — неверные строки пропускаются с
   предупреждением, остальной каталог продолжает работать.

### Откат и значения по умолчанию

Встроенный список (33 станции, 8 жанров) продублирован в
`src/radio/stations.py` и используется, когда файл **отсутствует, нечитаем или
не содержит ни одной станции**. В этом случае приложение не падает: в лог
пишется предупреждение, а каталог сбрасывается на встроенные значения. Чтобы
сбросить правки — удалите/переименуйте `data/stations.txt` (файл под
`.gitignore`, в git не попадает) и перезапустите сервис; эталон формата —
`stations.example.txt`.

## Переменные окружения

Любой параметр можно переопределить через `RADIO_*`, например:
`RADIO_CONFIG`, `RADIO_MPD_HOST`, `RADIO_MPD_PORT`, `RADIO_WEB_PORT`,
`RADIO_WEATHER_LATITUDE`, `RADIO_WEATHER_LONGITUDE`, `RADIO_YOUTUBOT_USER`,
`RADIO_YOUTUBOT_PASSWORD`, `RADIO_DATA_DIR`, `RADIO_MUSIC_DIR`,
`RADIO_SOUNDS_DIR`, `RADIO_SCHEDULE_DIR`, `RADIO_SCHEDULE_FILE`,
`RADIO_HOLIDAY_FILE`, `RADIO_BIRTHDAY_FILE`, `RADIO_STATIONS_FILE`,
`RADIO_AUDIO_SINK_VOLUME`, `RADIO_AUDIO_BOOT_VOLUME`, `RADIO_BOOT_ENABLED`,
`RADIO_BOOT_PROBE`, `RADIO_BOOT_VERIFY`, `RADIO_BOOT_SILENT`, `RADIO_BOOT_VOLUME`.

Политика громкости при загрузке: voiceHAT-sink ставится на `audio.sink_volume`
(по умолчанию 100 %, без двойного затухания); громкость MPD остаётся сохранённой,
если `audio.boot_volume` не задана; громкость приветствия — `boot.volume` либо
`min(100, громкость MPD + audio.announce_headroom)`. При `boot.silent: true`
эфир после загрузки молчит (флаг `user_paused`), пока не нажать «play».

## Тесты и качество

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest      # конфиг pytest в pyproject.toml (pythonpath = src)
python -m ruff check .
```

833 тестов: логика (расписание, погода, праздники, плейлист, MPD-обёртки,
конфиг), контракты аудио-цепочки (один PCM-поток на объявление, дедлайны
записи и закрытия, восстановление громкости) и веб-маршруты. Внешние
зависимости (MPD, PulseAudio, сеть, GPIO) в тестах подменены фейками, поэтому
набор идёт без устройства. Те же команды гоняет CI (`.github/workflows/ci.yml`)
на Python 3.9 и 3.12.

## Ограничения

Осознанные границы проекта — то, что не сделано намеренно, а не забыто:

- **Веб-интерфейс без аутентификации** и слушает `0.0.0.0:8080` (Werkzeug).
  Рассчитан на доверенную домашнюю сеть; наружу не публиковать.
- **Загрузка файлов ограничена 256 МиБ**, пишется потоково в `data/library`
  через `.part`. Каталог общий с MPD, поэтому «что попало» туда лучше не лить.
- **`yt_fetcher` не проверяет host key** (`AutoAddPolicy`): канал доверенный,
  координаты в `config.yaml`. При переносе на недоверенный сервер — включить
  `RejectPolicy` и положить ключ в `known_hosts`.
- **Приветствие при загрузке** играет `radio-init` до старта `radio-web`/`radio-gpio`,
  поэтому оно вне межпроцессного аудио-замка (замок защищает `speak`, `play_sample`,
  `play_phrase`, `beep`, `poweroff`).
- **`is_announcing`** (состояние LED) — в пределах процесса: замок сериализует
  объявления между процессами, но общего флага нет.
- **`sample_player: vlc`** — опциональный путь: нужен `python-vlc` и системный
  `libvlc`. Рабочий и проверенный на устройстве — `ffmpeg | pacat`.

## Лицензия

MIT — см. `LICENSE`.

## Безопасность

- Секреты, координаты и ключи — только в `config.yaml` (в git не попадает).
- `<notes-file>` в `.gitignore`.
- Пароль MPD/SFTP не хардкодится в коде.
