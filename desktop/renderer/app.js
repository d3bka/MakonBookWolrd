/* MakonBook Exam — the exam page. Talks to the app only through window.exam.
 * 0.2.0: laid out like a digital SAT screen — passage and question side by side (R&W), one centred
 * column (Math), highlights, Mark for Review, crossing out choices, a question map, a "Check your work"
 * page, text size / font / line spacing, a line reader, and (when the variant allows) the Desmos
 * calculator and the reference sheet. Answers still go to the server exactly as before. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const screens = ["login", "sessions", "blocked", "exam", "done"];
  const SIZES = [14, 15.5, 17, 19.5, 22];
  const FONTS = { sans: '"Segoe UI", system-ui, sans-serif', serif: 'Georgia, Cambria, "Times New Roman", serif' };
  const LINES = { normal: 1.6, wide: 2 };
  const DESMOS_URL = /^https:\/\/www\.desmos\.com\/api\/v[\d.]+\/calculator\.js\?apiKey=[\w-]+$/;

  const state = {
    session: null, title: "", subject: "", student: "", tools: {}, desmosSrc: "",
    questions: [], answers: {}, index: 0, deadline: 0, offset: 0, pendingSession: null,
    marked: new Set(), struck: {}, highlights: {}, eliminate: false, reviewing: false,
    timerHidden: false, fiveMinutes: false,
  };

  // ---------------------------------------------------------------- small helpers

  function show(name) {
    screens.forEach((s) => { $(`screen-${s}`).hidden = s !== name; });
    $("line-band").hidden = !(name === "exam" && prefs.reader);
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

  function read(key, fallback) {
    try { const raw = localStorage.getItem(key); return raw ? JSON.parse(raw) : fallback; } catch (error) { return fallback; }
  }
  function write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (error) { /* storage full or blocked */ }
  }
  function forget(key) {
    try { localStorage.removeItem(key); } catch (error) { /* nothing to do */ }
  }

  // ---------------------------------------------------------------- text size, font, spacing (kept on this computer)

  const prefs = Object.assign({ size: 2, font: "sans", line: "normal", left: 50, reader: false, calcW: 440 }, read("mbx.prefs", {}));

  function applyPrefs() {
    prefs.size = Math.max(0, Math.min(SIZES.length - 1, Number(prefs.size) || 0));
    if (!FONTS[prefs.font]) prefs.font = "sans";
    if (!LINES[prefs.line]) prefs.line = "normal";
    const root = document.documentElement.style;
    root.setProperty("--q-size", `${SIZES[prefs.size]}px`);
    root.setProperty("--q-font", FONTS[prefs.font]);
    root.setProperty("--q-line", String(LINES[prefs.line]));
    $("x-body").style.setProperty("--left", `${prefs.left}%`);
    prefs.calcW = Math.max(320, Number(prefs.calcW) || 440);
    $("calc").style.setProperty("--calc-w", `${prefs.calcW}px`);
    document.querySelectorAll("#size-seg button").forEach((b) => b.classList.toggle("on", Number(b.dataset.size) === prefs.size));
    document.querySelectorAll("#font-seg button").forEach((b) => b.classList.toggle("on", b.dataset.font === prefs.font));
    document.querySelectorAll("#line-seg button").forEach((b) => b.classList.toggle("on", b.dataset.line === prefs.line));
    $("line-reader").checked = Boolean(prefs.reader);
    $("line-band").hidden = !(prefs.reader && !$("screen-exam").hidden);
    write("mbx.prefs", prefs);
  }

  document.querySelectorAll("#size-seg button").forEach((b) => b.addEventListener("click", () => { prefs.size = Number(b.dataset.size); applyPrefs(); }));
  document.querySelectorAll("#font-seg button").forEach((b) => b.addEventListener("click", () => { prefs.font = b.dataset.font; applyPrefs(); }));
  document.querySelectorAll("#line-seg button").forEach((b) => b.addEventListener("click", () => { prefs.line = b.dataset.line; applyPrefs(); }));
  $("line-reader").addEventListener("change", () => { prefs.reader = $("line-reader").checked; applyPrefs(); });
  window.exam.on("text-size", (data) => {
    prefs.size = data.step === 0 ? 2 : prefs.size + data.step;
    applyPrefs();
  });
  document.addEventListener("mousemove", (event) => {
    if (prefs.reader) $("line-band").style.setProperty("--ly", `${event.clientY}px`);
  });
  applyPrefs();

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
          <button class="btn primary" type="submit">Start</button>`;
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

  const workKey = () => `mbx.work.${state.session}.${state.student}`;

  function saveWork() {
    if (!state.session) return;
    write(workKey(), { marked: [...state.marked], struck: state.struck, highlights: state.highlights });
  }

  function directions() {
    if (state.subject === "math") {
      return [
        "The questions in this section cover a range of important math skills.",
        state.tools.calculator ? "You may use the calculator (top right) on every question." : "A calculator is not allowed in this exam.",
        "Unless stated otherwise, figures are drawn to scale, lie in a plane, and the domain of a function is the set of all real numbers for which the function is defined.",
        "For multiple-choice questions, choose the best answer. For questions with an answer box, type a number or a fraction (for example 5/2). Don't type a mixed number: 3 1/2 should be typed as 7/2 or 3.5.",
      ];
    }
    return [
      "The questions in this section cover reading and writing skills. Each question has one or more passages, which may include a table or graph.",
      "Read each passage and question carefully, then choose the best answer based on the passage or passages. Each question has a single best answer.",
    ];
  }

  function begin(data) {
    state.session = data.session;
    state.title = data.title;
    state.subject = data.subject || "";
    state.student = data.student || $("who").textContent || "";
    state.tools = data.tools || {};
    state.desmosSrc = data.desmos_src || "";
    state.questions = data.questions;
    state.answers = Object.assign({}, data.answers);
    state.index = 0;
    state.reviewing = false;
    state.eliminate = false;
    state.fiveMinutes = false;
    state.deadline = new Date(data.deadline).getTime();
    state.offset = new Date(data.server_time).getTime() - Date.now();
    const work = read(workKey(), {});
    state.marked = new Set(work.marked || []);
    state.struck = work.struck || {};
    state.highlights = work.highlights || {};

    $("exam-title").textContent = data.title;
    $("student-name").textContent = state.student;
    $("watermark").textContent = (data.watermark + "     ").repeat(80);
    $("tool-calc").hidden = !state.tools.calculator;
    $("tool-ref").hidden = !state.tools.reference;
    if (state.tools.calculator) loadDesmos();  // ready before the student opens it
    const text = $("dir-text");
    text.innerHTML = "";
    directions().forEach((line) => { const p = document.createElement("p"); p.textContent = line; text.appendChild(p); });
    closeAll();
    resetCalculator();
    setHighlighting(false);
    buildGrid($("nav"));
    buildGrid($("review-grid"));
    $("x-body").hidden = false;
    $("review").hidden = true;
    render();
    show("exam");
    tick();
  }

  function leaveExam() {
    if (state.session) { forget(workKey()); forget(calcKey()); }
    state.session = null;
    closeAll();
    resetCalculator();
    setHighlighting(false);
  }

  // -------- the question map (footer pop-up and the review page)

  function buildGrid(grid) {
    grid.innerHTML = "";
    state.questions.forEach((q, i) => {
      const b = document.createElement("button");
      b.textContent = i + 1;
      b.addEventListener("click", () => goTo(i));
      grid.appendChild(b);
    });
  }

  function paintGrids() {
    [$("nav"), $("review-grid")].forEach((grid) => {
      [...grid.children].forEach((b, i) => {
        const q = state.questions[i];
        b.className = [state.answers[q.n] ? "answered" : "", state.marked.has(q.n) ? "marked" : "",
          !state.reviewing && i === state.index ? "current" : ""].filter(Boolean).join(" ");
        b.setAttribute("aria-label", `Question ${i + 1}${state.answers[q.n] ? ", answered" : ", unanswered"}${state.marked.has(q.n) ? ", marked for review" : ""}`);
      });
    });
    const done = state.questions.filter((q) => state.answers[q.n]).length;
    $("nav-title").textContent = `${state.title} · ${done} of ${state.questions.length} answered`;
    $("review-title").textContent = `${state.title} · ${done} of ${state.questions.length} answered`;
  }

  function goTo(i) {
    closePops();
    state.reviewing = false;
    state.index = i;
    $("review").hidden = true;
    $("x-body").hidden = false;
    render();
  }

  function openReview() {
    closePops();
    state.reviewing = true;
    $("x-body").hidden = true;
    $("review").hidden = false;
    $("q-number").textContent = "Check your work";
    $("next").hidden = true;
    $("prev").disabled = false;
    paintGrids();
  }

  // -------- one question

  function math(el) {
    try {
      window.renderMathInElement(el, { delimiters: [{ left: "\\(", right: "\\)", display: false }, { left: "\\[", right: "\\]", display: true }], throwOnError: false });
    } catch (error) { /* plain text stays readable */ }
  }

  const passageBox = () => ($("x-body").classList.contains("split") ? $("q-passage") : $("q-inline-passage"));

  function render() {
    const q = state.questions[state.index];
    const split = state.subject !== "math" && Boolean(q.passage || q.image);
    const body = $("x-body");
    body.classList.toggle("split", split);
    body.classList.toggle("single", !split);
    const saved = state.highlights[q.n] || {};

    // passage and figure: the left pane (split) or above the question (single column)
    const passage = passageBox();
    const other = split ? $("q-inline-passage") : $("q-passage");
    other.innerHTML = "";
    other.hidden = true;
    passage.innerHTML = saved.passage != null ? saved.passage : (q.passage || "");
    passage.hidden = !q.passage;
    const image = split ? $("q-image") : $("q-inline-image");
    const otherImage = split ? $("q-inline-image") : $("q-image");
    otherImage.hidden = true;
    otherImage.removeAttribute("src");
    image.hidden = !q.image;
    if (q.image) image.src = q.image;

    $("q-badge").textContent = state.index + 1;
    $("mark").setAttribute("aria-pressed", String(state.marked.has(q.n)));
    $("elim").setAttribute("aria-pressed", String(state.eliminate));
    $("elim").hidden = q.kind === "written";
    $("q-text").innerHTML = saved.question != null ? saved.question : (q.question || "");

    const choices = $("q-choices");
    choices.innerHTML = "";
    $("q-written").hidden = q.kind !== "written";
    if (q.kind === "written") {
      $("q-input").value = state.answers[q.n] || "";
      preview($("q-input").value);
    } else {
      const struck = state.struck[q.n] || [];
      q.choices.forEach((c) => {
        const crossed = struck.includes(c.letter);
        const row = document.createElement("div");
        row.className = "choice-row";
        const b = document.createElement("button");
        b.className = "choice" + (state.answers[q.n] === c.letter ? " picked" : "") + (crossed ? " struck" : "");
        b.setAttribute("aria-pressed", String(state.answers[q.n] === c.letter));
        b.innerHTML = `<b>${c.letter}</b><span></span>`;
        b.querySelector("span").innerHTML = c.html || "";
        if (c.image) { const img = document.createElement("img"); img.src = c.image; img.alt = ""; b.querySelector("span").appendChild(img); }
        b.addEventListener("click", () => {
          if (crossed) setStruck(q, c.letter, false);  // choosing a crossed-out answer brings it back
          if (state.answers[q.n] !== c.letter) pick(q, c.letter);
        });
        row.appendChild(b);
        if (state.eliminate) {
          const s = document.createElement("button");
          s.className = "strike" + (crossed ? " undo" : "");
          s.textContent = crossed ? "Undo" : c.letter;
          s.setAttribute("aria-label", crossed ? `Bring back choice ${c.letter}` : `Cross out choice ${c.letter}`);
          s.addEventListener("click", () => setStruck(q, c.letter, !crossed));
          row.appendChild(s);
        }
        choices.appendChild(row);
      });
    }
    [passage, $("q-text"), choices].forEach(math);
    $("pane-left").scrollTop = 0;
    $("pane-right").scrollTop = 0;
    $("q-number").textContent = `Question ${state.index + 1} of ${state.questions.length}`;
    $("prev").disabled = state.index === 0;
    $("next").hidden = false;
    paintGrids();
  }

  function setStruck(q, letter, on) {
    const list = new Set(state.struck[q.n] || []);
    if (on) list.add(letter); else list.delete(letter);
    state.struck[q.n] = [...list];
    saveWork();
    if (on && state.answers[q.n] === letter) { pick(q, ""); return; }  // crossing out the chosen answer removes it
    render();
  }

  async function pick(q, value) {
    if (value) state.answers[q.n] = value; else delete state.answers[q.n];
    if (q.kind === "written") paintGrids(); else render();
    setNet(false, "Saving…");
    try {
      const result = await window.exam.answer(q.n, value);
      setNet(!result.pending, result.pending ? `${result.pending} waiting for internet` : "Saved");
    } catch (error) {
      setNet(false, "Waiting for internet");
    }
  }

  function preview(value) {
    const el = $("q-preview");
    const v = String(value || "").trim();
    const fraction = v.match(/^(-?)(\d*\.?\d+)\/(\d*\.?\d+)$/);
    if (fraction && window.katex) {
      try { window.katex.render(`${fraction[1]}\\dfrac{${fraction[2]}}{${fraction[3]}}`, el, { throwOnError: false }); return; } catch (error) { /* fall through */ }
    }
    el.textContent = v;
  }

  let typing = null;
  $("q-input").addEventListener("input", () => {
    const q = state.questions[state.index];
    preview($("q-input").value);
    clearTimeout(typing);
    typing = setTimeout(() => pick(q, $("q-input").value.trim()), 600);
  });

  $("mark").addEventListener("click", () => {
    const q = state.questions[state.index];
    if (state.marked.has(q.n)) state.marked.delete(q.n); else state.marked.add(q.n);
    $("mark").setAttribute("aria-pressed", String(state.marked.has(q.n)));
    saveWork();
    paintGrids();
  });
  $("elim").addEventListener("click", () => { state.eliminate = !state.eliminate; render(); });

  $("prev").addEventListener("click", () => {
    if (state.reviewing) { goTo(state.questions.length - 1); return; }
    if (state.index > 0) goTo(state.index - 1);
  });
  $("next").addEventListener("click", () => {
    if (state.index < state.questions.length - 1) goTo(state.index + 1);
    else openReview();
  });
  $("go-review").addEventListener("click", openReview);

  // -------- the passage / question divider

  (function divider() {
    const bar = $("divider");
    let dragging = false;
    const place = (x) => {
      const box = $("x-body").getBoundingClientRect();
      prefs.left = Math.round(Math.max(25, Math.min(75, ((x - box.left) / box.width) * 100)));
      $("x-body").style.setProperty("--left", `${prefs.left}%`);
    };
    bar.addEventListener("pointerdown", (event) => { dragging = true; bar.setPointerCapture(event.pointerId); });
    bar.addEventListener("pointermove", (event) => { if (dragging) place(event.clientX); });
    bar.addEventListener("pointerup", () => { if (dragging) { dragging = false; applyPrefs(); } });
    bar.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      prefs.left = Math.max(25, Math.min(75, prefs.left + (event.key === "ArrowLeft" ? -3 : 3)));
      applyPrefs();
    });
  })();

  // -------- highlighting

  function setHighlighting(on) {
    document.body.classList.toggle("hl-on", on);
    $("tool-highlight").setAttribute("aria-pressed", String(on));
    if (on) notice("Select text in the passage or the question to highlight it. Click a highlight to remove it.");
  }

  function saveHighlights() {
    const q = state.questions[state.index];
    state.highlights[q.n] = { passage: passageBox().innerHTML, question: $("q-text").innerHTML };
    saveWork();
  }

  function zoneOf(node) {
    const el = node && (node.nodeType === 1 ? node : node.parentElement);
    return el ? el.closest(".hl-zone") : null;
  }

  function highlightSelection() {
    const selection = window.getSelection();
    if (!selection.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    const zone = zoneOf(range.commonAncestorContainer);
    if (!zone) { selection.removeAllRanges(); return; }
    const nodes = [];
    const walker = document.createTreeWalker(zone, NodeFilter.SHOW_TEXT, {
      acceptNode: (node) => (range.intersectsNode(node) && node.nodeValue.trim() && !node.parentElement.closest(".katex, mark.hl")
        ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT),
    });
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach((node) => {
      const start = node === range.startContainer ? range.startOffset : 0;
      const end = node === range.endContainer ? range.endOffset : node.nodeValue.length;
      if (end <= start) return;
      let target = node;
      if (start > 0) target = target.splitText(start);
      if (end - start < target.nodeValue.length) target.splitText(end - start);
      const mark = document.createElement("mark");
      mark.className = "hl";
      target.parentNode.insertBefore(mark, target);
      mark.appendChild(target);
    });
    selection.removeAllRanges();
    if (nodes.length) saveHighlights();
  }

  document.addEventListener("mouseup", () => { if (document.body.classList.contains("hl-on")) highlightSelection(); });
  document.addEventListener("click", (event) => {
    if (!document.body.classList.contains("hl-on")) return;
    const mark = event.target.closest && event.target.closest("mark.hl");
    if (!mark) return;
    const parent = mark.parentNode;
    while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
    parent.removeChild(mark);
    parent.normalize();
    saveHighlights();
  });
  $("tool-highlight").addEventListener("click", () => setHighlighting(!document.body.classList.contains("hl-on")));

  // -------- pop-ups (one at a time) and floating tools

  const pops = { "nav-pop": "nav-toggle", "dir-pop": "directions-btn", "text-pop": "tool-text" };

  function closePops() {
    Object.entries(pops).forEach(([pop, button]) => { $(pop).hidden = true; $(button).setAttribute("aria-expanded", "false"); });
  }

  function togglePop(pop) {
    const open = $(pop).hidden;
    closePops();
    if (open) { $(pop).hidden = false; $(pops[pop]).setAttribute("aria-expanded", "true"); }
  }

  function closeAll() {
    closePops();
    ["calc", "ref"].forEach((tool) => setTool(tool, false));
  }

  Object.entries(pops).forEach(([pop, button]) => $(button).addEventListener("click", (event) => { event.stopPropagation(); togglePop(pop); }));
  document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", closePops));
  document.addEventListener("mousedown", (event) => {
    const inside = Object.entries(pops).some(([pop, button]) => $(pop).contains(event.target) || $(button).contains(event.target));
    if (!inside) closePops();
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closePops(); });

  const toolButtons = { calc: "tool-calc", ref: "tool-ref" };

  function setTool(tool, on) {
    $(tool).hidden = !on;
    $(toolButtons[tool]).setAttribute("aria-pressed", String(on));
    if (on && tool === "calc") loadCalculator();
  }

  $("tool-calc").addEventListener("click", () => setTool("calc", $("calc").hidden));
  $("tool-ref").addEventListener("click", () => setTool("ref", $("ref").hidden));
  document.querySelectorAll("[data-close-tool]").forEach((b) => b.addEventListener("click", () => setTool(b.dataset.closeTool, false)));
  function setCalcSize(big) {
    $("calc").classList.toggle("big", big);
    $("calc-size").setAttribute("aria-label", big ? "Collapse the calculator" : "Expand the calculator");
    $("calc-size").title = big ? "Collapse" : "Expand";
  }
  $("calc-size").addEventListener("click", () => setCalcSize(!$("calc").classList.contains("big")));

  // the calculator's right edge: drag it (or use the arrow keys) to make the pane wider or narrower
  (function calcGrip() {
    const grip = $("calc-grip");
    let dragging = false;
    const place = (width) => {
      prefs.calcW = Math.round(Math.max(320, Math.min(window.innerWidth - 420, width)));
      $("calc").style.setProperty("--calc-w", `${prefs.calcW}px`);
    };
    grip.addEventListener("pointerdown", (event) => { dragging = true; grip.setPointerCapture(event.pointerId); });
    grip.addEventListener("pointermove", (event) => { if (dragging) place(event.clientX - $("calc").getBoundingClientRect().left); });
    grip.addEventListener("pointerup", () => { if (dragging) { dragging = false; applyPrefs(); } });
    grip.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      place(prefs.calcW + (event.key === "ArrowLeft" ? -24 : 24));
      applyPrefs();
    });
  })();

  // drag a tool by its title bar; it stays inside the window
  document.querySelectorAll("[data-drag]").forEach((head) => {
    const box = $(head.dataset.drag);
    let from = null;
    head.addEventListener("pointerdown", (event) => {
      if (event.target.closest("button")) return;
      const rect = box.getBoundingClientRect();
      from = { x: event.clientX - rect.left, y: event.clientY - rect.top };
      head.setPointerCapture(event.pointerId);
    });
    head.addEventListener("pointermove", (event) => {
      if (!from) return;
      const left = Math.max(0, Math.min(window.innerWidth - 120, event.clientX - from.x));
      const top = Math.max(0, Math.min(window.innerHeight - 60, event.clientY - from.y));
      Object.assign(box.style, { left: `${left}px`, top: `${top}px`, right: "auto" });
    });
    head.addEventListener("pointerup", () => { from = null; });
  });

  // -------- the Desmos calculator (only when the exam variant allows it), set up as in Bluebook:
  // graphing, tables, sliders, the keypad and degree/radian settings; no images, folders, notes,
  // links or graph links. The student's work stays for the whole exam (closing the pane or even
  // restarting the app keeps it) and is forgotten when the exam ends.

  const DESMOS_OPTIONS = {
    keypad: true, graphpaper: true, expressions: true, settingsMenu: true, zoomButtons: true,
    expressionsTopbar: true, pointsOfInterest: true, trace: true, sliders: true, border: false,
    images: false, folders: false, notes: false, links: false, pasteGraphLink: false,
    qwertyKeyboard: true, decimalToFraction: true,
  };
  let calculator = null;
  let desmosScript = null;
  let calcSaveTimer = null;
  const calcKey = () => `mbx.calc.${state.session}.${state.student}`;

  function calcNote(text) {
    $("calc-body").innerHTML = "";
    const p = document.createElement("p");
    p.className = "calc-note";
    p.textContent = text;
    $("calc-body").appendChild(p);
  }

  function resetCalculator() {
    clearTimeout(calcSaveTimer);
    if (calculator) { try { calculator.destroy(); } catch (error) { /* already gone */ } }
    calculator = null;
    calcNote("Loading the calculator…");
    setCalcSize(false);
  }

  // Desmos's script, loaded once (begin() starts it early so the calculator opens at once)
  function loadDesmos() {
    if (window.Desmos && window.Desmos.GraphingCalculator) return Promise.resolve(true);
    if (!DESMOS_URL.test(state.desmosSrc)) return Promise.resolve(false);
    if (!desmosScript) {
      desmosScript = new Promise((resolve) => {
        const script = document.createElement("script");
        script.src = state.desmosSrc;
        script.async = true;
        script.onload = () => resolve(Boolean(window.Desmos && window.Desmos.GraphingCalculator));
        script.onerror = () => { script.remove(); desmosScript = null; resolve(false); };
        document.head.appendChild(script);
      });
    }
    return desmosScript;
  }

  function startCalculator() {
    const el = document.createElement("div");
    el.style.cssText = "position:absolute;inset:0";
    $("calc-body").innerHTML = "";
    $("calc-body").appendChild(el);
    calculator = window.Desmos.GraphingCalculator(el, DESMOS_OPTIONS);
    const saved = read(calcKey(), null);
    if (saved) { try { calculator.setState(saved, { allowUndo: false }); } catch (error) { /* start empty */ } }
    calculator.observeEvent("change", () => {
      clearTimeout(calcSaveTimer);
      calcSaveTimer = setTimeout(() => { if (calculator && state.session) write(calcKey(), calculator.getState()); }, 400);
    });
  }

  async function loadCalculator() {
    if (calculator || !state.tools.calculator) return;
    calcNote("Loading the calculator…");
    const ok = await loadDesmos();
    if (calculator || $("calc").hidden || !state.session) return;
    if (ok) startCalculator();
    else if (!DESMOS_URL.test(state.desmosSrc)) calcNote("The calculator is not available. Tell the exam coordinator.");
    else calcNote("The calculator needs the internet. Check the connection, then close the calculator and open it again.");
  }

  if (window.ResizeObserver) new ResizeObserver(() => { if (calculator) calculator.resize(); }).observe($("calc"));

  // -------- the clock

  $("timer-toggle").addEventListener("click", () => {
    state.timerHidden = !state.timerHidden;
    $("timer").style.visibility = state.timerHidden ? "hidden" : "";
    $("timer-toggle").textContent = state.timerHidden ? "Show" : "Hide";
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
    if (left < 5 * 60000 && left > 0 && !state.fiveMinutes) {
      state.fiveMinutes = true;
      if (state.timerHidden) $("timer-toggle").click();
      notice("5 minutes left.");
    }
    if (left <= 0) { finish(true); return; }
    setTimeout(tick, 500);
  }

  // -------- finishing

  async function finish(timeUp) {
    if (!state.session) return;
    if (!timeUp) {
      const empty = state.questions.filter((q) => !state.answers[q.n]).length;
      const ask = empty ? `${empty} question(s) have no answer. Finish anyway? You cannot come back.` : "Finish the exam? You cannot come back.";
      if (!window.confirm(ask)) return;
    }
    const result = await window.exam.finish();
    if (!result.finished) return;
    leaveExam();
    $("done-title").textContent = timeUp ? "Time is up" : "Done";
    $("done-text").textContent = "Your answers are saved. The results appear in MakonBook once they are published.";
    show("done");
  }

  $("finish").addEventListener("click", () => finish(false));

  // -------- messages from the app

  window.exam.on("connection", (data) => setNet(data.online, data.online ? "Saved" : "Waiting for internet"));
  window.exam.on("exam-closed", async (data) => {
    leaveExam();
    await window.exam.leave();
    $("done-title").textContent = "The exam is closed";
    $("done-text").textContent = data.reason || "Your answers so far are saved.";
    show("done");
  });

  function banner(text, ms, info) {
    const box = $("warning");
    box.textContent = text;
    box.classList.toggle("info", info);
    box.hidden = false;
    clearTimeout(banner.timer);
    banner.timer = setTimeout(() => { box.hidden = true; }, ms);
  }
  const notice = (text) => banner(text, 5000, true);
  const warn = (text) => banner(text, 8000, false);
  window.exam.on("focus-lost", () => warn("You left the exam window. The exam coordinator sees this."));
  window.exam.on("quit-blocked", () => warn("The app cannot be closed during the exam. Finish the exam on the “Check your work” page."));
  window.exam.on("integrity", (data) => warn(data.problems.map((p) => p.message).join(" ")));
  document.addEventListener("contextmenu", (event) => event.preventDefault());
})();
