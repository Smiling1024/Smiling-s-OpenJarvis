/* LifeRebuild Minimalist Dark OS Client */

(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function localISO(d = new Date()) {
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function getLogicalTodayHKT(nowMs = Date.now()) {
    // 02:00 AM Asia/Hong_Kong rollover: subtract 2 hours before formatting HKT calendar date
    const shifted = new Date(nowMs - 2 * 60 * 60 * 1000);
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: "Asia/Hong_Kong",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(shifted);
    const map = {};
    for (const p of parts) {
      if (p.type !== "literal") map[p.type] = p.value;
    }
    return `${map.year}-${map.month}-${map.day}`;
  }

  function shiftISO(iso, delta) {
    const [y, m, d] = iso.split("-").map(Number);
    const dt = new Date(y, m - 1, d);
    dt.setDate(dt.getDate() + delta);
    return localISO(dt);
  }

  function formatFullDate(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString("en-GB", {
      weekday: "long",
      day: "numeric",
      month: "long",
    });
  }

  function startOfWeekMon(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    const dt = new Date(y, m - 1, d);
    const day = (dt.getDay() + 6) % 7; // Mon=0..Sun=6
    dt.setDate(dt.getDate() - day);
    return localISO(dt);
  }

  function esc(str) {
    const div = document.createElement("div");
    div.textContent = str == null ? "" : String(str);
    return div.innerHTML;
  }

  const initialLogicalToday = getLogicalTodayHKT();

  const state = {
    tab: "dashboard",
    planSub: "schedule",
    calMode: "week",
    gymSub: "workouts",
    asstSub: "email",
    moreSub: "wellbeing",
    date: initialLogicalToday,
    logicalToday: initialLogicalToday,
    data: null,
    scheduleRange: { start: "", end: "", by_date: {} },
    sending: false,
    voiceLang: "zh-TW",
    ttsEnabled: localStorage.getItem("lr_tts") === "1",
    recognition: null,
    companionMode: new URLSearchParams(window.location.search).get("companion") === "1",
    companionLastId: 0,
    companionPollTimer: null,
    companionBusy: false,
    epTone: "formal_academic",
    calibratingMonth: "",
    scorecardTimer: null,
    chatRoom: "coach",
    chatCache: { coach: null, reader: null, planner: null },
    syncVersion: "",
    syncTimer: null,
    syncInFlight: false,
  };
  const pendingCreates = new Map();

  function applySyncVersion(ver) {
    const v = String(ver || "").trim();
    if (!v) return;
    if (!state.syncVersion || Number(v) > Number(state.syncVersion)) {
      state.syncVersion = v;
    }
  }

  function toast(msg, delay = 0) {
    setTimeout(() => {
      const el = document.createElement("div");
      el.className = "toast";
      el.textContent = msg;
      $("toast-stack").appendChild(el);
      setTimeout(() => {
        el.style.opacity = "0";
        setTimeout(() => el.remove(), 200);
      }, 2800);
    }, delay);
  }

  function showGate(show) {
    document.body.classList.toggle("app-locked", !!show);
    $("login-gate").classList.toggle("hidden", !show);
    if (show) {
      refreshPasskeyStatus();
      setTimeout(() => {
        if ($("faceid-wrap")?.style.display === "none") $("login-password")?.focus();
      }, 120);
    }
  }

  function b64uToBuf(b64u) {
    const pad = "=".repeat((4 - (b64u.length % 4)) % 4);
    const bin = atob((b64u + pad).replace(/-/g, "+").replace(/_/g, "/"));
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function bufToB64u(buf) {
    const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  }

  async function refreshPasskeyStatus() {
    const wrap = $("faceid-wrap");
    if (!wrap) return;
    if (!window.PublicKeyCredential) {
      wrap.style.display = "none";
      return;
    }
    try {
      const res = await fetch("/api/auth/webauthn/status", { credentials: "same-origin" });
      if (!res.ok) { wrap.style.display = "none"; return; }
      const st = await res.json();
      wrap.style.display = st.has_passkey ? "block" : "none";
    } catch (_) {
      wrap.style.display = "none";
    }
  }

  function renderPasskeyList(creds) {
    const rows = Array.isArray(creds) ? creds : [];
    const html = rows.length
      ? rows.map((c) => `
        <div class="plan-row" style="padding:8px 10px;">
          <div style="flex:1;min-width:0;">
            <div style="font-size:0.84rem;font-weight:500;">${esc(c.device_label || "Face ID / Passkey")}</div>
            <div class="card-sub tabular">Added ${esc((c.created_at || "").slice(0, 10))} · Uses: ${Number(c.sign_count || 0)}</div>
          </div>
          <button class="icon-btn del-passkey-btn" type="button" data-cred-id="${Number(c.id)}" title="Remove Passkey" aria-label="Remove Passkey">×</button>
        </div>`).join("")
      : `<div class="card-sub" style="padding:6px 0;">No Face ID / Passkey registered yet. Tap above on your iPhone/iPad to link biometrics.</div>`;
    ["settings-passkey-list", "more-passkey-list"].forEach((id) => {
      const el = $(id);
      if (el) el.innerHTML = html;
    });
  }

  async function loadPasskeys() {
    try {
      const d = await api("/api/auth/webauthn/credentials");
      renderPasskeyList(d.credentials || []);
      await refreshPasskeyStatus();
    } catch (_) {}
  }

  async function registerBiometricPasskey() {
    if (!window.PublicKeyCredential || !navigator.credentials?.create) {
      toast("WebAuthn Passkeys require HTTPS or Safari on iOS/iPadOS");
      return;
    }
    try {
      const opts = await api("/api/auth/webauthn/register/options", { method: "POST", body: JSON.stringify({}) });
      const pk = opts.publicKey;
      const publicKey = {
        ...pk,
        challenge: b64uToBuf(pk.challenge),
        user: { ...pk.user, id: b64uToBuf(pk.user.id) },
        excludeCredentials: (pk.excludeCredentials || []).map((c) => ({ ...c, id: b64uToBuf(c.id) })),
      };
      const cred = await navigator.credentials.create({ publicKey });
      if (!cred) throw new Error("Passkey creation cancelled");
      const resp = cred.response;
      const spki = typeof resp.getPublicKey === "function" ? resp.getPublicKey() : null;
      const alg = typeof resp.getPublicKeyAlgorithm === "function" ? resp.getPublicKeyAlgorithm() : -7;
      const ua = navigator.userAgent || "";
      const deviceLabel = /iPad/.test(ua) ? "iPad Face ID / Touch ID" : /iPhone/.test(ua) ? "iPhone Face ID / Touch ID" : /Mac/.test(ua) ? "Mac Touch ID" : "Device Passkey";
      const saved = await api("/api/auth/webauthn/register/verify", {
        method: "POST",
        body: JSON.stringify({
          challenge_token: opts.challenge_token,
          credential_id: cred.id || bufToB64u(cred.rawId),
          client_data_json: bufToB64u(resp.clientDataJSON),
          attestation_object: resp.attestationObject ? bufToB64u(resp.attestationObject) : "",
          public_key_spki: spki ? bufToB64u(spki) : "",
          alg,
          device_label: deviceLabel,
        }),
      });
      renderPasskeyList(saved.credentials || []);
      await refreshPasskeyStatus();
      toast("Face ID / Touch ID Passkey registered ✓");
    } catch (err) {
      if (err?.name === "NotAllowedError") toast("Biometric registration cancelled");
      else toast(`Passkey error: ${err.message || "Failed"}`);
    }
  }

  async function unlockWithPasskey(onUnlocked) {
    if (!window.PublicKeyCredential || !navigator.credentials?.get) {
      toast("Face ID / Passkey not supported in this browser");
      return;
    }
    const errEl = $("login-error");
    if (errEl) errEl.textContent = "";
    try {
      const optRes = await fetch("/api/auth/webauthn/login/options", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!optRes.ok) {
        const j = await optRes.json().catch(() => ({}));
        throw new Error(j.detail || "No Passkey registered yet");
      }
      const opts = await optRes.json();
      const pk = opts.publicKey;
      const publicKey = {
        ...pk,
        challenge: b64uToBuf(pk.challenge),
        allowCredentials: (pk.allowCredentials || []).map((c) => ({ ...c, id: b64uToBuf(c.id) })),
      };
      const assertion = await navigator.credentials.get({ publicKey });
      if (!assertion) throw new Error("Biometric unlock cancelled");
      const resp = assertion.response;
      const verRes = await fetch("/api/auth/webauthn/login/verify", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          challenge_token: opts.challenge_token,
          credential_id: assertion.id || bufToB64u(assertion.rawId),
          authenticator_data: bufToB64u(resp.authenticatorData),
          client_data_json: bufToB64u(resp.clientDataJSON),
          signature: bufToB64u(resp.signature),
        }),
      });
      if (!verRes.ok) {
        const j = await verRes.json().catch(() => ({}));
        throw new Error(j.detail || "Biometric verification failed");
      }
      try { if (navigator.vibrate) navigator.vibrate(15); } catch (_) {}
      await onUnlocked();
    } catch (err) {
      if (errEl) {
        errEl.textContent = err?.name === "NotAllowedError" ? "Face ID cancelled — use password or try again." : (err.message || "Face ID failed");
      }
    }
  }

  function triggerMissionPop(btnSelector) {
    try {
      if (navigator.vibrate) navigator.vibrate(15);
    } catch (_) {}
    requestAnimationFrame(() => {
      document.querySelectorAll(btnSelector).forEach((btn) => {
        const row = btn.closest(".plan-row, .habit-item, .radar-item") || btn;
        row.classList.remove("mission-pop");
        void row.offsetWidth;
        row.classList.add("mission-pop");
        setTimeout(() => row.classList.remove("mission-pop"), 420);
      });
    });
  }

  function scheduleScorecardRefresh() {
    clearTimeout(state.scorecardTimer);
    state.scorecardTimer = setTimeout(() => {
      refreshMonthlyScorecard();
    }, 260);
  }

  async function refreshMonthlyScorecard() {
    if (!state.data) return;
    try {
      const res = await fetch(`/api/monthly-scorecard?date=${encodeURIComponent(state.date)}`, { credentials: "same-origin" });
      if (!res.ok) return;
      const d = await res.json();
      if (state.data) {
        if (d.monthly_benchmark) state.data.monthly_benchmark = d.monthly_benchmark;
        if (d.monthly_scorecard) state.data.monthly_scorecard = d.monthly_scorecard;
        renderMonthlyReview(state.data);
      }
    } catch (_) {}
  }

  async function ensureMonthCalibrated(dateStr) {
    const mKey = (dateStr || state.date || "").slice(0, 7);
    if (!mKey || (state.data?.monthly_benchmark && state.data.monthly_benchmark.month === mKey)) return;
    if (state.calibratingMonth === mKey) return;
    state.calibratingMonth = mKey;
    if (state.data) renderMonthlyReview(state.data);
    try {
      const res = await fetch(`/api/monthly-benchmarks/calibrate?date=${encodeURIComponent(dateStr || state.date)}`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
      });
      if (res.ok) {
        const d = await res.json();
        if (state.data) {
          state.data.monthly_benchmark = d.monthly_benchmark;
          state.data.monthly_scorecard = d.monthly_scorecard;
          renderMonthlyReview(state.data);
        }
        toast(`Jarvis locked ${mKey} A-grade benchmarks 🔒`);
      }
    } catch (_) {
    } finally {
      state.calibratingMonth = "";
      if (state.data) renderMonthlyReview(state.data);
    }
  }

  async function api(url, opts = {}) {
    const method = (opts.method || "GET").toUpperCase();
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const hdrVer = res.headers.get("X-Sync-Version");
    if (hdrVer) applySyncVersion(hdrVer);
    if (res.status === 401 && !url.startsWith("/api/auth/")) {
      stopRealtimeSync();
      showGate(true);
      throw new Error("Authentication required");
    }
    if (!res.ok) {
      let msg = `Request failed (${res.status})`;
      try {
        const j = await res.json();
        if (j.detail) msg = j.detail;
      } catch (_) {}
      throw new Error(msg);
    }
    const data = await res.json();
    if (data && data.sync_version) applySyncVersion(data.sync_version);
    if (data && data.today && data.today.sync_version) applySyncVersion(data.today.sync_version);
    if (
      method !== "GET" &&
      /^\/api\/(habits|study|practice|workouts|nutrition|water|checkin|finance|coach|rest-mode|goals)/.test(url)
    ) {
      scheduleScorecardRefresh();
    }
    return data;
  }

  function speak(text) {
    if (!state.ttsEnabled || !("speechSynthesis" in window) || !text) return;
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = /[\u4e00-\u9fff]/.test(text) ? "zh-TW" : "en-US";
      window.speechSynthesis.speak(u);
    } catch (_) {}
  }

  /* ---- Navigation & Horizontal Swipe ---- */
  const TAB_ORDER = ["dashboard", "plan", "gym", "assistant", "finance", "more"];

  function switchTab(tab, swipeDir = "") {
    if (!TAB_ORDER.includes(tab)) return;
    const prevIdx = TAB_ORDER.indexOf(state.tab);
    const nextIdx = TAB_ORDER.indexOf(tab);
    let dirClass = "";
    if (swipeDir === "left") dirClass = "slide-from-right";
    else if (swipeDir === "right") dirClass = "slide-from-left";
    else if (prevIdx !== -1 && nextIdx !== -1 && prevIdx !== nextIdx) {
      dirClass = nextIdx > prevIdx ? "slide-from-right" : "slide-from-left";
    }
    state.tab = tab;
    const sectionId = tab === "gym" ? "tab-gym" : tab === "assistant" ? "tab-assistant" : `view-${tab}`;
    document.querySelectorAll("[data-tab]").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.remove("active", "slide-from-right", "slide-from-left");
      if (v.id === sectionId) {
        void v.offsetWidth;
        v.classList.add("active");
        if (dirClass) v.classList.add(dirClass);
      }
    });
    if (tab === "plan" && state.planSub === "schedule") loadScheduleRange();
    if (tab === "more" && state.moreSub === "review") refreshMonthlyScorecard();
  }
  const setTab = switchTab;

  function setPlanSub(sub) {
    state.planSub = sub;
    document.querySelectorAll("[data-plan-sub]").forEach((b) => b.classList.toggle("active", b.dataset.planSub === sub));
    document.querySelectorAll(".plan-sub").forEach((s) => (s.style.display = s.id === `sub-${sub}` ? "block" : "none"));
    if (sub === "schedule") loadScheduleRange();
  }

  function setGymSub(sub) {
    state.gymSub = sub;
    document.querySelectorAll("[data-gym-sub]").forEach((b) => b.classList.toggle("active", b.dataset.gymSub === sub));
    document.querySelectorAll(".gym-sub").forEach((s) => (s.style.display = s.id === `gym-${sub}` ? "block" : "none"));
  }

  function setAssistantSub(sub) {
    state.asstSub = sub;
    document.querySelectorAll("[data-asst-sub]").forEach((b) => b.classList.toggle("active", b.dataset.asstSub === sub));
    document.querySelectorAll(".asst-sub").forEach((s) => (s.style.display = s.id === `asst-${sub}` ? "block" : "none"));
  }

  function setMoreSub(sub) {
    state.moreSub = sub;
    document.querySelectorAll("[data-more-sub]").forEach((b) => b.classList.toggle("active", b.dataset.moreSub === sub));
    document.querySelectorAll(".more-sub").forEach((s) => (s.style.display = s.id === `more-${sub}` ? "block" : "none"));
    if (sub === "review") {
      if (state.data && !state.data.monthly_benchmark) ensureMonthCalibrated(state.date);
      else refreshMonthlyScorecard();
    }
  }

  const LOG_CAT_META = {
    gym: { label: "Gym", tab: "gym", gymSub: "workouts", focusId: "wo-ex", prompt: "Routine checked! Let's log your training volume…" },
    nutrition: { label: "Nutrition", tab: "gym", gymSub: "macros", focusId: "nut-name", prompt: "Routine checked! Let's log your nutrition & water…" },
    sleep: { label: "Sleep", moreSub: "wellbeing", focusId: "ci-sleep-h", prompt: "Routine checked! Let's log your sleep hours & quality…" },
    mood: { label: "Mood", moreSub: "wellbeing", focusId: "ci-journal", prompt: "Routine checked! Let's log your mood & reflection…" },
    study: { label: "Study", moreSub: "practice", focusId: "st-subj", prompt: "Routine checked! Let's log your study session…" },
    practice: { label: "Practice", moreSub: "practice", focusId: "pr-val", prompt: "Routine checked! Let's log your skill practice…" },
    finance: { label: "Finance", tab: "finance", focusId: "fin-amount", prompt: "Routine checked! Let's log your finance entry…" },
  };

  function inferLogCategory(title) {
    const t = String(title || "").trim().toLowerCase();
    if (!t) return "none";
    if (/gym|workout|strength|lift|ppl|squat|bench|deadlift|健身|重訓|訓練|舉重/.test(t)) return "gym";
    if (/nutrition|diet|protein|macro|calor|meal|water|hydrat|drink|飲食|蛋白質|喝水|飲水|熱量/.test(t)) return "nutrition";
    if (/sleep|bed|screen-free|zero screens|nap|睡眠|睡覺|早睡|睡前/.test(t)) return "sleep";
    if (/mood|reflect|journal|meditat|mindful|gratitude|心情|反思|日記|冥想/.test(t)) return "mood";
    if (/study|exam|lecture|course|homework|coding|algorithm|學習|讀書|複習|課程/.test(t)) return "study";
    if (/practice|skill|guitar|piano|basketball|language|drill|練習|技能|彈琴|吉他/.test(t)) return "practice";
    if (/finance|budget|expense|spend|saving|money|invest|理財|記帳|開銷|儲蓄|預算|花費/.test(t)) return "finance";
    return "none";
  }

  function navigateToLogCategory(cat, habitTitle = "") {
    const cfg = LOG_CAT_META[cat];
    if (!cfg) return;
    toast(cfg.prompt);
    setTimeout(() => {
      if (cfg.tab === "gym") {
        switchTab("gym");
        if (cfg.gymSub) setGymSub(cfg.gymSub);
      } else if (cfg.tab) {
        switchTab(cfg.tab);
      } else {
        switchTab("more");
        setMoreSub(cfg.moreSub);
      }
      const target = $(cfg.focusId);
      if (!target) return;
      const card = target.closest(".card");
      (card || target).scrollIntoView({ behavior: "smooth", block: "center" });
      if (card) {
        card.classList.remove("focus-flash");
        void card.offsetWidth;
        card.classList.add("focus-flash");
      }
      setTimeout(() => {
        try { target.focus({ preventScroll: true }); } catch (_) {}
      }, 150);
    }, 90);
  }

  /* ---- Loaders ---- */
  async function loadHealth() {
    try {
      const d = await api("/api/health");
      const m = (d.openjarvis?.model || "").split("/").pop() || "OpenJarvis";
      $("coach-status").textContent = `${m} · Voice Mic · TTS · Auto-Schedule`;
    } catch (_) {}
  }

  function persistLocalState(data) {
    if (!data) return;
    try {
      const key = `lr_snapshot_${data.date || state.date}`;
      localStorage.setItem(key, JSON.stringify(data));
    } catch (_) {}
  }

  function recomputeLocalFinance(data) {
    if (!data?.finance) return data;
    const fin = data.finance;
    const txs = fin.transactions || [];
    const ds = data.date || state.date;
    const monthKey = ds.slice(0, 7);

    let totalInc = 0, totalExp = 0, totalSav = 0;
    let mInc = 0, mExp = 0, mSav = 0, dExp = 0;
    const bdMap = new Map();
    const dailyMap = new Map();

    for (const t of txs) {
      const amt = Number(t.amount || 0);
      const tDate = String(t.date || "");
      const inMonth = tDate.slice(0, 7) === monthKey;
      if (t.tx_type === "income") {
        totalInc += amt;
        if (inMonth) mInc += amt;
      } else if (t.tx_type === "savings") {
        totalSav += amt;
        if (inMonth) mSav += amt;
      } else {
        totalExp += amt;
        if (inMonth) {
          mExp += amt;
          const cname = t.category_name || "Other";
          const cur = bdMap.get(cname) || { category_name: cname, color: t.category_color || "#7A98B3", amount: 0 };
          cur.amount += amt;
          bdMap.set(cname, cur);
        }
        if (tDate === ds) dExp += amt;
      }
      if (tDate) {
        const dRec = dailyMap.get(tDate) || { exp: 0, inc: 0 };
        if (t.tx_type === "expense") dRec.exp += amt;
        else if (t.tx_type === "income") dRec.inc += amt;
        dailyMap.set(tDate, dRec);
      }
    }

    const round2 = (v) => Math.round(v * 100) / 100;
    fin.summary = {
      ...(fin.summary || {}),
      month: monthKey,
      current_balance: round2(totalInc - totalExp - totalSav),
      total_income: round2(totalInc),
      total_expense: round2(totalExp),
      total_saved: round2(totalSav),
      month_income: round2(mInc),
      month_expense: round2(mExp),
      month_savings: round2(mSav),
      today_expense: round2(dExp),
    };

    const mExpTotal = Array.from(bdMap.values()).reduce((a, b) => a + b.amount, 0);
    fin.expense_breakdown = Array.from(bdMap.values())
      .sort((a, b) => b.amount - a.amount)
      .map((item) => ({
        ...item,
        amount: round2(item.amount),
        pct: mExpTotal > 0 ? Math.round((item.amount / mExpTotal) * 1000) / 10 : 0,
      }));

    const daily14 = [];
    for (let i = 13; i >= 0; i--) {
      const dStr = shiftISO(ds, -i);
      const rec = dailyMap.get(dStr) || { exp: 0, inc: 0 };
      daily14.push({
        date: dStr,
        label: dStr.slice(5).replace("-", "/"),
        expense: round2(rec.exp),
        income: round2(rec.inc),
      });
    }
    fin.daily_spending_14d = daily14;
    return data;
  }

  async function loadSnapshot() {
    const data = await api(`/api/today?date=${encodeURIComponent(state.date)}`);
    state.data = data;
    if (data?.sync_version) applySyncVersion(data.sync_version);
    persistLocalState(data);
    renderAll(data);
  }

  async function checkSyncVersion() {
    if (document.body.classList.contains("app-locked")) return;
    if (document.visibilityState !== "visible") return;
    if (state.syncInFlight || state.sending || pendingCreates.size > 0) return;
    try {
      const res = await fetch("/api/sync-version", { credentials: "same-origin" });
      if (res.status === 401) {
        stopRealtimeSync();
        showGate(true);
        return;
      }
      if (!res.ok) return;
      const d = await res.json();
      const serverVer = String(d?.version || "").trim();
      if (!serverVer) return;
      if (!state.syncVersion) {
        state.syncVersion = serverVer;
        return;
      }
      if (Number(serverVer) > Number(state.syncVersion)) {
        state.syncInFlight = true;
        try {
          state.chatCache = { coach: null, reader: null, planner: null };
          const drawerOpen = $("coach-drawer")?.classList.contains("open");
          await Promise.all([
            loadSnapshot(),
            drawerOpen ? loadChat(state.chatRoom) : Promise.resolve(),
          ]);
          applySyncVersion(serverVer);
        } finally {
          state.syncInFlight = false;
        }
      }
    } catch (_) {
      state.syncInFlight = false;
    }
  }

  async function checkLogicalDayRollover() {
    if (document.body.classList.contains("app-locked")) return;
    const latestToday = getLogicalTodayHKT();
    if (!state.logicalToday) {
      state.logicalToday = latestToday;
      return;
    }
    if (latestToday !== state.logicalToday) {
      const wasFollowingToday = state.date === state.logicalToday;
      state.logicalToday = latestToday;
      if (wasFollowingToday) {
        state.date = latestToday;
      }
      state.chatCache = { coach: null, reader: null, planner: null };
      if (!state.syncInFlight) {
        state.syncInFlight = true;
        try {
          const drawerOpen = $("coach-drawer")?.classList.contains("open");
          await Promise.all([
            loadSnapshot(),
            drawerOpen ? loadChat(state.chatRoom) : Promise.resolve(),
            state.tab === "plan" && state.planSub === "schedule" ? loadScheduleRange() : Promise.resolve(),
          ]);
          toast(`已切換至新的一天 (${latestToday})`);
        } catch (_) {
          // ignore transient offline errors during rollover
        } finally {
          state.syncInFlight = false;
        }
      }
    }
  }

  function startRealtimeSync() {
    stopRealtimeSync();
    state.syncTimer = setInterval(checkSyncVersion, 2000);
    state.rolloverTimer = setInterval(checkLogicalDayRollover, 30000);
  }

  function stopRealtimeSync() {
    if (state.syncTimer) {
      clearInterval(state.syncTimer);
      state.syncTimer = null;
    }
    if (state.rolloverTimer) {
      clearInterval(state.rolloverTimer);
      state.rolloverTimer = null;
    }
  }

  async function loadScheduleRange() {
    let start, end;
    if (state.calMode === "day") {
      start = state.date;
      end = state.date;
    } else if (state.calMode === "week") {
      start = startOfWeekMon(state.date);
      end = shiftISO(start, 6);
    } else {
      const [y, m] = state.date.split("-").map(Number);
      const first = localISO(new Date(y, m - 1, 1));
      const last = localISO(new Date(y, m, 0));
      start = startOfWeekMon(first);
      const endWeekStart = startOfWeekMon(last);
      end = shiftISO(endWeekStart, 6);
    }
    const res = await api(`/api/schedule?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`);
    state.scheduleRange = res;
    renderSchedule();
  }

  const CHAT_ROOM_META = {
    coach: {
      title: "Jarvis Coach",
      welcome: "Coach Room ready. Log workouts, meals, water, sleep, or ask about habits & lapse lessons in EN or 繁中.",
      placeholder: "Log habits, gym, food, or ask Coach…",
      pills: [
        { id: "open-quicklog-btn", label: "+ Quick Log", action: "quicklog" },
        { label: "Multi-log EN", prompt: "Feeling energy 8/10 after 7.5h sleep, finished morning routine, and ate 600 kcal lunch" },
        { label: "繁中快速記錄", prompt: "剛喝了500ml水，練完胸推3組10下60公斤" },
        { label: "Check streak advice", prompt: "Analyze my current habit streaks and tell me where I need to tighten consistency." },
      ],
    },
    reader: {
      title: "Jarvis Reader",
      welcome: "Reader Room ready. Share any webpage via Safari Companion or paste text/questions to summarize, translate, or extract insights.",
      placeholder: "Ask about the shared webpage, summarize, or translate…",
      pills: [
        { label: "Summarize page", prompt: "Summarize the shared page and give 3 personalized takeaways based on my current goals and energy." },
        { label: "翻譯重點 (繁中)", prompt: "請用繁體中文條列翻譯並整理這頁的重點與對我有用的行動建議。" },
        { label: "Turn into task", prompt: "Convert the most important action item from this page into a scheduled task for today." },
      ],
    },
    planner: {
      title: "Jarvis Planner",
      welcome: "Planner Room ready. Plan your Day, Week, Month, Quarter, or Year and auto-insert dated time-blocks directly into Plan.",
      placeholder: "Plan my day/week, reprioritize deadlines, or break down goals…",
      pills: [
        { label: "Plan my day", prompt: "Plan my day with realistic time blocks based on my pending tasks and energy." },
        { label: "Plan my week", prompt: "Plan my week around gym and study with specific dates and times" },
        { label: "Reprioritize deadlines", prompt: "Review my Priority Radar deadlines and schedule urgent prep blocks this week." },
      ],
    },
  };

  function renderChatRoomUI() {
    const room = state.chatRoom || "coach";
    const meta = CHAT_ROOM_META[room] || CHAT_ROOM_META.coach;
    document.querySelectorAll("[data-chat-room]").forEach((b) => b.classList.toggle("active", b.dataset.chatRoom === room));
    if ($("coach-sheet-title")) $("coach-sheet-title").textContent = meta.title;
    if ($("coach-input")) $("coach-input").placeholder = meta.placeholder;
    const banner = $("companion-live-banner");
    if (banner) {
      if (room === "reader" && state.data?.latest_companion) {
        banner.style.display = "flex";
      } else if (room !== "reader") {
        banner.style.display = "none";
      }
    }
    const pillsWrap = $("coach-room-pills");
    if (pillsWrap) {
      pillsWrap.innerHTML = meta.pills
        .map((p) =>
          p.action === "quicklog"
            ? `<button id="open-quicklog-btn" class="pill" type="button" data-open-quicklog="1">${esc(p.label)}</button>`
            : `<button class="pill" type="button" data-coach-prompt="${esc(p.prompt)}">${esc(p.label)}</button>`
        )
        .join("");
    }
  }

  function renderChatMessages(msgs, room = state.chatRoom) {
    const box = $("coach-messages");
    if (!box) return;
    box.innerHTML = "";
    const meta = CHAT_ROOM_META[room] || CHAT_ROOM_META.coach;
    if (!msgs || !msgs.length) {
      appendMsg({ role: "assistant", content: meta.welcome });
    } else {
      msgs.forEach(appendMsg);
    }
  }

  async function loadChat(room = state.chatRoom) {
    const r = CHAT_ROOM_META[room] ? room : "coach";
    renderChatRoomUI();
    if (state.chatCache[r] !== null) {
      renderChatMessages(state.chatCache[r], r);
    }
    const res = await api(`/api/chat?date=${encodeURIComponent(state.date)}&room=${encodeURIComponent(r)}`);
    const msgs = res.messages || [];
    state.chatCache[r] = msgs;
    if (state.chatRoom === r) {
      renderChatMessages(msgs, r);
    }
  }

  async function setChatRoom(room) {
    const r = CHAT_ROOM_META[room] ? room : "coach";
    state.chatRoom = r;
    renderChatRoomUI();
    await loadChat(r);
  }

  function appendMsg(msg) {
    const box = $("coach-messages");
    const el = document.createElement("div");
    el.className = `msg msg-${msg.role === "user" ? "user" : "assistant"}`;
    const chips = (msg.actions || []).length
      ? `<div style="display:flex;flex-wrap:wrap;gap:4px;">${msg.actions.map((a) => `<span class="badge badge-accent">✓ ${esc(a.label)}</span>`).join("")}</div>`
      : "";
    const imgHtml =
      msg.image_data && String(msg.image_data).startsWith("data:image/")
        ? `<img class="msg-img" src="${msg.image_data}" alt="Attached screenshot">`
        : "";
    el.innerHTML = `<div class="msg-bubble">${imgHtml}${esc(msg.content)}</div>${msg.role === "assistant" ? chips : ""}`;
    box.appendChild(el);
    box.scrollTop = box.scrollHeight;
  }

  /* ---- Optimistic UI & Targeted Section Patchers ---- */
  function cloneData(d) {
    return d ? JSON.parse(JSON.stringify(d)) : null;
  }

  function computeGrade(score) {
    const s = Math.max(0, Math.min(100, Number(score || 0)));
    if (s >= 97) return "A+";
    if (s >= 93) return "A";
    if (s >= 90) return "A-";
    if (s >= 87) return "B+";
    if (s >= 83) return "B";
    if (s >= 80) return "B-";
    if (s >= 77) return "C+";
    if (s >= 73) return "C";
    if (s >= 70) return "C-";
    if (s >= 60) return "D";
    return "F";
  }

  function habitAppliesToday(rec, isoDate) {
    const r = String(rec || "daily").trim().toLowerCase();
    if (!r || r === "daily") return true;
    const [y, m, d] = isoDate.split("-").map(Number);
    const wd = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"][new Date(y, m - 1, d).getDay()];
    return r.split(",").map((x) => x.trim().slice(0, 3)).includes(wd);
  }

  function computeTaskUrgencyLocal(t, anchorISO) {
    const completed = !!t.completed;
    const imp = Math.max(1, Math.min(10, Number(t.importance || 5)));
    const prog = completed ? 100 : Math.max(0, Math.min(100, Number(t.progress_pct || 0)));
    const dl = (t.deadline_date || "").trim() || t.date || anchorISO;
    const d1 = new Date(dl + "T00:00:00");
    const d0 = new Date(anchorISO + "T00:00:00");
    const daysLeft = isNaN(d1) || isNaN(d0) ? 7 : Math.round((d1 - d0) / 86400000);
    let urgency = 0;
    if (!completed && prog < 100) {
      const boost = daysLeft <= 0 ? 4.8 : daysLeft === 1 ? 4.2 : daysLeft <= 3 ? 3.8 : daysLeft <= 7 ? 2.2 : daysLeft <= 14 ? 1.0 : 0.0;
      urgency = Math.min(10, Math.round((imp + boost * ((100 - prog) / 100)) * 10) / 10);
    }
    const tier = urgency >= 8 ? "critical" : urgency >= 5 ? "medium" : "low";
    return { ...t, completed, importance: imp, progress_pct: prog, deadline_date: dl, days_left: daysLeft, urgency_score: urgency, urgency_tier: tier };
  }

  function recomputeLocalSummary(data) {
    if (!data) return data;
    const ds = data.date || state.date;
    const settings = data.settings || {};
    const tasks = data.tasks || [];
    const habits = data.habits || [];
    habits.forEach((h) => {
      h.scheduled_today = habitAppliesToday(h.recurrence, ds);
    });
    const scheduled = habits.filter((h) => h.scheduled_today);
    data.scheduled_routines = scheduled;

    const nutrition = data.nutrition || [];
    const water = data.water || [];
    const workouts = data.workouts || [];
    const studyLogs = data.study_logs || [];
    const practiceLogs = data.practice_logs || [];

    const tierWeight = (h) => {
      const t = h.tier_achieved != null ? Number(h.tier_achieved) : (h.log_mode === "bare_minimum" ? 0 : 1);
      if (t <= 0) return 0.60;
      if (t === 1) return 1.00;
      if (t === 2) return 1.20;
      return 1.40;
    };
    const tasksDone = tasks.filter((t) => t.completed).length;
    const habitsDone = scheduled.filter((h) => h.completed).length;
    const habitsTotal = scheduled.length;
    const habitPoints = scheduled.reduce((acc, h) => acc + (h.completed ? tierWeight(h) : 0), 0);
    const totalCal = nutrition.reduce((a, n) => a + Number(n.calories || 0), 0);
    const totalP = Math.round(nutrition.reduce((a, n) => a + Number(n.protein_g || 0), 0) * 10) / 10;
    const totalC = Math.round(nutrition.reduce((a, n) => a + Number(n.carbs_g || 0), 0) * 10) / 10;
    const totalF = Math.round(nutrition.reduce((a, n) => a + Number(n.fat_g || 0), 0) * 10) / 10;
    const totalWater = water.reduce((a, w) => a + Number(w.amount_ml || 0), 0);
    const totalVol = Math.round(workouts.reduce((a, w) => a + Number(w.sets || 0) * Number(w.reps || 0) * Number(w.weight_kg || 0), 0) * 10) / 10;
    const totalSets = workouts.reduce((a, w) => a + Number(w.sets || 0), 0);

    const calGoal = Math.max(1, Number(settings.calorie_goal || 2100));
    const waterGoal = Math.max(1, Number(settings.water_goal_ml || 2500));
    const woGoal = Math.max(1, Number(settings.workout_goal_volume || 4500) * 0.4);
    const taskRatio = tasks.length ? tasksDone / tasks.length : 1.0;
    const habitRatio = habitsTotal ? Math.min(1.25, habitPoints / habitsTotal) : 1.0;
    const waterRatio = Math.min(1.0, totalWater / waterGoal);
    const calRatio = Math.min(1.0, totalCal / calGoal);
    const nutScore = totalCal <= calGoal * 1.15 ? calRatio : Math.max(0.5, 1.0 - (totalCal - calGoal * 1.15) / 1000);
    const woRatio = workouts.length ? Math.min(1.0, totalVol / woGoal) : 0.0;
    const healthScore = waterRatio * 0.35 + nutScore * 0.35 + woRatio * 0.30;
    const lifeScore = Math.min(100, Math.round(habitRatio * 40 + taskRatio * 30 + healthScore * 30));

    data.summary = {
      ...(data.summary || {}),
      life_score: lifeScore,
      letter_grade: data.rest_mode?.active ? "REST" : computeGrade(lifeScore),
      tasks_done: tasksDone,
      tasks_total: tasks.length,
      habits_done: habitsDone,
      habits_total: habitsTotal,
      calories: totalCal,
      protein_g: totalP,
      carbs_g: totalC,
      fat_g: totalF,
      water_ml: totalWater,
      workout_volume_kg: totalVol,
      workout_sets: totalSets,
      study_min: studyLogs.reduce((a, s) => a + Number(s.duration_min || 0), 0),
      practice_min: practiceLogs.reduce((a, p) => a + Number(p.duration_min || 0), 0),
    };
    return data;
  }

  function patchTasksUI(data) {
    recomputeLocalSummary(data);
    persistLocalState(data);
    renderEmergencyRadar(data);
    renderDashboard(data);
    renderPlanTasks(data);
    if (state.tab === "plan" && state.planSub === "schedule") {
      if (!state.scheduleRange.by_date) state.scheduleRange.by_date = {};
      state.scheduleRange.by_date[data.date] = data.tasks || [];
      renderSchedule();
    }
  }

  function patchHabitsUI(data) {
    recomputeLocalSummary(data);
    persistLocalState(data);
    renderRoutines(data);
    renderDashboard(data);
  }

  function patchHealthUI(data, refreshProgression = false) {
    recomputeLocalSummary(data);
    persistLocalState(data);
    renderMoreHealth(data, !refreshProgression);
    renderDashboard(data);
  }

  function patchStudyPracticeUI(data, refreshProgression = false) {
    recomputeLocalSummary(data);
    persistLocalState(data);
    renderPracticeAndStudy(data, !refreshProgression);
    renderDashboard(data);
  }

  function patchWellbeingUI(data) {
    persistLocalState(data);
    renderMoreWellbeing(data);
    renderDashboard(data);
  }

  function patchGoalsUI(data) {
    persistLocalState(data);
    renderGoals(data);
  }

  function patchFinanceUI(data) {
    recomputeLocalFinance(data);
    persistLocalState(data);
    renderFinance(data);
  }

  /* ---- Renderers ---- */
  function renderAll(data) {
    renderRestBanner(data);
    renderEmergencyRadar(data);
    renderDashboard(data);
    renderPlanTasks(data);
    renderRoutines(data);
    renderGoals(data);
    renderMoreHealth(data, false);
    renderPracticeAndStudy(data, false);
    renderMoreWellbeing(data);
    renderCopilot(data);
    renderMonthlyReview(data);
    renderFinance(data);
    if (state.tab === "plan" && state.planSub === "schedule") loadScheduleRange();
  }

  function renderRestBanner(data) {
    const rm = data.rest_mode || {};
    const active = !!rm.active;
    ["dash-rest-btn", "routines-rest-btn"].forEach((id) => {
      const btn = $(id);
      if (!btn) return;
      btn.classList.toggle("active", active);
      btn.textContent = active ? `Rest Mode: ${rm.days_remaining}d left` : (id === "routines-rest-btn" ? "Rest & Reset (1–30d)" : "Rest Mode");
    });

    const stratLbl = rm.strategy === "gradual_reset" ? "Rest & Gradual Reset (resumes at Bare-Min / Tier 1)" : "Freeze Streaks (Pure Rest)";
    const html = active
      ? `<div><strong>Rest &amp; Reset Active · ${rm.days_remaining} day${rm.days_remaining === 1 ? "" : "s"} remaining</strong><div style="font-size:0.76rem;color:var(--text-muted);margin-top:2px;">${esc(stratLbl)} · Streaks protected &amp; daily grades paused until ${esc(rm.end_date)}</div></div><button class="btn-ghost" type="button" data-end-rest="1" style="height:30px;font-size:0.76rem;">End Early</button>`
      : "";
    ["dash-rest-banner", "plan-rest-banner"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.style.display = active ? "flex" : "none";
      el.innerHTML = html;
    });
  }

  function daysLeftLabel(daysLeft, deadline) {
    if (daysLeft < 0) return `Overdue ${Math.abs(daysLeft)}d`;
    if (daysLeft === 0) return "Due Today";
    if (daysLeft === 1) return "1d left";
    return `${daysLeft}d left (${(deadline || "").slice(5)})`;
  }

  function renderEmergencyRadar(data) {
    const items = data.emergency_radar || [];
    const html = items.length
      ? items
          .slice(0, 8)
          .map((item) => {
            const tier = item.urgency_tier || "low";
            const dlLabel = daysLeftLabel(Number(item.days_left ?? 7), item.deadline_date);
            const nextProg = Math.min(100, Number(item.progress_pct || 0) + 25);
            return `
          <div class="radar-row tier-${esc(tier)}">
            <span class="urgency-pill tier-${esc(tier)} tabular" title="Effective Urgency Score">${Number(item.urgency_score || 0).toFixed(1)}</span>
            <div style="min-width:0;">
              <div style="font-size:0.88rem;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(item.title)}</div>
              <div class="radar-meta tabular">
                <span>${esc(dlLabel)}</span>
                <span>Imp ${item.importance}/10</span>
                <span>Prog ${item.progress_pct}%</span>
              </div>
            </div>
            <div class="radar-actions">
              <button class="prog-step-btn tabular" type="button" data-task-prog="${item.id}" data-next-prog="${nextProg}" title="Bump progress +25%">+25%</button>
              <button class="check-btn" type="button" data-task-toggle="${item.id}" data-done="0" title="Mark complete"></button>
            </div>
          </div>`;
          })
          .join("")
      : `<div class="empty-state">All clear — no pending deadlines or urgent tasks.</div>`;

    const list = $("plan-radar-list");
    const count = $("plan-radar-count");
    if (list) list.innerHTML = html;
    if (count) {
      const crit = items.filter((x) => x.urgency_tier === "critical").length;
      count.textContent = crit > 0 ? `${crit} high · ${items.length} active` : `${items.length} active`;
      count.className = "badge tabular";
      if (crit > 0) {
        count.style.background = "rgba(166, 82, 82, 0.15)";
        count.style.color = "#C77474";
      } else {
        count.style.background = "";
        count.style.color = "";
      }
    }
  }

  function gradeClass(g) {
    if (g === "REST") return "grade-rest";
    const c = (g || "B")[0];
    if (c === "A") return "grade-a";
    if (c === "B") return "grade-b";
    if (c === "C") return "grade-c";
    return "grade-df";
  }

  function recurrenceLabel(rec) {
    if (!rec || rec === "daily") return "Daily";
    return rec
      .split(",")
      .map((d) => d.charAt(0).toUpperCase() + d.slice(1, 3))
      .join(", ");
  }

  function syncLowEnergyPills(lowOn) {
    ["dash-low-energy-btn", "routines-low-energy-btn"].forEach((id) => {
      const btn = $(id);
      if (!btn) return;
      btn.classList.toggle("active", !!lowOn);
      btn.textContent = lowOn ? "Low-Energy Mode: ON (Bare-Min)" : "Low-Energy Mode";
    });
  }

  function renderLapseBanner(data) {
    const el = $("dash-lapse-banner");
    if (!el) return;
    const lapsed = data.lapsed_items || [];
    const warnings = data.early_warnings || [];
    if (!lapsed.length && !warnings.length) {
      el.style.display = "none";
      el.innerHTML = "";
      return;
    }
    if (warnings.length) {
      const w = warnings[0];
      el.style.display = "flex";
      el.innerHTML = `<div><strong>Pattern Alert · ${esc(w.target_name)} (${w.days_missed}d missed)</strong><div style="font-size:0.76rem;color:var(--text-secondary);margin-top:2px;">Past lesson (${esc(w.past_reason)}): ${esc(w.past_solution)}</div></div><button id="open-lapse-btn" class="btn-ghost" type="button" style="height:30px;font-size:0.76rem;white-space:nowrap;">Log Reflection</button>`;
      return;
    }
    const top = lapsed[0];
    el.style.display = "flex";
    el.innerHTML = `<div><strong>14-Day Pause Check-in · ${esc(top.target_name)} (${top.days_lapsed}d without logs)</strong><div style="font-size:0.76rem;color:var(--text-muted);margin-top:2px;">No guilt — jot down what got in the way so Jarvis can craft a friction-free reset strategy.</div></div><button id="open-lapse-btn" class="btn-accent" type="button" style="height:30px;font-size:0.76rem;white-space:nowrap;">Reflect &amp; Save Lesson</button>`;
  }

  const ALERT_CAT_LABELS = {
    grade: "Grade Released",
    programme: "Programme Change",
    schedule: "Timetable Shift",
    deadline: "Urgent Deadline",
    website: "Website Update",
  };

  function renderEmailAlerts(data) {
    const wrap = $("dash-email-alerts");
    if (!wrap) return;
    const alerts = data.email_alerts || [];
    if (!alerts.length) {
      wrap.style.display = "none";
      wrap.innerHTML = "";
      return;
    }
    wrap.style.display = "flex";
    wrap.innerHTML = alerts
      .map((a) => {
        const cat = a.category || "deadline";
        const lbl = ALERT_CAT_LABELS[cat] || "Important Email";
        const planBtn = a.added_to_plan
          ? `<span class="badge badge-accent">Added to Plan ✓</span>`
          : `<button class="btn-ghost" type="button" data-alert-plan="${a.id}" style="height:28px;font-size:0.74rem;">+ Add to Plan</button>`;
        const replyBtn = cat !== "website"
          ? `<button class="btn-accent" type="button" data-alert-reply="${a.id}" style="height:28px;font-size:0.74rem;">Draft Reply</button>`
          : "";
        return `
        <article class="email-alert-card cat-${esc(cat)}">
          <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;">
            <div style="min-width:0;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px;">
                <span class="badge badge-amber">${esc(lbl)}</span>
                <span style="font-size:0.72rem;color:var(--text-muted);">${esc(a.sender || "")}</span>
              </div>
              <div style="font-size:0.9rem;font-weight:600;">${esc(a.subject)}</div>
            </div>
            <button class="icon-btn" type="button" data-alert-dismiss="${a.id}" title="Dismiss alert" style="width:26px;height:26px;font-size:0.8rem;">×</button>
          </div>
          <div style="font-size:0.82rem;color:var(--text-secondary);line-height:1.5;">${esc(a.summary)}</div>
          <div style="display:flex;justify-content:flex-end;gap:8px;align-items:center;flex-wrap:wrap;">
            ${replyBtn}
            ${planBtn}
          </div>
        </article>`;
      })
      .join("");
  }

  function renderDashboard(data) {
    const { summary, tasks, scheduled_routines = [], daily_briefing, settings = {} } = data;
    const lowOn = !!settings.low_energy_mode;
    const grade = summary.letter_grade || "B";
    const gb = $("dash-grade-badge");
    if (gb) {
      gb.textContent = grade;
      gb.className = `grade-badge ${gradeClass(grade)} tabular`;
    }
    const pctLabel = summary.compound_percentile_label || data.compound_percentile?.label || "Top 50% of 18–24s";
    ["dash-pct-pill", "routines-pct-pill"].forEach((id) => {
      const el = $(id);
      if (el) el.textContent = pctLabel;
    });
    syncLowEnergyPills(lowOn);
    renderLapseBanner(data);
    renderEmailAlerts(data);

    const rTotal = scheduled_routines.length;
    const rDone = scheduled_routines.filter((h) => h.completed).length;
    $("dash-date-title").textContent = formatFullDate(data.date);
    const gradePrefix = grade === "REST" ? "Rest Mode (Paused)" : `Grade ${grade}`;
    $("dash-subtitle").textContent = `${gradePrefix} · ${pctLabel} · ${rDone}/${rTotal} habits · ${summary.tasks_done}/${summary.tasks_total} tasks · ${summary.calories.toLocaleString()} kcal`;

    const bf = $("dash-briefing");
    if (daily_briefing?.briefing) {
      bf.style.display = "block";
      bf.textContent = daily_briefing.briefing;
    } else {
      bf.style.display = "none";
    }

    $("dash-plan-meta").textContent = `${rDone + summary.tasks_done} of ${rTotal + summary.tasks_total} completed${lowOn ? " · Bare-Minimum Active" : ""}`;

    const TIER_PILL_LABELS = { 0: "Dummy ✓", 1: "Tier 1 ✓", 2: "Tier 2 🔥", 3: "Tier 3 ⚡" };
    const rList = $("dash-routines-list");
    if (rList) {
      rList.innerHTML = scheduled_routines.length
        ? scheduled_routines
            .map((h) => {
              const hasTiers = (h.difficulty_tiers || []).length > 0;
              const activeText = lowOn && h.bare_minimum
                ? h.bare_minimum
                : hasTiers ? `${h.title} · T${h.difficulty_tier}: ${h.current_tier_label}` : h.title;
              const subHint = lowOn && h.bare_minimum ? `Full: ${h.title}` : h.bare_minimum ? `Dummy: ${h.bare_minimum}` : recurrenceLabel(h.recurrence);
              const linkMeta = LOG_CAT_META[h.log_category];
              const tierDoneBadge = h.completed
                ? `<span class="badge ${Number(h.tier_achieved) >= 2 ? "badge-accent" : ""} tabular" style="font-size:0.68rem;">${esc(TIER_PILL_LABELS[Number(h.tier_achieved ?? 1)] || "Done ✓")}</span>`
                : "";
              const evoStrip = h.evolution_notice
                ? `<div style="font-size:0.7rem;color:var(--accent);margin-top:2px;">★ ${esc(h.evolution_notice)}</div>`
                : "";
              return `
            <div class="plan-row ${h.completed ? "done" : ""}">
              <span class="plan-time tabular">${h.scheduled_time ? esc(h.scheduled_time) : esc(h.routine_period)}</span>
              <span class="plan-dot cat-wellness"></span>
              <div class="plan-main" style="cursor:pointer;" data-habit-detail="${h.id}">
                <button class="check-btn ${h.completed ? "done" : ""}" type="button" data-habit-toggle="${h.id}" aria-label="Toggle routine">${h.completed ? "✓" : ""}</button>
                <div style="min-width:0;flex:1;">
                  <div class="plan-title">${esc(activeText)}</div>
                  <div class="routine-meta">${esc(subHint)}${linkMeta ? ` · ↗ ${esc(linkMeta.label)}` : ""}</div>
                  ${evoStrip}
                </div>
              </div>
              <div style="display:flex;align-items:center;gap:6px;">
                ${tierDoneBadge}
                ${h.percentile_label ? `<span class="pct-mini tabular">${esc(h.percentile_label)}</span>` : ""}
                <span class="badge tabular">${h.streak}d</span>
              </div>
            </div>`;
            })
            .join("")
        : `<div class="empty-state">No repeatable habits scheduled for today.</div>`;
    }

    $("dash-plan-list").innerHTML = tasks.length
      ? tasks
          .map(
            (t) => `
          <div class="plan-row ${t.completed ? "done" : ""}">
            <span class="plan-time tabular">${t.scheduled_time ? esc(t.scheduled_time) : "—"}</span>
            <span class="plan-dot cat-${esc(t.category || "focus")}"></span>
            <div class="plan-main">
              <button class="check-btn ${t.completed ? "done" : ""}" type="button" data-task-toggle="${t.id}" data-done="${t.completed ? 1 : 0}">
                ${t.completed ? "✓" : ""}
              </button>
              <span class="plan-title">${esc(t.title)}</span>
            </div>
            <button class="del-btn" type="button" data-task-del="${t.id}" aria-label="Delete">×</button>
          </div>`
          )
          .join("")
      : `<div class="empty-state">No one-off tasks. Tap "+ Add a task" or ask Coach to plan your day.</div>`;
  }

  function renderSchedule() {
    const [y, m, d] = state.date.split("-").map(Number);
    const dt = new Date(y, m - 1, d);
    if (state.calMode === "day") {
      $("cal-title").textContent = formatFullDate(state.date);
    } else if (state.calMode === "week") {
      const ws = startOfWeekMon(state.date);
      $("cal-title").textContent = `Week of ${ws.slice(5)}`;
    } else {
      $("cal-title").textContent = dt.toLocaleDateString("en-US", { month: "long", year: "numeric" });
    }

    const wrap = $("cal-grid-wrap");
    const byDate = state.scheduleRange.by_date || {};
    const todayISO = getLogicalTodayHKT();

    if (state.calMode === "day") {
      wrap.innerHTML = "";
    } else {
      const start = state.scheduleRange.start || startOfWeekMon(state.date);
      const end = state.scheduleRange.end || shiftISO(start, 6);
      const days = [];
      let cur = start;
      while (cur <= end && days.length < 42) {
        days.push(cur);
        cur = shiftISO(cur, 1);
      }
      const headers = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        .map((w) => `<div class="cal-weekday">${w}</div>`)
        .join("");
      const cells = days
        .map((ds) => {
          const evs = byDate[ds] || [];
          const inMonth = Number(ds.slice(5, 7)) === m;
          const isSel = ds === state.date;
          return `
            <div class="cal-cell ${isSel ? "selected" : ""} ${state.calMode === "month" && !inMonth ? "muted" : ""}" data-pick-date="${ds}">
              <div class="cal-day-num tabular">
                <span>${Number(ds.slice(8, 10))}</span>
                ${ds === todayISO ? `<span class="cal-today-dot"></span>` : ""}
              </div>
              ${evs.slice(0, 3).map((ev) => `<div class="cal-ev-chip tier-${esc(ev.urgency_tier || "low")}">${ev.scheduled_time ? `${esc(ev.scheduled_time)} ` : ""}${ev.is_deadline_marker ? "⚑ " : ""}${esc(ev.title)}</div>`).join("")}
              ${evs.length > 3 ? `<div style="font-size:0.65rem;color:var(--text-muted);">+${evs.length - 3} more</div>` : ""}
            </div>`;
        })
        .join("");
      wrap.innerHTML = `<div class="cal-grid">${headers}${cells}</div>`;
    }

    // Hourly time-blocking slots strictly for dated events, deadlines & one-off tasks (NO routines)
    const dayEvents = byDate[state.date] || [];
    const hours = [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22];
    const unscheduled = dayEvents.filter((e) => !e.scheduled_time);
    const renderEvCard = (e) => {
      const tier = e.urgency_tier || "low";
      const uBadge = !e.completed && e.urgency_score ? `<span class="urgency-pill tier-${esc(tier)} tabular" style="min-width:34px;padding:1px 6px;font-size:0.68rem;">${Number(e.urgency_score).toFixed(1)}</span>` : "";
      const dlBadge = e.is_deadline_marker ? `<span class="badge" style="margin-left:4px;">Deadline</span>` : "";
      return `
        <div class="hour-event-card tier-${esc(tier)}">
          <span style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            ${uBadge}
            <span><strong>${e.scheduled_time ? esc(e.scheduled_time) + " · " : ""}</strong>${esc(e.title)} ${dlBadge} <span style="color:var(--text-muted);font-size:0.75rem;">(${e.duration_min}m)</span></span>
          </span>
          <button class="del-btn" type="button" data-task-del="${e.id}">×</button>
        </div>`;
    };
    const slotHtml = hours
      .map((h) => {
        const hh = String(h).padStart(2, "0");
        const matched = dayEvents.filter((e) => (e.scheduled_time || "").startsWith(hh));
        return `
          <div class="hour-slot">
            <div class="hour-label tabular">${hh}:00</div>
            <div class="hour-events">${matched.map(renderEvCard).join("")}</div>
          </div>`;
      })
      .join("");
    const unschedHtml = unscheduled.length
      ? `<div style="margin-top:12px;"><div class="section-label">Unscheduled / Deadlines</div>${unscheduled.map(renderEvCard).join("")}</div>`
      : "";
    $("hourly-slots-wrap").innerHTML = slotHtml + unschedHtml;
  }

  function renderPracticeAndStudy(data, skipFetch = false) {
    const skills = data.practice_skills || [];
    const curSel = $("pr-select")?.value || $("ql-pr-select")?.value || (skills[0]?.name || "");
    [ $("pr-select"), $("ql-pr-select") ].forEach((sel) => {
      if (!sel) return;
      sel.innerHTML = skills.length
        ? skills.map((s) => `<option value="${esc(s.name)}" data-unit="${esc(s.metric_unit)}" ${s.name === curSel ? "selected" : ""}>${esc(s.name)} (${esc(s.metric_unit)})</option>`).join("")
        : `<option value="Coding" data-unit="score">Coding (score)</option>`;
    });
    const activeOpt = $("ql-pr-select")?.selectedOptions?.[0];
    if ($("ql-pr-unit-lbl") && activeOpt) {
      $("ql-pr-unit-lbl").textContent = `Metric (${activeOpt.dataset.unit || "score"})`;
    }

    const studyLogs = data.study_logs || [];
    if ($("study-meta")) {
      $("study-meta").textContent = `${data.summary?.study_min || 0} mins today · ${studyLogs.length} sessions`;
    }
    if ($("study-list")) {
      $("study-list").innerHTML = studyLogs.length
        ? studyLogs
            .map(
              (s) => `
            <div class="plan-row" style="grid-template-columns:1fr auto auto;">
              <span><strong>${esc(s.subject)}</strong> · ${s.duration_min}m <span style="color:var(--text-muted);font-size:0.74rem;">Focus ${s.focus_rating}/10${s.notes ? " · " + esc(s.notes) : ""}</span></span>
              <span class="badge tabular">${s.duration_min}m</span>
              <button class="del-btn" type="button" data-study-del="${s.id}">×</button>
            </div>`
            )
            .join("")
        : `<div class="empty-state">No study sessions logged on ${data.date}.</div>`;
    }

    if (!skipFetch) loadPracticeProgression($("pr-select")?.value || "");
  }

  async function loadPracticeProgression(skill = "") {
    try {
      const q = skill ? `?skill=${encodeURIComponent(skill)}` : "";
      const res = await api(`/api/practice/progression${q}`);
      const sel = $("pr-select");
      if (sel && (res.skills || []).length) {
        sel.innerHTML = res.skills
          .map((s) => `<option value="${esc(s.name)}" data-unit="${esc(s.metric_unit)}" ${s.name === res.selected ? "selected" : ""}>${esc(s.name)} (${esc(s.metric_unit)})</option>`)
          .join("");
      }
      const hist = res.history || [];
      const unit = res.selected_meta?.metric_unit || (hist[0]?.metric_unit || "score");
      const tbody = $("pr-tbody");
      if (tbody) {
        tbody.innerHTML = hist.length
          ? [...hist]
              .reverse()
              .map(
                (h) => `<tr><td class="tabular">${esc(h.date)}</td><td class="tabular">${h.duration_min}m</td><td class="tabular"><strong>${h.metric_value} ${esc(h.metric_unit || unit)}</strong></td><td>${esc(h.notes || "—")}</td><td><button class="del-btn" type="button" data-pr-del="${h.id}">×</button></td></tr>`
              )
              .join("")
          : `<tr><td colspan="5" style="text-align:center;color:var(--text-muted);">No sessions logged for ${esc(res.selected || "this skill")} yet.</td></tr>`;
      }

      const wrap = $("pr-chart");
      if (wrap) {
        if (!hist.length) {
          wrap.innerHTML = `<div class="empty-state">Log a session to visualize skill progression.</div>`;
        } else {
          const W = 520, H = 145, pad = { t: 16, r: 16, b: 22, l: 42 };
          const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
          const vals = hist.map((h) => Number(h.metric_value) || 0);
          const minV = Math.max(0, Math.floor(Math.min(...vals) * 0.85));
          const maxV = Math.ceil(Math.max(...vals, minV + 5) * 1.1);
          const grid = [minV, Math.round((minV + maxV) / 2), maxV]
            .map((v) => {
              const y = pad.t + ih * (1 - (v - minV) / Math.max(1, maxV - minV));
              return `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--border)"/><text x="${pad.l - 6}" y="${y + 3}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">${v}</text>`;
            })
            .join("");
          const pts = hist.map((h, i) => {
            const x = pad.l + (hist.length === 1 ? iw / 2 : (i / (hist.length - 1)) * iw);
            const y = pad.t + ih * (1 - ((Number(h.metric_value) || 0) - minV) / Math.max(1, maxV - minV));
            return { x, y, h };
          });
          const path = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
          const dots = pts
            .map((p) => `<circle cx="${p.x}" cy="${p.y}" r="4" fill="var(--bg)" stroke="var(--blue)" stroke-width="2.2"><title>${esc(p.h.date)}: ${p.h.metric_value} ${esc(p.h.metric_unit || unit)} (${p.h.duration_min}m)</title></circle><text x="${p.x}" y="${H - 5}" text-anchor="middle" font-size="8.5" fill="var(--text-muted)">${esc(p.h.date.slice(5))}</text>`)
            .join("");
          wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}<path d="${path}" fill="none" stroke="var(--blue)" stroke-width="2.2" stroke-linejoin="round"/>${dots}</svg>`;
        }
      }
    } catch (_) {}
  }

  function renderPlanTasks(data) {
    $("tasks-date-lbl").textContent = data.date;
    $("plan-tasks-list").innerHTML = data.tasks.length
      ? data.tasks
          .map(
            (t) => `
          <div class="plan-row ${t.completed ? "done" : ""}">
            <span class="plan-time tabular">${t.scheduled_time ? esc(t.scheduled_time) : "—"}</span>
            <span class="plan-dot cat-${esc(t.category || "focus")}"></span>
            <div class="plan-main">
              <button class="check-btn ${t.completed ? "done" : ""}" type="button" data-task-toggle="${t.id}" data-done="${t.completed ? 1 : 0}">${t.completed ? "✓" : ""}</button>
              <span class="plan-title">${esc(t.title)}</span>
            </div>
            <button class="del-btn" type="button" data-task-del="${t.id}">×</button>
          </div>`
          )
          .join("")
      : `<div class="empty-state">No one-off tasks on ${data.date}.</div>`;
  }

  function renderRoutines(data) {
    const lowOn = !!data.settings?.low_energy_mode;
    syncLowEnergyPills(lowOn);
    const periods = [
      { key: "morning", label: "Morning" },
      { key: "afternoon", label: "Afternoon" },
      { key: "evening", label: "Evening" },
    ];
    $("routines-grid").innerHTML = periods
      .map((p) => {
        const items = data.habits.filter((h) => (h.routine_period || "morning") === p.key);
        return `
          <article class="card">
            <div class="card-head">
              <h3 class="card-title">${p.label}</h3>
              <span class="badge tabular">${items.filter((i) => i.completed).length}/${items.length}</span>
            </div>
            <div style="display:flex;flex-direction:column;gap:7px;">
              ${items.length
                ? items
                    .map((h) => {
                      const hasTiers = (h.difficulty_tiers || []).length > 0;
                      const titleText = lowOn && h.bare_minimum
                        ? h.bare_minimum
                        : hasTiers ? `${h.title} · T${h.difficulty_tier}: ${h.current_tier_label}` : h.title;
                      const hasNumericLadder = [h.dummy_target, h.tier1_target, h.tier2_target, h.tier3_target].some((v) => Number(v || 0) > 0);
                      const ladderStr = hasNumericLadder
                        ? `D:${Number(h.dummy_target || 0).toLocaleString()} / T1:${Number(h.tier1_target || 0).toLocaleString()} / T2:${Number(h.tier2_target || 0).toLocaleString()} / T3:${Number(h.tier3_target || 0).toLocaleString()}`
                        : "";
                      const metaParts = [h.scheduled_time || "", recurrenceLabel(h.recurrence)];
                      if (ladderStr) metaParts.push(ladderStr);
                      else if (h.bare_minimum && !lowOn) metaParts.push(`Dummy: ${h.bare_minimum}`);
                      if (LOG_CAT_META[h.log_category]) metaParts.push(`↗ ${LOG_CAT_META[h.log_category].label}`);
                      if (!h.scheduled_today) metaParts.push("Off-day");
                      const TIER_PILL_LABELS = { 0: "Dummy ✓", 1: "Tier 1 ✓", 2: "Tier 2 🔥", 3: "Tier 3 ⚡" };
                      const tierBadge = h.completed
                        ? `<span class="badge ${Number(h.tier_achieved) >= 2 ? "badge-accent" : ""} tabular" style="font-size:0.68rem;">${esc(TIER_PILL_LABELS[Number(h.tier_achieved ?? 1)] || "Done ✓")}</span>`
                        : "";
                      const lvlBadge = h.level_up_eligible
                        ? `<button class="badge levelup-pill" type="button" data-habit-levelup="${h.id}" title="7+ day streak! Step up difficulty">Level Up ↑</button>`
                        : "";
                      const pctMini = h.percentile_label
                        ? `<span class="pct-mini tabular" title="18–24 Age Bracket">${esc(h.percentile_label)}</span>`
                        : "";
                      const evoNoticeHtml = h.evolution_notice
                        ? `<div style="margin-top:4px;padding:4px 8px;border-radius:6px;background:var(--accent-soft);border:1px solid rgba(75,155,126,0.35);font-size:0.71rem;color:var(--accent);display:flex;align-items:center;justify-content:space-between;gap:6px;">
                            <span>★ ${esc(h.evolution_notice)}</span>
                            <button type="button" data-dismiss-evo="${h.id}" style="background:none;border:none;color:var(--text-muted);cursor:pointer;font-size:0.8rem;padding:0 3px;" title="Dismiss notice">×</button>
                          </div>`
                        : "";
                      return `
                  <div class="habit-item ${h.completed ? "done" : ""}" data-habit-detail="${h.id}" style="${h.scheduled_today === false ? "opacity:0.55;" : ""}">
                    <button class="check-btn ${h.completed ? "done" : ""}" type="button" data-habit-toggle="${h.id}" aria-label="Toggle habit">${h.completed ? "✓" : ""}</button>
                    <div style="flex:1;min-width:0;">
                      <div style="font-size:0.86rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(titleText)}</div>
                      <div class="routine-meta">${esc(metaParts.filter(Boolean).join(" · "))}</div>
                      ${evoNoticeHtml}
                    </div>
                    ${tierBadge}
                    ${lvlBadge}
                    ${pctMini}
                    <button class="icon-btn" type="button" data-habit-edit="${h.id}" title="Edit routine" style="width:26px;height:26px;font-size:0.74rem;">✎</button>
                    <button class="icon-btn trash-btn" type="button" data-habit-del="${h.id}" title="Delete routine" aria-label="Delete routine" style="width:26px;height:26px;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg></button>
                    <span class="badge tabular">${h.streak}d</span>
                  </div>`;
                    })
                    .join("")
                : `<div class="empty-state">No routines</div>`}
            </div>
          </article>`;
      })
      .join("");

    // Render 30-day heatmap + 7-day completion bar chart in both Plan -> Routines and More -> Analytics
    const hm = data.heatmap || {};
    const daily = hm.daily || [];
    const hmHtml = daily
      .map((c) => `<div class="hm-cell hm-l${c.level}" title="${esc(c.label)} (${esc(c.weekday)}): ${c.done}/${c.total} (${c.rate}%)"></div>`)
      .join("");
    if ($("routines-heatmap")) $("routines-heatmap").innerHTML = hmHtml;
    if ($("more-heatmap")) $("more-heatmap").innerHTML = hmHtml;

    if ($("routines-per-habit")) {
      $("routines-per-habit").innerHTML = (hm.per_habit || [])
        .map(
          (ph) => `
          <div class="ph-row">
            <div class="ph-name">${esc(ph.title)}</div>
            <div class="ph-strip">${ph.cells.map((c) => `<div class="ph-dot ${c.done ? "done" : ""}" title="${esc(c.date)}: ${c.done ? "Done" : "Missed"}"></div>`).join("")}</div>
          </div>`
        )
        .join("");
    }

    const bars = hm.weekly_bars || daily.slice(-7);
    const avg7 = bars.length ? Math.round(bars.reduce((a, b) => a + (b.rate || 0), 0) / bars.length) : 0;
    if ($("routines-7d-avg")) $("routines-7d-avg").textContent = `${avg7}% avg`;
    if ($("more-7d-avg")) $("more-7d-avg").textContent = `${avg7}% avg`;

    const draw7d = (elId) => {
      const wrap = $(elId);
      if (!wrap || !bars.length) return;
      const W = 300, H = 140, pad = { t: 14, r: 6, b: 22, l: 28 };
      const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
      const grid = [0, 50, 100]
        .map((v) => {
          const y = pad.t + ih * (1 - v / 100);
          return `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--border)"/><text x="${pad.l - 5}" y="${y + 3}" text-anchor="end" font-size="9" fill="var(--text-muted)">${v}%</text>`;
        })
        .join("");
      const slot = iw / bars.length;
      const bw = Math.max(12, slot * 0.56);
      const rects = bars
        .map((b, i) => {
          const r = Math.max(0, Math.min(100, b.rate || 0));
          const bh = Math.max(r > 0 ? 3 : 0, (r / 100) * ih);
          const x = pad.l + i * slot + (slot - bw) / 2;
          const y = pad.t + ih - bh;
          return `<rect x="${x}" y="${y}" width="${bw}" height="${bh}" rx="4" fill="${r > 0 ? "var(--accent)" : "rgba(255,255,255,0.06)"}"><title>${esc(b.label)}: ${b.done}/${b.total} (${r}%)</title></rect><text x="${x + bw / 2}" y="${H - 6}" text-anchor="middle" font-size="9" fill="var(--text-muted)">${esc(b.weekday)}</text>`;
        })
        .join("");
      wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}${rects}</svg>`;
    };
    draw7d("routines-bar7");
    draw7d("more-bar7");
  }

  function renderGoals(data) {
    $("goals-grid").innerHTML = data.goals.length
      ? data.goals
          .map(
            (g) => `
          <article class="card">
            <div class="card-head">
              <div><span class="badge">${esc(g.timeframe)}</span><h3 class="card-title" style="margin-top:6px;">${esc(g.title)}</h3></div>
              <strong class="tabular" style="color:var(--accent);">${g.progress_pct}%</strong>
            </div>
            <div class="goal-bar"><div class="goal-fill" style="width:${g.progress_pct}%"></div></div>
            <div style="display:flex;flex-direction:column;gap:6px;">
              ${g.steps
                .map(
                  (s) => `
                <div style="display:flex;align-items:center;gap:8px;font-size:0.84rem;${s.completed ? "opacity:.5;text-decoration:line-through;" : ""}">
                  <button class="check-btn ${s.completed ? "done" : ""}" type="button" data-step-toggle="${s.id}" data-done="${s.completed ? 1 : 0}">${s.completed ? "✓" : ""}</button>
                  <span>${esc(s.title)}</span>
                </div>`
                )
                .join("")}
            </div>
          </article>`
          )
          .join("")
      : `<div class="empty-state">No goals yet.</div>`;
  }

  let activeTemplateId = null;

  function renderPplEditorRows(rows) {
    const targets = state.data?.exercise_targets || {};
    const container = $("ppl-editor-rows");
    if (!container) return;
    container.innerHTML = rows
      .map((ex, idx) => {
        const key = (ex.exercise || "").trim().toLowerCase();
        const tInfo = ex.last_label ? ex : targets[key];
        const lastStr = tInfo?.last_label ? `Last: ${tInfo.last_label}${tInfo.last_date ? " (" + tInfo.last_date.slice(5) + ")" : ""}` : "First log";
        const nextStr = tInfo?.next_target?.label ? `Next Target: ${tInfo.next_target.label}` : "";
        return `
          <div class="ppl-row" data-ppl-idx="${idx}">
            <div class="ppl-row-top">
              <input class="input ppl-ex" type="text" value="${esc(ex.exercise || "")}" placeholder="Exercise">
              <input class="input tabular ppl-sets" type="number" min="1" max="50" value="${Number(ex.sets || 3)}" title="Sets">
              <input class="input tabular ppl-reps" type="number" min="1" max="500" value="${Number(ex.reps || 10)}" title="Reps">
              <input class="input tabular ppl-kg" type="number" min="0" step="0.5" value="${Number(ex.weight_kg || 0)}" title="kg">
              <button class="del-btn" type="button" data-ppl-del="${idx}" aria-label="Remove">×</button>
            </div>
            <div class="ppl-hint">
              <span>${esc(lastStr)}</span>
              ${nextStr ? `<span>→ <strong>${esc(nextStr)}</strong></span>` : ""}
            </div>
          </div>`;
      })
      .join("");
  }

  function readPplEditorRows() {
    const rows = [];
    document.querySelectorAll("#ppl-editor-rows .ppl-row").forEach((row) => {
      const exercise = row.querySelector(".ppl-ex")?.value.trim() || "";
      const sets = Math.max(1, Number(row.querySelector(".ppl-sets")?.value || 3));
      const reps = Math.max(1, Number(row.querySelector(".ppl-reps")?.value || 10));
      const weight_kg = Math.max(0, Number(row.querySelector(".ppl-kg")?.value || 0));
      if (exercise) rows.push({ exercise, sets, reps, weight_kg, notes: "" });
    });
    return rows;
  }

  function openPplEditor(templateId) {
    const tpl = (state.data?.workout_templates || []).find((t) => Number(t.id) === Number(templateId));
    if (!tpl) return;
    activeTemplateId = tpl.id;
    $("ppl-editor-title").textContent = `${tpl.name} · Customize Sets, Reps & Weight`;
    renderPplEditorRows(tpl.exercises || []);
    $("ppl-editor").style.display = "block";
  }

  function renderWorkoutInsight(insight) {
    const box = $("wo-ai-box");
    if (!box) return;
    if (!insight) {
      box.style.display = "none";
      return;
    }
    const recs = (insight.recommendations || [])
      .map((r) => `<li style="margin:3px 0;">${esc(r)}</li>`)
      .join("");
    box.style.display = "block";
    box.innerHTML = `
      <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
        <strong>Progressive Overload Coach</strong>
        <span class="badge badge-accent tabular">7d: ${Math.round(insight.weekly_volume_kg || 0).toLocaleString()} kg · 30d: ${Math.round(insight.monthly_volume_kg || 0).toLocaleString()} kg</span>
      </div>
      <div>${esc(insight.summary)}</div>
      ${recs ? `<ul style="margin:6px 0 0 18px;padding:0;color:var(--text-muted);">${recs}</ul>` : ""}`;
  }

  function renderMoreHealth(data, skipFetch = false) {
    const { summary, settings, workouts, workout_templates, nutrition, health_insight, body_weight, workout_insight } = data;
    $("health-date-lbl").textContent = data.date === getLogicalTodayHKT() ? `Today · ${data.date.slice(5)}` : data.date;
    if (body_weight?.weight_kg != null) {
      $("bw-input").value = body_weight.weight_kg;
    }

    if (health_insight) {
      $("hi-headline").textContent = health_insight.headline;
      $("hi-body").innerHTML = `<div style="margin-top:6px;">${esc(health_insight.macro_advice)}</div><div style="margin-top:6px;color:var(--text-muted);">${esc(health_insight.recovery_advice)}</div>`;
    }
    renderWorkoutInsight(workout_insight);
    $("wo-meta").textContent = `${summary.workout_sets} sets · ${summary.workout_volume_kg.toLocaleString()} kg`;
    $("split-pills").innerHTML = (workout_templates || [])
      .slice(0, 4)
      .map((t) => `<button class="pill ${Number(activeTemplateId) === Number(t.id) && $("ppl-editor")?.style.display !== "none" ? "active" : ""}" type="button" data-tpl="${t.id}" style="font-size:0.72rem;padding:3px 9px;">${esc(t.name)}</button>`)
      .join("");
    $("workouts-list").innerHTML = workouts.length
      ? workouts
          .map((w) => `<div class="plan-row" style="grid-template-columns:1fr auto;"><span><strong>${esc(w.exercise)}</strong> · ${w.sets}×${w.reps} @ ${w.weight_kg}kg</span><button class="del-btn" type="button" data-wo-del="${w.id}">×</button></div>`)
          .join("")
      : `<div class="empty-state">No sets logged on ${data.date}. Tap a PPL split above to customize &amp; log.</div>`;

    $("nut-meta").textContent = `${summary.calories.toLocaleString()} / ${settings.calorie_goal.toLocaleString()} kcal`;
    $("cal-fill").style.width = `${Math.min(100, Math.round((summary.calories / Math.max(1, settings.calorie_goal)) * 100))}%`;

    const pG = settings.protein_goal || 140, cG = settings.carbs_goal || 230, fG = settings.fat_goal || 68;
    $("mp-val").textContent = `${summary.protein_g}/${pG}g`;
    $("mp-fill").style.width = `${Math.min(100, Math.round((summary.protein_g / pG) * 100))}%`;
    $("mc-val").textContent = `${summary.carbs_g}/${cG}g`;
    $("mc-fill").style.width = `${Math.min(100, Math.round((summary.carbs_g / cG) * 100))}%`;
    $("mf-val").textContent = `${summary.fat_g}/${fG}g`;
    $("mf-fill").style.width = `${Math.min(100, Math.round((summary.fat_g / fG) * 100))}%`;

    $("water-badge").textContent = `${summary.water_ml.toLocaleString()} / ${settings.water_goal_ml.toLocaleString()} ml`;
    const actBadge = $("activity-badge");
    if (actBadge) {
      const st = Number(summary.steps || 0);
      const ak = Number(summary.active_kcal || 0);
      if (st > 0 || ak > 0) {
        actBadge.style.display = "inline-flex";
        actBadge.textContent = `${st.toLocaleString()} steps · ${ak} active kcal`;
      } else {
        actBadge.style.display = "none";
      }
    }
    $("water-fill").style.width = `${Math.min(100, Math.round((summary.water_ml / Math.max(1, settings.water_goal_ml)) * 100))}%`;
    $("meals-list").innerHTML = nutrition.length
      ? nutrition
          .map((n) => `<div class="plan-row" style="grid-template-columns:1fr auto auto;"><span>${esc(n.name)} <span style="color:var(--text-muted);font-size:0.74rem;">P${n.protein_g} C${n.carbs_g} F${n.fat_g}</span></span><span class="badge tabular">${n.calories} kcal</span><button class="del-btn" type="button" data-nut-del="${n.id}">×</button></div>`)
          .join("")
      : `<div class="empty-state">No meals logged on ${data.date}.</div>`;

    if (!skipFetch) loadProgression($("ex-select")?.value || "");
  }

  async function loadProgression(exercise = "") {
    try {
      const q = exercise ? `?exercise=${encodeURIComponent(exercise)}` : "";
      const res = await api(`/api/workouts/progression${q}`);
      const sel = $("ex-select");
      if (sel) {
        sel.innerHTML = (res.exercises || [])
          .map((ex) => `<option value="${esc(ex)}" ${ex === res.selected ? "selected" : ""}>${esc(ex)}</option>`)
          .join("");
      }
      const strip = $("prog-target-strip");
      if (strip) {
        const st = res.smart_target;
        if (st && st.next_target) {
          strip.style.display = "flex";
          strip.innerHTML = `<span>Last (${esc(st.last_date)}): <strong>${esc(st.last_label)}</strong></span><span>Suggested Next: <strong>${esc(st.next_target.label)}</strong> <span style="color:var(--text-muted);">(or ${esc(st.next_target.alt_label)})</span></span>`;
        } else {
          strip.style.display = "none";
        }
      }
      const hist = res.history || [];
      const tbody = $("prog-tbody");
      if (tbody) {
        tbody.innerHTML = hist.length
          ? [...hist]
              .reverse()
              .map(
                (h) => `<tr><td class="tabular">${esc(h.date)}</td><td class="tabular">${h.sets} × ${h.reps}</td><td class="tabular"><strong>${h.weight_kg} kg</strong></td><td class="tabular">${Math.round(h.volume_kg).toLocaleString()} kg</td></tr>`
              )
              .join("")
          : `<tr><td colspan="4" style="text-align:center;color:var(--text-muted);">No history for this exercise yet.</td></tr>`;
      }

      const wrap = $("prog-chart");
      if (wrap) {
        if (!hist.length) {
          wrap.innerHTML = `<div class="empty-state">Log sets to see weight progression.</div>`;
        } else {
          const W = 520, H = 145, pad = { t: 16, r: 16, b: 22, l: 38 };
          const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
          const ws = hist.map((h) => Number(h.weight_kg) || 0);
          const minW = Math.max(0, Math.floor(Math.min(...ws) - 5));
          const maxW = Math.ceil(Math.max(...ws, minW + 10) + 5);
          const grid = [minW, Math.round((minW + maxW) / 2), maxW]
            .map((v) => {
              const y = pad.t + ih * (1 - (v - minW) / Math.max(1, maxW - minW));
              return `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--border)"/><text x="${pad.l - 6}" y="${y + 3}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">${v}kg</text>`;
            })
            .join("");
          const pts = hist.map((h, i) => {
            const x = pad.l + (hist.length === 1 ? iw / 2 : (i / (hist.length - 1)) * iw);
            const y = pad.t + ih * (1 - ((Number(h.weight_kg) || 0) - minW) / Math.max(1, maxW - minW));
            return { x, y, h };
          });
          const path = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
          const dots = pts
            .map((p) => `<circle cx="${p.x}" cy="${p.y}" r="4" fill="var(--bg)" stroke="var(--accent)" stroke-width="2.2"><title>${esc(p.h.date)}: ${p.h.weight_kg}kg (${p.h.sets}×${p.h.reps})</title></circle><text x="${p.x}" y="${H - 5}" text-anchor="middle" font-size="8.5" fill="var(--text-muted)">${esc(p.h.date.slice(5))}</text>`)
            .join("");
          wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}<path d="${path}" fill="none" stroke="var(--accent)" stroke-width="2.2" stroke-linejoin="round"/>${dots}</svg>`;
        }
      }
    } catch (_) {}
  }

  let activeHabitId = null;
  let editingHabitId = null;
  let hmLogCatManual = false;
  let hmRedirectEnabled = false;
  let pendingDeleteHabitId = null;

  function setHabitRedirectUI(enabled, destCat = null) {
    hmRedirectEnabled = !!enabled;
    $("hm-redirect-no")?.classList.toggle("active", !hmRedirectEnabled);
    $("hm-redirect-yes")?.classList.toggle("active", hmRedirectEnabled);
    if ($("hm-redirect-dest-wrap")) {
      $("hm-redirect-dest-wrap").style.display = hmRedirectEnabled ? "block" : "none";
    }
    if (destCat && destCat !== "none" && $("hm-log-cat")) {
      $("hm-log-cat").value = destCat;
    }
  }

  let pendingWipeAll = false;

  function requestDeleteHabit(habitId, habitTitle = "") {
    pendingWipeAll = false;
    pendingDeleteHabitId = Number(habitId);
    if ($("cm-title")) $("cm-title").textContent = "Delete Routine?";
    if ($("cm-msg")) {
      $("cm-msg").textContent = habitTitle
        ? `Permanently remove "${habitTitle}" from your database?`
        : "Permanently remove this routine from your database?";
    }
    if ($("cm-confirm-btn")) $("cm-confirm-btn").textContent = "Delete";
    $("confirm-modal")?.classList.add("open");
  }

  function requestWipeAllData() {
    pendingDeleteHabitId = null;
    pendingWipeAll = true;
    if ($("cm-title")) $("cm-title").textContent = "Wipe All Data & Start Fresh?";
    if ($("cm-msg")) {
      $("cm-msg").textContent = "This permanently deletes all routines, tasks, workouts, macros, check-ins, finance entries, and chat history so you start with a 100% clean slate. Your password and Face ID remain intact.";
    }
    if ($("cm-confirm-btn")) $("cm-confirm-btn").textContent = "Wipe Everything";
    $("confirm-modal")?.classList.add("open");
  }

  function setHabitModalRecurrence(rec) {
    const allDays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    const active = !rec || rec === "daily" ? new Set(allDays) : new Set(rec.split(",").map((s) => s.trim().toLowerCase()));
    document.querySelectorAll("#hm-days-row [data-day]").forEach((btn) => {
      btn.classList.toggle("active", active.has(btn.dataset.day));
    });
    $("hm-daily-btn")?.classList.toggle("active", active.size === 7);
  }

  function openHabitModal(habit = null) {
    editingHabitId = habit ? habit.id : null;
    hmLogCatManual = !!habit;
    $("hm-modal-title").textContent = habit ? "Edit Repeatable Routine" : "New Repeatable Routine";
    $("hm-title").value = habit ? habit.title : "";
    if ($("hm-metric-type")) $("hm-metric-type").value = habit ? (habit.metric_type || "manual") : "manual";
    $("hm-bare").value = habit ? (habit.bare_minimum || "") : "";
    if ($("hm-dummy-num")) $("hm-dummy-num").value = habit && Number(habit.dummy_target) > 0 ? String(habit.dummy_target) : "";
    if ($("hm-tier1-num")) $("hm-tier1-num").value = habit && Number(habit.tier1_target) > 0 ? String(habit.tier1_target) : "";
    if ($("hm-tier2-num")) $("hm-tier2-num").value = habit && Number(habit.tier2_target) > 0 ? String(habit.tier2_target) : "";
    if ($("hm-tier3-num")) $("hm-tier3-num").value = habit && Number(habit.tier3_target) > 0 ? String(habit.tier3_target) : "";
    const tiers = habit?.difficulty_tiers || [];
    if ($("hm-tier-1")) $("hm-tier-1").value = tiers[0] || "";
    if ($("hm-tier-2")) $("hm-tier-2").value = tiers[1] || "";
    if ($("hm-tier-3")) $("hm-tier-3").value = tiers[2] || "";
    if ($("hm-tier-sel")) $("hm-tier-sel").value = String(Math.min(3, Math.max(1, Number(habit?.difficulty_tier || 1))));
    $("hm-period").value = habit ? (habit.routine_period || "morning") : "morning";
    $("hm-time").value = habit ? (habit.scheduled_time || "") : "";
    const cat = habit?.log_category && habit.log_category !== "none" ? habit.log_category : "none";
    setHabitRedirectUI(cat !== "none", cat !== "none" ? cat : "gym");
    setHabitModalRecurrence(habit ? (habit.recurrence || "daily") : "daily");
    $("hm-delete-btn").style.display = habit ? "inline-flex" : "none";
    $("habit-modal").classList.add("open");
    setTimeout(() => $("hm-title")?.focus(), 80);
  }

  async function openHabitDetail(habitId) {
    activeHabitId = habitId;
    const d = await api(`/api/habits/${habitId}/detail?end_date=${encodeURIComponent(state.date)}`);
    const h = d.habit;
    const snapHabit = (state.data?.habits || []).find((x) => Number(x.id) === Number(habitId));
    const tiers = snapHabit?.difficulty_tiers || [];
    const curTier = snapHabit?.difficulty_tier || 1;
    const meta = [h.routine_period, h.scheduled_time || "", recurrenceLabel(h.recurrence)].filter(Boolean).join(" · ");
    $("hd-title").textContent = h.title;
    if ($("hd-pct")) {
      $("hd-pct").textContent = snapHabit?.percentile_label ? `${snapHabit.percentile_label} (18–24)` : "";
      $("hd-pct").style.display = snapHabit?.percentile_label ? "inline-flex" : "none";
    }
    $("hd-sub").textContent = `${meta}${h.bare_minimum ? ` · Bare-Min: ${h.bare_minimum}` : ""} (${d.days_done}/${d.scheduled_days || 30} days)`;
    $("hd-streak").textContent = `${d.streak}d`;
    $("hd-best").textContent = `${d.best_streak}d`;
    $("hd-rate").textContent = `${d.completion_rate}%`;
    if ($("hd-tiers-bar")) {
      $("hd-tiers-bar").innerHTML = tiers.length
        ? tiers
            .map((t, idx) => `<button class="pill tier-pill ${idx + 1 === curTier ? "active" : ""}" type="button" data-set-tier="${idx + 1}">Tier ${idx + 1}: ${esc(t)}</button>`)
            .join("")
        : `<span style="font-size:0.78rem;color:var(--text-muted);">No progressive tiers set — tap Edit to add Tier 1–3.</span>`;
    }
    $("hd-cal-30").innerHTML = (d.history || [])
      .map((c) => `<div class="hd-day-cell ${c.completed ? "done" : ""}" style="${c.scheduled === false ? "opacity:0.4;" : ""}" title="${esc(c.label)} (${esc(c.weekday)})">${c.day}</div>`)
      .join("");
    $("hd-advice-box").textContent = snapHabit?.level_up_eligible
      ? `Ready to Level Up! You've hit a ${d.streak}-day streak — tap "Level-Up Check" for AI progression advice or pick the next Tier above.`
      : 'Tap "Analyze & Give Advice" for pattern insights, or "Level-Up Check" to see if you are ready for the next tier.';
    $("habit-detail-modal").classList.add("open");
  }

  function renderVaultLessons(lessons) {
    const listEl = $("vault-list");
    if (!listEl) return;
    if (!lessons || !lessons.length) {
      listEl.innerHTML = `<div class="empty-state">No saved lapse lessons yet. When a habit or workout pauses for 14+ days, reflect here to build your personal playbook.</div>`;
      return;
    }
    listEl.innerHTML = lessons
      .map(
        (l) => `
      <div class="vault-item">
        <div class="vault-item-head">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong style="font-size:0.9rem;">${esc(l.target_name)}</strong>
            <span class="badge tabular">${esc(l.target_type || "habit")} · ${Number(l.days_lapsed || 14)}d lapse</span>
            <span style="font-size:0.72rem;color:var(--text-muted);" class="tabular">${esc((l.created_at || "").slice(0, 10))}</span>
          </div>
          <button class="icon-btn" type="button" data-lesson-del="${l.id}" title="Delete lesson" style="width:26px;height:26px;font-size:0.78rem;">×</button>
        </div>
        <div style="font-size:0.82rem;color:var(--text-muted);"><strong style="color:var(--text-secondary);">Why it paused:</strong> ${esc(l.reason)}</div>
        <div class="vault-solution"><strong style="color:#9BBAD6;">Prevention Strategy:</strong> ${esc(l.solution)}</div>
      </div>`
      )
      .join("");
  }

  function renderMonthlyReview(data) {
    const m = data.monthly_metrics || {};
    const rev = data.monthly_review;
    const bm = data.monthly_benchmark;
    const sc = data.monthly_scorecard;
    const monthKey = sc?.month || bm?.month || (data.date || "").slice(0, 7);

    const lockPill = $("mr-lock-pill");
    if (lockPill) {
      if (bm && bm.locked) {
        lockPill.className = "badge lock-pill tabular";
        lockPill.textContent = `🔒 AI-Locked · ${bm.month}`;
      } else {
        lockPill.className = "badge lock-pill pending tabular";
        lockPill.textContent = state.calibratingMonth === monthKey ? `⏳ Calibrating ${monthKey}…` : `⏳ Pending AI Lock`;
      }
    }
    if ($("mr-locked-meta")) {
      const daysInfo = sc ? `Day ${sc.days_elapsed}/${sc.days_in_month} · ${sc.days_remaining}d left` : "";
      const lockDt = bm?.locked_at ? `Locked ${String(bm.locked_at).slice(0, 10)}` : "";
      $("mr-locked-meta").textContent = [lockDt, daysInfo].filter(Boolean).join(" · ");
    }
    if ($("mr-calibration-note")) {
      if (bm && bm.calibration_note) {
        $("mr-calibration-note").textContent = bm.calibration_note;
      } else if (state.calibratingMonth === monthKey) {
        $("mr-calibration-note").textContent = "Jarvis is analyzing your previous month logs, active Annual/Quarterly goals, habit difficulty tiers, and recent sleep/energy baseline to lock this month's A-grade standards…";
      } else {
        $("mr-calibration-note").textContent = "Waiting for Jarvis to lock this month's autonomous A-grade benchmarks…";
      }
    }

    if ($("mr-window")) {
      $("mr-window").textContent = sc
        ? `Month ${sc.month} (${sc.days_elapsed}/${sc.days_in_month} days) · Live objective grading (no manual override)`
        : "Live month-to-date progress vs. Jarvis-locked A standards";
    }

    const liveGrade = sc?.overall_grade || rev?.overall_grade || "B";
    const og = $("mr-overall-grade");
    if (og) {
      og.textContent = liveGrade;
      og.className = `grade-badge ${gradeClass(liveGrade)} tabular`;
    }

    if ($("mr-scorecard-grid")) {
      const cats = sc?.categories || [];
      $("mr-scorecard-grid").innerHTML = cats.length
        ? cats
            .map((c) => {
              const met = String(c.gap_text || "").includes("met ✓");
              return `
          <article class="card scorecard-card">
            <div class="scorecard-head">
              <div>
                <div class="section-label" style="margin:0;">${esc(c.title)}</div>
                <span class="scorecard-target-pill tabular">🔒 ${esc(c.target_label)}</span>
              </div>
              <span class="grade-badge ${gradeClass(c.grade)} tabular" title="Current Grade">${esc(c.grade)}</span>
            </div>
            <div class="scorecard-progress-row">
              <div class="scorecard-progress-val tabular">${esc(c.progress_text)}</div>
              <div class="scorecard-pct tabular">${Number(c.pct || 0)}% of A</div>
            </div>
            <div class="scorecard-bar">
              <div class="scorecard-bar-fill ${met ? "met" : ""}" style="width:${Math.min(100, Math.max(0, Number(c.pct || 0)))}%"></div>
            </div>
            <div class="scorecard-gap ${met ? "met" : ""} tabular">${esc(c.gap_text)}</div>
            <div class="scorecard-submeta tabular">${esc(c.sub_meta || "")}</div>
          </article>`;
            })
            .join("")
        : `<div class="empty-state">Calibrating live scorecard…</div>`;
    }

    if ($("mr-kpis") && m.gym) {
      $("mr-kpis").innerHTML = [
        { lbl: "Gym (30d)", val: `${m.gym.sessions} sess · ${Math.round(m.gym.volume_kg || 0).toLocaleString()} kg` },
        { lbl: "Skill Practice", val: `${m.practice?.sessions || 0} sess · ${m.practice?.total_min || 0}m` },
        { lbl: "Study Hours (30d)", val: `${m.study?.total_hours || 0}h (focus ${m.study?.avg_focus || 0})` },
        { lbl: "Avg Macros (30d)", val: `${m.nutrition?.avg_protein_g || 0}g P · ${m.nutrition?.avg_calories || 0} kcal` },
        { lbl: "Habit Rate (30d)", val: `${m.habits?.avg_rate_pct || 0}%` },
        { lbl: "Mood / Sleep (30d)", val: `${m.wellbeing?.avg_mood || 0}/10 · ${m.wellbeing?.avg_sleep_hours || 0}h` },
      ]
        .map((k) => `<div class="mr-kpi"><div class="mr-kpi-lbl">${esc(k.lbl)}</div><div class="mr-kpi-val tabular">${esc(k.val)}</div></div>`)
        .join("");
    }
    if (rev) {
      if ($("mr-headline")) $("mr-headline").textContent = rev.headline || "Monthly Objective Scorecard";
      if ($("mr-exec-summary")) $("mr-exec-summary").textContent = rev.executive_summary || "";
      const dh = rev.domain_highlights || {};
      const sg = rev.section_grades || {};
      const catGrade = (k, fb) => (sc?.categories || []).find((x) => x.key === k)?.grade || fb || "B";
      const studyPracticeBody = dh.study_practice || [dh.study, dh.practice].filter(Boolean).join(" ");
      const domEntries = [
        { key: "study_practice", title: "Study & Skill Practice", grade: catGrade("study", sg.study_practice), body: studyPracticeBody },
        { key: "gym", title: "Gym Progression", grade: catGrade("gym", sg.gym), body: dh.gym },
        { key: "habits", title: "Routines Consistency", grade: catGrade("habits", sg.habits), body: dh.habits },
        { key: "nutrition", title: "Nutrition & Protein", grade: catGrade("nutrition", sg.nutrition), body: dh.nutrition },
        { key: "finance", title: "Savings Rate", grade: catGrade("finance", sg.finance), body: dh.finance || (sc?.categories || []).find((x) => x.key === "finance")?.gap_text },
        { key: "wellbeing", title: "Sleep & Mood", grade: catGrade("wellbeing", sg.wellbeing), body: dh.wellbeing },
      ];
      if ($("mr-domains-grid")) {
        $("mr-domains-grid").innerHTML = domEntries
          .map(
            (item) => `
          <article class="card">
            <div class="mr-grade-head">
              <div class="section-label" style="margin:0;">${esc(item.title)}</div>
              <span class="grade-badge ${gradeClass(item.grade)} tabular">${esc(item.grade)}</span>
            </div>
            <div style="font-size:0.86rem;color:var(--text-secondary);line-height:1.55;">${esc(item.body || "暫無本月足夠紀錄。")}</div>
          </article>`
          )
          .join("");
      }
      if ($("mr-recs-list")) {
        const recs = rev.recommendations || [];
        $("mr-recs-list").innerHTML = recs.length
          ? recs
              .map(
                (r) => `
              <div class="plan-row" style="grid-template-columns:auto 1fr;">
                <span class="badge badge-accent">${esc(r.category || "Action")}</span>
                <div>
                  <div style="font-size:0.88rem;font-weight:600;">${esc(r.title)}</div>
                  <div style="font-size:0.8rem;color:var(--text-muted);margin-top:2px;">${esc(r.detail)}</div>
                </div>
              </div>`
              )
              .join("")
          : `<div class="empty-state">No recommendations yet.</div>`;
      }
    }
    const q = $("vault-search")?.value?.trim();
    if (!q) renderVaultLessons(data.lapse_lessons || []);
  }

  function renderMoreWellbeing(data) {
    const ci = data.checkin;
    const activeEl = document.activeElement;
    if (activeEl !== $("ci-mood")) $("ci-mood").value = ci.mood;
    if (activeEl !== $("ci-energy")) $("ci-energy").value = ci.energy;
    if (activeEl !== $("ci-sleep-h")) $("ci-sleep-h").value = ci.sleep_hours;
    if (activeEl !== $("ci-sleep-q")) $("ci-sleep-q").value = ci.sleep_quality;
    if (activeEl !== $("ci-journal")) $("ci-journal").value = ci.journal || "";
    updateCheckinLabels();

    // Custom SVG Mood / Energy / Sleep trend chart
    const trend = data.wellbeing_trend || [];
    const wrap = $("wellbeing-chart");
    if (wrap) {
      const hasPts = trend.some((t) => t.mood != null || t.energy != null || t.sleep_hours != null);
      if (!hasPts) {
        wrap.innerHTML = `<div class="empty-state">Save a check-in to see your trend chart.</div>`;
      } else {
        const W = 420, H = 155, pad = { t: 14, r: 12, b: 22, l: 28 };
        const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
        const grid = [0, 5, 10]
          .map((v) => {
            const y = pad.t + ih * (1 - v / 10);
            return `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--border)"/><text x="${pad.l - 5}" y="${y + 3}" text-anchor="end" font-size="9" fill="var(--text-muted)">${v}</text>`;
          })
          .join("");
        const buildLine = (key, color, maxVal = 10) => {
          const pts = [];
          trend.forEach((s, i) => {
            if (s[key] == null) return;
            const x = pad.l + (trend.length <= 1 ? iw / 2 : (i / (trend.length - 1)) * iw);
            const norm = Math.max(0, Math.min(1, Number(s[key]) / maxVal));
            const y = pad.t + ih * (1 - norm);
            pts.push({ x, y, val: s[key], d: s.date });
          });
          if (!pts.length) return "";
          const path = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
          const dots = pts
            .map((p) => `<circle cx="${p.x}" cy="${p.y}" r="3" fill="var(--bg)" stroke="${color}" stroke-width="1.9"><title>${esc(p.d)} ${key}: ${p.val}</title></circle>`)
            .join("");
          return `<path d="${path}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>${dots}`;
        };
        const labels = trend
          .map((s, i) => (i % 3 === 0 || i === trend.length - 1 ? `<text x="${pad.l + (i / Math.max(1, trend.length - 1)) * iw}" y="${H - 5}" text-anchor="middle" font-size="8.5" fill="var(--text-muted)">${esc(s.label)}</text>` : ""))
          .join("");
        wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}${buildLine("mood", "var(--accent)", 10)}${buildLine("energy", "var(--amber)", 10)}${buildLine("sleep_hours", "var(--blue)", 12)}${labels}</svg>`;
      }
    }

    // Saved Journal History list
    const histBox = $("journal-history-list");
    if (histBox) {
      const hist = data.checkin_history || [];
      histBox.innerHTML = hist.length
        ? hist
            .map(
              (h) => `
            <div style="padding:10px 12px;border-radius:10px;background:var(--bg);border:1px solid var(--border);display:flex;flex-direction:column;gap:4px;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:0.78rem;">
                <strong class="tabular">${esc(h.date)}</strong>
                <span class="tabular" style="color:var(--text-secondary);">M ${h.mood}/10 · E ${h.energy}/10 · ${h.sleep_hours}h</span>
              </div>
              ${h.journal ? `<div style="font-size:0.84rem;color:var(--text-secondary);line-height:1.45;">${esc(h.journal)}</div>` : `<div style="font-size:0.76rem;color:var(--text-muted);font-style:italic;">No journal note</div>`}
            </div>`
            )
            .join("")
        : `<div class="empty-state">No saved check-ins yet.</div>`;
    }
  }

  function updateCheckinLabels() {
    const m = Number($("ci-mood").value);
    $("ci-mood-v").textContent = `${m}/10`;
    $("ci-energy-v").textContent = `${$("ci-energy").value}/10`;
    $("ci-sleep-h-v").textContent = `${$("ci-sleep-h").value}h`;
    $("ci-sleep-q-v").textContent = `${$("ci-sleep-q").value}/10`;
    let best = null, diff = 99;
    document.querySelectorAll("[data-mood]").forEach((b) => {
      b.classList.remove("active");
      const d = Math.abs(Number(b.dataset.mood) - m);
      if (d < diff) { diff = d; best = b; }
    });
    if (best) best.classList.add("active");
  }

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = window.atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) outputArray[i] = rawData.charCodeAt(i);
    return outputArray;
  }

  async function ensureServiceWorker() {
    if (!("serviceWorker" in navigator)) return null;
    try {
      return await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    } catch (_) {
      return null;
    }
  }

  function renderWatchedSites(data) {
    const listEl = $("ww-list");
    if (!listEl) return;
    const sites = data.watched_sites || [];
    const sen = data.sentinel || {};
    if ($("ww-status-sub") && sen.watcher_last_run) {
      $("ww-status-sub").textContent = `Last 2h sweep: ${sen.watcher_last_run} · ${sen.watcher_last_status || ""}`;
    }
    listEl.innerHTML = sites.length
      ? sites
          .map((s) => {
            const st = s.last_status || "Pending";
            const badgeCls = st.includes("Change") ? "badge badge-amber" : st.includes("Error") ? "badge" : "badge badge-accent";
            return `
            <div class="vault-item">
              <div class="vault-item-head">
                <div style="min-width:0;">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <strong style="font-size:0.86rem;">${esc(s.name || s.url)}</strong>
                    <span class="${badgeCls}">${esc(st)}</span>
                  </div>
                  <div style="font-size:0.74rem;color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                    <a href="${esc(s.url)}" target="_blank" rel="noopener" style="color:#9BBAD6;text-decoration:none;">${esc(s.url)}</a>
                    ${s.last_checked_at ? ` · Checked ${esc(s.last_checked_at)}` : ""}
                  </div>
                </div>
                <div style="display:flex;gap:6px;align-items:center;flex-shrink:0;">
                  <button class="btn-ghost" type="button" data-ww-check="${s.id}" style="height:28px;font-size:0.74rem;">Check Now</button>
                  <button class="icon-btn trash-btn" type="button" data-ww-del="${s.id}" title="Remove URL" style="width:28px;height:28px;">×</button>
                </div>
              </div>
              ${s.last_summary ? `<div class="vault-solution">${esc(s.last_summary)}</div>` : ""}
            </div>`;
          })
          .join("")
      : `<div class="empty-state">No public URLs watched yet. Add any university notice or syllabus page above.</div>`;
  }

  function renderSentinel(data) {
    const sen = data.sentinel || {};
    if ($("sen-enabled")) $("sen-enabled").checked = !!sen.enabled;
    if ($("sen-graph-cid") && !$("sen-graph-cid").value && sen.ms_graph_client_id) {
      $("sen-graph-cid").value = sen.ms_graph_client_id;
    }
    if ($("sen-graph-secret")) {
      $("sen-graph-secret").placeholder = sen.ms_graph_has_secret
        ? "•••••••• (saved — leave blank to keep)"
        : "Client secret value (optional for public app)";
    }
    if ($("sen-graph-tenant") && sen.ms_graph_tenant_id) {
      $("sen-graph-tenant").value = sen.ms_graph_tenant_id;
    }
    if ($("sen-oauth-redirect")) {
      $("sen-oauth-redirect").textContent = `${window.location.origin}/api/ms-graph/oauth/callback`;
    }
    const gb = $("sen-graph-badge");
    if (gb) {
      gb.textContent = sen.ms_graph_connected ? "MS Graph: Connected" : "MS Graph: Off";
      gb.className = sen.ms_graph_connected ? "badge badge-accent" : "badge";
    }
    const ub = $("sen-user-badge");
    if (ub) {
      const who = sen.ms_graph_user_email || sen.ms_graph_user_name || "";
      if (who) {
        ub.textContent = who;
        ub.style.display = "inline-flex";
      } else {
        ub.style.display = "none";
      }
    }
    if ($("sen-oauth-disconnect-btn")) {
      $("sen-oauth-disconnect-btn").style.display = sen.ms_graph_connected ? "inline-flex" : "none";
    }
    const pb = $("sen-push-badge");
    const subCnt = Number(sen.push_subscriptions_count || 0);
    if (pb) {
      pb.textContent = subCnt > 0 ? `Web Push: ${subCnt} device${subCnt === 1 ? "" : "s"}` : "Web Push: Off";
      pb.className = subCnt > 0 ? "badge badge-accent" : "badge";
    }
    if ($("sen-last-run")) {
      $("sen-last-run").textContent = sen.last_run
        ? `Last check: ${sen.last_run} · ${sen.last_status || ""}`
        : `Status: ${sen.last_status || "Idle"}`;
    }
    const tok = sen.companion_token || "你的專屬密鑰";
    if ($("cp-token-input") && document.activeElement !== $("cp-token-input")) {
      $("cp-token-input").value = tok;
    }
    if ($("cp-shortcut-url")) {
      $("cp-shortcut-url").textContent = `${window.location.origin}/api/companion-text?token=${encodeURIComponent(tok)}`;
    }
    if ($("ingest-webhook-url")) {
      $("ingest-webhook-url").textContent = `${window.location.origin}/api/integrations/ingest?token=${encodeURIComponent(tok)}`;
    }
    if ($("asst-style-input") && document.activeElement !== $("asst-style-input")) {
      $("asst-style-input").value = sen.personal_writing_style || "";
    }
    if ($("asst-samples-input") && document.activeElement !== $("asst-samples-input")) {
      $("asst-samples-input").value = sen.personal_sample_replies || "";
    }
    const listEl = $("sen-alerts-list");
    if (listEl) {
      const alerts = data.email_alerts || [];
      listEl.innerHTML = alerts.length
        ? alerts
            .map(
              (a) => `
          <div class="email-alert-card cat-${esc(a.category || "deadline")}">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="badge badge-amber">${esc(ALERT_CAT_LABELS[a.category] || a.category)}</span>
                <strong style="font-size:0.86rem;">${esc(a.subject)}</strong>
              </div>
              <div style="display:flex;gap:6px;align-items:center;">
                ${a.category !== "website" ? `<button class="btn-accent" type="button" data-alert-reply="${a.id}" style="height:26px;font-size:0.72rem;">Draft Reply</button>` : ""}
                ${a.added_to_plan ? `<span class="badge badge-accent">In Plan</span>` : `<button class="btn-ghost" type="button" data-alert-plan="${a.id}" style="height:26px;font-size:0.72rem;">+ Plan</button>`}
                <button class="icon-btn" type="button" data-alert-dismiss="${a.id}" title="Dismiss" style="width:24px;height:24px;font-size:0.76rem;">×</button>
              </div>
            </div>
            <div style="font-size:0.8rem;color:var(--text-secondary);line-height:1.45;">${esc(a.summary)}</div>
          </div>`
            )
            .join("")
        : `<div class="empty-state">No active urgent academic alerts.</div>`;
    }

    const atHabitSel = $("at-habit-select");
    const habits = (data.habits || []);
    if (atHabitSel) {
      const prevVal = atHabitSel.value;
      atHabitSel.innerHTML = habits.length
        ? habits.map((h) => `<option value="${h.id}">${esc(h.title)}</option>`).join("")
        : `<option value="">Create a routine in Plan first</option>`;
      if (prevVal && habits.some((h) => String(h.id) === String(prevVal))) {
        atHabitSel.value = prevVal;
      }
    }
    const atListEl = $("auto-tick-rules-list");
    if (atListEl) {
      const METRIC_LABELS = {
        steps: "Steps ≥",
        study_min: "Study min ≥",
        protein_g: "Protein (g) ≥",
        calories_under: "Calories ≤",
      };
      const rules = data.auto_tick_rules || [];
      atListEl.innerHTML = rules.length
        ? rules
            .map(
              (r) => `
          <div class="plan-row" style="grid-template-columns:1fr auto auto;gap:8px;align-items:center;">
            <div style="min-width:0;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="badge ${r.enabled ? "badge-accent" : ""} tabular">${esc(METRIC_LABELS[r.metric] || r.metric)} ${Number(r.threshold).toLocaleString()}</span>
                <strong style="font-size:0.84rem;">→ ${esc(r.habit_title || "Unknown Routine")}</strong>
              </div>
              <div style="font-size:0.72rem;color:var(--text-muted);margin-top:2px;">
                ${r.last_notified_date === data.date ? `Auto-ticked &amp; pushed today (${esc(r.last_notified_date)}) ✓` : "Armed for today's incoming Shortcuts"}
              </div>
            </div>
            <button class="pill ${r.enabled ? "active" : ""}" type="button" data-at-toggle="${r.id}" style="font-size:0.72rem;padding:3px 9px;">${r.enabled ? "Active" : "Paused"}</button>
            <button class="del-btn" type="button" data-at-del="${r.id}" title="Delete rule">×</button>
          </div>`
            )
            .join("")
        : `<div class="empty-state">No Auto-Tick rules bound yet. Link Steps, LearnKata Study minutes, Protein, or Calories above.</div>`;
    }
  }

  function renderCompanionViewer(cap) {
    const el = $("asst-companion-viewer");
    if (!el) return;
    if (!cap || !cap.id) {
      el.innerHTML = `<div class="empty-state">No Safari page captured yet. Send one via Shortcut or click "Send Test Companion Page".</div>`;
      return;
    }
    const excerpt = (cap.page_text || "").slice(0, 260) + ((cap.page_text || "").length > 260 ? "…" : "");
    el.innerHTML = `
      <div class="vault-item-head">
        <div style="min-width:0;">
          <strong style="font-size:0.9rem;">📄 ${esc(cap.title || "Shared Page")}</strong>
          ${cap.url ? `<div style="font-size:0.74rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"><a href="${esc(cap.url)}" target="_blank" rel="noopener" style="color:#9BBAD6;text-decoration:none;">${esc(cap.url)}</a></div>` : ""}
        </div>
        <span class="badge badge-accent">${cap.ai_advice ? "Advised" : "Ready"}</span>
      </div>
      ${excerpt ? `<div style="font-size:0.76rem;color:var(--text-muted);line-height:1.45;">${esc(excerpt)}</div>` : ""}
      ${cap.ai_advice ? `<div class="vault-solution" style="white-space:pre-line;">${esc(cap.ai_advice)}</div>` : `<div style="font-size:0.76rem;color:var(--text-secondary);">Click "Advise on Latest" or open Slide-Over View to generate tailored advice.</div>`}`;
  }

  function renderCopilot(data) {
    renderSentinel(data);
    renderWatchedSites(data);
    renderCompanionViewer(data.latest_companion);
    const notes = data.reading_notes || [];
    $("copilot-results").innerHTML = notes.length
      ? notes
          .map(
            (n) => `
          <article class="card">
            <div class="card-head">
              <div><h3 class="card-title">${esc(n.source_title || "Note")}</h3><div class="card-sub">${esc(n.question)}</div></div>
              <button class="del-btn" type="button" data-note-del="${n.id}">×</button>
            </div>
            <p style="margin:0 0 8px;font-size:0.86rem;color:var(--text-secondary);">${esc(n.summary)}</p>
            <p style="margin:0 0 10px;font-size:0.86rem;color:var(--accent);">${esc(n.best_solution)}</p>
            <div style="display:flex;flex-direction:column;gap:6px;">
              ${(n.takeaways || []).map((tk) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:8px;font-size:0.82rem;"><span>${esc(tk)}</span><button class="btn-ghost" type="button" data-convert-task="${esc(tk)}" style="height:28px;font-size:0.74rem;">+ Task</button></div>`).join("")}
            </div>
          </article>`
          )
          .join("")
      : `<div class="empty-state">No reading notes yet.</div>`;
  }

  let finTxType = "expense";
  let finTxFilter = "all";
  let editingFinTxId = null;

  function fmtMoney(n) {
    const num = Number(n || 0);
    const sign = num < 0 ? "-" : "";
    return `${sign}$${Math.abs(num).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function syncFinanceFormUI() {
    document.querySelectorAll("#fin-type-seg [data-fin-type]").forEach((b) => {
      b.classList.toggle("active", b.dataset.finType === finTxType);
    });
    const isSav = finTxType === "savings";
    if ($("fin-cat-wrap")) $("fin-cat-wrap").style.display = isSav ? "none" : "block";
    if ($("fin-savings-hint")) $("fin-savings-hint").style.display = isSav ? "block" : "none";

    const cats = state.data?.finance?.categories || [];
    const wantKind = finTxType === "income" ? "income" : "expense";
    const filtered = cats.filter((c) => c.kind === wantKind);
    const sel = $("fin-cat-sel");
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = filtered.length
        ? filtered.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("")
        : `<option value="">Default</option>`;
      if (filtered.some((c) => String(c.id) === String(prev))) sel.value = prev;
    }
    if ($("fin-date") && !$("fin-date").value) $("fin-date").value = state.date;
  }

  function renderFinance(data) {
    const fin = data.finance;
    if (!fin) return;
    const s = fin.summary || {};
    if ($("fin-balance")) {
      $("fin-balance").textContent = fmtMoney(s.current_balance);
      $("fin-balance").style.color = Number(s.current_balance || 0) >= 0 ? "var(--text)" : "#D48484";
    }
    if ($("fin-saved")) $("fin-saved").textContent = fmtMoney(s.total_saved);
    if ($("fin-month-spend")) $("fin-month-spend").textContent = fmtMoney(s.month_expense);
    if ($("fin-month-inc")) {
      $("fin-month-inc").textContent = `Income ${fmtMoney(s.month_income)} · Today ${fmtMoney(s.today_expense)}`;
    }
    if ($("fin-subtitle")) {
      $("fin-subtitle").textContent = `Balance ${fmtMoney(s.current_balance)} · Saved ${fmtMoney(s.total_saved)} · ${s.month || ""} Spend ${fmtMoney(s.month_expense)}`;
    }
    if ($("fin-month-lbl")) $("fin-month-lbl").textContent = `${s.month || ""} expenses by category`;

    syncFinanceFormUI();

    // SVG Donut Chart
    const bd = fin.expense_breakdown || [];
    const donutWrap = $("fin-donut-wrap");
    const legendWrap = $("fin-donut-legend");
    if (donutWrap && legendWrap) {
      const r = 52;
      const circ = 2 * Math.PI * r;
      const total = bd.reduce((acc, x) => acc + Number(x.amount || 0), 0);
      if (total <= 0) {
        donutWrap.innerHTML = `<svg viewBox="0 0 140 140" width="140" height="140"><circle cx="70" cy="70" r="${r}" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="18"/><text x="70" y="74" text-anchor="middle" font-size="11" fill="var(--text-muted)">No Spend</text></svg>`;
        legendWrap.innerHTML = `<div class="empty-state" style="padding:14px;">Log an expense to see category breakdown.</div>`;
      } else {
        let offset = 0;
        const segs = bd
          .map((item) => {
            const frac = Number(item.amount) / total;
            const len = Math.max(2, frac * circ);
            const seg = `<circle cx="70" cy="70" r="${r}" fill="none" stroke="${esc(item.color)}" stroke-width="18" stroke-dasharray="${len.toFixed(2)} ${(circ - len).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 70 70)"><title>${esc(item.category_name)}: ${fmtMoney(item.amount)} (${item.pct}%)</title></circle>`;
            offset += frac * circ;
            return seg;
          })
          .join("");
        donutWrap.innerHTML = `<svg viewBox="0 0 140 140" width="140" height="140"><circle cx="70" cy="70" r="${r}" fill="none" stroke="rgba(255,255,255,0.05)" stroke-width="18"/>${segs}<text x="70" y="68" text-anchor="middle" font-size="11" font-weight="600" fill="var(--text)">${esc(fmtMoney(total))}</text><text x="70" y="82" text-anchor="middle" font-size="8.5" fill="var(--text-muted)">Spent</text></svg>`;
        legendWrap.innerHTML = bd
          .map(
            (item) => `
          <div class="fin-legend-row">
            <div style="display:flex;align-items:center;gap:7px;min-width:0;">
              <span class="fin-dot" style="background:${esc(item.color)};"></span>
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-secondary);">${esc(item.category_name)}</span>
            </div>
            <span class="tabular" style="color:var(--text);font-weight:500;">${fmtMoney(item.amount)} <span style="color:var(--text-muted);font-size:0.72rem;">(${item.pct}%)</span></span>
          </div>`
          )
          .join("");
      }
    }

    // 14-day Daily Spending SVG Bar Chart
    const barsWrap = $("fin-daily-bars-wrap");
    const daily = fin.daily_spending_14d || [];
    if (barsWrap) {
      const maxE = Math.max(10, ...daily.map((d) => Number(d.expense || 0)));
      const W = 420, H = 115, pad = { l: 8, r: 8, t: 14, b: 20 };
      const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
      const bw = iw / Math.max(1, daily.length);
      const bars = daily
        .map((d, i) => {
          const val = Number(d.expense || 0);
          const bh = Math.max(val > 0 ? 4 : 2, (val / maxE) * ih);
          const x = pad.l + i * bw + bw * 0.18;
          const y = pad.t + ih - bh;
          const fill = val > 0 ? "#A65252" : "rgba(255,255,255,0.06)";
          const lbl = i % 2 === 0 || i === daily.length - 1 ? `<text x="${x + bw * 0.32}" y="${H - 4}" text-anchor="middle" font-size="8" fill="var(--text-muted)">${esc(d.label)}</text>` : "";
          return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${(bw * 0.64).toFixed(1)}" height="${bh.toFixed(1)}" rx="3" fill="${fill}"><title>${esc(d.date)}: ${fmtMoney(val)}</title></rect>${lbl}`;
        })
        .join("");
      barsWrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${bars}</svg>`;
    }

    // Transaction History
    const txs = (fin.transactions || []).filter((t) => finTxFilter === "all" || t.tx_type === finTxFilter);
    if ($("fin-tx-count")) $("fin-tx-count").textContent = `${txs.length} ${txs.length === 1 ? "entry" : "entries"}`;
    const listEl = $("fin-tx-list");
    if (listEl) {
      listEl.innerHTML = txs.length
        ? txs
            .map((t) => {
              const cls = t.tx_type === "income" ? "inc" : t.tx_type === "savings" ? "sav" : "exp";
              const sign = t.tx_type === "income" ? "+" : t.tx_type === "savings" ? "→ " : "-";
              return `
            <div class="plan-row" style="grid-template-columns:80px 10px 1fr auto auto auto;gap:8px;">
              <span class="plan-time tabular">${esc(t.date)}</span>
              <span class="fin-dot" style="background:${esc(t.category_color || "#7A98B3")};"></span>
              <div style="min-width:0;">
                <div style="font-size:0.86rem;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(t.category_name || t.tx_type)}${t.note ? ` · <span style="color:var(--text-muted);font-weight:400;">${esc(t.note)}</span>` : ""}</div>
              </div>
              <span class="fin-tx-amt ${cls} tabular">${sign}${fmtMoney(t.amount)}</span>
              <button class="icon-btn" type="button" data-fintx-edit="${t.id}" title="Edit entry" style="width:26px;height:26px;font-size:0.74rem;">✎</button>
              <button class="del-btn" type="button" data-fintx-del="${t.id}" title="Delete entry">×</button>
            </div>`;
            })
            .join("")
        : `<div class="empty-state">No transactions recorded yet.</div>`;
    }

    // Category Manager modal list
    const fcList = $("fc-list");
    if (fcList) {
      const cats = fin.categories || [];
      fcList.innerHTML = cats
        .map(
          (c) => `
        <div class="plan-row" style="grid-template-columns:12px 1fr auto auto;gap:10px;">
          <span class="fin-dot" style="background:${esc(c.color)};"></span>
          <span style="font-size:0.86rem;">${esc(c.name)}</span>
          <span class="badge">${esc(c.kind)}</span>
          ${c.is_default ? `<span style="font-size:0.7rem;color:var(--text-muted);">default</span>` : `<button class="del-btn" type="button" data-fincat-del="${c.id}" title="Delete category">×</button>`}
        </div>`
        )
        .join("");
    }
  }

  /* ---- Events ---- */
  function bindEvents() {
    document.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
    document.querySelectorAll("[data-plan-sub]").forEach((b) => b.addEventListener("click", () => setPlanSub(b.dataset.planSub)));
    document.querySelectorAll("[data-gym-sub]").forEach((b) => b.addEventListener("click", () => setGymSub(b.dataset.gymSub)));
    document.querySelectorAll("[data-asst-sub]").forEach((b) => b.addEventListener("click", () => setAssistantSub(b.dataset.asstSub)));
    document.querySelectorAll("[data-more-sub]").forEach((b) => b.addEventListener("click", () => setMoreSub(b.dataset.moreSub)));

    // Finance Events
    const resetFinForm = () => {
      editingFinTxId = null;
      if ($("fin-form-title")) $("fin-form-title").textContent = "Log Transaction";
      if ($("fin-save-btn")) $("fin-save-btn").textContent = "Save Transaction";
      if ($("fin-cancel-edit-btn")) $("fin-cancel-edit-btn").style.display = "none";
      if ($("fin-amount")) $("fin-amount").value = "";
      if ($("fin-note")) $("fin-note").value = "";
      if ($("fin-date")) $("fin-date").value = state.date;
      syncFinanceFormUI();
    };
    $("fin-type-seg")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-fin-type]");
      if (!btn) return;
      finTxType = btn.dataset.finType;
      syncFinanceFormUI();
    });
    $("fin-filter-seg")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-fin-filter]");
      if (!btn) return;
      finTxFilter = btn.dataset.finFilter;
      document.querySelectorAll("#fin-filter-seg [data-fin-filter]").forEach((x) => x.classList.toggle("active", x === btn));
      if (state.data) renderFinance(state.data);
    });
    $("fin-cancel-edit-btn")?.addEventListener("click", resetFinForm);
    $("fin-tx-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const amt = Number($("fin-amount")?.value || 0);
      if (!(amt > 0)) return;
      const editId = editingFinTxId ? Number(editingFinTxId) : 0;
      const txDate = $("fin-date")?.value || state.date;
      const txType = finTxType;
      const catId = txType === "savings" ? null : ($("fin-cat-sel")?.value ? Number($("fin-cat-sel").value) : null);
      const note = $("fin-note")?.value?.trim() || "";
      const payload = { date: txDate, tx_type: txType, category_id: catId, amount: Math.round(amt * 100) / 100, note };
      const snap = cloneData(state.data);

      // Resolve category display metadata locally in 0ms
      const cats = state.data?.finance?.categories || [];
      const matchedCat = txType === "savings"
        ? null
        : (cats.find((c) => Number(c.id) === Number(catId)) || cats.find((c) => c.kind === (txType === "income" ? "income" : "expense")));
      const cname = txType === "savings" ? "Savings Transfer" : (matchedCat?.name || (txType === "income" ? "Income" : "Expense"));
      const ccolor = txType === "savings" ? "#5E8B7E" : (matchedCat?.color || "#7A98B3");

      resetFinForm();

      if (editId) {
        if (state.data?.finance) {
          const item = (state.data.finance.transactions || []).find((x) => Number(x.id) === editId);
          if (item) {
            item.date = txDate;
            item.tx_type = txType;
            item.category_id = matchedCat ? Number(matchedCat.id) : null;
            item.category_name = cname;
            item.category_color = ccolor;
            item.amount = payload.amount;
            item.note = note;
          }
          patchFinanceUI(state.data);
        }
        toast("Transaction updated ✓");
        (async () => {
          const realId = await resolveRealId(editId);
          if (!(realId > 0)) return;
          const res = await api(`/api/finance/transactions/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify(payload),
          });
          if (res.transaction && state.data?.finance) {
            const idx = (state.data.finance.transactions || []).findIndex((x) => Number(x.id) === realId);
            if (idx !== -1) {
              state.data.finance.transactions[idx] = res.transaction;
              patchFinanceUI(state.data);
            }
          }
        })().catch((err) => {
          if (snap) { state.data = snap; patchFinanceUI(snap); }
          toast(`Update failed: ${err.message}`);
        });
      } else {
        const tempId = -Date.now();
        const optTx = {
          id: tempId,
          date: txDate,
          tx_type: txType,
          category_id: matchedCat ? Number(matchedCat.id) : null,
          category_name: cname,
          category_color: ccolor,
          amount: payload.amount,
          note,
          created_at: new Date().toISOString(),
        };
        if (state.data) {
          if (!state.data.finance) state.data.finance = { categories: [], transactions: [], summary: {}, expense_breakdown: [], daily_spending_14d: [] };
          state.data.finance.transactions = [optTx, ...(state.data.finance.transactions || [])];
          patchFinanceUI(state.data);
        }
        toast(txType === "income" ? "Income added ✓" : txType === "savings" ? "Saved transfer logged ✓" : "Expense logged ✓");
        const p = (async () => {
          const realCatId = catId && catId < 0 ? await resolveRealId(catId) : catId;
          const res = await api("/api/finance/transactions?lite=1", {
            method: "POST",
            body: JSON.stringify({ ...payload, category_id: realCatId || null }),
          });
          const realId = Number(res.transaction?.id || res.id || 0);
          if (state.data?.finance?.transactions) {
            const idx = state.data.finance.transactions.findIndex((x) => Number(x.id) === tempId);
            if (idx !== -1 && res.transaction) {
              state.data.finance.transactions[idx] = res.transaction;
              patchFinanceUI(state.data);
            } else if (idx !== -1 && realId > 0) {
              state.data.finance.transactions[idx].id = realId;
              patchFinanceUI(state.data);
            }
          }
          return realId;
        })().catch((err) => {
          if (snap) { state.data = snap; patchFinanceUI(snap); }
          toast(`Transaction failed: ${err.message}`);
          return 0;
        });
        pendingCreates.set(tempId, p);
      }
    });
    $("fin-tx-list")?.addEventListener("click", (e) => {
      const editBtn = e.target.closest("[data-fintx-edit]");
      if (editBtn) {
        const tx = (state.data?.finance?.transactions || []).find((x) => Number(x.id) === Number(editBtn.dataset.fintxEdit));
        if (!tx) return;
        editingFinTxId = tx.id;
        finTxType = tx.tx_type;
        syncFinanceFormUI();
        if (tx.category_id && $("fin-cat-sel")) $("fin-cat-sel").value = String(tx.category_id);
        if ($("fin-date")) $("fin-date").value = tx.date;
        if ($("fin-amount")) $("fin-amount").value = String(tx.amount);
        if ($("fin-note")) $("fin-note").value = tx.note || "";
        if ($("fin-form-title")) $("fin-form-title").textContent = "Edit Transaction";
        if ($("fin-save-btn")) $("fin-save-btn").textContent = "Update Entry";
        if ($("fin-cancel-edit-btn")) $("fin-cancel-edit-btn").style.display = "inline-flex";
        $("fin-amount")?.focus();
        return;
      }
      const delBtn = e.target.closest("[data-fintx-del]");
      if (delBtn) {
        const rawId = Number(delBtn.dataset.fintxDel);
        const snap = cloneData(state.data);
        if (state.data?.finance) {
          state.data.finance.transactions = (state.data.finance.transactions || []).filter((x) => Number(x.id) !== rawId);
          patchFinanceUI(state.data);
        }
        toast("Transaction deleted");
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/finance/transactions/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
        })().catch((err) => {
          if (snap) { state.data = snap; patchFinanceUI(snap); }
          toast(`Delete failed: ${err.message}`);
        });
      }
    });
    const openCatModal = () => {
      if ($("fc-kind")) $("fc-kind").value = finTxType === "income" ? "income" : "expense";
      $("fin-cat-modal")?.classList.add("open");
      setTimeout(() => $("fc-name")?.focus(), 80);
    };
    $("fin-open-cat-btn")?.addEventListener("click", openCatModal);
    $("fin-inline-cat-btn")?.addEventListener("click", openCatModal);
    $("fc-swatches")?.addEventListener("click", (e) => {
      const sw = e.target.closest("[data-fc-color]");
      if (!sw) return;
      document.querySelectorAll("#fc-swatches .fin-swatch").forEach((x) => x.classList.remove("active"));
      sw.classList.add("active");
      if ($("fc-color")) $("fc-color").value = sw.dataset.fcColor;
    });
    $("fc-color")?.addEventListener("input", () => {
      document.querySelectorAll("#fc-swatches .fin-swatch").forEach((x) => x.classList.remove("active"));
    });
    $("fin-cat-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const name = $("fc-name")?.value?.trim();
      const kind = $("fc-kind")?.value || "expense";
      const color = $("fc-color")?.value || "#7A98B3";
      if (!name) return;
      $("fc-name").value = "";
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      const optCat = { id: tempId, name, kind, color, is_default: 0 };
      if (state.data) {
        if (!state.data.finance) state.data.finance = { categories: [], transactions: [], summary: {}, expense_breakdown: [], daily_spending_14d: [] };
        state.data.finance.categories = [...(state.data.finance.categories || []), optCat];
        patchFinanceUI(state.data);
        if (((kind === "income" && finTxType === "income") || (kind === "expense" && finTxType === "expense")) && $("fin-cat-sel")) {
          $("fin-cat-sel").value = String(tempId);
        }
      }
      toast(`Category "${name}" added ✓`);
      const p = api(`/api/finance/categories?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "POST",
        body: JSON.stringify({ name, kind, color }),
      })
        .then((res) => {
          const realId = Number(res.category?.id || res.id || 0);
          if (state.data?.finance?.categories) {
            const idx = state.data.finance.categories.findIndex((c) => Number(c.id) === tempId);
            if (idx !== -1 && res.category) state.data.finance.categories[idx] = res.category;
            else if (idx !== -1 && realId > 0) state.data.finance.categories[idx].id = realId;
            const prevSel = $("fin-cat-sel")?.value;
            patchFinanceUI(state.data);
            if (prevSel === String(tempId) && realId > 0 && $("fin-cat-sel")) {
              $("fin-cat-sel").value = String(realId);
            }
          }
          return realId;
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchFinanceUI(snap); }
          toast(`Category failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });
    $("fc-list")?.addEventListener("click", (e) => {
      const del = e.target.closest("[data-fincat-del]");
      if (!del) return;
      const rawId = Number(del.dataset.fincatDel);
      const snap = cloneData(state.data);
      if (state.data?.finance) {
        state.data.finance.categories = (state.data.finance.categories || []).filter((c) => Number(c.id) !== rawId);
        patchFinanceUI(state.data);
      }
      toast("Category removed");
      (async () => {
        const realId = await resolveRealId(rawId);
        if (!(realId > 0)) return;
        await api(`/api/finance/categories/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
      })().catch((err) => {
        if (snap) { state.data = snap; patchFinanceUI(snap); }
        toast(`Remove failed: ${err.message}`);
      });
    });

    // Smart Email Sentinel & Native Web Push Events
    $("sen-push-enable-btn")?.addEventListener("click", async () => {
      const btn = $("sen-push-enable-btn");
      if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
        toast("On iPad Safari, tap Share → Add to Home Screen first to enable Web Push");
        return;
      }
      btn.disabled = true;
      btn.textContent = "Enabling…";
      try {
        const perm = await Notification.requestPermission();
        if (perm !== "granted") {
          toast("Notification permission denied");
          return;
        }
        const reg = await ensureServiceWorker();
        if (!reg) throw new Error("Service Worker failed to register");
        await navigator.serviceWorker.ready;
        const { public_key } = await api("/api/push/vapid-public-key");
        let sub = await reg.pushManager.getSubscription();
        if (!sub) {
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(public_key),
          });
        }
        const subJson = sub.toJSON();
        const res = await api("/api/push/subscribe", {
          method: "POST",
          body: JSON.stringify({
            endpoint: subJson.endpoint,
            keys: subJson.keys,
            date: state.date,
          }),
        });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Web Push Notifications enabled ✓");
      } catch (err) {
        toast(err.message || "Could not enable Web Push");
      } finally {
        btn.disabled = false;
        btn.textContent = "Enable iPad / Browser Push Notifications";
      }
    });

    $("sen-push-test-btn")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sentinel/test-push", { method: "POST" });
        toast(`Test Push sent to ${res.sent}/${res.total} device(s) ✓`);
      } catch (err) { toast(err.message); }
    });

    $("sentinel-config-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        enabled: !!$("sen-enabled")?.checked,
        ms_graph_access_token: $("sen-graph-token")?.value?.trim() || null,
        ms_graph_refresh_token: $("sen-graph-refresh")?.value?.trim() || null,
        ms_graph_client_id: $("sen-graph-cid")?.value?.trim() || "",
        ms_graph_client_secret: $("sen-graph-secret")?.value?.trim() || null,
        ms_graph_tenant_id: $("sen-graph-tenant")?.value?.trim() || "common",
        date: state.date,
      };
      const res = await api("/api/sentinel/config", { method: "PUT", body: JSON.stringify(payload) });
      if ($("sen-graph-token")) $("sen-graph-token").value = "";
      if ($("sen-graph-refresh")) $("sen-graph-refresh").value = "";
      if ($("sen-graph-secret")) $("sen-graph-secret").value = "";
      if (res.today) { state.data = res.today; renderAll(res.today); }
      toast("MS Graph settings saved ✓");
    });

    $("sen-copy-redirect-btn")?.addEventListener("click", async () => {
      const txt = $("sen-oauth-redirect")?.textContent || `${window.location.origin}/api/ms-graph/oauth/callback`;
      try { await navigator.clipboard.writeText(txt); toast("Redirect URI copied ✓"); } catch (_) { toast(txt); }
    });

    $("sen-oauth-connect-btn")?.addEventListener("click", async () => {
      const btn = $("sen-oauth-connect-btn");
      const cid = $("sen-graph-cid")?.value?.trim() || "";
      if (!cid) { toast("Enter your Azure Client ID first"); $("sen-graph-cid")?.focus(); return; }
      btn.disabled = true;
      btn.textContent = "Starting OAuth2…";
      try {
        await api("/api/sentinel/config", {
          method: "PUT",
          body: JSON.stringify({
            enabled: !!$("sen-enabled")?.checked,
            ms_graph_client_id: cid,
            ms_graph_client_secret: $("sen-graph-secret")?.value?.trim() || null,
            ms_graph_tenant_id: $("sen-graph-tenant")?.value?.trim() || "common",
            date: state.date,
          }),
        });
        const res = await api("/api/ms-graph/oauth/start");
        if (res.auth_url) window.location.href = res.auth_url;
      } catch (err) {
        toast(err.message);
        btn.disabled = false;
        btn.textContent = "Connect Microsoft Account";
      }
    });

    $("sen-oauth-disconnect-btn")?.addEventListener("click", async () => {
      try {
        const res = await api(`/api/ms-graph/disconnect?date=${encodeURIComponent(state.date)}`, { method: "POST" });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Microsoft account disconnected");
      } catch (err) { toast(err.message); }
    });

    $("sen-scan-btn")?.addEventListener("click", async () => {
      const btn = $("sen-scan-btn");
      btn.disabled = true;
      btn.textContent = "Scanning…";
      try {
        const res = await api(`/api/sentinel/scan?date=${encodeURIComponent(state.date)}`, { method: "POST" });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast(res.status || "Scan complete");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "Scan Inbox Now"; }
    });

    $("sen-sample-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("sen-sample-btn");
      btn.disabled = true;
      btn.textContent = "Evaluating…";
      try {
        const res = await api("/api/sentinel/evaluate-sample", {
          method: "POST",
          body: JSON.stringify({
            subject: $("sen-sample-subj").value.trim(),
            body_preview: $("sen-sample-body").value.trim(),
            date: state.date,
          }),
        });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast(res.is_urgent ? `Urgent Alert (${res.category}) saved ✓` : "Filtered out as non-urgent / newsletter ✓");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "Evaluate with OpenJarvis"; }
    });

    // AI Grammar, Tone & Vocabulary Polisher + Approved Email Sender
    document.querySelectorAll("[data-ep-tone]").forEach((pill) => {
      pill.addEventListener("click", () => {
        state.epTone = pill.dataset.epTone;
        document.querySelectorAll("[data-ep-tone]").forEach((x) => x.classList.toggle("active", x === pill));
      });
    });

    $("ep-clear-btn")?.addEventListener("click", () => {
      ["ep-context", "ep-draft", "ep-to", "ep-subject", "ep-body"].forEach((id) => {
        if ($(id)) $(id).value = "";
      });
      if ($("ep-tips-box")) { $("ep-tips-box").style.display = "none"; $("ep-tips-box").innerHTML = ""; }
      if ($("ep-send-status")) { $("ep-send-status").textContent = "Explicit Approval Required"; $("ep-send-status").className = "badge"; }
    });

    $("asst-style-save-btn")?.addEventListener("click", () => {
      const personal_writing_style = $("asst-style-input")?.value?.trim() || "";
      const personal_sample_replies = $("asst-samples-input")?.value?.trim() || "";
      const snap = cloneData(state.data);
      if (state.data?.settings) {
        state.data.settings.personal_writing_style = personal_writing_style;
        state.data.settings.personal_sample_replies = personal_sample_replies;
        persistLocalState(state.data);
      }
      toast("Personal writing style & voice saved ✓");
      api("/api/assistant/style?lite=1", {
        method: "PUT",
        body: JSON.stringify({ personal_writing_style, personal_sample_replies, date: state.date }),
      }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderCopilot(snap); }
        toast(err.message);
      });
    });

    $("ep-polish-btn")?.addEventListener("click", async () => {
      const btn = $("ep-polish-btn");
      const draft = $("ep-draft")?.value?.trim() || "";
      const context = $("ep-context")?.value?.trim() || "";
      if (!draft && !context) { toast("Paste incoming context or type a rough draft first"); return; }
      btn.disabled = true;
      btn.textContent = "Polishing…";
      try {
        const res = await api("/api/polish-email", {
          method: "POST",
          body: JSON.stringify({
            context,
            draft,
            tone: state.epTone,
            recipient: $("ep-to")?.value?.trim() || "",
            subject: $("ep-subject")?.value?.trim() || "",
            style_profile: $("asst-style-input")?.value?.trim() || "",
            sample_replies: $("asst-samples-input")?.value?.trim() || "",
          }),
        });
        if ($("ep-subject") && res.polished_subject) $("ep-subject").value = res.polished_subject;
        if ($("ep-body")) $("ep-body").value = res.polished_body || "";
        const tips = res.tips || [];
        if ($("ep-tips-box")) {
          if (tips.length) {
            $("ep-tips-box").style.display = "block";
            $("ep-tips-box").innerHTML = `<strong>Improvement Tips</strong><ul style="margin:6px 0 0 18px;padding:0;display:flex;flex-direction:column;gap:4px;">${tips.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>`;
          } else {
            $("ep-tips-box").style.display = "none";
          }
        }
        toast("Polished! Review & edit before approving send ✓");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "Polish & Rewrite"; }
    });

    $("ep-copy-btn")?.addEventListener("click", async () => {
      const body = $("ep-body")?.value || "";
      if (!body.trim()) { toast("Nothing to copy yet"); return; }
      try { await navigator.clipboard.writeText(body); toast("Email body copied ✓"); } catch (_) { toast("Copy failed"); }
    });

    $("ep-send-btn")?.addEventListener("click", async () => {
      const to = $("ep-to")?.value?.trim() || "";
      const subject = $("ep-subject")?.value?.trim() || "";
      const body = $("ep-body")?.value?.trim() || "";
      if (!to || !subject || !body) {
        toast("Please fill To, Subject, and Body before sending");
        return;
      }
      const btn = $("ep-send-btn");
      btn.disabled = true;
      btn.textContent = "Sending…";
      try {
        const res = await api("/api/send-email", {
          method: "POST",
          body: JSON.stringify({ to, subject, body }),
        });
        if ($("ep-send-status")) {
          $("ep-send-status").textContent = `Sent to ${(res.to || [to]).join(", ")} ✓`;
          $("ep-send-status").className = "badge badge-accent";
        }
        toast("Email approved & sent via Microsoft Graph ✓");
      } catch (err) {
        toast(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Approve & Send Email";
      }
    });

    // Public Website Watcher (Web Sentinel · 2h)
    $("ww-add-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("ww-add-btn");
      const url = $("ww-url")?.value?.trim() || "";
      const name = $("ww-name")?.value?.trim() || "";
      if (!url) return;
      btn.disabled = true;
      btn.textContent = "Adding…";
      try {
        const res = await api("/api/watcher", { method: "POST", body: JSON.stringify({ name, url, date: state.date }) });
        if ($("ww-name")) $("ww-name").value = "";
        if ($("ww-url")) $("ww-url").value = "";
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("URL added to 2h Website Watcher ✓");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "+ Watch URL"; }
    });

    $("ww-check-all-btn")?.addEventListener("click", async () => {
      const btn = $("ww-check-all-btn");
      btn.disabled = true;
      btn.textContent = "Checking…";
      try {
        const res = await api(`/api/watcher/check-all?date=${encodeURIComponent(state.date)}`, { method: "POST" });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast(res.status || "Watcher check complete");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "Check All Now"; }
    });

    // Companion Token & Safari Shortcut Setup
    $("cp-token-save-btn")?.addEventListener("click", () => {
      const tok = $("cp-token-input")?.value?.trim() || "";
      if (!tok) { toast("Token cannot be empty"); return; }
      const snap = cloneData(state.data);
      if (state.data?.sentinel) {
        state.data.sentinel.companion_token = tok;
        persistLocalState(state.data);
        renderCopilot(state.data);
      }
      toast("Companion token saved ✓");
      api("/api/sentinel/config?lite=1", {
        method: "PUT",
        body: JSON.stringify({
          enabled: !!$("sen-enabled")?.checked,
          companion_token: tok,
          date: state.date,
        }),
      }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderCopilot(snap); }
        toast(err.message);
      });
    });

    $("cp-copy-shortcut-btn")?.addEventListener("click", async () => {
      const url = $("cp-shortcut-url")?.textContent || "";
      if (!url) return;
      try { await navigator.clipboard.writeText(url); toast("Shortcut endpoint URL copied ✓"); } catch (_) { toast(url); }
    });

    $("ingest-copy-url-btn")?.addEventListener("click", async () => {
      const url = $("ingest-webhook-url")?.textContent || "";
      if (!url) return;
      try { await navigator.clipboard.writeText(url); toast("Automation Webhook URL copied ✓"); } catch (_) { toast(url); }
    });

    document.addEventListener("click", async (e) => {
      const copyBtn = e.target.closest("[data-copy-json]");
      if (!copyBtn) return;
      const jsonText = copyBtn.getAttribute("data-copy-json") || "";
      if (!jsonText) return;
      try { await navigator.clipboard.writeText(jsonText); toast("JSON template copied ✓"); } catch (_) { toast(jsonText); }
    });

    $("cp-test-btn")?.addEventListener("click", async () => {
      const tok = $("cp-token-input")?.value?.trim() || "你的專屬密鑰";
      try {
        const res = await api(`/api/companion-text?token=${encodeURIComponent(tok)}`, {
          method: "POST",
          body: JSON.stringify({
            title: "COMP3211 Course Announcement Test",
            url: window.location.origin,
            page_text: "Midterm review session moved to Friday 15:00 in LT-A. Assignment 2 deadline extended by 48 hours. Practice dynamic programming and graph shortest paths.",
          }),
        });
        toast("Test page captured! Opening Jarvis Coach…");
        if (res.capture?.id) state.companionLastId = Math.max(0, Number(res.capture.id) - 1);
        if (state.data && res.capture) {
          state.data.latest_companion = res.capture;
          renderCompanionViewer(res.capture);
        }
        openCoach();
      } catch (err) { toast(err.message); }
    });

    $("cp-advise-now-btn")?.addEventListener("click", async () => {
      const btn = $("cp-advise-now-btn");
      btn.disabled = true;
      btn.textContent = "Analyzing…";
      try {
        const latest = await api("/api/companion-latest");
        const cap = latest?.capture;
        if (!cap?.id) {
          toast("No captured Safari page yet");
          return;
        }
        const adv = await api(`/api/companion/${cap.id}/advise`, {
          method: "POST",
          body: JSON.stringify({ date: state.date, save_to_chat: false }),
        });
        if (adv.capture) {
          if (state.data) state.data.latest_companion = adv.capture;
          renderCompanionViewer(adv.capture);
        }
        toast("Tailored advice generated ✓");
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = "Advise on Latest"; }
    });

    const AT_DEFAULTS = () => ({
      steps: 7000,
      study_min: 60,
      protein_g: Number(state.data?.settings?.protein_goal || 140),
      calories_under: Number(state.data?.settings?.calorie_goal || 2100),
    });

    $("at-metric-select")?.addEventListener("change", () => {
      const m = $("at-metric-select").value;
      const defs = AT_DEFAULTS();
      if ($("at-threshold-input") && defs[m] != null) {
        $("at-threshold-input").value = String(defs[m]);
      }
    });

    $("auto-tick-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const metric = $("at-metric-select")?.value || "steps";
      const threshold = Number($("at-threshold-input")?.value || 0);
      const habit_id = Number($("at-habit-select")?.value || 0);
      if (!habit_id || !(threshold > 0)) return toast("Select a routine and enter a valid target");
      const hObj = (state.data?.habits || []).find((h) => Number(h.id) === habit_id);
      const snap = cloneData(state.data);
      const tempId = nextTempId();
      if (state.data) {
        if (!Array.isArray(state.data.auto_tick_rules)) state.data.auto_tick_rules = [];
        state.data.auto_tick_rules.push({
          id: tempId,
          metric,
          threshold,
          habit_id,
          habit_title: hObj?.title || "Routine",
          enabled: true,
          last_notified_date: "",
        });
        persistLocalState(state.data);
        renderSentinelSection(state.data);
      }
      toast("Auto-Tick rule bound ✓");
      api("/api/integrations/auto-tick-rules?lite=1", {
        method: "POST",
        body: JSON.stringify({ metric, threshold, habit_id, enabled: true }),
      })
        .then((res) => {
          if (state.data && res?.rule) {
            state.data.auto_tick_rules = (state.data.auto_tick_rules || []).map((r) => (r.id === tempId ? res.rule : r));
            persistLocalState(state.data);
            renderSentinelSection(state.data);
          }
        })
        .catch((err) => {
          if (snap) { state.data = snap; persistLocalState(snap); renderSentinelSection(snap); }
          toast(err.message);
        });
    });

    $("auto-tick-rules-list")?.addEventListener("click", (e) => {
      const togBtn = e.target.closest("[data-at-toggle]");
      if (togBtn) {
        const id = Number(togBtn.dataset.atToggle);
        const snap = cloneData(state.data);
        const rule = (state.data?.auto_tick_rules || []).find((r) => Number(r.id) === id);
        if (!rule) return;
        const nextEnabled = !rule.enabled;
        rule.enabled = nextEnabled;
        persistLocalState(state.data);
        renderSentinelSection(state.data);
        api(`/api/integrations/auto-tick-rules/${id}?lite=1`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: nextEnabled }),
        }).catch((err) => {
          if (snap) { state.data = snap; persistLocalState(snap); renderSentinelSection(snap); }
          toast(err.message);
        });
        return;
      }
      const delBtn = e.target.closest("[data-at-del]");
      if (delBtn) {
        const id = Number(delBtn.dataset.atDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.auto_tick_rules = (state.data.auto_tick_rules || []).filter((r) => Number(r.id) !== id);
          persistLocalState(state.data);
          renderSentinelSection(state.data);
        }
        toast("Auto-Tick rule removed");
        api(`/api/integrations/auto-tick-rules/${id}?lite=1`, { method: "DELETE" }).catch((err) => {
          if (snap) { state.data = snap; persistLocalState(snap); renderSentinelSection(snap); }
          toast(err.message);
        });
      }
    });

    // Schedule mode & nav
    document.querySelectorAll("[data-cal-mode]").forEach((b) => {
      b.addEventListener("click", () => {
        state.calMode = b.dataset.calMode;
        document.querySelectorAll("[data-cal-mode]").forEach((x) => x.classList.toggle("active", x === b));
        loadScheduleRange();
      });
    });

    $("cal-prev").addEventListener("click", async () => {
      state.date = shiftISO(state.date, state.calMode === "day" ? -1 : state.calMode === "week" ? -7 : -30);
      await loadSnapshot();
    });
    $("cal-next").addEventListener("click", async () => {
      state.date = shiftISO(state.date, state.calMode === "day" ? 1 : state.calMode === "week" ? 7 : 30);
      await loadSnapshot();
    });

    $("cal-grid-wrap").addEventListener("click", async (e) => {
      const cell = e.target.closest("[data-pick-date]");
      if (!cell) return;
      state.date = cell.dataset.pickDate;
      await loadSnapshot();
    });

    async function resolveRealId(id) {
      const n = Number(id);
      if (n < 0 && pendingCreates.has(n)) {
        return await pendingCreates.get(n);
      }
      return n;
    }

    function syncTaskIntoRadar(data, task) {
      if (!data.emergency_radar) data.emergency_radar = [];
      const u = computeTaskUrgencyLocal(task, data.date || state.date);
      data.emergency_radar = data.emergency_radar.filter((x) => Number(x.id) !== Number(task.id));
      if (u.urgency_score > 0 && !u.completed) {
        data.emergency_radar.push(u);
        data.emergency_radar.sort((a, b) => (b.urgency_score - a.urgency_score) || (b.importance - a.importance) || (a.days_left - b.days_left));
      }
    }

    // Task & Routine toggle / delete / edit / detail across Dashboard, Schedule & Plan
    document.addEventListener("click", async (e) => {
      const wwCheck = e.target.closest("[data-ww-check]");
      if (wwCheck) {
        const sid = Number(wwCheck.dataset.wwCheck);
        wwCheck.disabled = true;
        wwCheck.textContent = "Checking…";
        try {
          const res = await api(`/api/watcher/${sid}/check?date=${encodeURIComponent(state.date)}`, { method: "POST" });
          if (res.today) { state.data = res.today; renderAll(res.today); }
          toast(res.result?.changed ? "Change detected & summarized ✓" : (res.result?.status || "Checked"));
        } catch (err) { toast(err.message); }
        finally { wwCheck.disabled = false; wwCheck.textContent = "Check Now"; }
        return;
      }
      const wwDel = e.target.closest("[data-ww-del]");
      if (wwDel) {
        const sid = Number(wwDel.dataset.wwDel);
        const snap = cloneData(state.data);
        if (state.data?.watched_sites) {
          state.data.watched_sites = state.data.watched_sites.filter((x) => Number(x.id) !== sid);
          persistLocalState(state.data);
          renderCopilot(state.data);
        }
        toast("Watched URL removed");
        api(`/api/watcher/${sid}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" })
          .catch((err) => {
            if (snap) { state.data = snap; persistLocalState(snap); renderCopilot(snap); }
            toast(err.message);
          });
        return;
      }
      const alertReply = e.target.closest("[data-alert-reply]");
      if (alertReply) {
        const aid = Number(alertReply.dataset.alertReply);
        const alertObj = (state.data?.email_alerts || []).find((a) => Number(a.id) === aid);
        if (alertObj) {
          const rawSender = alertObj.sender || "";
          const emailMatch = rawSender.match(/<([^>]+)>/);
          const toAddr = emailMatch ? emailMatch[1].trim() : (rawSender.includes("@") ? rawSender.trim() : "");
          if ($("ep-to")) $("ep-to").value = toAddr;
          const subj = alertObj.subject || "";
          if ($("ep-subject")) $("ep-subject").value = /^re:/i.test(subj) ? subj : `Re: ${subj}`;
          if ($("ep-context")) {
            $("ep-context").value = `From: ${rawSender}\nSubject: ${subj}\nReceived: ${alertObj.received_at || ""}\nSummary: ${alertObj.summary || ""}`;
          }
          switchTab("assistant");
          setAssistantSub("email");
          setTimeout(() => {
            $("email-polisher-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
            $("ep-draft")?.focus();
          }, 80);
          toast("Composer pre-filled from email alert ✓");
        }
        return;
      }
      const alertDismiss = e.target.closest("[data-alert-dismiss]");
      if (alertDismiss) {
        const aid = Number(alertDismiss.dataset.alertDismiss);
        const snap = cloneData(state.data);
        if (state.data?.email_alerts) {
          state.data.email_alerts = state.data.email_alerts.filter((a) => Number(a.id) !== aid);
          persistLocalState(state.data);
          renderEmailAlerts(state.data);
        }
        toast("Alert dismissed");
        api(`/api/sentinel/alerts/${aid}/dismiss?date=${encodeURIComponent(state.date)}&lite=1`, { method: "POST" })
          .catch((err) => { state.data = snap; if (snap) { persistLocalState(snap); renderEmailAlerts(snap); } toast(err.message); });
        return;
      }
      const alertPlan = e.target.closest("[data-alert-plan]");
      if (alertPlan) {
        const aid = Number(alertPlan.dataset.alertPlan);
        const snap = cloneData(state.data);
        const alertObj = (state.data?.email_alerts || []).find((a) => Number(a.id) === aid);
        const tempId = -Date.now();
        if (state.data && alertObj) {
          alertObj.added_to_plan = true;
          const tTitle = (alertObj.action_title || alertObj.subject || "Academic Update").slice(0, 140);
          const tDate = alertObj.action_date || state.date;
          const optTask = computeTaskUrgencyLocal({
            id: tempId, date: tDate, title: tTitle, scheduled_time: alertObj.action_time || "09:00",
            duration_min: 45, category: "focus", importance: 8, deadline_date: tDate, progress_pct: 0, completed: false,
          }, state.date);
          if (tDate === state.date) state.data.tasks = [...(state.data.tasks || []), optTask];
          syncTaskIntoRadar(state.data, optTask);
          patchTasksUI(state.data);
          renderEmailAlerts(state.data);
        }
        toast("Added to Day Plan ✓");
        const p = api(`/api/sentinel/alerts/${aid}/add-to-plan?date=${encodeURIComponent(state.date)}&lite=1`, { method: "POST" })
          .then((res) => {
            const realId = Number(res.task_id || 0);
            const item = (state.data?.tasks || []).find((x) => Number(x.id) === tempId);
            if (item && realId > 0) { item.id = realId; syncTaskIntoRadar(state.data, item); patchTasksUI(state.data); }
            return realId;
          })
          .catch((err) => {
            if (snap) { state.data = snap; patchTasksUI(snap); renderEmailAlerts(snap); }
            toast(err.message);
            return 0;
          });
        pendingCreates.set(tempId, p);
        return;
      }
      const tg = e.target.closest("[data-task-toggle]");
      if (tg) {
        const rawId = Number(tg.dataset.taskToggle);
        const nextDone = tg.dataset.done !== "1";
        const snap = cloneData(state.data);
        const t = (state.data?.tasks || []).find((x) => Number(x.id) === rawId);
        if (t) {
          t.completed = nextDone;
          if (nextDone) t.progress_pct = 100;
          syncTaskIntoRadar(state.data, t);
          patchTasksUI(state.data);
          if (nextDone) triggerMissionPop(`[data-task-toggle="${rawId}"]`);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/tasks/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify({ completed: nextDone }),
          });
        })().catch((err) => {
          if (snap) { state.data = snap; patchTasksUI(snap); }
          toast(`Sync failed: ${err.message}`);
        });
        return;
      }
      const del = e.target.closest("[data-task-del]");
      if (del) {
        const rawId = Number(del.dataset.taskDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.tasks = (state.data.tasks || []).filter((x) => Number(x.id) !== rawId);
          state.data.emergency_radar = (state.data.emergency_radar || []).filter((x) => Number(x.id) !== rawId);
          patchTasksUI(state.data);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/tasks/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
        })().catch((err) => {
          if (snap) { state.data = snap; patchTasksUI(snap); }
          toast(`Delete failed: ${err.message}`);
        });
        return;
      }
      const progBtn = e.target.closest("[data-task-prog]");
      if (progBtn) {
        const rawId = Number(progBtn.dataset.taskProg);
        const nextP = Number(progBtn.dataset.nextProg || 25);
        const snap = cloneData(state.data);
        const t = (state.data?.tasks || []).find((x) => Number(x.id) === rawId)
          || (state.data?.emergency_radar || []).find((x) => Number(x.id) === rawId);
        if (t) {
          t.progress_pct = nextP;
          t.completed = nextP >= 100;
          const tMain = (state.data?.tasks || []).find((x) => Number(x.id) === rawId);
          if (tMain) { tMain.progress_pct = nextP; tMain.completed = nextP >= 100; }
          syncTaskIntoRadar(state.data, t);
          patchTasksUI(state.data);
          if (nextP >= 100) triggerMissionPop(`[data-task-toggle="${rawId}"]`);
        }
        toast(nextP >= 100 ? "Task completed ✓" : `Progress ${nextP}%`);
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/tasks/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify({ progress_pct: nextP }),
          });
        })().catch((err) => {
          if (snap) { state.data = snap; patchTasksUI(snap); }
          toast(`Sync failed: ${err.message}`);
        });
        return;
      }
      const stDel = e.target.closest("[data-study-del]");
      if (stDel) {
        const rawId = Number(stDel.dataset.studyDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.study_logs = (state.data.study_logs || []).filter((x) => Number(x.id) !== rawId);
          patchStudyPracticeUI(state.data, false);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/study/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
        })().catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, false); }
          toast(`Delete failed: ${err.message}`);
        });
        return;
      }
      const prDel = e.target.closest("[data-pr-del]");
      if (prDel) {
        const rawId = Number(prDel.dataset.prDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.practice_logs = (state.data.practice_logs || []).filter((x) => Number(x.id) !== rawId);
          patchStudyPracticeUI(state.data, false);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/practice/logs/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
          loadPracticeProgression($("pr-select")?.value || "");
        })().catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, true); }
          toast(`Delete failed: ${err.message}`);
        });
        return;
      }
      const hEdit = e.target.closest("[data-habit-edit]");
      if (hEdit) {
        e.stopPropagation();
        const h = (state.data?.habits || []).find((x) => Number(x.id) === Number(hEdit.dataset.habitEdit));
        if (h) openHabitModal(h);
        return;
      }
      const hDel = e.target.closest("[data-habit-del]");
      if (hDel) {
        e.stopPropagation();
        const h = (state.data?.habits || []).find((x) => Number(x.id) === Number(hDel.dataset.habitDel));
        requestDeleteHabit(hDel.dataset.habitDel, h?.title || "");
        return;
      }
      const hToggle = e.target.closest("[data-habit-toggle]");
      if (hToggle) {
        e.stopPropagation();
        const rawId = Number(hToggle.dataset.habitToggle);
        const snap = cloneData(state.data);
        const h = (state.data?.habits || []).find((x) => Number(x.id) === rawId);
        if (!h) return;
        const nextDone = !h.completed;
        h.completed = nextDone;
        h.streak = Math.max(0, Number(h.streak || 0) + (nextDone ? 1 : -1));
        h.log_mode = state.data?.settings?.low_energy_mode ? "bare_minimum" : "full";
        patchHabitsUI(state.data);
        if (nextDone) triggerMissionPop(`[data-habit-toggle="${rawId}"]`);
        if (nextDone && h.log_category && h.log_category !== "none") {
          navigateToLogCategory(h.log_category, h.title);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/habits/${realId}/toggle?lite=1`, {
            method: "POST",
            body: JSON.stringify({ date: state.date, completed: nextDone }),
          });
        })().catch((err) => {
          if (snap) { state.data = snap; patchHabitsUI(snap); }
          toast(`Sync failed: ${err.message}`);
        });
        return;
      }
      const hDet = e.target.closest("[data-habit-detail]");
      if (hDet) {
        const hid = Number(hDet.dataset.habitDetail);
        if (hid > 0) openHabitDetail(hid);
      }
    });

    // Low-Energy / Bare-Minimum Mode toggle (Dashboard & Routines)
    const toggleLowEnergy = () => {
      const cur = !!state.data?.settings?.low_energy_mode;
      const snap = cloneData(state.data);
      if (state.data?.settings) {
        state.data.settings.low_energy_mode = !cur;
        patchHabitsUI(state.data);
      }
      toast(!cur ? "Low-Energy Mode ON (Bare-Minimum active)" : "Low-Energy Mode OFF (Full routines)");
      api("/api/settings/low-energy?lite=1", {
        method: "PUT",
        body: JSON.stringify({ enabled: !cur, date: state.date }),
      }).catch((err) => {
        if (snap) { state.data = snap; patchHabitsUI(snap); }
        toast(err.message);
      });
    };
    $("dash-low-energy-btn")?.addEventListener("click", toggleLowEnergy);
    $("routines-low-energy-btn")?.addEventListener("click", toggleLowEnergy);

    // 1–30 Day Rest & Reset Mode
    const openRestModal = () => {
      const rm = state.data?.rest_mode || {};
      $("rm-days").value = String(rm.days_total || 3);
      $("rm-days-lbl").textContent = `${$("rm-days").value} days`;
      const strat = rm.strategy || "freeze";
      document.querySelectorAll('input[name="rm-strategy"]').forEach((r) => (r.checked = r.value === strat));
      if ($("rm-end-btn")) $("rm-end-btn").style.display = rm.active ? "inline-flex" : "none";
      $("rest-modal").classList.add("open");
    };
    $("dash-rest-btn")?.addEventListener("click", openRestModal);
    $("routines-rest-btn")?.addEventListener("click", openRestModal);
    $("rm-days")?.addEventListener("input", () => {
      $("rm-days-lbl").textContent = `${$("rm-days").value} day${$("rm-days").value === "1" ? "" : "s"}`;
    });
    const endRestNow = () => {
      const strat = document.querySelector('input[name="rm-strategy"]:checked')?.value || (state.data?.rest_mode?.strategy || "freeze");
      const snap = cloneData(state.data);
      $("rest-modal").classList.remove("open");
      if (state.data) {
        state.data.rest_mode = { ...(state.data.rest_mode || {}), active: false, strategy: strat, days_remaining: 0 };
        if (strat === "gradual_reset") {
          (state.data.habits || []).forEach((h) => { h.difficulty_tier = 1; });
          if (state.data.settings) state.data.settings.low_energy_mode = true;
        }
        recomputeLocalSummary(state.data);
        persistLocalState(state.data);
        renderRestBanner(state.data);
        patchHabitsUI(state.data);
      }
      toast(strat === "gradual_reset" ? "Rest ended — resumed at Tier 1 / Bare-Minimum" : "Rest Mode ended");
      api("/api/settings/rest-mode?lite=1", {
        method: "PUT",
        body: JSON.stringify({ active: false, days: 1, strategy: strat, date: state.date }),
      }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderRestBanner(snap); patchHabitsUI(snap); }
        toast(err.message);
      });
    };
    $("rm-end-btn")?.addEventListener("click", endRestNow);
    document.addEventListener("click", (e) => {
      if (e.target.closest("[data-end-rest]")) {
        endRestNow();
        return;
      }
      const lvlBtn = e.target.closest("[data-habit-levelup]");
      if (lvlBtn) {
        e.stopPropagation();
        const hid = Number(lvlBtn.dataset.habitLevelup);
        const h = (state.data?.habits || []).find((x) => Number(x.id) === hid);
        if (h) {
          const snap = cloneData(state.data);
          const nextT = Math.min((h.difficulty_tiers || []).length || h.difficulty_tier + 1, h.difficulty_tier + 1);
          h.difficulty_tier = nextT;
          if ((h.difficulty_tiers || [])[nextT - 1]) h.current_tier_label = h.difficulty_tiers[nextT - 1];
          h.level_up_eligible = h.streak >= 7 && (!(h.difficulty_tiers || []).length || nextT < h.difficulty_tiers.length);
          patchHabitsUI(state.data);
          toast(`${h.title} leveled up to Tier ${nextT} ↑`);
          api(`/api/habits/${hid}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify({ difficulty_tier: nextT }),
          }).catch((err) => {
            if (snap) { state.data = snap; patchHabitsUI(snap); }
            toast(err.message);
          });
        }
      }
    });
    $("rest-modal-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const days = Math.max(1, Math.min(30, Number($("rm-days").value || 3)));
      const strategy = document.querySelector('input[name="rm-strategy"]:checked')?.value || "freeze";
      const snap = cloneData(state.data);
      const endDt = shiftISO(state.date, days - 1);
      $("rest-modal").classList.remove("open");
      if (state.data) {
        state.data.rest_mode = {
          ...(state.data.rest_mode || {}),
          active: true,
          strategy,
          start_date: state.date,
          end_date: endDt,
          days_total: days,
          days_remaining: days,
        };
        recomputeLocalSummary(state.data);
        persistLocalState(state.data);
        renderRestBanner(state.data);
        patchHabitsUI(state.data);
      }
      toast(`Rest & Reset active for ${days}d ✓`);
      api("/api/settings/rest-mode?lite=1", {
        method: "PUT",
        body: JSON.stringify({ active: true, days, strategy, date: state.date }),
      }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderRestBanner(snap); patchHabitsUI(snap); }
        toast(err.message);
      });
    });

    // Monthly Review Navigation & AI Generation
    $("plan-review-btn")?.addEventListener("click", () => {
      setTab("more");
      setMoreSub("review");
    });
    $("mr-generate-btn")?.addEventListener("click", async () => {
      $("mr-generate-btn").disabled = true;
      $("mr-generate-btn").textContent = "Synthesizing…";
      try {
        const res = await api(`/api/monthly-review?date=${encodeURIComponent(state.date)}`, { method: "POST" });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Monthly Executive Review ready ✓");
      } catch (err) { toast(err.message); }
      finally { $("mr-generate-btn").disabled = false; $("mr-generate-btn").textContent = "Generate Review"; }
    });

    const openLapseModal = (prefillIdx = 0) => {
      const sel = $("lm-target-sel");
      const lapsed = state.data?.lapsed_items || [];
      const habits = state.data?.habits || [];
      const options = [];
      lapsed.forEach((x) => {
        options.push({
          label: `${x.target_name} (${x.days_lapsed}d pause)`,
          target_name: x.target_name,
          target_type: x.target_type || "habit",
          habit_id: x.habit_id || "",
          days_lapsed: x.days_lapsed || 14,
        });
      });
      if (!lapsed.some((x) => x.target_type === "gym")) {
        options.push({ label: "Gym Workout (PPL)", target_name: "Gym Workout", target_type: "gym", habit_id: "", days_lapsed: 14 });
      }
      habits.forEach((h) => {
        if (!lapsed.some((x) => Number(x.habit_id) === Number(h.id))) {
          options.push({ label: h.title, target_name: h.title, target_type: "habit", habit_id: h.id, days_lapsed: 14 });
        }
      });
      options.push({ label: "Custom…", target_name: "__custom__", target_type: "habit", habit_id: "", days_lapsed: 14 });
      if (sel) {
        sel.innerHTML = options
          .map(
            (o, i) =>
              `<option value="${i}" data-name="${esc(o.target_name)}" data-type="${esc(o.target_type)}" data-hid="${esc(o.habit_id)}" data-days="${o.days_lapsed}">${esc(o.label)}</option>`
          )
          .join("");
        sel.selectedIndex = Math.min(prefillIdx, Math.max(0, options.length - 1));
      }
      if ($("lm-custom-wrap")) $("lm-custom-wrap").style.display = sel?.selectedOptions?.[0]?.dataset?.name === "__custom__" ? "block" : "none";
      if ($("lm-reason")) $("lm-reason").value = "";
      if ($("lm-solution-box")) $("lm-solution-box").style.display = "none";
      $("lapse-modal")?.classList.add("open");
    };
    $("dash-lapse-banner")?.addEventListener("click", (e) => {
      if (e.target.closest("#open-lapse-btn")) openLapseModal(0);
    });
    $("vault-new-btn")?.addEventListener("click", () => openLapseModal(0));
    $("lm-target-sel")?.addEventListener("change", () => {
      const opt = $("lm-target-sel").selectedOptions?.[0];
      if ($("lm-custom-wrap")) $("lm-custom-wrap").style.display = opt?.dataset?.name === "__custom__" ? "block" : "none";
    });
    $("lapse-modal-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const opt = $("lm-target-sel")?.selectedOptions?.[0];
      let targetName = opt?.dataset?.name || "Habit";
      if (targetName === "__custom__") targetName = $("lm-target-custom")?.value?.trim() || "Custom Routine";
      const targetType = opt?.dataset?.type || "habit";
      const habitId = opt?.dataset?.hid ? Number(opt.dataset.hid) : null;
      const daysLapsed = Number(opt?.dataset?.days || 14);
      const reason = $("lm-reason")?.value?.trim();
      if (!reason) return;
      const btn = $("lm-submit-btn");
      if (btn) { btn.disabled = true; btn.textContent = "Generating Strategy…"; }
      try {
        const res = await api("/api/lessons", {
          method: "POST",
          body: JSON.stringify({
            target_name: targetName,
            target_type: targetType,
            habit_id: habitId,
            days_lapsed: daysLapsed,
            reason,
            date: state.date,
          }),
        });
        if ($("lm-solution-box") && res.lesson?.solution) {
          $("lm-solution-box").style.display = "block";
          $("lm-solution-box").innerHTML = `<strong>Saved to Experience Vault ✓</strong><div style="margin-top:4px;">${esc(res.lesson.solution)}</div>`;
        }
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Lesson saved to Experience Vault ✓");
      } catch (err) { toast(err.message); }
      finally { if (btn) { btn.disabled = false; btn.textContent = "Generate Strategy & Save"; } }
    });
    let vaultTimer = null;
    $("vault-search")?.addEventListener("input", () => {
      clearTimeout(vaultTimer);
      vaultTimer = setTimeout(async () => {
        const q = $("vault-search").value.trim();
        const res = await api(`/api/lessons?q=${encodeURIComponent(q)}`);
        renderVaultLessons(res.lessons || []);
      }, 180);
    });
    $("vault-list")?.addEventListener("click", (e) => {
      const delBtn = e.target.closest("[data-lesson-del]");
      if (!delBtn) return;
      const id = Number(delBtn.dataset.lessonDel);
      const snap = cloneData(state.data);
      if (state.data?.lapse_lessons) {
        state.data.lapse_lessons = state.data.lapse_lessons.filter((x) => Number(x.id) !== id);
        persistLocalState(state.data);
        const q = $("vault-search")?.value?.trim().toLowerCase() || "";
        const shown = q
          ? state.data.lapse_lessons.filter((l) => `${l.target_name} ${l.reason} ${l.solution}`.toLowerCase().includes(q))
          : state.data.lapse_lessons;
        renderVaultLessons(shown);
      }
      toast("Lesson removed");
      api(`/api/lessons/${id}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" })
        .catch((err) => {
          if (snap) { state.data = snap; persistLocalState(snap); renderVaultLessons(snap.lapse_lessons || []); }
          toast(`Delete failed: ${err.message}`);
        });
    });

    // Modals
    document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => $(b.dataset.close).classList.remove("open")));
    document.querySelectorAll(".modal-backdrop").forEach((bd) => bd.addEventListener("click", (e) => { if (e.target === bd) bd.classList.remove("open"); }));

    const openTaskModal = () => {
      $("tm-date").value = state.date;
      if ($("tm-deadline")) $("tm-deadline").value = state.date;
      if ($("tm-imp")) $("tm-imp").value = "5";
      if ($("tm-prog")) $("tm-prog").value = "0";
      $("task-modal").classList.add("open");
    };
    $("dash-add-task-btn").addEventListener("click", openTaskModal);
    $("plan-new-task-btn").addEventListener("click", openTaskModal);

    // Routine Create / Edit Modal & Difficulty Tiers
    $("dash-add-routine-btn")?.addEventListener("click", () => openHabitModal(null));
    $("new-habit-btn")?.addEventListener("click", () => openHabitModal(null));
    $("hd-edit-btn")?.addEventListener("click", () => {
      const h = (state.data?.habits || []).find((x) => Number(x.id) === Number(activeHabitId));
      $("habit-detail-modal").classList.remove("open");
      if (h) openHabitModal(h);
    });
    $("hd-tiers-bar")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-set-tier]");
      if (!btn || !activeHabitId) return;
      const tier = Number(btn.dataset.setTier);
      const snap = cloneData(state.data);
      const h = (state.data?.habits || []).find((x) => Number(x.id) === Number(activeHabitId));
      if (h) {
        h.difficulty_tier = tier;
        if ((h.difficulty_tiers || [])[tier - 1]) h.current_tier_label = h.difficulty_tiers[tier - 1];
        patchHabitsUI(state.data);
      }
      document.querySelectorAll("#hd-tiers-bar [data-set-tier]").forEach((x) => x.classList.toggle("active", Number(x.dataset.setTier) === tier));
      toast(`Adjusted to Tier ${tier} ✓`);
      api(`/api/habits/${activeHabitId}?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "PATCH",
        body: JSON.stringify({ difficulty_tier: tier }),
      }).catch((err) => {
        if (snap) { state.data = snap; patchHabitsUI(snap); }
        toast(err.message);
      });
    });
    $("hd-levelup-btn")?.addEventListener("click", async () => {
      if (!activeHabitId) return;
      $("hd-levelup-btn").disabled = true;
      $("hd-levelup-btn").textContent = "Checking…";
      try {
        const res = await api(`/api/habits/${activeHabitId}/level-up-suggest?end_date=${encodeURIComponent(state.date)}`, { method: "POST" });
        $("hd-advice-box").innerHTML = `
          <div><strong>${res.ready ? "建議升級 ↑" : "建議先穩定節奏"} (Tier ${res.suggested_tier}: ${esc(res.suggested_label)})</strong></div>
          <div style="margin-top:6px;">${esc(res.rationale)}</div>
          ${res.ready ? `<button id="hd-apply-lvl" class="btn-primary" type="button" style="margin-top:8px;height:30px;font-size:0.76rem;">Apply Tier ${res.suggested_tier}</button>` : ""}`;
        $("hd-apply-lvl")?.addEventListener("click", async () => {
          const snap = cloneData(state.data);
          const h = (state.data?.habits || []).find((x) => Number(x.id) === Number(activeHabitId));
          if (h) {
            h.difficulty_tier = res.suggested_tier;
            if ((h.difficulty_tiers || [])[res.suggested_tier - 1]) h.current_tier_label = h.difficulty_tiers[res.suggested_tier - 1];
            patchHabitsUI(state.data);
          }
          toast(`Upgraded to Tier ${res.suggested_tier} ✓`);
          api(`/api/habits/${activeHabitId}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify({ difficulty_tier: res.suggested_tier }),
          }).catch((err) => {
            if (snap) { state.data = snap; patchHabitsUI(snap); }
            toast(err.message);
          });
        });
      } catch (err) { toast(err.message); }
      finally { $("hd-levelup-btn").disabled = false; $("hd-levelup-btn").textContent = "Level-Up Check"; }
    });
    $("hm-daily-btn")?.addEventListener("click", () => setHabitModalRecurrence("daily"));
    $("hm-days-row")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-day]");
      if (!btn) return;
      btn.classList.toggle("active");
      const activeCount = document.querySelectorAll("#hm-days-row [data-day].active").length;
      if (activeCount === 0) btn.classList.add("active");
      $("hm-daily-btn")?.classList.toggle("active", document.querySelectorAll("#hm-days-row [data-day].active").length === 7);
    });
    $("cm-confirm-btn")?.addEventListener("click", async () => {
      if (pendingWipeAll) {
        pendingWipeAll = false;
        const btn = $("cm-confirm-btn");
        if (btn) btn.disabled = true;
        try {
          const res = await api(`/api/admin/wipe-data?date=${encodeURIComponent(state.date)}`, { method: "POST" });
          $("confirm-modal")?.classList.remove("open");
          state.chatCache = { coach: null, reader: null, planner: null };
          state.scheduleRange = { start: "", end: "", by_date: {} };
          if (res.today) {
            state.data = res.today;
            renderAll(res.today);
          } else {
            await loadSnapshot();
          }
          await loadChat(state.chatRoom);
          toast("All data wiped — clean slate ready ✓");
        } catch (err) {
          toast(`Wipe failed: ${err.message}`);
        } finally {
          if (btn) btn.disabled = false;
        }
        return;
      }
      if (!pendingDeleteHabitId) return;
      const rawId = Number(pendingDeleteHabitId);
      pendingDeleteHabitId = null;
      const snap = cloneData(state.data);
      $("confirm-modal")?.classList.remove("open");
      $("habit-modal")?.classList.remove("open");
      if (state.data) {
        state.data.habits = (state.data.habits || []).filter((x) => Number(x.id) !== rawId);
        patchHabitsUI(state.data);
      }
      toast("Routine deleted ✓");
      (async () => {
        const realId = await resolveRealId(rawId);
        if (!(realId > 0)) return;
        await api(`/api/habits/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
      })().catch((err) => {
        if (snap) { state.data = snap; patchHabitsUI(snap); }
        toast(`Delete failed: ${err.message}`);
      });
    });
    $("hm-delete-btn")?.addEventListener("click", () => {
      if (!editingHabitId) return;
      requestDeleteHabit(editingHabitId, $("hm-title")?.value?.trim() || "");
    });
    $("hm-redirect-seg")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-hm-redirect]");
      if (!btn) return;
      hmLogCatManual = true;
      setHabitRedirectUI(btn.dataset.hmRedirect === "1");
    });
    $("hm-log-cat")?.addEventListener("change", () => {
      hmLogCatManual = true;
    });
    $("hm-title")?.addEventListener("input", () => {
      if (editingHabitId || hmLogCatManual) return;
      const inferred = inferLogCategory($("hm-title").value);
      setHabitRedirectUI(inferred !== "none", inferred !== "none" ? inferred : null);
    });
    const METRIC_LADDER_DEFAULTS = {
      steps: [2000, 5000, 7000, 10000],
      study_minutes: [15, 30, 60, 90],
      protein_g: [60, 100, 130, 150],
      screen_time: [180, 120, 90, 60],
    };
    $("hm-metric-type")?.addEventListener("change", () => {
      const m = $("hm-metric-type").value;
      const defs = METRIC_LADDER_DEFAULTS[m];
      if (!defs) return;
      if (!$("hm-dummy-num")?.value) $("hm-dummy-num").value = String(defs[0]);
      if (!$("hm-tier1-num")?.value) $("hm-tier1-num").value = String(defs[1]);
      if (!$("hm-tier2-num")?.value) $("hm-tier2-num").value = String(defs[2]);
      if (!$("hm-tier3-num")?.value) $("hm-tier3-num").value = String(defs[3]);
    });
    document.addEventListener("click", (e) => {
      const dis = e.target.closest("[data-dismiss-evo]");
      if (!dis) return;
      e.stopPropagation();
      const hid = Number(dis.dataset.dismissEvo);
      const h = (state.data?.habits || []).find((x) => Number(x.id) === hid);
      if (h) {
        h.evolution_notice = "";
        patchHabitsUI(state.data);
      }
      api(`/api/habits/${hid}?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "PATCH",
        body: JSON.stringify({ evolution_notice: "" }),
      }).catch(() => {});
    });
    $("habit-modal-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const days = Array.from(document.querySelectorAll("#hm-days-row [data-day].active")).map((b) => b.dataset.day);
      const recurrence = days.length === 7 || days.length === 0 ? "daily" : days.join(",");
      const tiers = [$("hm-tier-1")?.value.trim(), $("hm-tier-2")?.value.trim(), $("hm-tier-3")?.value.trim()].filter(Boolean);
      const metric_type = $("hm-metric-type")?.value || "manual";
      const dummy_target = Number($("hm-dummy-num")?.value || 0);
      const tier1_target = Number($("hm-tier1-num")?.value || 0);
      const tier2_target = Number($("hm-tier2-num")?.value || 0);
      const tier3_target = Number($("hm-tier3-num")?.value || 0);
      const payload = {
        title: $("hm-title").value.trim(),
        bare_minimum: $("hm-bare").value.trim(),
        routine_period: $("hm-period").value,
        scheduled_time: $("hm-time").value || "",
        recurrence,
        difficulty_tier: Number($("hm-tier-sel")?.value || 1),
        difficulty_tiers: tiers,
        metric_type,
        dummy_target,
        tier1_target,
        tier2_target,
        tier3_target,
        log_category: hmRedirectEnabled ? ($("hm-log-cat")?.value || "gym") : "none",
        target_label: recurrence === "daily" ? "Daily" : recurrenceLabel(recurrence),
      };
      const snap = cloneData(state.data);
      const editId = editingHabitId ? Number(editingHabitId) : null;
      $("habit-modal").classList.remove("open");

      if (editId) {
        const h = (state.data?.habits || []).find((x) => Number(x.id) === editId);
        if (h) {
          Object.assign(h, payload, {
            difficulty_tier: tiers.length ? Math.min(payload.difficulty_tier, tiers.length) : payload.difficulty_tier,
            current_tier_label: tiers[Math.max(0, (payload.difficulty_tier || 1) - 1)] || payload.title,
          });
          patchHabitsUI(state.data);
        }
        toast("Routine updated ✓");
        (async () => {
          const realId = await resolveRealId(editId);
          if (!(realId > 0)) return;
          await api(`/api/habits/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, {
            method: "PATCH",
            body: JSON.stringify(payload),
          });
        })().catch((err) => {
          if (snap) { state.data = snap; patchHabitsUI(snap); }
          toast(`Update failed: ${err.message}`);
        });
      } else {
        const tempId = -Date.now();
        const optHabit = {
          id: tempId,
          ...payload,
          icon: "check",
          color: "sage",
          sort_order: 999,
          completed: false,
          log_mode: "",
          streak: 0,
          best_streak: 0,
          current_tier_label: tiers[Math.max(0, (payload.difficulty_tier || 1) - 1)] || payload.title,
          level_up_eligible: false,
          scheduled_today: habitAppliesToday(recurrence, state.date),
          percentile_label: "",
        };
        if (state.data) {
          state.data.habits = [...(state.data.habits || []), optHabit];
          patchHabitsUI(state.data);
        }
        toast("Routine created ✓");
        const p = api(`/api/habits?date=${encodeURIComponent(state.date)}&lite=1`, {
          method: "POST",
          body: JSON.stringify(payload),
        }).then((res) => {
          const realId = Number(res.id || 0);
          const item = (state.data?.habits || []).find((x) => Number(x.id) === tempId);
          if (item && realId > 0) {
            item.id = realId;
            patchHabitsUI(state.data);
          }
          return realId;
        }).catch((err) => {
          if (snap) { state.data = snap; patchHabitsUI(snap); }
          toast(`Save failed: ${err.message}`);
          return 0;
        });
        pendingCreates.set(tempId, p);
      }
    });

    $("task-modal-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const tDate = $("tm-date").value || state.date;
      const prog = Number($("tm-prog")?.value || 0);
      const body = {
        date: tDate,
        title: $("tm-title").value.trim(),
        scheduled_time: $("tm-time").value || "",
        duration_min: Number($("tm-dur").value || 45),
        category: $("tm-cat").value,
        importance: Number($("tm-imp")?.value || 5),
        deadline_date: $("tm-deadline")?.value || "",
        progress_pct: prog,
      };
      $("tm-title").value = "";
      $("task-modal").classList.remove("open");
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      const optTask = computeTaskUrgencyLocal(
        { id: tempId, ...body, sort_order: 999, completed: prog >= 100 },
        state.date
      );
      if (state.data && tDate === state.date) {
        state.data.tasks = [...(state.data.tasks || []), optTask];
        syncTaskIntoRadar(state.data, optTask);
        patchTasksUI(state.data);
      } else if (state.data) {
        syncTaskIntoRadar(state.data, optTask);
        renderEmergencyRadar(state.data);
      }
      toast("Task scheduled");
      const p = api("/api/tasks?lite=1", {
        method: "POST",
        body: JSON.stringify(body),
      }).then((res) => {
        const realId = Number(res.id || 0);
        const item = (state.data?.tasks || []).find((x) => Number(x.id) === tempId);
        if (item && realId > 0) {
          item.id = realId;
          syncTaskIntoRadar(state.data, item);
          patchTasksUI(state.data);
        }
        return realId;
      }).catch((err) => {
        if (snap) { state.data = snap; patchTasksUI(snap); }
        toast(`Task save failed: ${err.message}`);
        return 0;
      });
      pendingCreates.set(tempId, p);
    });

    // Slide-Over Page-Companion 3s Poller & Banner
    function renderCompanionBanner(cap) {
      const banner = $("companion-live-banner");
      if (!banner) return;
      if (!cap || !cap.id) {
        banner.style.display = "none";
        banner.innerHTML = "";
        return;
      }
      banner.style.display = "flex";
      const safeTitle = esc(cap.title || "Shared Page");
      const safeUrl = esc(cap.url || "");
      banner.innerHTML = `
        <div style="min-width:0;flex:1;">
          <div style="font-weight:600;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">📄 ${safeTitle}</div>
          ${safeUrl ? `<div style="font-size:0.7rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"><a href="${safeUrl}" target="_blank" rel="noopener">${safeUrl}</a></div>` : ""}
        </div>
        <span class="badge badge-accent" style="flex-shrink:0;">Synced</span>`;
    }

    async function pollCompanionOnce() {
      const modalOpen = $("coach-modal")?.classList.contains("open");
      if ((!modalOpen && !state.companionMode) || state.companionBusy) return;
      try {
        const res = await api("/api/companion-latest");
        const cap = res?.capture;
        if (!cap || !cap.id) return;
        if (state.data) state.data.latest_companion = cap;
        if (state.chatRoom === "reader") renderCompanionBanner(cap);
        if (Number(cap.id) > Number(state.companionLastId || 0)) {
          state.companionLastId = Number(cap.id);
          await setChatRoom("reader");
          if ((cap.ai_advice || "").trim()) {
            const msg = { role: "assistant", content: `📄 **Companion Loaded:** ${cap.title}\n\n${cap.ai_advice}` };
            appendMsg(msg);
            if (!Array.isArray(state.chatCache.reader)) state.chatCache.reader = [];
            state.chatCache.reader.push(msg);
            return;
          }
          state.companionBusy = true;
          const typingEl = document.createElement("div");
          typingEl.className = "msg msg-assistant";
          typingEl.innerHTML = `<div class="msg-bubble typing-bubble"><span></span><span></span><span></span></div>`;
          $("coach-messages")?.appendChild(typingEl);
          if ($("coach-messages")) $("coach-messages").scrollTop = $("coach-messages").scrollHeight;
          try {
            const adv = await api(`/api/companion/${cap.id}/advise`, {
              method: "POST",
              body: JSON.stringify({ date: state.date, save_to_chat: true }),
            });
            typingEl.remove();
            if (adv.capture) renderCompanionBanner(adv.capture);
            const msg = adv.assistant_message || (adv.advice ? { role: "assistant", content: adv.advice } : null);
            if (msg) {
              if (state.chatRoom === "reader") appendMsg(msg);
              if (!Array.isArray(state.chatCache.reader)) state.chatCache.reader = [];
              state.chatCache.reader.push(msg);
              if (msg.content) speak(msg.content);
            }
            toast("New Safari page analyzed in Reader Room ✓");
          } catch (err) {
            typingEl.remove();
            toast(`Companion advice error: ${err.message}`);
          } finally {
            state.companionBusy = false;
          }
        }
      } catch (_) {}
    }

    function startCompanionPoll() {
      if ($("companion-poll-badge")) $("companion-poll-badge").style.display = "inline-flex";
      if (state.chatRoom === "reader" && state.data?.latest_companion) renderCompanionBanner(state.data.latest_companion);
      pollCompanionOnce();
      if (!state.companionPollTimer) {
        state.companionPollTimer = setInterval(pollCompanionOnce, 3000);
      }
    }

    function stopCompanionPoll() {
      if (state.companionMode) return;
      if (state.companionPollTimer) {
        clearInterval(state.companionPollTimer);
        state.companionPollTimer = null;
      }
      if ($("companion-poll-badge")) $("companion-poll-badge").style.display = "none";
    }

    $("coach-close-btn")?.addEventListener("click", () => stopCompanionPoll());

    document.querySelectorAll("[data-chat-room]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setChatRoom(btn.dataset.chatRoom);
      });
    });

    $("chat-clear-btn")?.addEventListener("click", () => {
      const r = state.chatRoom || "coach";
      const prevMsgs = state.chatCache[r] ? [...state.chatCache[r]] : null;
      state.chatCache[r] = [];
      renderChatMessages([], r);
      toast(`Cleared ${CHAT_ROOM_META[r]?.title || r} history`);
      api(`/api/chat?date=${encodeURIComponent(state.date)}&room=${encodeURIComponent(r)}`, { method: "DELETE" })
        .catch((err) => {
          if (prevMsgs) {
            state.chatCache[r] = prevMsgs;
            if (state.chatRoom === r) renderChatMessages(prevMsgs, r);
          }
          toast(`Clear failed: ${err.message}`);
        });
    });

    // Dashboard Coach Trigger + 3 Quick-Action Pills
    const openCoach = (prefill = "", room = null) => {
      $("coach-modal").classList.add("open");
      if (room && CHAT_ROOM_META[room]) {
        setChatRoom(room);
      } else {
        renderChatRoomUI();
      }
      if (prefill) $("coach-input").value = prefill;
      startCompanionPoll();
      setTimeout(() => $("coach-input").focus(), 100);
    };
    $("open-coach-btn").addEventListener("click", () => openCoach());
    $("dash-coach-trigger").addEventListener("click", () => openCoach());

    $("pill-close-day").addEventListener("click", () => {
      openCoach("Help me close the day: review what I finished today and suggest a wind-down note.", "coach");
      $("coach-form").requestSubmit();
    });
    $("pill-log-state").addEventListener("click", () => {
      setTab("more");
      setMoreSub("wellbeing");
    });
    $("pill-plan-day").addEventListener("click", async () => {
      $("pill-plan-day").disabled = true;
      $("pill-plan-day").textContent = "Planning…";
      try {
        const res = await api("/api/smart-plan", { method: "POST", body: JSON.stringify({ date: state.date, apply_schedule: true }) });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Day plan updated");
        if (res.plan?.briefing) speak(res.plan.briefing);
      } catch (err) { toast(err.message); }
      finally { $("pill-plan-day").disabled = false; $("pill-plan-day").textContent = "Plan my day"; }
    });

    $("ai-auto-week-btn").addEventListener("click", () => {
      openCoach("Plan my week around gym and study with specific dates and times", "planner");
      $("coach-form").requestSubmit();
    });

    // Quick Log & Room Prompt Delegation
    $("coach-room-pills")?.addEventListener("click", (e) => {
      if (e.target.closest("[data-open-quicklog]")) {
        $("quicklog-modal").classList.add("open");
        return;
      }
      const pBtn = e.target.closest("[data-coach-prompt]");
      if (pBtn) {
        $("coach-input").value = pBtn.dataset.coachPrompt || "";
        $("coach-input").focus();
      }
    });
    document.querySelectorAll("[data-ql-sub]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sub = btn.dataset.qlSub;
        document.querySelectorAll("[data-ql-sub]").forEach((x) => x.classList.toggle("active", x === btn));
        document.querySelectorAll(".ql-sub").forEach((s) => (s.style.display = s.id === `ql-sub-${sub}` ? "block" : "none"));
      });
    });

    $("ql-pr-select")?.addEventListener("change", () => {
      const opt = $("ql-pr-select").selectedOptions?.[0];
      if ($("ql-pr-unit-lbl") && opt) {
        $("ql-pr-unit-lbl").textContent = `Metric (${opt.dataset.unit || "score"})`;
      }
    });

    $("ql-open-prog-btn")?.addEventListener("click", () => {
      $("quicklog-modal").classList.remove("open");
      setTab("more");
      setMoreSub("practice");
    });

    $("ql-study-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = {
        date: state.date,
        subject: $("ql-st-subj").value.trim(),
        duration_min: Number($("ql-st-dur").value || 45),
        focus_rating: Number($("ql-st-focus").value || 8),
        notes: $("ql-st-notes").value.trim(),
      };
      $("ql-st-subj").value = ""; $("ql-st-notes").value = "";
      $("quicklog-modal").classList.remove("open");
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.study_logs = [{ id: tempId, ...body }, ...(state.data.study_logs || [])];
        patchStudyPracticeUI(state.data, false);
      }
      toast("Study session logged ✓");
      const p = api("/api/study?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.study_logs || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchStudyPracticeUI(state.data, false); }
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, false); }
          toast(`Study save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    $("ql-practice-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const opt = $("ql-pr-select").selectedOptions?.[0];
      const skill = $("ql-pr-select").value;
      const unit = opt?.dataset?.unit || "score";
      const body = {
        date: state.date,
        skill_name: skill,
        duration_min: Number($("ql-pr-dur").value || 30),
        metric_value: Number($("ql-pr-val").value || 0),
        metric_unit: unit,
        notes: $("ql-pr-notes").value.trim(),
      };
      $("ql-pr-val").value = ""; $("ql-pr-notes").value = "";
      $("quicklog-modal").classList.remove("open");
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.practice_logs = [{ id: tempId, ...body }, ...(state.data.practice_logs || [])];
        patchStudyPracticeUI(state.data, false);
      }
      toast(`${skill} practice logged ✓`);
      const p = api("/api/practice/logs?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.practice_logs || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) item.id = res.id;
          if ($("pr-select")?.value === skill) loadPracticeProgression(skill);
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, false); }
          toast(`Practice save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    // Study & Practice Progression Page Forms
    $("pr-select")?.addEventListener("change", () => loadPracticeProgression($("pr-select").value));

    $("pr-log-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const opt = $("pr-select").selectedOptions?.[0];
      const skill = $("pr-select").value;
      const unit = opt?.dataset?.unit || "score";
      const body = {
        date: state.date,
        skill_name: skill,
        duration_min: Number($("pr-dur").value || 30),
        metric_value: Number($("pr-val").value || 0),
        metric_unit: unit,
        notes: $("pr-notes").value.trim(),
      };
      $("pr-val").value = ""; $("pr-notes").value = "";
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.practice_logs = [{ id: tempId, ...body }, ...(state.data.practice_logs || [])];
        patchStudyPracticeUI(state.data, false);
      }
      toast(`${skill} logged ✓`);
      const p = api("/api/practice/logs?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.practice_logs || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) item.id = res.id;
          loadPracticeProgression(skill);
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, false); }
          toast(`Practice save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    $("pr-new-skill-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const name = $("pr-skill-name").value.trim();
      const unit = $("pr-skill-unit").value.trim() || "score";
      if (!name) return;
      $("pr-skill-name").value = "";
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      const optSkill = { id: tempId, name, metric_unit: unit, target_label: "" };
      if (state.data) {
        const list = state.data.practice_skills || [];
        if (!list.some((s) => s.name.toLowerCase() === name.toLowerCase())) {
          state.data.practice_skills = [...list, optSkill];
        }
        patchStudyPracticeUI(state.data, false);
        if ($("pr-select")) $("pr-select").value = name;
        if ($("ql-pr-select")) $("ql-pr-select").value = name;
      }
      toast(`Added skill: ${name} ✓`);
      api(`/api/practice/skills?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "POST",
        body: JSON.stringify({ name, metric_unit: unit }),
      })
        .then((res) => {
          if (res.skill && state.data?.practice_skills) {
            const idx = state.data.practice_skills.findIndex((s) => Number(s.id) === tempId || s.name.toLowerCase() === name.toLowerCase());
            if (idx !== -1) state.data.practice_skills[idx] = res.skill;
            persistLocalState(state.data);
          }
          loadPracticeProgression(name);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, true); }
          toast(`Skill add failed: ${err.message}`);
        });
    });

    $("study-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = {
        date: state.date,
        subject: $("st-subj").value.trim(),
        duration_min: Number($("st-dur").value || 45),
        focus_rating: Number($("st-focus").value || 8),
        notes: $("st-notes").value.trim(),
      };
      $("st-subj").value = ""; $("st-notes").value = "";
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.study_logs = [{ id: tempId, ...body }, ...(state.data.study_logs || [])];
        patchStudyPracticeUI(state.data, false);
      }
      toast("Study session saved ✓");
      const p = api("/api/study?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.study_logs || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchStudyPracticeUI(state.data, false); }
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchStudyPracticeUI(snap, false); }
          toast(`Study save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    document.addEventListener("click", async (e) => {
      const wb = e.target.closest("[data-water]");
      if (wb) {
        const ml = Number(wb.dataset.water);
        const snap = cloneData(state.data);
        const tempId = -Date.now();
        if (state.data) {
          state.data.water = [{ id: tempId, date: state.date, amount_ml: ml }, ...(state.data.water || [])];
          patchHealthUI(state.data, false);
        }
        toast(`+${ml} ml water`);
        api("/api/water?lite=1", { method: "POST", body: JSON.stringify({ date: state.date, amount_ml: ml }) })
          .then((res) => {
            const item = (state.data?.water || []).find((x) => Number(x.id) === tempId);
            if (item && res.id) item.id = res.id;
          })
          .catch((err) => {
            if (snap) { state.data = snap; patchHealthUI(snap, false); }
            toast(`Water save failed: ${err.message}`);
          });
      }
    });

    $("ql-meal-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { date: state.date, name: $("ql-meal-name").value.trim(), calories: Number($("ql-meal-cal").value), protein_g: 0, carbs_g: 0, fat_g: 0, meal: "lunch" };
      $("ql-meal-name").value = ""; $("ql-meal-cal").value = "";
      $("quicklog-modal").classList.remove("open");
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.nutrition = [{ id: tempId, ...body }, ...(state.data.nutrition || [])];
        patchHealthUI(state.data, false);
      }
      toast("Meal logged");
      const p = api("/api/nutrition?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.nutrition || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchHealthUI(state.data, false); }
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Meal save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    $("ql-wo-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { date: state.date, exercise: $("ql-wo-ex").value.trim(), sets: Number($("ql-wo-sets").value), reps: Number($("ql-wo-reps").value), weight_kg: Number($("ql-wo-kg").value) };
      $("ql-wo-ex").value = "";
      $("quicklog-modal").classList.remove("open");
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.workouts = [{ id: tempId, ...body }, ...(state.data.workouts || [])];
        patchHealthUI(state.data, false);
      }
      toast("Workout logged");
      const p = api("/api/workouts?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.workouts || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchHealthUI(state.data, false); }
          loadProgression(body.exercise);
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Workout save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    $("hd-advice-btn").addEventListener("click", async () => {
      if (!activeHabitId) return;
      $("hd-advice-btn").disabled = true;
      $("hd-advice-btn").textContent = "Analyzing…";
      try {
        const res = await api(`/api/habits/${activeHabitId}/advice?end_date=${encodeURIComponent(state.date)}`, { method: "POST" });
        $("hd-advice-box").innerHTML = `<div><strong>規律觀察：</strong>${esc(res.pattern)}</div><div style="margin-top:6px;">${esc(res.advice)}</div><div style="margin-top:6px;color:var(--accent);"><strong>今日微行動：</strong>${esc(res.tip)}</div>`;
      } catch (err) { toast(err.message); }
      finally { $("hd-advice-btn").disabled = false; $("hd-advice-btn").textContent = "Analyze & Give Advice"; }
    });

    $("health-date-prev").addEventListener("click", async () => { state.date = shiftISO(state.date, -1); await loadSnapshot(); });
    $("health-date-next").addEventListener("click", async () => { state.date = shiftISO(state.date, 1); await loadSnapshot(); });
    $("health-date-lbl").addEventListener("click", async () => {
      state.logicalToday = getLogicalTodayHKT();
      state.date = state.logicalToday;
      await loadSnapshot();
    });

    $("bw-save-btn").addEventListener("click", () => {
      const val = Math.round(Number($("bw-input").value) * 10) / 10;
      if (!val || val < 25) return toast("Enter valid weight (kg)");
      const snap = cloneData(state.data);
      if (state.data) {
        state.data.body_weight = { date: state.date, weight_kg: val };
        if (state.data.summary) state.data.summary.body_weight_kg = val;
        patchHealthUI(state.data, false);
      }
      toast(`Body weight saved: ${val} kg ✓`);
      api("/api/body-weight?lite=1", {
        method: "PUT",
        body: JSON.stringify({ date: state.date, weight_kg: val }),
      }).catch((err) => {
        if (snap) { state.data = snap; patchHealthUI(snap, false); }
        toast(`Weight save failed: ${err.message}`);
      });
    });

    $("ex-select").addEventListener("change", () => loadProgression($("ex-select").value));
    $("wo-ai-btn")?.addEventListener("click", async () => {
      $("wo-ai-btn").disabled = true;
      $("wo-ai-btn").textContent = "Analyzing…";
      try {
        const res = await api(`/api/workouts/ai-progression?date=${encodeURIComponent(state.date)}`, { method: "POST" });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        else if (res.workout_insight) renderWorkoutInsight(res.workout_insight);
        toast("AI progression summary ready ✓");
      } catch (err) { toast(err.message); }
      finally { $("wo-ai-btn").disabled = false; $("wo-ai-btn").textContent = "AI Progression"; }
    });

    $("goals-grid").addEventListener("click", async (e) => {
      const s = e.target.closest("[data-step-toggle]");
      if (!s) return;
      const sid = Number(s.dataset.stepToggle);
      const nextDone = s.dataset.done !== "1";
      const snap = cloneData(state.data);
      for (const g of state.data?.goals || []) {
        const st = (g.steps || []).find((x) => Number(x.id) === sid);
        if (st) {
          st.completed = nextDone;
          const total = (g.steps || []).length;
          const doneCnt = (g.steps || []).filter((x) => x.completed).length;
          g.progress_pct = total ? Math.round((doneCnt / total) * 100) : 0;
          break;
        }
      }
      if (state.data) patchGoalsUI(state.data);
      api(`/api/goal-steps/${sid}?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "PATCH",
        body: JSON.stringify({ completed: nextDone }),
      }).catch((err) => {
        if (snap) { state.data = snap; patchGoalsUI(snap); }
        toast(err.message);
      });
    });

    // More: Health & PPL Bulk Split Editor
    $("health-insight-btn").addEventListener("click", async () => {
      $("health-insight-btn").disabled = true;
      $("health-insight-btn").textContent = "Analyzing…";
      try {
        const res = await api("/api/health-insight", { method: "POST", body: JSON.stringify({ date: state.date }) });
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Health insight ready");
      } catch (err) { toast(err.message); }
      finally { $("health-insight-btn").disabled = false; $("health-insight-btn").textContent = "Analyze Health"; }
    });

    $("split-pills").addEventListener("click", (e) => {
      const b = e.target.closest("[data-tpl]");
      if (!b) return;
      openPplEditor(Number(b.dataset.tpl));
      document.querySelectorAll("#split-pills [data-tpl]").forEach((p) => p.classList.toggle("active", p === b));
    });

    $("ppl-close-btn")?.addEventListener("click", () => {
      $("ppl-editor").style.display = "none";
      document.querySelectorAll("#split-pills [data-tpl]").forEach((p) => p.classList.remove("active"));
    });

    $("ppl-add-row-btn")?.addEventListener("click", () => {
      const cur = readPplEditorRows();
      cur.push({ exercise: "", sets: 3, reps: 10, weight_kg: 20 });
      renderPplEditorRows(cur);
    });

    $("ppl-editor-rows")?.addEventListener("click", (e) => {
      const del = e.target.closest("[data-ppl-del]");
      if (!del) return;
      const idx = Number(del.dataset.pplDel);
      const cur = readPplEditorRows();
      cur.splice(idx, 1);
      renderPplEditorRows(cur);
    });

    $("ppl-save-tpl-btn")?.addEventListener("click", () => {
      if (!activeTemplateId) return;
      const tplId = Number(activeTemplateId);
      const exercises = readPplEditorRows();
      if (!exercises.length) return toast("Add at least one exercise");
      const snap = cloneData(state.data);
      const tpl = (state.data?.workout_templates || []).find((t) => Number(t.id) === tplId);
      if (tpl) {
        tpl.exercises = exercises;
        persistLocalState(state.data);
        renderMoreHealth(state.data, true);
        openPplEditor(tplId);
      }
      toast("Split template updated ✓");
      api(`/api/workouts/templates/${tplId}?date=${encodeURIComponent(state.date)}&lite=1`, {
        method: "PUT",
        body: JSON.stringify({ exercises }),
      }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderMoreHealth(snap, true); openPplEditor(tplId); }
        toast(`Template save failed: ${err.message}`);
      });
    });

    $("ppl-log-all-btn")?.addEventListener("click", () => {
      const exercises = readPplEditorRows();
      if (!exercises.length) return toast("Add at least one exercise");
      const tplId = activeTemplateId ? Number(activeTemplateId) : 0;
      const snap = cloneData(state.data);
      $("ppl-editor").style.display = "none";
      const baseTemp = -Date.now();
      const tempItems = exercises.map((ex, i) => ({
        id: baseTemp - i,
        date: state.date,
        exercise: ex.exercise,
        sets: Number(ex.sets || 3),
        reps: Number(ex.reps || 10),
        weight_kg: Math.round(Number(ex.weight_kg || 0) * 10) / 10,
        notes: ex.notes || "",
      }));
      if (state.data) {
        state.data.workouts = [...tempItems.reverse(), ...(state.data.workouts || [])];
        patchHealthUI(state.data, false);
      }
      toast(`Logged ${exercises.length} exercises ✓`);
      const url = tplId ? `/api/workouts/templates/${tplId}/apply?lite=1` : "/api/workouts/bulk?lite=1";
      api(url, {
        method: "POST",
        body: JSON.stringify({ date: state.date, exercises }),
      })
        .then((res) => {
          const ids = res.ids || [];
          tempItems.forEach((tmpItem, idx) => {
            if (ids[idx]) {
              const target = (state.data?.workouts || []).find((x) => Number(x.id) === Number(tmpItem.id));
              if (target) target.id = Number(ids[idx]);
            }
          });
          if (state.data) patchHealthUI(state.data, false);
          if (exercises[0]?.exercise) loadProgression(exercises[0].exercise);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Bulk log failed: ${err.message}`);
        });
    });

    $("workout-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { date: state.date, exercise: $("wo-ex").value.trim(), sets: Number($("wo-sets").value), reps: Number($("wo-reps").value), weight_kg: Number($("wo-kg").value) };
      $("wo-ex").value = "";
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.workouts = [{ id: tempId, ...body }, ...(state.data.workouts || [])];
        patchHealthUI(state.data, false);
      }
      toast("Set logged");
      const p = api("/api/workouts?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.workouts || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchHealthUI(state.data, false); }
          loadProgression(body.exercise);
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Workout save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    $("nutrition-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = {
        date: state.date,
        name: $("nut-name").value.trim(),
        protein_g: Number($("nut-p").value || 0),
        carbs_g: Number($("nut-c").value || 0),
        fat_g: Number($("nut-f").value || 0),
        calories: Number($("nut-cal").value || 0),
        meal: "lunch",
      };
      ["nut-name", "nut-p", "nut-c", "nut-f", "nut-cal"].forEach((id) => ($(id).value = ""));
      const snap = cloneData(state.data);
      const tempId = -Date.now();
      if (state.data) {
        state.data.nutrition = [{ id: tempId, ...body }, ...(state.data.nutrition || [])];
        patchHealthUI(state.data, false);
      }
      toast("Food & macros saved ✓");
      const p = api("/api/nutrition?lite=1", { method: "POST", body: JSON.stringify(body) })
        .then((res) => {
          const item = (state.data?.nutrition || []).find((x) => Number(x.id) === tempId);
          if (item && res.id) { item.id = res.id; patchHealthUI(state.data, false); }
          return Number(res.id || 0);
        })
        .catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Nutrition save failed: ${err.message}`);
          return 0;
        });
      pendingCreates.set(tempId, p);
    });

    document.addEventListener("click", async (e) => {
      const wd = e.target.closest("[data-wo-del]");
      if (wd) {
        const rawId = Number(wd.dataset.woDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.workouts = (state.data.workouts || []).filter((x) => Number(x.id) !== rawId);
          patchHealthUI(state.data, false);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/workouts/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
        })().catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Delete failed: ${err.message}`);
        });
        return;
      }
      const nd = e.target.closest("[data-nut-del]");
      if (nd) {
        const rawId = Number(nd.dataset.nutDel);
        const snap = cloneData(state.data);
        if (state.data) {
          state.data.nutrition = (state.data.nutrition || []).filter((x) => Number(x.id) !== rawId);
          patchHealthUI(state.data, false);
        }
        (async () => {
          const realId = await resolveRealId(rawId);
          if (!(realId > 0)) return;
          await api(`/api/nutrition/${realId}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" });
        })().catch((err) => {
          if (snap) { state.data = snap; patchHealthUI(snap, false); }
          toast(`Delete failed: ${err.message}`);
        });
      }
    });

    // More: Wellbeing
    ["ci-mood", "ci-energy", "ci-sleep-h", "ci-sleep-q"].forEach((id) => $(id).addEventListener("input", updateCheckinLabels));
    document.querySelectorAll("[data-mood]").forEach((b) => b.addEventListener("click", () => { $("ci-mood").value = b.dataset.mood; updateCheckinLabels(); }));
    $("save-ci-btn").addEventListener("click", async () => {
      const payload = {
        date: state.date,
        mood: Number($("ci-mood").value),
        energy: Number($("ci-energy").value),
        sleep_hours: Number($("ci-sleep-h").value),
        sleep_quality: Number($("ci-sleep-q").value),
        journal: $("ci-journal").value.trim(),
      };
      const snap = cloneData(state.data);
      if (state.data) {
        state.data.checkin = { ...(state.data.checkin || {}), ...payload };
        const hist = (state.data.checkin_history || []).filter((x) => x.date !== state.date);
        state.data.checkin_history = [{ ...payload }, ...hist].slice(0, 20);
        const tr = (state.data.wellbeing_trend || []).find((x) => x.date === state.date);
        if (tr) { tr.mood = payload.mood; tr.energy = payload.energy; tr.sleep_hours = payload.sleep_hours; tr.sleep_quality = payload.sleep_quality; }
        patchWellbeingUI(state.data);
      }
      $("ci-status").textContent = `Saved for ${state.date} ✓`;
      const badge = $("ci-saved-msg");
      if (badge) {
        badge.style.display = "inline-flex";
        setTimeout(() => (badge.style.display = "none"), 3500);
      }
      toast("Mood, sleep & journal saved ✓");
      api("/api/checkin?lite=1", { method: "PUT", body: JSON.stringify(payload) })
        .catch((err) => {
          if (snap) { state.data = snap; patchWellbeingUI(snap); }
          toast(`Check-in save failed: ${err.message}`);
        });
    });

    // More: Copilot
    $("copilot-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("cp-btn").disabled = true; $("cp-btn").textContent = "Analyzing…";
      try {
        const res = await api("/api/analyze-page", {
          method: "POST",
          body: JSON.stringify({ date: state.date, url: $("cp-url").value.trim(), text: $("cp-text").value.trim(), question: $("cp-question").value.trim() }),
        });
        $("cp-url").value = ""; $("cp-text").value = "";
        if (res.today) { state.data = res.today; renderAll(res.today); }
        toast("Analysis saved");
      } catch (err) { toast(err.message); }
      finally { $("cp-btn").disabled = false; $("cp-btn").textContent = "Analyze"; }
    });

    $("copilot-results").addEventListener("click", (e) => {
      const ct = e.target.closest("[data-convert-task]");
      if (ct) {
        const body = { date: state.date, title: ct.dataset.convertTask, scheduled_time: "", duration_min: 30, category: "focus", importance: 5, deadline_date: state.date, progress_pct: 0 };
        const snap = cloneData(state.data);
        const tempId = -Date.now();
        const optTask = computeTaskUrgencyLocal({ id: tempId, ...body, sort_order: 999, completed: false }, state.date);
        if (state.data) {
          state.data.tasks = [...(state.data.tasks || []), optTask];
          syncTaskIntoRadar(state.data, optTask);
          patchTasksUI(state.data);
        }
        toast("Added to Day Plan");
        const p = api("/api/tasks?lite=1", { method: "POST", body: JSON.stringify(body) })
          .then((res) => {
            const item = (state.data?.tasks || []).find((x) => Number(x.id) === tempId);
            if (item && res.id) { item.id = res.id; syncTaskIntoRadar(state.data, item); patchTasksUI(state.data); }
            return Number(res.id || 0);
          })
          .catch((err) => {
            if (snap) { state.data = snap; patchTasksUI(snap); }
            toast(err.message);
            return 0;
          });
        pendingCreates.set(tempId, p);
        return;
      }
      const nd = e.target.closest("[data-note-del]");
      if (nd) {
        const nid = Number(nd.dataset.noteDel);
        const snap = cloneData(state.data);
        if (state.data?.reading_notes) {
          state.data.reading_notes = state.data.reading_notes.filter((n) => Number(n.id) !== nid);
          persistLocalState(state.data);
          renderCopilot(state.data);
        }
        toast("Note deleted");
        api(`/api/reading-notes/${nid}?date=${encodeURIComponent(state.date)}&lite=1`, { method: "DELETE" })
          .catch((err) => {
            if (snap) { state.data = snap; persistLocalState(snap); renderCopilot(snap); }
            toast(err.message);
          });
      }
    });

    // Customize modal
    $("customize-btn").addEventListener("click", () => {
      const s = state.data?.settings || {};
      $("set-cal").value = s.calorie_goal || 2100;
      $("set-water").value = s.water_goal_ml || 2500;
      $("set-p").value = s.protein_goal || 140;
      $("set-c").value = s.carbs_goal || 230;
      $("set-f").value = s.fat_goal || 68;
      $("customize-modal").classList.add("open");
    });
    $("customize-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const body = {
        calorie_goal: Number($("set-cal").value),
        water_goal_ml: Number($("set-water").value),
        protein_goal: Number($("set-p").value),
        carbs_goal: Number($("set-c").value),
        fat_goal: Number($("set-f").value),
      };
      const snap = cloneData(state.data);
      $("customize-modal").classList.remove("open");
      if (state.data?.settings) {
        Object.assign(state.data.settings, body);
        recomputeLocalSummary(state.data);
        persistLocalState(state.data);
        renderAll(state.data);
      }
      toast("Targets saved ✓");
      api("/api/goals", { method: "PATCH", body: JSON.stringify(body) }).catch((err) => {
        if (snap) { state.data = snap; persistLocalState(snap); renderAll(snap); }
        toast(`Target save failed: ${err.message}`);
      });
    });

    // Coach Sheet & Voice
    $("tts-btn").classList.toggle("active", state.ttsEnabled);
    $("tts-btn").addEventListener("click", () => {
      state.ttsEnabled = !state.ttsEnabled;
      localStorage.setItem("lr_tts", state.ttsEnabled ? "1" : "0");
      $("tts-btn").classList.toggle("active", state.ttsEnabled);
      if (!state.ttsEnabled && "speechSynthesis" in window) window.speechSynthesis.cancel();
      toast(state.ttsEnabled ? "TTS On" : "TTS Off");
    });
    $("lang-btn").addEventListener("click", () => {
      state.voiceLang = state.voiceLang === "zh-TW" ? "en-US" : "zh-TW";
      $("lang-btn").textContent = state.voiceLang === "zh-TW" ? "中/EN" : "EN/中";
    });

    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SR) {
      $("mic-btn").addEventListener("click", () => {
        if (state.recognition) { state.recognition.stop(); return; }
        const rec = new SR();
        rec.lang = state.voiceLang;
        rec.interimResults = true;
        state.recognition = rec;
        $("mic-btn").classList.add("listening");
        rec.onresult = (e) => { $("coach-input").value = Array.from(e.results).map((r) => r[0].transcript).join(""); };
        rec.onend = () => { $("mic-btn").classList.remove("listening"); state.recognition = null; };
        rec.start();
      });
    }

    let pendingChatImage = "";

    function setPendingChatImage(dataUrl, label = "Image ready for Jarvis Vision") {
      pendingChatImage = dataUrl || "";
      const prev = $("chat-img-preview");
      const thumb = $("chat-img-thumb");
      const meta = $("chat-img-meta");
      if (!prev) return;
      if (pendingChatImage) {
        if (thumb) thumb.src = pendingChatImage;
        if (meta) meta.textContent = label;
        prev.style.display = "flex";
      } else {
        if (thumb) thumb.src = "";
        prev.style.display = "none";
      }
    }

    async function compressChatImage(file) {
      return new Promise((resolve, reject) => {
        const objUrl = URL.createObjectURL(file);
        const img = new Image();
        img.onload = () => {
          try {
            const maxDim = 1280;
            let w = img.naturalWidth || img.width;
            let h = img.naturalHeight || img.height;
            if (w > maxDim || h > maxDim) {
              const scale = maxDim / Math.max(w, h);
              w = Math.round(w * scale);
              h = Math.round(h * scale);
            }
            const canvas = document.createElement("canvas");
            canvas.width = w;
            canvas.height = h;
            const ctx = canvas.getContext("2d");
            ctx.drawImage(img, 0, 0, w, h);
            const dataUrl = canvas.toDataURL("image/jpeg", 0.84);
            URL.revokeObjectURL(objUrl);
            resolve({ dataUrl, label: `${file.name || "Screenshot"} (${w}×${h})` });
          } catch (err) {
            URL.revokeObjectURL(objUrl);
            reject(err);
          }
        };
        img.onerror = () => {
          URL.revokeObjectURL(objUrl);
          const reader = new FileReader();
          reader.onload = () => resolve({ dataUrl: String(reader.result || ""), label: file.name || "Image" });
          reader.onerror = () => reject(new Error("Could not read image"));
          reader.readAsDataURL(file);
        };
        img.src = objUrl;
      });
    }

    async function handleChatImageFile(file) {
      if (!file || !file.type.startsWith("image/")) return;
      try {
        const out = await compressChatImage(file);
        if (out.dataUrl && out.dataUrl.startsWith("data:image/")) {
          setPendingChatImage(out.dataUrl, out.label);
        }
      } catch (err) {
        toast(err.message || "Could not attach image");
      }
    }

    $("chat-img-btn")?.addEventListener("click", () => $("chat-img-input")?.click());
    $("chat-img-input")?.addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      if (f) await handleChatImageFile(f);
      e.target.value = "";
    });
    $("chat-img-clear")?.addEventListener("click", () => setPendingChatImage(""));

    $("coach-modal")?.addEventListener("paste", async (e) => {
      const items = e.clipboardData?.items;
      if (!items) return;
      for (const item of items) {
        if (item.type && item.type.startsWith("image/")) {
          e.preventDefault();
          const f = item.getAsFile();
          if (f) await handleChatImageFile(f);
          break;
        }
      }
    });

    $("coach-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.sending) return;
      const text = $("coach-input").value.trim();
      const imgData = pendingChatImage;
      if (!text && !imgData) return;
      const displayText = text || "Analyze this screenshot / photo.";
      const activeRoom = state.chatRoom || "coach";
      state.sending = true;
      $("coach-send").disabled = true;
      $("coach-input").value = "";
      setPendingChatImage("");
      const uMsg = { role: "user", content: displayText, image_data: imgData };
      if (!Array.isArray(state.chatCache[activeRoom])) state.chatCache[activeRoom] = [];
      state.chatCache[activeRoom].push(uMsg);
      appendMsg(uMsg);

      const typingEl = document.createElement("div");
      typingEl.className = "msg msg-assistant";
      typingEl.innerHTML = `<div class="msg-bubble typing-bubble"><span></span><span></span><span></span></div>`;
      $("coach-messages").appendChild(typingEl);
      $("coach-messages").scrollTop = $("coach-messages").scrollHeight;

      try {
        const res = await api("/api/chat", {
          method: "POST",
          body: JSON.stringify({ date: state.date, message: displayText, room: activeRoom, image_data: imgData }),
        });
        typingEl.remove();
        if (res.assistant_message) {
          state.chatCache[activeRoom].push(res.assistant_message);
          if (state.chatRoom === activeRoom) appendMsg(res.assistant_message);
        }
        if (res.today) { state.data = res.today; renderAll(res.today); }
        if (res.assistant_message?.content) speak(res.assistant_message.content);
        (res.assistant_message?.actions || []).slice(0, 4).forEach((a, i) => toast(a.label, i * 160));
      } catch (err) {
        typingEl.remove();
        appendMsg({ role: "assistant", content: `Error: ${err.message}` });
      } finally {
        state.sending = false;
        $("coach-send").disabled = false;
      }
    });

    function handlePostAuthRoute() {
      const cap = state.data?.latest_companion;
      if (cap?.id && Number(cap.id) > Number(state.companionLastId || 0)) {
        // Seed last seen id if it already has advice; if un-advised, let companion poller analyze it when opened
        if ((cap.ai_advice || "").trim()) state.companionLastId = Number(cap.id);
      }
      const qp = new URLSearchParams(window.location.search);
      if (qp.get("companion") === "1") {
        state.companionMode = true;
        document.body.classList.add("companion-mode");
        if ($("companion-exit-btn")) $("companion-exit-btn").style.display = "inline-flex";
        openCoach("", "reader");
        return;
      }
      const tab = qp.get("tab");
      const sub = qp.get("sub");
      if (tab === "assistant") {
        switchTab("assistant");
        if (sub) setAssistantSub(sub);
      } else if (tab === "gym") {
        switchTab("gym");
        if (sub) setGymSub(sub);
      } else if (tab === "more") {
        switchTab("more");
        if (sub) setMoreSub(sub);
      } else if (tab) {
        switchTab(tab);
      }
      const oauth = qp.get("oauth");
      if (oauth === "success") {
        const who = qp.get("who") || "";
        toast(who ? `Microsoft connected: ${who} ✓` : "Microsoft OAuth2 connected ✓");
        window.history.replaceState({}, "", "/");
      } else if (oauth === "error") {
        toast(`Microsoft OAuth failed: ${qp.get("msg") || "Unknown error"}`);
        window.history.replaceState({}, "", "/");
      }
    }

    // Horizontal Finger-Swipe Tab Switching
    (() => {
      let sx = 0;
      let sy = 0;
      let st = 0;
      let tracking = false;
      const appEl = document.querySelector(".app-container");
      if (!appEl) return;
      appEl.addEventListener("touchstart", (e) => {
        if (!e.touches || e.touches.length !== 1) { tracking = false; return; }
        if (document.body.classList.contains("app-locked")) { tracking = false; return; }
        if (document.querySelector(".modal-backdrop.open") || $("coach-drawer")?.classList.contains("open")) { tracking = false; return; }
        const target = e.target;
        if (target.closest("input, textarea, select, button, a, label, svg, .os-slider, .prog-chart-wrap, .hm-wrap, .hm-30-grid, .bar7-wrap, .cal-grid, .fin-donut-wrap, [data-no-swipe]")) {
          tracking = false;
          return;
        }
        // Check if inside a horizontally scrollable element
        let cur = target;
        while (cur && cur !== appEl) {
          if (cur.scrollWidth > cur.clientWidth + 8) {
            const ov = getComputedStyle(cur).overflowX;
            if (ov === "auto" || ov === "scroll") { tracking = false; return; }
          }
          cur = cur.parentElement;
        }
        sx = e.touches[0].clientX;
        sy = e.touches[0].clientY;
        st = Date.now();
        tracking = true;
      }, { passive: true });

      appEl.addEventListener("touchend", (e) => {
        if (!tracking || !e.changedTouches || !e.changedTouches.length) return;
        tracking = false;
        const dx = e.changedTouches[0].clientX - sx;
        const dy = e.changedTouches[0].clientY - sy;
        const dt = Date.now() - st;
        if (dt > 550) return;
        if (Math.abs(dx) < 62 || Math.abs(dx) < Math.abs(dy) * 1.45) return;
        const idx = TAB_ORDER.indexOf(state.tab);
        if (idx === -1) return;
        if (dx < 0 && idx < TAB_ORDER.length - 1) {
          switchTab(TAB_ORDER[idx + 1], "left");
        } else if (dx > 0 && idx > 0) {
          switchTab(TAB_ORDER[idx - 1], "right");
        }
      }, { passive: true });
    })();

    // Auth & Biometric Passkeys
    async function completeUnlock() {
      const latestToday = getLogicalTodayHKT();
      state.logicalToday = latestToday;
      state.date = latestToday;
      showGate(false);
      await Promise.all([loadHealth(), loadSnapshot(), loadChat(), loadPasskeys()]);
      startRealtimeSync();
      handlePostAuthRoute();
    }

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && !document.body.classList.contains("app-locked")) {
        checkLogicalDayRollover();
        checkSyncVersion();
      }
    });

    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("login-error").textContent = "";
      try {
        await api("/api/auth/login", { method: "POST", body: JSON.stringify({ password: $("login-password").value }) });
        $("login-password").value = "";
        await completeUnlock();
      } catch (err) {
        $("login-error").textContent = err.message;
      }
    });

    $("faceid-login-btn")?.addEventListener("click", () => unlockWithPasskey(completeUnlock));
    $("settings-passkey-reg-btn")?.addEventListener("click", registerBiometricPasskey);
    $("more-passkey-reg-btn")?.addEventListener("click", registerBiometricPasskey);
    $("wipe-all-data-btn")?.addEventListener("click", requestWipeAllData);

    document.addEventListener("click", async (e) => {
      const delBtn = e.target.closest(".del-passkey-btn");
      if (!delBtn) return;
      const cid = delBtn.dataset.credId;
      if (!cid) return;
      try {
        const res = await api(`/api/auth/webauthn/credentials/${encodeURIComponent(cid)}`, { method: "DELETE" });
        renderPasskeyList(res.credentials || []);
        await refreshPasskeyStatus();
        toast("Passkey removed");
      } catch (err) {
        toast(err.message);
      }
    });

    async function lockNow() {
      stopRealtimeSync();
      await api("/api/auth/logout", { method: "POST" }).catch(() => {});
      state.data = null;
      showGate(true);
      toast("Locked 🔒");
    }
    $("lock-btn")?.addEventListener("click", lockNow);
    $("more-lock-now-btn")?.addEventListener("click", lockNow);
    return handlePostAuthRoute;
  }

  async function boot() {
    bindEvents();
    ensureServiceWorker();
    const splash = $("boot-splash");
    // Always enforce fresh-launch lock on page/app open (clear any prior session cookie)
    document.body.classList.add("app-locked");
    await Promise.all([
      fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }).catch(() => {}),
      refreshPasskeyStatus().catch(() => {}),
      new Promise((resolve) => setTimeout(resolve, 780)),
    ]);
    if (splash) {
      splash.classList.add("fade-out");
      setTimeout(() => splash.remove(), 340);
    }
    showGate(true);
  }

  boot();
})();
