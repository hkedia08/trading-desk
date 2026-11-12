/* Applied before first paint: theme (default dark, the desk look) and density (default compact). */
(function () {
  var root = document.documentElement;
  try {
    root.setAttribute("data-theme", localStorage.getItem("ts-theme") || "dark");
    root.setAttribute("data-density", localStorage.getItem("ts-density") || "compact");
  } catch (e) { root.setAttribute("data-density", "compact"); }
})();