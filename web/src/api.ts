export type Workspace = {
  id: string;
  ready: boolean;
  model_name: string | null;
  db_path: string;
  model_path: string | null;
  metric_count: number;
  catalog_version: string;
  error?: { code: string; message: string };
};
export type Binding = {
  id?: string;
  name: string;
  model_path: string;
  db_path: string;
};
export type Source = Binding & {
  id: string;
  workspace_id: string;
  model_name: string;
  metric_count: number;
};
export type Studio = {
  workspace: Workspace;
  sources: Source[];
  active_id: string | null;
};
export type Thread = { id: string; title: string; workspace_id: string };
export type Citation = {
  token: string;
  kind?: "metric" | "dimension" | "date" | "rank" | "metadata" | "derived";
  rule?: string;
  evidence_id?: string;
  frame_evidence_id?: string;
  display_value: string;
  raw_value: unknown;
  unit?: string;
  warning?: string;
} & (
  | { source: "llm"; frame_id?: never; row?: never; column?: never }
  | {
      source: "python_transform" | "metrickite";
      frame_id: string;
      row?: number;
      column: string;
    }
);
export type TableCell = {
  row: number;
  column: string;
  raw_value: unknown;
  display_value: string;
  kind?: "metric" | "dimension" | "date" | "derived";
  source: "python_transform" | "metrickite";
  evidence_id: string;
};
export type TableView = {
  frame_id: string;
  frame_evidence_id: string;
  columns: string[];
  ranked: boolean;
  rows: TableCell[][];
  row_count: number;
  complete: boolean;
  time_range?: string[] | null;
};
export type Answer = {
  id: string;
  role: string;
  template: string;
  status: string;
  citations: Citation[];
  tables?: TableView[];
  caveats: string[];
  degraded: boolean;
};
export type Selection = {
  message: string;
  thread: string;
  citation?: Citation;
};
export type Progress = {
  step: number;
  tool?: string;
  frame_id?: string;
  elapsed_ms?: number;
  message?: string;
  reason?: string;
  status?: string;
};
export type Trace = Progress & { args: unknown; summary: { message?: string } };
export type Frame = {
  rows: Record<string, unknown>[];
  next_cursor: string | null;
  offset: number;
  row_count: number;
  query_limit?: number | null;
  limit_truncated: boolean;
  evidence: { evidence_id: string; verified_at_read: boolean };
};
export type Lineage = {
  raw_value: unknown;
  frame_id: string;
  operation: string;
  parents: Lineage[];
  compiled_sql: string;
  verified_at_read: boolean;
  content_hash: string;
  source_status: string;
  query: Record<string, unknown>;
  cell_evidence_id: string;
  metric_definition?: {
    expression?: string;
    description?: string;
    unit?: string;
  };
  business_scope: {
    metrics?: Record<string, { description: string; expression: string }>;
  };
  calculation: Record<string, unknown>;
};

async function checked(path: string, init?: RequestInit) {
  const response = await fetch("/api" + path, init);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    if (data.detail?.code) {
      const d = data.detail;
      throw new Error(
        [
          d.code,
          d.model_path,
          d.message,
          d.repair_hint,
          d.details && JSON.stringify(d.details, null, 2),
        ]
          .filter(Boolean)
          .join("\n"),
      );
    }
    throw new Error(
      data.detail?.message ||
        (typeof data.detail === "string"
          ? data.detail
          : "请求失败 · " + response.status),
    );
  }
  return response;
}

function post(data: unknown) {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  };
}

export async function api<T>(path: string, data?: unknown): Promise<T> {
  return (
    await checked(path, data === undefined ? undefined : post(data))
  ).json();
}

export async function remove(path: string): Promise<void> {
  await checked(path, { method: "DELETE" });
}

export async function ask(
  thread: string,
  prompt: string,
  mode: string,
  progress: (event: string, item: Progress) => void,
) {
  const response = await checked(
    "/threads/" + thread + "/turns",
    post({ prompt, mode }),
  );
  if (!response.body) throw new Error("无法读取分析进度");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "",
    ended = false;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += value;
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop()!;
    for (const block of blocks) {
      const lines = block.split(/\r?\n/);
      const type = lines.find((line) => line.startsWith("event:"));
      const body = lines.find((line) => line.startsWith("data:"));
      if (!type || !body) continue;
      const event = type.slice(6).trim();
      const item = JSON.parse(body.slice(5).trim());
      if (event === "error" || event === "answer_final") {
        ended = true;
      } else {
        progress(event, item);
      }
    }
  }
  if (!ended) throw new Error("连接意外中断，请重新打开对话。");
}
