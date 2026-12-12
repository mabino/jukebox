// Light/dark theme, following binolabs.com: dark by default, light when the
// system prefers it, and a ◐ toggle that pins a choice in
// localStorage["binolabs-theme"]. Loaded synchronously in <head> (the CSP
// forbids inline scripts) so a pinned theme applies before the first paint.
(function () {
  var KEY = "binolabs-theme";
  var root = document.documentElement;
  var pinned = localStorage.getItem(KEY);
  if (pinned === "light" || pinned === "dark") root.setAttribute("data-theme", pinned);

  function systemDark() {
    return !window.matchMedia || window.matchMedia("(prefers-color-scheme: dark)").matches;
  }

  document.addEventListener("DOMContentLoaded", function () {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var effective = root.getAttribute("data-theme") || (systemDark() ? "dark" : "light");
      var next = effective === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      localStorage.setItem(KEY, next);
    });
  });

  // Follow the system live unless the person pinned a theme.
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
      if (!localStorage.getItem(KEY)) root.removeAttribute("data-theme");
    });
  }
})();
