// MakonBook Calculator: the maths behind every line (renderer/calc/math.js).
const test = require("node:test");
const assert = require("node:assert");

const M = require("../renderer/calc/math");

const near = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) < eps, `${a} ≉ ${b}`);
const one = (latex, settings) => M.analyze([{ id: 1, type: "expr", latex }], settings).get(1);
const value = (latex, settings) => one(latex, settings).value;

test("numbers: arithmetic as written by the formula field", () => {
  near(value("2+3\\cdot4"), 14);
  near(value("\\frac{1}{2}+\\frac{1}{3}"), 5 / 6);
  near(value("2^{10}"), 1024);
  near(value("-3^2"), -9);
  near(value("\\left(-3\\right)^2"), 9);
  near(value("\\sqrt{16}"), 4);
  near(value("\\sqrt[3]{-8}"), -2);
  near(value("\\left|-5\\right|"), 5);
  near(value("|2-7|"), 5);
  near(value("5!"), 120);
  near(value("2\\pi"), 2 * Math.PI);
  near(value("e^2"), Math.E ** 2);
  near(value("\\ln e"), 1);
  near(value("\\log100"), 2);
  near(value("\\log_{2}8"), 3);
  near(value("x^23".replace("x", "2")), 12); // 2^2·3 in LaTeX
  near(value("6\\div4"), 1.5);
  near(value("10\\%".replace("\\%", "")), 10);
});

test("trigonometry in radians and degrees", () => {
  near(value("\\sin\\left(\\frac{\\pi}{2}\\right)"), 1);
  near(value("\\sin 30", { degrees: true }), 0.5);
  near(value("\\cos60^{\\circ}"), 0.5);
  near(value("\\sin^{-1}\\left(1\\right)", { degrees: true }), 90);
  near(value("\\sin^2\\left(1\\right)+\\cos^2\\left(1\\right)"), 1);
  near(value("\\tan\\left(\\frac{\\pi}{4}\\right)"), 1);
});

test("lists and statistics", () => {
  near(value("\\operatorname{mean}\\left(\\left[1,2,3,4\\right]\\right)"), 2.5);
  near(value("mean(1,2,3,4,5)"), 3);
  near(value("median([5,1,3,2])"), 2.5);
  near(value("stdev([2,4,4,4,5,5,7,9])"), Math.sqrt(32 / 7));
  near(value("\\max\\left(3,9,2\\right)".replace("\\max", "max")), 9);
  assert.deepStrictEqual(value("\\left[1,2,3\\right]\\cdot2"), [2, 4, 6]);
  near(value("total([1,2,3])"), 6);
});

test("definitions, sliders and functions across lines", () => {
  const r = M.analyze([
    { id: 1, type: "expr", latex: "a=3" },
    { id: 2, type: "expr", latex: "b=a^2+1" },
    { id: 3, type: "expr", latex: "f\\left(x\\right)=2x+b" },
    { id: 4, type: "expr", latex: "f\\left(5\\right)" },
    { id: 5, type: "expr", latex: "y=ax+c" },
  ]);
  assert.strictEqual(r.get(1).kind, "slider");
  assert.strictEqual(r.get(2).kind, "value");
  near(r.get(2).value, 10);
  assert.strictEqual(r.get(3).kind, "graph");
  near(r.get(3).graph.f(1), 12);
  near(r.get(4).value, 20);
  assert.strictEqual(r.get(5).kind, "error");
  assert.deepStrictEqual(r.get(5).missing, ["c"]);
});

test("a name defined twice is an error on both lines", () => {
  const r = M.analyze([{ id: 1, type: "expr", latex: "a=1" }, { id: 2, type: "expr", latex: "a=2" }]);
  assert.strictEqual(r.get(1).kind, "error");
  assert.strictEqual(r.get(2).kind, "error");
});

test("what is graphed", () => {
  const g = (latex) => one(latex).graph;
  assert.strictEqual(g("y=x^2").type, "fx");
  near(g("y=x^2").f(3), 9);
  assert.strictEqual(g("x^2").type, "fx");
  const swapped = g("2x+1=y");
  assert.strictEqual(swapped.type, "fx");
  near(swapped.f(2), 5);
  assert.strictEqual(g("x=3").type, "fy");
  near(g("x=3").f(10), 3);
  const circle = g("x^2+y^2=25");
  assert.strictEqual(circle.type, "implicit");
  near(circle.F(3, 4), 0);
  assert.strictEqual(g("y<2x").op, "<");
  assert.strictEqual(g("2x>y").op, "<");
  assert.strictEqual(g("y\\ge x").op, "≥");
});

test("points and tables", () => {
  assert.deepStrictEqual(one("\\left(2,-3\\right)").points, [[2, -3]]);
  const r = M.analyze([
    { id: 1, type: "table", columns: [{ name: "x_1", values: ["1", "2", "3", ""] }, { name: "y_1", values: ["2", "4", "6", ""] }] },
    { id: 2, type: "expr", latex: "\\left(x_1,y_1\\right)" },
    { id: 3, type: "expr", latex: "\\operatorname{mean}\\left(y_{1}\\right)" },
  ]);
  assert.deepStrictEqual(r.get(2).points, [[1, 2], [2, 4], [3, 6]]);
  near(r.get(3).value, 4);
});

test("regressions fit the table like on the SAT", () => {
  const linear = M.analyze([
    { id: 1, type: "table", columns: [{ name: "x_1", values: ["1", "2", "3", "4"] }, { name: "y_1", values: ["3", "5", "7", "9"] }] },
    { id: 2, type: "expr", latex: "y_1\\sim mx_1+b" },
    { id: 3, type: "expr", latex: "m+b" },
  ]);
  const fit = linear.get(2);
  assert.strictEqual(fit.kind, "regression");
  near(fit.params.find((p) => p.name === "m").value, 2, 1e-6);
  near(fit.params.find((p) => p.name === "b").value, 1, 1e-6);
  near(fit.r2, 1, 1e-9);
  near(fit.graph.f(10), 21, 1e-5);
  near(linear.get(3).value, 3, 1e-6);
  const expo = M.analyze([
    { id: 1, type: "table", columns: [{ name: "x_1", values: ["0", "1", "2", "3"] }, { name: "y_1", values: ["3", "6", "12", "24"] }] },
    { id: 2, type: "expr", latex: "y_1\\sim ab^{x_1}" },
  ]).get(2);
  near(expo.params.find((p) => p.name === "a").value, 3, 1e-4);
  near(expo.params.find((p) => p.name === "b").value, 2, 1e-4);
});

test("zeros, extrema and intersections", () => {
  const f = (x) => x * x - 4;
  assert.deepStrictEqual(M.zeros(f, -10, 10), [-2, 2]);
  const ex = M.extrema(f, -10, 10);
  assert.strictEqual(ex.length, 1);
  near(ex[0].x, 0, 1e-6);
  assert.strictEqual(ex[0].kind, "min");
  assert.deepStrictEqual(M.zeros((x) => x * x, -5, 5), [0]); // touches the axis
  assert.deepStrictEqual(M.zeros((x) => Math.tan(x), -1, 1), [0]); // no false zero at an asymptote
  const both = M.zeros((x) => (2 * x + 1) - (-x + 7), -10, 10);
  near(both[0], 2);
});

test("degrees: quarter turns are exact, tan 90° is undefined", () => {
  const deg = (latex) => value(latex, { degrees: true });
  assert.ok(Number.isNaN(deg("\\tan\\left(90\\right)"))); // was 1.633×10^16
  assert.ok(Number.isNaN(deg("\\tan\\left(-90\\right)")));
  assert.ok(Number.isNaN(deg("\\tan\\left(270\\right)")));
  assert.ok(Number.isNaN(deg("\\sec\\left(90\\right)")));
  assert.ok(Number.isNaN(deg("\\csc\\left(180\\right)")));
  assert.strictEqual(deg("\\cot\\left(90\\right)"), 0);
  assert.strictEqual(deg("\\tan\\left(180\\right)"), 0);
  assert.strictEqual(deg("\\cos\\left(90\\right)"), 0);
  assert.strictEqual(deg("\\sin\\left(450\\right)"), 1);
  assert.strictEqual(deg("\\cos\\left(-180\\right)"), -1);
  near(deg("\\sin\\left(30\\right)"), 0.5, 1e-15);
  near(deg("\\tan\\left(45\\right)"), 1, 1e-15);
  near(deg("\\sin\\left(37\\right)"), Math.sin((37 * Math.PI) / 180), 1e-15);
  near(deg("\\arctan\\left(1\\right)"), 45, 1e-12);
  near(value("\\tan\\left(\\frac{\\pi}{4}\\right)"), 1, 1e-15); // radians unchanged
  near(value("\\sin\\left(90^{\\circ}\\right)"), 1, 1e-15);
});

test("regressions are exact where least squares is (m = 1.99, not 1.98999999998)", () => {
  const fitOf = (xs, ys, model) => {
    const r = M.analyze([
      { id: 1, type: "table", columns: [{ name: "x_1", values: xs.map(String) }, { name: "y_1", values: ys.map(String) }] },
      { id: 2, type: "expr", latex: model },
    ]).get(2);
    assert.strictEqual(r.kind, "regression", JSON.stringify(r));
    return Object.fromEntries(r.params.map((p) => [p.name, p.value]));
  };
  const noisy = fitOf([1, 2, 3, 4, 5], [2.1, 3.9, 6.2, 7.8, 10.1], "y_1\\sim mx_1+b");
  assert.strictEqual(M.format(noisy.m), "1.99");
  assert.strictEqual(M.format(noisy.b), "0.05");
  const years = fitOf([2010, 2012, 2014, 2016, 2018, 2020], [31.2, 33.9, 35.1, 38.4, 40.2, 42.0], "y_1\\sim ax_1^2+bx_1+c");
  assert.strictEqual(M.format(years.a, 8), "−0.009375"); // exact: −0.009375, 38.869821428…, −40221.171428…
  assert.strictEqual(M.format(years.b, 8), "38.869821");
  assert.strictEqual(M.format(years.c, 8), "−40221.171");
  const expo = fitOf([0, 1, 2, 3, 4], [2.9, 6.2, 11.8, 24.5, 47.1], "y_1\\sim a\\cdot b^{x_1}");
  near(expo.a, 3.142303768008682, 1e-9); // Newton with exact derivatives
  near(expo.b, 1.9691331311067997, 1e-10);
  const stuck = M.analyze([
    { id: 1, type: "table", columns: [{ name: "x_1", values: ["2", "2", "2"] }, { name: "y_1", values: ["1", "2", "3"] }] },
    { id: 2, type: "expr", latex: "y_1\\sim mx_1+b" },
  ]).get(2);
  assert.strictEqual(stuck.kind, "error"); // one x can't give both m and b
  assert.strictEqual(M.format(1 / 3, 8), "0.33333333");
  assert.strictEqual(M.format([1 / 3, 2], 4), "[0.3333, 2]");
});

test("turning points land on the exact number, not 1.5e-8 next to it", () => {
  const at = (f, a = -10, b = 10) => M.extrema(f, a, b, 800).map((e) => [e.x, e.y]);
  assert.deepStrictEqual(at((x) => x * x - 4), [[0, -4]]); // was (1.500e-8, −4)
  assert.deepStrictEqual(at((x) => x * x - 0.25), [[0, -0.25]]);
  assert.deepStrictEqual(at((x) => x ** 4 - 4), [[0, -4]]);
  assert.deepStrictEqual(at((x) => 0.001 * x * x - 1000, -100, 100), [[0, -1000]]);
  assert.deepStrictEqual(at((x) => -x * x + 4 * x - 1), [[2, 3]]);
  assert.deepStrictEqual(at((x) => 2 * (x + 3) ** 2 - 5), [[-3, -5]]);
  assert.deepStrictEqual(at((x) => x ** 3 - 3 * x), [[-1, 2], [1, -2]]);
  assert.deepStrictEqual(at((x) => x * x - 4, -3.7, 17.3), [[0, -4]]); // a moved view
  assert.ok(at(Math.cos).some(([x, y]) => x === 0 && y === 1));
  near(at((x) => (x - 1 / 3) ** 2 + 1)[0][0], 1 / 3, 1e-7); // not rounded to 0.3
  assert.deepStrictEqual(M.zeros((x) => (x - 1) ** 2, -10, 10), [1]);
});

test("numbers for people", () => {
  assert.strictEqual(M.format(1 / 3), "0.333333333333");
  assert.strictEqual(M.format(2), "2");
  assert.strictEqual(M.format(-2.5), "−2.5");
  assert.strictEqual(M.format(NaN), "undefined");
  assert.strictEqual(M.format(0.1 + 0.2), "0.3");
  assert.deepStrictEqual(M.toFraction(0.375), [3, 8]);
  assert.strictEqual(M.toFraction(Math.PI), null);
});

test("unfinished lines say what is missing instead of crashing", () => {
  for (const latex of ["\\frac{1}{\\placeholder{}}", "2+", "\\sqrt{}", "\\left(1,2", "\\sin"]) {
    const r = one(latex);
    assert.strictEqual(r.kind, "error", latex);
    assert.ok(r.error.length > 3);
  }
});

test("what the keyboard types: one-character fractions and roots without braces, and ~", () => {
  // MathLive saves 1/3 typed on the keyboard as \frac13 (no braces)
  near(value("\\frac13"), 1 / 3);
  near(value("\\frac12+\\frac23"), 7 / 6);
  near(value("\\frac{5}{12}"), 5 / 12);
  near(value("\\frac{10}3"), 10 / 3);
  near(value("\\frac3{10}"), 0.3);
  near(value("\\frac\\pi2"), Math.PI / 2);
  near(value("2\\frac13"), 2 / 3); // 2·(1/3), as written
  near(value("\\frac{\\frac12}4"), 1 / 8);
  near(value("\\sqrt4"), 2);
  near(value("\\sqrt[3]8"), 2);
  near(value("\\sqrt{16}+\\frac14"), 4.25);
  near(value("\\dfrac34"), 0.75);
  // \left( \right) and other commands are left alone
  near(value("\\left(\\frac12\\right)^2"), 0.25);
  // a ~ typed on the keyboard arrives as \~
  const fit = M.analyze([
    { id: 1, type: "table", columns: [{ name: "x_1", values: ["1", "2", "3", "4"] }, { name: "y_1", values: ["3", "5", "7", "9"] }] },
    { id: 2, type: "expr", latex: "y_1\\~mx_1+b" },
  ]).get(2);
  assert.strictEqual(fit.kind, "regression");
  near(fit.params.find((p) => p.name === "m").value, 2, 1e-6);
});

test("a regression line without its data names what is missing as a list, like every other line", () => {
  for (const latex of [String.raw`y\sim mx+b`, String.raw`y\sim m`, String.raw`q\sim mx+b`]) {
    const r = one(latex);
    assert.strictEqual(r.kind, "error");
    assert.ok(Array.isArray(r.missing), `${latex}: ${JSON.stringify(r.missing)}`);
  }
});
