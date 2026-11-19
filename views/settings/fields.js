// 使用普通延迟脚本，以便在隔离的视图 iframe 中加载同一视图内的资源。
(() => {
"use strict";

// 字段类型和边界由后端提供。输入只写到页面内的草稿，保存由主表单统一提交。
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function buildControl(field, value, onChange) {
  let input;
  if (field.options) {
    input = node("select");
    for (const option of field.options) {
      const item = node("option", option.label);
      item.value = option.value;
      input.append(item);
    }
    input.value = value;
  } else if (field.type === "list") {
    input = node("textarea");
    input.rows = 3;
    input.placeholder = "每行一项";
    input.value = Array.isArray(value) ? value.join("\n") : "";
  } else {
    input = node("input");
    if (field.type === "bool") {
      input.type = "checkbox";
      input.checked = value === true;
    } else if (field.type === "int" || field.type === "float") {
      input.type = "number";
      input.step = field.type === "int" ? "1" : "any";
      if (field.min !== undefined) input.min = field.min;
      if (field.max !== undefined) input.max = field.max;
      input.value = value ?? "";
    } else {
      input.type = "text";
      input.value = value ?? "";
      input.maxLength = 180;
      input.spellcheck = false;
    }
  }
  input.addEventListener("input", () => {
    let next = input.value;
    if (field.type === "bool") next = input.checked;
    if (field.type === "int" || field.type === "float") {
      next = Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : null;
    }
    if (field.type === "list") next = input.value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
    if (field.type === "string") next = input.value.trim();
    onChange(field.key, next);
  });
  return input;
}

function hoursControl(field, value, onChange, locked) {
  const group = node("div", "", "hours");
  const times = [0, 1].map((index) => value?.[index] ?? "");
  ["开始时间", "结束时间"].forEach((name, index) => {
    const label = node("label", name);
    const input = node("input", "", "control");
    input.type = "text";
    input.placeholder = index ? "24:00" : "08:00";
    input.maxLength = 5;
    input.value = times[index];
    input.disabled = locked;
    input.id = field.key + (index ? "-end" : "");
    input.addEventListener("input", () => {
      times[index] = input.value.trim();
      onChange(field.key, [...times]);
    });
    label.append(input);
    group.append(label);
  });
  return group;
}

function fieldElement(field, value, onChange, errors, locked) {
  if (field.type === "object") {
    const group = node("fieldset", "", "object");
    const items = node("div", "", "items");
    for (const part of field.items) {
      items.append(fieldElement(part, value?.[part.key.split(".")[1]], onChange, errors, locked));
    }
    group.append(node("legend", field.label));
    if (field.hint) group.append(node("p", field.hint, "hint"));
    group.append(items);
    if (errors[field.key]) group.append(node("p", errors[field.key], "field-error"));
    return group;
  }

  const wrapper = node("div", "", field.type === "list" ? "field wide" : "field");
  const label = node("label", field.label);
  label.htmlFor = field.key;
  const hint = node("p", field.hint, "hint");
  const error = node("p", errors[field.key], "field-error");
  hint.id = field.key + "-hint";
  error.id = field.key + "-error";
  if (field.key === "chime_active_hours") {
    wrapper.append(label, hoursControl(field, value, onChange, locked));
  } else {
    const control = buildControl(field, value, onChange);
    control.id = field.key;
    control.disabled = locked;
    if (field.type === "bool") {
      wrapper.classList.add("toggle");
      label.prepend(control);
      wrapper.append(label);
    } else {
      control.className = "control";
      wrapper.append(label);
      if (field.groupPicker) {
        wrapper.append(window.XinxiangGroupPicker.create(field, control, locked));
      }
      wrapper.append(control);
    }
  }
  const describedBy = [field.hint ? hint.id : "", errors[field.key] ? error.id : ""].filter(Boolean);
  for (const control of wrapper.querySelectorAll("input, textarea, select")) {
    if (describedBy.length) control.setAttribute("aria-describedby", describedBy.join(" "));
    if (errors[field.key]) control.setAttribute("aria-invalid", "true");
  }
  if (field.hint) wrapper.append(hint);
  if (errors[field.key]) wrapper.append(error);
  return wrapper;
}

function defaults(field) {
  if (field.type === "object") {
    return Object.fromEntries(field.items.map((item) => [item.key.split(".")[1], item.default]));
  }
  return field.default;
}

window.XinxiangSettingsFields = { defaults, fieldElement, node };
})();
