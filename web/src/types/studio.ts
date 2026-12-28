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
