// AI 解析回饋（#34，Designer：張）：按 👍／👎／回報後不換頁，原地換成「已收到回饋」。
// 沒有 JS 或請求失敗時，表單照常送出（伺服器會導回題目並顯示 flash），功能不會壞。
document.querySelectorAll("[data-feedback]").forEach((box) => {
  box.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[name=kind]");
    if (!btn) return;
    ev.preventDefault();
    const form = btn.form;
    form.querySelectorAll("button").forEach((b) => (b.disabled = true));
    try {
      const res = await fetch(box.dataset.api, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": box.dataset.csrf },
        body: JSON.stringify({ kind: btn.value }),
      });
      if (!res.ok) throw new Error(res.status);
      const data = await res.json();
      const msg = btn.value === "report"
        ? "已收到錯誤回報，我們會檢查這則解析"
        : `已收到回饋：${data.vote === "up" ? "👍 有幫助" : "👎 沒幫助"}`;
      const p = document.createElement("p");
      p.className = "fb-done";
      p.setAttribute("role", "status");
      p.textContent = data.recorded ? msg : "這題已經回饋過了";
      form.querySelectorAll("button, .fb-label").forEach((el) => el.remove());
      form.append(p);
    } catch (e) {
      form.querySelectorAll("button").forEach((b) => (b.disabled = false));
      form.requestSubmit(btn);   // 退回一般表單送出
    }
  });
});
