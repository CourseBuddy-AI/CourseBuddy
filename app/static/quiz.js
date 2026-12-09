// 測驗頁「整份送出」：把每一題（form.question#q-N）選的答案收成 choice-N，放進 #submit-all 一起送出。
// 每題自己的「送出」按鈕照舊；沒有 JS 時 #submit-all 保持 hidden，只能一題一題送出。
(function () {
  document.addEventListener("DOMContentLoaded", function () {
    var all = document.getElementById("submit-all");
    if (!all) return;
    var progress = all.querySelector("[data-progress]");
    var total = all.getAttribute("data-total");
    var questions = Array.prototype.slice.call(document.querySelectorAll("form.question"));

    function picked() {
      return questions.map(function (f) {
        var c = f.querySelector('input[name="choice"]:checked');
        return { i: f.id.replace("q-", ""), value: c ? c.value : null };
      }).filter(function (p) { return p.value !== null; });
    }
    function update() {
      var n = picked().length;
      progress.textContent = "已作答 " + n + " / " + total + " 題" + (n && n < total ? "（沒作答的題目不會計分）" : "");
    }

    all.hidden = false;
    questions.forEach(function (f) { f.addEventListener("change", update); });
    all.addEventListener("submit", function (e) {
      var p = picked();
      if (!p.length) {
        e.preventDefault();
        progress.textContent = "還沒有作答任何一題，選好答案後再整份送出";
        return;
      }
      all.querySelectorAll("input[data-choice]").forEach(function (el) { el.remove(); });
      p.forEach(function (x) {
        var input = document.createElement("input");
        input.type = "hidden"; input.name = "choice-" + x.i; input.value = x.value;
        input.setAttribute("data-choice", "");
        all.appendChild(input);
      });
    });
    update();
  });
})();
