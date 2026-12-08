// copy buttons (card number, IMEI, mobile)
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const box = document.createElement("textarea");
  box.value = text;
  document.body.appendChild(box);
  box.select();
  const ok = document.execCommand("copy");
  box.remove();
  return ok ? Promise.resolve() : Promise.reject();
}

document.addEventListener("click", (event) => {
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    const label = copy.textContent;
    copyText(copy.dataset.copy)
      .then(() => (copy.textContent = "Copied ✓"))
      .catch(() => (copy.textContent = "Copy failed"))
      .finally(() => setTimeout(() => (copy.textContent = label), 1500));
  }
  const reveal = event.target.closest("[data-reveal]");
  if (reveal) {
    const code = reveal.closest(".plastic").querySelector("code");
    const show = reveal.textContent === "Show";
    code.textContent = show ? code.dataset.full : code.dataset.mask;
    reveal.textContent = show ? "Hide" : "Show";
  }
});

// show fields only when needed, e.g. data-show="pay_type=emi"
function refresh() {
  document.querySelectorAll("[data-show]").forEach((el) => {
    const [name, value] = el.dataset.show.split("=");
    const field = el.closest("form").elements[name];
    el.hidden = field.value !== value;
  });
}
document.addEventListener("change", refresh);

// search box on the udhaar list
document.addEventListener("input", (event) => {
  if (!event.target.matches("[data-filter]")) return;
  const text = event.target.value.toLowerCase();
  document.querySelectorAll("[data-row]").forEach((row) => (row.hidden = !row.textContent.toLowerCase().includes(text)));
});

// keep typed values if the server rejects a form (passwords and card numbers are never kept)
const SKIP = ["csrf", "password", "old", "number"];
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) return event.preventDefault();
  if (form.method !== "post" || "nosave" in form.dataset) return;
  const values = {};
  new FormData(form).forEach((value, key) => { if (!SKIP.includes(key)) values[key] = value; });
  try {
    sessionStorage.setItem("lastForm", JSON.stringify({ path: location.pathname, action: form.getAttribute("action"), values }));
  } catch (e) {}
});

try {
  const saved = JSON.parse(sessionStorage.getItem("lastForm"));
  sessionStorage.removeItem("lastForm");
  if (saved && saved.path === location.pathname && new URLSearchParams(location.search).has("err")) {
    const form = document.querySelector(`form[action="${saved.action}"]`);
    if (form) {
      for (const [name, value] of Object.entries(saved.values)) {
        const field = form.elements[name];
        if (!field) continue;
        if (field.type === "checkbox") field.checked = true;
        else field.value = value;
      }
      const details = form.closest("details");
      if (details) details.open = true;
    }
  }
} catch (e) {}

refresh();

// light / dark switch
document.addEventListener("click", (event) => {
  if (event.target.closest("[data-theme-toggle]")) {
    const dark = document.documentElement.dataset.theme !== "dark";
    document.documentElement.dataset.theme = dark ? "dark" : "";
    try { localStorage.setItem("theme", dark ? "dark" : "light"); } catch (e) {}
  }
  const row = event.target.closest("tr[data-href]");
  if (row && !event.target.closest("a,button,form")) location.href = row.dataset.href;
});
