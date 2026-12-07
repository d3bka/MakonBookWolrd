/* MakonBook Calculator — the maths.
 * Reads what the formula field writes (LaTeX), works out what every line is (a graph, a number,
 * a slider, a point, a regression …) and evaluates it. Plain JavaScript closures: no eval, no
 * Function(), no internet. Used by calc.js in the exam app and by the unit tests (node). */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.MakonCalcMath = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // ------------------------------------------------------------------ errors

  class CalcError extends Error {
    constructor(message, extra) { super(message); Object.assign(this, extra || {}); }
  }
  const fail = (message, extra) => { throw new CalcError(message, extra); };

  // ------------------------------------------------------------------ names

  const SCALAR_FUNCS = ["sin", "cos", "tan", "sec", "csc", "cot", "arcsin", "arccos", "arctan", "sinh", "cosh",
    "tanh", "ln", "log", "exp", "abs", "sqrt", "floor", "ceil", "round", "sign", "mod", "gcd", "lcm", "nCr", "nPr"];
  const LIST_FUNCS = ["mean", "median", "min", "max", "stdev", "stddev", "var", "total", "count", "length"];
  const FUNCS = new Set([...SCALAR_FUNCS, ...LIST_FUNCS]);
  // names typed as plain letters that become functions when followed by "("
  const LETTER_FUNCS = [...FUNCS].sort((a, b) => b.length - a.length);
  const GREEK = { alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ε", theta: "θ",
    lambda: "λ", mu: "μ", rho: "ρ", sigma: "σ", tau: "τ", phi: "φ", varphi: "φ", omega: "ω" };
  const SKIP = new Set([",", ";", ":", "!", " ", "quad", "qquad", "displaystyle", "textstyle", "limits"]);
  const RELATIONS = { "=": "=", "<": "<", ">": ">", le: "≤", leq: "≤", ge: "≥", geq: "≥", lt: "<", gt: ">",
    "≤": "≤", "≥": "≥" };

  // ------------------------------------------------------------------ tokens

  /* MathLive writes one-character arguments without braces: \frac13, \frac\pi2, \sqrt2.
     Put the braces back, so "13" is read as 1 over 3 and not as the number 13. */
  function braceArgs(s) {
    let out = "";
    let i = 0;
    const arg = () => {
      while (/\s/.test(s[i] || "")) i += 1;
      if (i >= s.length) return "";
      if (s[i] === "{") {
        let depth = 0;
        const start = i;
        for (; i < s.length; i += 1) {
          if (s[i] === "\\") { i += 1; continue; }
          if (s[i] === "{") depth += 1;
          else if (s[i] === "}") { depth -= 1; if (!depth) { i += 1; break; } }
        }
        const inner = s.slice(start + 1, depth ? i : i - 1);
        return `{${braceArgs(inner)}${depth ? "" : "}"}`;
      }
      if (s[i] === "\\") {
        let j = i + 1;
        if (/[a-zA-Z]/.test(s[j] || "")) { while (j < s.length && /[a-zA-Z]/.test(s[j])) j += 1; } else j += 1;
        const cmd = s.slice(i, j);
        i = j;
        return `{${cmd}}`;
      }
      const c = s[i];
      i += 1;
      return `{${c}}`;
    };
    while (i < s.length) {
      const m = /^\\(d?frac|tfrac|sqrt)(?![a-zA-Z])/.exec(s.slice(i));
      if (!m) {
        if (s[i] === "\\") { out += s.slice(i, i + 2); i += 2; continue; }
        out += s[i];
        i += 1;
        continue;
      }
      out += m[0];
      i += m[0].length;
      if (m[1] === "sqrt") {
        while (/\s/.test(s[i] || "")) i += 1;
        if (s[i] === "[") { const end = s.indexOf("]", i); if (end < 0) { out += s.slice(i); break; } out += s.slice(i, end + 1); i = end + 1; }
        out += arg();
      } else {
        out += arg();
        out += arg();
      }
    }
    return out;
  }

  function tokenize(latex) {
    const s = braceArgs(String(latex || ""));
    const out = [];
    let i = 0;
    const push = (k, v) => out.push({ k, v });
    const prevIsScript = () => out.length && (out[out.length - 1].k === "^" || out[out.length - 1].k === "_");
    while (i < s.length) {
      const c = s[i];
      if (/\s/.test(c)) { i += 1; continue; }
      if (/[0-9.]/.test(c)) {
        if (prevIsScript()) { push("num", Number(c)); i += 1; continue; } // x^23 is x²·3 in LaTeX
        let j = i;
        while (j < s.length && /[0-9.]/.test(s[j])) j += 1;
        const text = s.slice(i, j);
        if (text === "." || (text.match(/\./g) || []).length > 1) fail("That number doesn't look right.");
        push("num", Number(text));
        i = j;
        continue;
      }
      if (/[a-zA-Z]/.test(c)) {
        // "mean(" written as letters is the function mean
        const rest = s.slice(i);
        const name = LETTER_FUNCS.find((f) => rest.startsWith(f) && /^\s*(\(|\\left\s*\(|\\left\s*\\lbrack|\[)/.test(rest.slice(f.length)));
        if (name) { push("fn", name); i += name.length; continue; }
        push("id", c);
        i += 1;
        continue;
      }
      if (c === "\\") {
        let j = i + 1;
        if (/[a-zA-Z]/.test(s[j] || "")) { while (j < s.length && /[a-zA-Z]/.test(s[j])) j += 1; } else j += 1;
        const cmd = s.slice(i + 1, j);
        i = j;
        if (SKIP.has(cmd)) continue;
        if (cmd === "left" || cmd === "right") {
          while (/\s/.test(s[i] || "")) i += 1;
          let d = s[i];
          if (d === "\\") {
            let k = i + 1;
            while (k < s.length && /[a-zA-Z]/.test(s[k])) k += 1;
            if (k === i + 1) k += 1;
            d = s.slice(i, k);
            i = k;
          } else i += 1;
          const open = cmd === "left";
          if (d === "(") push("(");
          else if (d === ")") push(")");
          else if (d === "[" || d === "\\lbrack") push("[");
          else if (d === "]" || d === "\\rbrack") push("]");
          else if (d === "|" || d === "\\vert" || d === "\\lvert" || d === "\\rvert") push(open ? "absL" : "absR");
          else if (d === "\\{" || d === "\\lbrace") push("{");
          else if (d === "\\}" || d === "\\rbrace") push("}");
          else if (d === ".") { /* invisible fence */ } else fail("Unsupported bracket.");
          continue;
        }
        if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac") { push("frac"); continue; }
        if (cmd === "sqrt") { push("sqrt"); continue; }
        if (cmd === "cdot" || cmd === "times" || cmd === "ast") { push("op", "*"); continue; }
        if (cmd === "div") { push("op", "/"); continue; }
        if (RELATIONS[cmd]) { push("rel", RELATIONS[cmd]); continue; }
        if (cmd === "ne" || cmd === "neq") fail("“≠” can't be graphed.");
        if (cmd === "sim" || cmd === "~" || cmd === "textasciitilde") { push("rel", "~"); continue; } // a typed ~ arrives as \~
        if (cmd === "pi") { push("id", "π"); continue; }
        if (cmd === "exponentialE") { push("id", "e"); continue; }
        if (cmd === "infty") { push("num", Infinity); continue; }
        if (cmd === "circ" || cmd === "degree") { push("deg"); continue; }
        if (cmd === "placeholder") { push("hole"); continue; }
        if (cmd === "lbrack") { push("["); continue; }
        if (cmd === "rbrack") { push("]"); continue; }
        if (cmd === "vert" || cmd === "lvert" || cmd === "rvert" || cmd === "mid") { push("|"); continue; }
        if (cmd === "{" || cmd === "lbrace") { push("("); continue; }
        if (cmd === "}" || cmd === "rbrace") { push(")"); continue; }
        if (GREEK[cmd]) { push("id", GREEK[cmd]); continue; }
        if (cmd === "operatorname" || cmd === "mathrm" || cmd === "text" || cmd === "mathit") {
          const m = /^\s*\*?\s*\{([^{}]*)\}/.exec(s.slice(i));
          if (!m) fail("Something is missing here.");
          i += m[0].length;
          const name = m[1].replace(/\\?\s+/g, "");
          if (FUNCS.has(name)) push("fn", name);
          else if (name === "nCr" || name === "nPr") push("fn", name);
          else if (name.length === 1) push("id", name);
          else fail(`“${name}” isn't a function the calculator knows.`);
          continue;
        }
        if (FUNCS.has(cmd)) { push("fn", cmd); continue; }
        if (cmd === "arcsec" || cmd === "arccsc" || cmd === "arccot") fail(`“${cmd}” isn't supported; use arcsin, arccos or arctan.`);
        fail(`“\\${cmd}” isn't supported.`);
      }
      if (c === "+" || c === "-" || c === "*" || c === "/") { push("op", c); i += 1; continue; }
      if (c === "−") { push("op", "-"); i += 1; continue; }
      if (c === "^" || c === "_" || c === "!" || c === "|" || c === "," || c === "(" || c === ")" || c === "[" || c === "]" || c === "{" || c === "}") {
        push(c); i += 1; continue;
      }
      if (c === "=" || c === "<" || c === ">" || c === "≤" || c === "≥") {
        if ((c === "<" || c === ">") && s[i + 1] === "=") { push("rel", c === "<" ? "≤" : "≥"); i += 2; continue; }
        push("rel", RELATIONS[c]); i += 1; continue;
      }
      if (c === "~") { push("rel", "~"); i += 1; continue; }
      if (c === "&" || c === "'") { i += 1; continue; }
      fail(`“${c}” isn't supported.`);
    }
    return out;
  }

  // ------------------------------------------------------------------ parsing

  /* AST: {t:"num",v} {t:"var",n} {t:"neg",a} {t:"bin",op,a,b} {t:"call",f,args,user?,base?,pow?}
          {t:"tuple",items} {t:"list",items} {t:"fact",a} {t:"deg",a} {t:"rel",op,a,b} */

  function parse(latex, userFuncs) {
    const tokens = tokenize(latex);
    if (!tokens.length) return null;
    const user = userFuncs || new Set();
    let p = 0;
    let absDepth = 0;
    const peek = (o = 0) => tokens[p + o];
    const at = (k, v) => peek() && peek().k === k && (v === undefined || peek().v === v);
    const take = (k, v) => {
      if (!at(k, v)) {
        if (!peek() || at("hole")) fail("Something is missing here.", { incomplete: true });
        fail(k === ")" ? "A bracket is not closed." : "Something is missing here.", { incomplete: true });
      }
      return tokens[p++];
    };

    function startsAtom(t) {
      if (!t) return false;
      if (t.k === "|") return absDepth === 0;
      return ["num", "id", "fn", "(", "[", "absL", "frac", "sqrt", "{", "hole"].includes(t.k);
    }

    function statement() {
      const a = sum();
      if (at("rel")) {
        const op = take("rel").v;
        const b = sum();
        if (at("rel")) fail("Use one comparison per line.");
        return { t: "rel", op, a, b };
      }
      return a;
    }

    function sum() {
      let left = product(false);
      while (at("op", "+") || at("op", "-")) {
        const op = take("op").v;
        left = { t: "bin", op, a: left, b: product(false) };
      }
      return left;
    }

    // implicitArg: the argument of "sin 2x" stops before another function
    function product(implicitArg) {
      let left = unary();
      for (;;) {
        if (at("op", "*") || at("op", "/")) {
          const op = take("op").v;
          left = { t: "bin", op, a: left, b: unary() };
        } else if (startsAtom(peek()) && !(implicitArg && at("fn"))) {
          left = { t: "bin", op: "*", a: left, b: power() };
        } else return left;
      }
    }

    function unary() {
      if (at("op", "-")) { take("op"); return { t: "neg", a: unary() }; }
      if (at("op", "+")) { take("op"); return unary(); }
      return power();
    }

    function power() {
      const base = postfix();
      if (at("^")) {
        take("^");
        const exponent = script();
        let node = { t: "bin", op: "^", a: base, b: exponent };
        while (at("deg")) { take("deg"); node = { t: "deg", a: node }; }
        return node;
      }
      return base;
    }

    // what follows ^ or _ : {…} or one atom (with a leading minus allowed)
    function script() {
      if (at("{")) { take("{"); const e = sum(); take("}"); return e; }
      if (at("op", "-")) { take("op"); return { t: "neg", a: postfix() }; }
      if (at("deg")) { take("deg"); return { t: "degmark" }; }
      return postfix();
    }

    function postfix() {
      let node = atom();
      for (;;) {
        if (at("!")) { take("!"); node = { t: "fact", a: node }; } else if (at("deg")) { take("deg"); node = { t: "deg", a: node }; } else if (at("^") && peek(1) && (peek(1).k === "deg" || (peek(1).k === "{" && peek(2) && peek(2).k === "deg"))) {
          take("^");
          if (at("{")) { take("{"); take("deg"); take("}"); } else take("deg");
          node = { t: "deg", a: node };
        } else return node;
      }
    }

    function subscriptText() {
      take("_");
      if (at("{")) {
        take("{");
        let text = "";
        while (!at("}")) {
          const t = peek();
          if (!t) fail("Something is missing here.", { incomplete: true });
          if (t.k !== "num" && t.k !== "id") fail("A subscript can only have letters and digits.");
          text += String(t.v);
          p += 1;
        }
        take("}");
        return text;
      }
      const t = peek();
      if (!t || (t.k !== "num" && t.k !== "id")) fail("Something is missing here.", { incomplete: true });
      p += 1;
      return String(t.v);
    }

    function args(close) {
      const items = [];
      if (at(close)) { take(close); return items; }
      for (;;) {
        items.push(sum());
        if (at(",")) { take(","); continue; }
        take(close);
        return items;
      }
    }

    function atom() {
      const t = peek();
      if (!t) fail("Something is missing here.", { incomplete: true });
      if (t.k === "hole") fail("Something is missing here.", { incomplete: true });
      if (t.k === "num") { p += 1; return { t: "num", v: t.v }; }
      if (t.k === "id") {
        p += 1;
        let name = t.v;
        if (at("_")) name += "_" + subscriptText();
        if (user.has(name) && at("(")) { take("("); return { t: "call", f: name, user: true, args: args(")") }; }
        return { t: "var", n: name };
      }
      if (t.k === "fn") return func();
      if (t.k === "(") {
        p += 1;
        const items = args(")");
        if (!items.length) fail("Something is missing here.", { incomplete: true });
        return items.length === 1 ? items[0] : { t: "tuple", items };
      }
      if (t.k === "[") { p += 1; return { t: "list", items: args("]") }; }
      if (t.k === "{") { p += 1; const e = sum(); take("}"); return e; }
      if (t.k === "absL") { p += 1; absDepth += 1; const e = sum(); take("absR"); absDepth -= 1; return { t: "call", f: "abs", args: [e] }; }
      if (t.k === "|") { p += 1; absDepth += 1; const e = sum(); take("|"); absDepth -= 1; return { t: "call", f: "abs", args: [e] }; }
      if (t.k === "frac") { p += 1; const a = group(); const b = group(); return { t: "bin", op: "/", a, b }; }
      if (t.k === "sqrt") {
        p += 1;
        let index = null;
        if (at("[")) { take("["); index = sum(); take("]"); }
        const a = group();
        return index ? { t: "call", f: "root", args: [a, index] } : { t: "call", f: "sqrt", args: [a] };
      }
      fail("Something is missing here.", { incomplete: true });
    }

    function group() {
      if (at("{")) { take("{"); if (at("}")) fail("Something is missing here.", { incomplete: true }); const e = sum(); take("}"); return e; }
      return atom();
    }

    function func() {
      const name = take("fn").v;
      const node = { t: "call", f: name, args: [] };
      if (name === "log" && at("_")) {
        take("_");
        node.base = at("{") ? (take("{"), (() => { const e = sum(); take("}"); return e; })()) : atom();
      }
      if (at("^")) {
        take("^");
        const e = script();
        if (e.t === "neg" && e.a.t === "num" && e.a.v === 1 && ["sin", "cos", "tan"].includes(name)) node.f = "arc" + name;
        else node.pow = e;
      }
      if (at("(")) { take("("); node.args = args(")"); } else if (at("[")) { take("["); node.args = [{ t: "list", items: args("]") }]; } else {
        if (!startsAtom(peek())) fail(`“${name}” needs something to work on.`, { incomplete: true });
        node.args = [product(true)];
      }
      if (!node.args.length) fail(`“${name}” needs something to work on.`, { incomplete: true });
      return node;
    }

    const tree = statement();
    if (p < tokens.length) {
      const t = peek();
      if (t.k === ")" || t.k === "absR") fail("A bracket is not closed.");
      fail("Something here doesn't make sense.");
    }
    return tree;
  }

  // names a tree uses (variables only; calls of user functions are listed separately)
  function namesIn(node, out = { vars: new Set(), calls: new Set() }) {
    if (!node || typeof node !== "object") return out;
    if (node.t === "var") out.vars.add(node.n);
    if (node.t === "call" && node.user) out.calls.add(node.f);
    for (const key of ["a", "b", "base", "pow"]) if (node[key]) namesIn(node[key], out);
    for (const list of [node.args, node.items]) if (list) list.forEach((child) => namesIn(child, out));
    return out;
  }

  // ------------------------------------------------------------------ evaluation (lists work element by element, as in graphing calculators)

  const isList = Array.isArray;
  function map1(a, f) { return isList(a) ? a.map((v) => map1(v, f)) : f(a); }
  function map2(a, b, f) {
    if (isList(a) || isList(b)) {
      const n = Math.min(isList(a) ? a.length : Infinity, isList(b) ? b.length : Infinity);
      const out = new Array(n);
      for (let i = 0; i < n; i += 1) out[i] = map2(isList(a) ? a[i] : a, isList(b) ? b[i] : b, f);
      return out;
    }
    return f(a, b);
  }
  function flat(values) {
    const out = [];
    const walk = (v) => { if (isList(v)) v.forEach(walk); else out.push(v); };
    values.forEach(walk);
    return out;
  }

  function gamma(z) {
    if (z < 0.5) return Math.PI / (Math.sin(Math.PI * z) * gamma(1 - z));
    const g = 7;
    const c = [0.99999999999980993, 676.5203681218851, -1259.1392167224028, 771.32342877765313, -176.61502916214059,
      12.507343278686905, -0.13857109526572012, 9.9843695780195716e-6, 1.5056327351493116e-7];
    z -= 1;
    let x = c[0];
    for (let i = 1; i < g + 2; i += 1) x += c[i] / (z + i);
    const t = z + g + 0.5;
    return Math.sqrt(2 * Math.PI) * Math.pow(t, z + 0.5) * Math.exp(-t) * x;
  }
  function factorial(n) {
    if (Number.isInteger(n)) {
      if (n < 0) return NaN;
      if (n > 170) return Infinity;
      let r = 1;
      for (let i = 2; i <= n; i += 1) r *= i;
      return r;
    }
    return gamma(n + 1);
  }
  const gcd2 = (a, b) => { a = Math.abs(Math.round(a)); b = Math.abs(Math.round(b)); while (b) [a, b] = [b, a % b]; return a; };
  function median(xs) {
    const s = xs.filter((v) => !Number.isNaN(v)).sort((a, b) => a - b);
    if (!s.length) return NaN;
    const m = Math.floor(s.length / 2);
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }
  function variance(xs) {
    const s = xs.filter((v) => !Number.isNaN(v));
    if (s.length < 2) return NaN;
    const mean = s.reduce((a, b) => a + b, 0) / s.length;
    return s.reduce((a, b) => a + (b - mean) * (b - mean), 0) / (s.length - 1);
  }
  // degrees: whole multiples of 90° are exact, so tan 90° is undefined (not 1.6×10¹⁶) and sec 90° too
  const QUARTER = { sin: [0, 1, 0, -1], cos: [1, 0, -1, 0], tan: [0, NaN, 0, NaN], cot: [NaN, 0, NaN, 0] };
  const cot = (x) => 1 / Math.tan(x);
  function degTrig(fn, x) {
    const r = ((x % 360) + 360) % 360;
    if (r % 90 === 0) return QUARTER[fn][r / 90];
    return (fn === "cot" ? cot : Math[fn])((r * Math.PI) / 180);
  }
  function listFunc(name, values) {
    const xs = flat(values).filter((v) => !Number.isNaN(v));
    switch (name) {
      case "mean": return xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : NaN;
      case "median": return median(xs);
      case "min": return xs.length ? Math.min(...xs) : NaN;
      case "max": return xs.length ? Math.max(...xs) : NaN;
      case "stdev": case "stddev": return Math.sqrt(variance(xs));
      case "var": return variance(xs);
      case "total": return xs.reduce((a, b) => a + b, 0);
      case "count": case "length": return flat(values).length;
      default: return NaN;
    }
  }

  /* compile(node, ctx) → (scope) => number | number[]
     ctx: { value(name) (constants, lists, sliders), funcs: Map name→{params, body}, deg, scopeNames: Set } */
  function compile(node, ctx) {
    const k = ctx.deg ? Math.PI / 180 : 1;
    const c = (n) => compile(n, ctx);
    switch (node.t) {
      case "num": { const v = node.v; return () => v; }
      case "var": {
        const name = node.n;
        if (ctx.scopeNames.has(name)) return (s) => s[name];
        if (ctx.has(name)) { const v = ctx.value(name); return () => v; }
        if (name === "π") return () => Math.PI;
        if (name === "e") return () => Math.E;
        fail(`“${name.replace("_", "")}” isn't defined.`, { missing: name });
      }
      // falls through (unreachable)
      case "neg": { const a = c(node.a); return (s) => map1(a(s), (v) => -v); }
      case "fact": { const a = c(node.a); return (s) => map1(a(s), factorial); }
      case "deg": { const a = c(node.a); const f = ctx.deg ? 1 : Math.PI / 180; return (s) => map1(a(s), (v) => v * f); }
      case "degmark": fail("“°” must follow a number.");
      // falls through
      case "bin": {
        const a = c(node.a);
        const b = c(node.b);
        switch (node.op) {
          case "+": return (s) => map2(a(s), b(s), (x, y) => x + y);
          case "-": return (s) => map2(a(s), b(s), (x, y) => x - y);
          case "*": return (s) => map2(a(s), b(s), (x, y) => x * y);
          case "/": return (s) => map2(a(s), b(s), (x, y) => x / y);
          case "^": return (s) => map2(a(s), b(s), (x, y) => {
            if (x < 0 && !Number.isInteger(y)) {
              // odd roots of negatives, as graphing calculators do: (-8)^(1/3) = -2
              const inv = 1 / y;
              if (Math.abs(inv - Math.round(inv)) < 1e-9 && Math.round(inv) % 2 !== 0) return -Math.pow(-x, y);
              return NaN;
            }
            return Math.pow(x, y);
          });
          default: fail("Unknown operation.");
        }
      }
      // falls through
      case "tuple": fail("A point can't be used inside a calculation.");
      // falls through
      case "list": { const items = node.items.map(c); return (s) => flat(items.map((f) => f(s))); }
      case "rel": fail("Use one comparison per line.");
      // falls through
      case "call": return compileCall(node, ctx, k);
      default: fail("Something here doesn't make sense.");
    }
  }

  function compileCall(node, ctx, k) {
    const argFns = node.args.map((a) => compile(a, ctx));
    const pow = node.pow ? compile(node.pow, ctx) : null;
    const wrap = (f) => (pow ? (s) => map2(f(s), pow(s), (x, y) => Math.pow(x, y)) : f);
    const one = (fn) => {
      if (argFns.length !== 1) fail(`“${node.f}” takes one value.`);
      const a = argFns[0];
      return wrap((s) => map1(a(s), fn));
    };
    const two = (fn) => {
      if (argFns.length !== 2) fail(`“${node.f}” takes two values.`);
      const [a, b] = argFns;
      return wrap((s) => map2(a(s), b(s), fn));
    };
    if (node.user) {
      const def = ctx.funcs.get(node.f);
      if (!def) fail(`“${node.f}” isn't defined.`, { missing: node.f });
      if (def.params.length !== argFns.length) fail(`“${node.f}” takes ${def.params.length} value${def.params.length > 1 ? "s" : ""}.`);
      if (ctx.calling.has(node.f)) fail(`“${node.f}” can't use itself.`);
      ctx.calling.add(node.f);
      let body;
      try {
        body = compile(def.body, { ...ctx, scopeNames: new Set([...ctx.scopeNames, ...def.params]) });
      } finally { ctx.calling.delete(node.f); }
      const params = def.params;
      return wrap((s) => {
        const values = argFns.map((f) => f(s));
        const call = (vals) => { const inner = Object.assign({}, s); params.forEach((name, i) => { inner[name] = vals[i]; }); return body(inner); };
        if (!values.some(isList)) return call(values);
        const n = Math.min(...values.filter(isList).map((v) => v.length));
        const out = [];
        for (let i = 0; i < n; i += 1) out.push(call(values.map((v) => (isList(v) ? v[i] : v))));
        return out;
      });
    }
    const trig = (fn) => (ctx.deg ? (x) => degTrig(fn, x) : fn === "cot" ? cot : Math[fn]);
    const recip = (fn) => { const f = trig(fn); return (x) => { const v = f(x); return v === 0 ? NaN : 1 / v; }; };
    switch (node.f) {
      case "sin": return one(trig("sin"));
      case "cos": return one(trig("cos"));
      case "tan": return one(trig("tan"));
      case "sec": return one(recip("cos"));
      case "csc": return one(recip("sin"));
      case "cot": return one(trig("cot"));
      case "arcsin": return one((x) => Math.asin(x) / k);
      case "arccos": return one((x) => Math.acos(x) / k);
      case "arctan": return one((x) => Math.atan(x) / k);
      case "sinh": return one(Math.sinh);
      case "cosh": return one(Math.cosh);
      case "tanh": return one(Math.tanh);
      case "ln": return one(Math.log);
      case "log": {
        if (node.base) {
          const base = compile(node.base, ctx);
          if (argFns.length !== 1) fail("“log” takes one value.");
          const a = argFns[0];
          return wrap((s) => map2(a(s), base(s), (x, b) => Math.log(x) / Math.log(b)));
        }
        return one(Math.log10);
      }
      case "exp": return one(Math.exp);
      case "abs": return one(Math.abs);
      case "sqrt": return one(Math.sqrt);
      case "root": {
        const [a, n] = argFns;
        return wrap((s) => map2(a(s), n(s), (x, m) => {
          if (x < 0 && Number.isInteger(m) && m % 2 !== 0) return -Math.pow(-x, 1 / m);
          return Math.pow(x, 1 / m);
        }));
      }
      case "floor": return one(Math.floor);
      case "ceil": return one(Math.ceil);
      case "round": {
        if (argFns.length === 2) return two((x, d) => Math.round(x * Math.pow(10, d)) / Math.pow(10, d));
        return one((x) => Math.sign(x) * Math.round(Math.abs(x)));
      }
      case "sign": return one(Math.sign);
      case "mod": return two((a, b) => a - b * Math.floor(a / b));
      case "gcd": return wrap((s) => flat(argFns.map((f) => f(s))).reduce(gcd2));
      case "lcm": return wrap((s) => flat(argFns.map((f) => f(s))).reduce((a, b) => Math.abs(a * b) / gcd2(a, b)));
      case "nCr": return two((n, r) => factorial(n) / (factorial(r) * factorial(n - r)));
      case "nPr": return two((n, r) => factorial(n) / factorial(n - r));
      default:
        if (LIST_FUNCS.includes(node.f)) return wrap((s) => listFunc(node.f, argFns.map((f) => f(s))));
        fail(`“${node.f}” isn't supported.`);
    }
  }

  // ------------------------------------------------------------------ numbers for people

  // digits: significant digits shown (regressions use 8: a fit is only that good, see fit())
  function format(v, digits = 12) {
    if (isList(v)) return "[" + v.slice(0, 20).map((x) => format(x, digits)).join(", ") + (v.length > 20 ? ", …" : "") + "]";
    if (Number.isNaN(v)) return "undefined";
    if (v === Infinity) return "∞";
    if (v === -Infinity) return "−∞";
    if (Math.abs(v) < 1e-13) return "0";
    const abs = Math.abs(v);
    if (abs >= 1e12 || abs < 1e-6) {
      const [m, e] = v.toExponential(Math.min(9, digits - 1)).split("e");
      return `${trim(m)}×10^${Number(e)}`.replace("-", "−");
    }
    return trim(v.toPrecision(digits)).replace("-", "−");
  }
  function trim(text) {
    return text.includes(".") ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
  }
  // 0.375 → [3, 8]; null when it isn't a simple fraction
  function toFraction(v, maxDen = 10000) {
    if (!Number.isFinite(v) || Number.isInteger(v)) return null;
    let h1 = 1; let h0 = 0; let k1 = 0; let k0 = 1; let x = v;
    for (let i = 0; i < 40; i += 1) {
      const a = Math.floor(x);
      [h1, h0] = [a * h1 + h0, h1];
      [k1, k0] = [a * k1 + k0, k1];
      if (k1 > maxDen) return null;
      if (Math.abs(v - h1 / k1) < 1e-10 * Math.max(1, Math.abs(v))) return k1 === 1 ? null : [h1, k1];
      x = 1 / (x - a);
      if (!Number.isFinite(x)) break;
    }
    return null;
  }

  // ------------------------------------------------------------------ numeric tools for the graph

  function bisect(f, a, b, fa) {
    let lo = a; let hi = b; let flo = fa;
    for (let i = 0; i < 80; i += 1) {
      const mid = (lo + hi) / 2;
      const fm = f(mid);
      if (!Number.isFinite(fm)) return null;
      if (fm === 0) return mid;
      if ((fm < 0) === (flo < 0)) { lo = mid; flo = fm; } else hi = mid;
    }
    return (lo + hi) / 2;
  }
  function golden(f, a, b, sign) {
    // finds a minimum of sign·f on [a, b]
    const g = (x) => sign * f(x);
    const r = (Math.sqrt(5) - 1) / 2;
    let c = b - r * (b - a); let d = a + r * (b - a);
    for (let i = 0; i < 90; i += 1) {
      if (g(c) < g(d)) b = d; else a = c;
      c = b - r * (b - a); d = a + r * (b - a);
    }
    return (a + b) / 2;
  }
  // A turning point is only known to about √ε of its size (golden gives x = 1.5e-8 for the
  // vertex of x² − 4), so take the roundest number in [lo, hi] where g is just as low.
  function roundest(g, x, lo, hi) {
    const gx = g(x);
    if (!Number.isFinite(gx) || !(hi > lo)) return x;
    const tol = 2 * Number.EPSILON * Math.abs(gx);
    const top = Math.ceil(Math.log10(hi - lo));
    for (let k = top; k >= top - 12; k -= 1) {
      const c = k >= 0 ? Math.round(x / 10 ** k) * 10 ** k : Math.round(x * 10 ** -k) / 10 ** -k;
      if (c < lo || c > hi) continue;
      if (g(c) <= gx + tol) return c;
    }
    return x;
  }
  const snap = (x, span) => {
    const tidy = Math.round(x * 1e9) / 1e9;
    return Math.abs(tidy) < span * 1e-12 ? 0 : tidy;
  };

  /** Points where f crosses or touches 0 on [a, b]. */
  function zeros(f, a, b, n = 800) {
    const out = [];
    const h = (b - a) / n;
    let x0 = a; let y0 = f(a);
    for (let i = 1; i <= n; i += 1) {
      const x1 = a + i * h; const y1 = f(x1);
      if (Number.isFinite(y0) && Number.isFinite(y1)) {
        if (y0 === 0) out.push(x0);
        else if ((y0 < 0) !== (y1 < 0) && y1 !== 0) {
          const r = bisect(f, x0, x1, y0);
          // a sign change across an asymptote (tan x) is not a zero
          if (r !== null && Math.abs(f(r)) < 1e-6 * (1 + Math.abs(y0) + Math.abs(y1))) out.push(r);
        }
      }
      x0 = x1; y0 = y1;
    }
    // touching zeros (x² at 0): a local minimum of |f| that reaches 0
    const absF = (x) => Math.abs(f(x));
    for (const m of extrema(absF, a, b, n)) if (m.kind === "min" && absF(m.x) < 1e-9 && !out.some((z) => Math.abs(z - m.x) < h)) out.push(m.x);
    return out.map((x) => snap(x, b - a)).sort((p, q) => p - q);
  }

  /** Local maxima and minima of f on [a, b]: [{x, y, kind}] */
  function extrema(f, a, b, n = 800) {
    const out = [];
    const h = (b - a) / n;
    const ys = [];
    for (let i = 0; i <= n; i += 1) ys.push(f(a + i * h));
    for (let i = 1; i < n; i += 1) {
      const [l, m, r] = [ys[i - 1], ys[i], ys[i + 1]];
      if (![l, m, r].every(Number.isFinite)) continue;
      const kind = m >= l && m > r ? "max" : m <= l && m < r ? "min" : null;
      if (!kind) continue;
      const lo = a + (i - 1) * h; const hi = a + (i + 1) * h; const sign = kind === "max" ? -1 : 1;
      const x = roundest((t) => sign * f(t), golden(f, lo, hi, sign), lo, hi);
      const y = f(x);
      // a sharp spike next to an asymptote isn't a turning point
      if (Number.isFinite(y) && Math.abs(y - m) <= Math.abs(l - m) + Math.abs(r - m) + 1e-9) out.push({ x: snap(x, b - a), y, kind });
    }
    return out;
  }

  /** Least squares (Levenberg–Marquardt): residuals(p) → number[]; returns {params, ok}. */
  function fit(residuals, start) {
    const exact = linearFit(residuals, start);
    if (exact === false) return { params: start.slice(), ok: false }; // the data can't pin every parameter down
    if (exact) return { params: exact, ok: true };
    let p = start.slice();
    const cost = (q) => { const r = residuals(q); return r.every(Number.isFinite) ? r.reduce((s, v) => s + v * v, 0) : Infinity; };
    let c = cost(p);
    let lambda = 1e-3;
    for (let iter = 0; iter < 200 && Number.isFinite(c); iter += 1) {
      const r = residuals(p);
      const J = r.map(() => new Array(p.length).fill(0));
      for (let j = 0; j < p.length; j += 1) {
        const step = 1e-6 * Math.max(1, Math.abs(p[j]));
        const q = p.slice(); q[j] += step;
        const rq = residuals(q);
        for (let i = 0; i < r.length; i += 1) J[i][j] = (rq[i] - r[i]) / step;
      }
      const n = p.length;
      const A = Array.from({ length: n }, () => new Array(n).fill(0));
      const g = new Array(n).fill(0);
      for (let i = 0; i < r.length; i += 1) {
        for (let a = 0; a < n; a += 1) {
          g[a] += J[i][a] * r[i];
          for (let b = 0; b < n; b += 1) A[a][b] += J[i][a] * J[i][b];
        }
      }
      let improved = false;
      for (let tries = 0; tries < 20; tries += 1) {
        const M = A.map((row, a) => row.map((v, b) => v + (a === b ? lambda * (v || 1) : 0)));
        const delta = solve(M, g.map((v) => -v));
        if (!delta) { lambda *= 10; continue; }
        const q = p.map((v, j) => v + delta[j]);
        const cq = cost(q);
        if (cq < c) {
          const done = Math.abs(c - cq) < 1e-15 * (1 + c);
          p = q; c = cq; lambda = Math.max(lambda / 10, 1e-12); improved = true;
          if (done) return { params: polish(residuals, p), ok: true };
          break;
        }
        lambda *= 10;
      }
      if (!improved) break;
    }
    return { params: Number.isFinite(c) ? polish(residuals, p) : p, ok: Number.isFinite(c) };
  }
  // Levenberg–Marquardt stops where its rough one-sided slopes look flat; a few Gauss–Newton
  // steps with Richardson slopes (error ~h⁴) settle the digits that are shown (a·bˣ on noisy data).
  function polish(residuals, start) {
    const sum = (r) => (r.every(Number.isFinite) ? r.reduce((s, v) => s + v * v, 0) : Infinity);
    let p = start; let r = residuals(p); let c = sum(r);
    for (let iter = 0; iter < 6 && Number.isFinite(c); iter += 1) {
      const J = r.map(() => new Array(p.length).fill(0));
      for (let j = 0; j < p.length; j += 1) {
        const slope = (h) => {
          const up = p.slice(); const down = p.slice(); up[j] += h; down[j] -= h;
          const ru = residuals(up); const rd = residuals(down);
          return ru.length === r.length && rd.length === r.length ? ru.map((v, i) => (v - rd[i]) / (2 * h)) : null;
        };
        const h = 1e-3 * Math.max(1, Math.abs(p[j]));
        const wide = slope(h); const narrow = slope(h / 2);
        if (!wide || !narrow) return p;
        for (let i = 0; i < r.length; i += 1) J[i][j] = (4 * narrow[i] - wide[i]) / 3;
      }
      const d = lstsq(J, r.map((v) => -v));
      if (!d || !d.every(Number.isFinite)) return p;
      const q = p.map((v, j) => v + d[j]); const rq = residuals(q); const cq = sum(rq);
      if (rq.length !== r.length || !(cq <= c)) return p;
      p = q; r = rq; c = cq;
      if (d.every((v, j) => Math.abs(v) <= 1e-15 * Math.max(1, Math.abs(p[j])))) break;
    }
    return p;
  }
  // y₁ ~ mx₁ + b, y₁ ~ ax₁² + bx₁ + c …: the residuals are affine in the parameters, so least
  // squares has one exact answer (m = 1.99, not the 1.98999999998 that numeric steps leave).
  function linearFit(residuals, p0) {
    const n = p0.length;
    const at = (shift) => residuals(p0.map((v, j) => v + (shift[j] || 0)));
    const unit = (j, k) => { const s = new Array(n).fill(0); s[j] = k; return s; };
    const r0 = at([]);
    if (!r0.length || !r0.every(Number.isFinite)) return null;
    const cols = [];
    for (let j = 0; j < n; j += 1) {
      const r1 = at(unit(j, 1));
      if (r1.length !== r0.length) return null;
      cols.push(r1.map((v, i) => v - r0[i]));
    }
    const close = (got, want) => got.length === want.length && got.every((v, i) => Math.abs(v - want[i]) <= 1e-9 * (1 + Math.abs(want[i]) + Math.abs(r0[i])));
    for (let j = 0; j < n; j += 1) {
      if (!close(at(unit(j, -3)).map((v, i) => v - r0[i]), cols[j].map((v) => -3 * v))) return null;
      for (let k = j + 1; k < n; k += 1) {
        const s = unit(j, 2); s[k] = -1;
        if (!close(at(s).map((v, i) => v - r0[i]), cols[j].map((v, i) => 2 * v - cols[k][i]))) return null;
      }
    }
    // r(p0 + d) = r0 + J d; Householder QR keeps years like 2010…2020 accurate
    const J = r0.map((_, i) => cols.map((c) => c[i]));
    let d = lstsq(J, r0.map((v) => -v));
    if (!d) return false;
    // x², x and 1 at x ≈ 2015 are nearly parallel: refine against the true residuals until settled
    for (let k = 0; k < 6; k += 1) {
      const r = at(d);
      if (r.length !== r0.length) break;
      const fix = lstsq(J, r.map((v) => -v));
      if (!fix) break;
      d = d.map((v, j) => v + fix[j]);
      if (fix.every((v, j) => Math.abs(v) <= 1e-15 * Math.max(1, Math.abs(p0[j] + d[j])))) break;
    }
    const p = p0.map((v, j) => v + d[j]);
    return p.every(Number.isFinite) ? p : null;
  }
  function lstsq(A, b) {
    const m = A.length; const n = A[0].length;
    if (m < n) return null;
    // columns of length 1 first, so x² ≈ 4·10⁶ and 1 weigh the same
    const colNorm = A[0].map((_, j) => Math.sqrt(A.reduce((s, row) => s + row[j] * row[j], 0)));
    if (!colNorm.every((v) => v > 0 && Number.isFinite(v))) return null;
    const R = A.map((row) => row.map((v, j) => v / colNorm[j])); const y = b.slice();
    for (let k = 0; k < n; k += 1) {
      let norm = 0;
      for (let i = k; i < m; i += 1) norm += R[i][k] * R[i][k];
      norm = Math.sqrt(norm);
      if (norm === 0) return null;
      const alpha = R[k][k] > 0 ? -norm : norm;
      const v = new Array(m).fill(0);
      for (let i = k; i < m; i += 1) v[i] = R[i][k];
      v[k] -= alpha;
      let vv = 0;
      for (let i = k; i < m; i += 1) vv += v[i] * v[i];
      if (vv === 0) continue;
      for (let j = k; j < n; j += 1) {
        let s = 0;
        for (let i = k; i < m; i += 1) s += v[i] * R[i][j];
        s = (2 * s) / vv;
        for (let i = k; i < m; i += 1) R[i][j] -= s * v[i];
      }
      let s = 0;
      for (let i = k; i < m; i += 1) s += v[i] * y[i];
      s = (2 * s) / vv;
      for (let i = k; i < m; i += 1) y[i] -= s * v[i];
    }
    const scale = Math.max(...R.slice(0, n).map((row, i) => Math.abs(row[i])));
    const x = new Array(n).fill(0);
    for (let i = n - 1; i >= 0; i -= 1) {
      if (Math.abs(R[i][i]) <= 1e-12 * scale) return null; // a parameter the data can't pin down
      let s = y[i];
      for (let j = i + 1; j < n; j += 1) s -= R[i][j] * x[j];
      x[i] = s / R[i][i];
    }
    return x.map((v, j) => v / colNorm[j]);
  }
  function solve(M, v) {
    const n = v.length;
    const A = M.map((row, i) => [...row, v[i]]);
    for (let col = 0; col < n; col += 1) {
      let best = col;
      for (let r = col + 1; r < n; r += 1) if (Math.abs(A[r][col]) > Math.abs(A[best][col])) best = r;
      if (Math.abs(A[best][col]) < 1e-300) return null;
      [A[col], A[best]] = [A[best], A[col]];
      for (let r = 0; r < n; r += 1) {
        if (r === col) continue;
        const f = A[r][col] / A[col][col];
        for (let c = col; c <= n; c += 1) A[r][c] -= f * A[col][c];
      }
    }
    return A.map((row, i) => row[n] / row[i]);
  }

  // ------------------------------------------------------------------ the whole list of lines

  const flip = { "<": ">", ">": "<", "≤": "≥", "≥": "≤", "=": "=" };
  const isVar = (node, name) => node && node.t === "var" && node.n === name;

  /**
   * items: [{id, type:"expr", latex} | {id, type:"table", columns:[{name, values:[string]}]}]
   * settings: {degrees}
   * → Map id → result. result.kind is one of
   *   "empty" | "error" | "value" | "slider" | "graph" | "points" | "regression" | "define"
   */
  function analyze(items, settings = {}) {
    const results = new Map();
    const defs = new Map();      // name → {id, node} or {id, value}
    const funcs = new Map();     // name → {id, params, body}
    const seen = new Map();      // name → id that defines it
    const parsed = new Map();

    // 1. which names are user functions: "f(x) = …" (any single letter, maybe with a subscript)
    const userFuncs = new Set();
    for (const item of items) {
      if (item.type !== "expr") continue;
      const m = /^\s*([a-zA-Z](?:_\{?[a-zA-Z0-9]+\}?)?)\s*(?:\\left)?\(/.exec(item.latex || "");
      if (m && /(?:\\right)?\)\s*=/.test(item.latex)) userFuncs.add(m[1].replace(/[{}]/g, ""));
    }
    userFuncs.delete("x"); userFuncs.delete("y");

    const define = (name, id, entry) => {
      if (seen.has(name) && seen.get(name) !== id) {
        results.set(id, { kind: "error", error: `“${name.replace("_", "")}” is defined more than once.` });
        const other = seen.get(name);
        results.set(other, { kind: "error", error: `“${name.replace("_", "")}” is defined more than once.` });
        defs.delete(name); funcs.delete(name);
        return false;
      }
      seen.set(name, id);
      if (entry.params) funcs.set(name, entry); else defs.set(name, entry);
      return true;
    };

    // 2. parse and collect definitions
    for (const item of items) {
      if (item.type === "table") {
        for (const col of item.columns) {
          const values = col.values.map((v) => (String(v).trim() === "" ? NaN : Number(String(v).replace("−", "-"))));
          define(col.name, item.id, { id: item.id, value: values });
        }
        results.set(item.id, { kind: "table" });
        continue;
      }
      const latex = (item.latex || "").trim();
      if (!latex) { results.set(item.id, { kind: "empty" }); continue; }
      let node;
      try { node = parse(latex, userFuncs); } catch (error) {
        results.set(item.id, { kind: "error", error: error.message, incomplete: Boolean(error.incomplete) });
        continue;
      }
      if (!node) { results.set(item.id, { kind: "empty" }); continue; }
      parsed.set(item.id, node);
      if (node.t === "rel" && node.op === "=") {
        const lhs = node.a;
        if (lhs.t === "var" && !["x", "y", "π"].includes(lhs.n)) {
          const used = namesIn(node.b).vars;
          if (!used.has("x") && !used.has("y")) define(lhs.n, item.id, { id: item.id, node: node.b, slider: node.b.t === "num" || (node.b.t === "neg" && node.b.a.t === "num") });
        } else if (lhs.t === "call" && lhs.user && lhs.args.every((a) => a.t === "var")) {
          define(lhs.f, item.id, { id: item.id, params: lhs.args.map((a) => a.n), body: node.b });
        }
      }
    }

    // values of constants, lazily, with cycle detection
    const cache = new Map();
    const busy = new Set();
    const ctx = {
      deg: Boolean(settings.degrees), funcs, calling: new Set(), scopeNames: new Set(),
      has: (name) => defs.has(name),
      value(name) {
        if (cache.has(name)) return cache.get(name);
        const d = defs.get(name);
        if ("value" in d) { cache.set(name, d.value); return d.value; }
        if (busy.has(name)) fail(`“${name}” is defined in terms of itself.`);
        busy.add(name);
        try {
          const v = compile(d.node, { ...ctx, scopeNames: new Set() })({});
          cache.set(name, v);
          return v;
        } finally { busy.delete(name); }
      },
    };
    const scoped = (names) => ({ ...ctx, scopeNames: new Set(names) });
    const missingOf = (node, extra = []) => {
      const { vars } = namesIn(node);
      return [...vars].filter((n) => !["x", "y", "π", "e", ...extra].includes(n) && !defs.has(n));
    };

    // 3. regressions first: their parameters become numbers every other line can use
    for (const [id, node] of parsed) {
      if (node.t !== "rel" || node.op !== "~") continue;
      const params = [...new Set([...missingOf(node.a), ...missingOf(node.b)])].filter((n) => !funcs.has(n));
      try {
        const lhs = compile(node.a, scoped(params));
        const rhs = compile(node.b, scoped(params));
        const residuals = (p) => {
          const s = {}; params.forEach((name, i) => { s[name] = p[i]; });
          const diff = map2(lhs(s), rhs(s), (a, b) => a - b);
          return (isList(diff) ? flat([diff]) : [diff]).filter((v) => !Number.isNaN(v));
        };
        if (!params.length) { results.set(id, { kind: "error", error: "Nothing to fit: add a parameter such as m or b." }); continue; }
        const sample = residuals(params.map(() => 1));
        if (sample.length < params.length) { results.set(id, { kind: "error", error: "Not enough data points for this model." }); continue; }
        const { params: values, ok } = fit(residuals, params.map(() => 1));
        if (!ok) { results.set(id, { kind: "error", error: "This model could not be fitted to the data." }); continue; }
        const s = {}; params.forEach((name, i) => { s[name] = values[i]; });
        const observed = flat([lhs(s)]).filter((v) => !Number.isNaN(v));
        const mean = observed.reduce((a, b) => a + b, 0) / observed.length;
        const ssTot = observed.reduce((a, b) => a + (b - mean) * (b - mean), 0);
        const ssRes = residuals(values).reduce((a, b) => a + b * b, 0);
        params.forEach((name, i) => { if (!defs.has(name)) defs.set(name, { id, value: values[i] }); });
        // the fitted curve: the right-hand side with x instead of the list variable it uses
        const listVars = [...namesIn(node.b).vars].filter((n) => defs.has(n) && isList(defs.get(n).value));
        let curve = null;
        if (listVars.length === 1) {
          const swapped = JSON.parse(JSON.stringify(node.b), (key, val) => (val && val.t === "var" && val.n === listVars[0] ? { t: "var", n: "x" } : val));
          const g = compile(swapped, scoped(["x"]));
          curve = (x) => { const v = g({ x }); return isList(v) ? NaN : v; };
        }
        results.set(id, { kind: "regression", params: params.map((name, i) => ({ name, value: values[i] })), r2: ssTot > 0 ? 1 - ssRes / ssTot : 1, graph: curve ? { type: "fx", op: "=", f: curve } : null });
      } catch (error) {
        results.set(id, { kind: "error", error: error.message, missing: error.missing ? [].concat(error.missing) : undefined });
      }
    }

    // 4. every other line
    for (const [id, node] of parsed) {
      if (results.has(id)) continue;
      try {
        results.set(id, classify(node, id));
      } catch (error) {
        const missing = error.missing && !["x", "y"].includes(error.missing) ? [error.missing] : [];
        results.set(id, { kind: "error", error: error.message, missing: missingOf(node).length ? missingOf(node).filter((n) => n.length <= 3) : missing });
      }
    }

    function scalarFn(node, names) {
      const f = compile(node, scoped(names));
      return f;
    }

    function classify(node) {
      if (node.t === "rel") {
        const { a, b, op } = node;
        // a = 3 (slider) or a = 2 + b (a number)
        if (op === "=" && a.t === "var" && defs.has(a.n) && defs.get(a.n).node === b) {
          const value = ctx.value(a.n);
          return { kind: defs.get(a.n).slider ? "slider" : "value", name: a.n, value };
        }
        if (op === "=" && a.t === "call" && a.user && funcs.has(a.f) && funcs.get(a.f).body === b) {
          const def = funcs.get(a.f);
          const missing = missingOf(b, def.params);
          if (missing.length) fail(`“${missing[0]}” isn't defined.`, { missing: [missing[0]] });
          if (def.params.length === 1 && def.params[0] === "x") {
            const f = compile({ t: "call", f: a.f, user: true, args: [{ t: "var", n: "x" }] }, scoped(["x"]));
            return { kind: "graph", graph: { type: "fx", op: "=", f: (x) => num(f({ x })) } };
          }
          // f(2) style values elsewhere; a function of other letters is just defined
          return { kind: "define" };
        }
        const missing = missingOf(node);
        if (missing.length) fail(`“${missing[0]}” isn't defined.`, { missing: [missing[0]] });
        const usesA = namesIn(a).vars; const usesB = namesIn(b).vars;
        const xy = (set) => set.has("x") || set.has("y");
        if (isVar(a, "y") && !usesB.has("y")) return graphOf("fx", op, scalarFn(b, ["x"]), "x");
        if (isVar(b, "y") && !usesA.has("y")) return graphOf("fx", flip[op], scalarFn(a, ["x"]), "x");
        if (isVar(a, "x") && !usesB.has("x")) return graphOf("fy", op, scalarFn(b, ["y"]), "y");
        if (isVar(b, "x") && !usesA.has("x")) return graphOf("fy", flip[op], scalarFn(a, ["y"]), "y");
        if (!xy(usesA) && !xy(usesB)) {
          const l = compile(a, scoped([]))({}); const r = compile(b, scoped([]))({});
          const holds = { "=": Math.abs(l - r) < 1e-12, "<": l < r, ">": l > r, "≤": l <= r, "≥": l >= r }[op];
          return { kind: "value", value: holds ? "true" : "false", text: true };
        }
        const F = compile({ t: "bin", op: "-", a, b }, scoped(["x", "y"]));
        return { kind: "graph", graph: { type: "implicit", op, F: (x, y) => num(F({ x, y })) } };
      }
      if (node.t === "tuple") {
        if (node.items.length !== 2) fail("A point has two coordinates: (x, y).");
        const missing = missingOf(node);
        if (missing.length) fail(`“${missing[0]}” isn't defined.`, { missing: [missing[0]] });
        const px = compile(node.items[0], scoped([]))({});
        const py = compile(node.items[1], scoped([]))({});
        const points = [];
        if (isList(px) || isList(py)) {
          const n = Math.min(isList(px) ? px.length : Infinity, isList(py) ? py.length : Infinity);
          for (let i = 0; i < n; i += 1) points.push([isList(px) ? px[i] : px, isList(py) ? py[i] : py]);
        } else points.push([px, py]);
        return { kind: "points", points: points.filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y)) };
      }
      const missing = missingOf(node);
      if (missing.length) fail(`“${missing[0]}” isn't defined.`, { missing: [missing[0]] });
      const used = namesIn(node).vars;
      if (used.has("y")) fail("Use “y = …” or an equation with x and y.");
      if (used.has("x")) return graphOf("fx", "=", scalarFn(node, ["x"]), "x");
      const value = compile(node, scoped([]))({});
      return { kind: "value", value };
    }

    function graphOf(type, op, fn, name) {
      const f = (v) => num(fn({ [name]: v }));
      return { kind: "graph", graph: { type, op, f } };
    }

    return results;
  }

  const num = (v) => (isList(v) ? NaN : v);

  return { tokenize, parse, compile, analyze, format, toFraction, zeros, extrema, fit, CalcError };
});
