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


// 「用 AI 整理整份講義」：有 JS 時用 fetch 把結果放進卡片，不重新整理整頁；沒 JS 時表單照常送出。
(function () {
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form.classList || !form.classList.contains("material-ai-form")) return;
    ev.preventDefault();
    var card = form.closest(".ai-summary");
    var btn = form.querySelector("button");
    var status = form.querySelector(".page-ai-status");
    btn.disabled = true;
    status.textContent = "AI 正在讀整份講義，大約需要半分鐘到一分鐘…";
    fetch(form.action, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Accept": "application/json", "X-CSRF-Token": form.elements.csrf.value },
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok || !res.d.html) {
          status.textContent = (res.d && res.d.message) || "AI 這次沒有整理成功，可以稍後再試一次。";
          btn.disabled = false;
          return;
        }
        var ai = card.querySelector(".ai-layout");
        ai.innerHTML = res.d.html;   // 伺服器端模板已跳脫所有內容
        ai.hidden = false;
        form.remove();
      })
      .catch(function () {
        status.textContent = "連線失敗，可以稍後再試一次。";
        btn.disabled = false;
      });
  });
})();
