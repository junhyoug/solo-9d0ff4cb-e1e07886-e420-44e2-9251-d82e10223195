// 风机振动记录复核 —— 前端逻辑
//
// 更正流程严格按"先选班次、再查记录、最后提交"两步走：
//   1) loadSegments() 只请求 /api/segments（读 manifest，不打开任何 CSV），
//      用段列表填充班次下拉；
//   2) lookupRecord() 带 ?shift=<选中班次>，后端只读该班次 CSV；
//   3) submitCorrect() 在 body 中带 shift，后端只为该班次写新正文，
//      其他班次沿用已发布文件。
// 因此即使其他班次 CSV 暂时无读权限，选中班次的查值与更正仍可完成。

const $ = (id) => document.getElementById(id);

let segmentsCache = [];

function showMsg(el, text, kind) {
  el.textContent = text;
  el.className = `msg show ${kind}`;
}
function hideMsg(el) {
  el.className = "msg";
}

function selectedShift() {
  return $("c-shift").value;
}

function renderShiftPicker() {
  const select = $("c-shift");
  const previous = select.value;
  select.innerHTML = "";
  for (const s of segmentsCache) {
    const opt = document.createElement("option");
    opt.value = s.name;
    opt.textContent = `${s.name}（${s.filename}，范围 ${s.min_value}~${s.max_value}，${s.record_count} 条）`;
    select.appendChild(opt);
  }
  if (previous && segmentsCache.some((s) => s.name === previous)) {
    select.value = previous;
  }
  updateShiftFileHint();
}

function updateShiftFileHint() {
  const name = selectedShift();
  const s = segmentsCache.find((item) => item.name === name);
  $("c-shift-file").textContent = s
    ? `本班次实际文件：${s.path}`
    : "";
}

async function loadSegments() {
  const resp = await fetch("/api/segments");
  const data = await resp.json();
  if (!resp.ok) {
    showMsg($("correct-msg"), data.error || "段范围加载失败", "err");
    return;
  }
  $("data-version").textContent = data.version;
  segmentsCache = data.segments || [];
  renderShiftPicker();
  const body = $("seg-body");
  body.innerHTML = "";
  for (const s of segmentsCache) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${s.name}</td><td class="mono">${s.filename}</td>` +
      `<td>${s.min_value}</td><td>${s.max_value}</td><td>${s.record_count}</td>`;
    body.appendChild(tr);
  }
}

async function doQuery() {
  hideMsg($("query-msg"));
  const low = $("q-low").value;
  const high = $("q-high").value;
  let resp;
  try {
    resp = await fetch(`/api/query?low=${encodeURIComponent(low)}&high=${encodeURIComponent(high)}`);
  } catch (e) {
    showMsg($("query-msg"), `查询请求失败: ${e}`, "err");
    return;
  }
  const data = await resp.json();
  if (!resp.ok) {
    // 必读段打不开时，后端消息已包含班次名与实际文件路径。
    showMsg($("query-msg"), data.error || "查询失败", "err");
    $("query-result").style.display = "none";
    return;
  }
  $("query-result").style.display = "block";
  $("r-version").textContent = data.version;
  $("r-count").textContent = data.hits.length;
  $("r-hits").innerHTML = data.hits
    .map((h) => `<tr><td>${h.record_id}</td><td>${h.shift}</td><td>${h.vibration}</td><td>${h.note}</td></tr>`)
    .join("") || `<tr><td colspan="4" class="muted">无命中</td></tr>`;

  const skipNames = new Set(data.skipped_segments.map((s) => s.name));
  $("r-skipped").innerHTML = data.skipped_segments.length
    ? data.skipped_segments
        .map((s) => `<span class="pill skipped">${s.name} 范围 ${s.min_value}~${s.max_value} 与区间不相交，未打开</span>`)
        .join(" ")
    : `<span class="muted">无剪枝，全部段都参与了过滤</span>`;

  const considered = data.considered_segments.map((s) => s.name);
  $("r-files").innerHTML = data.opened_files
    .map((p, i) => `<li class="mono">${p} <span class="pill open">${considered[i] || ""}</span></li>`)
    .join("");
}

async function lookupRecord() {
  hideMsg($("correct-msg"));
  const shift = selectedShift();
  const id = $("c-id").value.trim();
  if (!shift) {
    showMsg($("correct-msg"), "请先选择班次", "err");
    return;
  }
  if (!id) {
    showMsg($("correct-msg"), "请输入记录号", "err");
    return;
  }
  const btn = $("btn-lookup");
  btn.disabled = true;
  try {
    // 两步流程的第一步：带 shift，后端只打开选中班次的 CSV。
    const resp = await fetch(
      `/api/records/${encodeURIComponent(id)}?shift=${encodeURIComponent(shift)}`
    );
    const data = await resp.json();
    if (!resp.ok) {
      $("correct-preview").classList.remove("show");
      showMsg($("correct-msg"), data.error || "读取失败", "err");
      return;
    }
    $("correct-preview").classList.add("show");
    $("p-version").textContent = data.version;
    $("p-id").textContent = data.record.record_id;
    $("p-shift").textContent = data.record.shift || shift;
    $("p-old").textContent = data.record.vibration;
    $("p-file").textContent = data.record.path ? `只读文件：${data.record.path}` : "";
    $("c-value").value = data.record.vibration;
    showMsg(
      $("correct-msg"),
      `已在班次「${shift}」中读取到当前值（仅打开该班次 CSV）。可暂停，先去左侧试查，再回来提交或模拟失败。`,
      "warn"
    );
  } catch (e) {
    showMsg($("correct-msg"), `读取请求失败: ${e}`, "err");
  } finally {
    btn.disabled = false;
  }
}

async function submitCorrect() {
  const shift = selectedShift();
  const id = $("c-id").value.trim();
  const value = $("c-value").value;
  const simulateFailure = $("c-fail").checked;
  if (!shift) {
    showMsg($("correct-msg"), "请先选择班次", "err");
    return;
  }
  const btn = $("btn-submit");
  btn.disabled = true;
  try {
    // 第二步：body 带 shift，后端只重写该班次 CSV，其他班次沿用已发布文件。
    const resp = await fetch("/api/correct", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        record_id: id,
        new_value: value,
        shift: shift,
        simulate_failure: simulateFailure,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showMsg($("correct-msg"), `更正未生效（旧版本保持不变）：${data.error}`, "err");
    } else {
      const reused = (data.reused_files || [])
        .map((f) => `${f.name}→${f.reuse}`)
        .join("、");
      showMsg(
        $("correct-msg"),
        `更正成功并已发布 v${data.version}：${data.record_id} ${data.old_value} → ${data.new_value}` +
          `（班次 ${data.shift || data.segment}；新写正文仅 ${(data.written_files || []).join("、") || "?"}` +
          `${reused ? `；其他班次沿用已有文件：${reused}` : ""}）`,
        "ok"
      );
      $("correct-preview").classList.remove("show");
      $("c-fail").checked = false;
    }
    await loadSegments();
  } catch (e) {
    showMsg($("correct-msg"), `提交请求失败: ${e}`, "err");
  } finally {
    btn.disabled = false;
  }
}

$("btn-query").addEventListener("click", doQuery);
$("btn-lookup").addEventListener("click", lookupRecord);
$("btn-submit").addEventListener("click", submitCorrect);
$("btn-shift-reload").addEventListener("click", () => loadSegments());
$("c-shift").addEventListener("change", () => {
  updateShiftFileHint();
  // 班次变了，旧预览对应的是另一个班次的记录，必须重新读取。
  $("correct-preview").classList.remove("show");
  showMsg(
    $("correct-msg"),
    `已选择班次「${selectedShift()}」。请输入该班次的记录号并点击“读取当前值”；查值与提交都只访问本班次 CSV。`,
    "warn"
  );
});
$("btn-cancel").addEventListener("click", () => {
  $("correct-preview").classList.remove("show");
  showMsg($("correct-msg"), "已暂停提交，可先试查。重新点击“读取当前值”可再次进入。", "warn");
});

loadSegments();
