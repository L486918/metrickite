import { useEffect, useRef, useState } from "react";
import {
  api,
  ask,
  remove,
  type Answer,
  type Progress,
  type Selection,
  type Studio,
  type Thread,
} from "./api/client";
import { Icon } from "./common/Icon";
import { Sidebar } from "./common/Sidebar";
import { Catalog } from "./features/catalog/SemanticCatalog";
import { ChatView } from "./features/chat/ChatView";
import { Drawer } from "./features/lineage/EvidenceDrawer";
import { SourcePanel } from "./features/sources/SourceManager";

export function App() {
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
  const mismatch = Boolean(current && current.workspace_id !== ws?.id);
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
          <ChatView
            panelToggle={panelToggle}
            ws={ws}
            sources={sources}
            active={active}
            sourceName={sourceName}
            current={current}
            messages={messages}
            sending={sending}
            progress={progress}
            busy={busy}
            ready={ready}
            mismatch={mismatch}
            oldSource={oldSource}
            consoleOpen={consoleOpen}
            setConsoleOpen={setConsoleOpen}
            error={error}
            prompt={prompt}
            setPrompt={setPrompt}
            mode={mode}
            setMode={setMode}
            bottom={bottom}
            navigate={navigate}
            refresh={refresh}
            change={change}
            submit={submit}
            onSelectCitation={(messageId, citation) =>
              setSelection({
                thread: current!.id,
                message: messageId,
                citation,
              })
            }
          />
        )}
      </main>
      {selection && (
        <Drawer selection={selection} close={() => setSelection(undefined)} />
      )}
    </div>
  );
}
