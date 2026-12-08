// runs in <head> so the page never flashes the wrong theme
try {
  if (localStorage.getItem("theme") === "dark") document.documentElement.dataset.theme = "dark";
} catch (e) {}
