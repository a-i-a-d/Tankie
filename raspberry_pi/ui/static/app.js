// Tankie Pi UI — tabs and bridge-state readout (issue #197).
// Plain browser JS, no build step. Served under the same Basic-auth login,
// so fetch() reuses the browser's credentials for this origin.
(function () {
  "use strict";

  var tabs = Array.prototype.slice.call(document.querySelectorAll("[role='tab']"));

  function selectTab(name) {
    tabs.forEach(function (tab) {
      var active = tab.getAttribute("data-tab") === name;
      tab.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll("[role='tabpanel']").forEach(function (panel) {
      panel.hidden = panel.id !== "panel-" + name;
    });
  }

  tabs.forEach(function (tab) {
    tab.addEventListener("click", function () {
      selectTab(tab.getAttribute("data-tab"));
    });
  });

  var output = document.getElementById("state-output");

  function refreshState() {
    output.textContent = "loading…";
    fetch("/api/state", { cache: "no-store" })
      .then(function (resp) {
        return resp.json().then(function (body) {
          return { ok: resp.ok, status: resp.status, body: body };
        });
      })
      .then(function (r) {
        output.textContent = r.ok
          ? JSON.stringify(r.body, null, 2)
          : "HTTP " + r.status + ": " + (r.body.error || "error");
      })
      .catch(function () {
        output.textContent = "could not reach the UI server";
      });
  }

  document.getElementById("state-refresh").addEventListener("click", refreshState);
  refreshState();
}());
