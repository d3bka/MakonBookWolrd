// Copies KaTeX into renderer/vendor so formulas render without the internet during the exam.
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
