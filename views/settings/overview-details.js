(() => {
  "use strict";

  const labels = {
    above_threshold: "超过阈值", below_threshold: "低于阈值", already_answered: "近期已回复",
    duplicate: "重复事件", command: "命令", host_wake: "宿主唤醒", directed_chat: "定向聊天",
    affect_out_of_range: "情绪超出范围", native_active_reply: "宿主已启用原生随机接话",
    calibration_required: "当前阈值未校准", not_target: "不在目标群", active_run: "已有回复进行中",
    cooldown_global: "全局冷却中", cooldown_session: "群冷却中", cooldown_user: "用户冷却中",
    budget_hour: "小时额度用尽", budget_day: "每日额度用尽", occupied: "群接话占位中",
    provider_disabled: "宿主模型已关闭", blocked: "命中排除名单", not_whitelisted: "不在白名单",
    empty_message: "消息为空", off_hours: "不在活跃时段", score: "主动接话", shadow: "影子试算",
    name: "本地名称唤醒", name_llm: "当前会话模型判断", name_llm_reply: "模型建议回应",
    name_provider: "指定聊天模型判断", name_decision: "专用决策模型判断",
    name_provider_not_selected: "未选择判断聊天模型",
    name_llm_skip: "模型建议不回应", name_llm_timeout: "名称判断超时",
    name_llm_unavailable: "名称判断模型不可用", name_llm_invalid: "名称判断结果无效",
    name_provider_disabled: "宿主模型已关闭", name_rate_limited: "名称判断或唤醒次数已达上限",
    reserved: "已预留", started: "生成中", completed: "生成完成", failed: "失败",
    unknown: "未知", not_observed: "尚无反馈",
  };
  const yes = (value) => value ? "是" : "否";
  const label = (value) => labels[value] || value || "—";
  const limit = (value) => value === -1 ? "不限" : value === 0 ? "禁止" : value;
  const localTime = (stamp) => stamp ? new Date(stamp * 1000).toLocaleString() : "—";

  function node(tag, text, className) {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    if (className) item.className = className;
    return item;
  }

  function metricList(rows, className = "metrics") {
    const group = node("dl", undefined, className);
    for (const [title, value] of rows) {
      const item = node("div", undefined, "metric");
      item.append(node("dt", title), node("dd", value ?? "—"));
      group.append(item);
    }
    return group;
  }

  function metrics(target, rows) {
    target.append(metricList(rows));
  }

  const RANGES = [["24h", "24 小时"], ["7d", "7 天"], ["all", "全部"]];
  const fixed = (value, digits = 3) => value == null ? "—" : value.toFixed(digits);
  const percent = (value) => value == null ? "—" : (value * 100).toFixed(1) + "%";

  function rangeSwitch(current) {
    const nav = node("div", undefined, "section-nav section-nav--compact range");
    for (const [value, text] of RANGES) {
      const button = node("button", text);
      button.type = "button";
      if (value === current) button.setAttribute("aria-current", "true");
      button.addEventListener("click", () => nav.dispatchEvent(
        new CustomEvent("window-change", { detail: value, bubbles: true }),
      ));
      nav.append(button);
    }
    return nav;
  }

  function histogram(data) {
    const shell = node("div", undefined, "histogram-shell");
    const chart = node("div", undefined, "histogram");
    const peak = Math.max(1, ...data.bins.map((bin) => bin.count));
    for (const bin of data.bins) {
      const bar = node("div", undefined, "histogram-bar");
      bar.style.height = (bin.count / peak) * 100 + "%";
      bar.title = bin.from.toFixed(2) + "–" + bin.to.toFixed(2) + "：" + bin.count + " 条";
      if (!bin.count) bar.dataset.empty = "true";
      if (bin.from <= data.threshold && data.threshold < bin.to) bar.dataset.threshold = "true";
      chart.append(bar);
    }
    const marker = node("div", undefined, "histogram-marker");
    marker.style.left = (data.threshold * 100).toFixed(2) + "%";
    marker.title = "当前阈值 " + fixed(data.threshold, 2);
    marker.append(node("span", fixed(data.threshold, 2)));
    chart.append(marker);
    const axis = node("div", undefined, "histogram-axis");
    axis.append(node("span", "0.00"), node("span", fixed(data.threshold, 2) + " 阈值"), node("span", "1.00"));
    shell.append(chart, axis);
    return shell;
  }

  function distribution(target, data) {
    if (!data) return;
    const section = node("section", undefined, "distribution");
    const head = node("div", undefined, "chart-head");
    head.append(node("h3", "评分分布"));
    head.append(rangeSwitch(data.window));
    section.append(head);
    section.append(metricList([
      ["有效样本", data.count ?? 0],
      ["平均分", fixed(data.mean)],
      ["中位数", fixed(data.median)],
      ["P90", fixed(data.p90)],
      ["过阈值", (data.above ?? 0) + " 条 · " + percent(data.aboveRatio)],
    ], "metrics compact"));
    if (data.count) {
      section.append(histogram(data));
    } else {
      section.append(node("p", "当前窗口没有可比较的样本；预热阶段样本不可比，已单独排除。", "hint"));
    }
    const notes = [];
    if (data.warmup) notes.push("已排除 " + data.warmup + " 条预热样本");
    if (data.sources) {
      notes.push("来源 " + Object.entries(data.sources)
        .map(([name, count]) => (name || "未知") + " " + count).join(" / "));
    }
    if (notes.length) section.append(node("p", notes.join("；"), "hint"));
    table(section, "按原因分组", ["原因", "条数", "平均", "中位数"],
      data.byReason?.map((item) => [
        label(item.reason), item.count, fixed(item.mean), fixed(item.median),
      ]));
    target.append(section);
  }

  const SVG = "http://www.w3.org/2000/svg";

  function svgNode(tag, attributes) {
    const item = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
    return item;
  }

  function curves(target, data, catalog) {
    if (!data?.groups?.length) return;
    const section = node("section", undefined, "distribution");
    const head = node("div", undefined, "chart-head");
    head.append(node("h3", "各群评分分布"));
    head.append(node("span", data.groups.length + " / " + (data.total || data.groups.length) + " 个群", "hint"));
    section.append(head);
    const width = 620;
    const height = 200;
    const padX = 30;
    const padY = 20;
    const buckets = data.groups[0].bins.length || 20;
    const peak = Math.max(1, ...data.groups.flatMap(
      (group) => group.bins.map((bin) => bin.count),
    ));
    const x = (index) => padX + ((index + 0.5) / buckets) * (width - padX * 2);
    const y = (count) => height - padY - (count / peak) * (height - padY * 2);
    const svg = svgNode("svg", {
      viewBox: "0 0 " + width + " " + height,
      role: "img",
      "aria-label": "各群评分分布对比曲线",
    });
    for (let step = 0; step <= 4; step += 1) {
      const value = (peak * step) / 4;
      svg.append(svgNode("line", {
        x1: padX, x2: width - padX, y1: y(value), y2: y(value), class: "grid-line",
      }));
      const tick = svgNode("text", {
        x: padX - 6, y: y(value) + 4, class: "axis-text", "text-anchor": "end",
      });
      tick.textContent = Math.round(value);
      svg.append(tick);
    }
    const thresholdX = padX + data.threshold * (width - padX * 2);
    svg.append(svgNode("line", {
      x1: thresholdX, x2: thresholdX, y1: padY, y2: height - padY, class: "threshold-line",
    }));
    const thresholdTick = svgNode("text", {
      x: thresholdX, y: padY - 6, class: "axis-text", "text-anchor": "middle",
    });
    thresholdTick.textContent = "阈值 " + fixed(data.threshold, 2);
    svg.append(thresholdTick);
    data.groups.forEach((group, index) => {
      const points = group.bins
        .map((bin, position) => x(position) + "," + y(bin.count)).join(" ");
      svg.append(svgNode("polyline", {
        points, class: "curve", stroke: "var(--chart-" + ((index % 6) + 1) + ")",
      }));
    });
    const shell = node("div", undefined, "chart");
    shell.append(svg);
    section.append(shell);
    const legend = node("div", undefined, "chart-legend");
    data.groups.forEach((group, index) => {
      const known = catalog?.find(
        (entry) => entry.value === group.platform + "/" + group.session,
      );
      const item = node("span");
      const swatch = node("i", undefined, "chart-swatch");
      swatch.style.background = "var(--chart-" + ((index % 6) + 1) + ")";
      item.append(
        swatch,
        node("b", known?.name || group.session),
        node("em", group.count + " 条 · 均 " + fixed(group.mean) + " · P90 " + fixed(group.p90)),
      );
      legend.append(item);
    });
    section.append(legend);
    target.append(section);
  }

  function table(target, title, columns, rows) {
    if (!rows?.length) return;
    const wrapper = node("div", null, "table");
    const element = node("table");
    element.createTHead().insertRow().append(...columns.map((name) => {
      const heading = node("th", name);
      heading.scope = "col";
      return heading;
    }));
    const body = element.createTBody();
    for (const values of rows) body.insertRow().append(...values.map((value) => node("td", value ?? "—")));
    wrapper.append(element);
    target.append(node("h3", title), wrapper);
  }

  function render(target, kind, data) {
    const totals = data.counts || {};
    const shared = [["最近活动", localTime(data.latest)], ["已登记消息", totals.input || 0],
      ["情绪更新", totals.affect || 0], ["记忆记录", (totals.mini || 0) + (totals.fact || 0)]];
    if (kind === "groups") {
      const settings = data.settings || {};
      metrics(target, shared.concat([
        ["今日参与用户", data.participants || 0], ["窗口消息", data.window?.messages || 0],
        ["窗口已就绪", yes(data.window?.ready)], ["名称唤醒", yes(settings.wake)],
        ["接话目标群", yes(settings.target)], ["评分阈值", settings.threshold],
        ["接话模式", settings.shadow ? "影子试算" : settings.chime ? "允许正式接话" : "关闭"],
        ["当前阈值已校准", (settings.calibrated ? "是" : "否") + " · "
          + (settings.ruleVersion || "—") + "@" + Number(settings.threshold).toFixed(3)],
        ["名单允许", yes(settings.whitelisted && !settings.blocked)],
        ["本小时尝试", data.hourUsed + " / " + limit(settings.hourLimit)],
        ["今日尝试", data.dayUsed + " / " + limit(settings.dayLimit)],
        ["最近非点名消息", localTime(settings.nonMentionSeen)],
        ["与原生接话冲突", settings.nativeConflict || "暂无记录"],
      ]));
      distribution(target, data.distribution);
      curves(target, data.curves, data.catalog);
    } else if (kind === "users") {
      metrics(target, shared.concat([["已完成互动", data.completedTurns ?? "暂无关系记录"]]));
      table(target, "用户关系", ["范围", "好感", "信任", "会话偏移", "有效好感", "档位"],
        data.relationships?.map((item) => [item.session || "全局", item.affinity, item.bond, item.offset, item.effective, item.tier]));
    } else {
      metrics(target, shared.concat([
        ["群或私聊键", data.session], ["人格", data.persona],
        ["记录中的用户", data.participants || 0], ["窗口消息", data.window?.messages || 0],
        ["情绪倾向", data.affect?.[0]],
        ["活跃度", data.affect?.[1]], ["耐心", data.affect?.[2]],
      ]));
    }
    table(target, "最近接话判定", ["时间", "来源", "判断模型", "分数", "原因", "执行"],
      data.decisions?.map((item) => [
        localTime(item.at), label(item.source), item.judge_provider ||
          (item.source === "name_decision" ? "宿主默认决策模型" : "—"), item.score?.toFixed(3),
        label(item.reason), item.host_processed ? "宿主已接手" : label(item.execution),
      ]));
    table(target, "最近接话尝试", ["时间", "状态", "平台送达", "排队情况"],
      data.attempts?.map((item) => [
        localTime(item.reserved), label(item.state), label(item.delivery), item.stalled ? "曾标记为卡住" : "—",
      ]));
  }

  window.XinxiangOverview = { node, render };
})();
