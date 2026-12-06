/* MakonBook Exam — the exam page. Talks to the app only through window.exam. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const screens = ["login", "sessions", "blocked", "exam", "done"];
  const state = { session: null, questions: [], answers: {}, index: 0, deadline: 0, offset: 0, pendingSession: null };

  function show(name) {
    screens.forEach((s) => { $(`screen-${s}`).hidden = s !== name; });
  }

  function message(error) {
    // "Error invoking remote method 'app:login': Error: Wrong login or password." -> the last part
    const text = String((error && error.message) || error || "Something went wrong.");
    return text.replace(/^Error invoking remote method '[^']+': (Error: )?/, "");
  }

  function fail(id, error) {
    const el = $(id);
    el.textContent = message(error);
    el.hidden = false;
  }

  // ---------------------------------------------------------------- sign in and sessions

  window.exam.info().then((info) => { $("app-version").textContent = `Version ${info.version} · ${info.server}`; });

  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    $("login-error").hidden = true;
    try {
      const me = await window.exam.login($("login-user").value, $("login-pass").value);
      $("login-pass").value = "";
      $("who").textContent = me.name;
      await loadSessions();
    } catch (error) {
      fail("login-error", error);
    }
  });

  async function loadSessions() {
    $("sessions-error").hidden = true;
    show("sessions");
    const list = $("session-list");
    list.innerHTML = "";
    try {
      const data = await window.exam.sessions();
      if (!data.sessions.length) {
        list.innerHTML = '<p class="empty">No exam is open for you right now.</p>';
        return;
      }
      data.sessions.forEach((s) => {
        const item = document.createElement("form");
        item.className = "session";
        const start = new Date(s.starts_at);
        item.innerHTML = `<div><strong></strong><span class="muted"></span></div>
          <input class="code" maxlength="8" placeholder="Room code" required autocomplete="off">
          <button class="primary" type="submit">Start</button>`;
        item.querySelector("strong").textContent = s.title;
        item.querySelector(".muted").textContent =
          ` · ${start.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ${s.duration_minutes} min${s.room ? " · " + s.room : ""}`;
        item.addEventListener("submit", (event) => {
          event.preventDefault();
          start_(s.session, item.querySelector(".code").value);
        });
        list.appendChild(item);
      });
    } catch (error) {
      fail("sessions-error", error);
    }
  }

  $("refresh").addEventListener("click", loadSessions);
  $("back-to-sessions").addEventListener("click", loadSessions);
  $("done-back").addEventListener("click", loadSessions);
  $("recheck").addEventListener("click", () => state.pendingSession && start_(state.pendingSession.session, state.pendingSession.code));

  async function start_(session, code) {
    state.pendingSession = { session, code };
    try {
      const data = await window.exam.join(session, code);
      if (data.blocked) {
        $("problems").innerHTML = "";
        data.blocked.forEach((p) => { const li = document.createElement("li"); li.textContent = p.message; $("problems").appendChild(li); });
        show("blocked");
        return;
      }
      begin(data);
    } catch (error) {
      fail("sessions-error", error);
    }
  }

  // ---------------------------------------------------------------- the exam

  function begin(data) {
    state.session = data.session;
    state.questions = data.questions;
    state.answers = Object.assign({}, data.answers);
    state.index = 0;
    state.deadline = new Date(data.deadline).getTime();
    state.offset = new Date(data.server_time).getTime() - Date.now();
    $("exam-title").textContent = data.title;
    $("watermark").textContent = (data.watermark + "     ").repeat(80);
    buildNav();
    render();
    show("exam");
    tick();
  }

  function buildNav() {
    const nav = $("nav");
    nav.innerHTML = "";
    state.questions.forEach((q, i) => {
      const b = document.createElement("button");
      b.textContent = i + 1;
      b.addEventListener("click", () => { state.index = i; render(); });
      nav.appendChild(b);
    });
  }

  function paintNav() {
    [...$("nav").children].forEach((b, i) => {
      const q = state.questions[i];
      b.className = (state.answers[q.n] ? "answered" : "") + (i === state.index ? " current" : "");
    });
    const done = state.questions.filter((q) => state.answers[q.n]).length;
    $("exam-progress").textContent = ` · ${done} of ${state.questions.length} answered`;
  }

  function math(el) {
    try {
      window.renderMathInElement(el, { delimiters: [{ left: "\\(", right: "\\)", display: false }, { left: "\\[", right: "\\]", display: true }], throwOnError: false });
    } catch (error) { /* plain text stays readable */ }
  }

  function render() {
    const q = state.questions[state.index];
    $("q-number").textContent = `Question ${state.index + 1} of ${state.questions.length}`;
    $("q-passage").innerHTML = q.passage || "";
    $("q-passage").hidden = !q.passage;
    $("q-text").innerHTML = q.question || "";
    $("q-image").hidden = !q.image;
    if (q.image) $("q-image").src = q.image;
    const choices = $("q-choices");
    choices.innerHTML = "";
    $("q-written").hidden = q.kind !== "written";
    if (q.kind === "written") {
      $("q-input").value = state.answers[q.n] || "";
    } else {
      q.choices.forEach((c) => {
        const b = document.createElement("button");
        b.className = "choice" + (state.answers[q.n] === c.letter ? " picked" : "");
        b.innerHTML = `<b>${c.letter}</b><span></span>`;
        b.querySelector("span").innerHTML = c.html || "";
        if (c.image) { const img = document.createElement("img"); img.src = c.image; img.alt = ""; b.querySelector("span").appendChild(img); }
        b.addEventListener("click", () => pick(q, state.answers[q.n] === c.letter ? "" : c.letter));
        choices.appendChild(b);
      });
    }
    [$("q-passage"), $("q-text"), choices].forEach(math);
    $("prev").disabled = state.index === 0;
    $("next").textContent = state.index === state.questions.length - 1 ? "Review" : "Next →";
    paintNav();
  }

  async function pick(q, value) {
    if (value) state.answers[q.n] = value; else delete state.answers[q.n];
    render();
    setNet(false, "Saving…");
    try {
      const result = await window.exam.answer(q.n, value);
      setNet(!result.pending, result.pending ? `${result.pending} waiting for internet` : "Saved");
    } catch (error) {
      setNet(false, "Waiting for internet");
    }
  }

  let typing = null;
  $("q-input").addEventListener("input", () => {
    const q = state.questions[state.index];
    clearTimeout(typing);
    typing = setTimeout(() => pick(q, $("q-input").value.trim()), 600);
  });

  $("prev").addEventListener("click", () => { if (state.index > 0) { state.index -= 1; render(); } });
  $("next").addEventListener("click", () => {
    if (state.index < state.questions.length - 1) { state.index += 1; render(); }
    else {
      const first = state.questions.findIndex((q) => !state.answers[q.n]);
      if (first >= 0) { state.index = first; render(); }
    }
  });

  function setNet(ok, text) {
    $("net").className = "pill " + (ok ? "ok" : "warn");
    $("net").textContent = text;
  }

  function tick() {
    if (!state.session) return;
    const left = Math.max(0, state.deadline - (Date.now() + state.offset));
    const minutes = Math.floor(left / 60000);
    const seconds = Math.floor((left % 60000) / 1000);
    $("timer").textContent = `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
    $("timer").classList.toggle("low", left < 5 * 60000);
    if (left <= 0) { finish(true); return; }
    setTimeout(tick, 500);
  }

  async function finish(timeUp) {
    if (!state.session) return;
    if (!timeUp) {
      const empty = state.questions.filter((q) => !state.answers[q.n]).length;
      const ask = empty ? `${empty} question(s) have no answer. Finish anyway?` : "Finish the exam? You cannot come back.";
      if (!window.confirm(ask)) return;
    }
    const result = await window.exam.finish();
    if (!result.finished) return;
    state.session = null;
    $("done-title").textContent = timeUp ? "Time is up" : "Done";
    show("done");
  }

  $("finish").addEventListener("click", () => finish(false));

  window.exam.on("connection", (data) => setNet(data.online, data.online ? "Saved" : "Waiting for internet"));
  window.exam.on("exam-closed", async (data) => {
    state.session = null;
    await window.exam.leave();
    $("done-title").textContent = "The exam is closed";
    $("done-text").textContent = data.reason || "Your answers so far are saved.";
    show("done");
  });
  function warn(text) {
    const box = $("warning");
    box.textContent = text;
    box.hidden = false;
    clearTimeout(warn.timer);
    warn.timer = setTimeout(() => { box.hidden = true; }, 8000);
  }
  window.exam.on("focus-lost", () => warn("You left the exam window. The exam coordinator sees this."));
  window.exam.on("quit-blocked", () => warn("The app cannot be closed during the exam. Press Finish when you are done."));
  window.exam.on("integrity", (data) => warn(data.problems.map((p) => p.message).join(" ")));
  document.addEventListener("contextmenu", (event) => event.preventDefault());
})();
