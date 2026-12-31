/* 广州 IMAX 选厅助手前端逻辑（零外部构建依赖） */

(() => {
  const state = {
    config: null,
    originInfo: null,
    refScreen: {
      width_m: 23.55,
      height_m: 12.31,
      area_m2: 289.9,
      name: "美亚影城(云门店)",
      envelope_width_m: 23.55,
      envelope_height_m: 12.5,
      min_area_m2: 107.08,
      ranked_total: 31,
    },
    movies: [],
    cachedMovies: [],
    board: null,
    selectedName: null,
    activeTier: "ALL",
    activeDistrict: "ALL",
    cinemaQuery: "",
    onlyWithShows: false,
    sortBy: "value",
    pollTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function showToast(msg, kind = "info") {
    const box = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${kind === "err" ? "err" : kind === "ok" ? "ok" : ""}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3800);
  }

  function tierBadgeInfo(c) {
    if (c.tier === "COLA_12CH") return { cls: "badge-cola", text: "CoLa 激光" };
    if (c.tier === "LASER_XT") return { cls: "badge-xt", text: "Laser XT" };
    if (c.maoyan_laser_detected) return { cls: "badge-laser-up", text: "激光(猫眼标)" };
    return { cls: "badge-xenon", text: "数字氙灯" };
  }

  function tierStrokeColor(c) {
    if (c.tier === "COLA_12CH") return "#38BDF8";
    if (c.tier === "LASER_XT") return "#10B981";
    if (c.maoyan_laser_detected) return "#7DD3FC";
    return "#94A3B8";
  }

  function sizeRankMeta(c) {
    if (c.size_rank == null) {
      return { cls: "rank-small", short: "待核", full: "尺寸待核实" };
    }
    const r = Number(c.size_rank);
    const total = c.size_ranked_total || state.refScreen.ranked_total || 31;
    const tiedTxt = c.size_rank_tied ? "并列" : "";
    const cls = r <= 5 ? "rank-top" : r <= 20 ? "rank-mid" : "rank-small";
    return {
      cls,
      short: `#${r}${c.size_rank_tied ? "=" : ""}`,
      full: `尺寸 #${r}${tiedTxt}/${total}`,
    };
  }

  /**
   * 严格 1:1 真实物理米制比例银幕对比 SVG（零截断，左下角原点对齐）。
   * - 外包参考框采用全广州所有有效银幕的最大宽(23.55m)×最大高(12.50m)，保证无任何银幕溢出或被裁切。
   * - 所有影院共用同一个 pxPerMeter 缩放系数，横向比宽、纵向比高、整体比面积完全真实。
   */
  function buildScreenSvg(c, svgW, svgH, detailed = false) {
    const envW = Number(state.refScreen.envelope_width_m || 23.55);
    const envH = Number(state.refScreen.envelope_height_m || 12.50);
    const maxAreaW = Number(state.refScreen.width_m || 23.55);
    const maxAreaH = Number(state.refScreen.height_m || 12.31);

    const padL = detailed ? 36 : 5;
    const padR = detailed ? 18 : 5;
    const padT = detailed ? 20 : 5;
    const padB = detailed ? 38 : 5;
    const availW = svgW - padL - padR;
    const availH = svgH - padT - padB;
    const pxPerM = Math.min(availW / envW, availH / envH);

    const bw = envW * pxPerM;
    const bh = envH * pxPerM;
    const ox = padL + (availW - bw) / 2;   // 物理原点 X (0m)
    const oy = padT + (availH - bh) / 2 + bh; // 物理原点 Y (0m，底边)
    const topY = oy - bh;

    // 5m 网格线
    const gridLines = [];
    for (let xM = 5; xM < envW; xM += 5) {
      const gx = ox + xM * pxPerM;
      gridLines.push(
        `<line x1="${gx.toFixed(1)}" y1="${topY.toFixed(1)}" x2="${gx.toFixed(1)}" y2="${oy.toFixed(1)}" stroke="rgba(100,116,139,0.20)" stroke-width="0.8"/>`
      );
    }
    for (let yM = 5; yM < envH; yM += 5) {
      const gy = oy - yM * pxPerM;
      gridLines.push(
        `<line x1="${ox.toFixed(1)}" y1="${gy.toFixed(1)}" x2="${(ox + bw).toFixed(1)}" y2="${gy.toFixed(1)}" stroke="rgba(100,116,139,0.20)" stroke-width="0.8"/>`
      );
    }

    // 详细视图绘制米制坐标轴刻度 + 美亚最大面积参照轮廓
    let axisMarkup = "";
    if (detailed) {
      const xTicks = [0, 5, 10, 15, envW];
      xTicks.forEach((xm) => {
        const tx = ox + xm * pxPerM;
        const lbl = xm === envW ? `${envW.toFixed(2)}m` : `${xm}`;
        axisMarkup += `<line x1="${tx.toFixed(1)}" y1="${oy.toFixed(1)}" x2="${tx.toFixed(1)}" y2="${(oy + 4).toFixed(1)}" stroke="#475569" stroke-width="1"/>`;
        axisMarkup += `<text x="${tx.toFixed(1)}" y="${(oy + 14).toFixed(1)}" fill="#7C8FA8" font-size="9.5" text-anchor="${xm === envW ? "end" : xm === 0 ? "start" : "middle"}" font-family="ui-monospace, monospace">${lbl}</text>`;
      });
      const yTicks = [0, 5, 10, envH];
      yTicks.forEach((ym) => {
        const ty = oy - ym * pxPerM;
        const lbl = ym === envH ? `${envH.toFixed(1)}` : `${ym}`;
        axisMarkup += `<line x1="${(ox - 4).toFixed(1)}" y1="${ty.toFixed(1)}" x2="${ox.toFixed(1)}" y2="${ty.toFixed(1)}" stroke="#475569" stroke-width="1"/>`;
        axisMarkup += `<text x="${(ox - 6).toFixed(1)}" y="${(ty + 3).toFixed(1)}" fill="#7C8FA8" font-size="9.5" text-anchor="end" font-family="ui-monospace, monospace">${lbl}</text>`;
      });
      // 美亚最大商业幕参考虚线轮廓（当当前不是美亚时作为参照）
      const mw = maxAreaW * pxPerM;
      const mh = maxAreaH * pxPerM;
      axisMarkup += `<rect x="${ox.toFixed(1)}" y="${(oy - mh).toFixed(1)}" width="${mw.toFixed(1)}" height="${mh.toFixed(1)}" fill="none" stroke="rgba(245,158,11,0.35)" stroke-dasharray="2 2" stroke-width="1"/>`;
      axisMarkup += `<text x="${(ox + bw).toFixed(1)}" y="${(topY - 6).toFixed(1)}" fill="#7C8FA8" font-size="9.5" text-anchor="end">包络 ${envW.toFixed(2)}×${envH.toFixed(2)}m · 琥珀虚线: #1 美亚 ${maxAreaW.toFixed(2)}×${maxAreaH.toFixed(2)}m</text>`;
    }

    if (!c.width_m || !c.height_m) {
      return `
        <svg viewBox="0 0 ${svgW} ${svgH}" width="${svgW}" height="${svgH}" aria-label="银幕尺寸待核实">
          ${gridLines.join("")}
          <rect x="${ox.toFixed(1)}" y="${topY.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}"
                rx="1.5" fill="rgba(148,163,184,0.04)" stroke="#475569" stroke-dasharray="3 2.5" stroke-width="1"/>
          ${axisMarkup}
          <text x="${(ox + bw / 2).toFixed(1)}" y="${(oy - bh / 2 + 4).toFixed(1)}"
                fill="#64748B" font-size="${detailed ? 12 : 9.5}" text-anchor="middle">尺寸待核实</text>
        </svg>`;
    }

    // 严格按物理米制换算，不做 clamp/min 截断
    const cw = Number(c.width_m) * pxPerM;
    const ch = Number(c.height_m) * pxPerM;
    const cx = ox;
    const cy = oy - ch;
    const stroke = tierStrokeColor(c);
    const fillAlpha = c.tier === "XENON" && !c.maoyan_laser_detected ? "0.24" : "0.30";
    const fillRgb =
      c.tier === "COLA_12CH" ? "56,189,248" :
      c.tier === "LASER_XT" ? "16,185,129" :
      c.maoyan_laser_detected ? "125,211,252" : "148,163,184";

    const wTxt = Number(c.width_m).toFixed(2);
    const hTxt = Number(c.height_m).toFixed(2);
    const rankMeta = sizeRankMeta(c);

    let labelMarkup = "";
    if (detailed) {
      const innerSize = cw > 110 ? 12.5 : 10.5;
      labelMarkup = `
        <text x="${(cx + cw / 2).toFixed(1)}" y="${(cy + ch / 2 + 4).toFixed(1)}" fill="#F1F5F9" font-size="${innerSize}" font-weight="700"
              text-anchor="middle" font-family="ui-monospace, monospace">
          ${wTxt}×${hTxt}m
        </text>
        <text x="${(ox + bw / 2).toFixed(1)}" y="${(oy + 30).toFixed(1)}" fill="${stroke}" font-size="11" font-weight="600" text-anchor="middle">
          ${rankMeta.full} · 面积 ${c.area_m2 != null ? Number(c.area_m2).toFixed(1) : "--"}m² (${c.area_pct_of_max ?? "--"}%) · ${esc(c.aspect_ratio || "")}
        </text>`;
    }

    return `
      <svg viewBox="0 0 ${svgW} ${svgH}" width="${svgW}" height="${svgH}" aria-label="1:1真实比例银幕对比图">
        ${gridLines.join("")}
        <rect x="${ox.toFixed(1)}" y="${topY.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}"
              rx="1" fill="none" stroke="#475569" stroke-dasharray="3 2.5" stroke-width="${detailed ? 1.1 : 0.9}"/>
        ${axisMarkup}
        <rect x="${cx.toFixed(1)}" y="${cy.toFixed(1)}" width="${cw.toFixed(1)}" height="${ch.toFixed(1)}"
              rx="1.2" fill="rgba(${fillRgb},${fillAlpha})" stroke="${stroke}" stroke-width="${detailed ? 2.1 : 1.5}"/>
        ${labelMarkup}
      </svg>`;
  }

  function formatMovieOptions(extraList = []) {
    const sel = $("movieSelect");
    const prevVal = sel.value;
    const seen = new Set();
    const merged = [];

    // 先把已缓存影片放最前，标注“已缓存”
    for (const cm of state.cachedMovies) {
      if (!cm.movie_id || seen.has(String(cm.movie_id))) continue;
      seen.add(String(cm.movie_id));
      merged.push({
        id: cm.movie_id,
        name: cm.movie_name,
        has_imax: true,
        tag: `已缓存 ${cm.date}`,
        defaultDate: cm.date,
      });
    }
    for (const m of [...extraList, ...state.movies]) {
      if (!m || !m.id || seen.has(String(m.id))) continue;
      seen.add(String(m.id));
      merged.push({
        id: m.id,
        name: m.name,
        has_imax: m.has_imax,
        tag: m.has_imax ? "IMAX" : "",
        defaultDate: m.release_date || "",
      });
    }

    sel.innerHTML = merged
      .map((m) => {
        const suffix = m.tag ? ` [${m.tag}]` : "";
        return `<option value="${esc(m.id)}" data-name="${esc(m.name)}" data-date="${esc(m.defaultDate || "")}">${esc(m.name)}${esc(suffix)}</option>`;
      })
      .join("");

    if (prevVal && merged.some((m) => String(m.id) === String(prevVal))) {
      sel.value = prevVal;
    }
  }

  function getSelectedMovie() {
    const sel = $("movieSelect");
    const opt = sel.options[sel.selectedIndex];
    if (!opt) return { movie_id: null, movie_name: "" };
    return {
      movie_id: opt.value,
      movie_name: opt.getAttribute("data-name") || opt.textContent,
    };
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  async function loadBoard(movieId, date) {
    const params = new URLSearchParams();
    if (movieId) params.set("movie_id", movieId);
    if (date) params.set("date", date);
    const data = await apiJson(`/api/board?${params.toString()}`);
    state.board = data;
    state.config = data.config;
    state.originInfo = data.origin_info;
    if (data.reference_screen) state.refScreen = data.reference_screen;

    // 更新行政区下拉
    const dSel = $("districtSelect");
    const oldD = dSel.value;
    dSel.innerHTML = `<option value="ALL">全部行政区</option>` +
      (data.districts || []).map((d) => `<option value="${esc(d)}">${esc(d)}</option>`).join("");
    if ([...dSel.options].some((o) => o.value === oldD)) dSel.value = oldD;

    renderHeaderStatus();
    renderKpis();
    renderList();

    // 默认选中第一条（或保持原选中）
    const filtered = getFilteredSortedCinemas();
    if (state.selectedName && data.cinemas.some((c) => c.shp_name === state.selectedName)) {
      renderInspector(data.cinemas.find((c) => c.shp_name === state.selectedName));
    } else if (filtered.length > 0) {
      state.selectedName = filtered[0].shp_name;
      renderList();
      renderInspector(filtered[0]);
    } else {
      renderInspector(null);
    }
  }

  function renderHeaderStatus() {
    const b = state.board;
    if (!b) return;
    const stats = b.transit_cache_stats || { total: 32, cached: 0, missing: 32 };
    const dot = $("cacheDot");
    dot.classList.toggle("ok", stats.missing === 0 && stats.total > 0);

    $("originLabelText").textContent = `起点：${b.origin_info?.label || "广州大学生活区"}`;
    $("transitCacheText").textContent = `公交缓存 ${stats.cached}/${stats.total} 家`;

    const hasKey = Boolean(b.config?.active_key_set);
    const prov = (b.config?.provider || "amap").toUpperCase();
    $("apiModeText").textContent = hasKey
      ? `${prov} 已配置 · 当前浏览 0 次 API 消耗`
      : `未配地图 Key（仅直线距离）· 可点右上角配置`;

    if (b.movie?.price_cached) {
      $("priceCacheText").textContent = `票价缓存：${b.movie.movie_name} ${b.movie.date}（${b.movie.price_fetched_at || ""}）`;
    } else {
      $("priceCacheText").textContent = `当前电影/日期尚无本地票价缓存，点击「刷新猫眼票价」获取`;
    }

    const missBtn = $("btnFetchMissingTransit");
    if (stats.missing === 0) {
      missBtn.textContent = "公交已全部缓存";
      missBtn.disabled = !hasKey;
    } else {
      missBtn.textContent = `补齐缺失公交路线（预计${stats.missing}次API）`;
      missBtn.disabled = !hasKey;
    }
    $("btnRefreshAllTransit").disabled = !hasKey;
  }

  function renderKpis() {
    const s = state.board?.summary || {};
    $("kpiWithShows").textContent = `${s.with_shows_count ?? 0} / ${s.total_cinemas ?? 32}`;
    $("kpiLowestPrice").textContent = s.lowest_price != null ? `¥${Number(s.lowest_price).toFixed(1)}` : "--";
    $("kpiFastestTime").textContent = s.fastest_transit_min != null ? `${Number(s.fastest_transit_min).toFixed(0)} 分钟` : "未缓存";
    $("kpiLaserCount").textContent = `${s.laser_count ?? 0} 家`;
    const maxA = state.refScreen.max_area_m2 ?? state.refScreen.area_m2;
    const minA = state.refScreen.min_area_m2;
    $("kpiRefScreen").textContent = maxA != null && minA != null
      ? `${Number(maxA).toFixed(1)} / ${Number(minA).toFixed(1)}m²`
      : `${state.refScreen.width_m}×${state.refScreen.height_m}m`;
  }

  function getFilteredSortedCinemas() {
    const list = (state.board?.cinemas || []).slice();
    const q = state.cinemaQuery.trim().toLowerCase();

    const filtered = list.filter((c) => {
      if (state.activeTier === "COLA_12CH" && c.tier !== "COLA_12CH") return false;
      if (state.activeTier === "LASER_XT" && c.tier !== "LASER_XT") return false;
      if (state.activeTier === "ANY_LASER" && c.tier === "XENON" && !c.maoyan_laser_detected) return false;
      if (state.activeTier === "XENON" && (c.tier !== "XENON" || c.maoyan_laser_detected)) return false;
      if (state.activeDistrict !== "ALL" && c.district !== state.activeDistrict) return false;
      if (state.onlyWithShows && c.imax_show_count <= 0) return false;
      if (q) {
        const hay = `${c.shp_name} ${c.maoyan_name} ${c.maoyan_addr} ${c.district} ${c.upgrade_note}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const numAsc = (a, b, k) => {
      const av = a[k] == null ? Infinity : Number(a[k]);
      const bv = b[k] == null ? Infinity : Number(b[k]);
      return av - bv;
    };
    const numDesc = (a, b, k) => {
      const av = a[k] == null ? -Infinity : Number(a[k]);
      const bv = b[k] == null ? -Infinity : Number(b[k]);
      return bv - av;
    };

    filtered.sort((a, b) => {
      switch (state.sortBy) {
        case "price":
          return numAsc(a, b, "imax_min_price") || numAsc(a, b, "transit_min") || numAsc(a, b, "straight_km");
        case "duration":
          return numAsc(a, b, "transit_min") || numAsc(a, b, "straight_km") || numAsc(a, b, "imax_min_price");
        case "distance":
          return numAsc(a, b, "transit_km") || numAsc(a, b, "straight_km");
        case "area":
          return numDesc(a, b, "area_m2") || numAsc(a, b, "imax_min_price");
        case "tier":
          return numAsc(a, b, "tier_rank") || numDesc(a, b, "area_m2") || numAsc(a, b, "imax_min_price");
        case "straight":
          return numAsc(a, b, "straight_km") || numAsc(a, b, "imax_min_price");
        default: // value
          return numDesc(a, b, "value_score") || numAsc(a, b, "tier_rank") || numDesc(a, b, "area_m2");
      }
    });
    return filtered;
  }

  function renderList() {
    const items = getFilteredSortedCinemas();
    $("visibleCountText").textContent = `显示 ${items.length} / ${state.board?.cinemas?.length || 32} 家影院`;
    const box = $("cinemaList");

    if (items.length === 0) {
      box.innerHTML = `<div class="inspector-empty">当前筛选条件下没有匹配影院，可切换等级或取消“仅看有排片”。</div>`;
      return;
    }

    box.innerHTML = items
      .map((c) => {
        const badge = tierBadgeInfo(c);
        const rankMeta = sizeRankMeta(c);
        const selected = c.shp_name === state.selectedName ? "selected" : "";
        const miniSvg = buildScreenSvg(c, 114, 62, false);
        const dimLabel = c.width_m && c.height_m
          ? `${Number(c.width_m).toFixed(2)}×${Number(c.height_m).toFixed(2)}m`
          : "待核实";

        const priceHtml =
          c.imax_min_price != null
            ? `<span class="metric-primary gold">¥${Number(c.imax_min_price).toFixed(1)}</span>
               <span class="metric-sub">${c.imax_min_vip_price != null ? `会员¥${Number(c.imax_min_vip_price).toFixed(1)} · ` : ""}${c.imax_show_count}场</span>`
            : `<span class="metric-primary muted">${c.price_loaded ? "无排片" : "未查价"}</span>
               <span class="metric-sub">${c.price_loaded ? "待开预售" : "点刷新票价"}</span>`;

        // 公交时间紧贴距离展示
        const distHtml =
          c.transit_min != null
            ? `<div class="commute-inline">
                 <span class="metric-primary cyan">${Number(c.transit_min).toFixed(0)}分</span>
                 <span class="commute-sep">·</span>
                 <span class="commute-dist">${Number(c.transit_km).toFixed(1)}km</span>
               </div>
               <span class="metric-sub">${c.transit_cost_yuan != null ? `¥${c.transit_cost_yuan} · ` : ""}${c.transfer_count ?? 0}换乘 · 直线${Number(c.straight_km).toFixed(1)}km</span>`
            : `<div class="commute-inline">
                 <span class="commute-dist">直线 ${c.straight_km != null ? `${Number(c.straight_km).toFixed(1)}km` : "--"}</span>
                 <span class="commute-pending-tag" title="配置地图 Key 后点击顶部「补齐缺失公交路线」获取最短时间">待缓公交</span>
               </div>
               <span class="metric-sub">点顶部补齐最短公交时间</span>`;

        const routeLineHtml =
          c.transit_cached && c.route_summary
            ? `<div class="cinema-route-line" title="${esc(c.route_summary)}">公交：${esc(c.route_summary)}</div>`
            : `<div class="cinema-route-line pending">${esc(c.upgrade_note || c.maoyan_addr || c.spec_source || "")}</div>`;

        return `
          <article class="cinema-card ${selected}" role="listitem" data-name="${esc(c.shp_name)}" tabindex="0">
            <div class="screen-mini">
              <div class="screen-mini-svg-wrap">${miniSvg}</div>
              <span class="screen-mini-cap">${esc(dimLabel)}</span>
            </div>
            <div class="cinema-main">
              <div class="cinema-title-row">
                <span class="cinema-name">${esc(c.shp_name)}</span>
                <span class="rank-pill ${rankMeta.cls}" title="${esc(rankMeta.full)}">${esc(rankMeta.full)}</span>
                <span class="badge ${badge.cls}">${esc(badge.text)}</span>
                <span class="badge badge-district">${esc(c.district)}</span>
              </div>
              <div class="cinema-specs-line">
                <span class="mono">${c.area_m2 != null ? `${c.area_m2} m² (${c.area_pct_of_max}%)` : "面积待核实"}</span>
                <span>${esc(c.sound || "6声道")}</span>
                ${c.aspect_ratio ? `<span class="mono">${esc(c.aspect_ratio)}</span>` : ""}
                ${c.value_score != null ? `<span class="score-pill">综合分 <strong class="mono">${c.value_score}</strong></span>` : ""}
              </div>
              ${routeLineHtml}
            </div>
            <div class="col-metric">${distHtml}</div>
            <div class="col-metric">${priceHtml}</div>
          </article>`;
      })
      .join("");
  }

  function buildNavUrls(c) {
    const o = state.originInfo || { lon: 113.3688, lat: 23.0445, label: "广州大学生活区" };
    const originName = encodeURIComponent(o.label.replace(/\[.*\]/, "") || "广州大学生活区");
    const destName = encodeURIComponent(c.maoyan_name || c.shp_name);
    const amapUrl = `https://uri.amap.com/navigation?from=${o.lon},${o.lat},${originName}&to=${c.dest_lon},${c.dest_lat},${destName}&mode=bus&policy=0&src=imax_helper`;
    const baiduUrl = `https://api.map.baidu.com/direction?origin=latlng:${o.lat},${o.lon}|name:${originName}&destination=latlng:${c.dest_lat},${c.dest_lon}|name:${destName}&mode=transit&coord_type=gcj02&region=广州&output=html&src=imax_helper`;
    return { amapUrl, baiduUrl };
  }

  function renderInspector(c) {
    const empty = $("inspectorEmpty");
    const body = $("inspectorBody");
    if (!c) {
      empty.classList.remove("hidden");
      body.classList.add("hidden");
      return;
    }
    empty.classList.add("hidden");
    body.classList.remove("hidden");

    const badge = tierBadgeInfo(c);
    const rankMeta = sizeRankMeta(c);
    const bigSvg = buildScreenSvg(c, 348, 206, true);
    const { amapUrl, baiduUrl } = buildNavUrls(c);

    const routeBlock = c.transit_cached
      ? `<div class="route-card">
           <div class="route-dual-kpis">
             <div class="route-kpi-box">
               <span>最短公交时间</span>
               <strong class="cyan">${Number(c.transit_min).toFixed(0)} 分钟</strong>
             </div>
             <div class="route-kpi-box">
               <span>公共交通距离</span>
               <strong>${Number(c.transit_km).toFixed(2)} km</strong>
             </div>
           </div>
           <div class="route-stats">
             ${c.transit_cost_yuan != null ? `<span class="gold">票价 ¥${c.transit_cost_yuan}</span>` : ""}
             <span>换乘 ${c.transfer_count ?? 0} 次</span>
             <span>步行 ${c.walking_m ?? "--"}m</span>
             ${c.candidate_count ? `<span class="muted">共比选${c.candidate_count}方案</span>` : ""}
           </div>
           <div class="route-steps">${esc(c.route_summary)}</div>
           <div class="muted" style="font-size:10.5px;margin-top:5px;">缓存时间：${esc(c.transit_fetched_at || "本地缓存")} · 来源：${esc(c.transit_provider.toUpperCase())}</div>
         </div>`
      : `<div class="route-card">
           <div class="route-dual-kpis">
             <div class="route-kpi-box">
               <span>最短公交时间</span>
               <strong class="muted">待缓存</strong>
             </div>
             <div class="route-kpi-box">
               <span>直线参考距离</span>
               <strong>${c.straight_km ?? "--"} km</strong>
             </div>
           </div>
           <div class="route-steps">配置高德/百度 Key 后点击上方「补齐缺失公交路线」，结果将永久缓存省额度。</div>
         </div>`;

    const showsBlock =
      (c.imax_shows || []).length > 0
        ? `<table class="shows-table">
             <thead><tr><th>时间</th><th>影厅 / 版本</th><th class="num">售价</th><th class="num">会员</th></tr></thead>
             <tbody>
               ${c.imax_shows
                 .map(
                   (sh) => `
                   <tr>
                     <td class="mono">${esc(sh.show_time)}</td>
                     <td>${esc(sh.hall)}<div class="muted" style="font-size:10.5px">${esc(sh.lang)} ${esc(sh.version)}</div></td>
                     <td class="num gold">${sh.sell_price != null ? `¥${Number(sh.sell_price).toFixed(1)}` : "--"}</td>
                     <td class="num">${sh.vip_price != null ? `¥${Number(sh.vip_price).toFixed(1)}` : "--"}</td>
                   </tr>`
                 )
                 .join("")}
             </tbody>
           </table>`
        : `<div class="muted" style="font-size:12px;">${esc(c.show_times_summary || (c.price_loaded ? "当日暂无 IMAX 场次" : "尚未抓取该影片票价，请点顶部「刷新猫眼票价」"))}</div>`;

    body.innerHTML = `
      <div class="ins-header">
        <div class="cinema-title-row">
          <span class="rank-pill ${rankMeta.cls}">${esc(rankMeta.full)}</span>
          <span class="badge ${badge.cls}">${esc(badge.text)}</span>
          <span class="badge badge-district">${esc(c.district)}</span>
          ${c.user_edited ? `<span class="badge badge-xt">已手动校订</span>` : ""}
        </div>
        <h2>${esc(c.shp_name)}</h2>
        <div class="muted" style="font-size:11.5px;">${esc(c.maoyan_addr || c.maoyan_name || "待抓取猫眼地址信息")}</div>
      </div>

      <div class="ins-section">
        <div class="ins-sec-title">
          <span>银幕等比例对比</span>
          <button type="button" class="btn btn-ghost btn-sm" id="btnToggleSpecEdit">编辑参数</button>
        </div>
        <div class="screen-compare-box">${bigSvg}</div>
        <div class="spec-grid">
          <div class="spec-cell"><span>宽 × 高</span><strong>${c.width_m && c.height_m ? `${Number(c.width_m).toFixed(2)}×${Number(c.height_m).toFixed(2)}m` : "待核实"}</strong></div>
          <div class="spec-cell"><span>银幕面积</span><strong>${c.area_m2 != null ? `${c.area_m2} m²` : "待核实"}</strong></div>
          <div class="spec-cell"><span>音响 / 座位数</span><strong>${esc(c.sound || "--")}${c.seats ? ` · ${c.seats}座` : ""}</strong></div>
        </div>
        ${c.upgrade_note ? `<div class="muted" style="font-size:11.3px;margin-top:7px;">备注：${esc(c.upgrade_note)}</div>` : ""}

        <form id="specEditForm" class="spec-edit-form hidden">
          <div class="spec-edit-grid">
            <label class="field"><span>银幕宽 (m)</span><input id="editWidth" type="number" step="0.01" value="${c.width_m ?? ""}" /></label>
            <label class="field"><span>银幕高 (m)</span><input id="editHeight" type="number" step="0.01" value="${c.height_m ?? ""}" /></label>
          </div>
          <div class="spec-edit-grid">
            <label class="field"><span>IMAX 等级</span>
              <select id="editTier">
                <option value="COLA_12CH" ${c.tier === "COLA_12CH" ? "selected" : ""}>CoLa 二代激光</option>
                <option value="LASER_XT" ${c.tier === "LASER_XT" ? "selected" : ""}>Laser XT 单机激光</option>
                <option value="XENON" ${c.tier === "XENON" ? "selected" : ""}>数字氙灯 Xenon</option>
              </select>
            </label>
            <label class="field"><span>声道</span><input id="editSound" type="text" value="${esc(c.sound || "")}" /></label>
          </div>
          <label class="field"><span>备注</span><input id="editNote" type="text" value="${esc(c.upgrade_note || "")}" /></label>
          <div style="display:flex;justify-content:flex-end;gap:6px;">
            <button type="button" class="btn btn-ghost btn-sm" id="btnCancelSpecEdit">取消</button>
            <button type="submit" class="btn btn-primary btn-sm">保存规格</button>
          </div>
        </form>
      </div>

      <div class="ins-section">
        <div class="ins-sec-title"><span>公共交通最短时间方案</span><span class="mono">直线 ${c.straight_km ?? "--"}km</span></div>
        ${routeBlock}
        <div class="nav-links">
          <a class="nav-link" href="${amapUrl}" target="_blank" rel="noopener noreferrer">在高德打开公交导航 ↗</a>
          <a class="nav-link" href="${baiduUrl}" target="_blank" rel="noopener noreferrer">在百度打开公交导航 ↗</a>
        </div>
      </div>

      <div class="ins-section">
        <div class="ins-sec-title">
          <span>当日 IMAX 场次与票价 <span class="mono" style="margin-left:4px;font-weight:500;">${c.imax_show_count} 场</span></span>
          <button type="button" class="btn btn-ghost btn-sm" id="btnRefreshSingleCinema" title="仅请求这一家影院排片，减少触发风控概率">仅刷新这一家</button>
        </div>
        ${showsBlock}
      </div>

      <div class="ins-section">
        <div class="ins-sec-title"><span>数据来源与坐标核查</span></div>
        <div class="meta-kv">
          <span>目标坐标 (GCJ-02)：<span class="mono">${c.dest_lon}, ${c.dest_lat}</span></span>
          <span>坐标来源：${esc(c.coord_note)}${c.coord_diff_m != null ? ` · 与猫眼差 <span class="mono">${c.coord_diff_m}m</span>` : ""}</span>
          <span>规格来源：${esc(c.spec_source || "待核实")}</span>
          <span>原 Shapefile 标注：${esc(c.imax_system_shp || "--")}</span>
        </div>
      </div>
    `;

    const singleBtn = $("btnRefreshSingleCinema");
    if (singleBtn) {
      singleBtn.onclick = async () => {
        const { movie_id, movie_name } = getSelectedMovie();
        const date = $("dateInput").value;
        if (!movie_id || !date) {
          showToast("请先选择影片和观影日期", "err");
          return;
        }
        singleBtn.disabled = true;
        singleBtn.textContent = "刷新中...";
        try {
          const { result } = await apiJson("/api/crawl-cinema", {
            method: "POST",
            body: JSON.stringify({
              shp_name: c.shp_name,
              movie_id: Number(movie_id),
              movie_name,
              date,
            }),
          });
          const pTxt = result.imax_min_price != null ? `最低 ¥${Number(result.imax_min_price).toFixed(1)}` : "当前无排片";
          showToast(`已刷新 ${c.shp_name}：${result.imax_show_count} 场（${pTxt}）`, "ok");
          const boot = await apiJson("/api/bootstrap");
          state.cachedMovies = boot.cached_movies || [];
          formatMovieOptions();
          await loadBoard(movie_id, date);
        } catch (err) {
          showToast(err.message, "err");
        } finally {
          singleBtn.disabled = false;
          singleBtn.textContent = "仅刷新这一家";
        }
      };
    }

    $("btnToggleSpecEdit").onclick = () => $("specEditForm").classList.toggle("hidden");
    $("btnCancelSpecEdit").onclick = () => $("specEditForm").classList.add("hidden");
    $("specEditForm").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await apiJson("/api/specs", {
          method: "POST",
          body: JSON.stringify({
            shp_name: c.shp_name,
            width_m: $("editWidth").value,
            height_m: $("editHeight").value,
            tier: $("editTier").value,
            sound: $("editSound").value,
            upgrade_note: $("editNote").value,
          }),
        });
        showToast("银幕规格已保存到本地", "ok");
        const { movie_id } = getSelectedMovie();
        await loadBoard(movie_id, $("dateInput").value);
      } catch (err) {
        showToast(err.message, "err");
      }
    };
  }

  function pollTask(taskId, onDone) {
    if (state.pollTimer) clearInterval(state.pollTimer);
    const banner = $("taskBanner");
    banner.classList.remove("hidden");

    const tick = async () => {
      try {
        const { task } = await apiJson(`/api/tasks/${taskId}`);
        const pct = task.total > 0 ? Math.min(100, Math.round((task.done / task.total) * 100)) : 5;
        $("taskMessage").textContent = task.message || "处理中...";
        $("taskCount").textContent = `${task.done}/${task.total}`;
        $("taskProgressBar").style.width = `${pct}%`;

        if (task.status === "done") {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          showToast(task.message || "任务完成", "ok");
          setTimeout(() => banner.classList.add("hidden"), 1600);
          if (onDone) await onDone(task);
        } else if (task.status === "error") {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          showToast(task.error || "任务失败", "err");
          $("taskMessage").textContent = task.error || "任务失败";
        }
      } catch (err) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        showToast(err.message, "err");
      }
    };

    tick();
    state.pollTimer = setInterval(tick, 900);
  }

  function openSettings() {
    const cfg = state.config || {};
    $("cfgProvider").value = cfg.provider || "amap";
    $("cfgAmapKey").value = "";
    $("cfgBaiduAk").value = "";
    $("amapKeyStatus").textContent = cfg.amap_key_set ? `（已配置 ${cfg.amap_key_masked}）` : "（未配置）";
    $("baiduAkStatus").textContent = cfg.baidu_ak_set ? `（已配置 ${cfg.baidu_ak_masked}）` : "（未配置）";
    $("cfgOrigin").value = cfg.origin || "广州大学生活区";
    $("cfgDepartTime").value = cfg.depart_time || "14:00";
    $("cfgCoordSource").value = cfg.coord_source || "auto";
    $("settingsFeedback").classList.add("hidden");
    $("settingsModal").classList.remove("hidden");
  }

  function closeSettings() {
    $("settingsModal").classList.add("hidden");
  }

  function showSettingsFeedback(msg, isOk) {
    const fb = $("settingsFeedback");
    fb.textContent = msg;
    fb.className = `feedback ${isOk ? "ok" : "err"}`;
    fb.classList.remove("hidden");
  }

  function bindEvents() {
    $("movieSelect").addEventListener("change", () => {
      const sel = $("movieSelect");
      const opt = sel.options[sel.selectedIndex];
      const defDate = opt?.getAttribute("data-date");
      if (defDate && /^\d{4}-\d{2}-\d{2}$/.test(defDate)) {
        $("dateInput").value = defDate;
      }
      const { movie_id } = getSelectedMovie();
      loadBoard(movie_id, $("dateInput").value);
    });

    $("dateInput").addEventListener("change", () => {
      const { movie_id } = getSelectedMovie();
      loadBoard(movie_id, $("dateInput").value);
    });

    const doMovieSearch = async () => {
      const kw = $("movieSearchInput").value.trim();
      if (!kw) return;
      try {
        const { movies } = await apiJson(`/api/movies?kw=${encodeURIComponent(kw)}`);
        if (!movies || movies.length === 0) {
          showToast(`未找到与「${kw}」匹配的影片`, "err");
          return;
        }
        formatMovieOptions(movies);
        $("movieSelect").value = String(movies[0].id);
        if (movies[0].release_date && /^\d{4}-\d{2}-\d{2}$/.test(movies[0].release_date)) {
          $("dateInput").value = movies[0].release_date;
        }
        showToast(`已选中：${movies[0].name}，点击「刷新猫眼票价」即可抓取`, "ok");
        await loadBoard(movies[0].id, $("dateInput").value);
      } catch (err) {
        showToast(err.message, "err");
      }
    };
    $("btnSearchMovie").onclick = doMovieSearch;
    $("movieSearchInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        doMovieSearch();
      }
    });

    $("btnCrawlPrices").onclick = async () => {
      const { movie_id, movie_name } = getSelectedMovie();
      const date = $("dateInput").value;
      if (!movie_id || !date) {
        showToast("请先选择影片和观影日期", "err");
        return;
      }
      try {
        const { task } = await apiJson("/api/crawl-prices", {
          method: "POST",
          body: JSON.stringify({ movie_id: Number(movie_id), movie_name, date }),
        });
        pollTask(task.id, async () => {
          const boot = await apiJson("/api/bootstrap");
          state.cachedMovies = boot.cached_movies || [];
          formatMovieOptions();
          await loadBoard(movie_id, date);
        });
      } catch (err) {
        showToast(err.message, "err");
      }
    };

    $("btnFetchMissingTransit").onclick = async () => {
      try {
        const { task } = await apiJson("/api/fetch-transit", {
          method: "POST",
          body: JSON.stringify({ mode: "missing" }),
        });
        pollTask(task.id, async () => {
          const { movie_id } = getSelectedMovie();
          await loadBoard(movie_id, $("dateInput").value);
        });
      } catch (err) {
        showToast(err.message, "err");
      }
    };

    $("btnRefreshAllTransit").onclick = async () => {
      const total = state.board?.transit_cache_stats?.total || 32;
      if (!window.confirm(`强制重算将忽略本地缓存，对全部 ${total} 家影院重新调用地图 API（预计消耗 ${total} 次额度），确认继续？`)) {
        return;
      }
      try {
        const { task } = await apiJson("/api/fetch-transit", {
          method: "POST",
          body: JSON.stringify({ mode: "all" }),
        });
        pollTask(task.id, async () => {
          const { movie_id } = getSelectedMovie();
          await loadBoard(movie_id, $("dateInput").value);
        });
      } catch (err) {
        showToast(err.message, "err");
      }
    };

    const doExport = (fmt) => {
      const { movie_id } = getSelectedMovie();
      const date = $("dateInput").value;
      const params = new URLSearchParams({ format: fmt });
      if (movie_id) params.set("movie_id", movie_id);
      if (date) params.set("date", date);
      window.location.href = `/api/export?${params.toString()}`;
    };
    $("btnExportXlsx").onclick = () => doExport("xlsx");
    $("btnExportCsv").onclick = () => doExport("csv");

    $("tierChips").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".chip");
      if (!btn) return;
      state.activeTier = btn.getAttribute("data-tier");
      document.querySelectorAll("#tierChips .chip").forEach((b) => b.classList.toggle("active", b === btn));
      renderList();
    });

    $("districtSelect").onchange = (ev) => { state.activeDistrict = ev.target.value; renderList(); };
    $("cinemaSearchInput").oninput = (ev) => { state.cinemaQuery = ev.target.value; renderList(); };
    $("onlyWithShows").onchange = (ev) => { state.onlyWithShows = ev.target.checked; renderList(); };
    $("sortSelect").onchange = (ev) => { state.sortBy = ev.target.value; renderList(); };

    const handleSelect = (ev) => {
      const card = ev.target.closest(".cinema-card");
      if (!card) return;
      const name = card.getAttribute("data-name");
      state.selectedName = name;
      renderList();
      const item = (state.board?.cinemas || []).find((c) => c.shp_name === name);
      renderInspector(item || null);
    };
    $("cinemaList").addEventListener("click", handleSelect);
    $("cinemaList").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        handleSelect(ev);
      }
    });

    $("btnOpenSettings").onclick = openSettings;
    $("btnCloseSettings").onclick = closeSettings;
    $("settingsModal").addEventListener("click", (ev) => {
      if (ev.target === $("settingsModal")) closeSettings();
    });

    $("settingsForm").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        const res = await apiJson("/api/settings", {
          method: "POST",
          body: JSON.stringify({
            provider: $("cfgProvider").value,
            amap_key: $("cfgAmapKey").value.trim(),
            baidu_ak: $("cfgBaiduAk").value.trim(),
            origin: $("cfgOrigin").value.trim(),
            depart_time: $("cfgDepartTime").value,
            coord_source: $("cfgCoordSource").value,
          }),
        });
        state.config = res.config;
        state.originInfo = res.origin_info;
        const msg = res.origin_info?.error
          ? `设置已保存，但起点解析提醒：${res.origin_info.error}`
          : `已保存，起点：${res.origin_info?.label || ""}`;
        showSettingsFeedback(msg, !res.origin_info?.error);
        const { movie_id } = getSelectedMovie();
        await loadBoard(movie_id, $("dateInput").value);
      } catch (err) {
        showSettingsFeedback(err.message, false);
      }
    };

    $("btnTestMapApi").onclick = async () => {
      try {
        const res = await apiJson("/api/test-map-api", { method: "POST" });
        showSettingsFeedback(
          `连通成功（消耗 1 次 API）：${res.origin_label} (${res.lon.toFixed(5)}, ${res.lat.toFixed(5)})`,
          true
        );
      } catch (err) {
        showSettingsFeedback(err.message, false);
      }
    };
  }

  async function init() {
    if (window.location.protocol === "file:") {
      const box = $("cinemaList");
      const tip = "检测到直接双击打开了 HTML 文件，请改为双击项目根目录的「启动广州IMAX选厅助手.bat」，然后访问 http://127.0.0.1:5178";
      $("priceCacheText").textContent = tip;
      if (box) {
        box.innerHTML = `<div class="inspector-empty" style="color:#F59E0B;border:1px solid #F59E0B;border-radius:10px;padding:24px;">${esc(tip)}</div>`;
      }
      return;
    }
    bindEvents();
    try {
      const boot = await apiJson("/api/bootstrap");
      state.config = boot.config;
      state.originInfo = boot.origin_info;
      if (boot.reference_screen) state.refScreen = boot.reference_screen;
      state.cachedMovies = boot.cached_movies || [];

      const def = boot.default_selection;
      formatMovieOptions();
      if (def) {
        $("movieSelect").value = String(def.movie_id);
        $("dateInput").value = def.date;
        await loadBoard(def.movie_id, def.date);
      } else {
        const today = new Date().toISOString().slice(0, 10);
        $("dateInput").value = today;
        await loadBoard(null, today);
      }

      // 异步拉取猫眼当前热映列表，不阻塞首屏缓存展示
      apiJson("/api/movies")
        .then((res) => {
          state.movies = res.movies || [];
          formatMovieOptions();
        })
        .catch(() => {});
    } catch (err) {
      showToast(`初始化失败：${err.message}`, "err");
    }
  }

  init();
})();
