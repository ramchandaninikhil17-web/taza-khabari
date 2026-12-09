(function () {
  var saved = localStorage.getItem("tk_theme");
  if (saved === "light" || saved === "dark") {
    document.documentElement.setAttribute("data-theme", saved);
  }
  window.toggleTkTheme = function () {
    var cur = document.documentElement.getAttribute("data-theme") || "dark";
    var next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("tk_theme", next);
  };
  window.toggleTkNav = function () {
    var nav = document.getElementById("tk-nav-links");
    if (nav) nav.classList.toggle("open");
  };
})();
