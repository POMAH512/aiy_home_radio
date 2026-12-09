/* ====================================================
   Домашнее Радио - логика мобильного веб-интерфейса
   Работает поверх готовой разметки index.html и стилей app.css.
   Без сборки и внешних зависимостей.
   Две вкладки: «Радио» и «Мой плейлист».
   ==================================================== */

(() => {
  "use strict";

  const POLL_MS = 3000;
  const VOLUME_DEBOUNCE_MS = 200;
  const TOAST_MS = 3000;
  const SAFE_DEFAULT_VOLUME = 20; // на Pi ночь - не громче 20
  const SYNC_INTERVAL_MS = 15000; // как часто просить сервер дотянуть волну
  const SYNC_TIMEOUT_MS = 180000; // ~3 мин - максимум ожидания новой волны
  // Минимальный горизонтальный сдвиг, чтобы «вооружить» свайп-удаление. Ниже -
  // жест считается кликом (тап не должен удалять трек).
  const SWIPE_ARM_PX = 24;

  const $ = (id) => document.getElementById(id);

  const state = {
    now: { state: "stop", volume: SAFE_DEFAULT_VOLUME, source: null, station_id: null, file: "", title: "", subtitle: "", has_next: false, has_prev: false },
    loaded: { radio: false },
    volumeTimer: null,
    activeTab: "radio",
    signatures: { orders: "" },
    activeGesture: false,
    pending: false,
    syncTimer: null,
    syncStartedAt: 0,
    controlBusy: false,
    orderBusy: false,
  };

  /* ---------- Сеть ---------- */

  async function apiGet(path) {
    const res = await fetch(path, { headers: { Accept: "application/json" } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPost(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  /* ---------- Тост ---------- */

  let toastTimer = null;
  const TOAST_ICONS = {
    success: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16v-4M12 8h.01"/><circle cx="12" cy="12" r="9"/></svg>',
  };

  function toast(message, type = "info") {
    const box = $("toast");
    if (!box) return;
    box.classList.remove("toast-success", "toast-error", "toast-info");
    box.classList.add(`toast-${type}`);
    $("toast-icon-container").innerHTML = TOAST_ICONS[type] || TOAST_ICONS.info;
    $("toast-message").textContent = message;
    box.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => box.classList.add("hidden"), TOAST_MS);
  }

  /* ---------- Табы ---------- */

  function initTabs() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-content").forEach((s) => s.classList.toggle("active", s.id === `tab-content-${tab}`));
    closeAllSwipedRows();
    if (tab === "orders") loadOrders();
  }

  /* ---------- Плеер «сейчас играет» ---------- */

  // Светлая ли обложка - для адаптации текста к фону. Считаем один раз:
  // рисуем в canvas 16x16 и берём среднюю яркость (0..255).
  function applyCoverTone(url) {
    document.body.classList.remove("cover-light");
    if (!url) return;
    const img = new Image();
    img.onload = () => {
      try {
        const n = 16, cv = document.createElement("canvas");
        cv.width = n; cv.height = n;
        const ctx = cv.getContext("2d");
        ctx.drawImage(img, 0, 0, n, n);
        const d = ctx.getImageData(0, 0, n, n).data;
        let sum = 0;
        for (let i = 0; i < d.length; i += 4) sum += 0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2];
        document.body.classList.toggle("cover-light", sum / (d.length / 4) >= 150);
      } catch (_e) { /* canvas недоступен - оставляем тёмную тему */ }
    };
    img.src = url;
  }

  function initCover() {
    document.body.classList.add("has-cover");
    const cover = $("player-cover");
    if (cover) {
      cover.classList.remove("hidden");
      applyCoverTone(cover.getAttribute("src"));
    }
  }

  function renderNow(now) {
    state.now = now;
    $("player-title").textContent = now.title || (now.station_id ? "Радио" : "Ничего не играет");
    $("player-subtitle").textContent = now.subtitle || "";

    const playing = now.state === "play";
    $("svg-play").classList.toggle("hidden", playing);
    $("svg-pause").classList.toggle("hidden", !playing);

    // next доступен только когда есть что переключать.
    // Пока запрос управления в полёте - не трогаем disabled (см. setControlsBusy).
    if (!state.controlBusy) {
      $("btn-next").disabled = !now.has_next;
      const prevBtn = $("btn-prev");
      if (prevBtn) prevBtn.disabled = !now.has_prev;
    }

    if (!state.volumeTimer && typeof now.volume === "number" && now.volume >= 0) {
      $("volume-slider").value = String(now.volume);
      $("volume-val").textContent = `${now.volume}%`;
    }

    highlightPlaying();
  }

  let pollCounter = 0;

  async function pollNow() {
    try {
      const now = await apiGet("/api/now");
      renderNow(now);
    } catch (_e) {
      // тихо: не спамим тостами при временной недоступности
    }

    // ТИХОЕ ОБНОВЛЕНИЕ АКТИВНОЙ ВКЛАДКИ
    if (state.activeGesture) return;

    pollCounter++;
    if (state.activeTab === "orders") {
      await loadOrders({ silent: true }).catch(() => {});
    }
  }

  /* ---------- Радио ---------- */

  async function loadStations() {
    const loader = $("radio-loading");
    const list = $("genres-list");
    loader.classList.remove("hidden");
    list.classList.add("hidden");
    try {
      const data = await apiGet("/api/stations");
      renderGenres(data.stations || []);
      state.loaded.radio = true;
      list.classList.remove("hidden");
    } catch (_e) {
      toast("Не удалось загрузить радиостанции", "error");
    } finally {
      loader.classList.add("hidden");
    }
  }

  function renderGenres(stations) {
    const container = $("genres-list");
    container.innerHTML = "";

    // Группируем станции по жанру (по порядку появления). Если жанры не
    // заданы - все попадут в одну карточку «Радиостанции».
    const groups = new Map();
    stations.forEach((station) => {
      const genre = (station.genre || "").trim() || "Радиостанции";
      if (!groups.has(genre)) groups.set(genre, []);
      groups.get(genre).push(station);
    });

    [...groups.entries()].forEach(([name, items], index) => {
      const card = document.createElement("div");
      card.className = "genre-card" + (index === 0 ? "" : " collapsed");

      const header = document.createElement("button");
      header.className = "genre-header";
      header.type = "button";
      header.innerHTML = `<span class="genre-title"></span>
        <span class="genre-chevron"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg></span>`;
      header.querySelector(".genre-title").textContent = name;
      header.addEventListener("click", () => card.classList.toggle("collapsed"));

      const list = document.createElement("div");
      list.className = "genre-stations";
      items.forEach((station) => list.appendChild(stationRow(station)));

      card.append(header, list);
      container.appendChild(card);
    });
  }

  function stationRow(station) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "station-row";
    row.dataset.stationId = station.id;
    row.innerHTML = '<span class="station-name"></span><span class="playing-eq hidden"><span class="eq-bar"></span><span class="eq-bar"></span><span class="eq-bar"></span></span>';
    row.querySelector(".station-name").textContent = station.name;
    row.addEventListener("click", () => playStation(station));
    return row;
  }

  async function playStation(station) {
    try {
      await apiPost(`/api/play/station/${encodeURIComponent(station.id)}`);
      toast(`Играю: ${station.name}`, "success");
      pollNow();
    } catch (_e) {
      toast("Не удалось включить станцию", "error");
    }
  }

  /* ---------- Списки треков (заказы) ---------- */

  function baseName(value) {
    return String(value || "").replace(/\\/g, "/").split("/").pop() || "";
  }

  // Играет ли сейчас именно этот элемент списка. Источник - state.now (как у
  // highlightPlaying), но сравниваем по файлу/id, а не по названию: названия
  // повторяются. Если пути разные - сравниваем базовые имена файлов.
  function isCurrentTrack(item) {
    const now = state.now || {};
    if (now.source !== "song" || !now.file || !item || !item.id) return false;
    // Как и бэкенд, считаем «уже включённым» только play/pause: со стопа тап
    // должен штатно запускать трек.
    if (now.state !== "play" && now.state !== "pause") return false;
    if (String(item.id) === String(now.file)) return true;
    const currentBase = baseName(now.file);
    return !!currentBase && baseName(item.id) === currentBase;
  }

  function renderTracks(listEl, items, source) {
    listEl.innerHTML = "";
    items.forEach((item, index) => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-item";
      btn.dataset.title = item.title || "";
      btn.dataset.id = item.id || "";

      const isOrders = (source === "orders");
      const isWave = item.state === "wave";
      if (isWave) btn.classList.add("wave");

      const body = document.createElement("div");
      body.className = "track-body";
      const title = document.createElement("span");
      title.className = "track-title";
      title.textContent = item.title || "Без названия";
      const artist = document.createElement("span");
      artist.className = "track-artist";
      let sub = item.subtitle;
      if (!sub && isWave) sub = item.source === "disk" ? "с диска" : "с сервера";
      artist.textContent = sub || "";
      body.append(title, artist);

      const dur = document.createElement("span");
      dur.className = "track-duration";
      dur.textContent = formatDuration(item.duration);

      btn.append(body, dur);

      if (isOrders) {
        li.className = "track-wrapper";
        // Подложка «Убрать» есть только у съёмных строк: играющий сейчас и
        // хвост волны (буфер подкачки) убрать нельзя.
        if (item.removable !== false) {
          const hint = document.createElement("div");
          hint.className = "swipe-hint-bg remove-hint";
          hint.textContent = "Убрать";
          li.appendChild(hint);
        }
      }

      let pointerStartX = 0;
      let pointerStartY = 0;
      let isDragging = false;
      let isSwiping = false;
      let swipeDistance = 0;
      let toastShown = false;

      // Ширина строки с безопасным запасным значением: у перерисованной (отсоединённой)
      // строки offsetWidth == 0, и порог «половина ширины» выродился бы в 0 - тогда
      // любой микро-сдвиг удалял бы трек. Берём ширину списка как fallback.
      function rowWidth() {
        const w = btn.offsetWidth;
        if (w > 0) return w;
        return listEl.clientWidth || 0;
      }

      if (isOrders && !isWave) {
        li.className = "track-wrapper";

        btn.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;

          pointerStartX = e.clientX;
          pointerStartY = e.clientY;
          isDragging = true;
          isSwiping = false;
          swipeDistance = 0;
          toastShown = false;
          state.activeGesture = true;

          li.style.setProperty("--swipe-x", "0px");
          try {
            btn.setPointerCapture(e.pointerId);
          } catch (_e) {
            /* строка могла перерисоваться - захват не критичен */
          }
        });

        btn.addEventListener("pointermove", (e) => {
          if (!isDragging) return;
          if (!btn.isConnected) {
            isDragging = false;
            isSwiping = false;
            state.activeGesture = false;
            return;
          }

          const dx = e.clientX - pointerStartX;
          const dy = e.clientY - pointerStartY;

          if (!isSwiping && Math.abs(dx) >= SWIPE_ARM_PX && Math.abs(dx) > Math.abs(dy) * 1.5) {
            isSwiping = true;
          }

          if (isSwiping) {
            if (isOrders && item.removable === false) {
              if (!toastShown && dx > SWIPE_ARM_PX) {
                toast("Нельзя: это буфер для подкачки", "info");
                toastShown = true;
              }
              li.style.setProperty("--swipe-x", "0px");
              isDragging = false;
              isSwiping = false;
              btn.style.transition = "transform 0.2s ease";
              btn.style.transform = "translateX(0)";
              try {
                btn.releasePointerCapture(e.pointerId);
              } catch (_e) {
                /* уже отпущен */
              }
              return;
            }

            swipeDistance = dx;
            if (dx > 0) {
              const threshold = rowWidth() * 0.5;
              let translateVal = dx;
              if (dx > threshold) {
                translateVal = threshold + (dx - threshold) * 0.35;
              }
              li.style.setProperty("--swipe-x", `${translateVal}px`);
              btn.style.transition = "none";
              btn.style.transform = `translateX(${translateVal}px)`;
            } else {
              li.style.setProperty("--swipe-x", "0px");
              btn.style.transition = "none";
              btn.style.transform = "translateX(0)";
            }
          }
        });

        btn.addEventListener("pointerup", (e) => {
          if (!isDragging) return;
          isDragging = false;

          try {
            btn.releasePointerCapture(e.pointerId);
          } catch (_e) {
            /* уже отпущен */
          }

          if (isSwiping) {
            const width = rowWidth();
            const threshold = width * 0.5;
            // Удаляем ТОЛЬКО по явному свайпу: строка реально измеряется, смещение
            // заметно больше «вооружения» и строку не перерисовали под жестом.
            const shouldRemove =
              width > 0 &&
              swipeDistance >= Math.max(threshold, SWIPE_ARM_PX) &&
              btn.isConnected;

            if (shouldRemove) {
              li.style.setProperty("--swipe-x", "100%");
              btn.style.transition = "transform 0.15s ease-out";
              btn.style.transform = "translateX(100%)";

              setTimeout(() => {
                if (btn.isConnected) removeSingleOrder(item.id, btn);
              }, 150);
            } else {
              li.style.setProperty("--swipe-x", "0px");
              btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
              btn.style.transform = "translateX(0)";
            }
            setTimeout(() => { isSwiping = false; }, 50);
          }
          setTimeout(() => {
            state.activeGesture = false;
          }, 300);
        });

        btn.addEventListener("pointercancel", (e) => {
          btn.style.transition = "transform 0.2s ease";
          btn.style.transform = "translateX(0)";
          li.style.setProperty("--swipe-x", "0px");
          isDragging = false;
          isSwiping = false;
          state.activeGesture = false;
        });
      }

      btn.addEventListener("click", (e) => {
        if (isWave) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }

        // Жест был свайпом - не считаем его тапом (ни игры, ни удаления).
        if (isSwiping) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }

        // Тап по уже играющему треку - полный no-op: ни запроса, ни тоста,
        // ни перестановки (иначе бэкенд посчитал бы трек покинутым).
        if (isCurrentTrack(item)) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }

        // Тап по строке: перевести ЭТОТ трек в начало буфера и включить.
        playTrack(source, index, item);
      });

      li.appendChild(btn);
      listEl.appendChild(li);
    });
  }

  async function playTrack(source, index, item) {
    try {
      // Шлём и ``id`` (однозначный), и ``index`` (совместимость). Бэкенд отдаёт
      // приоритет ``id``: не зависит от позиции в списке и хвоста волны.
      await apiPost("/api/play", { source, index, id: item.id });
      toast(`Играю: ${item.title || ""}`, "success");
      pollNow();
    } catch (_e) {
      toast("Не удалось включить трек", "error");
    }
  }

  function syncOrderSubmit() {
    const submit = $("order-submit");
    // Пока волна грузится, заказ ПРИНИМАЕМ (отложенно) - кнопку не блокируем.
    if (submit) submit.disabled = !!state.orderBusy;
  }

  function updateOrdersWave(pending, deferred) {
    // Ненавязчивая подсказка «Загружаю волну…» - пока список наполняется.
    state.pending = !!pending;
    const count = deferred || 0;
    const wave = $("orders-wave");
    if (wave) {
      wave.classList.toggle("hidden", !pending && count <= 0);
      // Вёрстку не меняем - правим только текст существующего <span>.
      const label = wave.querySelector("span");
      if (label) {
        label.textContent = count > 0
          ? `Отложенных заказов: ${count} - отправим после загрузки волны`
          : "Загружаю волну…";
      }
    }
    syncOrderSubmit();
    ensureWaveSync();
  }

  async function loadOrders(options = {}) {
    const silent = !!options.silent;
    if (!silent) {
      closeAllSwipedRows();
      const loader = $("orders-loading");
      const empty = $("orders-empty");
      const wrap = $("orders-list-container");
      loader.classList.remove("hidden");
      empty.classList.add("hidden");
      wrap.classList.add("hidden");
    }
    try {
      const data = await apiGet("/api/orders");
      const items = data.items || [];
      const pending = !!data.pending;
      const deferred = Number(data.deferred) || 0;

      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = `${pending}|${deferred}|` + items.map(item => `${item.id}_${item.removable !== false}_${item.title === isPlayingTitle}`).join("|");

      if (silent && state.signatures.orders === signature) {
        updateOrdersWave(pending, deferred);
        return;
      }
      state.signatures.orders = signature;
      updateOrdersWave(pending, deferred);

      const empty = $("orders-empty");
      const wrap = $("orders-list-container");

      if (items.length === 0) {
        const text = $("orders-empty-text");
        const hint = $("orders-empty-hint");
        if (text) text.textContent = pending ? "Загружаю волну…" : "Список пуст";
        if (hint) hint.textContent = pending
          ? "Скоро приедут треки новой волны"
          : "Закажите композицию выше - она встанет в очередь";
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        renderTracks($("orders-list"), items, "orders");
        wrap.classList.remove("hidden");
      }
    } catch (_e) {
      if (!silent) {
        toast("Не удалось загрузить заказы", "error");
      }
    } finally {
      if (!silent) {
        $("orders-loading").classList.add("hidden");
      }
      highlightPlaying();
    }
  }

  async function removeSingleOrder(id, btn) {
    try {
      await apiPost("/api/orders/remove", { items: [id] });
      toast("Убрано", "success");
      loadOrders();
    } catch (err) {
      toast(err.message || "Не удалось убрать трек", "error");
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
    }
  }

  function closeAllSwipedRows() {
    document.querySelectorAll(".track-item.swiped").forEach((btn) => {
      btn.classList.remove("swiped");
      btn.style.transform = "";
    });
    // Гасим сдвиг подложки, если вкладку переключили во время свайпа.
    document.querySelectorAll(".track-wrapper").forEach((li) => li.style.removeProperty("--swipe-x"));
  }

  /* ---------- Докачка волны ----------
     В rpi за пополнение «Моего плейлиста» отвечает фоновый воркер, поэтому
     клиент его не трогает. Здесь воркера нет - волну дотягивает серверный такт
     /api/playlist/sync, и мы мягко просим его, пока висит флаг pending. */

  function stopWaveSync() {
    clearTimeout(state.syncTimer);
    state.syncTimer = null;
  }

  function ensureWaveSync() {
    if (!state.pending || state.syncTimer) return;
    state.syncStartedAt = Date.now();
    state.syncTimer = setTimeout(syncWaveTick, SYNC_INTERVAL_MS);
  }

  async function syncWaveTick() {
    state.syncTimer = null;
    try {
      await apiPost("/api/playlist/sync");
    } catch (_e) {
      // тихо: повторим, пока не истёк общий таймаут ожидания
    }
    if (state.activeTab === "orders") {
      await loadOrders({ silent: true }).catch(() => {});
    }
    if (state.pending && Date.now() - state.syncStartedAt < SYNC_TIMEOUT_MS) {
      state.syncTimer = setTimeout(syncWaveTick, SYNC_INTERVAL_MS);
    } else {
      stopWaveSync();
    }
  }

  function initOrderForm() {
    const form = $("order-form");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("order-input");
      const query = input.value.trim();
      if (!query) return;

      const submit = $("order-submit");
      const text = $("submit-text");
      const spinner = $("submit-spinner");
      state.orderBusy = true;
      submit.disabled = true;
      text.classList.add("hidden");
      spinner.classList.remove("hidden");
      try {
        const res = await apiPost("/api/order", { query });
        // Волна грузится: сервер ПРИНЯЛ заказ и отправит его позже.
        if (res.deferred) {
          toast(res.message || "Заказ принят - отправим после загрузки волны", "info");
          input.value = "";
          loadOrders();
          return;
        }
        const queued = Array.isArray(res.queued) ? res.queued : [];
        if (queued.length) {
          const extra = queued.length > 1 ? ` … и ещё ${queued.length - 1}` : "";
          toast(`Заказ отправлен. Из библиотеки в очередь: ${queued[0]}${extra}`, "success");
        } else {
          toast("Заказ отправлен", "success");
        }
        input.value = "";
        state.pending = true;
        ensureWaveSync();
        loadOrders();
      } catch (e) {
        toast((e && e.message) || "Не удалось отправить заказ", "error");
      } finally {
        state.orderBusy = false;
        // Кнопку больше НЕ блокируем по состоянию волны - заказ принимается отложенно.
        syncOrderSubmit();
        spinner.classList.add("hidden");
        text.classList.remove("hidden");
      }
    });
  }

  /* ---------- Подсветка активного ---------- */

  function highlightPlaying() {
    const now = state.now;

    document.querySelectorAll(".station-row").forEach((row) => {
      const active = now.source === "radio" && now.station_id && row.dataset.stationId === now.station_id;
      row.classList.toggle("playing-now", !!active);
      const eq = row.querySelector(".playing-eq");
      if (eq) eq.classList.toggle("hidden", !active);
    });

    document.querySelectorAll(".track-item").forEach((row) => {
      const active = now.source === "song" && now.title && row.dataset.title === now.title;
      row.classList.toggle("playing-now", !!active);
    });
  }

  /* ---------- Управление ---------- */

  function initControls() {
    $("btn-play-pause").addEventListener("click", togglePlayPause);
    $("btn-prev").addEventListener("click", () => control("/api/prev"));
    $("btn-next").addEventListener("click", () => control("/api/next"));
    $("btn-weather").addEventListener("click", () => announce("weather"));
    $("btn-holidays").addEventListener("click", () => announce("holidays"));
  }

  // Блокируем транспорт, пока запрос в полёте: быстрые нажатия не копят N
  // переключений (иначе они «выстреливают» разом и перематывают весь буфер).
  function setControlsBusy(busy) {
    state.controlBusy = busy;
    const next = $("btn-next");
    const prev = $("btn-prev");
    const playPause = $("btn-play-pause");
    if (busy) {
      if (next) next.disabled = true;
      if (prev) prev.disabled = true;
      if (playPause) playPause.disabled = true;
    } else {
      if (next) next.disabled = !state.now.has_next;
      if (prev) prev.disabled = !state.now.has_prev;
      if (playPause) playPause.disabled = false;
    }
  }

  async function togglePlayPause() {
    if (state.controlBusy) return;
    setControlsBusy(true);
    const playing = state.now && state.now.state === "play";
    try {
      await apiPost(playing ? "/api/pause" : "/api/play");
      pollNow();
    } catch (_e) {
      toast("Команда не выполнена", "error");
    } finally {
      setControlsBusy(false);
    }
  }

  async function control(path) {
    if (state.controlBusy) return;
    setControlsBusy(true);
    try {
      await apiPost(path);
      pollNow();
    } catch (_e) {
      toast("Команда не выполнена", "error");
    } finally {
      setControlsBusy(false);
    }
  }

  async function announce(kind) {
    const btn = $(kind === "weather" ? "btn-weather" : "btn-holidays");
    if (btn.disabled) return;
    const label = kind === "weather" ? "погоду" : "праздники";
    btn.disabled = true;
    toast(`Включаю ${label}…`, "info");
    try {
      await apiPost("/api/announce", { kind });
      pollNow();
    } catch (e) {
      toast((e && e.message) || "Не удалось включить объявление", "error");
    } finally {
      btn.disabled = false;
    }
  }

  /* ---------- Громкость ---------- */

  function initVolume() {
    const slider = $("volume-slider");
    slider.value = String(SAFE_DEFAULT_VOLUME);
    $("volume-val").textContent = `${SAFE_DEFAULT_VOLUME}%`;

    slider.addEventListener("input", () => {
      const value = Number(slider.value);
      $("volume-val").textContent = `${value}%`;
      clearTimeout(state.volumeTimer);
      state.volumeTimer = setTimeout(async () => {
        state.volumeTimer = null;
        try {
          await apiPost("/api/volume", { volume: value });
        } catch (_e) {
          toast("Не удалось изменить громкость", "error");
        }
      }, VOLUME_DEBOUNCE_MS);
    });
  }

  /* ---------- Утилиты ---------- */

  function formatDuration(seconds) {
    const s = Number(seconds);
    if (!s || s <= 0) return "";
    const m = Math.floor(s / 60);
    const rest = Math.floor(s % 60);
    return `${m}:${String(rest).padStart(2, "0")}`;
  }

  /* ---------- Запуск ---------- */

  function init() {
    initTabs();
    initControls();
    initVolume();
    initOrderForm();
    initCover();

    loadStations();
    pollNow();
    setInterval(pollNow, POLL_MS);

    // при возврате во вкладку браузера - сразу обновить состояние и контент
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollNow();
        if (state.activeTab === "orders" && !state.activeGesture) {
          loadOrders({ silent: true }).catch(() => {});
        }
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
