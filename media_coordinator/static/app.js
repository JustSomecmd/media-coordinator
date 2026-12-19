// Keeps the page up to date without reloading it, and keeps open sections open.
(function () {
  "use strict";
  var main = document.getElementById("live");
  if (!main) return;  // only the watcher's own page updates itself
  var bar = document.getElementById("now");
  var busy = false;
  var lastRefresh = Date.now();
  var refreshTimer = null;

  function openSections() {
    var ids = [];
    main.querySelectorAll("details[open]").forEach(function (node) {
      if (node.id) ids.push(node.id);
    });
    return ids;
  }

  function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    lastRefresh = Date.now();
    var keep = openSections();
    fetch("partial", { cache: "no-store", credentials: "same-origin" })
      .then(function (response) {
        if (response.status === 401) { location.reload(); return null; }  // logged out: off to the log-in page
        return response.ok ? response.text() : null;
      })
      .then(function (html) {
        if (html === null) return;
        main.innerHTML = html;
        keep.forEach(function (id) {
          var node = document.getElementById(id);
          if (node) node.open = true;
        });
      })
      .catch(function () {})
      .then(function () { busy = false; });
  }

  // After the watcher changes something the page lists, refresh soon, but at most every 3 seconds.
  function refreshSoon() {
    if (refreshTimer) return;
    var wait = Math.max(0, 3000 - (Date.now() - lastRefresh));
    refreshTimer = setTimeout(function () { refreshTimer = null; refresh(); }, wait);
  }

  // Remember which sections were open across the reload a button causes.
  document.addEventListener("submit", function () {
    try { sessionStorage.setItem("open", JSON.stringify(openSections())); } catch (e) {}
  });
  try {
    JSON.parse(sessionStorage.getItem("open") || "[]").forEach(function (id) {
      var node = document.getElementById(id);
      if (node) node.open = true;
    });
  } catch (e) {}

  // A thumbnail YouTube won't give shows as an empty box, not a broken picture.
  document.addEventListener("error", function (event) {
    var node = event.target;
    if (node.tagName === "IMG" && node.closest(".thumb")) node.classList.add("missing");
  }, true);
  document.querySelectorAll(".thumb img").forEach(function (node) {
    if (node.complete && node.naturalWidth === 0) node.classList.add("missing");
  });

  setInterval(refresh, 10000);

  // -- The bar at the top: what the watcher is doing, sent by the watcher as it happens. --------
  if (!bar) return;
  var LOST_AFTER = 40000;  // the watcher sends at least every 15 s
  var offset = Number(bar.getAttribute("data-now")) - Date.now() / 1000;  // its clock minus ours
  var revision = bar.getAttribute("data-revision");
  var heard = Date.now();
  var source = null;
  var pollTimer = null;

  // The same wording as since_text and until_text in web.py.
  function since(seconds) {
    if (seconds < 2) return "just now";
    if (seconds < 60) return Math.floor(seconds) + " s ago";
    if (seconds < 3600) return Math.floor(seconds / 60) + " min ago";
    if (seconds < 86400) return Math.floor(seconds / 3600) + " h ago";
    return Math.floor(seconds / 86400) + " d ago";
  }

  function until(seconds) {
    if (seconds < 1) return "now";
    if (seconds < 60) return "in " + Math.ceil(seconds) + " s";
    if (seconds < 600) return "in " + Math.floor(seconds / 60) + " min " + Math.floor(seconds % 60) + " s";
    if (seconds < 3600) return "in " + Math.round(seconds / 60) + " min";
    return "in " + Math.floor(seconds / 3600) + " h " + Math.floor(seconds % 3600 / 60) + " min";
  }

  function tick() {
    if (Date.now() - heard > LOST_AFTER) {
      // A stream that stays open but brings nothing (a proxy holding it back): ask instead.
      if (source) { source.close(); source = null; startPolling(); }
      if (!bar.classList.contains("lost")) {
        bar.className = "now lost";
        bar.innerHTML = '<span class="dot" aria-hidden="true"></span><div class="now-text">' +
          '<div class="now-head">No word from the watcher</div>' +
          '<div class="now-sub">Trying to reach it again…</div></div>';
      }
      return;
    }
    var now = Date.now() / 1000 + offset;
    bar.querySelectorAll("[data-ago]").forEach(function (node) {
      node.textContent = since(now - Number(node.getAttribute("data-ago")));
    });
    bar.querySelectorAll("[data-until]").forEach(function (node) {
      node.textContent = until(Number(node.getAttribute("data-until")) - now);
    });
  }

  function show(state) {
    heard = Date.now();
    offset = state.now - Date.now() / 1000;
    bar.className = "now " + state.tone;
    bar.innerHTML = state.html;  // built and escaped by the watcher
    tick();
    if (String(state.revision) !== String(revision)) refreshSoon();
    revision = state.revision;
  }

  function poll() {
    if (document.hidden) return;
    fetch("now", { cache: "no-store", credentials: "same-origin" })
      .then(function (response) {
        if (response.status === 401) { location.reload(); return null; }
        return response.ok ? response.json() : null;
      })
      .then(function (state) { if (state) show(state); })
      .catch(function () {});
  }

  function startPolling() {
    if (pollTimer) return;
    poll();
    pollTimer = setInterval(poll, 3000);
  }

  function listen() {
    if (source || pollTimer) return;
    heard = Date.now();
    if (!window.EventSource) { startPolling(); return; }
    source = new EventSource("events");
    source.onmessage = function (event) {
      try { show(JSON.parse(event.data)); } catch (e) {}
    };
    source.onerror = function () {
      // While it reconnects by itself the state is CONNECTING. CLOSED means the watcher refused
      // (logged out, or too many pages open): ask every few seconds instead.
      if (source && source.readyState === EventSource.CLOSED) {
        source.close();
        source = null;
        startPolling();
      }
    };
  }

  function hush() {
    if (source) { source.close(); source = null; }
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { hush(); return; }
    listen();
    refresh();
  });
  window.addEventListener("pagehide", hush);

  setInterval(tick, 1000);
  listen();
})();

// 0.14.0: the restart page goes back to Settings once the coordinator answers again.
(function () {
  var note = document.getElementById("restarting");
  if (!note) return;
  var tries = 0;
  function again() {
    tries += 1;
    fetch("healthz", {cache: "no-store"}).then(function (r) {
      if (r.ok) { location.href = "settings"; } else { later(); }
    }).catch(later);
  }
  function later() {
    if (tries > 60) {
      note.textContent = "It hasn't come back after a minute and a half. Docker may not start it again on its own " +
        "(the compose file's restart setting); start it there.";
      return;
    }
    setTimeout(again, 1500);
  }
  setTimeout(again, 2500);
})();
