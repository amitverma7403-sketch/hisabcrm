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
    const show = reveal.textContent === "Show";
    reveal.closest(".plastic").querySelectorAll("code[data-full]").forEach((code) => {
      code.textContent = show ? code.dataset.full : code.dataset.mask;
    });
    reveal.textContent = show ? "Hide" : "Show";
  }
});

// show fields only when needed, e.g. data-show="pay_type=emi"
function refresh() {
  document.querySelectorAll("form").forEach(unitRows);
  document.querySelectorAll("[data-show]").forEach((el) => {
    const [name, value] = el.dataset.show.split("=");
    const field = el.closest("form").elements[name];
    el.hidden = field.value !== value;
  });
}
document.addEventListener("change", refresh);

// several units in one go: one row of order ID / mobile / mail / card for every unit
function unitRows(form) {
  const box = form && form.querySelector("[data-units-box]");
  if (!box || !form.elements.units) return;
  const wanted = Math.min(Math.max(parseInt(form.elements.units.value, 10) || 1, 1), 50);
  const list = box.querySelector("[data-copies]");
  while (wanted > 1 && list.children.length < wanted) {
    const row = box.querySelector("template").content.firstElementChild.cloneNode(true);
    row.querySelector("legend").textContent = `Unit ${list.children.length + 1}`;
    list.appendChild(row);
  }
  [...list.children].forEach((row, i) => {
    const off = wanted <= 1 || i >= wanted;
    row.hidden = row.disabled = off;
    row.style.display = off ? "none" : "";
  });
  box.hidden = wanted <= 1;
  // with several units the single Order ID / mobile / mail boxes are replaced by the rows
  form.querySelectorAll("[data-single]").forEach((el) => {
    el.hidden = wanted > 1;
    el.querySelectorAll("input").forEach((input) => (input.disabled = wanted > 1));
  });
}
document.addEventListener("input", (event) => {
  if (event.target.matches("[name=units]")) unitRows(event.target.form);
});
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-same]");
  if (!button) return;
  const rows = [...button.closest("[data-units-box]").querySelectorAll(".copy-row")].filter((row) => !row.disabled);
  const names = button.dataset.same === "all" ? ["copy_ref", "copy_mobile", "copy_email", "copy_card"] : [button.dataset.same];
  if (names.includes("copy_card")) names.push("copy_last4", "copy_cardref");
  names.forEach((name) => rows.slice(1).forEach((row) => (row.querySelector(`[name=${name}]`).value = rows[0].querySelector(`[name=${name}]`).value)));
  rows.forEach(otherCard);
});
// a unit that uses a card which is not saved asks for its last 4 digits and name
function otherCard(row) {
  const extra = row.querySelector(".other-card");
  if (extra) extra.hidden = row.querySelector("[name=copy_card]").value !== "other";
}
document.addEventListener("change", (event) => {
  if (event.target.matches("[name=copy_card]")) otherCard(event.target.closest(".copy-row"));
});

// back arrow in the header of inner pages (phone)
document.addEventListener("click", (event) => {
  if (!event.target.closest("[data-back]")) return;
  if (history.length > 1) history.back(); else location.href = "/";
});

// Download PDF box: custom dates only when "Choose dates" is picked
document.addEventListener("change", (event) => {
  if (!event.target.matches("[data-range]")) return;
  event.target.form.querySelector("[data-range-dates]").hidden = event.target.value !== "custom";
});

// GST starts as With GST for laptops and Without GST for everything else, until you change it yourself
document.addEventListener("change", (event) => {
  const gst = event.target.form && event.target.form.querySelector("[data-gst]");
  if (event.target === gst) gst.dataset.touched = "1";
  else if (gst && event.target.name === "category" && !gst.dataset.touched) gst.value = event.target.value === "laptop" ? "with" : "without";
});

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
  if (form.method === "get") {
    event.preventDefault();
    return visit(new URL(form.getAttribute("action"), location.href) + "?" + new URLSearchParams(new FormData(form)));
  }
  if ("nosave" in form.dataset) return;
  const values = {};
  new FormData(form).forEach((value, key) => { if (!SKIP.includes(key) && typeof value === "string") values[key] = value; });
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
  if (row && !event.target.closest("a,button,form,input,label,.tick")) visit(row.dataset.href);
});

// ---- switch pages without reloading ----
const pages = new Map(); // address -> page already fetched (memory only)
const pending = new Map(); // address -> request still on its way
let typed = false;
let latest = 0;

const cacheable = (url) => !new URL(url, location.href).pathname.startsWith("/cards");
const busy = (on) => document.body.classList.toggle("loading", on);

async function download(url) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 20000);
  try {
    const response = await fetch(url, { credentials: "same-origin", signal: abort.signal });
    const type = response.headers.get("content-type") || "";
    if (!response.ok || !type.includes("text/html") || new URL(response.url).pathname === "/login") throw new Error();
    const page = { html: await response.text(), url: response.url, at: Date.now() };
    if (cacheable(url)) pages.set(url, page);
    return page;
  } finally {
    clearTimeout(timer);
  }
}

// one request per address, even if hover, touch and click all ask for it
function fetchPage(url) {
  if (!pending.has(url)) pending.set(url, download(url).finally(() => pending.delete(url)));
  return pending.get(url);
}

// which styles and script this tab started with (the script tag leaves the page after the first soft switch)
const assets = (doc) => [...doc.querySelectorAll('link[rel=stylesheet], script[src*="/app.js"]')].map((tag) => tag.getAttribute("href") || tag.getAttribute("src")).join("|");
const loadedAssets = assets(document);

function render(page) {
  stopScanner();
  const next = new DOMParser().parseFromString(page.html, "text/html");
  if (assets(next) !== loadedAssets) return void (location.href = page.url); // the site was updated: load the new styles too
  next.querySelectorAll("script").forEach((script) => script.remove());
  const side = document.querySelector(".side");
  const sideScroll = side ? side.scrollTop : 0;
  document.title = next.title;
  document.body.innerHTML = next.body.innerHTML;
  if (document.querySelector(".side")) document.querySelector(".side").scrollTop = sideScroll;
  typed = false;
  refresh();
}

async function visit(target, push = true) {
  stopScanner();
  const url = new URL(target, location.href).href;
  const mine = ++latest;
  const known = pages.get(url);
  if (push) history.pushState({}, "", url);
  if (known) {
    render(known); // show at once, then check for newer data
    busy(false);
    if (push) scrollTo(0, 0);
    if (Date.now() - known.at < 5000) return;
  } else busy(true);
  try {
    const fresh = await fetchPage(url);
    if (mine !== latest) return;
    busy(false);
    if (fresh.url !== url) history.replaceState({}, "", fresh.url);
    if (!known) {
      render(fresh);
      if (push) scrollTo(0, 0);
    } else if (fresh.html !== known.html && !typed && !document.querySelector("dialog[open], .scanner")) render(fresh);
  } catch (e) {
    if (mine === latest) location.href = url;
  }
}

// fetch the menu pages quietly, one at a time, so the first tap is instant
async function preload() {
  const links = [...document.querySelectorAll(".side nav a, .tabbar a, .seg a")];
  for (const url of new Set(links.map((a) => a.href))) {
    if (/\.(xlsx|db)$/.test(url) || !cacheable(url) || url === location.href || pages.has(url)) continue;
    await fetchPage(url).catch(() => {});
  }
}
addEventListener("load", () => setTimeout(preload, 300));

// show that a form is being saved, and ignore a second tap
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (event.defaultPrevented || form.method !== "post") return;
  if (form.dataset.sent) return event.preventDefault();
  form.dataset.sent = "1";
  busy(true);
});
addEventListener("pageshow", () => {
  busy(false);
  document.querySelectorAll("form[data-sent]").forEach((form) => delete form.dataset.sent);
});

function softLink(event) {
  const link = event.target.closest("a[href]");
  if (!link || link.origin !== location.origin || link.target || link.hasAttribute("download")) return null;
  if (/\.(xlsx|db|zip)$|^\/(login|static)/.test(link.pathname) || link.getAttribute("href").startsWith("#")) return null;
  return link;
}

document.addEventListener("click", (event) => {
  if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.defaultPrevented) return;
  const link = softLink(event);
  if (!link) return;
  event.preventDefault();
  visit(link.href);
});

// start fetching as soon as a finger or mouse is on a link
function warm(event) {
  const link = softLink(event);
  if (!link || !cacheable(link.href)) return;
  const known = pages.get(link.href);
  if (!known || Date.now() - known.at > 5000) fetchPage(link.href).catch(() => {});
}
document.addEventListener("touchstart", warm, { passive: true });
document.addEventListener("mouseover", warm);
document.addEventListener("input", () => (typed = true));
addEventListener("popstate", () => visit(location.href, false));

// ---- bulk sell, card matching ----
document.addEventListener("change", (event) => {
  if (event.target.matches("[data-check-all]")) {
    document.querySelectorAll("[data-pick]").forEach((box) => (box.checked = event.target.checked));
  }
  if (event.target.matches("[data-pick]")) {
    document.querySelectorAll(`[data-pick][value="${event.target.value}"]`).forEach((box) => (box.checked = event.target.checked));
  }
  if (event.target.matches("[data-pick], [data-check-all]")) {
    const count = new Set([...document.querySelectorAll("[data-pick]:checked")].map((box) => box.value)).size;
    document.querySelector("[data-picked]").textContent = `${count} selected`;
    document.querySelectorAll("[data-bulk-button]").forEach((button) => (button.disabled = !count));
  }
});

document.addEventListener("input", (event) => {
  const field = event.target;
  if (field.matches("[data-same-rate]")) document.querySelectorAll("[data-rate]").forEach((rate) => (rate.value = field.value));
  if (field.matches("[data-same-rate], [data-rate]")) {
    const total = [...document.querySelectorAll("[data-rate]")].reduce((sum, rate) => sum + (parseFloat(rate.value.replace(/,/g, "")) || 0), 0);
    document.querySelector("[data-total]").textContent = "₹" + total.toLocaleString("en-IN");
  }
  // typing the last 4 digits of a saved card selects that card
  if (field.matches("[data-match-card]") && field.value.length === 4) {
    const saved = field.form.querySelectorAll(`input[name="card_id"][data-last4="${CSS.escape(field.value)}"]`);
    if (saved.length === 1) {
      saved[0].checked = true;
      refresh();
      saved[0].nextElementSibling.scrollIntoView({ block: "center" });
    }
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches("[data-filter]")) event.preventDefault();
});

// ---- duplicate from the list ----
document.addEventListener("click", (event) => {
  const open = event.target.closest("[data-duplicate]");
  if (open) {
    const dialog = document.getElementById("duplicate");
    const form = dialog.querySelector("form");
    form.reset();
    delete form.dataset.sent;
    form.setAttribute("action", open.dataset.duplicate);
    dialog.querySelector("[data-duplicate-name]").textContent = open.dataset.name;
    dialog.querySelector("[data-copies]").textContent = "";
    copyRows(dialog);
    dialog.showModal();
  }
  const showing = event.target.closest("[data-show-dialog]");
  if (showing) document.getElementById(showing.dataset.showDialog).showModal();
  if (event.target.closest("[data-close]")) event.target.closest("dialog").close();

  // delete one order from its row, or all ticked orders, after a confirm pop-up
  const one = event.target.closest("[data-delete]");
  const many = event.target.closest("[data-delete-selected]");
  if (one || many) {
    const dialog = document.getElementById("delete-dialog");
    const form = dialog.querySelector("form");
    const ids = form.querySelector("[data-ids]");
    ids.textContent = "";
    delete form.dataset.sent;
    if (one) {
      form.setAttribute("action", one.dataset.delete);
      dialog.querySelector("h2").textContent = "Delete order?";
      dialog.querySelector("[data-delete-text]").textContent = one.dataset.name;
    } else {
      const picked = [...new Set([...document.querySelectorAll("[data-pick]:checked")].map((box) => box.value))];
      if (!picked.length) return;
      picked.forEach((value) => {
        const input = document.createElement("input");
        input.type = "hidden"; input.name = "id"; input.value = value;
        ids.appendChild(input);
      });
      form.setAttribute("action", "/orders/bulk-delete");
      dialog.querySelector("h2").textContent = `Delete ${picked.length} order(s)?`;
      dialog.querySelector("[data-delete-text]").textContent = "All selected orders will be deleted.";
    }
    dialog.showModal();
  }
});

// one row of order ID / mobile / mail / card for every copy
function copyRows(dialog) {
  const list = dialog.querySelector("[data-copies]");
  const wanted = Math.min(Math.max(parseInt(dialog.querySelector("[name=copies]").value, 10) || 0, 0), 50);
  if (!wanted) return; // box is empty while typing: keep what is there
  while (list.children.length < wanted) {
    const row = dialog.querySelector("template").content.firstElementChild.cloneNode(true);
    row.querySelector("legend").textContent = `Copy ${list.children.length + 1}`;
    list.appendChild(row);
  }
  // hide extra rows instead of deleting, so typed values are not lost
  [...list.children].forEach((row, i) => { row.hidden = row.disabled = i >= wanted; row.style.display = i >= wanted ? "none" : ""; });
}
document.addEventListener("input", (event) => {
  if (event.target.matches("#duplicate [name=copies]")) copyRows(event.target.closest("dialog"));
});

// pasting many lines (an Excel column or block) fills the rows below
document.addEventListener("paste", (event) => {
  const box = event.target;
  if (!box.matches(".copy-row input")) return;
  const lines = event.clipboardData.getData("text").replace(/\r/g, "").replace(/\n+$/, "").split("\n");
  if (lines.length < 2 && !lines[0].includes("\t")) return;
  event.preventDefault();
  const names = ["copy_ref", "copy_mobile", "copy_email"];
  const first = names.indexOf(box.name);
  const rows = [...box.closest("[data-copies]").children].filter((row) => !row.disabled);
  const start = rows.indexOf(box.closest(".copy-row"));
  lines.forEach((line, i) => {
    if (!rows[start + i]) return;
    line.split("\t").forEach((value, j) => {
      if (names[first + j]) rows[start + i].querySelector(`[name=${names[first + j]}]`).value = value.trim();
    });
  });
});

// ---- shrink bill photos before upload (phone photos are very large) ----
document.addEventListener("change", async (event) => {
  const input = event.target;
  if (!input.matches('input[type=file][name="bill"]') || !window.DataTransfer) return;
  const form = input.form;
  const buttons = [...form.querySelectorAll("button:not([type=button])")];
  buttons.forEach((b) => (b.disabled = true));
  try {
    const out = new DataTransfer();
    for (const file of input.files) out.items.add(await shrink(file));
    input.files = out.files;
  } catch (e) {
  } finally {
    buttons.forEach((b) => (b.disabled = false));
  }
});

async function shrink(file) {
  if (!file.type.startsWith("image/") || file.size < 900000) return file;
  const image = await createImageBitmap(file);
  const scale = Math.min(1, 2000 / Math.max(image.width, image.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(image.width * scale);
  canvas.height = Math.round(image.height * scale);
  canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise((done) => canvas.toBlob(done, "image/jpeg", 0.82));
  return new File([blob], file.name.replace(/\.\w+$/, "") + ".jpg", { type: "image/jpeg" });
}

// Pro plan payment: asks the server for a Razorpay order, opens Razorpay, then confirms the payment
document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-pay]");
  if (!button) return;
  const note = document.querySelector("[data-pay-note]");
  const say = (text) => { if (note) note.textContent = text; };
  const post = (url, data) => fetch(url, { method: "POST", body: data, credentials: "same-origin" }).then(async (r) => ({ ok: r.ok, body: await r.json().catch(() => ({})) }));
  button.disabled = true;
  say("Opening payment...");
  try {
    const first = new FormData();
    first.append("csrf", button.dataset.csrf);
    const made = await post(button.dataset.order, first);
    if (!made.ok) throw new Error(made.body.error || "Could not start the payment");
    if (!window.Razorpay) {
      await new Promise((resolve, reject) => {
        const tag = document.createElement("script");
        tag.src = "https://checkout.razorpay.com/v1/checkout.js";
        tag.onload = resolve;
        tag.onerror = () => reject(new Error("Could not load the payment window. Check your internet."));
        document.head.appendChild(tag);
      });
    }
    const order = made.body;
    new window.Razorpay({
      key: order.key, order_id: order.order_id, amount: order.amount, currency: "INR", name: order.name,
      prefill: { email: order.email },
      modal: { ondismiss: () => { button.disabled = false; say(""); } },
      handler: async (paid) => {
        say("Confirming payment...");
        const data = new FormData();
        data.append("csrf", button.dataset.csrf);
        Object.entries(paid).forEach(([key, value]) => data.append(key, value));
        const done = await post(button.dataset.verify, data);
        if (done.ok) location.href = "/billing?msg=" + encodeURIComponent("Payment done. Pro is on.");
        else { say(done.body.error || "Could not confirm the payment"); button.disabled = false; }
      },
    }).open();
  } catch (error) {
    say(error.message);
    button.disabled = false;
  }
});

// real-user check on the Google sign-in button: what the page saw of the visitor (never what they typed)
const seen = { t0: Date.now(), points: new Set(), touch: 0, keys: 0, scroll: 0, fake: 0 };
const watch = (name, work) => addEventListener(name, (event) => (event.isTrusted ? work(event) : seen.fake++), { passive: true, capture: true });
watch("mousemove", (e) => seen.points.add(Math.round(e.clientX / 25) + "," + Math.round(e.clientY / 25)));
watch("touchstart", () => seen.touch++);
watch("touchmove", () => seen.touch++);
watch("keydown", () => seen.keys++);
watch("scroll", () => seen.scroll++);
document.addEventListener("submit", async (event) => {
  const form = event.target.closest("form[data-human]");
  if (!form) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  const message = document.querySelector("[data-human-note]") || form.appendChild(Object.assign(document.createElement("small"), { className: "note" }));
  message.textContent = "Checking...";
  try {
    const answer = await fetch("/human", {
      method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin",
      body: JSON.stringify({ ms: Date.now() - seen.t0, moves: seen.points.size, touch: seen.touch, keys: seen.keys, scroll: seen.scroll, fake: seen.fake }),
    });
    const data = await answer.json();
    if (!answer.ok) throw new Error(data.error || "Please try again");
    form.querySelector("[name=human]").value = data.token;
    form.submit();
  } catch (error) {
    message.textContent = error.message;
    delete form.dataset.sent;
    busy(false);
  }
}, true);
