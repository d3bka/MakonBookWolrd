// MakonBook Exam — main process.
// The window shows the exam full screen; the server keeps the time and every answer.
const { app, BrowserWindow, ipcMain, screen, safeStorage, net, dialog } = require("electron");
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const { AnswerQueue } = require("./answer-queue");
const { checkComputer } = require("./integrity");

const CONFIG = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "config.json"), "utf8"));
const SERVER = (process.env.MAKONBOOK_SERVER || CONFIG.server).replace(/\/$/, "");
const CLIENT = `MakonBookExam/${app.getVersion()} (${process.platform} ${os.release()})`;
// Developer mode (never in the installed app): a normal window, so the exam does not lock the screen.
const DEV = !app.isPackaged && process.env.MAKONBOOK_DEV === "1";

let win = null;
let token = "";
let examRunning = false;
let currentSession = null;
let queue = null;
let flushTimer = null;
let watchTimer = null;

if (!app.requestSingleInstanceLock()) app.quit();
app.on("second-instance", () => { if (win) { win.show(); win.focus(); } });

// ------------------------------------------------------------------ server

async function api(method, route, body) {
  const headers = { "X-MakonBook-App": CLIENT, "Content-Type": "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await net.fetch(`${SERVER}/api/exam-app/v1/${route}`, {
    method, headers, body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await response.json(); } catch (error) { data = {}; }
  if (!response.ok) {
    const failure = new Error(data.error || `The server answered ${response.status}.`);
    failure.status = response.status;
    throw failure;
  }
  return data;
}

function cipher() {
  const usable = safeStorage.isEncryptionAvailable();
  return {
    encrypt: (text) => (usable ? safeStorage.encryptString(text) : Buffer.from(text, "utf8")),
    decrypt: (buffer) => (usable ? safeStorage.decryptString(buffer) : buffer.toString("utf8")),
  };
}

async function flush() {
  if (!currentSession || !queue) return { pending: 0 };
  const pending = queue.pending(currentSession);
  if (!Object.keys(pending).length) return { pending: 0 };
  try {
    await api("POST", `sessions/${currentSession}/answers/`, { answers: pending });
    queue.confirm(currentSession, pending);
    send("connection", { online: true });
  } catch (error) {
    if (error.status === 409 || error.status === 404) {
      queue.clear(currentSession); // time is up or the exam coordinator closed the session
      send("exam-closed", { reason: error.message });
    } else {
      send("connection", { online: false });
    }
  }
  return { pending: Object.keys(queue.pending(currentSession)).length };
}

function send(channel, payload) {
  if (win && !win.isDestroyed()) win.webContents.send(channel, payload);
}

function report(kind, detail = {}) {
  if (!currentSession) return;
  api("POST", `sessions/${currentSession}/event/`, { kind, detail }).catch(() => {});
}

// ------------------------------------------------------------------ exam mode

function run(command, args) {
  return new Promise((resolve, reject) => {
    execFile(command, args, { windowsHide: true, timeout: 15000 }, (error, stdout) => (error ? reject(error) : resolve(stdout)));
  });
}

function setExamMode(on) {
  examRunning = on;
  if (!win) return;
  if (!DEV) {
    win.setKiosk(on);
    win.setAlwaysOnTop(on, "screen-saver");
    win.setContentProtection(true); // screenshots and screen recording show a black window
    win.setClosable(!on);
  }
  if (on) {
    clearInterval(watchTimer);
    watchTimer = setInterval(async () => {
      const result = await checkComputer({ run, displays: screen.getAllDisplays().length, platform: process.platform });
      for (const problem of result.problems) report(problem.kind, { message: problem.message });
      if (!result.ok) send("integrity", result);
    }, 30000);
  } else {
    clearInterval(watchTimer);
  }
}

function createWindow() {
  win = new BrowserWindow({
    width: 1200, height: 820, minWidth: 900, minHeight: 640,
    backgroundColor: "#f4f5f7", show: false, autoHideMenuBar: true, title: "MakonBook Exam",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true, nodeIntegration: false, sandbox: true, devTools: false, spellcheck: false,
    },
  });
  win.removeMenu();
  if (!DEV) win.setContentProtection(true);
  win.loadFile(path.join(__dirname, "..", "renderer", "index.html"));
  win.once("ready-to-show", () => {
    win.show();
    if (DEV && process.env.MAKONBOOK_DEV_SCRIPT) require(process.env.MAKONBOOK_DEV_SCRIPT)(win, app);
  });

  // Nothing leaves the app: no new windows, no navigation away.
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (event) => event.preventDefault());

  // Keys: no reload, dev tools, printing, copy/paste or zoom during the exam.
  win.webContents.on("before-input-event", (event, input) => {
    const key = (input.key || "").toLowerCase();
    const ctrl = input.control || input.meta;
    // Ctrl + / Ctrl − / Ctrl 0 change the size of the question text; the page itself never zooms.
    if (ctrl && !input.alt && ["+", "=", "-", "_", "0"].includes(key)) {
      event.preventDefault();
      if (input.type === "keyDown") send("text-size", { step: key === "0" ? 0 : (key === "-" || key === "_" ? -1 : 1) });
      return;
    }
    const blocked = key === "f5" || key === "f12" || key === "f11" || (input.alt && key === "f4")
      || (ctrl && ["r", "p", "s", "c", "x", "v", "a", "+", "-", "=", "0"].includes(key))
      || (ctrl && input.shift && ["i", "j", "c"].includes(key));
    if (blocked && (examRunning || key === "f12" || (ctrl && input.shift))) {
      event.preventDefault();
      if (examRunning && (key === "f12" || (ctrl && input.shift))) report("devtools", { key: input.key });
    }
  });

  win.on("blur", () => { if (examRunning) { report("focus_lost"); send("focus-lost", {}); } });
  win.on("close", (event) => {
    if (examRunning && !DEV) {
      event.preventDefault();
      report("quit_attempt");
      send("quit-blocked", {});
    }
  });
  screen.on("display-added", () => { if (examRunning) { report("display_added"); send("integrity", { ok: false, problems: [{ kind: "display_added", message: "A second screen was connected. Disconnect it." }] }); } });
}

// ------------------------------------------------------------------ renderer calls

ipcMain.handle("app:info", () => ({ version: app.getVersion(), server: SERVER }));

ipcMain.handle("app:check", async () =>
  checkComputer({ run, displays: screen.getAllDisplays().length, platform: process.platform }));

ipcMain.handle("app:login", async (_event, { username, password }) => {
  const data = await api("POST", "login/", { username, password });
  token = data.token;
  return { name: data.name };
});

ipcMain.handle("app:sessions", async () => api("GET", "sessions/"));

ipcMain.handle("app:join", async (_event, { session, code }) => {
  const result = await checkComputer({ run, displays: screen.getAllDisplays().length, platform: process.platform });
  if (!result.ok) return { blocked: result.problems };
  const data = await api("POST", `sessions/${session}/join/`, { code });
  currentSession = session;
  queue = new AnswerQueue(path.join(app.getPath("userData"), "answers.bin"), cipher());
  const offline = queue.pending(session); // answers typed during a crash or without internet
  data.answers = { ...data.answers, ...offline };
  setExamMode(true);
  clearInterval(flushTimer);
  flushTimer = setInterval(flush, 5000);
  flush();
  return data;
});

ipcMain.handle("app:answer", async (_event, { number, value }) => {
  if (!currentSession || !queue) return { pending: 0 };
  queue.put(currentSession, number, value);
  return flush();
});

ipcMain.handle("app:finish", async () => {
  const left = await flush();
  if (left.pending) {
    const choice = await dialog.showMessageBox(win, {
      type: "warning", buttons: ["Wait for the internet", "Finish anyway"], defaultId: 0, cancelId: 0,
      message: "Some answers have not reached the server yet.",
      detail: "Wait until the internet is back, otherwise those answers are lost.",
    });
    if (choice.response === 0) return { finished: false };
  }
  try { await api("POST", `sessions/${currentSession}/finish/`); } catch (error) { /* closed already */ }
  if (queue) queue.clear(currentSession);
  clearInterval(flushTimer);
  currentSession = null;
  setExamMode(false);
  return { finished: true };
});

ipcMain.handle("app:leave", async () => {
  // Called after the server closed the exam (time up / the exam coordinator closed it).
  clearInterval(flushTimer);
  currentSession = null;
  setExamMode(false);
  return { ok: true };
});

ipcMain.handle("app:time", async () => api("GET", "time/"));

app.whenReady().then(createWindow);
app.on("window-all-closed", () => app.quit());
app.on("before-quit", (event) => { if (examRunning && !DEV) event.preventDefault(); });
