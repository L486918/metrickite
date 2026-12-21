"use strict";
const $ = s => document.querySelector(s);
const labels = {completed:"已完成", running:"进行中", waiting_for_user:"等待确认", interrupted:"已中断",
  failed:"失败", cancelled:"已取消", unknown:"未知", partial:"部分缺失", complete:"完整",
  captured:"已采集", expired:"已过期", missing:"缺失", not_applicable:"不适用"};
const views = {timeline:"时间线", calls:"工具调用", decisions:"口径确认", queries:"查询与 SQL", lineage:"历史结果", coverage:"证据覆盖"};
const detail = $("#detail");
let active, version = 0, searchVersion = 0, cursor, filters;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}
function action(title, fn) {
  const button = el("button", title);
  button.onclick = () => Promise.resolve(fn()).catch(showError);
  return button;
}
function showError(error) {
  $("#error").textContent = "无法读取 · " + error.message;
}
function json(data) { return el("pre", JSON.stringify(data, null, 2)); }
function fold(title, data) {
  const panel = el("details");
  panel.append(el("summary", title), json(data));
  return panel;
}
async function api(route, args) {
  const params = new URLSearchParams(Object.entries(args).filter(([,v]) => v != null && v !== ""));
  const data = await (await fetch(route + "?" + params)).json();
  if (!data.ok) throw Error(data.code || "UNAVAILABLE");
  return data;
}
function table(rows) {
  const wrap = el("div", null, "scroll"), grid = el("table");
  const keys = Object.keys(rows[0] || {});
  const head = grid.createTHead().insertRow();
  keys.forEach(key => head.append(el("th", key)));
  const body = grid.createTBody();
  rows.forEach(row => {
    const tr = body.insertRow();
    keys.forEach(key => tr.append(el("td", row[key] ?? "∅")));
  });
  wrap.append(grid);
  return wrap;
}
async function search(append = false) {
  const request = ++searchVersion;
  $("#more").hidden = true;
  $("#error").textContent = "";
  if (!append) {
    filters = Object.fromEntries(new FormData($("#search")));
    $("#history").replaceChildren();
    $("#summary").replaceChildren();
    $("#tabs").replaceChildren();
    detail.replaceChildren();
    active = null;
    version++;
  }
  const page = await api("history", {...filters, cursor: append ? cursor : null});
  if (request !== searchVersion) return;
  cursor = page.next_cursor;
  for (const t of page.traces) {
    const button = action(t.question || "未记录问题", () => select(t, button));
    button.append(el("small", t.started_at.slice(0,10) + " · " + labels[t.status] + " · " + t.call_count + " 次调用"));
    $("#history").append(button);
  }
  $("#more").hidden = !cursor;
  if (!append && page.traces.length) $("#history button").click();
  if (!append && !page.traces.length) detail.append(el("p", "没有符合条件的分析"));
}
function mark(parent, selected) {
  document.querySelectorAll(parent + " button").forEach(b => b.setAttribute("aria-current", String(b === selected)));
}
function select(t, button) {
  active = t;
  mark("#history", button);
  const stats = el("div", null, "stats");
  for (const [label,value] of [["任务状态",labels[t.status]],["采集情况",labels[t.capture_completeness]],
      ["业务调用",t.call_count],["失败次数",t.failed_call_count],["待验证结论",t.unverified_claim_count]]) {
    const card = el("div", null, "stat");
    card.append(el("small", label), el("span", value));
    stats.append(card);
  }
  $("#summary").replaceChildren(el("h1", t.question || "未记录问题"), el("small", t.trace_id), stats);
  $("#tabs").replaceChildren();
  for (const [key,label] of Object.entries(views)) {
    const tab = action(label, () => { mark("#tabs", tab); return render(key); });
    $("#tabs").append(tab);
  }
  $("#tabs button").click();
}
async function loadFrame(article, ref, token, next) {
  const data = await api("frame", {frame_ref_id:ref, cursor:next});
  if (token !== version) return;
  article.replaceChildren(el("strong", "已保存 " + data.row_count + " 行 · 本页 " + data.returned_row_count + " 行"),
    el("small", data.frame_complete ? "原查询完整" : "原查询截断或完整性未知"), table(data.rows));
  if (data.next_cursor) article.append(action("下一页", () => loadFrame(article, ref, token, data.next_cursor)));
}
async function render(key, next) {
  const token = ++version;
  $("#error").textContent = "";
  if (!next) detail.replaceChildren();
  const trace_id = active.trace_id;
  const page = await api("inspect", {trace_id, view:key === "decisions" ? "timeline" : key, cursor:next});
  if (token !== version) return;
  if (key === "coverage") {
    detail.append(table(Object.entries(page.coverage).map(([item,status]) => ({"证据项":item,"状态":labels[status]}))),
      fold("恢复与复现能力", page.capabilities), fold("一致性告警", page.warnings));
  } else if (key === "lineage") {
    for (const frame of page.frames) {
      const card = el("article");
      card.append(el("strong", frame.frame_id + " · " + (frame.row_count ?? "未知") + " 行"),
        el("small",frame.frame_ref_id), fold("来源与版本", frame));
      for (const row of page.lineage.filter(r => r.frame_ref_id === frame.frame_ref_id && r.delivery_spec)) {
        const batch = row.delivery_spec;
        card.append(fold("实际交付 " + batch.returned_row_count + " 行 · " +
          (batch.preview_truncated ? "预览截断" : "已交付"), batch));
      }
      const result = el("div");
      card.append(action("查看原始结果", () => loadFrame(result, frame.frame_ref_id, token)), result);
      detail.append(card);
    }
    if (page.transformations.length) detail.append(fold("加工步骤", page.transformations));
  } else if (key === "calls") {
    for (const call of page.calls) {
      const panel = fold(call.tool_name + " · " + labels[call.status] + " · " + call.duration_ms + " ms" +
        (call.failure_stage ? " · " + call.failure_stage : ""), call);
      panel.append(action("查看关联 SQL", async () => {
        const q = await api("inspect", {trace_id, view:"queries", call_id:call.call_id});
        panel.append(q.queries.length ? json(q.queries) : el("p","没有关联语句"));
      }));
      detail.append(panel);
    }
  } else if (key === "queries") {
    for (const q of page.queries) {
      const panel = fold(q.statement_type + " · " + (q.executed_sql ? "已执行" : "仅编译或 SQL 不可见"), q);
      panel.append(el("pre", q.executed_sql || q.compiled_sql || "SQL 不可见"), fold("历史指标口径", q.business_scope));
      detail.append(panel);
    }
  } else {
    for (const event of page.events) {
      if (key === "decisions" && !/clarification|decision|assumption/.test(event.event_type)) continue;
      detail.append(fold(event.occurred_at.slice(11,19) + " UTC · " + event.event_type + " · " + event.source, event));
    }
  }
  if (page.next_cursor) {
    const more = action("更多记录", () => { more.remove(); return render(key, page.next_cursor); });
    detail.append(more);
  }
  if (!detail.childElementCount) detail.append(el("p", "本任务没有相关记录"));
}
$("#search").onsubmit = e => { e.preventDefault(); search().catch(showError); };
$("#more").onclick = () => search(true).catch(showError);
search().catch(showError);
