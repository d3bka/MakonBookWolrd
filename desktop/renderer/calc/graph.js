/* MakonBook Calculator — the graph paper.
 * Draws grid, axes and every graph line on a canvas; pans with the mouse, zooms with the wheel;
 * shows points of interest (zeros, turning points, y-intercept, intersections) of the selected
 * curve and traces a curve when it is dragged. */
(function (root) {
  "use strict";
  const MathCore = root.MakonCalcMath;

  const LABEL_FONT = '12px "Segoe UI", system-ui, sans-serif';
  const DASH = [7, 6];

  function niceStep(rough) {
    const p = Math.pow(10, Math.floor(Math.log10(rough)));
    const m = rough / p;
    const nice = m < 1.5 ? 1 : m < 3.5 ? 2 : m < 7.5 ? 5 : 10;
    return { step: nice * p, minor: nice === 2 ? 4 : 5 };
  }
  function label(v, step) {
    const digits = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
    const text = Math.abs(v) < step / 1e6 ? "0" : v.toFixed(Math.min(digits, 12));
    return text.replace("-", "−");
  }
  const coord = (v) => {
    if (Math.abs(v) < 1e-10) return "0";
    const text = Math.abs(v) >= 1e6 || Math.abs(v) < 1e-4 ? v.toExponential(3) : String(Math.round(v * 10000) / 10000);
    return text.replace("-", "−");
  };

  class Graph {
    constructor(host, options = {}) {
      this.host = host;
      this.onView = options.onViewChange || (() => {});
      this.canvas = document.createElement("canvas");
      this.canvas.className = "mbc-canvas";
      host.appendChild(this.canvas);
      this.ctx = this.canvas.getContext("2d");
      this.w = 300; this.h = 300;
      this.view = null;            // {cx, cy, scale} — scale is pixels per unit
      this.scene = { curves: [], points: [], selected: null };
      this.settings = { grid: true, axisNumbers: true };
      this.pinned = [];            // labels the student clicked: [{x, y}]
      this.hover = null;
      this.trace = null;
      this.pois = [];
      this.frame = 0;
      this.bind();
      this.resize();
    }

    // ---------------------------------------------------------------- viewport

    defaultView() { return { cx: 0, cy: 0, scale: this.w / 20 }; }
    home() { this.view = this.defaultView(); this.changed(); }
    getView() { return { ...this.view }; }
    setView(v) { if (v && v.scale > 0) { this.view = { cx: +v.cx || 0, cy: +v.cy || 0, scale: +v.scale }; this.redraw(); } }
    px(x) { return this.w / 2 + (x - this.view.cx) * this.view.scale; }
    py(y) { return this.h / 2 - (y - this.view.cy) * this.view.scale; }
    ux(px) { return this.view.cx + (px - this.w / 2) / this.view.scale; }
    uy(py) { return this.view.cy - (py - this.h / 2) / this.view.scale; }
    zoomBy(factor, atX = this.w / 2, atY = this.h / 2) {
      const x = this.ux(atX); const y = this.uy(atY);
      const scale = Math.min(1e7, Math.max(1e-5, this.view.scale * factor));
      this.view.scale = scale;
      this.view.cx = x - (atX - this.w / 2) / scale;
      this.view.cy = y + (atY - this.h / 2) / scale;
      this.changed();
    }
    changed() { this.redraw(); this.onView(this.getView()); }

    resize() {
      const rect = this.host.getBoundingClientRect();
      const w = Math.max(50, Math.round(rect.width)); const h = Math.max(50, Math.round(rect.height));
      const ratio = window.devicePixelRatio || 1;
      this.w = w; this.h = h;
      this.canvas.width = Math.round(w * ratio); this.canvas.height = Math.round(h * ratio);
      this.canvas.style.width = `${w}px`; this.canvas.style.height = `${h}px`;
      this.ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      if (!this.view) this.view = this.defaultView();
      this.redraw();
    }

    setScene(scene) { this.scene = scene; this.redraw(); }
    setSettings(settings) { Object.assign(this.settings, settings); this.redraw(); }

    redraw() {
      if (this.frame) return;
      this.frame = requestAnimationFrame(() => { this.frame = 0; this.draw(); });
    }

    // ---------------------------------------------------------------- mouse

    bind() {
      const c = this.canvas;
      let drag = null;
      c.addEventListener("wheel", (e) => {
        e.preventDefault();
        const r = c.getBoundingClientRect();
        this.zoomBy(Math.pow(1.0015, -e.deltaY), e.clientX - r.left, e.clientY - r.top);
      }, { passive: false });
      c.addEventListener("pointerdown", (e) => {
        const r = c.getBoundingClientRect();
        const x = e.clientX - r.left; const y = e.clientY - r.top;
        c.setPointerCapture(e.pointerId);
        const poi = this.poiAt(x, y);
        if (poi) { this.togglePin(poi); drag = { kind: "none" }; return; }
        const curve = this.curveAt(x, y);
        if (curve) { drag = { kind: "trace", curve }; this.traceTo(curve, x); return; }
        drag = { kind: "pan", x, y, cx: this.view.cx, cy: this.view.cy, moved: false };
        c.classList.add("panning");
      });
      c.addEventListener("pointermove", (e) => {
        const r = c.getBoundingClientRect();
        const x = e.clientX - r.left; const y = e.clientY - r.top;
        if (!drag) {
          const poi = this.poiAt(x, y);
          const same = poi && this.hover && poi.x === this.hover.x && poi.y === this.hover.y;
          if (!same && (poi || this.hover)) { this.hover = poi; this.redraw(); }
          c.style.cursor = poi || this.curveAt(x, y) ? "pointer" : "";
          return;
        }
        if (drag.kind === "pan") {
          drag.moved = drag.moved || Math.abs(x - drag.x) + Math.abs(y - drag.y) > 3;
          this.view.cx = drag.cx - (x - drag.x) / this.view.scale;
          this.view.cy = drag.cy + (y - drag.y) / this.view.scale;
          this.redraw();
        } else if (drag.kind === "trace") this.traceTo(drag.curve, x);
      });
      const end = () => {
        if (drag && drag.kind === "pan" && drag.moved) this.onView(this.getView());
        if (drag && drag.kind === "trace") { this.trace = null; this.redraw(); }
        drag = null;
        c.classList.remove("panning");
      };
      c.addEventListener("pointerup", end);
      c.addEventListener("pointercancel", end);
      c.addEventListener("pointerleave", () => { if (this.hover) { this.hover = null; this.redraw(); } });
    }

    curveAt(x, y) {
      for (const curve of this.scene.curves) {
        const g = curve.graph;
        if (curve.hidden || !g || g.op !== "=") continue;
        if (g.type === "fx") { const v = g.f(this.ux(x)); if (Number.isFinite(v) && Math.abs(this.py(v) - y) < 9) return curve; }
        if (g.type === "fy") { const v = g.f(this.uy(y)); if (Number.isFinite(v) && Math.abs(this.px(v) - x) < 9) return curve; }
      }
      return null;
    }

    traceTo(curve, x) {
      const g = curve.graph;
      if (g.type === "fx") { const ux = this.ux(x); const uy = g.f(ux); this.trace = Number.isFinite(uy) ? { x: ux, y: uy, color: curve.color } : null; }
      if (g.type === "fy") this.trace = null;
      this.redraw();
    }

    allPoints() {
      const out = this.pois.map((p) => ({ ...p, poi: true }));
      for (const set of this.scene.points) if (!set.hidden) for (const [x, y] of set.pts) out.push({ x, y, color: set.color });
      return out;
    }
    poiAt(x, y) {
      let best = null; let bestD = 10;
      for (const p of this.allPoints()) {
        const d = Math.hypot(this.px(p.x) - x, this.py(p.y) - y);
        if (d < bestD) { bestD = d; best = p; }
      }
      return best;
    }
    togglePin(p) {
      const i = this.pinned.findIndex((q) => Math.abs(q.x - p.x) < 1e-9 && Math.abs(q.y - p.y) < 1e-9);
      if (i >= 0) this.pinned.splice(i, 1); else this.pinned.push({ x: p.x, y: p.y });
      this.redraw();
    }

    // ---------------------------------------------------------------- drawing

    draw() {
      const { ctx, w, h } = this;
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, w, h);
      this.drawGrid();
      for (const curve of this.scene.curves) if (!curve.hidden && curve.graph) this.drawGraph(curve);
      for (const set of this.scene.points) if (!set.hidden) this.drawPoints(set);
      this.pois = this.findPois();
      for (const p of this.pois) this.dot(p.x, p.y, "#7c8494", 4.5, true);
      const shown = [...this.pinned, ...(this.hover ? [this.hover] : [])];
      for (const p of shown) this.coordLabel(p.x, p.y);
      if (this.trace) { this.dot(this.trace.x, this.trace.y, this.trace.color, 5.5); this.coordLabel(this.trace.x, this.trace.y); }
    }

    drawGrid() {
      const { ctx, w, h, view } = this;
      const { step, minor } = niceStep(90 / view.scale);
      const x0 = this.ux(0); const x1 = this.ux(w); const y0 = this.uy(h); const y1 = this.uy(0);
      const lines = (s, style, width) => {
        ctx.beginPath();
        for (let x = Math.ceil(x0 / s) * s; x <= x1; x += s) { const p = Math.round(this.px(x)) + 0.5; ctx.moveTo(p, 0); ctx.lineTo(p, h); }
        for (let y = Math.ceil(y0 / s) * s; y <= y1; y += s) { const p = Math.round(this.py(y)) + 0.5; ctx.moveTo(0, p); ctx.lineTo(w, p); }
        ctx.strokeStyle = style; ctx.lineWidth = width; ctx.stroke();
      };
      if (this.settings.grid) {
        lines(step / minor, "rgba(16,19,26,0.055)", 1);
        lines(step, "rgba(16,19,26,0.16)", 1);
      }
      // axes
      const ax = this.px(0); const ay = this.py(0);
      ctx.beginPath();
      if (ax >= 0 && ax <= w) { ctx.moveTo(Math.round(ax) + 0.5, 0); ctx.lineTo(Math.round(ax) + 0.5, h); }
      if (ay >= 0 && ay <= h) { ctx.moveTo(0, Math.round(ay) + 0.5); ctx.lineTo(w, Math.round(ay) + 0.5); }
      ctx.strokeStyle = "#2b2f38"; ctx.lineWidth = 1.5; ctx.stroke();
      if (!this.settings.axisNumbers) return;
      ctx.font = LABEL_FONT; ctx.lineJoin = "round";
      const text = (t, x, y, align, base) => {
        ctx.textAlign = align; ctx.textBaseline = base;
        ctx.lineWidth = 3.5; ctx.strokeStyle = "#fff"; ctx.strokeText(t, x, y);
        ctx.fillStyle = "#2b2f38"; ctx.fillText(t, x, y);
      };
      const labelY = Math.min(h - 16, Math.max(2, ay + 4));
      for (let x = Math.ceil(x0 / step) * step; x <= x1; x += step) {
        if (Math.abs(x) < step / 2) continue;
        text(label(x, step), this.px(x), labelY, "center", "top");
      }
      const labelX = Math.min(w - 4, Math.max(28, ax - 5));
      for (let y = Math.ceil(y0 / step) * step; y <= y1; y += step) {
        if (Math.abs(y) < step / 2) continue;
        text(label(y, step), labelX, this.py(y), "right", "middle");
      }
      if (ax >= 0 && ax <= w && ay >= 0 && ay <= h) text("0", ax - 5, ay + 4, "right", "top");
    }

    stroke(color, op, selected) {
      const { ctx } = this;
      ctx.strokeStyle = color;
      ctx.lineWidth = selected ? 3.4 : 2.6;
      ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.setLineDash(op === "<" || op === ">" ? DASH : []);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // y = f(x) or x = g(y), sampled every half pixel, split at gaps and asymptotes
    tracePath(g) {
      const { w, h } = this;
      const along = g.type === "fx" ? w : h;
      const toU = g.type === "fx" ? (p) => this.ux(p) : (p) => this.uy(p);
      const toP = g.type === "fx" ? (v) => this.py(v) : (v) => this.px(v);
      const across = g.type === "fx" ? h : w;
      const segments = [];
      let seg = null;
      let prev = null;
      for (let i = -1; i <= along + 1; i += 0.5) {
        const v = g.f(toU(i));
        if (!Number.isFinite(v)) { seg = null; prev = null; continue; }
        const p = Math.max(-across * 4, Math.min(across * 5, toP(v)));
        if (prev !== null && Math.abs(p - prev) > across) {
          // a big jump: an asymptote unless the middle agrees
          const mid = g.f(toU(i - 0.25));
          const mp = Number.isFinite(mid) ? toP(mid) : NaN;
          if (!(mp >= Math.min(p, prev) && mp <= Math.max(p, prev))) seg = null;
        }
        if (!seg) { seg = []; segments.push(seg); }
        seg.push(g.type === "fx" ? [i, p] : [p, i]);
        prev = p;
      }
      return segments;
    }

    drawGraph(curve) {
      const { ctx, w, h } = this;
      const g = curve.graph;
      if (g.type === "implicit") { this.drawImplicit(curve); return; }
      const segments = this.tracePath(g);
      if (g.op !== "=") {
        // shade the side that satisfies the inequality
        const towardsMax = g.op === ">" || g.op === "≥";
        ctx.beginPath();
        for (const seg of segments) {
          if (seg.length < 2) continue;
          if (g.type === "fx") {
            const edge = towardsMax ? 0 : h;
            ctx.moveTo(seg[0][0], edge);
            seg.forEach(([x, y]) => ctx.lineTo(x, y));
            ctx.lineTo(seg[seg.length - 1][0], edge);
          } else {
            const edge = towardsMax ? w : 0;
            ctx.moveTo(edge, seg[0][1]);
            seg.forEach(([x, y]) => ctx.lineTo(x, y));
            ctx.lineTo(edge, seg[seg.length - 1][1]);
          }
          ctx.closePath();
        }
        ctx.globalAlpha = 0.22; ctx.fillStyle = curve.color; ctx.fill(); ctx.globalAlpha = 1;
      }
      ctx.beginPath();
      for (const seg of segments) {
        seg.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        if (seg.length === 1) ctx.lineTo(seg[0][0] + 0.1, seg[0][1]);
      }
      this.stroke(curve.color, g.op, curve.id === this.scene.selected);
    }

    // F(x, y) op 0 — marching squares on a fine grid
    drawImplicit(curve) {
      const { ctx, w, h } = this;
      const g = curve.graph;
      const cell = 4;
      const nx = Math.ceil(w / cell) + 1; const ny = Math.ceil(h / cell) + 1;
      const v = new Float64Array(nx * ny);
      for (let j = 0; j < ny; j += 1) for (let i = 0; i < nx; i += 1) v[j * nx + i] = g.F(this.ux(i * cell), this.uy(j * cell));
      const holds = { "<": (a) => a < 0, "≤": (a) => a <= 0, ">": (a) => a > 0, "≥": (a) => a >= 0 }[g.op];
      if (holds) {
        ctx.beginPath();
        for (let j = 0; j < ny - 1; j += 1) {
          for (let i = 0; i < nx - 1; i += 1) {
            const m = (v[j * nx + i] + v[j * nx + i + 1] + v[(j + 1) * nx + i] + v[(j + 1) * nx + i + 1]) / 4;
            if (Number.isFinite(m) && holds(m)) ctx.rect(i * cell, j * cell, cell, cell);
          }
        }
        ctx.globalAlpha = 0.22; ctx.fillStyle = curve.color; ctx.fill(); ctx.globalAlpha = 1;
      }
      ctx.beginPath();
      const edge = (a, b, pa, pb) => { const t = a / (a - b); return [pa[0] + (pb[0] - pa[0]) * t, pa[1] + (pb[1] - pa[1]) * t]; };
      for (let j = 0; j < ny - 1; j += 1) {
        for (let i = 0; i < nx - 1; i += 1) {
          const a = v[j * nx + i]; const b = v[j * nx + i + 1]; const c = v[(j + 1) * nx + i + 1]; const d = v[(j + 1) * nx + i];
          if (![a, b, c, d].every(Number.isFinite)) continue;
          const P = [[i * cell, j * cell], [(i + 1) * cell, j * cell], [(i + 1) * cell, (j + 1) * cell], [i * cell, (j + 1) * cell]];
          const vals = [a, b, c, d];
          const pts = [];
          for (let k = 0; k < 4; k += 1) {
            const v1 = vals[k]; const v2 = vals[(k + 1) % 4];
            if ((v1 < 0) !== (v2 < 0)) pts.push(edge(v1, v2, P[k], P[(k + 1) % 4]));
          }
          // a sign change across a pole is not a curve: the value in the middle must be small too
          const big = Math.max(Math.abs(a), Math.abs(b), Math.abs(c), Math.abs(d));
          const middle = Math.abs(g.F(this.ux(i * cell + cell / 2), this.uy(j * cell + cell / 2)));
          if (pts.length >= 2 && !(middle > big * 4)) {
            ctx.moveTo(pts[0][0], pts[0][1]); ctx.lineTo(pts[1][0], pts[1][1]);
            if (pts.length === 4) { ctx.moveTo(pts[2][0], pts[2][1]); ctx.lineTo(pts[3][0], pts[3][1]); }
          }
        }
      }
      this.stroke(curve.color, g.op, curve.id === this.scene.selected);
    }

    drawPoints(set) {
      for (const [x, y] of set.pts) this.dot(x, y, set.color, 5);
    }

    dot(x, y, color, r, hollow) {
      const { ctx } = this;
      const px = this.px(x); const py = this.py(y);
      if (px < -20 || py < -20 || px > this.w + 20 || py > this.h + 20) return;
      ctx.beginPath(); ctx.arc(px, py, r, 0, Math.PI * 2);
      ctx.fillStyle = hollow ? "#fff" : color; ctx.fill();
      ctx.lineWidth = hollow ? 2.2 : 1.5; ctx.strokeStyle = hollow ? color : "#fff"; ctx.stroke();
    }

    coordLabel(x, y) {
      const { ctx } = this;
      const text = `(${coord(x)}, ${coord(y)})`;
      ctx.font = '600 13px "Segoe UI", system-ui, sans-serif';
      const tw = ctx.measureText(text).width;
      let px = this.px(x) + 10; let py = this.py(y) - 30;
      if (px + tw + 14 > this.w) px = this.px(x) - tw - 24;
      if (py < 4) py = this.py(y) + 10;
      ctx.fillStyle = "rgba(255,255,255,0.95)"; ctx.strokeStyle = "rgba(16,19,26,0.18)"; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.roundRect(px, py, tw + 14, 22, 6); ctx.fill(); ctx.stroke();
      ctx.fillStyle = "#10131a"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.fillText(text, px + 7, py + 11);
    }

    // zeros, turning points, y-intercept and intersections of the selected y = f(x)
    findPois() {
      const sel = this.scene.curves.find((c) => c.id === this.scene.selected && !c.hidden && c.graph && c.graph.type === "fx" && c.graph.op === "=");
      if (!sel || !MathCore) return [];
      const a = this.ux(0); const b = this.ux(this.w);
      const f = sel.graph.f;
      const out = [];
      const add = (x, y) => {
        if (!Number.isFinite(x) || !Number.isFinite(y)) return;
        if (this.py(y) < -5 || this.py(y) > this.h + 5) return;
        if (out.some((p) => Math.abs(this.px(p.x) - this.px(x)) < 2 && Math.abs(this.py(p.y) - this.py(y)) < 2)) return;
        out.push({ x, y });
      };
      const n = Math.min(1600, Math.max(200, Math.round(this.w)));
      MathCore.zeros(f, a, b, n).forEach((x) => add(x, 0));
      MathCore.extrema(f, a, b, n).forEach((e) => add(e.x, e.y));
      if (a < 0 && b > 0) add(0, f(0));
      for (const other of this.scene.curves) {
        if (other === sel || other.hidden || !other.graph || other.graph.type !== "fx" || other.graph.op !== "=") continue;
        const g = other.graph.f;
        MathCore.zeros((x) => f(x) - g(x), a, b, n).forEach((x) => add(x, f(x)));
      }
      return out.slice(0, 60);
    }

    destroy() { cancelAnimationFrame(this.frame); this.canvas.remove(); }
  }

  root.MakonGraph = Graph;
})(typeof self !== "undefined" ? self : this);
