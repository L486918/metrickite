import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  api,
  ask,
  remove,
  type Answer,
  type Thread,
  type Progress,
  type Selection,
  type Studio,
} from "./api";
import { Delivery } from "./Answer";
import { Drawer } from "./Drawer";
import { Catalog } from "./Catalog";
import { Icon } from "./Icon";
import { SourcePanel } from "./Sources";
import { Sidebar } from "./Sidebar";
import "./style.css";

const ideas = [
  ["查找指标", "这个模型有哪些可用指标？请按业务主题分类。"],
  ["拆解公式", "选一个派生指标，说明它的计算口径和依赖。"],
  ["探索维度", "哪些维度适合用来分析业务变化？"],
];

function App() {
  const [page, setPage] = useState(location.hash);
  const [studio, setStudio] = useState<Studio>();
  const [collapsed, setCollapsed] = useState(false);
  const [consoleOpen, setConsoleOpen] = useState(false);
  const [threads, setThreads] = useState<Thread[]>([]);
  const [current, setCurrent] = useState<Thread>();
  const [messages, setMessages] = useState<Answer[]>([]);
  const [mode, setMode] = useState("strict");
  const [progress, setProgress] = useState<Progress[]>([]);
  const [busy, setBusy] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [sending, setSending] = useState("");
  const [error, setError] = useState("");
  const [selection, setSelection] = useState<Selection>();
  const [menu, setMenu] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const ws = studio?.workspace;
  const sources = studio?.sources || [];
  const active = sources.find((s) => s.id === studio?.active_id);
  const sourceName =
    active?.name || (ws?.ready ? ws.db_path.split("/").pop() : "选择数据源");
  const showModel = page === "#model";
  const showSources = page === "#sources";
  function navigate(next = "") {
    setMenu(false);
    setConsoleOpen(false);
    setError("");
    setPage(next);
    history.replaceState(null, "", next || location.pathname);
  }
  function resetChat() {
    setSelection(undefined);
    setMessages([]);
    setCurrent(undefined);
    setProgress([]);
    setPrompt("");
  }
  async function change(path: string, body: object, chat: boolean) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const next = await api<Studio>(path, body);
      setStudio(next);
      if (
        next.workspace.id !== ws?.id &&
        next.workspace.id !== current?.workspace_id
      )
        resetChat();
      if (chat) navigate();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function refresh(reload = false) {
    setError("");
    try {
      if (reload) await api("/workspace/reload", {});
      setStudio(await api<Studio>("/sources"));
    } catch (e) {
      setError((e as Error).message);
    }
  }
  useEffect(() => {
    void refresh();
    function syncPage() {
      setPage(location.hash);
      setMenu(false);
      setConsoleOpen(false);
    }
    window.addEventListener("hashchange", syncPage);
    api<Thread[]>("/threads")
      .then(setThreads)
      .catch((e) => setError(e.message));
    return () => window.removeEventListener("hashchange", syncPage);
  }, []);
  useEffect(() => {
    if (messages.length || progress.length)
      bottom.current?.scrollIntoView({ block: "end" });
  }, [messages, progress, page]);
  async function choose(thread?: Thread) {
    if (busy) return;
    navigate();
    setBusy(true);
    setProgress([]);
    setSelection(undefined);
    setPrompt("");
    try {
      const data = thread
        ? await api<Answer[]>("/threads/" + thread.id + "/messages")
        : [];
      setCurrent(thread);
      setMessages(data);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  async function removeThread(thread: Thread) {
    if (busy) return;
    setError("");
    try {
      await remove("/threads/" + thread.id);
      setThreads((prev) => prev.filter((item) => item.id !== thread.id));
      if (current?.id === thread.id) resetChat();
    } catch (e) {
      setError((e as Error).message);
    }
  }
  const ready = ws?.ready && (!current || current.workspace_id === ws.id);
  async function submit() {
    const q = prompt.trim();
    if (!q || busy || !ready) return;
    setBusy(true);
    setSending(q);
    setPrompt("");
    setProgress([]);
    setError("");
    let thread = current;
    try {
      if (!thread) {
        const next = await api<Thread>("/threads", {
          title: q.slice(0, 42),
          workspace_id: ws.id,
        });
        setThreads((prev) => [next, ...prev]);
        setCurrent(next);
        thread = next;
      }
      await ask(thread.id, q, mode, (event, data) => {
        setProgress((prev) => {
          const idx = prev.findIndex((item) => item.step === data.step);
          const merged = {
            ...(idx >= 0 ? prev[idx] : undefined),
            ...data,
            tool: data.tool || (idx >= 0 ? prev[idx].tool : event),
          };
          if (idx >= 0) {
            return prev.map((item, i) => (i === idx ? merged : item));
          }
          return [...prev, merged];
        });
      });
    } catch (e) {
      setError(String(e));
      setPrompt(q);
    } finally {
      if (thread)
        try {
          setMessages(
            await api<Answer[]>("/threads/" + thread.id + "/messages"),
          );
        } catch (e) {
          setError(String(e));
        }
      setBusy(false);
      setSending("");
    }
  }
  const mismatch = current && current.workspace_id !== ws?.id;
  const oldSource = sources.find(
    (s) => s.workspace_id === current?.workspace_id,
  );
  const panelToggle = (
    <button
      className="icon-button panel-toggle"
      aria-label="切换侧栏"
      onClick={() =>
        window.matchMedia("(max-width: 760px)").matches
          ? setMenu(!menu)
          : setCollapsed(!collapsed)
      }
    >
      <Icon name="panel" size={18} />
    </button>
  );
  return (
    <div className={"shell" + (collapsed ? " collapsed" : "")}>
      {menu && (
        <button
          aria-label="关闭菜单"
          className="scrim"
          onClick={() => setMenu(false)}
        />
      )}
      <Sidebar
        studio={studio}
        menu={menu}
        panelToggle={panelToggle}
        busy={busy}
        page={page}
        threads={threads}
        current={current}
        navigate={navigate}
        choose={choose}
        removeThread={removeThread}
        reload={() => refresh(true)}
      />
      <main>
        {showSources && studio ? (
          <SourcePanel
            studio={studio}
            change={change}
            back={() => navigate()}
            openModel={() => navigate("#model")}
            busy={busy}
            error={error}
            clearError={() => setError("")}
          />
        ) : showModel ? (
          <>
            <header className="config-top">
              <button
                className="icon-button"
                aria-label="返回"
                onClick={() => navigate()}
              >
                <Icon name="back" size={19} />
              </button>
              <span className="tile">
                <Icon name="model" size={19} />
              </span>
              <div className="min-w-0">
                <h2>语义模型</h2>
                <div className="caption truncate">{sourceName}</div>
              </div>
              <button
                className="secondary ml-auto"
                disabled={busy}
                onClick={() => navigate("#sources")}
              >
                配置数据源
              </button>
            </header>
            {error && (
              <div role="alert" className="warning">
                {error}
              </div>
            )}
            {ws && !ws.model_path ? (
              <div className="empty">
                <Icon name="model" size={26} />
                <strong>尚未绑定语义模型</strong>
                <button
                  className="primary"
                  onClick={() => navigate("#sources")}
                >
                  配置数据源
                </button>
              </div>
            ) : (
              <Catalog
                key={ws?.id}
                active={showModel}
                ws={ws}
                reload={() => refresh(true)}
              />
            )}
          </>
        ) : (
          <>
            <header className="topbar">
              {panelToggle}
              <span className="breadcrumb">
                会话 <span>/</span>
              </span>
              <strong className="truncate">
                {current?.title || "新数据任务"}
              </strong>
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
                {busy
                  ? "处理中"
                  : mismatch
                    ? "只读"
                    : ready
                      ? "就绪"
                      : "待配置"}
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
                      open={(citation) =>
                        setSelection({
                          thread: current!.id,
                          message: m.id,
                          citation,
                        })
                      }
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
                        change(
                          "/sources/" + oldSource.id + "/activate",
                          {},
                          true,
                        )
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
                          : change(
                              "/sources/" + e.target.value + "/activate",
                              {},
                              true,
                            )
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
        )}
      </main>
      {selection && (
        <Drawer selection={selection} close={() => setSelection(undefined)} />
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
