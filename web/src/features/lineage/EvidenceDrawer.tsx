import { useEffect, useState } from "react";
import {
  api,
  type Frame,
  type Lineage,
  type Trace,
  type Selection,
} from "../../api/client";

const pretty = (obj: unknown) => JSON.stringify(obj, null, 2);

function Chain({ node }: { node: Lineage }) {
  return (
    <div className="chain">
      <strong>
        {node.frame_id} · {node.operation}
      </strong>
      <div className="caption">
        {node.verified_at_read ? "✓ 哈希校验通过" : "未验证"} ·{" "}
        {node.content_hash}
      </div>
      <details open>
        <summary>冻结 SQL</summary>
        <pre>{node.compiled_sql || "无独立 SQL"}</pre>
      </details>
      {node.parents.map((p) => (
        <Chain node={p} key={p.frame_id} />
      ))}
    </div>
  );
}

async function fetchTrace(message: string) {
  const all: Trace[] = [];
  let offset: number | null = 0;
  while (offset !== null) {
    const page: { steps: Trace[]; next_offset: number | null } = await api(
      "/messages/" + message + "/trace?offset=" + offset,
    );
    all.push(...page.steps);
    offset = page.next_offset;
  }
  return all;
}

export function Drawer({
  selection,
  close,
}: {
  selection: Selection;
  close: () => void;
}) {
  const { thread, message, citation: c } = selection;
  const [tech, setTech] = useState(!c);
  const [cell, setCell] = useState<Lineage>();
  const [steps, setSteps] = useState<Trace[]>([]);
  const [frame, setFrame] = useState<Frame>();
  const [error, setError] = useState("");
  const [cursors, setCursors] = useState<string[]>([]);
  const base = "/lineage/";
  const query = new URLSearchParams({
    thread_id: thread,
    frame_id: c?.frame_id || "",
  }).toString();
  const backed = !!c && c.source !== "llm";
  const metadata = c?.kind === "metadata";
  const kind =
    c?.kind &&
    {
      dimension: "维度",
      metric: "指标",
      rank: "排名",
      date: "日期",
      metadata: "查询元数据",
      derived: "派生值",
    }[c.kind];
  const title = c ? (kind || "数据") + "证据" : "执行记录";
  useEffect(() => {
    function escape(e: KeyboardEvent) {
      if (e.key === "Escape") close();
    }
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [close]);
  useEffect(() => {
    let active = true;
    fetchTrace(message)
      .then((r) => active && setSteps(r))
      .catch((e) => active && setError(e.message));
    if (backed && !metadata)
      api<Lineage>(
        base +
          "cell?" +
          query +
          "&row=" +
          c.row +
          "&column=" +
          encodeURIComponent(c.column),
      )
        .then((r) => {
          if (!active) return;
          if (
            c.kind !== "rank" &&
            c.evidence_id &&
            c.evidence_id !== r.cell_evidence_id
          ) {
            setError("引用与保存的单元格不一致。");
          } else setCell(r);
        })
        .catch((e) => active && setError(e.message));
    return () => {
      active = false;
    };
  }, [selection]);
  useEffect(() => {
    if (!backed) return;
    let active = true;
    const cursor = cursors.at(-1);
    api<Frame>(
      base +
        "frame?" +
        query +
        (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""),
    )
      .then((r) => {
        if (!active) return;
        if (
          c.frame_evidence_id &&
          r.evidence.evidence_id !== c.frame_evidence_id
        ) {
          setError("引用与保存的结果集不一致。");
        } else setFrame(r);
      })
      .catch((e) => active && setError(e.message));
    return () => {
      active = false;
    };
  }, [selection, cursors]);
  const definition = cell?.metric_definition;
  const metrics = cell?.parents[0]?.business_scope.metrics;
  return (
    <div className="overlay" onClick={close}>
      <aside
        className="drawer"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between">
          <h2>{title}</h2>
          <button autoFocus onClick={close} aria-label="关闭" className="close">
            ×
          </button>
        </div>
        {c && (
          <div className="value">
            {c.display_value} <small>{c.unit}</small>
          </div>
        )}
        <div className="tabs">
          {c && (
            <button aria-pressed={!tech} onClick={() => setTech(false)}>
              业务口径
            </button>
          )}
          <button aria-pressed={tech} onClick={() => setTech(true)}>
            技术 & Trace
          </button>
        </div>
        {error && <div className="warning">{error}</div>}
        {c?.rule && <p>{c.rule}</p>}
        {metadata && frame && c && (
          <div>
            <h3>
              已保存 {frame.row_count} 行 · {c.frame_id}
            </h3>
            <p className="caption">
              {frame.evidence.verified_at_read ? "已核验结果集" : "未核验"}
              {frame.query_limit != null &&
                ` · 查询上限 ${frame.query_limit} 行`}
              {frame.limit_truncated ? " · 查询已截断" : ""}
            </p>
            <code>{c.evidence_id}</code>
          </div>
        )}
        {c?.warning && <div className="warning">{c.warning}</div>}
        {cell?.source_status === "changed" && (
          <div className="warning">原始数据已变化，以下为冻结结果。</div>
        )}
        {cell?.source_status === "unavailable" && (
          <p className="caption">原数据源离线 · 正在查看历史证据</p>
        )}
        {backed && !(metadata ? frame : cell) && !error && <p>正在校验证据…</p>}
        {!tech && cell && c && (
          <>
            <h3>
              {c.column} · {c.kind === "rank" ? "排序依据" : "原值"}{" "}
              {String(cell.raw_value ?? "—")}
            </h3>
            <p>{definition?.description}</p>
            {definition?.expression && <pre>{definition.expression}</pre>}
            {metrics &&
              Object.entries(metrics).map(([name, m]) => (
                <details key={name} open>
                  <summary>{name}</summary>
                  <p>{m.description}</p>
                  <pre>{m.expression}</pre>
                </details>
              ))}
            <h3>时间与筛选</h3>
            <pre>
              {pretty(
                Object.fromEntries(
                  Object.entries(cell.query).filter(([key]) =>
                    /time|range|filter|dimension|having|date/.test(key),
                  ),
                ),
              )}
            </pre>
            {frame && (
              <>
                <h3>明细 · {frame.row_count} 行</h3>
                {frame.limit_truncated && (
                  <div className="warning">查询已截断，仅保存部分结果。</div>
                )}
                <div className="overflow-auto">
                  <table>
                    <thead>
                      <tr>
                        <th>行号</th>
                        {Object.keys(frame.rows[0] || {}).map((k) => (
                          <th key={k}>{k}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {frame.rows.map((row, i) => (
                        <tr key={i}>
                          <td>{frame.offset + i}</td>
                          {Object.entries(row).map(([key, value]) => (
                            <td
                              key={key}
                              className={
                                c.row === frame.offset + i && key === c.column
                                  ? "highlight"
                                  : ""
                              }
                            >
                              {String(value ?? "—")}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <div className="flex gap-5 mt-3">
                  <button
                    disabled={!cursors.length}
                    onClick={() => setCursors(cursors.slice(0, -1))}
                  >
                    上一页
                  </button>
                  <button
                    disabled={!frame.next_cursor}
                    onClick={() => setCursors([...cursors, frame.next_cursor!])}
                  >
                    下一页
                  </button>
                </div>
              </>
            )}
          </>
        )}
        {tech && (
          <>
            {cell && c && (
              <>
                <h3>
                  单元格 · {c.frame_id} / 行 {c.row} / {c.column}
                </h3>
                <code>{c.evidence_id || cell.cell_evidence_id}</code>
                <h3>计算血缘</h3>
                <Chain node={cell} />
                <details>
                  <summary>完整计算与输入坐标</summary>
                  <pre>{pretty(cell.calculation)}</pre>
                </details>
              </>
            )}
            <h3>本轮 Trace</h3>
            {steps.map((s) => (
              <details key={s.step}>
                <summary>
                  {s.step} · {s.tool} {s.frame_id} · {s.elapsed_ms} ms ·{" "}
                  {s.status}
                </summary>
                <pre>{pretty({ args: s.args, summary: s.summary })}</pre>
              </details>
            ))}
          </>
        )}
      </aside>
    </div>
  );
}
