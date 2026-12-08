// 載入中狀態（#34，Designer：張）：表單加 data-busy="提示文字"，送出後按鈕變成轉圈＋提示，
// 也避免連按兩次重複送出（出題要呼叫 LLM，可能要好幾秒）。
document.addEventListener("submit", (ev) => {
  const form = ev.target;
  if (!form.matches("form[data-busy]") || ev.defaultPrevented) return;
  const btn = ev.submitter || form.querySelector("button");
  if (!btn) return;
  setTimeout(() => {               // 等表單先送出（disabled 的按鈕值不會送出）
    btn.disabled = true;
    btn.classList.add("is-busy");
    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span>' + form.dataset.busy;
    form.setAttribute("aria-busy", "true");
  }, 0);
});
