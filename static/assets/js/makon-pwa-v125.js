/* V125: MakonBook as a phone app — service worker, "Install" and push notifications.
   Markup hooks (all optional):
     [data-pwa-install]        button, shown when the browser can install the app
     [data-pwa-ios]            hint, shown on iPhone/iPad Safari (Share → Add to Home Screen)
     [data-pwa-installed]      shown when already running as an installed app
     [data-push-toggle]        button that turns notifications on/off on this device
     [data-push-state]         text: the current state
     [data-push-card]          a card hidden once notifications are on or dismissed
     [data-push-dismiss]       hides [data-push-card] for 30 days */
(function () {
  "use strict";
  var supportsSW = "serviceWorker" in navigator;
  var supportsPush = supportsSW && "PushManager" in window && "Notification" in window;
  var standalone = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
  var ios = /iphone|ipad|ipod/i.test(navigator.userAgent) && !window.MSStream;
  var all = function (sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); };
  var registration = null;

  function store(key, value) { try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (e) { return null; } return null; }
  function csrf() { var m = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/); return m ? decodeURIComponent(m[1]) : ""; }
  function post(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() }, body: JSON.stringify(body || {}) });
  }
  function keyBytes(base64) {
    var pad = "=".repeat((4 - base64.length % 4) % 4);
    var raw = atob((base64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
    return out;
  }

  // ---------------------------------------------------------------- install
  var deferred = null;
  all("[data-pwa-installed]").forEach(function (el) { el.hidden = !standalone; });
  all("[data-pwa-ios]").forEach(function (el) { el.hidden = !(ios && !standalone); });
  all("[data-pwa-install]").forEach(function (el) { el.hidden = true; });
  window.addEventListener("beforeinstallprompt", function (event) {
    event.preventDefault();
    deferred = event;
    all("[data-pwa-install]").forEach(function (el) { el.hidden = false; });
  });
  all("[data-pwa-install]").forEach(function (button) {
    button.addEventListener("click", function () {
      if (!deferred) return;
      deferred.prompt();
      deferred.userChoice.finally(function () { deferred = null; button.hidden = true; });
    });
  });

  // ---------------------------------------------------------------- push
  function t(s) { return window.mbT ? window.mbT(s) : s; }

  function setState(subscribed, text) {
    all("[data-push-state]").forEach(function (el) { el.textContent = t(text); });
    all("[data-push-toggle]").forEach(function (el) {
      el.dataset.on = subscribed ? "1" : "0";
      el.textContent = subscribed ? (el.dataset.offLabel || t("Turn off")) : (el.dataset.onLabel || t("Turn on notifications"));
      el.hidden = !supportsPush;
    });
    if (subscribed) all("[data-push-card]").forEach(function (el) { el.hidden = true; });
  }

  function refresh() {
    if (!supportsPush) {
      setState(false, ios && !standalone ? "On iPhone, first add MakonBook to the Home Screen, then turn notifications on there." : "This browser cannot show notifications.");
      all("[data-push-card]").forEach(function (el) { el.hidden = !(ios && !standalone); });
      return;
    }
    if (Notification.permission === "denied") {
      setState(false, "Notifications are blocked for MakonBook in the browser settings.");
      return;
    }
    registration.pushManager.getSubscription().then(function (sub) {
      setState(!!sub, sub ? "Notifications are on for this device." : "Notifications are off on this device.");
      var dismissed = Number(store("mb_push_card_dismissed") || 0) > Date.now();
      all("[data-push-card]").forEach(function (el) { el.hidden = !!sub || dismissed || Notification.permission === "denied"; });
    });
  }

  function turnOn() {
    return Notification.requestPermission().then(function (permission) {
      if (permission !== "granted") { refresh(); return null; }
      return fetch("/push/key/", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (data) {
        return registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(data.key) });
      }).then(function (sub) {
        return post("/push/subscribe/", sub.toJSON()).then(function () { return post("/push/test/"); });
      });
    }).then(refresh, function () { setState(false, "Could not turn notifications on. Try again."); });
  }

  function turnOff() {
    return registration.pushManager.getSubscription().then(function (sub) {
      if (!sub) return null;
      return post("/push/unsubscribe/", { endpoint: sub.endpoint }).then(function () { return sub.unsubscribe(); });
    }).then(refresh);
  }

  all("[data-push-toggle]").forEach(function (button) {
    button.addEventListener("click", function () {
      button.disabled = true;
      (button.dataset.on === "1" ? turnOff() : turnOn()).finally(function () { button.disabled = false; });
    });
  });
  all("[data-push-dismiss]").forEach(function (button) {
    button.addEventListener("click", function () {
      store("mb_push_card_dismissed", String(Date.now() + 30 * 864e5));
      all("[data-push-card]").forEach(function (el) { el.hidden = true; });
    });
  });

  if (!supportsSW) { refresh(); return; }
  navigator.serviceWorker.register("/sw.js", { scope: "/" }).then(function (reg) {
    registration = reg;
    return navigator.serviceWorker.ready;
  }).then(function (reg) { registration = reg; refresh(); }).catch(function () { setState(false, "Notifications are not available here."); });
})();
