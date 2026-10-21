# Рабочая конфигурация (проверено на устройстве)

Отметка «всё работает» — 20.10.2026. Если что-то начнёт вести себя иначе,
сверяйтесь с этим файлом, а не с памятью.

- Устройство: Raspberry Pi 3 Model B, звуковая карта Google voiceHAT
  (`snd_rpi_googlevoicehat_soundcard`), единственный sink
  `alsa_output.platform-soc_sound.stereo-fallback`, 48 кГц.
- Git: тег `known-good-2026-10-20` (коммит с этим файлом), ветка `master`.
- Тесты: `691 passed`.

## Аудио-путь сэмплов: ffmpeg → pacat

```
ffmpeg -i <файл> -af volume,aresample=48000[,adelay][fade][apad] \
       -f s16le -ac 2 -ar 48000 - | pacat --playback --raw \
       --format=s16le --rate=48000 --channels=2 --latency-msec=500
```

Почему так (замеры записью монитора, клип 3 с):

| путь | провалы | дошло звука |
|---|---|---|
| `pacat` (нативный libpulse) | **0** | 3010 мс |
| `libvlc` (`--aout=pulse`) | 7–9 (при буфере 500 мс — 14–16) | — |
| `ffmpeg -f pulse` | 1 × 470 мс | 1550 мс из 3000 |
| `ffplay` | 1 × 480 мс | — |

`pacat` дренит буфер при EOF → конец клипа точный, «+1.2 с» не нужен.
Не возвращать libvlc/ffplay/`-f pulse` без новых замеров.

Хвост: тишина 1200 мс идёт в PCM (`apad=pad_len=57600`), а `sample_tail_ms: 250`
— это пауза после дренажа, нужна только для снятия ducking.

Fade-out: для файлов ≤ 3 с и при неизвестной длительности — через
`areverse,afade=t=in,areverse` (заголовок mp3 может врать: у `r2d2.mp3`
заявлено 1.2016 с, декодируется 0.993 с — из-за этого был щелчок).
Для файлов > 3 с — `afade=t=out:st=<duration-fade>`.

## PulseAudio (на Pi)

`/etc/pulse/daemon.conf`:

```
resample-method = soxr-hq
default-fragments = 20
default-fragment-size-msec = 25      # 500 мс буфер
```

`/etc/pulse/default.pa`: `load-module module-udev-detect tsched=0`,
`module-suspend-on-idle` закомментирован (sink не засыпает — старт не деградирует).

Буфер 500 мс — запас под underrun карты (`ALSA woke us up … nothing to write`),
а не причина заикания. `sample_latency_ms` — trade-off: 150/200/500 мс дали
одинаково 0 провалов, 500 оставлено с запасом.

## Ключевые значения config.yaml

```yaml
audio:
  sample_player: ffmpeg
  sample_latency_ms: 500
  sample_tail_ms: 250
  sample_volume: 20
  sink_volume: 100
  duck_level: 0
gpio:
  hold_time: 0.7
  click_window: 0.7
  source_hold_seconds: 2.0
  poweroff_hold: 30.0
  poweroff_warn_seconds: 20.0
```

Громкость писка кнопки: громкость плеера + 40 (`BEEP_BOOST`), с клампом на 100.

### Писк и второй поток (важно)

voiceHAT не смешивает два sink-input: появление **любого** нового потока
(даже `paplay` с файлом тишины) роняет текущий поток MPD на 0.4–0.5 с —
слышно как заикание музыки. Замерено: 3 × `paplay` → 10 провалов до 960 мс.

Поэтому писк — **отдельный короткий процесс** `pacat` на нажатие с маленькой
латентностью (`_BEEP_LATENCY_MS = 120` мс), а на время писка музыка
приглушается (`SharedDuck`): провал карты становится неслышимым, громкость
восстанавливается ровно до прежней. Один экземпляр сервиса на процесс —
`BeepService.shared()`.

Так делать **нельзя**: постоянный поток с keepalive (долив тишины) и
`--latency-msec=500`. Буфер остаётся заполненным, писки встают в его конец и
звучат пачкой после серии нажатий — проверено на устройстве.

## Приветствие

`greeting_text()` в `src/radio/init.py`: утро 5–11, день 12–16, вечер 17–22,
ночь 23–4 (локальное время устройства). Затем «Я домашнее радио. Мой адрес: …».

## Проверка после правок

- `pytest -q` — зелёный.
- Устройство: короткое нажатие → писк; удержание 2 с → «Мой плейлист» и смена
  источника; удержание 30 с → выключение с предупреждением.
- Сэмпл поверх радио: без провалов, без щелчка на конце (писк, джингл R2D2).
- Перезагрузка: все пять user-unit'ов (`radio-audio-init`, `radio-init`,
  `radio-mpd`, `radio-web`, `radio-gpio`) active, приветствие проходит.

## Откат

```bash
git fetch --tags
git checkout known-good-2026-10-20
```
