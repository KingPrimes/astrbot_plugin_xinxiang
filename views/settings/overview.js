(() => {
  "use strict";

  const { node, render } = window.XinxiangOverview;
  const ui = Object.fromEntries([...document.querySelectorAll("[id]")].map((element) => [element.id, element]));
  const bridge = window.AstrBotPluginView;
  const names = {
    groups: ["搜索群名或群号", "请选择一个群"],
    users: ["搜索昵称或用户 ID", "请选择一个用户"],
    sessions: ["搜索会话名称或标识", "请选择一个会话"],
  };
  let kind = "groups";
  let range = "7d";
  let selected;
  let catalog = [];
  let requestId = 0;
  let detailId = 0;
  let debounce;

  function status(element, text = "", error = false) {
    element.textContent = text;
    element.toggleAttribute("data-error", error);
    element.hidden = !text;
  }

  async function detail(item) {
    const id = ++detailId;
    selected = item;
    for (const button of ui.list.children) {
      if (button.dataset.key === item.value) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
    ui.title.textContent = item.name || item.key;
    ui.ident.textContent = item.value;
    ui.content.replaceChildren();
    ui.refresh.hidden = !item.platform;
    if (!item.platform) {
      status(ui["detail-state"], "这项配置没有指定平台。请选择同一个群在对应平台上的记录。");
      return;
    }
    status(ui["detail-state"], "正在读取状态…");
    try {
      const groups = kind === "groups";
      const [data, curves] = await Promise.all([
        bridge.apiGet("overview/detail", {
          kind, platform: item.platform, key: item.key, window: range,
        }),
        groups
          ? bridge.apiGet("overview/distributions", { window: range }).catch(() => null)
          : null,
      ]);
      if (id !== detailId) return;
      if (data.stateUnavailable) {
        status(ui["detail-state"], "心象未运行，暂时无法读取状态。");
        return;
      }
      status(ui["detail-state"], Object.keys(data.counts).length ? "" : "暂时没有心象观测记录。");
      if (groups) {
        data.curves = curves;
        data.catalog = catalog;
      }
      render(ui.content, kind, data);
    } catch (error) {
      if (id === detailId) status(ui["detail-state"], error.message || "状态读取失败。", true);
    }
  }

  async function list() {
    const id = ++requestId;
    status(ui["list-state"], "正在读取列表…");
    try {
      await bridge.ready();
      const data = await bridge.apiGet("overview/catalog", { kind, q: ui.search.value.trim() });
      if (id !== requestId) return;
      catalog = data.items;
      ui.list.replaceChildren(...data.items.map((item) => {
        const button = node("button", item.name || item.key, "result");
        button.type = "button";
        button.dataset.key = item.value;
        if (selected?.value === item.value) button.setAttribute("aria-current", "true");
        button.append(node("span", item.platform ? item.platform + " · " + item.source : item.source));
        button.addEventListener("click", () => detail(item));
        return button;
      }));
      status(ui["list-state"], data.items.length ?
        (data.limited ? "显示前 100 项，可继续搜索。" : "共 " + data.items.length + " 项") : "没有匹配的记录。");
    } catch (error) {
      if (id !== requestId) return;
      ui.list.replaceChildren();
      status(ui["list-state"], error.message || "列表读取失败。", true);
    }
  }

  for (const button of ui.tabs.children) button.addEventListener("click", () => {
    kind = button.dataset.kind;
    for (const tab of ui.tabs.children) tab.removeAttribute("aria-current");
    button.setAttribute("aria-current", "true");
    selected = null;
    ++detailId;
    ui.search.value = "";
    ui.search.placeholder = names[kind][0];
    ui.title.textContent = names[kind][1];
    ui.ident.textContent = "";
    ui.list.replaceChildren();
    ui.content.replaceChildren();
    ui.refresh.hidden = true;
    status(ui["detail-state"], "选择一条记录来查看状态。");
    list();
  });
  ui.search.addEventListener("input", () => {
    clearTimeout(debounce);
    debounce = setTimeout(list, 180);
  });
  ui.refresh.addEventListener("click", () => { if (selected) detail(selected); });
  ui.content.addEventListener("window-change", (event) => {
    if (!event.detail || event.detail === range) return;
    range = event.detail;
    if (selected) detail(selected);
  });
  ui["overview-panel"].addEventListener("overview-open", () => {
    if (bridge) list();
    else status(ui["list-state"], "请从 AstrBot 插件详情打开此页面。", true);
  }, { once: true });
})();
