import { useState, type ReactNode } from "react";
import type { Studio, Thread } from "../types/studio";
import { Icon } from "./Icon";

export function Sidebar({
  studio,
  menu,
  panelToggle,
  busy,
  page,
  threads,
  current,
  navigate,
  choose,
  removeThread,
  reload,
}: {
  studio?: Studio;
  menu: boolean;
  panelToggle: ReactNode;
  busy: boolean;
  page: string;
  threads: Thread[];
  current?: Thread;
  navigate: (page: string) => void;
  choose: (thread?: Thread) => void;
  removeThread: (thread: Thread) => void;
  reload: () => void;
}) {
  const [search, setSearch] = useState("");
  const [searching, setSearching] = useState(false);
  const ws = studio?.workspace;
  const showSources = page === "#sources";
  const showModel = page === "#model";
  const filter = search.trim().toLowerCase();
  function closeSearch() {
    setSearch("");
    setSearching(false);
  }
  function select(thread?: Thread) {
    closeSearch();
    choose(thread);
  }
  const visibleThreads = threads.filter((t) =>
    t.title.toLowerCase().includes(filter),
  );
  return (
    <aside className={"sidebar" + (menu ? " show" : "")}>
      <div className="brand row">
        <span className="brand-mark">MK</span>
        <div>
          <strong>MetricKite</strong>
          <p>{threads.length} 个会话</p>
        </div>
        {panelToggle}
      </div>
      <h4>工作区资源</h4>
      <button
        className="resource"
        disabled={busy}
        aria-pressed={showSources}
        onClick={() => navigate("#sources")}
      >
        <span>
          <Icon name="db" size={15} />
        </span>
        数据源<small>{studio?.sources.length || 0}</small>
        <Icon name="next" size={13} />
      </button>
      <button
        className="resource"
        disabled={busy}
        aria-pressed={showModel}
        onClick={() => navigate("#model")}
      >
        <span>
          <Icon name="model" size={15} />
        </span>
        语义模型
        <small>{ws?.model_name ? ws.metric_count + " 个指标" : "未加载"}</small>
        <Icon name="next" size={13} />
      </button>
      <hr />
      <button className="side-action" disabled={busy} onClick={() => select()}>
        <Icon name="new" />
        新建数据任务
      </button>
      {searching ? (
        <div className="search row">
          <Icon name="search" />
          <input
            autoFocus
            aria-label="搜索会话"
            placeholder="搜索会话"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") closeSearch();
            }}
          />
          <button aria-label="取消搜索" onClick={closeSearch}>
            <Icon name="close" />
          </button>
        </div>
      ) : (
        <button className="side-action" onClick={() => setSearching(true)}>
          <Icon name="search" />
          搜索会话
        </button>
      )}
      <h4>会话</h4>
      <div className="threads">
        {!visibleThreads.length && (
          <p className="caption px-3">
            {filter ? "没有匹配的会话" : "暂无会话"}
          </p>
        )}
        {visibleThreads.map((t) => (
          <div key={t.id} className="row">
            <button
              title={t.title}
              disabled={busy}
              className="thread flex-1 min-w-0"
              aria-pressed={current?.id === t.id && !showSources && !showModel}
              onClick={() => select(t)}
            >
              <Icon name="chat" size={15} />
              <span className="truncate">{t.title}</span>
            </button>
            <button
              className="icon-button"
              title="删除会话"
              aria-label={"删除会话 " + t.title}
              disabled={busy}
              onClick={() => removeThread(t)}
            >
              <Icon name="trash" size={14} />
            </button>
          </div>
        ))}
      </div>
      <div className="local row">
        <span>
          <Icon name="monitor" />
        </span>
        本地工作区
        <button
          className="icon-button ml-auto"
          title="重新加载工作区"
          aria-label="重新加载工作区"
          disabled={busy}
          onClick={() => reload()}
        >
          <Icon name="reload" size={15} />
        </button>
      </div>
    </aside>
  );
}
