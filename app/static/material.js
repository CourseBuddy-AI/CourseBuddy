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
