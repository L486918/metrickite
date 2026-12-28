import Markdown from "react-markdown";
import type { Root, RootContent, Element } from "hast";
import type { Answer, Citation, TableCell, TableView } from "../../types/studio";

// Split text nodes after parsing Markdown so emphasis, lists and inline code retain their structure.
function chips() {
  return (tree: Root) => {
    function visit(parent: Root | Element) {
      parent.children = parent.children.flatMap((node): RootContent[] => {
        if (node.type === "element") visit(node);
        if (node.type !== "text") return [node];
        return node.value
          .split(/(\{[A-Za-z_]\w*\})/g)
          .map((value, index): RootContent =>
            index % 2
              ? {
                  type: "element",
                  tagName: "mark",
                  properties: {},
                  children: [{ type: "text", value: value.slice(1, -1) }],
                }
              : { type: "text", value },
          );
      }) as Element["children"];
    }
    visit(tree);
  };
}

function EvidenceChip({ item, open }: { item: Citation; open: () => void }) {
  const label =
    item.warning ||
    item.rule ||
    (item.source === "python_transform" ? "Python 派生" : "查看数据证据");
  return (
    <button
      className={"chip " + item.source + " " + (item.kind || "")}
      onClick={open}
      title={label}
    >
      {item.source === "llm"
        ? "⚠ "
        : item.source === "python_transform"
          ? "ƒ "
          : ""}
      {item.display_value}
      {item.unit && !item.display_value.endsWith(item.unit) ? item.unit : ""}
    </button>
  );
}

function cellCitation(table: TableView, cell: TableCell): Citation {
  return {
    token: cell.evidence_id,
    source: cell.source,
    kind: cell.kind,
    frame_id: table.frame_id,
    frame_evidence_id: table.frame_evidence_id,
    row: cell.row,
    column: cell.column,
    display_value: cell.display_value,
    raw_value: cell.raw_value,
    evidence_id: cell.evidence_id,
  };
}

function DataTable({
  table,
  open,
}: {
  table: TableView;
  open: (item: Citation) => void;
}) {
  const headers = table.ranked ? ["排名", ...table.columns] : table.columns;
  return (
    <section className="data-view" tabIndex={-1}>
      <div className="view-title">
        <strong>{table.ranked ? "指标排行 · 降序" : "查询结果"}</strong>
        {table.time_range && (
          <span>
            {table.time_range[0]} 至 {table.time_range[1]}（不含）
          </span>
        )}
        <code>{table.frame_id}</code>
      </div>
      {table.rows.length === 0 ? (
        <p className="caption px-4">没有可展示的记录</p>
      ) : (
        <div className="result-scroll">
          <table>
            <thead>
              <tr>
                {headers.map((column) => (
                  <th key={column}>{column}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {table.rows.map((cells, rowIndex) => (
                <tr key={rowIndex}>
                  {table.ranked && <td>{rowIndex + 1}</td>}
                  {cells.map((cell) => {
                    const item = cellCitation(table, cell);
                    return (
                      <td key={cell.column}>
                        <EvidenceChip item={item} open={() => open(item)} />
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="view-footer">
        <span>
          展示 {table.rows.length} 行 · 已保存 {table.row_count} 行
        </span>
        {!table.complete && (
          <span className="partial">结果不完整，保存行数不能作为总数</span>
        )}
      </div>
    </section>
  );
}

export function Delivery({
  answer,
  open,
}: {
  answer: Answer;
  open: (item?: Citation) => void;
}) {
  const lookup = new Map(answer.citations.map((c) => [c.token, c]));
  function body(template: string) {
    return (
      <Markdown
        skipHtml
        disallowedElements={["img", "a"]}
        unwrapDisallowed
        rehypePlugins={[chips]}
        components={{
          mark: ({ children }) => {
            const c = lookup.get(String(children));
            return c ? (
              <EvidenceChip item={c} open={() => open(c)} />
            ) : (
              <>{children}</>
            );
          },
        }}
      >
        {template}
      </Markdown>
    );
  }
  return (
    <article className="answer">
      <div className="flex items-center gap-2 mb-4">
        <span className="spark">✦</span>
        <strong>溯鸢</strong>
        <button className="link ml-auto" onClick={() => open()}>
          查看 Trace ↗
        </button>
      </div>
      {answer.degraded && (
        <div className="warning">⚠ 已降级：含未经验证数字</div>
      )}
      {answer.status === "error" ? (
        <div className="warning">{answer.template}</div>
      ) : (
        <>
          {body(answer.template)}
          {answer.tables?.map((table, i) => (
            <DataTable key={`${table.frame_id}-${i}`} table={table} open={open} />
          ))}
        </>
      )}
      {answer.caveats.length > 0 && (
        <div className="caveats">
          <strong>口径说明</strong>
          {answer.caveats.map((c, i) => (
            <div key={i}>{body(c)}</div>
          ))}
        </div>
      )}
    </article>
  );
}
