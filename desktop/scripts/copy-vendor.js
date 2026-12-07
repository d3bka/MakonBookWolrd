// Copies KaTeX (formulas in questions) and MathLive (the calculator's formula fields) into
// renderer/vendor so everything works without the internet during the exam.
const fs = require("fs");
const path = require("path");

const source = path.join(__dirname, "..", "node_modules", "katex", "dist");
const target = path.join(__dirname, "..", "renderer", "vendor", "katex");

function copy(from, to) {
  fs.mkdirSync(to, { recursive: true });
  for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
    const a = path.join(from, entry.name);
    const b = path.join(to, entry.name);
    if (entry.isDirectory()) copy(a, b);
    else if (/\.(js|css|woff2?|ttf)$/.test(entry.name)) fs.copyFileSync(a, b);
  }
}

if (fs.existsSync(source)) {
  copy(source, target);
  console.log("KaTeX copied to renderer/vendor/katex");
} else {
  console.warn("KaTeX not found; run npm install first.");
}

const mathlive = path.join(__dirname, "..", "node_modules", "mathlive");
const mathliveTarget = path.join(__dirname, "..", "renderer", "vendor", "mathlive");
if (fs.existsSync(mathlive)) {
  fs.mkdirSync(mathliveTarget, { recursive: true });
  fs.copyFileSync(path.join(mathlive, "mathlive.min.js"), path.join(mathliveTarget, "mathlive.min.js"));
  fs.copyFileSync(path.join(mathlive, "LICENSE.txt"), path.join(mathliveTarget, "LICENSE.txt"));
  copy(path.join(mathlive, "fonts"), path.join(mathliveTarget, "fonts"));
  console.log("MathLive copied to renderer/vendor/mathlive");
} else {
  console.warn("MathLive not found; run npm install first.");
}
