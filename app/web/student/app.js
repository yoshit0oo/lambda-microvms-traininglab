// 受講者SPA。第2弾(src/web/app.js)の「ブラウザ→制御プレーンでセッション操作、
// exec本体はkernelへ直結」という構造をそのまま踏襲し、採点(grade)・ヒント・
// 解答公開の3つを足しただけ。

const el = (id) => document.getElementById(id);

const state = {
  studentId: null,
  port: null,
  ws: null,
  order: [],
  tasksMeta: {},
  progress: { tasks: {} },
  reveal: {},
  activeTask: null,
  resumed: false,
  codeByTask: {},
};

async function api(path, method = "GET", body) {
  const opts = { method };
  if (body !== undefined) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const text = await res.text();
  const data = text ? JSON.parse(text) : {};
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// Material Symbols風のアイコンをインラインSVGで返す共通ヘルパー。
// 外部フォント/CDNに依存しない自己完結アイコンセット(最小限の種類のみ)。
const ICON_PATHS = {
  check_circle: "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z",
  hourglass: "M6 2v6h.01L6 8.01 10 12l-4 4 .01.01H6V22h12v-6.01h-.01L18 16l-4-4 4-3.99-.01-.01H18V2H6zm10 14.5V20H8v-3.5l4-4 4 4zm-4-5l-4-4V4h8v3.5l-4 4z",
  lock: "M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zM9 6c0-1.66 1.34-3 3-3s3 1.34 3 3v2H9V6zm3 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z",
  lightbulb: "M9 21c0 .55.45 1 1 1h4c.55 0 1-.45 1-1v-1H9v1zM12 2C8.14 2 5 5.14 5 9c0 2.38 1.19 4.47 3 5.74V17c0 .55.45 1 1 1h6c.55 0 1-.45 1-1v-2.26c1.81-1.27 3-3.36 3-5.74 0-3.86-3.14-7-7-7z",
  play_arrow: "M8 5v14l11-7z",
  visibility: "M12 4.5C7 4.5 2.73 7.61 1 12c1.73 4.39 6 7.5 11 7.5s9.27-3.11 11-7.5c-1.73-4.39-6-7.5-11-7.5zm0 12.5c-2.76 0-5-2.24-5-5s2.24-5 5-5 5 2.24 5 5-2.24 5-5 5zm0-8c-1.66 0-3 1.34-3 3s1.34 3 3 3 3-1.34 3-3-1.34-3-3-3z",
  clear: "M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z",
  refresh: "M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z",
  dark_mode: "M12,3c-4.97,0 -9,4.03 -9,9s4.03,9 9,9 9,-4.03 9,-9c0,-0.46 -0.04,-0.92 -0.1,-1.36 -0.98,1.37 -2.58,2.26 -4.4,2.26 -2.98,0 -5.4,-2.42 -5.4,-5.4 0,-1.81 0.89,-3.42 2.26,-4.4 -0.44,-0.06 -0.9,-0.1 -1.36,-0.1z",
};

function icon(name, extraClass) {
  const cls = extraClass ? `icon ${extraClass}` : "icon";
  if (name === "fact_check") {
    return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">` +
      `<path fill="currentColor" d="M19 3h-4.18C14.4 1.84 13.3 1 12 1c-1.3 0-2.4.84-2.82 2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm-7 0c.55 0 1 .45 1 1s-.45 1-1 1-1-.45-1-1 .45-1 1-1zm7 16H5V5h2v3h10V5h2v14z"/>` +
      `<path fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" d="M7.8 13.2l2.4 2.4 5.6-5.6"/>` +
      `</svg>`;
  }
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

function statusIcon(taskId) {
  const t = state.progress.tasks[taskId];
  if (!t) return icon("lock", "icon-locked");
  if (t.status === "passed") return icon("check_circle", "icon-pass");
  if (t.status === "unlocked" || t.status === "in_progress") return icon("hourglass", "icon-progress");
  return icon("lock", "icon-locked");
}

function statusClass(taskId) {
  const t = state.progress.tasks[taskId];
  const status = t && t.status;
  const classes = [];
  if (!status || status === "locked") classes.push("locked");
  else if (status === "passed") classes.push("status-passed");
  else classes.push("status-inprogress");
  if (taskId === state.activeTask) classes.push("is-selected");
  return classes.join(" ");
}

function renderTaskList() {
  const ul = el("task-list");
  ul.innerHTML = "";
  for (const taskId of state.order) {
    const meta = state.tasksMeta[taskId];
    const t = state.progress.tasks[taskId] || {};
    const li = document.createElement("li");
    const locked = !t.status || t.status === "locked";
    li.className = statusClass(taskId);
    li.innerHTML = `<button data-task="${taskId}" ${locked ? "disabled" : ""}>
      <span class="task-icon">${statusIcon(taskId)}</span>
      <span class="task-title">${taskId}. ${meta.title}</span>
      <span class="meta">試行:${t.attempts || 0}${t.hints_used ? "・ヒント使用" : ""}</span>
    </button>`;
    ul.appendChild(li);
  }
  ul.querySelectorAll("button[data-task]").forEach((btn) => {
    btn.addEventListener("click", () => selectTask(btn.dataset.task));
  });
}

function selectTask(taskId) {
  if (state.activeTask) {
    state.codeByTask[state.activeTask] = el("code").value;
  }
  state.activeTask = taskId;
  el("code").value = state.codeByTask[taskId] || "";
  const meta = state.tasksMeta[taskId];
  el("task-title").textContent = `${taskId}. ${meta.title}`;
  el("task-prompt").textContent = meta.prompt;
  el("hint-text-content").textContent = "";
  el("hint-text").hidden = true;
  el("feedback-text").textContent = "";
  el("feedback-text").hidden = true;
  el("feedback-text").classList.remove("pass", "fail");
  el("solution-text").hidden = true;
  el("solution-text").textContent = "";
  el("btn-solution").hidden = !state.reveal[taskId];
  renderTaskList();
}

async function refreshTasks() {
  const { order, tasks } = await api("/api/tasks");
  state.order = order;
  state.tasksMeta = {};
  for (const t of tasks) state.tasksMeta[t.id] = t;
}

function allTasksPassed() {
  if (!state.order.length) return false;
  return state.order.every((taskId) => {
    const t = state.progress.tasks[taskId];
    return t && t.status === "passed";
  });
}

async function refreshProgress() {
  state.progress = await api(`/api/progress/${state.studentId}`);
  renderTaskList();
  if (state.activeTask) el("btn-solution").hidden = !state.reveal[state.activeTask];
  el("all-clear-banner").hidden = !allTasksPassed();
}

async function refreshReveal() {
  state.reveal = await api("/api/reveal");
  renderTaskList();
  if (state.activeTask) el("btn-solution").hidden = !state.reveal[state.activeTask];
}

function setSessionStatus(studentId, sessionState, resumed) {
  const chip = el("session-status");
  chip.textContent = `${studentId} / ${sessionState}`;
  chip.className = "chip " + (sessionState === "RUNNING" ? "chip--running" : "chip--suspended");
  if (resumed) chip.classList.add("chip--resumed");
}

function connectWs(port) {
  if (state.ws) state.ws.close();
  const ws = new WebSocket(`ws://${location.hostname}:${port}/ws/exec`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "exec_result") {
      let text = msg.stdout || "";
      if (msg.error) text += `ERROR: ${msg.error}\n`;
      const output = el("output");
      output.textContent += text;
      output.scrollTop = output.scrollHeight;
      if (msg.image) {
        const img = document.createElement("img");
        img.src = `data:image/png;base64,${msg.image}`;
        el("figure").innerHTML = "";
        el("figure").appendChild(img);
      }
    } else if (msg.type === "grade_result") {
      const mark = msg.passed ? "PASS" : "FAIL";
      const feedback = el("feedback-text");
      feedback.textContent = `[${msg.task}] ${mark}: ${msg.feedback}`;
      feedback.hidden = false;
      feedback.classList.remove("pass", "fail");
      feedback.classList.add(msg.passed ? "pass" : "fail");
      refreshProgress();
    } else if (msg.type === "error") {
      el("output").textContent += `[protocol error] ${msg.error}\n`;
    }
  };
  ws.onclose = () => {
    el("output").textContent += "[disconnected]\n";
  };
  state.ws = ws;
}

el("btn-start").addEventListener("click", async () => {
  const studentId = el("student-id").value.trim();
  if (!studentId) return;
  state.studentId = studentId;
  el("app").hidden = false;

  await refreshTasks();
  const { port, state: sessionState } = await api("/api/session", "POST", { student_id: studentId });
  state.port = port;
  state.resumed = false;
  setSessionStatus(studentId, sessionState, false);
  connectWs(port);
  await refreshProgress();
  await refreshReveal();
  if (!state.activeTask) selectTask(state.order[0]);

  setInterval(refreshProgress, 4000);
  setInterval(refreshReveal, 4000);
});

el("btn-hint").addEventListener("click", async () => {
  if (!state.activeTask) return;
  const { hint } = await api(`/api/tasks/${state.activeTask}/hint`, "POST", { student_id: state.studentId });
  el("hint-text-content").textContent = hint;
  const hintEl = el("hint-text");
  hintEl.hidden = false;
  await refreshProgress();
});

el("btn-grade").addEventListener("click", () => {
  if (!state.activeTask) return;
  const feedback = el("feedback-text");
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    feedback.textContent = "[WebSocket未接続]";
    feedback.hidden = false;
    feedback.classList.remove("pass");
    feedback.classList.add("fail");
    return;
  }
  state.ws.send(JSON.stringify({ type: "grade", task: state.activeTask }));
});

el("btn-solution").addEventListener("click", async () => {
  if (!state.activeTask) return;
  try {
    const { solution } = await api(`/api/tasks/${state.activeTask}/solution`);
    el("solution-text").hidden = false;
    el("solution-text").textContent = solution;
  } catch (err) {
    el("solution-text").hidden = false;
    el("solution-text").textContent = `(まだ公開されていません: ${err.message})`;
  }
});

el("btn-exec").addEventListener("click", () => {
  const output = el("output");
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    output.textContent += "[WebSocket未接続]\n";
    return;
  }
  const ts = new Date().toLocaleTimeString("ja-JP", { hour12: false });
  output.textContent += `${output.textContent ? "\n" : ""}── 実行 ${ts} ──\n`;
  output.scrollTop = output.scrollHeight;
  state.ws.send(JSON.stringify({ type: "exec", code: el("code").value }));
});

el("btn-clear").addEventListener("click", () => {
  el("output").textContent = "";
  el("figure").innerHTML = "";
});

el("btn-suspend").addEventListener("click", async () => {
  const { state: s } = await api(`/api/session/${state.studentId}/suspend`, "POST");
  setSessionStatus(state.studentId, s, false);
  if (state.ws) state.ws.close();
});

el("btn-resume").addEventListener("click", async () => {
  const { port, state: s } = await api(`/api/session/${state.studentId}/resume`, "POST");
  state.port = port;
  state.resumed = true;
  setSessionStatus(state.studentId, s, true);
  connectWs(port);
});

initIconSlots();
initTheme();
