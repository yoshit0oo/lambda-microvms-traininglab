const el = (id) => document.getElementById(id);
const HIGHLIGHT_ATTEMPTS_THRESHOLD = 3;

async function api(path, method = "GET", body) {
  const opts = { method };
  if (body !== undefined) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// Material Symbols風のアイコンをインラインSVGで返す共通ヘルパー。
// 外部フォント/CDNに依存しない自己完結アイコンセット(最小限の種類のみ)。
const ICON_PATHS = {
  check_circle: "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z",
  hourglass: "M6 2v6h.01L6 8.01 10 12l-4 4 .01.01H6V22h12v-6.01h-.01L18 16l-4-4 4-3.99-.01-.01H18V2H6zm10 14.5V20H8v-3.5l4-4 4 4zm-4-5l-4-4V4h8v3.5l-4 4z",
  lock: "M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zM9 6c0-1.66 1.34-3 3-3s3 1.34 3 3v2H9V6zm3 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z",
  refresh: "M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z",
  dark_mode: "M12,3c-4.97,0 -9,4.03 -9,9s4.03,9 9,9 9,-4.03 9,-9c0,-0.46 -0.04,-0.92 -0.1,-1.36 -0.98,1.37 -2.58,2.26 -4.4,2.26 -2.98,0 -5.4,-2.42 -5.4,-5.4 0,-1.81 0.89,-3.42 2.26,-4.4 -0.44,-0.06 -0.9,-0.1 -1.36,-0.1z",
};

function icon(name, extraClass) {
  const cls = extraClass ? `icon ${extraClass}` : "icon";
  if (name === "light_mode") {
    return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">` +
      `<circle cx="12" cy="12" r="4.5" fill="currentColor"/>` +
      `<g stroke="currentColor" stroke-width="1.6" stroke-linecap="round">` +
      `<line x1="12" y1="1.5" x2="12" y2="4"/><line x1="12" y1="20" x2="12" y2="22.5"/>` +
      `<line x1="1.5" y1="12" x2="4" y2="12"/><line x1="20" y1="12" x2="22.5" y2="12"/>` +
      `<line x1="4.2" y1="4.2" x2="5.9" y2="5.9"/><line x1="18.1" y1="18.1" x2="19.8" y2="19.8"/>` +
      `<line x1="4.2" y1="19.8" x2="5.9" y2="18.1"/><line x1="18.1" y1="5.9" x2="19.8" y2="4.2"/>` +
      `</g></svg>`;
  }
  if (name === "brightness_auto") {
    return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">` +
      `<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="1.6"/>` +
      `<path fill="currentColor" d="M12,3 A9,9 0 0 1 12,21 Z"/>` +
      `</svg>`;
  }
  return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path fill="currentColor" d="${ICON_PATHS[name]}"/></svg>`;
}

// --- テーマ(auto/light/dark) -------------------------------------------
// auto は matchMedia(prefers-color-scheme) を毎回解決。ユーザーがlight/darkを
// 選ぶと localStorage(両画面共通キー)に保存し、次回以降はその値を使う。
const THEME_KEY = "traininglab-theme";
const THEME_ORDER = ["auto", "light", "dark"];
const THEME_ICON = { auto: "brightness_auto", light: "light_mode", dark: "dark_mode" };
const THEME_LABEL = { auto: "自動", light: "ライト", dark: "ダーク" };
const darkMediaQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

function getThemeMode() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark" || saved === "auto") return saved;
  } catch (e) { /* localStorage不可の環境では既定値にフォールバック */ }
  return "auto";
}

function resolveTheme(mode) {
  if (mode === "auto") {
    return darkMediaQuery && darkMediaQuery.matches ? "dark" : "light";
  }
  return mode;
}

function updateThemeToggleUI(mode, resolved) {
  const btn = el("btn-theme");
  if (!btn) return;
  btn.innerHTML = `${icon(THEME_ICON[mode])}<span class="theme-toggle__label">${THEME_LABEL[mode]}</span>`;
  btn.title = `テーマ: ${THEME_LABEL[mode]}(クリックで切替)`;
  btn.setAttribute("aria-label", btn.title);
}

function applyTheme(mode) {
  const resolved = resolveTheme(mode);
  document.documentElement.setAttribute("data-theme", resolved);
  document.documentElement.setAttribute("data-theme-mode", mode);
  updateThemeToggleUI(mode, resolved);
  return resolved;
}

function setThemeMode(mode) {
  if (THEME_ORDER.indexOf(mode) === -1) return;
  try { localStorage.setItem(THEME_KEY, mode); } catch (e) { /* 保存できなくても表示は反映する */ }
  applyTheme(mode);
}

function cycleTheme() {
  const current = getThemeMode();
  const next = THEME_ORDER[(THEME_ORDER.indexOf(current) + 1) % THEME_ORDER.length];
  setThemeMode(next);
}

function initTheme() {
  applyTheme(getThemeMode());
  const btn = el("btn-theme");
  if (btn) btn.addEventListener("click", cycleTheme);
  if (darkMediaQuery) {
    const onSystemChange = () => {
      if (getThemeMode() === "auto") applyTheme("auto");
    };
    if (darkMediaQuery.addEventListener) darkMediaQuery.addEventListener("change", onSystemChange);
    else if (darkMediaQuery.addListener) darkMediaQuery.addListener(onSystemChange);
  }
}

// 検証(E2E/手動)用フック
window.__theme = {
  get: getThemeMode,
  set: setThemeMode,
  resolved: () => document.documentElement.getAttribute("data-theme") || resolveTheme(getThemeMode()),
};

function initIconSlots() {
  document.querySelectorAll("[data-icon]").forEach((slot) => {
    slot.innerHTML = icon(slot.dataset.icon);
  });
}

function statusIcon(status) {
  if (status === "passed") return icon("check_circle", "icon-pass");
  if (status === "unlocked" || status === "in_progress") return icon("hourglass", "icon-progress");
  return icon("lock", "icon-locked");
}

function renderHeader(order, reveal) {
  const row = el("header-row");
  row.innerHTML = "<th>受講者</th>";
  for (const taskId of order) {
    const th = document.createElement("th");
    th.innerHTML = `${taskId}<br>
      <label class="reveal-toggle">
        解答公開
        <span class="switch">
          <input type="checkbox" data-reveal="${taskId}" ${reveal[taskId] ? "checked" : ""}>
          <span class="track"></span>
        </span>
      </label>`;
    row.appendChild(th);
  }
  row.querySelectorAll("input[data-reveal]").forEach((cb) => {
    cb.addEventListener("change", async () => {
      await api("/api/instructor/reveal", "POST", { task_id: cb.dataset.reveal, reveal: cb.checked });
    });
  });
}

function renderMatrix(order, students) {
  const tbody = document.querySelector("#progress-table tbody");
  tbody.innerHTML = "";
  const ids = Object.keys(students).sort();
  for (const studentId of ids) {
    const tr = document.createElement("tr");
    let html = `<td>${studentId}</td>`;
    for (const taskId of order) {
      const t = (students[studentId].tasks || {})[taskId] || { status: "locked", attempts: 0, hints_used: false };
      const flagged = t.attempts >= HIGHLIGHT_ATTEMPTS_THRESHOLD && t.hints_used;
      html += `<td class="${flagged ? "flag" : ""}">
        ${statusIcon(t.status)}
        <span class="small">試行${t.attempts}${t.hints_used ? " ・ヒント使用" : ""}</span>
      </td>`;
    }
    tr.innerHTML = html;
    tbody.appendChild(tr);
  }
}

// 受講者一覧(roster)の状態チップを決める。
// クリア数(status === "passed" の課題数)を全課題数と比較して判定する
// (passedというキー名の有無やstatus文字列の揺れに引きずられないよう、
//  ここで唯一の判定基準を "clearCount === order.length" に固定する)。
function rosterState(order, tasks) {
  const total = order.length;
  let clearCount = 0;
  let attemptsTotal = 0;
  for (const taskId of order) {
    const t = tasks[taskId] || { status: "locked", attempts: 0 };
    if (t.status === "passed") clearCount++;
    attemptsTotal += t.attempts || 0;
  }
  if (clearCount === total) {
    return { label: "全クリア", chipClass: "chip--pass", iconName: "check_circle", clearCount, total };
  }
  if (clearCount === 0 && attemptsTotal === 0) {
    return { label: "未着手", chipClass: "chip--empty", iconName: "lock", clearCount, total };
  }
  return { label: "進行中", chipClass: "chip--progress", iconName: "hourglass", clearCount, total };
}

function renderRoster(order, students) {
  const ids = Object.keys(students).sort();
  const container = el("roster-list");
  if (ids.length === 0) {
    container.innerHTML = `<p class="small">まだ受講者がいません。</p>`;
    return;
  }
  let html = "";
  for (const studentId of ids) {
    const tasks = students[studentId].tasks || {};
    const state = rosterState(order, tasks);
    html += `<div class="roster-item">
      <span class="roster-item__id">${studentId}</span>
      <span class="chip ${state.chipClass}">${icon(state.iconName)} ${state.label}
        <span class="roster-item__count">${state.clearCount}/${state.total}</span>
      </span>
    </div>`;
  }
  container.innerHTML = html;
}

function renderSummary(order, students) {
  const ids = Object.keys(students);
  const counts = {};
  for (const taskId of order) counts[taskId] = { passed: 0, unlocked: 0, locked: 0 };
  for (const studentId of ids) {
    for (const taskId of order) {
      const t = (students[studentId].tasks || {})[taskId] || { status: "locked" };
      if (t.status === "passed") counts[taskId].passed++;
      else if (t.status === "locked") counts[taskId].locked++;
      else counts[taskId].unlocked++;
    }
  }
  let html = `<div class="stat-card">
    <div class="stat-card__label">受講者数</div>
    <div class="stat-card__students">${ids.length}</div>
  </div>`;
  for (const taskId of order) {
    const c = counts[taskId];
    html += `<div class="stat-card">
      <div class="stat-card__label">${taskId}</div>
      <div class="stat-card__row">
        <span class="chip chip--pass">${icon("check_circle")} ${c.passed}</span>
        <span class="chip chip--progress">${icon("hourglass")} ${c.unlocked}</span>
        <span class="chip chip--locked">${icon("lock")} ${c.locked}</span>
      </div>
    </div>`;
  }
  el("summary").innerHTML = html;
}

async function refresh() {
  const { order, reveal, students } = await api("/api/instructor/progress");
  renderHeader(order, reveal);
  renderRoster(order, students);
  renderMatrix(order, students);
  renderSummary(order, students);
}

el("btn-refresh").addEventListener("click", refresh);
initIconSlots();
initTheme();
refresh();
setInterval(refresh, 5000);
