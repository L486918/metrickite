import { useRef, type ReactNode, type RefObject } from "react";
import type {
  Answer,
  Citation,
  Progress,
  Source,
  Thread,
  Workspace,
} from "../../types/studio";
import { Icon } from "../../common/Icon";
import { Delivery } from "./AnswerDelivery";

const ideas = [
  ["查找指标", "这个模型有哪些可用指标？请按业务主题分类。"],
  ["拆解公式", "选一个派生指标，说明它的计算口径和依赖。"],
  ["探索维度", "哪些维度适合用来分析业务变化？"],
];

export function ChatView({
  panelToggle,
  ws,
  sources,
  active,
  sourceName,
  current,
  messages,
  sending,
  progress,
  busy,
  ready,
  mismatch,
  oldSource,
  consoleOpen,
  setConsoleOpen,
  error,
  prompt,
  setPrompt,
  mode,
  setMode,
  bottom,
  navigate,
  refresh,
  change,
  submit,
  onSelectCitation,
}: {
  panelToggle: ReactNode;
  ws?: Workspace;
  sources: Source[];
  active?: Source;
  sourceName?: string;
  current?: Thread;
  messages: Answer[];
  sending: string;
  progress: Progress[];
  busy: boolean;
  ready?: boolean;
  mismatch: boolean;
  oldSource?: Source;
  consoleOpen: boolean;
  setConsoleOpen: (open: boolean) => void;
  error: string;
  prompt: string;
  setPrompt: (value: string) => void;
  mode: string;
  setMode: (value: string) => void;
  bottom: RefObject<HTMLDivElement | null>;
  navigate: (next?: string) => void;
  refresh: (reload?: boolean) => Promise<void>;
  change: (path: string, body: object, chat: boolean) => Promise<void>;
  submit: () => Promise<void>;
  onSelectCitation: (messageId: string, citation?: Citation) => void;
}) {
  const textarea = useRef<HTMLTextAreaElement>(null);

  return (
    <>
      <header className="topbar">
        {panelToggle}
        <span className="breadcrumb">
          会话 <span>/</span>
        </span>
        <strong className="truncate">{current?.title || "新数据任务"}</strong>
        <button
          className="pill"
          title="配置数据源"
          disabled={busy}
          onClick={() => navigate("#sources")}
        >
          <Icon name="db" size={13} />
          <span className="truncate">
            {mismatch ? oldSource?.name || "历史数据源" : sourceName}
          </span>
        </button>
        <span className="status">
          <i className={ready ? "online" : ""} />
          {busy ? "处理中" : mismatch ? "只读" : ready ? "就绪" : "待配置"}
        </span>
        <button
          className="console-button"
          aria-pressed={consoleOpen}
          onClick={() => setConsoleOpen(!consoleOpen)}
        >
          <Icon name="console" />
          <span>控制台</span>
        </button>
      </header>
      {consoleOpen && (
        <section className="console-panel">
          <div className="row">
            <strong>当前工作区</strong>
            <button
              className="icon-button ml-auto"
              aria-label="关闭控制台"
              onClick={() => setConsoleOpen(false)}
            >
              <Icon name="close" />
            </button>
          </div>
          <dl>
            <dt>数据源</dt>
            <dd>{ws?.db_path || "未选择"}</dd>
            <dt>语义模型</dt>
            <dd>{ws?.model_path || "未绑定"}</dd>
            <dt>指标数量</dt>
            <dd>{ws?.metric_count || 0}</dd>
          </dl>
          <div className="actions">
            <button onClick={() => navigate("#sources")} disabled={busy}>
              配置数据源
            </button>
            <button onClick={() => refresh(true)} disabled={busy}>
              <Icon name="reload" size={14} />
              重新加载
            </button>
          </div>
        </section>
      )}
      <section className="conversation">
        <div className="inner">
          {!messages.length && !sending && (
            <div className="welcome">
              <span className="welcome-icon">
                <Icon name="db" size={21} />
              </span>
              <h1>数据分析工作台</h1>
              <p>
                {ws?.ready
                  ? "用自然语言查询业务指标、分析数据变化。点击回答中的指标值、维度或名次，查看计算口径、明细和 SQL。"
                  : "选择本地 DuckDB 文件，绑定对应的 YAML 语义模型，即可开始分析。"}
              </p>
              <div className="capabilities">
                <Icon name="spark" size={15} />
                指标查询
                <span />
                语义模型
                <span />
                数据追溯
              </div>
              {ws && !ws.ready ? (
                <button
                  className="primary setup"
                  onClick={() => navigate("#sources")}
                >
                  <Icon name="db" />
                  配置数据源
                </button>
              ) : (
                <>
                  <h4>可以这样问</h4>
                  <div className="ideas">
                    {ideas.map(([title, q]) => (
                      <button
                        key={title}
                        onClick={() => {
                          setPrompt(q);
                          textarea.current?.focus();
                        }}
                      >
                        <div>
                          <strong>{title}</strong>
                          <p>{q}</p>
                        </div>
                        <Icon name="arrow" size={17} />
                      </button>
                    ))}
                  </div>
                </>
              )}
            </div>
          )}
          {messages.map((m) =>
            m.role === "user" ? (
              <div key={m.id} className="question">
                {m.template}
              </div>
            ) : (
              <Delivery
                key={m.id}
                answer={m}
                open={(citation) => onSelectCitation(m.id, citation)}
              />
            ),
          )}
          {sending && <div className="question">{sending}</div>}
          {progress.length > 0 && (
            <details className="progress" open={busy}>
              <summary>
                {busy ? "正在分析…" : "执行记录"} · {progress.length} 步
              </summary>
              {progress.map((p) => (
                <div key={p.step}>
                  {p.tool}　{p.frame_id} {p.message || p.status}{" "}
                  {p.elapsed_ms != null ? p.elapsed_ms + " ms" : ""}
                </div>
              ))}
            </details>
          )}
          <div ref={bottom} />
        </div>
      </section>
      <div className="composer inner">
        {error && (
          <div role="alert" className="warning">
            {error}
          </div>
        )}
        {mismatch ? (
          <div className="warning">
            此会话使用了其他数据源，当前仅供查看。
            {oldSource && (
              <button
                className="underline"
                disabled={busy}
                onClick={() =>
                  change("/sources/" + oldSource.id + "/activate", {}, true)
                }
              >
                切回「{oldSource.name}」
              </button>
            )}
          </div>
        ) : (
          ws &&
          !ws.ready &&
          ws.error?.code !== "NO_MODEL_LOADED" && (
            <div className="warning">
              {ws.error?.message || "数据源不可用，请检查文件路径。"}
            </div>
          )
        )}
        <div className="input">
          <textarea
            ref={textarea}
            disabled={!ready}
            maxLength={16000}
            value={prompt}
            rows={1}
            placeholder={
              ready
                ? "输入数据问题…"
                : mismatch
                  ? "历史会话仅供查看"
                  : "请先配置数据源和语义模型"
            }
            aria-label="输入问题"
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing
              ) {
                e.preventDefault();
                void submit();
              }
            }}
          />
          <div className="toolbar row">
            <button
              className="icon-button"
              title="管理数据源"
              aria-label="管理数据源"
              onClick={() => navigate("#sources")}
              disabled={busy}
            >
              <Icon name="add" size={18} />
            </button>
            <label className="pill">
              <Icon name="db" size={14} />
              <span className="truncate">{sourceName}</span>
              <Icon name="down" size={12} />
              <select
                aria-label="切换数据源"
                disabled={busy}
                value={active?.id || ""}
                onChange={(e) =>
                  e.target.value === "manage"
                    ? navigate("#sources")
                    : change("/sources/" + e.target.value + "/activate", {}, true)
                }
              >
                {!active && (
                  <option value="" disabled>
                    {sourceName}
                  </option>
                )}
                {sources.map((s) => (
                  <option value={s.id} key={s.id}>
                    {s.name} · {s.model_name}
                  </option>
                ))}
                <option value="manage">管理数据源…</option>
              </select>
            </label>
            {ws?.model_name && (
              <button
                className="bound-model"
                title={"查看语义模型 " + ws.model_name}
                onClick={() => navigate("#model")}
                disabled={busy}
              >
                <Icon name="model" size={14} />
                <span className="truncate">{ws.model_name}</span>
              </button>
            )}
            <label className="mode">
              {mode === "strict" ? "严格核验" : "直接标注"}
              <Icon name="down" size={12} />
              <select
                value={mode}
                aria-label="交付模式"
                disabled={busy}
                onChange={(e) => setMode(e.target.value)}
              >
                <option value="strict">严格核验</option>
                <option value="normal">直接标注</option>
              </select>
            </label>
            <button
              className="send"
              aria-label="发送"
              disabled={!prompt.trim() || busy || !ready}
              onClick={submit}
            >
              <Icon name="send" size={18} />
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
