/* =========================================================
   Fcatbot 插件页共享组件（kit.js）
   配合 kit.css 使用；全局导出 `Kit`。
   目标：插件页不再各自手搓 setStatus / make / api 轮子，
   并与控制台保持同一主题（localStorage['fcatbot.theme']，同源共享）。
   ========================================================= */
(function () {
  "use strict";

  var THEME_KEY = "fcatbot.theme";

  /* ---------- 主题：跟随控制台的选择 ---------- */
  function applyTheme() {
    var t = "dark";
    try { t = localStorage.getItem(THEME_KEY) || "dark"; } catch (_) { /* ignore */ }
    document.documentElement.setAttribute("data-theme", t === "light" ? "light" : "dark");
  }
  applyTheme();
  // 控制台切主题时通知本页（同源 postMessage 兜底；localStorage 无法监听他页写入）
  window.addEventListener("message", function (ev) {
    if (ev && ev.data && ev.data.type === "fcatbot:theme") applyTheme();
  });

  /* ---------- DOM 构建 ---------- */
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var v = attrs[key];
        if (v === null || v === undefined) return;
        if (key === "class") node.className = v;
        else if (key === "text") node.textContent = String(v);
        else if (key.slice(0, 2) === "on" && typeof v === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), v);
        } else node.setAttribute(key, String(v));
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  /* ---------- 状态条 ---------- */
  var statusTimer = null;
  function setStatus(node, message, kind, ttl) {
    if (!node) return;
    node.textContent = message || "";
    node.className = "k-status k-show " + (kind === "ok" || kind === "err" || kind === "warn" ? "is-" + kind : "");
    if (statusTimer) clearTimeout(statusTimer);
    if (ttl !== 0) {
      statusTimer = setTimeout(function () { node.classList.remove("k-show"); }, ttl || 4000);
    }
  }

  /* ---------- API 调用（统一 {ok, error|message} 约定） ---------- */
  function api(method, path, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined && body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (resp) {
      return resp
        .json()
        .catch(function () { return { ok: false, message: "HTTP " + resp.status }; })
        .then(function (data) {
          data = data || {};
          if (resp.status >= 400 && data.ok === undefined) data.ok = false;
          if (!data.ok && !data.error && !data.message) data.message = "HTTP " + resp.status;
          return data;
        });
    });
  }

  /* ---------- 常用工具 ---------- */
  function fmtTime(ts) {
    if (!ts) return "";
    var d = new Date(typeof ts === "number" ? ts * 1000 : ts);
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return (
      d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds())
    );
  }

  function debounce(fn, ms) {
    var timer = null;
    return function () {
      var args = arguments, self = this;
      if (timer) clearTimeout(timer);
      timer = setTimeout(function () { fn.apply(self, args); }, ms || 250);
    };
  }

  /** 轮询：页面可见时每 ms 执行一次 fn；返回 stop()。 */
  function poll(fn, ms) {
    var timer = null;
    function tick() {
      Promise.resolve()
        .then(fn)
        .catch(function () { /* 忽略单次失败 */ })
        .then(function () {
          if (timer !== null) timer = setTimeout(tick, ms);
        });
    }
    timer = setTimeout(tick, ms);
    return function stop() {
      if (timer !== null) clearTimeout(timer);
      timer = null;
    };
  }

  /** 简易确认：替换 window.confirm，风格与页面一致。 */
  function confirmBox(message) {
    return window.confirm(message);
  }

  window.Kit = {
    el: el,
    setStatus: setStatus,
    api: api,
    fmtTime: fmtTime,
    debounce: debounce,
    poll: poll,
    confirm: confirmBox,
    applyTheme: applyTheme,
  };
})();
