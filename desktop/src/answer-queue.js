// Answers waiting to reach the server. Kept on disk encrypted (Electron safeStorage),
// so a lost connection or a crash never loses an answer.

const fs = require("fs");

class AnswerQueue {
  /**
   * @param {string} file      where the encrypted queue is kept
   * @param {{encrypt(text): Buffer, decrypt(Buffer): string}} cipher
   */
  constructor(file, cipher) {
    this.file = file;
    this.cipher = cipher;
    this.state = this.load();
  }

  load() {
    try {
      const raw = fs.readFileSync(this.file);
      const data = JSON.parse(this.cipher.decrypt(raw));
      return data && typeof data === "object" ? data : {};
    } catch (error) {
      return {};
    }
  }

  persist() {
    fs.writeFileSync(this.file, this.cipher.encrypt(JSON.stringify(this.state)));
  }

  /** Remember an answer for a session (the newest value wins). */
  put(sessionId, number, value) {
    const key = String(sessionId);
    this.state[key] = this.state[key] || {};
    this.state[key][String(number)] = String(value ?? "");
    this.persist();
  }

  pending(sessionId) {
    return { ...(this.state[String(sessionId)] || {}) };
  }

  /** Drop what the server confirmed, unless it changed again meanwhile. */
  confirm(sessionId, sent) {
    const key = String(sessionId);
    const current = this.state[key] || {};
    for (const [number, value] of Object.entries(sent)) {
      if (current[number] === value) delete current[number];
    }
    if (Object.keys(current).length) this.state[key] = current;
    else delete this.state[key];
    this.persist();
  }

  clear(sessionId) {
    delete this.state[String(sessionId)];
    this.persist();
  }
}

module.exports = { AnswerQueue };
