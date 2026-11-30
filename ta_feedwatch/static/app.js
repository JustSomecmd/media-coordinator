// Keeps the page up to date without reloading it, and keeps open sections open.
(function () {
  "use strict";
  var main = document.getElementById("live");
  if (!main) return;  // only the watcher's own page updates itself
  var busy = false;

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
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
})();
