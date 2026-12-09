// 講義頁：用 #page-N 連過來（例如 AI 解析的「出自講義第 N 頁」）時，自動展開那一頁並捲到那裡。
(function () {
  function openFromHash() {
    var m = /^#page-(\d+)$/.exec(location.hash);
    if (!m) return;
    var li = document.getElementById("page-" + m[1]);
    var d = li && li.querySelector("details");
    if (d) { d.open = true; li.scrollIntoView({ block: "start" }); }
  }
  document.addEventListener("DOMContentLoaded", openFromHash);
  window.addEventListener("hashchange", openFromHash);
})();

// 「用 AI 整理這頁」：有 JS 時用 fetch 換掉那一頁的內容，不重新整理整頁；沒 JS 時表單照常送出。
(function () {
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form.classList || !form.classList.contains("page-ai-form")) return;
    ev.preventDefault();
    var body = form.closest(".page-body");
    var btn = form.querySelector("button");
    var status = form.querySelector(".page-ai-status");
    btn.disabled = true;
    status.textContent = "AI 整理中，約需幾秒…";
    fetch(form.action, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Accept": "application/json", "X-CSRF-Token": form.elements.csrf.value },
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok || !res.d.html) {
          status.textContent = (res.d && res.d.message) || "AI 這次沒有整理成功，先顯示一般排版。";
          btn.disabled = false;
          return;
        }
        var ai = body.querySelector(".ai-layout");
        ai.innerHTML = res.d.html;   // 伺服器端模板已跳脫所有內容
        ai.hidden = false;
        body.querySelector(".rule-layout").hidden = true;
        form.remove();
      })
      .catch(function () {
        status.textContent = "連線失敗，先顯示一般排版，可以稍後再試。";
        btn.disabled = false;
      });
  });
})();
