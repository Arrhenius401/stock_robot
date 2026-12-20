import { api } from "./api.js";
import { el } from "./components.js";

export function createAccountSection() {
  // 在设置页组装改密和退出操作，复用当前会话状态显示提交反馈。
  const box = el("section", "panel settings-section web-account");
  box.append(el("h2", "settings-section-title", "登录与安全"));
  const row = el("div", "web-account-row");
  const account = el("div");
  account.append(el("span", "settings-label", "登录账号"), el("p", "web-account-name", "stock-robot"));
  const open = el("button", "subs-btn", "修改密码");
  open.type = "button";
  open.setAttribute("aria-controls", "web-password-form");
  row.append(account, open);
  const feedback = el("p", "settings-message");
  feedback.setAttribute("role", "status");
  const form = el("form", "web-password-form");
  form.id = "web-password-form";
  form.setAttribute("aria-label", "修改密码");

  function addField(name, label, isNew) {
    const field = el("div", "settings-field");
    const caption = el("label", "settings-label", label);
    caption.htmlFor = name;
    const control = el("div", "settings-control");
    const input = el("input");
    Object.assign(input, { id: name, name, type: "password", required: true,
      autocomplete: isNew ? "new-password" : "current-password", maxLength: 128 });
    if (isNew) input.minLength = 16;
    control.append(input);
    field.append(caption, control);
    form.append(field);
    return input;
  }

  const current = addField("web-current-password", "当前密码", false);
  const next = addField("web-new-password", "新密码", true);
  const hint = el("span", "settings-field-description", "至少 16 个字符");
  hint.id = "web-password-hint";
  form.querySelector(`label[for="${next.id}"]`).append(hint);
  next.setAttribute("aria-describedby", hint.id);
  const repeated = addField("web-repeat-password", "确认新密码", true);
  const actions = el("div", "web-password-buttons");
  const cancel = el("button", "subs-btn", "取消");
  cancel.type = "button";
  const save = el("button", "subs-btn primary", "保存密码");
  save.type = "submit";
  actions.append(cancel, save);
  form.append(actions);

  function showFeedback(text, kind) {
    feedback.hidden = !text;
    feedback.textContent = text;
    feedback.className = `settings-message ${kind || ""}`;
  }

  function setOpen(value) {
    form.reset();
    showFeedback("");
    form.hidden = !value;
    open.setAttribute("aria-expanded", String(value));
  }

  setOpen(false);
  open.addEventListener("click", () => {
    setOpen(form.hidden);
    if (!form.hidden) current.focus();
  });
  cancel.addEventListener("click", () => {
    setOpen(false);
    open.focus();
  });
  form.addEventListener("submit", async (event) => {
    // 校验两次密码一致性后提交改密，等待响应时锁定相关控件。
    event.preventDefault();
    if (save.disabled) return;
    if (next.value !== repeated.value) {
      showFeedback("两次输入的密码不一致。", "error");
      repeated.focus();
      return;
    }
    for (const button of [open, cancel, save]) button.disabled = true;
    try {
      const result = await api.changeWebPassword(current.value, next.value, repeated.value);
      setOpen(false);
      showFeedback(result.message, "success");
    } catch (error) {
      showFeedback(error.message, "error");
    } finally {
      for (const button of [open, cancel, save]) button.disabled = false;
      if (form.hidden) open.focus();
    }
  });
  box.append(row, feedback, form);
  return box;
}

export async function initWebAccount() {
  const session = await api.webSession();
  if (!session) return;
  const button = document.getElementById("logoutWeb");
  const status = document.getElementById("logoutWebError");
  if (!button || !status) return;
  button.hidden = false;
  button.addEventListener("click", async () => {
    button.disabled = true;
    status.hidden = true;
    try {
      await api.logoutWeb();
    } catch (error) {
      status.textContent = error.message;
      status.hidden = false;
      button.disabled = false;
    }
  });
}
