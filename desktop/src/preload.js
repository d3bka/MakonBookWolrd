// The only bridge between the exam page and the app: a few named calls, nothing else.
const { contextBridge, ipcRenderer } = require("electron");

const call = (channel, payload) => ipcRenderer.invoke(channel, payload);

contextBridge.exposeInMainWorld("exam", {
  info: () => call("app:info"),
  check: () => call("app:check"),
  login: (username, password) => call("app:login", { username, password }),
  sessions: () => call("app:sessions"),
  join: (session, code) => call("app:join", { session, code }),
  answer: (number, value) => call("app:answer", { number, value }),
  finish: () => call("app:finish"),
  leave: () => call("app:leave"),
  time: () => call("app:time"),
  on: (channel, handler) => {
    const allowed = ["connection", "exam-closed", "focus-lost", "quit-blocked", "integrity", "text-size"];
    if (allowed.includes(channel)) ipcRenderer.on(channel, (_event, payload) => handler(payload));
  },
});
