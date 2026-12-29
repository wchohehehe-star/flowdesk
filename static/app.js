const $ = (selector) => document.querySelector(selector);

const ENDPOINTS = { tw: "/api/tw/sectors", us: "/api/us/sectors", screen: "/api/flow" };
const SIGNAL_LABEL = { inflow: "資金移入", outflow: "資金移出", neutral: "持平" };

function daysOld(stamp) {
  if (!stamp) return null;
  const day = String(stamp).slice(0, 10);
  const then = Date.parse(`${day}T00:00:00+08:00`);
  if (!Number.isFinite(then)) return null;
  return Math.floor((Date.now() - then) / 86400000);
}

function sampleWinText(pct, sampleN) {
  const n = Number(sampleN || 0);
  if (!n) return "沒有樣本";
  const wins = pct == null ? 0 : Math.round(Number(pct) * n / 100);
  const pctText = pct == null ? "—" : `${pct}%`;
  return `${pctText}（${n} 次中 ${wins} 次）`;
}

function pairStatusText(row) {
  const n = Number(row.sample_n ?? row.big_n3 ?? 0);
  if (n < 20) return "觀察中（樣本太少）";
  return row.pair_status || "樣本已滿 20 次，仍待樣本外驗證";
}

function riskText(row) {
  const risks = row.risks || [];
  return risks.length ? risks.join("；") : "目前資料沒有額外風險旗標";
}

function datedLabel(stamp, prefix) {
  if (!stamp) return `${prefix}日期未標示`;
  const day = String(stamp).slice(0, 10);
  const age = daysOld(day);
  return age != null && age >= 3 ? `${prefix} ${day}（已 ${age} 天，資料偏舊）` : `${prefix} ${day}`;
}

function twBadgeLabel(sector, data) {
  const signal = twSignal(sector, data);
  if (signal !== "neutral") return SIGNAL_LABEL[signal];
  const delta = twDelta(sector, data);
  const threshold = 0.2 * twDays(data);
  if (delta == null) return "比重持平";
  if (delta >= threshold) return "比重增加";
  if (delta <= -threshold) return "比重減少";
  return "比重持平";
}

const state = {
  view: "home",
  data: {},
  loading: {},
  selected: { tw: null, us: null },
  usWindow: 5,
  usGroup: "fine",
  twGroup: "theme",
  twDays: 1,
  screenList: "suitable",
  stale: {},
};

const SNAPSHOT_KEY = "flowdesk_last_snapshot_v1";
const SNAPSHOT_VIEWS = ["tw", "us", "screen", "brokersMonitor", "brokersScan", "brokersSingle"];

function readSnapshots() {
  try {
    const raw = JSON.parse(localStorage.getItem(SNAPSHOT_KEY) || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch {
    return {};
  }
}

function saveSnapshot(view, payload) {
  if (!SNAPSHOT_VIEWS.includes(view) || !payload || !payload.generated_at) return;
  try {
    const saved = readSnapshots();
    saved[view] = payload;
    localStorage.setItem(SNAPSHOT_KEY, JSON.stringify(saved));
  } catch {}
}

function restoreSnapshots() {
  const saved = readSnapshots();
  for (const view of SNAPSHOT_VIEWS) {
    if (saved[view] && saved[view].generated_at) {
      state.data[view] = saved[view];
      state.stale[view] = true;
    }
  }
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function money(value) {
  if (value == null) return "—";
  const yi = value / 1e8;
  return `${yi.toFixed(Math.abs(yi) >= 100 ? 0 : 2)} 億`;
}

function usd(value) {
  if (value == null) return "—";
  const b = value / 1e9;
  if (Math.abs(b) >= 1) return `${b.toFixed(2)}B`;
  return `${(value / 1e6).toFixed(0)}M`;
}

function signed(value, digits = 2, suffix = "") {
  if (value == null) return "—";
  return `${value > 0 ? "+" : ""}${value.toFixed(digits)}${suffix}`;
}

function lots(value) {
  if (value == null) return "—";
  return `${Math.round(value / 1000).toLocaleString("zh-Hant")} 張`;
}

function tone(value) {
  if (value > 0) return "up";
  if (value < 0) return "down";
  return "";
}

function heat(value, scale) {
  if (value == null || !Number.isFinite(value)) return "rgba(120, 110, 100, 0.12)";
  const strength = Math.min(Math.abs(value) / scale, 1);
  const alpha = 0.1 + strength * 0.75;
  return value >= 0 ? `rgba(196, 44, 44, ${alpha})` : `rgba(30, 128, 80, ${alpha})`;
}

function shown(value, fallback = "—") {
  if (value == null || value === "" || Number.isNaN(value)) return fallback;
  const text = String(value);
  if (text === "undefined" || text === "null" || text === "NaN") return fallback;
  return text;
}

function stat(label, value, className) {
  const card = el("div", "stat");
  card.append(el("span", "", label), el("strong", className || "", shown(value)));
  return card;
}

function table(columns, rows, onRow) {
  const wrap = el("div", "table-wrap");
  const t = el("table");
  const head = el("tr");
  for (const col of columns) head.append(el("th", col.num ? "num" : "", col.label));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  if (!rows.length) {
    const tr = el("tr");
    const td = el("td", "empty", "目前沒有符合的股票。");
    td.colSpan = columns.length;
    tr.append(td);
    body.append(tr);
  }
  for (const row of rows) {
    const tr = el("tr");
    for (const col of columns) {
      const td = el("td", [col.num ? "num" : "", col.tone ? tone(col.tone(row)) : ""].join(" ").trim());
      const content = col.render(row);
      if (content instanceof Node) td.append(content);
      else td.textContent = content;
      tr.append(td);
    }
    if (onRow) {
      tr.classList.add("clickable");
      tr.addEventListener("click", () => onRow(row));
    }
    body.append(tr);
  }
  t.append(thead, body);
  wrap.append(t);
  return wrap;
}

const WATCH_KEY = "flowdesk_watchlist";

function getWatchlist() {
  try {
    const raw = JSON.parse(localStorage.getItem(WATCH_KEY) || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

function saveWatchlist(list) {
  try {
    localStorage.setItem(WATCH_KEY, JSON.stringify(list));
  } catch {}
}

function isWatched(key) {
  return getWatchlist().includes(key);
}

function toggleWatch(key) {
  const list = getWatchlist();
  const idx = list.indexOf(key);
  if (idx >= 0) list.splice(idx, 1);
  else list.unshift(key);
  saveWatchlist(list);
  if (state.view === "watch") renderWatch();
  else if (RENDERERS[state.view] && state.data[state.view]) RENDERERS[state.view]();
}

function starBtn(key) {
  const on = isWatched(key);
  const btn = el("button", `star ${on ? "on" : ""}`, on ? "★" : "☆");
  btn.type = "button";
  btn.title = on ? "移出自選" : "加入自選";
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleWatch(key);
  });
  return btn;
}

function lotsText(value) {
  if (value == null) return "—";
  return `${Math.round(value).toLocaleString("zh-Hant")} 張`;
}

function contracts(value) {
  if (value == null) return "—";
  return `${value > 0 ? "+" : ""}${Math.round(value).toLocaleString("zh-Hant")} 口`;
}

function renderFutures(target, futures) {
  const old = target.querySelector(".futures-line");
  if (old) old.remove();
  if (!futures || futures.status === "loading" || futures.status === "error") {
    target.append(el(
      "div",
      "muted futures-line",
      (futures && futures.reason) || "期貨法人資料暫時讀不到。"
    ));
    return;
  }
  const tx = futures.tx || {};
  const electronics = futures.electronics || {};
  const txChange = tx.oi_change == null ? "" : `，未平倉比前次 ${contracts(tx.oi_change)}`;
  const teChange = electronics.oi_change == null ? "" : `，未平倉比前次 ${contracts(electronics.oi_change)}`;
  target.append(el(
    "div",
    "muted futures-line",
    `${futures.date} 外資台指期淨未平倉 ${contracts(tx.net_oi)}，當日交易 ${contracts(tx.trade_net)}${txChange}。電子期貨淨未平倉 ${contracts(electronics.net_oi)}，當日交易 ${contracts(electronics.trade_net)}${teChange}。`
  ));
}

function renderSession(target, view) {
  target.replaceChildren();
  if (!view || view.status === "loading" || view.status === "error") {
    const box = el("div", "session-card");
    box.append(el("h2", "", "開盤前後"));
    box.append(el("p", "muted", (view && view.reason) || "開盤前後資料暫時讀不到。"));
    target.append(box);
    return;
  }
  const night = view.night;
  const range = view.range;
  const index = view.index;
  const openBox = el("div", "session-card");
  openBox.append(el("h2", "", "開盤前"));
  if (night) {
    openBox.append(el("p", "", `台指期夜盤 ${night.date} 最後 ${night.last.toLocaleString("zh-Hant")}，${signed(night.change_pct, 2, "%")}。`));
    openBox.append(el("p", "", `依這個漲跌推估，加權指數開盤約 ${signed(night.change_pct, 2, "%")}${night.estimate_open == null ? "" : `，約 ${night.estimate_open.toLocaleString("zh-Hant")} 點`}。`));
  } else {
    openBox.append(el("p", "muted", "台指期夜盤行情還沒讀到。"));
  }
  if (range && index) {
    const points = Math.round(index.prev * range.sigma_pct / 100);
    openBox.append(el("p", "", `近 ${range.days} 日波動推估，今天上下大約 ${range.sigma_pct.toFixed(2)}%，約 ${points.toLocaleString("zh-Hant")} 點。大約三分之二的交易日落在這個範圍。`));
  } else if (range) {
    openBox.append(el("p", "", `近 ${range.days} 日波動推估，今天上下大約 ${range.sigma_pct.toFixed(2)}%。`));
  }
  if (index && night) {
    openBox.append(el("p", "muted", `實際開盤 ${signed(index.open_pct, 2, "%")}。夜盤只用來估開盤，估不出收盤會比開盤高還是低。`));
  } else {
    openBox.append(el("p", "muted", "夜盤只用來估開盤。上下區間只講幅度，不講方向。"));
  }
  const pathBox = el("div", "session-card");
  pathBox.append(el("h2", "", "開盤後"));
  if (index) {
    pathBox.append(el("p", "", `加權指數 ${index.label}。開盤 ${index.open.toLocaleString("zh-Hant")}，現在 ${index.price.toLocaleString("zh-Hant")}，比開盤 ${signed(index.from_open_pct, 2, "%")}。`));
    pathBox.append(el("p", "muted", `${index.date} ${index.time}`));
  } else {
    pathBox.append(el("p", "muted", "加權指數還沒讀到，開盤後的走勢先不判斷。"));
  }
  if (view.gap_up) {
    pathBox.append(el("p", "", `開高的股票 ${view.gap_up} 檔：目前低於開盤 ${view.gap_up_below_open} 檔，高於開盤 ${view.gap_up_above_open} 檔。`));
  }
  pathBox.append(el("p", "muted", "這一格看的是已經發生的價格，開盤前不會先寫出走低或走高。"));
  target.append(openBox, pathBox);
}

function renderPosition(target, position) {
  target.replaceChildren();
  target.hidden = false;
  const head = el("div", "temp-head");
  if (!position || position.status === "loading") {
    const level = (position && position.level) || "讀取中";
    head.append(el("strong", "", `持股水位：${level}`));
    target.append(head, el("div", "", (position && position.reason) || "持股水位讀取中。"));
    return;
  }
  if (position.status === "error") {
    const level = position.level || "暫時讀不到";
    head.append(el("strong", "", `持股水位：${level}`));
    target.append(head, el("div", "", (position && position.reason) || "持股水位暫時讀不到。"));
    return;
  }
  head.append(el("strong", "", `持股水位：${position.level}`));
  target.append(head, el("div", "", position.reason || ""));
  if (position.detail) target.append(el("div", "muted", position.detail));
  if (position.data_date) target.append(el("div", "muted", `指數資料日 ${position.data_date}${position.otc_data_date ? `，櫃買 ${position.otc_data_date}` : ""}`));
  target.append(el("div", "muted", "水位看加權指數和櫃買指數相對十日線、月線、季線的位置。這是研究用的整理，不是買賣建議。"));
}

function renderTemp(target, temp) {
  target.replaceChildren();
  if (!temp || temp.score == null || temp.label == null) {
    target.append(el("div", "muted", "大盤溫度還在計算。"));
    return;
  }
  const head = el("div", "temp-head");
  const title = el("strong", "", `大盤溫度：${shown(temp.label)}`);
  const score = el("span", `temp-score ${temp.score >= 55 ? "up" : temp.score < 45 ? "down" : ""}`, `${shown(temp.score)} / 100`);
  head.append(title, score);
  const track = el("div", "temp-track");
  const dot = el("div", "temp-dot");
  dot.style.left = `${Math.max(2, Math.min(98, temp.score))}%`;
  track.append(dot);
  target.append(head, track, el("div", "muted", temp.advice));
}

function nameCell(name, code, watchKey, brokerInfo) {
  const box = el("div");
  box.append(el("div", "name", name), el("div", "code", code));
  if (watchKey && /^[0-9]{4,6}$/.test(watchKey)) {
    box.className = "name-link";
    box.title = "點我看股價走勢圖";
    box.addEventListener("click", (e) => {
      e.stopPropagation();
      openStockChart(watchKey, brokerInfo || null);
    });
  }
  if (!watchKey) return box;
  const row = el("div", "name-row");
  row.append(starBtn(watchKey), box);
  return row;
}

function renderChartSvg(data, startIdx = 0, endIdx = null) {
  const allPts = data.points || [];
  const s = Math.max(0, Math.min(startIdx, Math.max(0, allPts.length - 2)));
  const e = Math.min(allPts.length, endIdx == null ? allPts.length : Math.max(s + 2, endIdx));
  const pts = allPts.slice(s, e);
  if (pts.length < 2) return el("p", "muted", "資料不足，無法繪圖。");
  const W = 700, H = data.has_broker ? 336 : 220;
  const padL = 56, padR = 16, padT = 16, priceH = 165, gap = 36, barH = 85;
  const plotW = W - padL - padR;
  const closes = pts.map((p) => p.close);
  const support = data.support;
  const supportInView = support != null && support < Math.max(...closes) && support > Math.min(...closes) * 0.9;
  const minP = Math.min(...closes, supportInView ? support : Infinity);
  const maxP = Math.max(...closes);
  const spanP = maxP - minP || 1;
  const xAt = (i) => padL + (i / (pts.length - 1)) * plotW;
  const yPrice = (v) => padT + (1 - (v - minP) / spanP) * priceH;

  const lineD = pts.map((p, i) => `${i === 0 ? "M" : "L"}${xAt(i).toFixed(1)},${yPrice(p.close).toFixed(1)}`).join(" ");
  const areaD = `${lineD} L${xAt(pts.length - 1).toFixed(1)},${(padT + priceH).toFixed(1)} L${xAt(0).toFixed(1)},${(padT + priceH).toFixed(1)} Z`;
  const stroke = pts[pts.length - 1].close >= pts[0].close ? "#c0392b" : "#1e8449";

  let brokerSvg = "";
  if (data.has_broker) {
    const barTop = padT + priceH + gap;
    const midY = barTop + barH / 2;
    const bucket = pts.length > 260 ? 5 : 1;
    const buckets = [];
    for (let i = 0; i < pts.length; i += bucket) {
      const slice = pts.slice(i, i + bucket);
      buckets.push({
        date: slice[slice.length - 1].date,
        net: slice.reduce((acc, p) => acc + (p.net || 0), 0),
        mid: i + slice.length / 2,
      });
    }
    const maxAbs = Math.max(1, ...buckets.map((b) => Math.abs(b.net)));
    const bw = Math.max(2, (plotW / pts.length) * bucket - 1.5);
    const bars = buckets.map((bk) => {
      if (!bk.net) return "";
      const bx = padL + (bk.mid / (pts.length - 1)) * plotW;
      const h = (Math.abs(bk.net) / maxAbs) * (barH / 2 - 4);
      const y = bk.net > 0 ? midY - h : midY;
      const color = bk.net > 0 ? "#c0392b" : "#1e8449";
      return `<rect x="${(bx - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" fill="${color}" opacity="0.85"><title>${escapeHtml(bk.date)} ${bk.net > 0 ? "+" : ""}${bk.net}張</title></rect>`;
    }).join("");
    brokerSvg = `
      <line x1="${padL}" y1="${midY}" x2="${W - padR}" y2="${midY}" stroke="#d9c8b0" stroke-dasharray="3,3" />
      <text x="${padL}" y="${barTop - 6}" font-size="11" fill="#6b5e4e">${escapeHtml(data.broker)} ${bucket > 1 ? "每週(5日合計)買賣超" : "每日買賣超"}（紅買／綠賣，最大 ${maxAbs.toLocaleString("zh-Hant")} 張）</text>
      ${bars}`;
  }

  const wrap = el("div");
  wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg" style="cursor:grab;user-select:none;touch-action:none;">
    <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="#eee4d6" />
    <line x1="${padL}" y1="${padT + priceH}" x2="${W - padR}" y2="${padT + priceH}" stroke="#d9c8b0" />
    <text x="${padL - 6}" y="${padT + 10}" text-anchor="end" font-size="11" fill="#6b5e4e">${maxP.toFixed(1)}</text>
    <text x="${padL - 6}" y="${padT + priceH}" text-anchor="end" font-size="11" fill="#6b5e4e">${minP.toFixed(1)}</text>
    <path d="${areaD}" fill="${stroke}" opacity="0.08" />
    <path d="${lineD}" fill="none" stroke="${stroke}" stroke-width="2" />
    ${supportInView ? `<line x1="${padL}" y1="${yPrice(support).toFixed(1)}" x2="${W - padR}" y2="${yPrice(support).toFixed(1)}" stroke="#8a4b08" stroke-dasharray="5,4" />
    <text x="${W - padR}" y="${(yPrice(support) - 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#8a4b08">支撐 ${support}</text>` : ""}
    <text x="${padL}" y="${padT + priceH + 14}" font-size="11" fill="#6b5e4e">${escapeHtml(pts[0].date)}</text>
    <text x="${W - padR}" y="${padT + priceH + 14}" text-anchor="end" font-size="11" fill="#6b5e4e">${escapeHtml(pts[pts.length - 1].date)}</text>
    ${brokerSvg}
  </svg>`;
  return wrap;
}

function mountInteractiveChart(data) {
  const total = (data.points || []).length;
  let start = 0, end = total;
  const minWin = Math.min(30, total);
  const host = el("div");
  const bar = el("div", "watch-add");
  bar.style.marginTop = "0";
  bar.style.marginBottom = "8px";
  const plot = el("div");

  const redraw = () => {
    const slice = data.points.slice(start, end);
    const closes = slice.map((p) => p.close);
    $("#chart-stats").replaceChildren(
      stat("最新收盤", `${data.last_close} 元`),
      stat("技術狀況", data.tech_status || "—"),
      stat("短線支撐", data.support == null ? "—" : `${data.support} 元`),
      stat("單日漲跌", signed(data.change_pct, 2, "%")),
      stat(`區間最高(${slice.length}日)`, `${Math.max(...closes)} 元`),
      stat(`區間最低(${slice.length}日)`, `${Math.min(...closes)} 元`)
    );
    plot.replaceChildren(renderChartSvg(data, start, end));
  };

  const makeBtn = (label, days) => {
    const b = el("button", "", label);
    b.type = "button";
    b.addEventListener("click", () => {
      end = total;
      start = days ? Math.max(0, total - days) : 0;
      redraw();
    });
    return b;
  };
  bar.append(
    makeBtn("近3月", 65),
    makeBtn("近1年", 250),
    makeBtn("全部(3年)", 0),
    el("span", "muted", "滾輪縮放・拖曳左右滑動")
  );

  plot.addEventListener("wheel", (e) => {
    e.preventDefault();
    const win = end - start;
    const rect = plot.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / (rect.width || 1)));
    const factor = e.deltaY < 0 ? 0.78 : 1.28;
    const nextWin = Math.max(minWin, Math.min(total, Math.round(win * factor)));
    const anchor = start + win * ratio;
    start = Math.round(anchor - nextWin * ratio);
    if (start < 0) start = 0;
    end = start + nextWin;
    if (end > total) {
      end = total;
      start = Math.max(0, end - nextWin);
    }
    redraw();
  }, { passive: false });

  let dragX = null, dragStart = 0, dragEnd = total;
  plot.addEventListener("pointerdown", (e) => {
    dragX = e.clientX;
    dragStart = start;
    dragEnd = end;
    plot.setPointerCapture(e.pointerId);
  });
  plot.addEventListener("pointermove", (e) => {
    if (dragX == null) return;
    const rect = plot.getBoundingClientRect();
    const win = dragEnd - dragStart;
    const shift = Math.round(((dragX - e.clientX) / (rect.width || 1)) * win);
    let ns = dragStart + shift;
    let ne = dragEnd + shift;
    if (ns < 0) { ne -= ns; ns = 0; }
    if (ne > total) { ns -= (ne - total); ne = total; }
    start = Math.max(0, ns);
    end = Math.min(total, ne);
    redraw();
  });
  const endDrag = () => { dragX = null; };
  plot.addEventListener("pointerup", endDrag);
  plot.addEventListener("pointercancel", endDrag);

  redraw();
  host.append(bar, plot);
  return host;
}

function showChart(data) {
  $("#chart-title").textContent = `${data.code} ${data.name}`;
  const supportText = data.support == null ? "" : `短線支撐 ${data.support} 元，${data.support_kind}。`;
  $("#chart-sub").textContent = data.tech_status
    ? `${data.tech_status}。${data.tech_note || ""}${supportText}`
    : (supportText || (data.has_broker ? `近約 3 年股價 ＋ ${data.broker} 買賣超對照` : "近約 3 年股價走勢"));
  $("#chart-body").replaceChildren(mountInteractiveChart(data));
}

async function openStockChart(code, brokerInfo) {
  const modal = $("#chart-modal");
  modal.hidden = false;
  const chartKey = `${code}:${brokerInfo?.b || ""}:${brokerInfo?.bhid || ""}:${brokerInfo?.signal_date || ""}`;
  const previous = state.data.charts?.[chartKey];
  if (previous) {
    showChart(previous);
    $("#chart-sub").textContent = `先顯示上次圖表，新資料讀取中。`;
  } else {
    $("#chart-title").textContent = `${code} 載入中…`;
    $("#chart-sub").textContent = brokerInfo?.broker ? `同步載入 ${brokerInfo.broker} 近 3 年買賣超…` : "近約 3 年股價走勢";
    $("#chart-stats").replaceChildren();
    $("#chart-body").replaceChildren(el("p", "muted", "載入圖表中…"));
  }
  try {
    const qs = new URLSearchParams({ code });
    if (brokerInfo?.b && brokerInfo?.bhid) {
      qs.set("b", brokerInfo.b);
      qs.set("bhid", brokerInfo.bhid);
      qs.set("broker", brokerInfo.broker || "");
    }
    if (brokerInfo?.signal_date) qs.set("signal", brokerInfo.signal_date);
    const resp = await fetch(`/api/tw/chart?${qs.toString()}`, { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "無法載入圖表");
    state.data.charts = state.data.charts || {};
    state.data.charts[chartKey] = data;
    showChart(data);
  } catch (err) {
    if (!previous) $("#chart-body").replaceChildren(el("p", "muted", `載入失敗：${err.message}`));
    else $("#chart-sub").textContent = `更新失敗，仍顯示上次圖表：${err.message}`;
  }
}

function reasonList(reasons) {
  const ul = el("ul", "reasons");
  for (const reason of reasons) ul.append(el("li", "", reason));
  return ul;
}

function renderNotes(target, notes) {
  target.replaceChildren(...(notes || []).map((note) => el("li", "", note)));
}

function leaderLabel(sector) {
  const leader = sector && sector.leader;
  if (!leader) return "";
  const code = leader.code || leader.symbol;
  const change = leader.change_pct ?? leader.ret1;
  return `龍頭 ${leader.name || code} ${code} ${signed(change, 2, "%")}`;
}

function renderFlowList(target, sectors, describe, onPick) {
  target.replaceChildren();
  if (!sectors.length) {
    target.append(el("li", "muted", "目前沒有明顯的族群。"));
    return;
  }
  for (const sector of sectors) {
    const li = el("li", "clickable");
    const detail = [describe(sector), leaderLabel(sector)].filter(Boolean).join(" · ");
    li.append(el("strong", "", sector.label || sector.name), el("span", "muted", detail));
    li.addEventListener("click", () => onPick(sector));
    target.append(li);
  }
}

function renderFlowChart(target, rows, selectedKey, keyOf, onPick) {
  target.replaceChildren();
  if (!rows.length) {
    target.append(el("p", "muted", "目前沒有可比較的資金流向。"));
    return;
  }
  const scale = Math.max(...rows.map((row) => Math.abs(row.value || 0)), 0.4);
  for (const row of rows) {
    const button = el("button", "flow-row");
    button.type = "button";
    if (keyOf(row) === selectedKey) button.classList.add("selected");
    const nameBox = el("span", "flow-name");
    nameBox.append(el("span", "", row.name));
    const leader = leaderLabel(row.sector);
    if (leader) nameBox.append(el("span", "leader-tag", leader));
    button.append(nameBox);
    const track = el("span", "flow-track");
    const bar = el("span", `flow-bar ${(row.value || 0) >= 0 ? "in" : "out"}`);
    bar.style.width = `${Math.min(Math.abs(row.value || 0) / scale, 1) * 50}%`;
    track.append(bar);
    button.append(track, el("span", `flow-val ${tone(row.value)}`, row.label));
    button.addEventListener("click", () => onPick(row.sector));
    target.append(button);
  }
}

function renderMap(target, sectors, sizeOf, colorOf, lines, selectedKey, keyOf, onPick) {
  target.replaceChildren();
  const ordered = [...sectors].sort((a, b) => sizeOf(b) - sizeOf(a));
  for (const sector of ordered) {
    const tile = el("button", "tile");
    tile.type = "button";
    const size = Math.max(sizeOf(sector), 0.4);
    tile.style.flexGrow = String(size);
    tile.style.flexBasis = `${Math.min(100 + size * 14, 640)}px`;
    tile.style.background = colorOf(sector);
    if (keyOf(sector) === selectedKey) tile.classList.add("selected");
    tile.append(el("strong", "", sector.label || sector.name));
    for (const line of lines(sector)) tile.append(el("span", "", line));
    const leader = leaderLabel(sector);
    if (leader) tile.append(el("span", "leader-tag", leader));
    tile.addEventListener("click", () => onPick(sector));
    target.append(tile);
  }
}

function scrollToDetail(id) {
  $(id).scrollIntoView({ behavior: "smooth", block: "start" });
}

/* Taiwan sectors */

function twDays(data) {
  const maxDays = Math.max(1, data.history_days || 1);
  return Math.min(Math.max(state.twDays, 1), maxDays);
}

function twDelta(sector, data) {
  const days = data ? twDays(data) : 1;
  const deltas = sector.share_deltas || [];
  if (deltas.length >= days && deltas[days - 1] != null) return deltas[days - 1];
  return sector.share_delta;
}

function twReturn(sector, data) {
  const days = data ? twDays(data) : 1;
  const returns = sector.window_returns || [];
  if (days > 1 && returns.length >= days && returns[days - 1] != null) return returns[days - 1];
  return sector.change_pct;
}

function windowDelta(sector, days) {
  const deltas = sector.share_deltas || [];
  if (deltas.length >= days && deltas[days - 1] != null) return deltas[days - 1];
  return days === 1 ? sector.share_delta : null;
}

function windowReturn(sector, days) {
  const returns = sector.window_returns || [];
  if (returns.length >= days && returns[days - 1] != null) return returns[days - 1];
  return days === 1 ? sector.change_pct : null;
}

function sustainedInflow(sectors, data) {
  const days = Math.min(5, Math.max(1, data.history_days || 1));
  const hits = sectors
    .map((sector) => {
      const delta = windowDelta(sector, days);
      const change = windowReturn(sector, days);
      const start = (sector.share_path || [])[days - 1];
      const yesterday = (sector.share_path || [])[0];
      const ongoing = start == null || yesterday == null || sector.share_now == null || yesterday >= start;
      return { sector, delta, change, ongoing };
    })
    .filter((item) => item.delta != null && item.delta >= 0.2 * days && item.change > 0 && item.ongoing)
    .sort((a, b) => b.delta - a.delta)
    .slice(0, 4);
  return { days, hits };
}

function twSignal(sector, data) {
  const days = data ? twDays(data) : 1;
  const delta = twDelta(sector, data);
  const change = twReturn(sector, data);
  const threshold = 0.2 * days;
  if (delta == null) return sector.signal;
  if (delta >= threshold && change > 0) return "inflow";
  if (delta <= -threshold && change < 0) return "outflow";
  return "neutral";
}

function renderSpark(path, todayShare, quoteDate) {
  const points = [...(path || [])].filter((value) => value != null);
  if (todayShare != null) points.push(todayShare);
  if (points.length < 2) return null;
  const width = 320;
  const height = 72;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const span = Math.max(max - min, 0.2);
  const coords = points.map((value, index) => {
    const x = (index / (points.length - 1)) * (width - 8) + 4;
    const y = height - 8 - ((value - min) / span) * (height - 16);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("class", "spark");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", `${quoteDate || ""} 成交比重走勢`);
  const line = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", "#8a4b08");
  line.setAttribute("stroke-width", "2");
  line.setAttribute("points", coords.join(" "));
  svg.append(line);
  return svg;
}

function institutionLabel(data) {
  if (!data || data.status === "loading" || data.status === "preliminary" || data.has_institutions == null) return "讀取中";
  const missing = [];
  if (data.institutions_listed === false) missing.push("上市");
  if (data.institutions_otc === false) missing.push("上櫃");
  if (missing.length) return `資料不完整，缺${missing.join("、")}`;
  if (data.live) return "收盤後公布";
  return "尚未公布";
}

function snapshotBanner(data) {
  if (!data) return "";
  if (data.from_snapshot && data.live) return "這不是盤中即時行情。";
  if (data.snapshot_stale) return "這不是今天的資料，背景正在更新。";
  return "";
}

function instTone(value) {
  if (value == null || value === 0) return "";
  return value > 0 ? "up" : "down";
}

function sectorInstText(sector, data) {
  if (!data || data.has_institutions == null || data.status === "loading" || data.status === "preliminary") return "讀取中";
  if (!data.has_institutions || sector.inst_value == null) return "資料不完整";
  return money(sector.inst_value);
}

function renderHome() {
  const data = state.data.tw;
  const market = $("#home-market");
  const strong = $("#home-strong");
  const weak = $("#home-weak");
  const watch = $("#home-watch");
  const banner = $("#home-banner");
  if (!data) {
    market.replaceChildren(el("h2", "", "大盤水位"), el("p", "", "讀取中。"));
    strong.replaceChildren(el("h2", "", "今天最強族群"), el("p", "", "讀取中。"));
    weak.replaceChildren(el("h2", "", "今天最弱族群"), el("p", "", "讀取中。"));
    watch.replaceChildren(el("h2", "", "我的觀察名單"), el("p", "", "讀取中。"));
    return;
  }
  const warning = snapshotBanner(data);
  const stillReading = data.status === "loading" || data.status === "preliminary" || !data.quote_date;
  const incomplete = data.rankings_valid === false || (data.coverage && (data.coverage.listed_missing || data.coverage.otc_missing || data.rankings_provisional || data.coverage.otc_source === "mis_fallback"));
  banner.classList.remove("snapshot-banner");
  if (stillReading) {
    banner.hidden = false;
    banner.textContent = "全市場資料讀取中。完成前不會把還沒到的數字寫成讀不到。";
  } else if (warning || incomplete || data.status === "error") {
    banner.hidden = false;
    banner.textContent = warning || (data.status === "error" ? `讀取失敗：${data.error || "來源沒有回應"}` : "資料不完整，下面的數字先不要當成全市場結果。");
  } else {
    banner.hidden = true;
    banner.textContent = "";
  }
  market.replaceChildren();
  market.append(el("h2", "", "大盤水位"));
  const row = el("div", "home-metrics");
  const position = data.position;
  const level = !position || position.status === "loading" || data.sections_pending
    ? "讀取中"
    : (!position.level || position.status === "error" ? "暫時讀不到" : position.level);
  row.append(el("strong", "", level));
  const temp = data.temperature;
  row.append(el("span", "", temp && temp.label ? `溫度 ${temp.label} ${temp.score}` : "溫度讀取中"));
  row.append(el("span", "", data.up == null || data.down == null ? "漲跌家數讀取中" : `上漲 ${data.up} / 下跌 ${data.down}`));
  market.append(row);
  if (position && position.reason && position.status !== "loading" && position.status !== "error") {
    market.append(el("p", "home-reason", position.reason));
  }
  if (data.coverage && data.coverage.no_last_trade) {
    market.append(el("p", "coverage-inline", `有 ${data.coverage.no_last_trade} 檔沒有收盤價，沒有算進漲跌。`));
  }
  if (data.institutions_read_at) market.append(el("p", "muted", `法人資料讀取時間 ${data.institutions_read_at}`));
  if (!data.has_institutions) market.append(el("p", "coverage-inline", `法人${institutionLabel(data)}`));

  const sectors = data.rankings_valid === false ? [] : [...(data.sectors || [])];
  const ranked = sectors.slice().sort((a, b) => (twDelta(b, data) ?? b.change_pct) - (twDelta(a, data) ?? a.change_pct));
  const fill = (target, title, rows) => {
    target.replaceChildren(el("h2", "", title));
    if (!data.quote_date || data.status === "loading" || data.status === "preliminary") {
      target.append(el("p", "", "讀取中。"));
      return;
    }
    if (!rows.length) {
      target.append(el("p", "", data.rankings_valid === false ? "行情覆蓋不足，排行先不顯示。" : "讀取中。"));
      return;
    }
    for (const sector of rows) {
      const button = el("button", "home-row");
      button.type = "button";
      const delta = twDelta(sector, data);
      button.append(el("strong", "", sector.name));
      button.append(el("span", delta > 0 ? "up" : delta < 0 ? "down" : "", delta == null ? "比重讀取中" : `比重 ${signed(delta, 2)} 點`));
      const change = twReturn(sector, data);
      button.append(el("span", change > 0 ? "up" : change < 0 ? "down" : "", `漲跌 ${signed(change, 2, "%")}`));
      const inst = el("span", instTone(sector.inst_value), `三大法人 ${sectorInstText(sector, data)}`);
      button.append(inst);
      button.addEventListener("click", () => {
        state.selected.tw = sector.name;
        state.twGroup = "industry";
        show("tw");
      });
      target.append(button);
    }
  };
  fill(strong, "資金比重增加最多", ranked.slice(0, 3));
  fill(weak, "資金比重減少最多", ranked.slice(-3).reverse());

  const list = getWatchlist();
  watch.replaceChildren(el("h2", "", "我的觀察名單"));
  if (!list.length) {
    watch.append(el("p", "", "還沒有觀察名單。到台股族群或自選股頁，點股票旁邊的 ☆ 就能加入。"));
  } else {
    for (const code of list.slice(0, 8)) {
      const hit = findWatchedStock(code);
      const row = el("div", "home-row");
      row.append(el("strong", "", `${hit.name} ${hit.code}`));
      row.append(el("span", "", hit.price));
      row.append(el("span", hit.change > 0 ? "up" : hit.change < 0 ? "down" : "", hit.change == null ? "—" : signed(hit.change, 2, "%")));
      row.append(el("span", instTone(hit.inst_value), hit.extra));
      watch.append(row);
    }
  }
  const stamp = data.snapshot_generated_at || data.generated_at || "";
  $("#headline").textContent = data.quote_date
    ? `資料日 ${data.snapshot_quote_date || data.quote_date} ${data.quote_time === "收盤" ? "收盤" : data.quote_time || ""}，產生時間 ${stamp}`.trim()
    : "讀取中。";
}



function renderTw() {
  const data = state.data.tw;
  if (!data) return;
  const session = data.status === "loading" && !data.quote_date
    ? "正在讀取全市場資料"
    : data.live ? `盤中 ${data.quote_time}（約 20 秒延遲）` : `${data.quote_date || ""} ${data.quote_time === "收盤" ? "收盤" : (data.quote_time || "")}`.trim();
  const themes = data.themes || [];
  const useThemes = state.twGroup === "theme" && themes.length > 0;
  if (state.twGroup === "theme" && !themes.length) state.twGroup = "industry";
  for (const chip of document.querySelectorAll("#tw-groups .chip")) {
    chip.classList.toggle("active", chip.dataset.group === state.twGroup);
    chip.disabled = chip.dataset.group === "theme" && !themes.length;
  }
  const days = twDays(data);
  const slider = $("#tw-day-slider");
  slider.max = String(Math.max(1, data.history_days || 1));
  slider.value = String(days);
  $("#tw-day-label").textContent = `近 ${days} 日`;
  const baseDate = (data.history_dates || [])[days - 1] || data.base_date;
  $("#headline").textContent = data.status === "loading" && !data.quote_date
    ? "正在讀取全市場資料，完成的部分會先顯示。"
    : data.status === "error"
    ? `讀取失敗：${data.error || "來源沒有回應"}`
    : data.coverage && data.coverage.otc_missing
    ? `${session}。缺上櫃資料，族群排行暫不可用。`
    : data.coverage && data.coverage.listed_missing
    ? `${session}。缺上市資料，族群排行暫不可用。`
    : data.status === "preliminary" || data.status === "loading"
    ? `${session}。行情已到，族群排名還在計算。`
    : data.rankings_valid === false
    ? `${session}。行情覆蓋不足，族群排名先不顯示。`
    : data.has_baseline == null
    ? `${session}。行情已到，族群排名還在計算。`
    : data.has_baseline || days > 1
    ? `${session}，與 ${baseDate || "較早交易日"} 比較各${useThemes ? "主題" : "族群"}分到的成交金額比重。`
    : `${session}。前一交易日資料暫缺，先用加權漲跌排序。`;
  const span = days === 1 ? "上一交易日" : `${days} 個交易日前`;
  if (data.has_baseline == null && days === 1) {
    $("#tw-explain").textContent = "行情已到，族群排名還在計算。";
  } else if (!data.has_baseline && days === 1) {
    $("#tw-explain").textContent = "前一交易日資料暫缺，長條先看加權漲跌。往右是上漲，往左是下跌。點一列看股票。";
  } else if (useThemes) {
    $("#tw-explain").textContent = `長條是這個主題的成交金額比重，比${span}多了或少了幾個百分點。這是成交比重變化，不是實際資金流入流出，也不是買賣訊號。主題可以重疊，所以比重加總會超過 100%。${datedLabel(data.theme_as_of, "主題成員資料日")}。點一列看股票。`;
  } else {
    $("#tw-explain").textContent = `長條是這個產業的成交金額比重，比${span}多了或少了幾個百分點。這是成交比重變化，不是實際資金流入流出，也不是買賣訊號。點一列看股票。`;
  }
  const recent = sustainedInflow(useThemes ? themes : data.sectors, data);
  const hint = $("#tw-hint");
  if (!recent.hits.length) {
    hint.textContent = `近 ${recent.days} 個交易日，沒有${useThemes ? "主題" : "產業"}同時符合成交比重增加、而且價格也在漲。`;
  } else {
    const names = recent.hits.map((item) => `${item.sector.name}（${signed(item.delta, 2)} 點）`).join("、");
    hint.textContent = `近 ${recent.days} 個交易日，資金持續移入的是 ${names}。這幾天成交比重比期初高，而且價格也在漲。拉桿上的近 1 日會把很小的一天變動也畫出來。`;
  }
  renderTemp($("#tw-temp"), data.temperature);
  renderFutures($("#tw-temp"), data.futures);
  renderPosition($("#tw-position"), data.position);
  renderSession($("#tw-session"), data.session_view);
  const coverage = data.coverage || {};
  const computing = data.status === "preliminary" || data.status === "loading" || data.up == null;
  const rankingsValid = data.rankings_valid !== false && !computing;
  const coverageBox = $("#tw-coverage");
  if (data.status === "loading" && !data.quote_date) {
    coverageBox.hidden = false;
    const progress = data.progress || {};
    coverageBox.textContent = `正在讀取全市場資料。上市 ${progress.listed_received || 0} / ${progress.listed_expected || "?"}，上櫃 ${progress.otc_received || 0} / ${progress.otc_expected || "?"}。`;
  } else if (data.status === "preliminary" || (data.status === "loading" && data.quote_date)) {
    coverageBox.hidden = false;
    coverageBox.textContent = `行情已讀到 ${coverage.received ?? "?"} / ${coverage.requested ?? "?"} 檔，族群排名還在計算。這不是覆蓋不足。`;
  } else if (!rankingsValid) {
    coverageBox.hidden = false;
    if (coverage.otc_missing) {
      coverageBox.textContent = "缺上櫃資料，族群排行暫不可用。下面的成交金額和漲跌家數不能當成全市場結果。";
    } else if (coverage.listed_missing) {
      coverageBox.textContent = "缺上市資料，族群排行暫不可用。下面的成交金額和漲跌家數不能當成全市場結果。";
    } else {
      coverageBox.textContent =
        `行情覆蓋不足，族群排名目前不可信。讀到 ${coverage.received ?? "?"} / ${coverage.requested ?? "?"} 檔` +
        `（上市 ${coverage.listed_received ?? "?"} / ${coverage.listed_requested ?? "?"}，` +
        `上櫃 ${coverage.otc_received ?? "?"} / ${coverage.otc_requested ?? "?"}）。` +
        "下面的成交金額、漲跌家數和族群長條不要當成全市場結果。";
    }
  } else if (data.status === "loading" || data.status === "error") {
    coverageBox.hidden = false;
    const progress = data.progress || {};
    coverageBox.textContent = data.status === "error"
      ? `讀取失敗：${data.error || "來源沒有回應"}。畫面不會一直轉，可再按重新整理。`
      : `正在讀取全市場資料。上市 ${progress.listed_received || 0} / ${progress.listed_expected || "?"}，上櫃 ${progress.otc_received || 0} / ${progress.otc_expected || "?"}。`;
  } else if (data.rankings_provisional || (coverage.ratio != null && coverage.ratio < 0.95)) {
    coverageBox.hidden = false;
    const pct = coverage.ratio == null ? "?" : `${(coverage.ratio * 100).toFixed(1)}%`;
    const missing = (data.missing_large || []).map((row) => `${row.name} ${row.code}`).join("、");
    coverageBox.textContent = `行情覆蓋 ${pct}，低於 95%。族群排行先標成暫定，不是完整全市場結果。` +
      (missing ? `前一交易日成交較大、這次沒讀到的股票：${missing}。` : "");
  } else if (data.stale || data.refreshing) {
    coverageBox.hidden = false;
    coverageBox.textContent = `先顯示上次資料（${data.stale_generated_at || data.generated_at}），新資料讀取中。這不是此刻的即時結果。`;
  } else {
    coverageBox.hidden = true;
    coverageBox.textContent = "";
  }
  $("#tw-stats").replaceChildren(
    stat("行情", session),
    stat("全市場成交（估）", computing ? "計算中" : rankingsValid ? money(data.total_value) : "覆蓋不足"),
    stat("上漲 / 下跌家數", data.up == null || data.down == null ? "計算中" : `${data.up} / ${data.down}`),
    stat("行情覆蓋", coverage.requested ? `${coverage.received} / ${coverage.requested} 檔（${((coverage.ratio || 0) * 100).toFixed(1)}%）` : "讀取中"),
    stat("法人資料", data.has_institutions ? `已併入 ${data.institutions_read_at || ""}`.trim() : data.live ? "收盤後公布" : institutionLabel(data))
  );

  const sectors = rankingsValid ? (useThemes ? themes : data.sectors) : [];
  const key = state.selected.tw;
  const pick = (sector) => {
    state.selected.tw = sector.name;
    renderTw();
    scrollToDetail("#tw-detail");
  };
  const flowRows = [...sectors]
    .sort((a, b) => (twDelta(b, data) ?? b.change_pct) - (twDelta(a, data) ?? a.change_pct))
    .map((sector) => ({
      sector,
      name: sector.name,
      value: twDelta(sector, data) ?? sector.change_pct,
      label: twDelta(sector, data) == null ? signed(sector.change_pct, 2, "%") : `${signed(twDelta(sector, data), 2)} 點`,
    }));
  renderFlowChart($("#tw-flow"), flowRows, key, (row) => row.sector.name, pick);
  renderMap(
    $("#tw-map"),
    sectors.filter((s) => s.share >= (useThemes ? 0.4 : 0.15)),
    (s) => s.share,
    (s) => (twDelta(s, data) == null ? heat(s.change_pct, 3) : heat(twDelta(s, data), 1.5 * days)),
    (s) => [
      `比重 ${s.share.toFixed(1)}%`,
      twDelta(s, data) == null ? `漲跌 ${signed(s.change_pct, 2, "%")}` : `變化 ${signed(twDelta(s, data), 2)} 點`,
      `漲跌 ${signed(twReturn(s, data), 2, "%")}`,
    ],
    key,
    (s) => s.name,
    pick
  );

  const describe = (s) =>
    twDelta(s, data) == null
      ? `漲跌 ${signed(s.change_pct, 2, "%")} · 買盤 ${signed(s.pressure, 0)}`
      : `比重 ${signed(twDelta(s, data), 2)} 點 · 漲跌 ${signed(twReturn(s, data), 2, "%")}`;
  renderFlowList($("#tw-in"), sectors.filter((s) => twSignal(s, data) === "inflow").slice(0, 6), describe, pick);
  renderFlowList(
    $("#tw-out"),
    sectors.filter((s) => twSignal(s, data) === "outflow").reverse().slice(0, 6),
    describe,
    pick
  );

  const selected = sectors.find((s) => s.name === key) || sectors.find((s) => twSignal(s, data) === "inflow") || sectors[0];
  renderTwDetail(selected, data);
  const notes = data.notes || [];
  const warnings = notes.filter((note) => /覆蓋|缺|暫定|偏舊|不完整|失敗|讀取中|不是/.test(String(note)));
  const details = notes.filter((note) => !warnings.includes(note));
  renderNotes($("#tw-warnings"), warnings);
  renderNotes($("#tw-notes"), details);
}

function renderTwDetail(sector, data) {
  const box = $("#tw-detail");
  box.replaceChildren();
  if (!sector) {
    box.append(el("p", "muted", data && data.rankings_valid === false
      ? (data.status === "preliminary" || data.status === "loading" || data.up == null
        ? "族群排名還在計算。"
        : "行情覆蓋不足，所以這裡先不顯示族群明細。")
      : "目前沒有可顯示的族群明細。"));
    return;
  }
  const head = el("div", "detail-head");
  const days = twDays(data);
  const delta = twDelta(sector, data);
  const path = (sector.share_path || []).slice(0, days);
  const thenShare = path.length ? path[path.length - 1] : sector.share_prev;
  head.append(el("h2", "", sector.name), el("span", `badge ${twSignal(sector, data)}`, twBadgeLabel(sector, data)));
  if (sector.leader) head.append(el("span", "leader-tag", leaderLabel(sector)));
  box.append(head);

  const metrics = el("div", "metrics");
  metrics.append(
    stat("今日比重", sector.share_now == null ? `${sector.share.toFixed(2)}%` : `${sector.share_now.toFixed(2)}%`),
    stat(days === 1 ? "上一交易日比重" : `${days} 日前比重`, thenShare == null ? "—" : `${thenShare.toFixed(2)}%`),
    stat("比重變化", delta == null ? "—" : `${signed(delta, 2)} 點`, tone(delta)),
    stat(days === 1 ? "加權漲跌" : `${days} 日加權漲跌`, signed(twReturn(sector, data), 2, "%"), tone(twReturn(sector, data))),
    stat("買盤位置", signed(sector.pressure, 0), tone(sector.pressure)),
    stat("量能（對昨日同時段）", sector.rvol == null ? "—" : `${sector.rvol.toFixed(2)} 倍`),
    stat("漲 / 跌家數", `${sector.up} / ${sector.down}`),
    stat("三大法人", sector.inst_value == null ? (data.live ? "收盤後" : "資料不完整") : money(sector.inst_value), tone(sector.inst_value))
  );
  box.append(metrics);
  box.append(el("p", "explain", "比重變化的單位是百分點，畫面上寫成「點」。資金移入要同時符合比重增加、而且加權價格上漲；資金移出要同時符合比重減少、而且加權價格下跌。只看到比重往一邊走、價格沒有同向時，標籤會改寫成比重增加或比重減少，不再寫持平。買盤位置：價格落在今天最高與最低之間的哪裡，+100 是收在最高、-100 是收在最低，用成交金額加權。這不是收盤價預估，也不是買賣訊號。"));
  const spark = renderSpark([...path].reverse(), sector.share, data.quote_date);
  if (spark) {
    box.append(el("p", "explain", `近 ${days} 日成交比重。最後一點是今天到目前為止的比重。`));
    box.append(spark);
  }

  box.append(el("h3", "", "候選名單"));
  box.append(
    el(
      "p",
      "explain",
      `候選名單依量能乘上成交金額排序，不是依預期報酬。資料日 ${data.quote_date} ${data.quote_time || ""}。條件：漲 0.5% 到 8.5%（不追漲停）、成交至少 5 千萬、價位在今日區間上半部、量能不低於昨天同時段，收盤後法人不能賣超。法人資料收盤後才公布，隔日開盤可能已經變動。`
    )
  );
  if (!sector.picks.length) {
    box.append(el("p", "muted", "這個族群目前沒有同時符合條件的股票。"));
  } else {
    const cards = el("div", "cards");
    for (const stock of sector.picks) {
      const card = el("div", "card");
      const top = el("div", "card-top");
      top.append(nameCell(stock.name, `${stock.code} · ${stock.market}`, stock.code), el("strong", tone(stock.change_pct), signed(stock.change_pct, 2, "%")));
      card.append(
        top,
        el("div", "muted", `${stock.price.toLocaleString("zh-Hant")} 元 · 成交 ${money(stock.value)}`),
        reasonList(stock.reasons),
        el("p", "muted", `風險：${riskText(stock)}`)
      );
      cards.append(card);
    }
    box.append(cards);
  }

  box.append(el("h3", "", "族群成交金額前幾名"));
  box.append(
    table(
      [
        { label: "股票", render: (s) => {
          const cell = nameCell(s.name, s.role ? `${s.code} · ${s.market} · ${s.role}` : `${s.code} · ${s.market}`, s.code);
          if (sector.leader && s.code === sector.leader.code) cell.append(el("span", "leader-tag", "龍頭"));
          return cell;
        } },
        { label: "股價", num: true, render: (s) => s.price.toLocaleString("zh-Hant") },
        { label: "漲跌", num: true, tone: (s) => s.change_pct, render: (s) => signed(s.change_pct, 2, "%") },
        { label: "成交（估）", num: true, render: (s) => money(s.value) },
        { label: "買盤位置", num: true, tone: (s) => s.pressure, render: (s) => signed(s.pressure, 0) },
        { label: "量能", num: true, render: (s) => (s.rvol == null ? "—" : `${s.rvol.toFixed(2)} 倍`) },
        { label: "連買", num: true, tone: (s) => s.inst_streak || 0, render: (s) => (s.inst_streak >= 2 ? `${s.inst_streak} 天` : "—") },
        { label: "法人", num: true, tone: (s) => s.inst_value, render: (s) => money(s.inst_value) },
      ],
      sector.stocks
    )
  );
}

/* US sectors */

function usSignal(sector, w) {
  const cmf = sector[`cmf${w}`];
  const ret = sector[`ret${w}`];
  if (cmf == null || ret == null) return "neutral";
  if (cmf >= 0.05 && ret > 0) return "inflow";
  if (cmf <= -0.05 && ret < 0) return "outflow";
  return "neutral";
}

function usPick(stock, w) {
  return (stock[`cmf${w}`] ?? 0) >= 0.05
    && (stock[`ret${w}`] ?? 0) > 0
    && (stock.rs20 ?? 0) > 0
    && (stock.rvol ?? 0) >= 0.9;
}

function renderUs() {
  const data = state.data.us;
  if (!data) return;
  const w = state.usWindow;
  const fine = data.fine || [];
  const useFine = state.usGroup === "fine" && fine.length > 0;
  if (state.usGroup === "fine" && !fine.length) state.usGroup = "sector";
  for (const chip of document.querySelectorAll("#us-groups .chip")) {
    chip.classList.toggle("active", chip.dataset.group === state.usGroup);
    chip.disabled = chip.dataset.group === "fine" && !fine.length;
  }
  const slider = $("#us-day-slider");
  slider.value = String(w);
  $("#us-day-label").textContent = `近 ${w} 日`;
  const bench = data.benchmark;
  $("#headline").textContent = `美股資料到 ${data.last_day}（美東），${data.live ? "盤中，按重新整理才更新" : "目前休市"}。以 SPY 當大盤比較。`;
  $("#us-explain").textContent = useFine
    ? `長條是近 ${w} 日 Chaikin 資金流強度，範圍 -1 到 +1，沒有金額單位。它用收盤落在當日高低點的位置乘上成交量，是量價代理，不是實際資金流入流出，也不是買賣訊號。細分產業用較窄的產業 ETF。點一列看成分股。`
    : `長條是近 ${w} 日 Chaikin 資金流強度，範圍 -1 到 +1，沒有金額單位。它用收盤落在當日高低點的位置乘上成交量，是量價代理，不是實際資金流入流出，也不是買賣訊號。大類是原本的產業 ETF。點一列看成分股。`;
  renderTemp($("#us-temp"), data.temperature);
  $("#us-stats").replaceChildren(
    stat("資料日（美東）", data.last_day || "—"),
    stat(`SPY ${w} 日`, signed(bench[`ret${w}`], 2, "%"), tone(bench[`ret${w}`])),
    stat(`SPY ${w} 日資金流強度`, `${signed(bench[`cmf${w}`], 2)}（-1 到 +1）`, tone(bench[`cmf${w}`])),
    stat("狀態", data.live ? "盤中" : "休市")
  );

  const sectors = [...(useFine ? fine : data.sectors)].sort((a, b) => (b[`cmf${w}`] ?? 0) - (a[`cmf${w}`] ?? 0));
  const key = state.selected.us;
  const pick = (sector) => {
    state.selected.us = sector.symbol;
    renderUs();
    scrollToDetail("#us-detail");
  };
  renderFlowChart(
    $("#us-flow"),
    sectors.map((sector) => ({
      sector,
      name: sector.label || sector.name,
      value: sector[`cmf${w}`],
      label: `${signed(sector[`cmf${w}`], 2)}`,
    })),
    key,
    (row) => row.sector.symbol,
    pick
  );
  renderMap(
    $("#us-map"),
    sectors,
    (s) => Math.max((s[`dollars${w}`] || 0) / 1e9 / w, 0.5),
    (s) => heat(s[`cmf${w}`], 0.25),
    (s) => [s.symbol, `資金流強度 ${signed(s[`cmf${w}`], 2)}（-1到+1）`, `漲跌 ${signed(s[`ret${w}`], 2, "%")}`, s.share == null ? "" : `相對 SPY 成交 ${s.share.toFixed(1)}%`],
    key,
    (s) => s.symbol,
    pick
  );
  const describe = (s) => `${s.symbol} · 資金流強度 ${signed(s[`cmf${w}`], 2)}（-1到+1） · ${signed(s[`ret${w}`], 2, "%")}`;
  renderFlowList($("#us-in"), sectors.filter((s) => usSignal(s, w) === "inflow").slice(0, 6), describe, pick);
  renderFlowList(
    $("#us-out"),
    sectors.filter((s) => usSignal(s, w) === "outflow").reverse().slice(0, 6),
    describe,
    pick
  );

  const selected = sectors.find((s) => s.symbol === key) || sectors[0];
  renderUsDetail(selected, w);
  renderNotes($("#us-notes"), data.notes);
}

function renderUsDetail(sector, w) {
  const box = $("#us-detail");
  box.replaceChildren();
  if (!sector) {
    box.append(el("p", "muted", "目前沒有可顯示的美股族群明細。可能是這次沒讀到產業 ETF 資料。"));
    return;
  }
  const days = w || state.usWindow;
  const signal = usSignal(sector, days);
  const head = el("div", "detail-head");
  head.append(el("h2", "", `${sector.label}（${sector.symbol}）`), el("span", `badge ${signal}`, SIGNAL_LABEL[signal]));
  if (sector.leader) head.append(el("span", "leader-tag", leaderLabel(sector)));
  box.append(head);

  const delta = (sector.share_deltas || [])[days - 1];
  const metrics = el("div", "metrics");
  metrics.append(
    stat(`近 ${days} 日漲跌`, signed(sector[`ret${days}`], 2, "%"), tone(sector[`ret${days}`])),
    stat(`近 ${days} 日資金流強度`, `${signed(sector[`cmf${days}`], 2)}（-1 到 +1）`, tone(sector[`cmf${days}`])),
    stat("相對 SPY 成交", sector.share == null ? "—" : `${sector.share.toFixed(2)}%`),
    stat("成交比重變化", delta == null ? "—" : `${signed(delta, 2)} 點`, tone(delta)),
    stat("20 日比大盤", signed(sector.rs20, 2, " 點"), tone(sector.rs20)),
    stat("今日量比", sector.rvol == null ? "—" : `${sector.rvol.toFixed(2)} 倍`)
  );
  box.append(metrics);
  box.append(el("p", "explain", "資金流強度是 Chaikin Money Flow：每天收盤落在高低區間的位置，乘上成交量再平均，結果在 -1 到 +1。正值代表收在高檔的量較多。這是量價代理，不是實際資金流入流出，也不是買賣訊號。"));
  const spark = renderSpark(sector.cmf_path, null, sector.symbol);
  if (spark) {
    box.append(el("p", "explain", "近 10 日每天的收盤位置。正的代表收在當日高檔，負的代表收在低檔。這不是收盤價預估。"));
    box.append(spark);
  }

  const picks = sector.stocks.filter((stock) => usPick(stock, days)).slice(0, 5);
  box.append(el("h3", "", "候選名單"));
  box.append(el("p", "explain", `候選名單依資金流強度排序，不是依預期報酬。條件：近 ${days} 日資金流強度至少 +0.05、這段期間上漲、20 日比 SPY 強、今天量不低於平常的 0.9 倍。這不是買進訊號。`));
  if (!picks.length) {
    box.append(el("p", "muted", "這個族群目前沒有同時符合條件的股票。"));
  } else {
    const cards = el("div", "cards");
    for (const stock of picks) {
      const card = el("div", "card");
      const top = el("div", "card-top");
      top.append(nameCell(stock.symbol, stock.name, stock.symbol), el("strong", tone(stock.ret1), signed(stock.ret1, 2, "%")));
      card.append(
        top,
        el("div", "muted", `$${stock.price}`),
        reasonList([
          `近 ${days} 日資金流強度 ${signed(stock[`cmf${days}`], 2)}`,
          `近 ${days} 日漲跌 ${signed(stock[`ret${days}`], 2, "%")}，20 日比大盤 ${signed(stock.rs20, 2)} 點`,
          `今日量是 20 日均量的 ${stock.rvol.toFixed(1)} 倍`,
        ]),
        el("p", "muted", `風險：${[
          stock.ret1 < 0 ? "今天收黑" : "",
          stock.rvol != null && stock.rvol < 1 ? "今天量低於 20 日均量" : "",
        ].filter(Boolean).join("；") || "目前資料沒有額外風險旗標"}`)
      );
      cards.append(card);
    }
    box.append(cards);
  }

  box.append(el("h3", "", "主要成分股"));
  box.append(
    table(
      [
        { label: "股票", render: (s) => {
          const cell = nameCell(s.symbol, s.name, s.symbol);
          if (sector.leader && s.symbol === sector.leader.symbol) cell.append(el("span", "leader-tag", "龍頭"));
          return cell;
        } },
        { label: "價格", num: true, render: (s) => (s.price == null ? "—" : `$${s.price}`) },
        { label: "1 日", num: true, tone: (s) => s.ret1, render: (s) => signed(s.ret1, 2, "%") },
        { label: `近 ${days} 日`, num: true, tone: (s) => s[`ret${days}`], render: (s) => signed(s[`ret${days}`], 2, "%") },
        { label: "20 日", num: true, tone: (s) => s.ret20, render: (s) => signed(s.ret20, 2, "%") },
        { label: `近 ${days} 日資金流強度`, num: true, tone: (s) => s[`cmf${days}`], render: (s) => `${signed(s[`cmf${days}`], 2)}` },
        { label: "20 日比大盤", num: true, tone: (s) => s.rs20, render: (s) => signed(s.rs20, 2) },
        { label: "量比", num: true, render: (s) => (s.rvol == null ? "—" : s.rvol.toFixed(2)) },
      ],
      [...sector.stocks].sort((a, b) => (b[`cmf${days}`] ?? 0) - (a[`cmf${days}`] ?? 0))
    )
  );
}

/* Taiwan institutional watchlist */

function renderScreen() {
  const data = state.data.screen;
  if (!data) return;
  $("#headline").textContent = `${data.headline} 行情日 ${data.quote_date}。法人資料收盤後才公布，隔日開盤可能已經變動。`;
  $("#screen-stats").replaceChildren(
    stat("行情日", data.quote_date),
    stat("法人資料", data.inst_date || (data.status === "loading" ? "讀取中" : "尚未公布")),
    stat("候選名單", `${data.market.suitable_count} 檔`),
    stat("上市成交金額", money(data.market.listed_value))
  );
  const marginView = state.screenList === "margin";
  $("#screen-rules").textContent = marginView
    ? `融資資料日 ${data.margin_date || "尚未公布"}。融資增加占當日成交至少 10%，且成交至少 1,000 張。前 20 日平均增加至少 20 張才標倍數。${data.margin_note || ""}`
    : `候選名單。排序依據：${data.mode === "aligned" ? "法人買超金額估計，由大到小" : "成交金額，由大到小"}，不是預期報酬。資料日 ${data.quote_date}，法人資料日 ${data.inst_date || "尚未公布"}。法人資料收盤後才公布，隔日開盤可能已經變動。篩選：${data.rules.join("；")}。${data.otc_note || ""}`;
  for (const chip of document.querySelectorAll(".subtabs .chip")) {
    chip.classList.toggle("active", chip.dataset.list === state.screenList);
  }
  const columns = marginView
    ? [
        { label: "股票", render: (r) => nameCell(r.name, `${r.code} · ${r.market}`, r.code) },
        { label: "股價", num: true, render: (r) => r.close.toLocaleString("zh-Hant") },
        { label: "漲跌", num: true, tone: (r) => r.change_pct, render: (r) => signed(r.change_pct, 2, "%") },
        { label: "融資增加", num: true, tone: (r) => r.margin_change, render: (r) => lotsText(r.margin_change) },
        { label: "成交", num: true, render: (r) => lotsText(r.volume_lots) },
        { label: "占成交", num: true, tone: (r) => r.margin_share, render: (r) => `${r.margin_share.toFixed(1)}%` },
        { label: "融資餘額", num: true, render: (r) => lotsText(r.margin_balance) },
        { label: "前20日平均", num: true, render: (r) => (r.margin_avg20 == null ? "—" : lotsText(r.margin_avg20)) },
        { label: "倍數", num: true, render: (r) => (r.margin_multiple == null ? "—" : `${r.margin_multiple.toFixed(1)} 倍`) },
        { label: "外資", num: true, tone: (r) => r.foreign_shares, render: (r) => lots(r.foreign_shares) },
        { label: "投信", num: true, tone: (r) => r.trust_shares, render: (r) => lots(r.trust_shares) },
        { label: "主題", render: (r) => r.themes || "—" },
      ]
    : [
        { label: "股票", render: (r) => nameCell(r.name, `${r.code} · ${r.market}`, r.code) },
        { label: "股價", num: true, render: (r) => r.close.toLocaleString("zh-Hant") },
        { label: "漲跌", num: true, tone: (r) => r.change_pct, render: (r) => signed(r.change_pct, 2, "%") },
        { label: "成交金額", num: true, render: (r) => money(r.trade_value) },
        { label: "連買", num: true, tone: (r) => r.inst_streak || 0, render: (r) => (r.inst_streak >= 2 ? `${r.inst_streak} 天` : "—") },
        { label: "外資", num: true, tone: (r) => r.foreign_shares, render: (r) => lots(r.foreign_shares) },
        { label: "投信", num: true, tone: (r) => r.trust_shares, render: (r) => lots(r.trust_shares) },
        { label: "自營", num: true, tone: (r) => r.dealer_shares, render: (r) => lots(r.dealer_shares) },
        { label: "法人估計", num: true, tone: (r) => r.inst_value, render: (r) => money(r.inst_value) },
        { label: "為什麼列出", render: (r) => reasonList(r.reasons) },
        { label: "風險", render: (r) => riskText(r) },
      ];
  $("#screen-table").replaceChildren(table(columns, data[state.screenList] || []));
}

/* Broker win-rate */

async function loadBrokerMonitor() {
  if (state.loading.brokersMonitor) return;
  state.loading.brokersMonitor = true;
  const btn = $("#broker-monitor-btn");
  if (btn) btn.disabled = true;
  const previous = state.data.brokersMonitor;
  if (previous) {
    if (state.view === "brokers") renderBrokerMonitor(previous);
    $("#status").textContent = `先顯示上次資料（${previous.generated_at}），新資料讀取中。`;
  } else {
    $("#headline").textContent = "正在檢查分點配對名單裡，哪些據點最近開始買入…";
    $("#status").textContent = "監控檢查中（只要幾秒）…";
  }
  try {
    const resp = await fetch("/api/tw/brokers/monitor", { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "監控失敗");
    state.data.brokersMonitor = data;
    state.stale.brokersMonitor = false;
    saveSnapshot("brokersMonitor", data);
    if (state.view === "brokers") {
      renderBrokerMonitor(data);
      $("#status").textContent = `監控更新：${data.generated_at}`;
    }
  } catch (err) {
    $("#status").textContent = state.data.brokersMonitor
      ? `更新失敗，仍顯示上次資料：${err.message}`
      : `監控失敗：${err.message}`;
  } finally {
    state.loading.brokersMonitor = false;
    if (btn) btn.disabled = false;
  }
}

function renderBrokerMonitor(data) {
  if (!data.pairs || !data.pairs.length) {
    $("#headline").textContent = "分點配對名單尚未建立，請先執行 discover_brokers.py 或點「即時掃描熱門中型股」。";
    $("#broker-stats").replaceChildren();
    $("#broker-table").replaceChildren();
    return;
  }
  const small = data.pairs.filter((row) => Number(row.sample_n ?? row.big_n3 ?? 0) < 20).length;
  $("#headline").textContent = `分點配對觀察（已累積掃描 ${data.scanned_stocks} 檔中型股，追蹤 ${data.total_pairs} 組）：其中 ${small} 組樣本少於 20 次，標成觀察中（樣本太少）。勝率是用挑出配對的同一段歷史計算，還沒有樣本外驗證，也不是買進訊號。${datedLabel(data.list_updated_at, "分點名單資料日")}。`;
  $("#broker-stats").replaceChildren(
    stat("累積已掃", `${data.scanned_stocks} 檔`),
    stat("配對", `${data.total_pairs} 組`),
    stat("樣本太少", `${small} 組`),
    stat("名單更新", data.list_updated_at ? datedLabel(data.list_updated_at, "").trim() : "—")
  );
  $("#broker-table").replaceChildren(
    table(
      [
        { label: "狀態", tone: (r) => (Number(r.sample_n ?? r.big_n3 ?? 0) < 20 ? 0 : r.followable ? 1 : r.signal_rank === 1 ? 0 : -1), render: (r) => `${pairStatusText(r)} · ${r.signal}` },
        { label: "股票", render: (r) => nameCell(r.name, `${r.code} · ${r.sector}`, r.code, { broker: r.broker, b: r.b, bhid: r.bhid, signal_date: r.signal_date || "" }) },
        { label: "特殊分點", render: (r) => r.broker },
        { label: "最新1日", num: true, tone: (r) => r.recent_1d, render: (r) => `${r.recent_1d > 0 ? "+" : ""}${r.recent_1d.toLocaleString("zh-Hant")} 張` },
        { label: "近3日淨買", num: true, tone: (r) => r.recent_3d, render: (r) => `${r.recent_3d > 0 ? "+" : ""}${r.recent_3d.toLocaleString("zh-Hant")} 張` },
        { label: "進場後", num: true, tone: (r) => r.gain_since, render: (r) => (r.gain_since == null ? "—" : signed(r.gain_since, 2, "%")) },
        { label: "距進場", num: true, render: (r) => (r.days_later == null ? "—" : `${r.days_later} 日`) },
        { label: "支撐", num: true, render: (r) => (r.support == null ? "—" : `${r.support}（${r.support_kind}）`) },
        { label: "技術", tone: (r) => (r.tech_status === "偏多" || r.tech_status === "站上月線" ? 1 : r.tech_status === "跌破支撐" || r.tech_status === "偏弱" ? -1 : 0), render: (r) => r.tech_status || "—" },
        { label: "近3次", render: (r) => (r.recent_seen ? `${r.recent_wins}/${r.recent_seen}` : "—") },
        { label: "沉寂間隔", num: true, tone: (r) => (r.quiet_gap || 0) - 15, render: (r) => (r.quiet_gap == null ? "—" : `${r.quiet_gap} 日`) },
        { label: "5年出沒", render: (r) => (r.buy_days_5y == null ? "—" : `${r.buy_days_5y}天 · 均沉${r.avg_gap ?? "—"}日`) },
        { label: "大買門檻", num: true, render: (r) => (r.big_thresh3 == null ? "—" : `≥${r.big_thresh3} 張`) },
        { label: "歷史3日勝率*", num: true, tone: (r) => (r.big_exwin3 || 50) - 50, render: (r) => sampleWinText(r.big_exwin3, r.big_n3) },
        { label: "3日加權超額*", num: true, tone: (r) => r.big_exwavg3 || 0, render: (r) => signed(r.big_exwavg3, 2, "%") },
        { label: "彈後續漲*", num: true, tone: (r) => (r.cont_given3 || 50) - 50, render: (r) => `${r.cont_given3}%` },
        { label: "專屬優勢*", num: true, tone: (r) => r.specificity || 0, render: (r) => (r.specificity == null ? "—" : `+${r.specificity}pp`) },
      ],
      data.pairs
    )
  );
}

async function loadBrokerScan() {
  if (state.loading.brokersScan) return;
  state.loading.brokersScan = true;
  const btn = $("#broker-scan-btn");
  btn.disabled = true;
  const previous = state.data.brokersScan;
  if (previous) {
    renderBrokerScan(previous);
    $("#status").textContent = `先顯示上次資料（${previous.generated_at}），新資料讀取中。`;
  } else {
    $("#headline").textContent = "正在掃描中型熱門股（成交金額 1～20 億）近 5 年「大買後 3 天」快速反彈勝率（首次約 20～40 秒，之後讀快取秒開）…";
    $("#status").textContent = "掃描中，請稍候。";
  }
  try {
    const resp = await fetch("/api/tw/brokers/scan", { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "掃描失敗");
    state.data.brokersScan = data;
    state.stale.brokersScan = false;
    saveSnapshot("brokersScan", data);
    renderBrokerScan(data);
    $("#status").textContent = `掃描完成：${data.generated_at}`;
  } catch (err) {
    $("#status").textContent = state.data.brokersScan
      ? `更新失敗，仍顯示上次資料：${err.message}`
      : `掃描失敗：${err.message}`;
  } finally {
    state.loading.brokersScan = false;
    btn.disabled = false;
  }
}

function renderBrokerScan(data) {
  $("#headline").textContent = `已掃描 ${data.scanned} 檔中型熱門股（成交金額 1～20 億），找出 ${data.picks.length} 筆「特殊據點近 5 日仍在買、大買後 3 天會快速反彈」的分點股票。`;
  $("#broker-stats").replaceChildren(
    stat("掃描檔數", `${data.scanned} 檔`),
    stat("符合筆數", `${data.picks.length} 筆`),
    stat("篩選門檻", "3日勝率≥52%・續漲≥55%"),
    stat("近期動向", "近 5 日淨買超")
  );
  $("#broker-table").replaceChildren(
    table(
      [
        { label: "股票", render: (r) => nameCell(r.name, `${r.code} · ${r.sector}`, r.code, { broker: r.broker, b: r.b, bhid: r.bhid }) },
        { label: "高勝率分點", render: (r) => r.broker },
        { label: "股價", num: true, render: (r) => r.price.toLocaleString("zh-Hant") },
        { label: "漲跌", num: true, tone: (r) => r.change_pct, render: (r) => signed(r.change_pct, 2, "%") },
        { label: "近5日買超", num: true, tone: (r) => r.recent_5d, render: (r) => `${r.recent_5d > 0 ? "+" : ""}${r.recent_5d.toLocaleString("zh-Hant")} 張` },
        { label: "大買3日勝率*", num: true, tone: (r) => (r.big_exwin3 || 50) - 50, render: (r) => (r.big_exwin3 == null ? "—" : `${sampleWinText(r.big_exwin3, r.big_n3)}，門檻 ≥${r.big_thresh3} 張`) },
        { label: "大買3日加權*", num: true, tone: (r) => r.big_exwavg3 || 0, render: (r) => signed(r.big_exwavg3, 2, "%") },
        { label: "3日急拉率*", num: true, tone: (r) => (r.fast3 || 0) - 20, render: (r) => (r.fast3 == null ? "—" : `${r.fast3}%`) },
        { label: "彈後續漲*", num: true, tone: (r) => (r.cont_given3 || 50) - 50, render: (r) => (r.cont_given3 == null ? "—" : `${r.cont_given3}% (${r.cont_n}次)`) },
        { label: "專屬優勢*", num: true, tone: (r) => r.specificity || 0, render: (r) => (r.specificity == null ? "—" : `${r.specificity > 0 ? "+" : ""}${r.specificity}pp`) },
        { label: "弱勢大買3日*", num: true, tone: (r) => (r.weak_big_exwin3 || 50) - 50, render: (r) => (r.weak_big_exwin3 == null ? "—" : sampleWinText(r.weak_big_exwin3, r.weak_big_n3)) },
      ],
      data.picks
    )
  );
}

async function loadBrokerSingle(code) {
  const clean = (code || $("#broker-input").value || "2330").trim().toUpperCase();
  $("#broker-input").value = clean;
  $("#broker-btn").disabled = true;
  const previous = state.data.brokersSingle;
  if (previous && previous.code === clean) {
    renderBrokerSingle(previous);
    $("#status").textContent = `先顯示上次資料（${previous.generated_at}），新資料讀取中。`;
  } else {
    $("#headline").textContent = `正在查詢 ${clean} 近 5 年主力分點勝率（看大買後 3 天反彈表現）…`;
    $("#status").textContent = "查詢中，約 5 秒。";
  }
  try {
    const resp = await fetch(`/api/tw/brokers?code=${encodeURIComponent(clean)}`, { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "查詢失敗");
    state.data.brokersSingle = data;
    state.stale.brokersSingle = false;
    saveSnapshot("brokersSingle", data);
    renderBrokerSingle(data);
    $("#status").textContent = `查詢完成：${data.generated_at}`;
  } catch (err) {
    $("#status").textContent = state.data.brokersSingle && state.data.brokersSingle.code === clean
      ? `更新失敗，仍顯示上次資料：${err.message}`
      : `查詢失敗：${err.message}`;
  } finally {
    $("#broker-btn").disabled = false;
  }
}

function renderBrokerSingle(data) {
  $("#headline").textContent = `${data.code} ${data.name} 近 5 年主力分點勝率排行（${data.period}，*超額 = 贏過台股大盤）。`;
  $("#broker-stats").replaceChildren(
    stat("股票", `${data.code} ${data.name}`),
    stat("最新收盤", `${data.last_close} 元`),
    stat("資料日", data.last_date),
    stat("分析分點", `${data.brokers.length} 家`)
  );
  $("#broker-table").replaceChildren(
    table(
      [
        { label: "主力分點", render: (r) => r.name },
        { label: "近5日淨買", num: true, tone: (r) => r.recent_5d, render: (r) => `${r.recent_5d > 0 ? "+" : ""}${r.recent_5d.toLocaleString("zh-Hant")} 張` },
        { label: "近20日淨買", num: true, tone: (r) => r.recent_20d, render: (r) => `${r.recent_20d > 0 ? "+" : ""}${r.recent_20d.toLocaleString("zh-Hant")} 張` },
        { label: "大買3日勝率*", num: true, tone: (r) => (r.big_exwin3 || 50) - 50, render: (r) => (r.big_exwin3 == null ? "—" : `${sampleWinText(r.big_exwin3, r.big_n3)}，門檻 ≥${r.big_thresh3} 張`) },
        { label: "大買3日加權*", num: true, tone: (r) => r.big_exwavg3 || 0, render: (r) => signed(r.big_exwavg3, 2, "%") },
        { label: "弱勢大買3日*", num: true, tone: (r) => (r.weak_big_exwin3 || 50) - 50, render: (r) => (r.weak_big_exwin3 == null ? "—" : sampleWinText(r.weak_big_exwin3, r.weak_big_n3)) },
        { label: "彈後續漲*", num: true, tone: (r) => (r.cont_given3 || 50) - 50, render: (r) => (r.cont_given3 == null ? "—" : `${r.cont_given3}% (${r.cont_n})`) },
        { label: "全部超額勝率20", num: true, tone: (r) => (r.buy_exwin20 || 50) - 50, render: (r) => (r.buy_exwin20 == null ? "—" : `${r.buy_exwin20}% (${r.buy_n20})`) },
        { label: "逐年超額勝率*", render: (r) => (r.yearly20 || []).filter((y) => y.win != null).map((y) => `${String(y.year).slice(2)}年 ${y.win}%`).join(" · ") || "—" },
        { label: "5日賣對率", num: true, render: (r) => (r.sell_win5 == null ? "—" : `${r.sell_win5}% (${r.sell_n5})`) },
      ],
      data.brokers
    )
  );
}

/* Watchlist */

function findWatchedStock(code) {
  const tw = state.data.tw;
  if (tw) {
    for (const sector of tw.sectors) {
      const hit = sector.stocks.find((s) => s.code === code);
      if (hit) {
        return {
          code,
          name: hit.name,
          group: `${sector.name}（${SIGNAL_LABEL[sector.signal]}）`,
          price: hit.price.toLocaleString("zh-Hant"),
          change: hit.change_pct,
          inst_value: hit.inst_value,
          extra: `三大法人 ${hit.inst_value == null ? "資料不完整" : money(hit.inst_value)} · ${sector.name} ${SIGNAL_LABEL[sector.signal] || "持平"}`,
        };
      }
    }
  }
  const us = state.data.us;
  if (us) {
    for (const sector of [...(us.fine || []), ...us.sectors]) {
      const hit = sector.stocks.find((s) => s.symbol === code);
      if (hit) {
        return {
          code,
          name: hit.name,
          group: `${sector.label}（${sector.symbol}）`,
          price: hit.price == null ? "—" : `$${hit.price}`,
          change: hit.ret1,
          extra: `5日資金流強度 ${signed(hit.cmf5, 2)}（-1到+1） · 20日比大盤 ${signed(hit.rs20, 2)}`,
        };
      }
    }
  }
  return { code, name: code, group: "尚未在已載入名單中", price: "—", change: null, extra: "請先開啟台股族群或美股族群載入行情" };
}

function renderWatch() {
  const list = getWatchlist();
  $("#headline").textContent = `自選股共 ${list.length} 檔，存在這台裝置的瀏覽器裡。`;
  const box = $("#watch-list");
  if (!list.length) {
    box.replaceChildren(el("p", "muted", "目前還沒有自選股。去台股族群、美股族群或法人名單點 ☆ 即可加入。"));
    return;
  }
  const rows = list.map(findWatchedStock);
  box.replaceChildren(
    table(
      [
        { label: "股票", render: (r) => nameCell(r.name, r.code, r.code) },
        { label: "所屬族群", render: (r) => r.group },
        { label: "股價", num: true, render: (r) => r.price },
        { label: "漲跌", num: true, tone: (r) => r.change || 0, render: (r) => (r.change == null ? "—" : signed(r.change, 2, "%")) },
        { label: "摘要", render: (r) => r.extra },
      ],
      rows
    )
  );
}

/* Loading and navigation */

const RENDERERS = { home: renderHome, tw: renderTw, us: renderUs, screen: renderScreen, watch: renderWatch };

function renderLive() {
  const data = state.data[state.view];
  const badge = $("#live");
  const live = Boolean(data && data.live);
  badge.hidden = !live;
  badge.textContent = live ? `盤中 · 資料時間 ${data.generated_at.slice(11, 16)}` : "";
}

async function load(view, quiet = false) {
  if (state.loading[view]) return;
  state.loading[view] = true;
  if (view === state.view) $("#refresh").disabled = true;
  if (!quiet && view === state.view) {
    $("#status").textContent = state.stale[view]
      ? `先顯示上次資料（${state.data[view].generated_at}），新資料讀取中。`
      : state.data[view]
        ? "更新中。"
        : view === "screen"
          ? "台股法人名單讀取中。這頁要等收盤行情、法人和融資資料，完成後才會換上。"
          : "第一次讀取全市場資料，大約要 15 到 40 秒。";
  }
  try {
    const response = await fetch(view === "home" ? ENDPOINTS.tw : ENDPOINTS[view], { cache: "no-store" });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "讀取失敗");
    const previous = state.data[view];
    if ((view === "tw" || view === "home") && previous && previous.quote_date && !payload.quote_date) {
      payload = {
        ...previous,
        stale: true,
        stale_generated_at: previous.generated_at,
        notes: [`先顯示上次資料（${previous.generated_at}），新資料讀取中。這不是此刻的即時結果。`, ...(previous.notes || [])],
      };
    }
    state.data[view] = payload;
    if (view === "home" || view === "tw") {
      state.data.home = payload;
      state.data.tw = payload;
    }
    state.stale[view] = Boolean(payload.stale);
    if (payload.quote_date || (view !== "tw" && view !== "home")) saveSnapshot(view === "home" ? "tw" : view, payload);
    if (view === state.view) {
      RENDERERS[view]();
      $("#status").textContent = payload.stale
        ? `先顯示上次資料（${payload.stale_generated_at || payload.generated_at}），新資料讀取中。`
        : `更新時間 ${payload.generated_at}`;
      if (payload.stale || payload.status === "loading" || payload.status === "preliminary" || payload.refreshing || payload.sections_pending) {
        setTimeout(() => {
          if (state.view === view) load(view, true);
        }, 2500);
      }
    }
  } catch (error) {
    if (view === state.view) {
      $("#status").textContent = state.data[view]
        ? `更新失敗，仍顯示上次資料：${error.message}`
        : `讀取失敗：${error.message}`;
    }
  } finally {
    state.loading[view] = false;
    if (view === state.view) {
      $("#refresh").disabled = false;
      renderLive();
    }
  }
}

function show(view) {
  state.view = view;
  for (const tab of document.querySelectorAll(".tab")) tab.classList.toggle("active", tab.dataset.view === view);
  for (const name of ["home", "tw", "us", "screen", "brokers", "watch"]) $(`#view-${name}`).hidden = name !== view;
  if (view === "brokers") {
    if (state.data.brokersMonitor) {
      renderBrokerMonitor(state.data.brokersMonitor);
      $("#status").textContent = state.stale.brokersMonitor
        ? `先顯示上次資料（${state.data.brokersMonitor.generated_at}），新資料讀取中。`
        : `監控更新：${state.data.brokersMonitor.generated_at}`;
      if (state.stale.brokersMonitor) loadBrokerMonitor();
    } else if (state.data.brokersScan) {
      renderBrokerScan(state.data.brokersScan);
      $("#status").textContent = state.stale.brokersScan
        ? `先顯示上次資料（${state.data.brokersScan.generated_at}），新資料讀取中。`
        : `掃描完成：${state.data.brokersScan.generated_at}`;
      if (state.stale.brokersScan) loadBrokerScan();
    } else if (state.data.brokersSingle) {
      renderBrokerSingle(state.data.brokersSingle);
      $("#status").textContent = state.stale.brokersSingle
        ? `先顯示上次資料（${state.data.brokersSingle.generated_at}），新資料讀取中。`
        : `查詢完成：${state.data.brokersSingle.generated_at}`;
      if (state.stale.brokersSingle) loadBrokerSingle(state.data.brokersSingle.code);
    } else {
      loadBrokerMonitor();
    }
    renderLive();
    return;
  }
  if (view === "watch") {
    renderWatch();
    const waiting = !state.data.tw || state.stale.tw || !state.data.us || state.stale.us;
    $("#status").textContent = waiting
      ? "先顯示上次自選資料，新資料讀取中。"
      : "自選股已儲存於本機瀏覽器。";
    if (waiting) {
      Promise.all([
        !state.data.tw || state.stale.tw ? load("tw", true) : Promise.resolve(),
        !state.data.us || state.stale.us ? load("us", true) : Promise.resolve(),
      ]).then(() => {
        if (state.view !== "watch") return;
        renderWatch();
        $("#status").textContent = state.stale.tw || state.stale.us
          ? "更新失敗，仍顯示上次自選資料。"
          : "自選股已更新。";
      });
    }
    renderLive();
    return;
  }
  if (view === "home" && state.data.tw && !state.data.home) state.data.home = state.data.tw;
  if (state.data[view]) {
    RENDERERS[view]();
    $("#status").textContent = state.stale[view]
      ? `先顯示上次資料（${state.data[view].generated_at}），新資料讀取中。`
      : `更新時間 ${state.data[view].generated_at}`;
  } else {
    $("#headline").textContent = "讀取中。";
    $("#status").textContent = view === "screen"
      ? "台股法人名單讀取中。這頁要等收盤行情、法人和融資資料，完成後才會換上。"
      : "第一次讀取全市場資料，大約要 15 到 40 秒。";
  }
  renderLive();
  if (!state.data[view] || state.stale[view]) load(view);
}

function addWatchFromInput() {
  const input = $("#watch-input");
  const code = (input.value || "").trim().toUpperCase();
  if (!code) return;
  if (!isWatched(code)) toggleWatch(code);
  input.value = "";
  renderWatch();
}

$("#watch-add-btn").addEventListener("click", addWatchFromInput);
$("#watch-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") addWatchFromInput();
});
$("#broker-monitor-btn").addEventListener("click", loadBrokerMonitor);
$("#broker-scan-btn").addEventListener("click", loadBrokerScan);
$("#chart-close").addEventListener("click", () => { $("#chart-modal").hidden = true; });
$("#chart-modal").addEventListener("click", (e) => { if (e.target.id === "chart-modal") $("#chart-modal").hidden = true; });
$("#broker-btn").addEventListener("click", () => loadBrokerSingle());
$("#broker-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadBrokerSingle();
});
for (const chip of document.querySelectorAll("#broker-presets .chip")) {
  chip.addEventListener("click", () => loadBrokerSingle(chip.dataset.code));
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => show(tab.dataset.view));
}
for (const chip of document.querySelectorAll("#us-groups .chip")) {
  chip.addEventListener("click", () => {
    state.usGroup = chip.dataset.group;
    state.selected.us = null;
    renderUs();
  });
}
$("#us-day-slider").addEventListener("input", () => {
  state.usWindow = Number($("#us-day-slider").value) || 1;
  renderUs();
});
for (const chip of document.querySelectorAll("#tw-groups .chip")) {
  chip.addEventListener("click", () => {
    state.twGroup = chip.dataset.group;
    state.selected.tw = null;
    renderTw();
  });
}
$("#tw-day-slider").addEventListener("input", () => {
  state.twDays = Number($("#tw-day-slider").value) || 1;
  renderTw();
});
for (const chip of document.querySelectorAll(".subtabs .chip")) {
  chip.addEventListener("click", () => {
    state.screenList = chip.dataset.list;
    renderScreen();
  });
}
$("#refresh").addEventListener("click", () => {
  if (state.view === "brokers") loadBrokerMonitor();
  else if (state.view === "watch") {
    renderWatch();
    $("#status").textContent = "先顯示上次自選資料，新資料讀取中。";
    Promise.all([load("tw", true), load("us", true)]).then(() => {
      if (state.view !== "watch") return;
      renderWatch();
      $("#status").textContent = state.stale.tw || state.stale.us
        ? "更新失敗，仍顯示上次自選資料。"
        : "自選股已更新。";
    });
  } else load(state.view);
});

restoreSnapshots();
show("home");
