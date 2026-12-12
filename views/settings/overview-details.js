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

  function metrics(target, rows) {
    const group = node("dl", null, "metrics");
    for (const [title, value] of rows) {
      const item = node("div", null, "metric");
      item.append(node("dt", title), node("dd", value ?? "—"));
      group.append(item);
    }
    target.append(group);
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
        ["当前阈值已校准", yes(settings.calibrated)], ["名单允许", yes(settings.whitelisted && !settings.blocked)],
        ["本小时尝试", data.hourUsed + " / " + limit(settings.hourLimit)],
        ["今日尝试", data.dayUsed + " / " + limit(settings.dayLimit)],
        ["最近非点名消息", localTime(settings.nonMentionSeen)],
        ["与原生接话冲突", settings.nativeConflict || "暂无记录"],
      ]));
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
