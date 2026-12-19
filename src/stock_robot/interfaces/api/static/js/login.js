const form = document.getElementById("login-form");
const username = document.getElementById("login-username");
const password = document.getElementById("login-password");
const toggle = document.getElementById("login-show-password");
const submit = document.getElementById("login-submit");
const message = document.getElementById("login-message");
const params = new URLSearchParams(location.search);

function showMessage(text, error = false) {
  message.textContent = text;
  message.hidden = !text;
  message.classList.toggle("error", error);
}

function targetURL() {
  const next = params.get("next") || "/";
  try {
    const target = new URL(next + location.hash, location.origin);
    if (next.startsWith("/") && target.origin === location.origin && target.pathname !== "/login") return target.href;
  } catch {
    return "/";
  }
  return "/";
}

if (params.has("expired")) showMessage("登录已过期，请重新登录。");
else if (params.has("logout")) showMessage("已退出登录。");

toggle.addEventListener("click", () => {
  const show = password.type === "password";
  password.type = show ? "text" : "password";
  toggle.textContent = show ? "隐藏" : "显示";
  toggle.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
});

form.addEventListener("submit", async event => {
  // 提交登录时锁定表单，根据结果展示错误或返回目标页面。
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  submit.textContent = "登录中…";
  showMessage("");
  try {
    const response = await fetch("/api/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username.value, password: password.value }),
    });
    if (response.ok) {
      form.reset();
      location.replace(targetURL());
      return;
    }
    if (response.status === 429) {
      const wait = Math.max(1, Number(response.headers.get("Retry-After")) || 1);
      const text = wait < 60 ? `${wait} 秒` : `${Math.ceil(wait / 60)} 分钟`;
      showMessage(`登录尝试过多，请在 ${text}后重试。`, true);
    } else {
      showMessage(response.status === 401 ? "账号或密码不正确。" : "暂时无法登录，请稍后重试。", true);
      if (response.status === 401) {
        password.value = "";
        password.focus();
      }
    }
  } catch {
    showMessage("无法连接服务，请稍后重试。", true);
  } finally {
    submit.disabled = false;
    submit.textContent = "登录";
  }
});
