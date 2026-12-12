(() => {
"use strict";

const { defaults, fieldElement, node } = window.XinxiangSettingsFields;

const ui = Object.fromEntries([...document.querySelectorAll("[id]")].map((el) => [el.id, el]));
const bridge = window.AstrBotPluginView;
const same = (first, second) => JSON.stringify(first) === JSON.stringify(second);
let groups = [];
let selected = 0;
let saved = {};
let draft = {};
let errors = {};
let revision;
let reloadRequired = false;
let readOnly = false;
let busy = false;
let conflict = false;
let ruleVersion = "";

function feedback(message = "", tone = "", canReload = false) {
  ui.feedback.hidden = !message;
  ui.feedback.dataset.tone = tone;
  ui["feedback-text"].textContent = message;
  ui.reload.hidden = !canReload;
}

function changed() {
  return Object.fromEntries(Object.entries(draft).filter(([key, value]) => !same(value, saved[key])));
}

function refreshActions() {
  const count = Object.keys(changed()).length;
  ui["save-state"].textContent = readOnly ? "只读预览" : count ? count + " 项设置尚未保存" : "没有未保存的修改";
  ui["reload-state"].hidden = !reloadRequired;
  ui.save.disabled = busy || readOnly || (!count && !reloadRequired) || conflict;
  ui.discard.disabled = busy || readOnly || !count;
  ui.restore.disabled = busy || readOnly;
  ui.save.textContent = busy ? "正在保存并应用…" : !count && reloadRequired ? "重试应用" : "保存设置";
  ui["mode-text"].textContent = !draft.enable ? "心象已关闭" : draft.shadow_mode ? "影子模式" :
    draft.chime_enabled ? "允许接话" : "接话未开启";
  if (count || reloadRequired) ui["mode-text"].textContent += " · 预览";
  ui.mode.hidden = !groups.length || ui["settings-panel"].hidden;
  const threshold = draft.chime_threshold;
  ui.fields.dataset.calibration = typeof threshold === "number" && threshold >= 0 && threshold <= 1
    ? ruleVersion + "@" + threshold.toFixed(3) : "";
}

function edit(path, value) {
  const [key, child] = path.split(".");
  if (child) draft[key][child] = value;
  else draft[key] = value;
  if (key === "wake_match_mode") {
    render();
    document.getElementById(key)?.focus();
    return;
  }
  refreshActions();
}

function render() {
  if (!groups.length) return;
  const group = groups[selected];
  ui.sections.replaceChildren(...groups.map((item, index) => {
    const button = node("button", item.label);
    button.type = "button";
    button.setAttribute("aria-controls", "settings-section");
    if (index === selected) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => {
      selected = index;
      render();
      ui.sections.children[index].focus();
    });
    return button;
  }));
  ui["section-title"].textContent = group.label;
  ui["section-description"].textContent = group.description;
  const fields = group.fields.filter(({ key }) => {
    if (key === "wake_chat_provider_id") return draft.wake_match_mode === "provider";
    if (key === "wake_decision_provider_id" || key === "wake_decision_threshold") return draft.wake_match_mode === "decision";
    if (key === "wake_judge_timeout_seconds") return ["llm", "provider", "decision"].includes(draft.wake_match_mode);
    return true;
  });
  ui.fields.replaceChildren(...fields.map(
    (field) => fieldElement(field, draft[field.key], edit, errors, readOnly || busy),
  ));
  if (group.id === "chime") {
    const threshold = Number(saved.chime_threshold).toFixed(3);
    ui.fields.append(node("p", "当前评分标记：" + ruleVersion + "@" + threshold +
      "。登记到「已校准的群」的条目必须与此版本和阈值完全一致；改动阈值或升级评分版本后需重新校准。",
      "field wide hint"));
  }
  refreshActions();
}

function accept(response) {
  saved = response.values;
  draft = structuredClone(saved);
  revision = response.revision;
  reloadRequired = response.reloadRequired;
  conflict = false;
  errors = {};
  render();
}

async function load() {
  ui["load-state"].hidden = false;
  ui["load-state"].dataset.tone = "";
  ui["load-state"].textContent = "正在读取心象设置…";
  ui.retry.hidden = true;
  ui["settings-form"].hidden = true;
  try {
    if (!bridge) throw new Error("请从 AstrBot 插件详情打开此页面。");
    await bridge.ready();
    const response = await bridge.apiGet("settings");
    groups = response.groups;
    ruleVersion = response.ruleVersion;
    readOnly = response.readOnly;
    selected = Math.min(selected, groups.length - 1);
    accept(response);
    feedback();
    ui["load-state"].hidden = true;
    ui["settings-form"].hidden = false;
  } catch (error) {
    ui["load-state"].textContent = error.message || "读取配置失败。";
    ui["load-state"].dataset.tone = "error";
    ui.retry.hidden = false;
  }
}

ui["settings-form"].addEventListener("submit", async (event) => {
  event.preventDefault();
  if (ui.save.disabled) return;
  const changes = changed();
  busy = true;
  errors = {};
  feedback();
  render();
  let focusKey;
  try {
    const response = await bridge.apiPost("settings/save", { revision, changes });
    if (response.conflict) {
      conflict = true;
      feedback(response.message + " 读取会放弃当前未保存的修改。", "error", true);
    } else if (response.errors) {
      errors = response.errors;
      focusKey = Object.keys(errors)[0];
      const group = groups.findIndex(({ fields }) => fields.some(({ key }) => key === focusKey.split(".")[0]));
      if (group >= 0) selected = group;
      feedback("有设置需要修正，请查看字段下方的提示。", "error");
    } else {
      accept(response);
      if (response.reloadError) {
        feedback(response.reloadError, "error");
      } else {
        feedback("设置已保存，心象已自动重载并生效。", "success");
      }
    }
  } catch (error) {
    feedback(error.message || "保存失败，请重试。", "error");
  } finally {
    busy = false;
    render();
    if (focusKey) document.getElementById(focusKey)?.focus();
  }
});

ui.restore.addEventListener("click", () => {
  for (const field of groups[selected].fields) draft[field.key] = structuredClone(defaults(field));
  errors = {};
  if (!conflict) feedback("已填入本组默认值。点击保存后才会写入。");
  render();
});

ui.discard.addEventListener("click", () => {
  draft = structuredClone(saved);
  errors = {};
  if (!conflict) feedback("已放弃未保存的修改。");
  render();
});

ui.reload.addEventListener("click", load);
ui.retry.addEventListener("click", load);
ui["show-settings"].addEventListener("click", () => {
  ui["settings-panel"].hidden = false;
  ui["overview-panel"].hidden = true;
  ui["show-settings"].setAttribute("aria-current", "true");
  ui["show-overview"].removeAttribute("aria-current");
  refreshActions();
});
ui["show-overview"].addEventListener("click", () => {
  ui["overview-panel"].hidden = false;
  ui["settings-panel"].hidden = true;
  ui.mode.hidden = true;
  ui["show-overview"].setAttribute("aria-current", "true");
  ui["show-settings"].removeAttribute("aria-current");
  ui["overview-panel"].dispatchEvent(new Event("overview-open"));
});
window.addEventListener("beforeunload", (event) => {
  if (Object.keys(changed()).length) event.preventDefault();
});
load();
})();
