(function () {
  const $ = (selector) => document.querySelector(selector);
  const state = { data: null, list: "pass", loading: false, growthOnly: false, sortGrowth: false };

  function moneyYi(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return `${(Number(value) / 1e8).toFixed(1)} 億美元`;
  }

  function pct(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return `${(Number(value) * 100).toFixed(1)}%`;
  }

  function statusText(status) {
    return { pass: "通過", fail: "未通過", nodata: "沒有資料", na: "不適用" }[status] || status;
  }

  function render() {
    const data = state.data;
    if (!data) return;
    $("#hold-universe").textContent = data.universe
      ? `${data.universe.label || ""}。目前流動範圍 ${data.universe.count || 0} 檔。`
      : (data.error || "");
    const test = data.test || {};
    const one = ((test.horizons || {})["1"]) || {};
    const three = ((test.horizons || {})["3"]) || {};
    const oneText = one.avg_portfolio == null ? "—" : `${(one.avg_portfolio * 100).toFixed(2)}%`;
    const oneSpy = one.avg_spy == null ? "—" : `${(one.avg_spy * 100).toFixed(2)}%`;
    const threeText = three.avg_portfolio == null ? "—" : `${(three.avg_portfolio * 100).toFixed(2)}%`;
    const threeSpy = three.avg_spy == null ? "—" : `${(three.avg_spy * 100).toFixed(2)}%`;
    $("#hold-test").textContent = `這套篩選還沒有被證明比 SPY 更好。持有 1 年 ${oneText}，SPY ${oneSpy}；持有 3 年 ${threeText}，SPY ${threeSpy}。多數下市公司不在樣本裡，而且只用價格報酬。這是風險過濾，不是買進清單。`;
    let rows = [ ...(((data.lists || {})[state.list]) || []) ];
    if (state.growthOnly) rows = rows.filter((row) => Number(row.revenue_yoy) >= 0.20);
    if (state.sortGrowth) rows.sort((a, b) => (Number(b.revenue_yoy) || -999) - (Number(a.revenue_yoy) || -999));
    const wrap = $("#hold-table");
    wrap.replaceChildren();
    if (!rows.length) {
      wrap.append(Object.assign(document.createElement("p"), { className: "muted", textContent: data.error || "這個名單目前是空的。" }));
      return;
    }
    for (const row of rows) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "hold-row";
      const title = document.createElement("strong");
      title.textContent = `${row.ticker || ""} ${row.name || ""}`;
      const nums = document.createElement("span");
      nums.className = "muted";
      nums.textContent = `營收 ${moneyYi(row.revenue_ttm)} · 年增 ${pct(row.revenue_yoy)} · 營業現金流 ${moneyYi(row.ocf_ttm)} · 自由現金流 ${moneyYi(row.fcf_ttm)}`;
      const sentence = document.createElement("span");
      sentence.textContent = row.sentence || "";
      button.append(title, nums, sentence);
      button.addEventListener("click", () => openDetail(row.ticker));
      wrap.append(button);
    }
  }

  function renderDetail(company) {
    const box = $("#hold-detail");
    box.hidden = false;
    box.replaceChildren();
    const head = document.createElement("h2");
    head.textContent = `${company.ticker || ""} ${company.name || ""}`;
    const sentence = document.createElement("p");
    sentence.textContent = company.sentence || "";
    const meta = document.createElement("p");
    meta.className = "muted";
    meta.textContent = `財報期間 ${company.period || "未標示"}，申報日 ${company.filed || "未標示"}，股價日 ${company.price_date || "未標示"}。`;
    box.append(head, sentence, meta);
    for (const check of company.checks || []) {
      const line = document.createElement("p");
      line.textContent = `${check.label}：${statusText(check.status)}。${check.detail || ""} 期間 ${check.period || "未標示"}。`;
      box.append(line);
    }
    const sources = document.createElement("p");
    sources.className = "muted";
    sources.textContent = "資料來源：";
    for (const source of company.sources || []) {
      const link = document.createElement("a");
      link.href = source.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = source.label || "來源";
      sources.append(link, document.createTextNode(" "));
    }
    box.append(sources);
    box.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function holdSelected() {
    const view = document.querySelector("#view-hold");
    return Boolean(view && !view.hidden);
  }

  async function openDetail(ticker) {
    if (holdSelected()) $("#status").textContent = `讀取 ${ticker} 的檢查。`;
    try {
      const response = await fetch(`/api/hold/lookup?ticker=${encodeURIComponent(ticker)}`, { cache: "no-store" });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "讀取失敗");
      renderDetail(payload);
      if (holdSelected()) $("#status").textContent = `${ticker} 的檢查已列出。`;
    } catch (error) {
      if (holdSelected()) $("#status").textContent = `讀取失敗：${error.message}`;
    }
  }

  function holdStatusText() {
    const data = state.data;
    if (!data) return "";
    return data.generated_at ? `更新時間 ${data.generated_at}` : (data.error || "");
  }

  function paintHoldChrome(status) {
    if (!holdSelected()) return;
    $("#headline").textContent = "中長期選股";
    if (status != null) $("#status").textContent = status;
  }

  async function load(force) {
    if (state.data && !force) {
      render();
      paintHoldChrome(holdStatusText());
      return;
    }
    paintHoldChrome(state.loading || force || !state.data ? "中長期選股讀取中。" : holdStatusText());
    if (state.loading) return;
    state.loading = true;
    paintHoldChrome("中長期選股讀取中。");
    try {
      const response = await fetch("/api/hold", { cache: "no-store" });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "讀取失敗");
      state.data = payload;
      render();
      paintHoldChrome(holdStatusText());
    } catch (error) {
      paintHoldChrome(`讀取失敗：${error.message}`);
    } finally {
      state.loading = false;
    }
  }

  async function lookupFromInput() {
    const ticker = ($("#hold-input").value || "").trim();
    if (!ticker) return;
    await openDetail(ticker);
  }

  window.FlowdeskHold = {
    show() { load(false); },
    reload() { load(true); },
  };

  for (const chip of document.querySelectorAll("#hold-lists .chip")) {
    chip.addEventListener("click", () => {
      state.list = chip.dataset.list;
      for (const other of document.querySelectorAll("#hold-lists .chip")) other.classList.toggle("active", other === chip);
      render();
    });
  }
  $("#hold-growth-filter").addEventListener("click", () => {
    state.growthOnly = !state.growthOnly;
    $("#hold-growth-filter").classList.toggle("active", state.growthOnly);
    render();
  });
  $("#hold-growth-sort").addEventListener("click", () => {
    state.sortGrowth = !state.sortGrowth;
    $("#hold-growth-sort").classList.toggle("active", state.sortGrowth);
    render();
  });
  $("#hold-lookup-btn").addEventListener("click", lookupFromInput);
  $("#hold-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter") lookupFromInput();
  });
})();
