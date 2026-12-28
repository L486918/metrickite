import { useEffect, useState } from "react";
import { api, type Workspace } from "../../api/client";

type Dataset = {
  name: string;
  role: "fact" | "dim";
  description: string;
  source: string;
  primary_key: string[];
  unique_keys: string[][];
  time_policy: { mode: string; default_time: string; allowed_grains: string[] };
  fields: {
    name: string;
    expression: string;
    datatype: string;
    description: string;
    is_time: boolean;
    dimension: boolean;
  }[];
};
type Relation = {
  name: string;
  from: string;
  to: string;
  from_columns: string[];
  to_columns: string[];
  cardinality: string;
  description: string;
};
type Metric = {
  name: string;
  type: "base" | "derived";
  expression: string;
  unit: string;
  description: string;
  root_datasets: string[];
  dependencies: string[];
  additivity: string;
  filters: unknown[];
  guardrails: string[];
};
type CatalogData = {
  model_name: string;
  version: string;
  version_hash: string;
  datasets: Dataset[];
  metrics: Metric[];
  relationships: Relation[];
  validation: { status: string; strict_error?: { message: string } };
  acceptance: {
    status: string;
    accepted: boolean;
    scopes: {
      name: string;
      metrics: string[];
      status: string;
      accepted: boolean;
    }[];
  };
};

const cardinality = (r: Relation) =>
  r.cardinality === "one_to_one" ? "1 : 1" : "N : 1";
const statusLabels: Record<string, string> = {
  not_checked: "未验收",
  stale_model: "报告模型已变更",
  stale_data: "报告数据已变更",
  invalid_report: "报告无效",
  source_unavailable: "数据源离线",
  needs_review: "待复核",
  failed: "未通过",
  passed: "待核实验收版本",
};

function Relations({
  data,
  selected,
  select,
}: {
  data: CatalogData;
  selected?: string;
  select: (name: string) => void;
}) {
  // Lay out each table once. Shared dimensions merge into the same node, including multi-hop paths.
  const depth = new Map<string, number>();
  const { datasets, relationships } = data;
  for (const d of datasets) depth.set(d.name, 0);
  for (let pass = 0; pass < datasets.length; pass++) {
    let changed = false;
    for (const r of relationships) {
      const next = depth.get(r.from)! + 1;
      if (next > depth.get(r.to)!) {
        depth.set(r.to, next);
        changed = true;
      }
    }
    if (!changed) break;
  }
  const levels = Array.from(new Set(depth.values()))
    .sort((a, b) => a - b)
    .map((level) => datasets.filter((d) => depth.get(d.name) === level));
  const nodes = levels.flatMap((column, x) =>
    column.map((d, i) => ({
      d,
      x: x * 320 + 22,
      y: 24 + i * 105 + Math.max(0, (levels[0].length - column.length) * 35),
    })),
  );
  const positions = new Map(nodes.map((n) => [n.d.name, n]));
  const width = Math.max(260, levels.length * 320 - 65),
    height = Math.max(235, ...nodes.map((n) => n.y + 100));
  return (
    <div className="map-scroll">
      <div className="relative" style={{ height, width }}>
        <svg width={width} height={height} aria-hidden="true">
          <defs>
            <marker
              id="arrow"
              markerWidth="6"
              markerHeight="6"
              refX="5"
              refY="3"
              orient="auto"
            >
              <path d="M0 0L6 3L0 6Z" fill="#61968e" />
            </marker>
          </defs>
          {relationships.map((r) => {
            const from = positions.get(r.from)!,
              to = positions.get(r.to)!;
            const x = from.x + 207,
              y = from.y + 36,
              end = to.x - 4,
              target = to.y + 36;
            const active = selected === r.from || selected === r.to;
            const labelX = x + 51,
              labelY = y + (target - y) * 0.43;
            return (
              <g key={r.name}>
                <title>
                  {r.name} · {r.from_columns.join(", ")} →{" "}
                  {r.to_columns.join(", ")}
                </title>
                <path
                  fill="none"
                  stroke={active ? "#138574" : "#9cbdb7"}
                  strokeWidth={active ? 2 : 1.5}
                  markerEnd="url(#arrow)"
                  d={[
                    "M",
                    x,
                    y,
                    "C",
                    x + 62,
                    y,
                    end - 62,
                    target,
                    end,
                    target,
                  ].join(" ")}
                />
                <rect
                  x={labelX - 20}
                  y={labelY - 11}
                  width="40"
                  height="22"
                  rx="6"
                  fill="#e8f4ef"
                />
                <text
                  x={labelX}
                  y={labelY + 4}
                  textAnchor="middle"
                  fontSize="11"
                  fill="#116557"
                >
                  {cardinality(r)}
                </text>
              </g>
            );
          })}
        </svg>
        {nodes.map(({ d, x, y }) => (
          <button
            style={{ left: x, top: y }}
            className="node table-node"
            key={d.name}
            aria-pressed={selected === d.name}
            onClick={() => select(d.name)}
          >
            <span className={d.role}>{d.role === "fact" ? "Fact" : "Dim"}</span>{" "}
            <small>{d.fields.length} 字段</small>
            <strong title={d.name} className="block truncate">
              {d.name}
            </strong>
          </button>
        ))}
      </div>
    </div>
  );
}

function Formula({
  root,
  metrics,
  selected,
  select,
}: {
  root: Metric;
  metrics: Map<string, Metric>;
  selected: string;
  select: (name: string) => void;
}) {
  return (
    <li>
      <button
        className="node formula"
        aria-pressed={selected === root.name}
        onClick={() => select(root.name)}
      >
        <span className={root.type}>
          {root.type === "base" ? "基础" : "派生"}
        </span>
        <strong>{root.name}</strong>
        <code>{root.expression}</code>
      </button>
      {!!root.dependencies.length && (
        <ul>
          {root.dependencies.map((name) => (
            <Formula
              key={name}
              root={metrics.get(name)!}
              metrics={metrics}
              selected={selected}
              select={select}
            />
          ))}
        </ul>
      )}
    </li>
  );
}

function TableInfo({
  dataset: d,
  relations,
}: {
  dataset: Dataset;
  relations: Relation[];
}) {
  return (
    <>
      <div className="eyebrow">数据集　/　{d.role.toUpperCase()}</div>
      <h2>{d.name}</h2>
      <p>{d.description}</p>
      <h3>数据源与主键</h3>
      <code>{d.source}</code>
      <div>主键　{d.primary_key.join(", ") || "未声明"}</div>
      {d.unique_keys.map((keys) => (
        <div key={keys.join()}>唯一键　{keys.join(", ")}</div>
      ))}
      <h3>时间策略</h3>
      <p>
        {d.time_policy.mode} · {d.time_policy.default_time || "无默认时间"}{" "}
        {d.time_policy.allowed_grains.join(" / ")}
      </p>
      <details>
        <summary>查看完整时间策略</summary>
        <pre>{JSON.stringify(d.time_policy, null, 2)}</pre>
      </details>
      <h3>关联关系</h3>
      {!relations.length && <p>无关联关系</p>}
      {relations.map((r) => (
        <section className="field" key={r.name}>
          <strong>
            {r.name} · {cardinality(r)}
          </strong>
          <code>
            {r.from}.{r.from_columns.join(", ")} → {r.to}.
            {r.to_columns.join(", ")}
          </code>
          {r.description}
        </section>
      ))}
      <h3>字段 · {d.fields.length}</h3>
      {d.fields.map((f) => (
        <section key={f.name} className="field">
          <strong>{f.name}</strong> · {f.datatype}{" "}
          {f.is_time ? "时间" : f.dimension ? "维度" : ""}
          <code>{f.expression}</code>
          {f.description}
        </section>
      ))}
    </>
  );
}

function MetricInfo({
  metric: m,
  data,
  openTable,
}: {
  metric: Metric;
  data: CatalogData;
  openTable: (name: string) => void;
}) {
  const scopes = data.acceptance.scopes.filter((s) =>
    s.metrics.includes(m.name),
  );
  return (
    <>
      <div className="eyebrow">
        指标　/　{m.type === "derived" ? "派生" : "基础"}
      </div>
      <h2>{m.name}</h2>
      <p>{m.description}</p>
      <h3>计算公式</h3>
      <pre>{m.expression}</pre>
      <div>单位　{m.unit || "未声明"}</div>
      <div>可加性　{m.additivity}</div>
      <h3>来源数据集</h3>
      {m.root_datasets.map((name) => (
        <button
          key={name}
          className="link block"
          onClick={() => openTable(name)}
        >
          {name} ↗
        </button>
      ))}
      {!!m.filters.length && (
        <>
          <h3>过滤条件</h3>
          <pre>{JSON.stringify(m.filters, null, 2)}</pre>
        </>
      )}
      {m.guardrails.map((g) => (
        <p key={g}>{g}</p>
      ))}
      <h3>业务范围验收</h3>
      {scopes.length
        ? scopes.map((s) => (
            <p key={s.name}>
              {s.name} ·{" "}
              {s.accepted ? "已验收" : statusLabels[s.status] || s.status}
            </p>
          ))
        : "暂无匹配的验收范围"}
    </>
  );
}

export function Catalog({
  ws,
  active,
  reload,
}: {
  ws?: Workspace;
  active: boolean;
  reload: () => Promise<void>;
}) {
  const [data, setData] = useState<CatalogData>();
  const [error, setError] = useState("");
  const [formula, setFormula] = useState(false);
  const [table, setTable] = useState("");
  const [root, setRoot] = useState("");
  const [metric, setMetric] = useState("");
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (!active || !ws) return;
    let live = true;
    setLoading(true);
    setError("");
    api<CatalogData>("/model")
      .then((value) => {
        if (!live) return;
        setData(value);
        const first =
          value.metrics.find((m) => m.type === "derived") || value.metrics[0];
        setTable((old) =>
          value.datasets.some((d) => d.name === old)
            ? old
            : value.datasets.find((d) => d.role === "fact")?.name ||
              value.datasets[0]?.name ||
              "",
        );
        setRoot((old) =>
          value.metrics.some((m) => m.name === old) ? old : first?.name || "",
        );
        setMetric((old) =>
          value.metrics.some((m) => m.name === old) ? old : first?.name || "",
        );
      })
      .catch((e) => {
        if (live) {
          setError(e.message);
          setData(undefined);
        }
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
    };
  }, [ws, active]);
  const metrics = new Map(data?.metrics.map((m) => [m.name, m]));
  const d = data?.datasets.find((d) => d.name === table);
  const m = metrics.get(metric);
  function openTable(name: string) {
    setFormula(false);
    setTable(name);
  }
  return (
    <div className="catalog" hidden={!active}>
      <div className="review-heading">
        <div>
          <div className="eyebrow">语义模型　/　只读审核</div>
          <h2>{data?.model_name || "语义模型"}</h2>
        </div>
        <button className="new" disabled={loading} onClick={reload}>
          ↻　刷新 YAML
        </button>
      </div>
      {error && (
        <div role="alert" className="warning whitespace-pre-wrap">
          {error}
        </div>
      )}
      {loading && <div>正在加载模型…</div>}
      {data && (
        <>
          <div className="summary">
            <code>
              Ossie {data.version} · {data.version_hash}
            </code>
            <span>
              {data.validation.status === "passed"
                ? "✓ 静态校验通过"
                : "兼容加载 · 严格校验未通过"}
            </span>
            <span>
              业务范围 ·{" "}
              {data.acceptance.accepted
                ? "已验收"
                : statusLabels[data.acceptance.status] ||
                  data.acceptance.status}
            </span>
          </div>
          {data.validation.strict_error && (
            <div className="warning">
              {data.validation.strict_error.message}
            </div>
          )}
          <div className="review-grid">
            <section className="visual">
              <div className="tabs">
                <button
                  aria-pressed={!formula}
                  onClick={() => setFormula(false)}
                >
                  主体关系图 · {data.datasets.length}
                </button>
                <button aria-pressed={formula} onClick={() => setFormula(true)}>
                  指标公式树 · {data.metrics.length}
                </button>
              </div>
              {formula ? (
                <>
                  <div className="pick">
                    <label>
                      根指标　
                      <select
                        aria-label="根指标"
                        value={root}
                        onChange={(e) => {
                          setRoot(e.target.value);
                          setMetric(e.target.value);
                        }}
                      >
                        {data.metrics.map((m) => (
                          <option key={m.name} value={m.name}>
                            {m.name}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>
                  <ul className="tree">
                    {metrics.get(root) ? (
                      <Formula
                        root={metrics.get(root)!}
                        metrics={metrics}
                        selected={metric}
                        select={setMetric}
                      />
                    ) : (
                      "暂无指标"
                    )}
                  </ul>
                </>
              ) : (
                <>
                  <Relations data={data} selected={table} select={setTable} />
                  <div className="caption p-4">
                    Fact 事实表　·　Dim 维表　·　N : 1 多对一　·　1 : 1 一对一
                  </div>
                </>
              )}
            </section>
            <aside className="inspector">
              {formula
                ? m && (
                    <MetricInfo metric={m} data={data} openTable={openTable} />
                  )
                : d && (
                    <TableInfo
                      dataset={d}
                      relations={data.relationships.filter(
                        (r) => r.from === d.name || r.to === d.name,
                      )}
                    />
                  )}
            </aside>
          </div>
        </>
      )}
    </div>
  );
}
