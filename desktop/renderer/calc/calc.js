/* MakonBook Calculator — the panel.
 * Expression list (formula fields from MathLive), sliders, tables, regressions, the keypad,
 * settings and undo. The graph is calc/graph.js, the maths calc/math.js. Works offline.
 *   const calc = MakonCalc.create(element);
 *   calc.getState() / calc.setState(state) / calc.observeEvent("change", fn) / calc.resize() / calc.destroy()
 */
(function (root) {
  "use strict";
  const M = root.MakonCalcMath;
  const COLORS = ["#c0392b", "#2563eb", "#16a34a", "#7c3aed", "#ea580c", "#111827"];
  const REG_DIGITS = 8; // a fitted m or R² is good to ~10 digits at best; 12 would show noise
  const SHORTCUTS = {
    pi: "\\pi", theta: "\\theta", sqrt: "\\sqrt{#?}", sin: "\\sin", cos: "\\cos", tan: "\\tan", sec: "\\sec",
    csc: "\\csc", cot: "\\cot", arcsin: "\\arcsin", arccos: "\\arccos", arctan: "\\arctan", ln: "\\ln", log: "\\log",
    exp: "\\exp", mean: "\\operatorname{mean}", median: "\\operatorname{median}", stdev: "\\operatorname{stdev}",
    total: "\\operatorname{total}", count: "\\operatorname{count}", min: "\\min", max: "\\max", abs: "\\left|#?\\right|",
    "<=": "\\le", ">=": "\\ge", infinity: "\\infty", "*": "\\cdot",
  };
  // keys (besides characters) kept for a line that is about to get the focus, and how they are replayed
  const KEPT_KEYS = new Map([["Enter", null], ["Backspace", "deleteBackward"], ["ArrowLeft", "moveToPreviousChar"],
    ["ArrowRight", "moveToNextChar"], ["ArrowUp", "moveUp"], ["ArrowDown", "moveDown"]]);
  let counter = 0;
  const newId = () => `e${Date.now().toString(36)}${(counter++).toString(36)}`;

  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") node.className = v;
      else if (k === "html") node.innerHTML = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (v !== false && v !== null && v !== undefined) node.setAttribute(k, v === true ? "" : v);
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  }
  const icon = (path, size = 18) => `<svg viewBox="0 0 24 24" width="${size}" height="${size}" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
  const ICONS = {
    plus: icon('<path d="M12 5v14M5 12h14"/>'),
    minus: icon('<path d="M5 12h14"/>'),
    home: icon('<path d="m3 11 9-8 9 8"/><path d="M5 10v10h14V10"/>'),
    undo: icon('<path d="M9 14 4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 0 10h-3"/>'),
    redo: icon('<path d="m15 14 5-5-5-5"/><path d="M20 9H9a5 5 0 0 0 0 10h3"/>'),
    wrench: icon('<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18v3h3l6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z"/>'),
    hideList: icon('<path d="m11 17-5-5 5-5M18 17l-5-5 5-5"/>'),
    showList: icon('<path d="m13 17 5-5-5-5M6 17l5-5-5-5"/>'),
    keyboard: icon('<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/>'),
    close: icon('<path d="M18 6 6 18M6 6l12 12"/>', 16),
    warn: icon('<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>', 15),
    back: icon('<path d="M19 12H5M12 19l-7-7 7-7"/>', 18),
    fwd: icon('<path d="M5 12h14M12 5l7 7-7 7"/>', 18),
    del: icon('<path d="M21 4H8l-7 8 7 8h13a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2z"/><path d="m18 9-6 6M12 9l6 6"/>', 20),
    enter: icon('<path d="M9 10 4 15l5 5"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/>', 20),
    table: icon('<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M12 3v18"/>', 16),
    expr: icon('<path d="M4 7h4l4 10h4M14 7l-4 10"/>', 16),
  };
  const nameHtml = (name) => {
    const [base, sub] = String(name).split("_");
    return `<i>${base}</i>${sub ? `<sub>${sub}</sub>` : ""}`;
  };
  const nameLatex = (name) => { const [base, sub] = String(name).split("_"); return sub ? `${base}_{${sub}}` : base; };

  // ------------------------------------------------------------------ the keypad (MakonBook's own layout)

  const K = (label, act, extra = {}) => ({ label, act, ...extra });
  const T = (text, label) => K(label || text, ["type", text]);
  const I = (latex, label) => K(label, ["insert", latex]);
  const MAIN = [
    [T("x", "<i>x</i>"), T("y", "<i>y</i>"), I("^2", "<i>a</i>²"), I("^{#0}", "<i>a</i><sup><i>b</i></sup>"), null,
      T("7"), T("8"), T("9"), I("\\frac{#@}{#0}", "÷"), null, K("functions", ["panel", "funcs"], { cls: "wide fn" })],
    [T("(", "("), T(")", ")"), T("<", "&lt;"), T(">", "&gt;"), null,
      T("4"), T("5"), T("6"), I("\\cdot", "×"), null, K(ICONS.back, ["cmd", "moveToPreviousChar"], { cls: "dark" }), K(ICONS.fwd, ["cmd", "moveToNextChar"], { cls: "dark" })],
    [I("\\left|#0\\right|", "|<i>a</i>|"), T(",", ","), I("\\le", "≤"), I("\\ge", "≥"), null,
      T("1"), T("2"), T("3"), T("-", "−"), null, K(ICONS.del, ["cmd", "deleteBackward"], { cls: "wide dark" })],
    [K("ABC", ["panel", "abc"], { cls: "fn" }), I("_{#0}", "<i>a</i><sub><i>n</i></sub>"), I("\\sqrt{#0}", "√"), I("\\pi", "π"), null,
      T("0"), T(".", "."), T("=", "="), T("+", "+"), null, K(ICONS.enter, ["enter"], { cls: "wide enter" })],
  ];
  const FUNCS = [
    ["Trig", [I("\\sin\\left(#0\\right)", "sin"), I("\\cos\\left(#0\\right)", "cos"), I("\\tan\\left(#0\\right)", "tan"),
      I("\\csc\\left(#0\\right)", "csc"), I("\\sec\\left(#0\\right)", "sec"), I("\\cot\\left(#0\\right)", "cot"),
      I("\\sin^{-1}\\left(#0\\right)", "sin<sup>−1</sup>"), I("\\cos^{-1}\\left(#0\\right)", "cos<sup>−1</sup>"), I("\\tan^{-1}\\left(#0\\right)", "tan<sup>−1</sup>")]],
    ["Statistics", [I("\\operatorname{mean}\\left(#0\\right)", "mean"), I("\\operatorname{median}\\left(#0\\right)", "median"),
      I("\\min\\left(#0\\right)", "min"), I("\\max\\left(#0\\right)", "max"), I("\\operatorname{stdev}\\left(#0\\right)", "stdev"),
      I("\\operatorname{count}\\left(#0\\right)", "count"), I("\\operatorname{total}\\left(#0\\right)", "total"), I("\\sim", "~")]],
    ["Numbers", [I("\\ln\\left(#0\\right)", "ln"), I("\\log\\left(#0\\right)", "log"), I("\\log_{#0}\\left(#?\\right)", "log<sub>a</sub>"),
      I("e^{#0}", "<i>e</i><sup><i>x</i></sup>"), I("\\sqrt[#0]{#?}", "<sup>n</sup>√"), I("!", "<i>n</i>!"),
      I("\\operatorname{floor}\\left(#0\\right)", "floor"), I("\\operatorname{ceil}\\left(#0\\right)", "ceil"),
      I("\\operatorname{round}\\left(#0\\right)", "round"), I("\\operatorname{mod}\\left(#0,#?\\right)", "mod"),
      I("\\operatorname{nCr}\\left(#0,#?\\right)", "nCr"), I("\\operatorname{nPr}\\left(#0,#?\\right)", "nPr"), I("^{\\circ}", "°"), I("\\theta", "θ")]],
  ];
  const ABC = ["qwertyuiop", "asdfghjkl", "zxcvbnm"];

  // ------------------------------------------------------------------ MathLive set-up (once)

  function mathLiveReady() {
    const MF = root.MathfieldElement;
    if (!MF) return false;
    if (!mathLiveReady.done) {
      try {
        MF.fontsDirectory = new URL("vendor/mathlive/fonts/", document.baseURI).href;
        MF.soundsDirectory = null;
        MF.keypressSound = null;
        MF.plonkSound = null;
      } catch (error) { /* older versions: defaults are fine */ }
      mathLiveReady.done = true;
    }
    return true;
  }

  // ------------------------------------------------------------------ the calculator

  class Calc {
    constructor(host, options = {}) {
      this.host = host;
      this.listeners = [];
      this.items = [];
      this.settings = { degrees: false, grid: true, axisNumbers: true };
      this.ui = { keypad: false, listHidden: false, panel: "main" };
      this.rows = new Map();
      this.results = new Map();
      this.selected = null;
      this.focusedId = null;
      this.history = [];
      this.future = [];
      this.restoring = false;
      this.colorIndex = 0;
      this.hasMathLive = mathLiveReady();
      this.build();
      this.syncSettings();
      this.addExpression();
      this.snapshot(true);
      this.recompute();
      if (options.state) this.setState(options.state);
    }

    // ---------------------------------------------------------------- frame

    build() {
      this.root = h("div", { class: "mbc" });
      this.rowsBox = h("div", { class: "mbc-rows" });
      this.undoBtn = h("button", { class: "mbc-ib", title: "Undo", "aria-label": "Undo", html: ICONS.undo, onclick: () => this.undo() });
      this.redoBtn = h("button", { class: "mbc-ib", title: "Redo", "aria-label": "Redo", html: ICONS.redo, onclick: () => this.redo() });
      this.addMenu = h("div", { class: "mbc-menu", hidden: true },
        h("button", { html: `${ICONS.expr}<span>Expression</span>`, onclick: () => { this.closeMenus(); this.focusRow(this.addExpression()); } }),
        h("button", { html: `${ICONS.table}<span>Table</span>`, onclick: () => { this.closeMenus(); this.addTable(); } }));
      const top = h("div", { class: "mbc-top" },
        h("button", { class: "mbc-ib", title: "Add", "aria-label": "Add an expression or a table", html: ICONS.plus, onclick: (e) => { e.stopPropagation(); this.toggle(this.addMenu); } }),
        this.addMenu, this.undoBtn, this.redoBtn, h("span", { class: "mbc-grow" }),
        h("button", { class: "mbc-ib", title: "Hide the list", "aria-label": "Hide the expression list", html: ICONS.hideList, onclick: () => this.setListHidden(true) }));
      this.kbdBtn = h("button", { class: "mbc-kbd-toggle", title: "Keypad", "aria-label": "Show or hide the keypad", html: `${ICONS.keyboard}<span>▴</span>`, onclick: () => this.setKeypad(!this.ui.keypad) });
      this.list = h("div", { class: "mbc-list" }, top, this.rowsBox, h("div", { class: "mbc-list-foot" }, this.kbdBtn));

      // graph and its buttons
      this.graphHost = h("div", { class: "mbc-graph-host" });
      this.settingsPop = this.buildSettings();
      this.showListBtn = h("button", { class: "mbc-gb mbc-showlist", hidden: true, title: "Show the list", "aria-label": "Show the expression list", html: ICONS.showList, onclick: () => this.setListHidden(false) });
      const zoom = h("div", { class: "mbc-zoom" },
        h("button", { class: "mbc-gb", title: "Graph settings", "aria-label": "Graph settings", html: ICONS.wrench, onclick: (e) => { e.stopPropagation(); this.toggle(this.settingsPop); } }),
        h("div", { class: "mbc-zoom-pair" },
          h("button", { class: "mbc-gb", title: "Zoom in", "aria-label": "Zoom in", html: ICONS.plus, onclick: () => this.graph.zoomBy(1.6) }),
          h("button", { class: "mbc-gb", title: "Zoom out", "aria-label": "Zoom out", html: ICONS.minus, onclick: () => this.graph.zoomBy(1 / 1.6) })),
        h("button", { class: "mbc-gb", title: "Default view", "aria-label": "Default view", html: ICONS.home, onclick: () => this.graph.home() }));
      this.graphBox = h("div", { class: "mbc-graph" }, this.graphHost, this.showListBtn, zoom, this.settingsPop);
      this.keypad = h("div", { class: "mbc-keypad", hidden: true });
      this.root.append(this.list, this.graphBox, this.keypad);
      this.host.appendChild(this.root);

      this.graph = new root.MakonGraph(this.graphHost, { onViewChange: () => this.emit() });
      this.buildKeypad();
      this.observer = new ResizeObserver(() => this.resize());
      this.observer.observe(this.host);
      this.onDocDown = (e) => {
        if (!this.addMenu.contains(e.target)) this.addMenu.hidden = true;
        if (!this.settingsPop.contains(e.target)) this.settingsPop.hidden = true;
      };
      document.addEventListener("pointerdown", this.onDocDown);
      this.onDocKey = (e) => this.holdKey(e);
      document.addEventListener("keydown", this.onDocKey, true);
    }

    buildSettings() {
      const radio = (value, text) => h("label", { class: "mbc-check" },
        h("input", { type: "radio", name: `mbc-angle-${newId()}`, value, onchange: () => { this.settings.degrees = value === "deg"; this.changed(); } }), text);
      const check = (key, text) => h("label", { class: "mbc-check" },
        h("input", { type: "checkbox", "data-key": key, onchange: (e) => { this.settings[key] = e.target.checked; this.changed(); } }), text);
      const pop = h("div", { class: "mbc-settings", hidden: true },
        h("p", { class: "mbc-set-title" }, "Angles"), h("div", { class: "mbc-set-row" }, radio("rad", "Radians"), radio("deg", "Degrees")),
        h("p", { class: "mbc-set-title" }, "Graph paper"), check("grid", "Grid"), check("axisNumbers", "Axis numbers"),
        h("div", { class: "mbc-set-actions" },
          h("button", { class: "mbc-btn", onclick: () => { this.graph.home(); } }, "Default view"),
          h("button", { class: "mbc-btn danger", onclick: () => { if (window.confirm("Delete everything in the calculator?")) this.clearAll(); } }, "Delete all")));
      pop.addEventListener("pointerdown", (e) => e.stopPropagation());
      return pop;
    }

    syncSettings() {
      this.settingsPop.querySelectorAll("input[type=radio]").forEach((r) => { r.checked = (r.value === "deg") === this.settings.degrees; });
      this.settingsPop.querySelectorAll("input[type=checkbox]").forEach((c) => { c.checked = Boolean(this.settings[c.dataset.key]); });
      this.graph.setSettings({ grid: this.settings.grid, axisNumbers: this.settings.axisNumbers });
    }

    toggle(pop) { const open = pop.hidden; this.closeMenus(); pop.hidden = !open; }
    closeMenus() { this.addMenu.hidden = true; this.settingsPop.hidden = true; }

    setListHidden(hidden) {
      this.ui.listHidden = hidden;
      this.root.classList.toggle("list-hidden", hidden);
      this.showListBtn.hidden = !hidden;
      this.resize();
      this.emit();
    }

    setKeypad(open) {
      this.ui.keypad = open;
      this.keypad.hidden = !open;
      this.kbdBtn.classList.toggle("on", open);
      this.resize();
    }

    resize() {
      const width = this.host.getBoundingClientRect().width;
      this.root.classList.toggle("narrow", width < 640);
      if (this.graph) this.graph.resize();
    }

    // ---------------------------------------------------------------- keypad

    buildKeypad() {
      const make = (key) => {
        if (!key) return h("span", { class: "mbc-kgap" });
        const b = h("button", { class: `mbc-key ${key.cls || ""}`, html: key.label, tabindex: "-1" });
        b.addEventListener("pointerdown", (e) => { e.preventDefault(); this.press(key.act); });
        return b;
      };
      const main = h("div", { class: "mbc-kp-main" });
      MAIN.forEach((row) => main.append(h("div", { class: "mbc-krow" }, ...row.map(make))));
      const funcs = h("div", { class: "mbc-kp-funcs", hidden: true });
      FUNCS.forEach(([title, keys]) => funcs.append(h("div", { class: "mbc-kgroup" }, h("p", {}, title), h("div", { class: "mbc-kwrap" }, ...keys.map(make)))));
      funcs.append(h("div", { class: "mbc-krow end" }, make(K("123", ["panel", "main"], { cls: "fn" })), make(K(ICONS.back, ["cmd", "moveToPreviousChar"], { cls: "dark" })),
        make(K(ICONS.fwd, ["cmd", "moveToNextChar"], { cls: "dark" })), make(K(ICONS.del, ["cmd", "deleteBackward"], { cls: "dark" })), make(K(ICONS.enter, ["enter"], { cls: "enter" }))));
      const abc = h("div", { class: "mbc-kp-abc", hidden: true });
      ABC.forEach((letters) => abc.append(h("div", { class: "mbc-krow center" }, ...[...letters].map((c) => make(T(c, `<i>${c}</i>`))))));
      abc.append(h("div", { class: "mbc-krow center" }, make(K("123", ["panel", "main"], { cls: "fn" })), make(I("\\theta", "θ")),
        make(T(",", ",")), make(K(ICONS.del, ["cmd", "deleteBackward"], { cls: "dark" })), make(K(ICONS.enter, ["enter"], { cls: "enter" }))));
      this.panels = { main, funcs, abc };
      this.keypad.append(main, funcs, abc);
    }

    showPanel(name) {
      Object.entries(this.panels).forEach(([key, el]) => { el.hidden = key !== name; });
    }

    press(act) {
      const [kind, arg] = act;
      if (kind === "panel") { this.showPanel(arg); return; }
      let row = this.rows.get(this.focusedId);
      if (!row || !row.field) {
        const last = [...this.items].reverse().find((i) => i.type === "expr");
        row = this.rows.get(last ? last.id : this.addExpression());
        this.focusRow(row.item.id);
      }
      const field = row.field;
      if (kind === "enter") { this.focusRow(this.addExpression(row.item.id)); return; }
      if (this.hasMathLive && field.executeCommand) {
        if (kind === "type") field.executeCommand(["typedText", arg, { focus: true, feedback: false }]);
        else if (kind === "insert") field.executeCommand(["insert", arg, { focus: true, format: "latex", selectionMode: "placeholder" }]);
        else if (kind === "cmd") field.executeCommand(arg);
        field.focus();
      } else {
        // plain input fallback
        const input = field;
        const text = kind === "type" ? arg : kind === "insert" ? arg.replace(/#[0@?]/g, "") : "";
        if (kind === "cmd" && arg === "deleteBackward") input.value = input.value.slice(0, -1);
        else input.value += text;
        input.dispatchEvent(new Event("input"));
        input.focus();
      }
    }

    // ---------------------------------------------------------------- items

    nextColor() { const c = COLORS[this.colorIndex % COLORS.length]; this.colorIndex += 1; return c; }

    addExpression(afterId, latex = "") {
      const item = { id: newId(), type: "expr", latex, color: this.nextColor(), hidden: false };
      this.insertItem(item, afterId);
      return item.id;
    }

    addTable(afterId) {
      const used = new Set(this.items.filter((i) => i.type === "table").flatMap((i) => i.columns.map((c) => c.name)));
      let k = 1;
      while (used.has(`x_${k}`) || used.has(`y_${k}`)) k += 1;
      const item = { id: newId(), type: "table", color: this.nextColor(), hidden: false,
        columns: [{ name: `x_${k}`, values: ["", "", ""] }, { name: `y_${k}`, values: ["", "", ""] }] };
      // an empty last expression line is replaced by the table
      const last = this.items[this.items.length - 1];
      if (!afterId && last && last.type === "expr" && !last.latex.trim()) this.removeItem(last.id, true);
      this.insertItem(item, afterId);
      const first = this.rows.get(item.id).inputs[0][0];
      setTimeout(() => first.focus(), 0);
      return item.id;
    }

    insertItem(item, afterId) {
      const index = afterId ? this.items.findIndex((i) => i.id === afterId) + 1 : this.items.length;
      this.items.splice(index, 0, item);
      const row = this.makeRow(item);
      const before = this.items[index + 1] ? this.rows.get(this.items[index + 1].id) : null;
      this.rowsBox.insertBefore(row.el, before ? before.el : null);
      this.renumber();
      this.changed();
    }

    removeItem(id, quiet) {
      const index = this.items.findIndex((i) => i.id === id);
      if (index < 0) return;
      this.items.splice(index, 1);
      const row = this.rows.get(id);
      if (row) { row.el.remove(); this.rows.delete(id); }
      if (this.selected === id) this.selected = null;
      if (!this.items.length) this.addExpression();
      this.renumber();
      if (!quiet) this.changed();
      return index;
    }

    clearAll() {
      [...this.items].forEach((i) => this.removeItem(i.id, true));
      this.colorIndex = 0;
      if (!this.items.length) this.addExpression();
      this.changed();
    }

    renumber() {
      this.items.forEach((item, i) => { const row = this.rows.get(item.id); if (row) row.num.textContent = i + 1; });
    }

    focusRow(id, atEnd = true) {
      const row = this.rows.get(id);
      if (!row) return;
      const go = () => {
        if (row.field) {
          row.field.focus();
          if (atEnd && this.hasMathLive && row.field.executeCommand) row.field.executeCommand("moveToMathfieldEnd");
        } else if (row.inputs) row.inputs[0][0].focus();
      };
      // MathLive moves the real focus ~60 ms after focus() (longer on a busy laptop). Keys typed in
      // between would land in the old line or be lost (it may just have been deleted), so they are
      // kept (holdKey) and typed into this line as soon as it has the focus (flushPending).
      if (this.hasMathLive && row.field && row.field.executeCommand && !this.fieldHasFocus(row.field)) {
        const keys = this.pending ? this.pending.keys : [];
        this.pending = { to: id, keys };
        clearTimeout(this.pendingTimer);
        this.pendingTimer = setTimeout(() => this.flushPending(id, true), 1000);
      }
      go(); // at once, so the next key already lands in this line
      setTimeout(go, 0);
    }

    fieldHasFocus(field) {
      return document.activeElement === field && Boolean(field.hasFocus && field.hasFocus());
    }

    holdKey(e) {
      const pending = this.pending;
      if (!pending || e.ctrlKey || e.altKey || e.metaKey) return;
      const row = this.rows.get(pending.to);
      if (!row || !row.field) { this.pending = null; return; }
      if (this.fieldHasFocus(row.field)) { this.flushPending(pending.to); return; }
      if (e.key.length !== 1 && !KEPT_KEYS.has(e.key)) return;
      e.preventDefault(); e.stopPropagation();
      const last = pending.keys[pending.keys.length - 1];
      if (e.key === "Backspace" && last && last.length === 1) pending.keys.pop(); else pending.keys.push(e.key);
    }

    flushPending(id, late) {
      const pending = this.pending;
      if (!pending || pending.to !== id) return;
      this.pending = null;
      clearTimeout(this.pendingTimer);
      const row = this.rows.get(id);
      if (!row || !row.field || !pending.keys.length) return;
      if (late) row.field.focus();
      const field = row.field;
      const keys = pending.keys;
      for (let k = 0; k < keys.length; k += 1) {
        const key = keys[k];
        const rest = keys.slice(k + 1);
        if (key === "Enter") {
          this.focusRow(this.addExpression(id));
          if (this.pending) this.pending.keys.push(...rest);
          return;
        }
        if (key === "Backspace" && !(row.item.latex || "").trim() && this.items.length > 1) {
          // an empty line goes away, as when typed slowly
          const prev = this.neighbour(id, -1) || this.neighbour(id, 1);
          this.removeItem(id);
          if (prev && this.rows.get(prev) && this.rows.get(prev).field) {
            this.focusRow(prev);
            if (this.pending) this.pending.keys.push(...rest);
          }
          return;
        }
        if (KEPT_KEYS.has(key)) { field.executeCommand(KEPT_KEYS.get(key)); continue; }
        if (key === "/") { field.executeCommand(["insert", "\\frac{#@}{#?}", { format: "latex", selectionMode: "placeholder" }]); continue; }
        if (key === "~") { field.executeCommand(["insert", "\\sim", { format: "latex" }]); continue; }
        // letters and digits typed together, so shortcuts such as "sqrt" or "pi" still work
        let text = key;
        while (k + 1 < keys.length && keys[k + 1].length === 1 && keys[k + 1] !== "/" && keys[k + 1] !== "~") { k += 1; text += keys[k]; }
        this.typeText(field, text);
      }
    }

    // typed text with the shortcuts (sqrt, pi, sin, <=, * …) as when typed key by key
    typeText(field, text) {
      const names = Object.keys(SHORTCUTS).sort((a, b) => b.length - a.length);
      let plain = "";
      for (let i = 0; i < text.length;) {
        const name = names.find((n) => text.startsWith(n, i) && !(/^[a-z]/.test(n) && /[a-z]/i.test(text[i - 1] || "")));
        if (!name) { plain += text[i]; i += 1; continue; }
        if (plain) { field.executeCommand(["typedText", plain, { focus: false, feedback: false }]); plain = ""; }
        field.executeCommand(["insert", SHORTCUTS[name], { format: "latex", selectionMode: "placeholder" }]);
        i += name.length;
      }
      if (plain) field.executeCommand(["typedText", plain, { focus: false, feedback: false }]);
    }

    neighbour(id, step) {
      const i = this.items.findIndex((item) => item.id === id);
      return this.items[i + step] ? this.items[i + step].id : null;
    }

    select(id) {
      this.focusedId = id;
      if (this.selected !== id) {
        this.selected = id;
        this.rows.forEach((row, key) => row.el.classList.toggle("selected", key === id));
        this.updateScene();
      }
    }

    makeRow(item) {
      const num = h("span", { class: "mbc-num" });
      const dot = h("button", { class: "mbc-dot", title: "Show or hide on the graph", "aria-label": "Show or hide on the graph", tabindex: "-1" });
      dot.style.setProperty("--c", item.color);
      dot.addEventListener("click", () => { item.hidden = !item.hidden; this.changed(); });
      const del = h("button", { class: "mbc-del", title: "Delete", "aria-label": "Delete this line", html: ICONS.close, tabindex: "-1" });
      del.addEventListener("click", () => {
        const prev = this.neighbour(item.id, -1);
        this.removeItem(item.id);
        if (prev) this.focusRow(prev);
      });
      const out = h("div", { class: "mbc-out" });
      const row = { item, num, dot, del, out };
      const body = h("div", { class: "mbc-body" });
      if (item.type === "table") this.makeTable(row, body); else this.makeField(row, body);
      body.append(out);
      row.el = h("div", { class: `mbc-row ${item.type === "table" ? "is-table" : ""}`, "data-id": item.id },
        h("div", { class: "mbc-gutter" }, num, dot), body, del);
      row.el.addEventListener("focusin", () => this.select(item.id));
      this.rows.set(item.id, row);
      return row;
    }

    makeField(row, body) {
      const item = row.item;
      let field;
      if (this.hasMathLive) {
        field = new root.MathfieldElement();
        field.className = "mbc-field";
        try {
          field.mathVirtualKeyboardPolicy = "manual";
          field.smartFence = true;
          field.smartSuperscript = true;
          field.letterShapeStyle = "tex";
          field.defaultMode = "math";
          field.inlineShortcuts = SHORTCUTS;
          field.menuItems = [];
          field.popoverPolicy = "off";
        } catch (error) { /* an option this version doesn't know */ }
        field.addEventListener("input", () => { item.latex = field.getValue("latex"); this.changed(true); });
        field.addEventListener("focusin", () => setTimeout(() => this.flushPending(item.id), 0));
        field.addEventListener("move-out", (e) => {
          const dir = e.detail && e.detail.direction;
          const next = this.neighbour(item.id, dir === "upward" || dir === "backward" ? -1 : 1);
          if (next && (dir === "upward" || dir === "downward")) { e.preventDefault(); this.focusRow(next); }
        });
        setTimeout(() => { field.value = item.latex || ""; }, 0);
      } else {
        field = h("input", { class: "mbc-field plain", spellcheck: "false", autocomplete: "off", value: item.latex || "" });
        field.addEventListener("input", () => { item.latex = field.value; this.changed(true); });
      }
      field.addEventListener("keydown", (e) => {
        const plainKey = !e.ctrlKey && !e.altKey && !e.metaKey;
        if (this.hasMathLive && field.executeCommand && plainKey && (e.key === "/" || e.key === "~")) {
          // "/" starts a fraction with what was typed before it, as in a graphing calculator;
          // "~" (regression) goes in as \sim like on the keypad, not as MathLive's text "\~"
          e.preventDefault(); e.stopPropagation();
          if (e.key === "/") field.executeCommand(["insert", "\\frac{#@}{#?}", { format: "latex", selectionMode: "placeholder" }]);
          else field.executeCommand(["insert", "\\sim", { format: "latex" }]);
        } else if (e.key === "Enter") {
          e.preventDefault(); e.stopPropagation();
          this.focusRow(this.addExpression(item.id));
        } else if (e.key === "Backspace" && !(item.latex || "").trim() && this.items.length > 1) {
          e.preventDefault(); e.stopPropagation();
          const prev = this.neighbour(item.id, -1) || this.neighbour(item.id, 1);
          this.removeItem(item.id);
          if (prev) this.focusRow(prev);
        } else if (!this.hasMathLive && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
          const next = this.neighbour(item.id, e.key === "ArrowUp" ? -1 : 1);
          if (next) { e.preventDefault(); this.focusRow(next); }
        }
      }, true);
      row.field = field;
      body.append(h("div", { class: "mbc-input" }, field));
    }

    makeTable(row, body) {
      const item = row.item;
      const head = h("tr", {}, ...item.columns.map((c) => h("th", { html: nameHtml(c.name) })));
      const tbody = h("tbody");
      row.inputs = [];
      const addRow = (r) => {
        const cells = item.columns.map((col, c) => {
          const input = h("input", { class: "mbc-cell", inputmode: "decimal", spellcheck: "false", autocomplete: "off", value: col.values[r] || "", "aria-label": `${col.name.replace("_", "")} row ${r + 1}` });
          input.addEventListener("input", () => {
            col.values[r] = input.value.trim();
            if (r === row.inputs.length - 1 && input.value.trim()) {
              item.columns.forEach((cc) => { while (cc.values.length <= r + 1) cc.values.push(""); });
              addRow(r + 1);
            }
            this.changed(true);
          });
          input.addEventListener("keydown", (e) => {
            const move = { Enter: [1, 0], ArrowDown: [1, 0], ArrowUp: [-1, 0] }[e.key];
            if (!move) return;
            const target = row.inputs[r + move[0]] && row.inputs[r + move[0]][c];
            if (target) { e.preventDefault(); target.focus(); target.select(); }
          });
          return h("td", {}, input);
        });
        row.inputs.push(cells.map((td) => td.firstChild));
        tbody.append(h("tr", {}, ...cells));
      };
      const rows = Math.max(...item.columns.map((c) => c.values.length), 1);
      for (let r = 0; r < rows; r += 1) addRow(r);
      if (item.columns.some((c) => (c.values[rows - 1] || "").trim())) {
        item.columns.forEach((cc) => cc.values.push(""));
        addRow(rows);
      }
      body.append(h("table", { class: "mbc-table" }, h("thead", {}, head), tbody));
    }

    // ---------------------------------------------------------------- results

    changed(typing) {
      this.recompute();
      if (!this.restoring) this.snapshot(false, typing);
      this.emit();
    }

    recompute() {
      try {
        this.results = M.analyze(this.items, this.settings);
      } catch (error) {
        this.results = new Map();
      }
      // one line that can't be shown must never stop Enter, typing or the other lines
      for (const item of this.items) { try { this.renderOutput(item); } catch (error) { /* the line just shows nothing */ } }
      this.updateScene();
    }

    renderOutput(item) {
      const row = this.rows.get(item.id);
      if (!row) return;
      const r = this.results.get(item.id) || { kind: "empty" };
      const out = row.out;
      out.innerHTML = "";
      out.className = "mbc-out";
      const graphable = r.kind === "graph" || r.kind === "points" || (r.kind === "regression" && r.graph) || item.type === "table";
      row.dot.hidden = !graphable;
      row.dot.classList.toggle("off", Boolean(item.hidden));
      row.el.classList.toggle("has-error", r.kind === "error" && !r.incomplete);
      if (r.kind === "value") {
        const text = r.text ? r.value : M.format(r.value);
        const frac = !r.text && typeof r.value === "number" ? M.toFraction(r.value) : null;
        const shown = frac && item.fraction ? `${frac[0] < 0 ? "−" : ""}${Math.abs(frac[0])}/${frac[1]}` : text;
        out.classList.add("value");
        out.append(h("span", { class: "mbc-eq" }, `= ${shown}`));
        if (frac) {
          out.append(h("button", { class: "mbc-frac", title: item.fraction ? "Show as a decimal" : "Show as a fraction", tabindex: "-1",
            html: item.fraction ? "0.5" : "½", onclick: () => { item.fraction = !item.fraction; this.renderOutput(item); this.emit(); } }));
        }
      } else if (r.kind === "slider") this.renderSlider(item, r, out);
      else if (r.kind === "regression") {
        out.classList.add("regression");
        out.append(h("p", { class: "mbc-reg-title" }, "Parameters"),
          h("div", { class: "mbc-reg-params" }, ...r.params.map((p) => h("span", { html: `${nameHtml(p.name)} = ${M.format(p.value, REG_DIGITS)}` }))),
          h("p", { class: "mbc-reg-stat", html: `<i>R</i><sup>2</sup> = ${M.format(r.r2, REG_DIGITS)}` }));
      } else if (r.kind === "error" && !r.incomplete) {
        out.classList.add("error");
        out.append(h("span", { class: "mbc-err", html: `${ICONS.warn}<span></span>` }));
        out.querySelector(".mbc-err span").textContent = r.error;
        const missing = [].concat(r.missing || []).filter((n) => /^[a-zA-Zα-ω](_[a-zA-Z0-9]+)?$/.test(n) && n !== "x" && n !== "y");
        if (missing.length) {
          out.append(h("div", { class: "mbc-add-sliders" }, h("span", {}, "add slider:"),
            ...missing.map((name) => h("button", { class: "mbc-chip", html: nameHtml(name), tabindex: "-1", onclick: () => {
              let after = item.id;
              missing.forEach((n) => { after = this.addExpression(after, `${nameLatex(n)}=1`); });
            } }))));
        }
      }
    }

    renderSlider(item, r, out) {
      const s = item.slider || (item.slider = { min: -10, max: 10, step: 0.1 });
      const value = Number(r.value);
      if (value < s.min) s.min = Math.floor(value);
      if (value > s.max) s.max = Math.ceil(value);
      out.classList.add("slider");
      const range = h("input", { type: "range", class: "mbc-range", min: s.min, max: s.max, step: s.step || "any", value, "aria-label": `${r.name} slider` });
      range.style.setProperty("--c", item.color);
      const limit = (key) => {
        const input = h("input", { class: "mbc-limit", value: M.format(s[key]).replace("−", "-"), "aria-label": key === "min" ? "Slider minimum" : "Slider maximum" });
        input.addEventListener("change", () => {
          const v = Number(input.value.replace("−", "-"));
          if (Number.isFinite(v)) { s[key] = v; if (s.min < s.max) { range.min = s.min; range.max = s.max; } this.emit(); }
        });
        return input;
      };
      range.addEventListener("input", () => {
        const decimals = Math.max(0, -Math.floor(Math.log10(s.step || 0.1)));
        const v = Number(Number(range.value).toFixed(Math.min(decimals, 6)));
        item.latex = `${nameLatex(r.name)}=${v}`;
        const row = this.rows.get(item.id);
        if (row && row.field) { if (this.hasMathLive) row.field.setValue(item.latex, { silenceNotifications: true }); else row.field.value = item.latex; }
        this.changed(true);
      });
      out.append(limit("min"), range, limit("max"));
    }

    updateScene() {
      const curves = []; const points = [];
      for (const item of this.items) {
        const r = this.results.get(item.id);
        if (!r) continue;
        if (r.kind === "graph") curves.push({ id: item.id, color: item.color, hidden: item.hidden, graph: r.graph });
        if (r.kind === "regression" && r.graph) curves.push({ id: item.id, color: item.color, hidden: item.hidden, graph: r.graph });
        if (r.kind === "points") points.push({ id: item.id, color: item.color, hidden: item.hidden, pts: r.points });
        if (item.type === "table") {
          const [xs, ys] = item.columns;
          const pts = [];
          for (let i = 0; i < Math.min(xs.values.length, ys.values.length); i += 1) {
            const x = Number(String(xs.values[i]).replace("−", "-")); const y = Number(String(ys.values[i]).replace("−", "-"));
            if (xs.values[i] !== "" && ys.values[i] !== "" && Number.isFinite(x) && Number.isFinite(y)) pts.push([x, y]);
          }
          points.push({ id: item.id, color: item.color, hidden: item.hidden, pts });
        }
      }
      this.graph.setScene({ curves, points, selected: this.selected });
    }

    // ---------------------------------------------------------------- undo / redo and state

    serial() {
      return JSON.stringify({ items: this.items.map(({ id, type, latex, color, hidden, slider, columns, fraction }) => ({ id, type, latex, color, hidden, slider, columns, fraction })), settings: this.settings });
    }

    snapshot(initial, typing) {
      const now = this.serial();
      const last = this.history[this.history.length - 1];
      if (last === now) return;
      // typing in one line counts as one step until a pause
      if (typing && this.lastTyping && Date.now() - this.lastTyping < 800 && this.history.length > 1) this.history[this.history.length - 1] = now;
      else this.history.push(now);
      this.lastTyping = typing ? Date.now() : 0;
      if (this.history.length > 100) this.history.shift();
      if (!initial) this.future = [];
      this.syncUndo();
    }

    syncUndo() {
      this.undoBtn.disabled = this.history.length < 2;
      this.redoBtn.disabled = !this.future.length;
    }

    undo() {
      if (this.history.length < 2) return;
      this.future.push(this.history.pop());
      this.restore(this.history[this.history.length - 1]);
    }

    redo() {
      if (!this.future.length) return;
      const next = this.future.pop();
      this.history.push(next);
      this.restore(next);
    }

    restore(serial) {
      const data = JSON.parse(serial);
      this.restoring = true;
      this.loadItems(data.items, data.settings);
      this.restoring = false;
      this.syncUndo();
      this.emit();
    }

    loadItems(items, settings) {
      this.rows.forEach((row) => row.el.remove());
      this.rows.clear();
      this.items = [];
      if (settings) Object.assign(this.settings, settings);
      this.syncSettings();
      for (const raw of items || []) {
        if (!raw || (raw.type !== "expr" && raw.type !== "table")) continue;
        const item = raw.type === "table"
          ? { id: raw.id || newId(), type: "table", color: raw.color || this.nextColor(), hidden: Boolean(raw.hidden), columns: (raw.columns || []).slice(0, 2).map((c) => ({ name: String(c.name), values: (c.values || []).map(String) })) }
          : { id: raw.id || newId(), type: "expr", latex: String(raw.latex || ""), color: raw.color || this.nextColor(), hidden: Boolean(raw.hidden), slider: raw.slider || undefined, fraction: Boolean(raw.fraction) };
        if (item.type === "table" && item.columns.length !== 2) continue;
        this.items.push(item);
        this.rowsBox.append(this.makeRow(item).el);
      }
      if (!this.items.length) {
        const item = { id: newId(), type: "expr", latex: "", color: this.nextColor(), hidden: false };
        this.items.push(item);
        this.rowsBox.append(this.makeRow(item).el);
      }
      this.colorIndex = this.items.length;
      this.renumber();
      this.recompute();
    }

    getState() {
      return { version: 1, ...JSON.parse(this.serial()), view: this.graph.getView(), ui: { keypad: this.ui.keypad, listHidden: this.ui.listHidden } };
    }

    setState(state) {
      if (!state || state.version !== 1) return;
      this.restoring = true;
      this.loadItems(state.items, state.settings);
      this.restoring = false;
      if (state.view) this.graph.setView(state.view);
      if (state.ui) { this.setKeypad(Boolean(state.ui.keypad)); this.setListHidden(Boolean(state.ui.listHidden)); }
      this.history = [this.serial()];
      this.future = [];
      this.syncUndo();
    }

    observeEvent(name, fn) { if (name === "change") this.listeners.push(fn); }
    emit() { this.listeners.forEach((fn) => { try { fn(); } catch (error) { /* a listener's problem */ } }); }

    destroy() {
      this.observer.disconnect();
      document.removeEventListener("pointerdown", this.onDocDown);
      document.removeEventListener("keydown", this.onDocKey, true);
      clearTimeout(this.pendingTimer);
      this.graph.destroy();
      this.root.remove();
      this.listeners = [];
    }
  }

  root.MakonCalc = { create: (host, options) => new Calc(host, options) };
})(typeof self !== "undefined" ? self : this);
