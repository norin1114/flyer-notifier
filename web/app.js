(() => {
  "use strict";

  const DB_NAME = "flyer_clips_db";
  const DB_VERSION = 1;
  const STORE_NAME = "clips";

  const CATEGORY_ORDER = [
    ["肉", "🥩 肉"],
    ["魚", "🐟 魚"],
    ["野菜・果物", "🥬 野菜・果物"],
    ["日配・食品", "🥚 卵・日配・定番食品"],
  ];

  // State
  let flyerData = null;
  let activeStoreIdx = 0;
  let activePageIdx = 0;
  let clips = [];
  let activeClipFilter = "all";

  // Viewer transform state
  let scale = 1;
  let minScale = 0.2;
  let maxScale = 6;
  let tx = 0;
  let ty = 0;
  let isCropping = false;
  let cropRect = { x: 40, y: 40, w: 200, h: 200 };

  // DOM refs
  const updatedLabel = document.getElementById("updated-label");
  const highlightsList = document.getElementById("highlights-list");
  const categoryComparison = document.getElementById("category-comparison");
  const storePills = document.getElementById("store-pills");
  const pagePills = document.getElementById("page-pills");
  const viewerContainer = document.getElementById("viewer-container");
  const viewerStage = document.getElementById("viewer-stage");
  const viewerImage = document.getElementById("viewer-image");
  const viewerEmpty = document.getElementById("viewer-empty");
  const storeExtLink = document.getElementById("store-ext-link");
  const btnZoomIn = document.getElementById("btn-zoom-in");
  const btnZoomOut = document.getElementById("btn-zoom-out");
  const btnZoomReset = document.getElementById("btn-zoom-reset");
  const btnStartCrop = document.getElementById("btn-start-crop");
  const btnCancelCrop = document.getElementById("btn-cancel-crop");
  const btnConfirmCrop = document.getElementById("btn-confirm-crop");
  const normalActions = document.getElementById("normal-actions");
  const cropActions = document.getElementById("crop-actions");
  const cropOverlay = document.getElementById("crop-overlay");
  const cropBox = document.getElementById("crop-box");
  const clipStoreFilters = document.getElementById("clip-store-filters");
  const clipsList = document.getElementById("clips-list");
  const clipsEmpty = document.getElementById("clips-empty");
  const clipsBadge = document.getElementById("clips-badge");
  const btnClearChecked = document.getElementById("btn-clear-checked");
  const btnClearAll = document.getElementById("btn-clear-all");
  const clipModal = document.getElementById("clip-modal");
  const clipModalImg = document.getElementById("clip-modal-img");
  const clipModalTitle = document.getElementById("clip-modal-title");
  const btnCloseModal = document.getElementById("btn-close-modal");
  const toastEl = document.getElementById("toast");

  // --- IndexedDB helpers ---
  function openDb() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = (e) => {
        const db = e.target.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: "id" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function dbGetAll() {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).getAll();
      req.onsuccess = () => {
        const list = req.result || [];
        list.sort((a, b) => b.createdAt - a.createdAt);
        resolve(list);
      };
      req.onerror = () => reject(req.error);
    });
  }

  async function dbPut(item) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(item);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  async function dbDelete(id) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).delete(id);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  async function dbClear() {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  // --- Toast ---
  let toastTimer = null;
  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 2400);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // --- Tab switching ---
  function switchTab(tabName) {
    document.querySelectorAll(".tab-panel").forEach((el) => {
      el.classList.toggle("active", el.id === `tab-${tabName}`);
    });
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    if (tabName === "flyers") {
      exitCropMode();
      requestAnimationFrame(() => fitImageToViewer());
    } else if (tabName === "clips") {
      renderClips();
    }
  }

  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // --- Summary rendering ---
  function renderSummary() {
    if (!flyerData) return;
    updatedLabel.textContent = flyerData.date_label || "";

    // Highlights
    highlightsList.innerHTML = "";
    (flyerData.stores || []).forEach((store, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "highlight-row";
      const badgeColor = store.badge_color || "#455a64";
      const badgeLabel = store.badge_label || store.store_name;
      const periodHtml =
        store.period && store.period !== "不明"
          ? `<span class="highlight-period">(${escapeHtml(store.period)})</span>`
          : "";
      const bodyText = store.error
        ? `<span style="color:#b00020">${escapeHtml(store.error)}</span>`
        : `${periodHtml}<strong>${escapeHtml(store.highlight || "情報なし")}</strong>`;
      btn.innerHTML = `
        <span class="store-badge" style="background:${escapeHtml(badgeColor)}">${escapeHtml(badgeLabel)}</span>
        <span class="highlight-text">${bodyText}</span>
      `;
      btn.addEventListener("click", () => {
        activeStoreIdx = idx;
        activePageIdx = 0;
        renderFlyerPills();
        loadCurrentFlyerImage();
        switchTab("flyers");
      });
      highlightsList.appendChild(btn);
    });

    // Category cross-store comparison
    const buckets = {};
    CATEGORY_ORDER.forEach(([k]) => (buckets[k] = []));
    (flyerData.stores || []).forEach((store, sIdx) => {
      (store.summary_items || []).forEach((item) => {
        const cat = buckets[item.category] ? item.category : "日配・食品";
        buckets[cat].push({ store, sIdx, item });
      });
    });

    categoryComparison.innerHTML = "";
    let hasAny = false;
    CATEGORY_ORDER.forEach(([key, label]) => {
      const list = buckets[key];
      if (!list || list.length === 0) return;
      hasAny = true;
      list.sort((a, b) => Number(Boolean(b.item.today_only)) - Number(Boolean(a.item.today_only)));

      const group = document.createElement("div");
      group.className = "cat-group";
      group.innerHTML = `<div class="cat-header">${escapeHtml(label)}</div>`;

      list.forEach(({ store, sIdx, item }) => {
        const row = document.createElement("div");
        row.className = "cat-item";
        const todayHtml = item.today_only ? `<span class="today-pill">🔥今日</span>` : "";
        const noteHtml = item.note ? `<span class="item-note">(${escapeHtml(item.note)})</span>` : "";
        row.innerHTML = `
          <span class="store-badge" style="background:${escapeHtml(store.badge_color || "#455a64")}">${escapeHtml(store.badge_label || store.store_name)}</span>
          <span class="cat-item-name">${todayHtml}${escapeHtml(item.name)}${noteHtml}</span>
          <span class="cat-item-price">${escapeHtml(item.price)}</span>
        `;
        row.addEventListener("click", () => {
          activeStoreIdx = sIdx;
          activePageIdx = 0;
          renderFlyerPills();
          loadCurrentFlyerImage();
          switchTab("flyers");
        });
        group.appendChild(row);
      });
      categoryComparison.appendChild(group);
    });

    if (!hasAny) {
      categoryComparison.innerHTML = `<p style="font-size:13px;color:#6b7280;margin:4px 0;">比較対象の特売品データがありません。</p>`;
    }
  }

  // --- Flyer viewer ---
  function getCurrentStore() {
    if (!flyerData || !flyerData.stores || !flyerData.stores.length) return null;
    return flyerData.stores[activeStoreIdx] || flyerData.stores[0];
  }

  function renderFlyerPills() {
    if (!flyerData) return;
    storePills.innerHTML = "";
    (flyerData.stores || []).forEach((store, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "pill-btn" + (idx === activeStoreIdx ? " active" : "");
      const imgCount = (store.images || []).length;
      btn.textContent = `${store.badge_label || store.store_name}${imgCount ? "" : "(なし)"}`;
      if (idx === activeStoreIdx) {
        btn.style.background = store.badge_color || "#1b8a3e";
      }
      btn.addEventListener("click", () => {
        exitCropMode();
        activeStoreIdx = idx;
        activePageIdx = 0;
        renderFlyerPills();
        loadCurrentFlyerImage();
      });
      storePills.appendChild(btn);
    });

    const store = getCurrentStore();
    pagePills.innerHTML = "";
    if (!store) return;
    storeExtLink.href = store.url || "#";

    const images = store.images || [];
    images.forEach((_, pIdx) => {
      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = "page-btn" + (pIdx === activePageIdx ? " active" : "");
      pBtn.textContent = images.length === 2 ? (pIdx === 0 ? "表面" : "裏面") : `${pIdx + 1}枚目`;
      pBtn.addEventListener("click", () => {
        exitCropMode();
        activePageIdx = pIdx;
        renderFlyerPills();
        loadCurrentFlyerImage();
      });
      pagePills.appendChild(pBtn);
    });
  }

  function loadCurrentFlyerImage() {
    const store = getCurrentStore();
    const images = store && store.images ? store.images : [];
    if (!images.length) {
      viewerImage.removeAttribute("src");
      viewerImage.classList.add("hidden");
      viewerEmpty.classList.remove("hidden");
      btnStartCrop.disabled = true;
      return;
    }
    viewerEmpty.classList.add("hidden");
    viewerImage.classList.remove("hidden");
    btnStartCrop.disabled = false;
    const src = images[activePageIdx] || images[0];
    viewerImage.onload = () => fitImageToViewer();
    viewerImage.src = src;
  }

  function applyTransform() {
    viewerStage.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`;
    const pct = Math.round((scale / Math.max(0.01, minScale)) * 100);
    btnZoomReset.textContent = `${pct}%`;
  }

  function clampTransform() {
    const cw = viewerContainer.clientWidth;
    const ch = viewerContainer.clientHeight;
    const iw = viewerImage.naturalWidth * scale;
    const ih = viewerImage.naturalHeight * scale;

    if (iw <= cw) {
      tx = (cw - iw) / 2;
    } else {
      tx = Math.min(0, Math.max(cw - iw, tx));
    }

    if (ih <= ch) {
      ty = (ch - ih) / 2;
    } else {
      ty = Math.min(0, Math.max(ch - ih, ty));
    }
  }

  function fitImageToViewer() {
    if (!viewerImage.naturalWidth || !viewerImage.naturalHeight) return;
    const cw = viewerContainer.clientWidth;
    const ch = viewerContainer.clientHeight;
    if (!cw || !ch) return;
    minScale = Math.min(cw / viewerImage.naturalWidth, ch / viewerImage.naturalHeight);
    maxScale = Math.max(minScale * 7, 2.5);
    scale = minScale;
    tx = (cw - viewerImage.naturalWidth * scale) / 2;
    ty = (ch - viewerImage.naturalHeight * scale) / 2;
    applyTransform();
  }

  function zoomAt(factor, clientX, clientY) {
    if (!viewerImage.naturalWidth) return;
    const rect = viewerContainer.getBoundingClientRect();
    const px = clientX - rect.left;
    const py = clientY - rect.top;
    const newScale = Math.min(maxScale, Math.max(minScale * 0.9, scale * factor));
    const ratio = newScale / scale;
    tx = px - (px - tx) * ratio;
    ty = py - (py - ty) * ratio;
    scale = newScale;
    clampTransform();
    applyTransform();
  }

  btnZoomIn.addEventListener("click", () => {
    const r = viewerContainer.getBoundingClientRect();
    zoomAt(1.35, r.left + r.width / 2, r.top + r.height / 2);
  });
  btnZoomOut.addEventListener("click", () => {
    const r = viewerContainer.getBoundingClientRect();
    zoomAt(1 / 1.35, r.left + r.width / 2, r.top + r.height / 2);
  });
  btnZoomReset.addEventListener("click", () => fitImageToViewer());

  // Pointer & pinch gestures on viewer
  const pointers = new Map();
  let lastPinchDist = null;
  let lastPan = null;
  let lastTapTime = 0;

  viewerContainer.addEventListener("pointerdown", (e) => {
    if (isCropping) return;
    viewerContainer.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (pointers.size === 1) {
      const now = Date.now();
      if (now - lastTapTime < 280) {
        if (scale > minScale * 1.15) {
          fitImageToViewer();
        } else {
          zoomAt(2.4, e.clientX, e.clientY);
        }
        lastTapTime = 0;
        return;
      }
      lastTapTime = now;
      lastPan = { x: e.clientX, y: e.clientY };
    } else if (pointers.size === 2) {
      const pts = Array.from(pointers.values());
      lastPinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
    }
  });

  viewerContainer.addEventListener("pointermove", (e) => {
    if (isCropping || !pointers.has(e.pointerId)) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (pointers.size === 1 && lastPan) {
      tx += e.clientX - lastPan.x;
      ty += e.clientY - lastPan.y;
      lastPan = { x: e.clientX, y: e.clientY };
      clampTransform();
      applyTransform();
    } else if (pointers.size === 2) {
      const pts = Array.from(pointers.values());
      const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      const midX = (pts[0].x + pts[1].x) / 2;
      const midY = (pts[0].y + pts[1].y) / 2;
      if (lastPinchDist && lastPinchDist > 0) {
        zoomAt(dist / lastPinchDist, midX, midY);
      }
      lastPinchDist = dist;
    }
  });

  function onPointerEnd(e) {
    pointers.delete(e.pointerId);
    if (pointers.size < 2) lastPinchDist = null;
    if (pointers.size === 1) {
      const pt = Array.from(pointers.values())[0];
      lastPan = { x: pt.x, y: pt.y };
    } else {
      lastPan = null;
    }
  }
  viewerContainer.addEventListener("pointerup", onPointerEnd);
  viewerContainer.addEventListener("pointercancel", onPointerEnd);

  viewerContainer.addEventListener(
    "wheel",
    (e) => {
      if (isCropping) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      zoomAt(factor, e.clientX, e.clientY);
    },
    { passive: false }
  );

  // --- Crop Mode ---
  function renderCropBox() {
    cropBox.style.left = `${cropRect.x}px`;
    cropBox.style.top = `${cropRect.y}px`;
    cropBox.style.width = `${cropRect.w}px`;
    cropBox.style.height = `${cropRect.h}px`;
  }

  function enterCropMode() {
    if (!viewerImage.naturalWidth) return;
    isCropping = true;
    const cw = viewerContainer.clientWidth;
    const ch = viewerContainer.clientHeight;
    const padX = Math.round(cw * 0.1);
    const padY = Math.round(ch * 0.12);
    cropRect = {
      x: padX,
      y: padY,
      w: Math.max(80, cw - padX * 2),
      h: Math.max(80, ch - padY * 2),
    };
    renderCropBox();
    cropOverlay.classList.remove("hidden");
    normalActions.classList.add("hidden");
    cropActions.classList.remove("hidden");
  }

  function exitCropMode() {
    isCropping = false;
    cropOverlay.classList.add("hidden");
    cropActions.classList.add("hidden");
    normalActions.classList.remove("hidden");
  }

  btnStartCrop.addEventListener("click", enterCropMode);
  btnCancelCrop.addEventListener("click", exitCropMode);

  // Crop box drag & resize
  let cropDrag = null;
  cropBox.addEventListener("pointerdown", (e) => {
    e.stopPropagation();
    cropBox.setPointerCapture(e.pointerId);
    const handle = e.target.dataset && e.target.dataset.handle ? e.target.dataset.handle : "move";
    cropDrag = {
      handle,
      startX: e.clientX,
      startY: e.clientY,
      orig: { ...cropRect },
    };
  });

  cropBox.addEventListener("pointermove", (e) => {
    if (!cropDrag) return;
    e.stopPropagation();
    const dx = e.clientX - cropDrag.startX;
    const dy = e.clientY - cropDrag.startY;
    const cw = viewerContainer.clientWidth;
    const ch = viewerContainer.clientHeight;
    const minSz = 48;
    const o = cropDrag.orig;
    let { x, y, w, h } = o;

    if (cropDrag.handle === "move") {
      x = Math.min(cw - w, Math.max(0, o.x + dx));
      y = Math.min(ch - h, Math.max(0, o.y + dy));
    } else {
      if (cropDrag.handle.includes("w")) {
        const nx = Math.min(o.x + o.w - minSz, Math.max(0, o.x + dx));
        w = o.w + (o.x - nx);
        x = nx;
      }
      if (cropDrag.handle.includes("e")) {
        w = Math.min(cw - o.x, Math.max(minSz, o.w + dx));
      }
      if (cropDrag.handle.includes("n")) {
        const ny = Math.min(o.y + o.h - minSz, Math.max(0, o.y + dy));
        h = o.h + (o.y - ny);
        y = ny;
      }
      if (cropDrag.handle.includes("s")) {
        h = Math.min(ch - o.y, Math.max(minSz, o.h + dy));
      }
    }
    cropRect = { x, y, w, h };
    renderCropBox();
  });

  cropBox.addEventListener("pointerup", () => (cropDrag = null));
  cropBox.addEventListener("pointercancel", () => (cropDrag = null));

  btnConfirmCrop.addEventListener("click", async () => {
    const store = getCurrentStore();
    if (!store || !viewerImage.naturalWidth) return;

    // Convert viewport cropRect -> original image coordinates
    const sx = Math.max(0, (cropRect.x - tx) / scale);
    const sy = Math.max(0, (cropRect.y - ty) / scale);
    const ex = Math.min(viewerImage.naturalWidth, (cropRect.x + cropRect.w - tx) / scale);
    const ey = Math.min(viewerImage.naturalHeight, (cropRect.y + cropRect.h - ty) / scale);
    const sw = ex - sx;
    const sh = ey - sy;

    if (sw < 16 || sh < 16) {
      showToast("チラシ画像の範囲内を選択してください");
      return;
    }

    const maxOut = 1200;
    const outScale = Math.min(1, maxOut / Math.max(sw, sh));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(sw * outScale));
    canvas.height = Math.max(1, Math.round(sh * outScale));
    const ctx = canvas.getContext("2d");
    ctx.drawImage(viewerImage, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);

    const dataUrl = canvas.toDataURL("image/jpeg", 0.88);
    const newClip = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      storeName: store.store_name,
      badgeLabel: store.badge_label || store.store_name,
      badgeColor: store.badge_color || "#455a64",
      period: store.period || "",
      imageDataUrl: dataUrl,
      memo: "",
      checked: false,
      createdAt: Date.now(),
    };

    try {
      await dbPut(newClip);
      clips.unshift(newClip);
      updateClipsBadge();
      exitCropMode();
      showToast(`✂️ ${newClip.badgeLabel}を切り取りリストに保存しました`);
    } catch (err) {
      console.error("Failed to save clip:", err);
      showToast("保存に失敗しました");
    }
  });

  // --- Clips List rendering ---
  function updateClipsBadge() {
    const uncheckedCount = clips.filter((c) => !c.checked).length;
    if (uncheckedCount > 0) {
      clipsBadge.textContent = String(uncheckedCount);
      clipsBadge.classList.remove("hidden");
    } else {
      clipsBadge.classList.add("hidden");
    }
  }

  function renderClips() {
    // Store filter pills
    const storeMap = new Map();
    clips.forEach((c) => {
      if (!storeMap.has(c.badgeLabel)) {
        storeMap.set(c.badgeLabel, { color: c.badgeColor, count: 0 });
      }
      storeMap.get(c.badgeLabel).count += 1;
    });

    clipStoreFilters.innerHTML = "";
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "pill-btn" + (activeClipFilter === "all" ? " active" : "");
    allBtn.textContent = `すべて (${clips.length})`;
    if (activeClipFilter === "all") allBtn.style.background = "#222";
    allBtn.addEventListener("click", () => {
      activeClipFilter = "all";
      renderClips();
    });
    clipStoreFilters.appendChild(allBtn);

    storeMap.forEach((info, label) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "pill-btn" + (activeClipFilter === label ? " active" : "");
      btn.textContent = `${label} (${info.count})`;
      if (activeClipFilter === label) btn.style.background = info.color;
      btn.addEventListener("click", () => {
        activeClipFilter = label;
        renderClips();
      });
      clipStoreFilters.appendChild(btn);
    });

    const visible =
      activeClipFilter === "all"
        ? clips
        : clips.filter((c) => c.badgeLabel === activeClipFilter);

    clipsList.innerHTML = "";
    if (!visible.length) {
      clipsEmpty.classList.remove("hidden");
      return;
    }
    clipsEmpty.classList.add("hidden");

    visible.forEach((clip) => {
      const card = document.createElement("div");
      card.className = "clip-card" + (clip.checked ? " checked" : "");
      const dateStr = new Date(clip.createdAt).toLocaleDateString("ja-JP", {
        month: "numeric",
        day: "numeric",
      });
      const periodText = clip.period && clip.period !== "不明" ? `・${clip.period}` : "";

      card.innerHTML = `
        <div class="clip-card-head">
          <div class="clip-meta">
            <span class="store-badge" style="background:${escapeHtml(clip.badgeColor)}">${escapeHtml(clip.badgeLabel)}</span>
            <span>${escapeHtml(dateStr + periodText)}</span>
          </div>
          <button class="text-btn danger btn-del-clip" type="button">削除</button>
        </div>
        <div class="clip-thumb-wrap">
          <img class="clip-thumb" src="${clip.imageDataUrl}" alt="${escapeHtml(clip.badgeLabel)} 切り取り" />
        </div>
        <div class="clip-card-foot">
          <input class="clip-memo" type="text" placeholder="メモ（例: 2パック買う）" value="${escapeHtml(clip.memo || "")}" />
          <div class="clip-card-controls">
            <label class="check-label">
              <input type="checkbox" ${clip.checked ? "checked" : ""} />
              <span>買った</span>
            </label>
          </div>
        </div>
      `;

      card.querySelector(".clip-thumb-wrap").addEventListener("click", () => {
        clipModalTitle.textContent = `${clip.badgeLabel}${periodText}`;
        clipModalImg.src = clip.imageDataUrl;
        clipModal.classList.remove("hidden");
      });

      card.querySelector(".btn-del-clip").addEventListener("click", async () => {
        await dbDelete(clip.id);
        clips = clips.filter((c) => c.id !== clip.id);
        updateClipsBadge();
        renderClips();
      });

      const memoInput = card.querySelector(".clip-memo");
      memoInput.addEventListener("change", async () => {
        clip.memo = memoInput.value;
        await dbPut(clip);
      });

      const chk = card.querySelector('input[type="checkbox"]');
      chk.addEventListener("change", async () => {
        clip.checked = chk.checked;
        await dbPut(clip);
        card.classList.toggle("checked", clip.checked);
        updateClipsBadge();
      });

      clipsList.appendChild(card);
    });
  }

  btnClearChecked.addEventListener("click", async () => {
    const targets = clips.filter((c) => c.checked);
    if (!targets.length) {
      showToast("買済の切り取りはありません");
      return;
    }
    for (const c of targets) {
      await dbDelete(c.id);
    }
    clips = clips.filter((c) => !c.checked);
    updateClipsBadge();
    renderClips();
    showToast(`買済 ${targets.length} 件を削除しました`);
  });

  btnClearAll.addEventListener("click", async () => {
    if (!clips.length) return;
    if (!confirm("切り取りリストをすべて削除しますか？")) return;
    await dbClear();
    clips = [];
    activeClipFilter = "all";
    updateClipsBadge();
    renderClips();
    showToast("すべて削除しました");
  });

  btnCloseModal.addEventListener("click", () => clipModal.classList.add("hidden"));
  clipModal.querySelector(".clip-modal-backdrop").addEventListener("click", () => {
    clipModal.classList.add("hidden");
  });

  window.addEventListener("resize", () => {
    if (document.getElementById("tab-flyers").classList.contains("active") && !isCropping) {
      fitImageToViewer();
    }
  });

  // --- Boot ---
  async function init() {
    try {
      clips = await dbGetAll();
      updateClipsBadge();
    } catch (err) {
      console.warn("IndexedDB load error:", err);
    }

    try {
      const resp = await fetch("./data/flyer_data.json", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      flyerData = await resp.json();
      renderSummary();
      renderFlyerPills();
      loadCurrentFlyerImage();
    } catch (err) {
      console.error("Failed to load flyer_data.json:", err);
      updatedLabel.textContent = "読込エラー";
      highlightsList.innerHTML = `<p style="font-size:13px;color:#b00020;">チラシデータの読み込みに失敗しました。</p>`;
    }
  }

  init();
})();
