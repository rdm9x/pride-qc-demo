/* Утренний обход — контроль качества ПРАЙД */
"use strict";

const $ = (sel, root) => (root || document).querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const tg = window.Telegram && window.Telegram.WebApp;
if (tg) { try { tg.ready(); tg.expand(); } catch (e) { /* не в Telegram */ } }

async function api(path, opts = {}) {
  opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers);
  if (tg && tg.initData) opts.headers["X-Telegram-Init-Data"] = tg.initData;
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.text()) || r.statusText);
  return r.json();
}

function toast(msg, ms = 2600) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("show"), ms);
}

// ---------- состояние ----------

let CL = null;        // checklist config
let EMPLOYEES = [];
const todayISO = new Date().toISOString().slice(0, 10);
const draftKey = "qc_draft_v3_" + todayISO;
let state = { date: todayISO, answers: {} };
let submitted = false;

function loadDraft() {
  try {
    const raw = localStorage.getItem(draftKey);
    if (raw) state = JSON.parse(raw);
  } catch (e) { /* повреждённый черновик игнорируем */ }
}
function saveDraft() {
  try {
    localStorage.setItem(draftKey, JSON.stringify(state));
  } catch (e) {
    try { // не влезли фото — сохраняем без них, данные остаются в памяти
      const slim = JSON.parse(JSON.stringify(state));
      Object.values(slim.answers).forEach((a) =>
        (a.violations || []).forEach((v) => { v.photos = []; }));
      localStorage.setItem(draftKey, JSON.stringify(slim));
    } catch (e2) { /* ладно */ }
  }
}

const keyOf = (ws, check) => ws + ":" + check;
// пункты с "days" показываются только в указанные дни недели (1=пн … 7=вс)
const isoWeekday = () => { const d = new Date().getDay(); return d === 0 ? 7 : d; };
const checksFor = (ws) => ws.checks.filter((c) => !c.days || c.days.includes(isoWeekday()));
const totalChecks = () => CL.workshops.reduce((s, w) => s + checksFor(w).length, 0);
const answeredCount = () => Object.keys(state.answers).length;
// сумма антикоинов: пункт может переопределить дефолт кода нарушения
const coinsOf = (check, code) => check.anticoins ?? CL.violations[code].anticoins;
const entryCoins = (check, v) => coinsOf(check, v.code) * (v.qty || 1);
const isShopWide = (check) => (check.scope || "person") === "workshop";

// ---------- обход: рендер ----------

function renderRound() {
  const main = $("#round-view");
  main.innerHTML = "";
  for (const ws of CL.workshops) {
    const checks = checksFor(ws);
    const answered = checks.filter((c) => state.answers[keyOf(ws.code, c.id)]).length;
    const fails = checks.reduce((n, c) => {
      const a = state.answers[keyOf(ws.code, c.id)];
      return n + (a && !a.ok ? a.violations.length : 0);
    }, 0);
    const complete = answered === checks.length;
    const card = document.createElement("section");
    card.className = "ws-card" + (complete && !card._userOpened ? " collapsed" : "");
    card.dataset.ws = ws.code;
    const stateHtml = complete
      ? (fails ? `<span class="flag">✗ ${fails}</span><span>готово</span>` : `<span class="done">✓ чисто</span>`)
      : `<span>${answered} из ${checks.length}</span>`;
    card.innerHTML = `
      <button class="ws-head" type="button">
        <span>${esc(ws.name)}</span>
        <span class="ws-state">${stateHtml}</span>
      </button>
      <div class="ws-body"></div>`;
    const body = $(".ws-body", card);
    for (const check of checks) {
      const a = state.answers[keyOf(ws.code, check.id)];
      const row = document.createElement("div");
      row.className = "check";
      const shopMark = isShopWide(check) ? " · весь цех, каждому" : "";
      const badge = a && !a.ok
        ? `<div class="check-badge">${a.violations.length} наруш. · −${a.violations.reduce((s, v) => s + entryCoins(check, v), 0)} антикоин.${shopMark}</div>`
        : "";
      row.innerHTML = `
        <div class="check-text">
          <div class="check-title">${esc(check.title)}${isShopWide(check) ? ' <span class="shop-chip">👥 весь цех</span>' : ""}</div>
          <div class="check-hint">${esc(check.hint)}</div>
          ${badge}
        </div>
        <div class="check-actions">
          <button class="btn-mark ok ${a && a.ok ? "on" : ""}" type="button" aria-label="ок">✓</button>
          <button class="btn-mark fail ${a && !a.ok ? "on" : ""}" type="button" aria-label="нарушение">✗</button>
        </div>`;
      $(".btn-mark.ok", row).onclick = () => {
        state.answers[keyOf(ws.code, check.id)] = { ok: true };
        saveDraft(); renderRound();
      };
      $(".btn-mark.fail", row).onclick = () => openSheet(ws, check);
      body.appendChild(row);
    }
    $(".ws-head", card).onclick = () => card.classList.toggle("collapsed");
    main.appendChild(card);
  }
  const done = answeredCount();
  $("#progress-num").textContent = `${done} из ${totalChecks()}`;
  $("#progress-fill").style.width = (100 * done / totalChecks()) + "%";
  $("#finish-btn").disabled = done < totalChecks() || submitted;
}

// ---------- шторка нарушения ----------

let sheetCtx = null; // {ws, check, entries, form}

function openSheet(ws, check) {
  const existing = state.answers[keyOf(ws.code, check.id)];
  sheetCtx = {
    ws, check,
    entries: existing && !existing.ok ? JSON.parse(JSON.stringify(existing.violations)) : [],
    form: { code: check.violations[0], employee_id: null, employee_name: "", qty: 1, comment: "", photos: [] },
  };
  renderSheet();
  $("#sheet-back").classList.add("open");
}

function closeSheet() { $("#sheet-back").classList.remove("open"); sheetCtx = null; }

function renderSheet() {
  const { ws, check, entries, form } = sheetCtx;
  const root = $("#sheet-inner");
  const shopWide = isShopWide(check);
  const qty = check.units ? Math.max(1, Math.min(form.qty || 1, check.units.count)) : 1;
  form.qty = qty;
  const segBtns = check.violations.map((code) => {
    const v = CL.violations[code];
    return `<button class="seg-btn ${form.code === code ? "on" : ""}" data-code="${code}" type="button">
      <span>${esc(v.label)}</span><span class="coins">−${coinsOf(check, code) * qty}${shopWide ? " каждому" : ""}</span></button>`;
  }).join("");
  const unitsBlock = check.units ? `
    <div class="fld"><span>Не в порядке (из ${check.units.count} ${esc(check.units.noun)})</span>
      <div class="stepper">
        <button type="button" id="qty-minus" ${qty <= 1 ? "disabled" : ""}>−</button>
        <span class="qty-val">${qty} из ${check.units.count}</span>
        <button type="button" id="qty-plus" ${qty >= check.units.count ? "disabled" : ""}>+</button>
      </div>
    </div>` : "";
  const thumbs = form.photos.map((p, i) =>
    `<img class="photo-thumb" src="data:image/jpeg;base64,${p.data}" data-i="${i}" title="убрать" alt="фото">`).join("");
  const entriesHtml = entries.map((v, i) => `
    <div class="entry">
      <span>${esc(CL.violations[v.code].label)}${check.units ? ` · ${v.qty || 1} из ${check.units.count}` : ""}${shopWide ? " · весь цех" : (v.employee_name ? " · " + esc(v.employee_name) : "")}${v.photos.length ? " · 📷" + v.photos.length : ""}</span>
      <button class="x" data-i="${i}" type="button">✕</button>
    </div>`).join("");
  const empBlock = shopWide
    ? `<div class="shop-wide-note">👥 Ответственность всего цеха — антикоины получит каждый${ws.roster_size ? ` из ${ws.roster_size} сотрудников` : " сотрудник"} цеха</div>`
    : `<div class="fld"><span>Сотрудник${CL.violations[form.code].target === "head" ? " (руководитель цеха)" : ""}</span>
      <div class="emp-box">
        <input type="text" id="emp-input" placeholder="Начните вводить фамилию…" autocomplete="off"
               value="${esc(form.employee_name)}">
        <div class="emp-list" id="emp-list"></div>
      </div>
    </div>`;
  root.innerHTML = `
    <div>
      <h2>${esc(check.title)} — нарушение</h2>
      <div class="sub">${esc(ws.name)} · ${esc(check.hint)}</div>
    </div>
    <div class="seg">${segBtns}</div>
    ${unitsBlock}
    ${empBlock}
    <label class="fld">Комментарий
      <textarea id="v-comment" placeholder="например: опоздание 10:23">${esc(form.comment)}</textarea>
    </label>
    <div class="fld">Фото
      <div class="photo-row">${thumbs}
        <button class="photo-add" type="button" id="photo-add">+</button>
        <input type="file" id="photo-input" accept="image/*" capture="environment" multiple hidden>
      </div>
    </div>
    ${entries.length ? `<div class="entry-list">${entriesHtml}</div>` : ""}
    ${check.multi ? `<button class="link-btn" id="add-more" type="button">+ Добавить и внести ещё одно</button>` : ""}
    <div class="sheet-actions">
      <button class="btn-primary" id="sheet-save" type="button">Сохранить</button>
      <button class="btn-secondary" id="sheet-cancel" type="button">Отмена</button>
    </div>`;

  root.querySelectorAll(".seg-btn").forEach((b) => {
    b.onclick = () => { form.code = b.dataset.code; renderSheet(); };
  });

  const qMinus = $("#qty-minus", root), qPlus = $("#qty-plus", root);
  if (qMinus) qMinus.onclick = () => { form.qty = Math.max(1, form.qty - 1); renderSheet(); };
  if (qPlus) qPlus.onclick = () => { form.qty = Math.min(check.units.count, form.qty + 1); renderSheet(); };

  // выбор сотрудника (нет в режиме «весь цех»)
  const empInput = $("#emp-input", root);
  const empList = $("#emp-list", root);
  const showEmp = (resetSelection) => {
    if (!empInput) return;
    const q = empInput.value.trim().toLowerCase();
    if (resetSelection) form.employee_id = null; // текст изменили — выбор недействителен
    const inWs = (e) => ws.dept_id && (e.departments || []).includes(ws.dept_id) ? 0 : 1;
    const found = EMPLOYEES.filter((e) =>
      !q || e.name.toLowerCase().includes(q) || e.position.toLowerCase().includes(q))
      .sort((a, b) => inWs(a) - inWs(b))  // сотрудники этого цеха — первыми
      .slice(0, 30);
    empList.innerHTML = found.map((e) =>
      `<div class="emp-item" data-id="${e.id}" data-name="${esc(e.name)}">${esc(e.name)}
         ${e.position ? `<div class="pos">${esc(e.position)}</div>` : ""}</div>`).join("") ||
      `<div class="emp-item">никого не нашли</div>`;
    empList.classList.add("open");
    empList.querySelectorAll(".emp-item[data-id]").forEach((it) => {
      it.onclick = () => {
        form.employee_id = Number(it.dataset.id);
        form.employee_name = it.dataset.name;
        empInput.value = it.dataset.name;
        empList.classList.remove("open");
      };
    });
  };
  if (empInput) {
    empInput.oninput = () => showEmp(true);
    empInput.onfocus = () => showEmp(false);
    empInput.onblur = () => setTimeout(() => empList.classList.remove("open"), 200);
  }

  $("#v-comment", root).oninput = (e) => { form.comment = e.target.value; };

  $("#photo-add", root).onclick = () => $("#photo-input", root).click();
  $("#photo-input", root).onchange = async (e) => {
    for (const file of e.target.files) {
      try { form.photos.push(await resizePhoto(file)); }
      catch (err) { toast("Не удалось обработать фото"); }
    }
    renderSheet();
  };
  root.querySelectorAll(".photo-thumb").forEach((img) => {
    img.onclick = () => { form.photos.splice(Number(img.dataset.i), 1); renderSheet(); };
  });
  root.querySelectorAll(".entry .x").forEach((b) => {
    b.onclick = () => { entries.splice(Number(b.dataset.i), 1); renderSheet(); };
  });

  const commitForm = () => {
    if (!form.code) return false;
    if (shopWide) { form.employee_id = null; form.employee_name = ""; }
    else if (!form.employee_id) {
      // ответственный обязателен всегда: отсутствующим (отпуск/болезнь) штраф не уйдёт
      toast("Укажите сотрудника"); return false;
    }
    entries.push(JSON.parse(JSON.stringify(form)));
    sheetCtx.form = { code: check.violations[0], employee_id: null, employee_name: "", qty: 1, comment: "", photos: [] };
    return true;
  };
  const formTouched = () =>
    form.employee_id || form.comment.trim() || form.photos.length || entries.length === 0;

  const addMore = $("#add-more", root);
  if (addMore) addMore.onclick = () => { if (commitForm()) renderSheet(); };

  $("#sheet-save", root).onclick = () => {
    if (formTouched() && !commitForm()) return;
    if (!entries.length) { toast("Добавьте хотя бы одно нарушение или нажмите ✓"); return; }
    state.answers[keyOf(ws.code, check.id)] = { ok: false, violations: entries };
    saveDraft(); closeSheet(); renderRound();
  };
  $("#sheet-cancel", root).onclick = closeSheet;
}

function resizePhoto(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const k = Math.min(1, 1280 / Math.max(img.width, img.height));
      const cv = document.createElement("canvas");
      cv.width = Math.round(img.width * k);
      cv.height = Math.round(img.height * k);
      cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
      const data = cv.toDataURL("image/jpeg", 0.78).split(",")[1];
      URL.revokeObjectURL(img.src);
      resolve({ name: (file.name || "photo.jpg").replace(/[^\w.\-]+/g, "_"), data });
    };
    img.onerror = reject;
    img.src = URL.createObjectURL(file);
  });
}

// ---------- итог и отправка ----------

function openSummary() {
  const groups = [];
  let totalCoins = 0, totalFails = 0;
  for (const ws of CL.workshops) {
    const rows = [];
    for (const check of checksFor(ws)) {
      const a = state.answers[keyOf(ws.code, check.id)];
      if (a && !a.ok) for (const v of a.violations) {
        const spec = CL.violations[v.code];
        const coins = entryCoins(check, v);
        const who = isShopWide(check) ? "весь цех" : v.employee_name;
        const qtyMark = check.units ? ` (${v.qty || 1} из ${check.units.count})` : "";
        const shopTotal = isShopWide(check) && ws.roster_size ? coins * ws.roster_size : coins;
        const coinsMark = isShopWide(check)
          ? `−${coins} каждому${ws.roster_size ? ` (${ws.roster_size} чел = −${shopTotal})` : ""}`
          : `−${coins}`;
        rows.push(`<div class="sum-row"><span>${esc(spec.label)}${qtyMark}${who ? " · " + esc(who) : ""}</span><span class="c">${coinsMark}</span></div>`);
        totalCoins += shopTotal; totalFails += 1;
      }
    }
    if (rows.length) groups.push(`<div class="sum-ws">${esc(ws.name)}</div>` + rows.join(""));
  }
  const root = $("#sheet-inner");
  root.innerHTML = `
    <div><h2>Итог обхода · ${state.date}</h2>
      <div class="sub">Проверено пунктов: ${answeredCount()} из ${totalChecks()}</div></div>
    ${totalFails
      ? `<div class="sum-group">${groups.join("")}</div>
         <div class="sum-total"><span>Всего: ${totalFails} наруш.</span><span class="c">−${totalCoins} антикоинов</span></div>`
      : `<div class="all-clear">✓ Все цехи чистые — нарушений нет</div>`}
    <div class="sheet-actions">
      <button class="btn-primary" id="send-btn" type="button">Отправить</button>
      <button class="btn-secondary" id="sheet-cancel" type="button">Назад</button>
    </div>`;
  $("#sheet-cancel", root).onclick = closeSheet;
  $("#send-btn", root).onclick = submitRound;
  $("#sheet-back").classList.add("open");
}

async function submitRound() {
  const btn = $("#send-btn");
  btn.disabled = true; btn.textContent = "Отправка…";
  const results = [];
  for (const ws of CL.workshops) for (const check of checksFor(ws)) {
    const a = state.answers[keyOf(ws.code, check.id)];
    if (!a) continue;
    results.push({
      workshop: ws.code, check_id: check.id, ok: a.ok,
      violations: a.ok ? [] : a.violations.map((v) => ({
        code: v.code, employee_id: v.employee_id, qty: v.qty || 1,
        comment: v.comment, photos: v.photos,
      })),
    });
  }
  try {
    const resp = await api("/api/round", {
      method: "POST",
      body: JSON.stringify({ date: state.date, source: "morning_round", results }),
    });
    const bitrixErrors = (resp.errors || []).length;
    const pridecoinErrors = (resp.pridecoin_errors || []).length;
    if (bitrixErrors && resp.retry_round) {
      toast(`Записи не создались: ${bitrixErrors}. Черновик сохранён, отправку можно повторить.`);
      btn.disabled = false; btn.textContent = "Отправить";
      return;
    }
    submitted = true;
    localStorage.removeItem(draftKey);
    closeSheet();
    if (bitrixErrors || pridecoinErrors) {
      $("#round-view").innerHTML = `
        <div class="success-screen">
          <div class="big">⚠️</div>
          <h2>Обход принят частично</h2>
          <p>В Битриксе создано записей: ${resp.created.length}.</p>
          <p>Не завершено: ${bitrixErrors + pridecoinErrors}. Повторять обход не нужно — недостающие операции восстановят по журналу.</p>
        </div>`;
      $("#finish-btn").disabled = true;
      return;
    }
    $("#round-view").innerHTML = `
      <div class="success-screen">
        <div class="big">✅</div>
        <h2>Обход отправлен</h2>
        <p>Создано записей: ${resp.created.length}. Всё лежит в Битриксе, статистика уже обновилась.</p>
      </div>`;
    $("#finish-btn").disabled = true;
  } catch (e) {
    toast("Ошибка отправки: " + e.message.slice(0, 120));
    btn.disabled = false; btn.textContent = "Отправить";
  }
}

// ---------- статистика ----------

const fmtDate = (d) => d.toISOString().slice(0, 10);
const PERIODS = [
  { id: "today", label: "Сегодня", calc: () => [fmtDate(new Date()), fmtDate(new Date())] },
  { id: "7d", label: "7 дней", calc: () => { const a = new Date(); a.setDate(a.getDate() - 6); return [fmtDate(a), fmtDate(new Date())]; } },
  { id: "30d", label: "30 дней", calc: () => { const a = new Date(); a.setDate(a.getDate() - 29); return [fmtDate(a), fmtDate(new Date())]; } },
  { id: "month", label: "Этот месяц", calc: () => { const n = new Date(); return [fmtDate(new Date(n.getFullYear(), n.getMonth(), 2)), fmtDate(n)]; } },
];
let periodId = "7d";

async function renderStats() {
  const view = $("#stats-view");
  $("#stats-chips").innerHTML = PERIODS.map((p) =>
    `<button class="chip ${p.id === periodId ? "on" : ""}" data-id="${p.id}" type="button">${p.label}</button>`).join("");
  $("#stats-chips").querySelectorAll(".chip").forEach((c) => {
    c.onclick = () => { periodId = c.dataset.id; renderStats(); };
  });
  view.innerHTML = `<div class="empty">Загрузка…</div>`;
  const [from, to] = PERIODS.find((p) => p.id === periodId).calc();
  let s;
  try {
    s = await api(`/api/stats?date_from=${from}&date_to=${to}`);
  } catch (e) {
    view.innerHTML = `<div class="empty">Не удалось загрузить: ${esc(e.message.slice(0, 120))}</div>`;
    return;
  }
  const maxWs = Math.max(1, ...s.by_workshop.map((w) => w.count));
  const bars = s.by_workshop.map((w) => `
    <div class="bar-row">
      <span class="bar-label">${esc(w.name)}</span>
      <div class="bar-track"><div class="bar-fill ${w.count ? "" : "zero"}" style="width:${100 * w.count / maxWs}%"></div></div>
      <span class="bar-val">${w.count}</span>
    </div>`).join("");
  const types = s.by_type.map((t) => `
    <div class="list-row"><span>${esc(t.label)}</span><span class="n">${t.count} · −${t.anticoins}</span></div>`).join("")
    || `<div class="empty">Нарушений нет</div>`;
  const emps = s.by_employee.map((e) => `
    <div class="list-row"><span>${esc(e.name)}</span><span class="n">${e.count} · −${e.anticoins}</span></div>`).join("")
    || `<div class="empty">Пока пусто</div>`;
  const items = s.items.slice(0, 30).map((r) => `
    <div class="list-row">
      <span>${esc(r.violation)}${r.employee ? " · " + esc(r.employee) : ""}
        <div class="meta">${esc(r.workshop)} · ${r.date}${r.comment ? " · " + esc(r.comment) : ""}</div></span>
      <span class="n">−${r.anticoins}</span>
    </div>`).join("") || `<div class="empty">Записей нет</div>`;
  view.innerHTML = `
    <div class="kpis">
      <div class="kpi"><div class="v">${s.total.count}</div><div class="l">нарушений</div></div>
      <div class="kpi"><div class="v">−${s.total.anticoins}</div><div class="l">антикоинов</div></div>
      <div class="kpi good"><div class="v">${s.clean_workshops.length}</div><div class="l">цехов без нарушений</div></div>
    </div>
    <div class="card"><h3>По цехам</h3>${bars}</div>
    <div class="card"><h3>По типам нарушений</h3>${types}</div>
    <div class="card"><h3>Сотрудники · антикоины</h3>${emps}</div>
    <div class="card"><h3>Последние записи</h3>${items}</div>`;
}

// ---------- вкладки и запуск ----------

function switchTab(tab) {
  $("#tab-round").classList.toggle("active", tab === "round");
  $("#tab-stats").classList.toggle("active", tab === "stats");
  $("#round-view").classList.toggle("hidden", tab !== "round");
  $("#stats-wrap").classList.toggle("hidden", tab !== "stats");
  $("#finish-bar").classList.toggle("hidden", tab !== "round");
  if (tab === "stats") renderStats();
}

function initialTabFromLocation(search = window.location.search) {
  return new URLSearchParams(search).get("tab") === "stats" ? "stats" : "round";
}

async function init() {
  $("#date-label").textContent = new Date().toLocaleDateString("ru-RU",
    { weekday: "short", day: "numeric", month: "long" });
  try {
    [CL, EMPLOYEES] = await Promise.all([api("/api/checklist"), api("/api/employees")]);
  } catch (e) {
    $("#round-view").innerHTML = `<div class="empty">Сервер недоступен: ${esc(e.message.slice(0, 200))}</div>`;
    return;
  }
  loadDraft();
  renderRound();
  $("#tab-round").onclick = () => switchTab("round");
  $("#tab-stats").onclick = () => switchTab("stats");
  switchTab(initialTabFromLocation());
  $("#finish-btn").onclick = openSummary;
  $("#sheet-back").onclick = (e) => { if (e.target === $("#sheet-back")) closeSheet(); };
}

init();
