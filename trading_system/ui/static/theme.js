(function () {
  try {
    var t = localStorage.getItem("ts-theme");
    if (!t) { t = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"; }
    document.documentElement.setAttribute("data-theme", t);
  } catch (e) { /* default dark */ }
})();
