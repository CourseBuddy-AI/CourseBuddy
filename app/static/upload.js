// 上傳表單的小幫手（Designer：張）：選檔後顯示檔名與大小；超過上限先提醒，不用等上傳完才知道。
// 只是方便使用者，真正的檢查在伺服器端（upload.py）。CSP 不允許 inline script，所以獨立一個檔案。
(function () {
  var form = document.querySelector("form.upload");
  if (!form) return;
  var input = form.querySelector('input[type="file"]');
  var label = form.querySelector(".dz-file");
  var warn = form.querySelector(".dz-warn");
  var max = parseInt(form.dataset.maxBytes || "0", 10);

  function mb(n) {
    // 整數就不顯示小數，跟限制標籤的「10 MB」一致
    return n < 1048576 ? Math.max(1, Math.round(n / 1024)) + " KB" : parseFloat((n / 1048576).toFixed(1)) + " MB";
  }

  input.addEventListener("change", function () {
    var f = input.files && input.files[0];
    warn.hidden = true;
    form.classList.toggle("has-file", !!f);
    if (!f) { label.textContent = label.dataset.empty; return; }
    label.textContent = f.name + "（" + mb(f.size) + "）";
    if (max && f.size > max) {
      warn.textContent = "這個檔案超過 " + mb(max) + "，上傳會被擋下。可以只匯出需要的頁數或先壓縮。";
      warn.hidden = false;
    } else if (!/\.(pdf|srt|vtt)$/i.test(f.name)) {
      warn.textContent = "只能上傳 PDF 或字幕檔（.srt／.vtt）。PowerPoint 或 Word 請先另存成 PDF。";
      warn.hidden = false;
    }
  });
})();
