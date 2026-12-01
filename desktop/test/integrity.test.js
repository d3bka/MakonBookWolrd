const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");

const { parseTasklist, findRemoteTools, looksVirtual, checkComputer } = require("../src/integrity");
const { AnswerQueue } = require("../src/answer-queue");

const TASKLIST = '"System Idle Process","0","Services","0","8 K"\r\n"AnyDesk.exe","4120","Console","1","20,112 K"\r\n"chrome.exe","9000","Console","1","120,000 K"\r\n';

test("remote tools are found in tasklist output", () => {
  const names = parseTasklist(TASKLIST);
  assert.ok(names.has("anydesk.exe"));
  assert.deepStrictEqual(findRemoteTools(names), ["anydesk.exe"]);
});

test("virtual machines are recognised", () => {
  assert.ok(looksVirtual("Manufacturer : VMware, Inc.\nModel : VMware7,1"));
  assert.ok(looksVirtual("Model : VirtualBox"));
  assert.ok(!looksVirtual("Manufacturer : LENOVO\nModel : 20XW"));
});

test("a clean computer passes; a second screen, AnyDesk and a VM do not", async () => {
  const clean = await checkComputer({ platform: "win32", displays: 1, run: async (cmd) => (cmd === "tasklist" ? '"chrome.exe","1"' : "Manufacturer : ASUS") });
  assert.deepStrictEqual(clean, { ok: true, problems: [] });
  const bad = await checkComputer({ platform: "win32", displays: 2, run: async (cmd) => (cmd === "tasklist" ? TASKLIST : "Model : VirtualBox") });
  assert.deepStrictEqual(bad.problems.map((p) => p.kind), ["display_added", "remote_tool", "virtual_machine"]);
});

test("a failing Windows command does not block the exam", async () => {
  const result = await checkComputer({ platform: "win32", displays: 1, run: async () => { throw new Error("no tasklist"); } });
  assert.ok(result.ok);
});

test("the answer queue survives a restart and drops only confirmed answers", () => {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mbq-")), "answers.bin");
  const cipher = { encrypt: (t) => Buffer.from(t).reverse(), decrypt: (b) => Buffer.from(b).reverse().toString() };
  const queue = new AnswerQueue(file, cipher);
  queue.put(7, 1, "A");
  queue.put(7, 2, "B");
  const again = new AnswerQueue(file, cipher); // the app restarted
  assert.deepStrictEqual(again.pending(7), { 1: "A", 2: "B" });
  again.put(7, 2, "C"); // changed while the first save was on its way
  again.confirm(7, { 1: "A", 2: "B" });
  assert.deepStrictEqual(again.pending(7), { 2: "C" });
  assert.ok(!fs.readFileSync(file, "utf8").includes('"2":"C"')); // not plain text on disk
  again.clear(7);
  assert.deepStrictEqual(again.pending(7), {});
});
