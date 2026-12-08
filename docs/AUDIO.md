# Громкость: кто чем владеет

Правило проекта: **у каждой ручки громкости ровно один писатель**. Иначе
получается как 22.10.2026: MPD показывает 15 %, а звука нет - потому что
второй множитель (громкость потока в PulseAudio) кто-то оставил на 0 %.

## Цепочка

Слышимая громкость музыки = **MPD volume** × **громкость sink** ×
**громкость sink-input (поток MPD)**.

| Множитель | Кто пишет | Когда | Владелец |
|---|---|---|---|
| `MPD volume` (`setvol`) | `control.set_volume` (кнопка 3/4 клика, `POST /api/volume`), `init.p5_volume` (`audio.boot_volume` / `boot.volume`) | по команде / один раз при загрузке | **пользователь** (ручка) |
| `sink volume` | `init.p5_volume` (`audio.sink_volume`, по умолчанию 100) | один раз при загрузке | константа железа |
| `sink-input volume` потока MPD | `audio/ducking.py` (`SharedDuck`, уровень `audio.duck_level`) + `repair_music_volume` (ремонт 0→100) | на время объявления / после него | **ducking** |
| `sink-input volume` потока речи | `audio/session.py` (`pacat --volume`) | при объявлении | речь (музыку не трогает) |

`announce_headroom` меняет громкость **речи**, а не MPD: `announcer._announce_volume()`
читает MPD и прибавляет запас, потолок - `announce_max`.

## Правила

1. Пользовательская ручка - **только MPD** (`mpc volume`). Кнопка и веб пишут
   только её; UI не должен показывать «15 %», если поток в PA стоит на 0.
2. `sink volume` - константа. Единственное место записи - `init.p5_volume`.
   Крутить её в рантайме нельзя: это не пользовательская громкость.
3. `sink-input volume` потока MPD пишет **только ducking**, строго парно
   (`with`, RLock), с восстановлением в новый поток, если MPD его пересоздал.
   `duck_level` по умолчанию **10** («пол»): утечка даёт тихую музыку, а не
   тишину.
4. `repair_music_volume()` - **ремонт, а не регулировка**: читает 0 % и
   возвращает 100 %. Вызывается после старта воспроизведения
   (`play_pause`/`play_station`/`play_playlist`) и после каждого объявления
   (`Announcer.speak`/`play_sample`).
5. Новый писатель громкости = осознанное решение: обновите таблицу здесь и
   `tests/test_volume_ownership.py` (статический инвариант).

## Диагностика

```bash
mpc volume                     # ручка (MPD)
pactl list sink-inputs         # громкость потока MPD: 0 % при игре = тишина
curl -s http://127.0.0.1:8083/api/audio
# {"ok":true,"volume":40,"stream_volume":100,"duck_level":10,"sink":"..."}
```

`GET /api/audio` - отдельный эндпоинт, а не поле `/api/status`: `pactl` это
subprocess, в опросе статуса он лишний.

## История

### 22.10.2026: «нажимаю плей - тишина»

**Симптом.** MPD в состоянии `play`, время трека идёт, `mpc volume` показывает
15 %, усилитель включён (`raspi-gpio get 16` → `level=1`), PCM в состоянии
`RUNNING`, - но звука нет.

**Замеры.**
- `pactl list sink-inputs` → у потока MPD `front-left: 0 / 0% / -inf dB`,
  `Звук выключен: no` (не mute), `Поток данных приостановлен: yes` (был pause).
- `pactl list sinks` → sink не mute, 100 %.
- Запись с монитора sink при воспроизведении: `peak=0 rms=0` - в поток идёт
  чистая тишина, то есть дело не в железе.

**Причина.** `module-stream-restore` запоминает громкость потока по
`application.name`. Если ducking поставил 0 % и не восстановил (поток MPD
пересоздан между duck и unduck - пауза/смена трека/рестарт), новый поток
наследует 0 % и это переживает перезагрузку. Старый код в этом случае писал
«sink-input исчез - восстанавливать нечего» и уходил.

**Исправление.**
- `f3de414`: `SharedDuck._unduck` при исчезновении старого индекса находит
  новый поток и восстанавливает громкость в него;
  `TTS.repair_music_volume()` после старта воспроизведения чинит 0 % → 100 %.
- Пол `audio.duck_level: 10` вместо 0 (утечка даёт тихую музыку, а не тишину).
- Ремонт после каждого объявления (`Announcer.speak`/`play_sample`).
- `GET /api/audio` - видно `volume` и `stream_volume` раздельно.

**Проверено на Pi.** Поток принудительно на 0 % → `repair_music_volume()` →
`True`, громкость 100 %, монитор sink: `peak=345 rms=79`.

### 11.11.2026: холодный старт звука - приветствие дважды

**Симптом.** После загрузки Pi приветствие звучит дважды: первая часть
обрывается, потом всё повторяется. В журнале `radio-init`:

```
WARNING radio.tts: PCM-поток: запись в pacat зависла (>10 с) - поток убит
WARNING radio.audio.session: Объявление: PCM-поток оборван на фразе <…>
        (запись в pacat зависла (>10 с)) - переоткрываю и повторяю
```

В журнале `pulseaudio` в эти же секунды:

```
E: [alsa-sink-…voicehat-codec-0] alsa-sink.c: ALSA woke us up to write new
   data to the device, but there was actually nothing to write.
E: … Most likely this is a bug in the ALSA driver
   'snd_soc_rpi_simple_soundcard'.
E: … We were woken up with POLLOUT set -- however a subsequent
   snd_pcm_avail() returned 0 or another value < min_avail.
```

**Причина.** Не карта и не кнопка: на «холодном» старте (первый звук после
инициализации карты) длинный PCM-поток `pacat` залипает. Через
`write_timeout` (10 с) запись обрывается, `_RestartableStream` переоткрывает
поток и повторяет фразу целиком (так и задумано), поэтому слышно дважды.
Залипание всегда приходило на ВТОРУЮ фразу - после паузы внутри потока.

**Что проверено на железе (11.11.2026).**
- `pactl suspend-sink @DEFAULT_SINK@ 1` + объявление → залипание
  воспроизводится детерминированно; `pactl suspend-sink … 0` перед запуском
  лечит именно этот случай (после правки `ensure_sink_active` - 0 залипаний).
- Простой тишины 20 с недостаточно для воспроизведения: `module-suspend-on-idle`
  в `/etc/pulse/default.pa` уже закомментирован, `tsched=0` у
  `module-udev-detect` уже стоит с прошлых правок.
- Пофразовый пайплайн `ffmpeg|pacat` (так играет джингл) на холодном старте
  НЕ залипает - залипает только общий поток на всё объявление.

**Исправление** (коммит `9c6fe27`).
- `Tts.prewarm()` - прогрев тракта тишиной: `write_silence(600 мс)` с разовым
  таймаутом 2 с и до 6 попыток. Зависание видно по таймауту, а повтор ничего
  не озвучивает.
- `PcmWriter.write()` / `write_silence()` - необязательный разовый `timeout=`:
  поток при зависании по-прежнему помечается оборванным.
- `AudioSession.speak_text(..., use_stream=False)` - приветствие играет
  ПОФРАЗОВО пайплайном (`init.p7_greeting`), потому что залипает именно
  общий поток.
- `ensure_sink_active()` - `pactl suspend-sink <sink> 0` перед открытием
  потока (`Tts.open_writer`) и перед каждой пайплайн-игрой (`Tts._run_pipeline`).

**Проверено.** 3 холодные загрузки подряд: 0 `зависла`, 0 `переоткрываю`,
приветствие один раз (до правок залипало в 4 загрузках из ~6). Тёплый путь
(объявления из веб-интерфейса и с кнопки) не изменился, предупреждений TTS
нет. Тесты: **1003 passed**, ruff чист.

**Откат.** На Pi 3: `src/radio/tts.py.bak-20261111b`,
`src/radio/init.py.bak-20261111c`,
`src/radio/audio/pacat.py.bak-20261111`,
`src/radio/audio/stream.py.bak-20261111b`,
`src/radio/audio/session.py.bak-20261111c` - вернуть и
`systemctl --user restart radio-web radio-gpio`.
