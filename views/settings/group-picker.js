(() => {
  "use strict";

  function create(field, textarea, locked) {
    const root = document.createElement("div");
    root.className = "group-picker";
    const search = document.createElement("input");
    search.type = "search";
    search.className = "control";
    search.placeholder = "搜索群名或群号";
    search.setAttribute("aria-label", field.label + "的群搜索");
    const select = document.createElement("select");
    select.className = "control";
    select.setAttribute("aria-label", field.label + "的群下拉列表");
    const add = document.createElement("button");
    add.type = "button";
    add.className = "button";
    add.textContent = field.key === "chime_calibrations" ? "添加已校准群" : "添加所选群";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.className = "hint";
    status.textContent = "打开下拉列表读取已知群。下面的文本框也可手动编辑。";
    search.disabled = select.disabled = locked;
    add.disabled = true;
    select.add(new Option("加载可选群", ""));
    root.append(search, select, add, status);
    let requestId = 0;
    let timer;
    let firstLoad;

    async function load() {
      const id = ++requestId;
      const term = search.value.trim();
      select.replaceChildren(new Option("正在读取群…", ""));
      add.disabled = true;
      try {
        const data = await window.AstrBotPluginView.apiGet("overview/catalog", { kind: "groups", q: term });
        if (id !== requestId) return;
        const items = data.items.filter((item) => field.key !== "chime_calibrations" || item.platform);
        select.replaceChildren(new Option(items.length ? "请选择群" : "没有匹配的群", ""));
        for (const item of items) {
          select.add(new Option(item.name ? item.name + " · " + item.value : item.value, item.value));
        }
        status.textContent = items.length
          ? (data.limited ? "当前显示前 100 项，可继续搜索。" : "可多次选择并添加，已填写的群会保留。")
          : "也可以在文本框手动填写群标识。";
      } catch (error) {
        if (id !== requestId) return;
        select.replaceChildren(new Option("群列表暂不可用", ""));
        status.textContent = error.message || "无法读取群列表，可手动填写。";
        firstLoad = null;
      }
    }

    select.addEventListener("focus", () => { firstLoad ??= load(); });
    select.addEventListener("pointerdown", (event) => {
      if (!firstLoad) {
        event.preventDefault();
        firstLoad = load();
        select.focus();
      }
    });
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => { firstLoad = load(); }, 180);
    });
    select.addEventListener("change", () => { add.disabled = locked || !select.value; });
    add.addEventListener("click", () => {
      let value = select.value;
      if (!value) return;
      let lines = textarea.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      if (field.key === "chime_calibrations") {
        const version = document.getElementById("fields").dataset.calibration;
        if (!version || !window.confirm("确认这个群已通过当前评分阈值的人工校准？")) return;
        lines = lines.filter((line) => !line.startsWith(value + "="));
        value += "=" + version;
      }
      if (!lines.includes(value)) lines.push(value);
      textarea.value = lines.join("\n");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      status.textContent = "已加入草稿，保存后写入设置。";
    });
    return root;
  }

  window.XinxiangGroupPicker = { create };
})();
