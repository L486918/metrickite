import { useEffect, useRef, useState } from "react";
import { api, type Binding, type Source, type Studio } from "../../api/client";
import { Icon } from "../../common/Icon";

type Check = {
  model_name: string;
  metric_count: number;
  dataset_count: number;
  strict: boolean;
};

function Files({
  kind,
  select,
  close,
}: {
  kind: "db" | "model";
  select: (value: string) => void;
  close: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [files, setFiles] = useState<string[]>();
  const [search, setSearch] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    ref.current?.showModal();
    api<string[]>("/sources/files?kind=" + kind)
      .then(setFiles)
      .catch((e) => setError(e.message));
  }, [kind]);
  const matches = files?.filter((f) =>
    f.toLowerCase().includes(search.toLowerCase()),
  );
  return (
    <dialog
      ref={ref}
      className="picker"
      aria-label="选择本地文件"
      onCancel={close}
    >
      <div className="row">
        <strong>选择{kind === "db" ? " DuckDB 数据库" : "语义模型"}</strong>
        <button
          type="button"
          className="icon-button ml-auto"
          onClick={close}
          aria-label="关闭"
        >
          <Icon name="close" />
        </button>
      </div>
      <p className="caption">
        列出启动目录下的前 250 个匹配文件。其他位置可直接填写路径。
      </p>
      <input
        autoFocus
        placeholder="搜索文件路径"
        aria-label="搜索文件路径"
        value={search}
        onChange={(e) => setSearch(e.target.value)}
      />
      <div className="file-options">
        {error ||
          (!matches
            ? "正在查找文件…"
            : !matches.length
              ? "没有匹配的文件"
              : matches.map((f) => (
                  <button type="button" key={f} onClick={() => select(f)}>
                    <Icon name={kind === "db" ? "db" : "model"} />
                    {f}
                  </button>
                )))}
      </div>
    </dialog>
  );
}

export function SourcePanel({
  studio,
  change,
  back,
  openModel,
  busy,
  error,
  clearError,
}: {
  studio: Studio;
  change: (path: string, body: object, chat: boolean) => Promise<void>;
  back: () => void;
  openModel: () => void;
  busy: boolean;
  error: string;
  clearError: () => void;
}) {
  const [draft, setDraft] = useState<Binding>();
  const [picker, setPicker] = useState<"db" | "model">();
  const [checking, setChecking] = useState(false);
  const [check, setCheck] = useState<Check>();
  const [failure, setFailure] = useState("");
  const [removing, setRemoving] = useState<string>();
  const locked = busy || checking;
  function edit(s?: Source) {
    clearError();
    setFailure("");
    setCheck(undefined);
    setRemoving(undefined);
    setDraft({
      id: s?.id,
      name: s?.name || "",
      db_path: s?.db_path || "",
      model_path: s?.model_path || "",
    });
  }
  function cancel() {
    clearError();
    setFailure("");
    setDraft(undefined);
    setPicker(undefined);
  }
  function update(changes: Partial<Binding>) {
    clearError();
    setCheck(undefined);
    setFailure("");
    setDraft((current) => current && { ...current, ...changes });
  }
  async function test() {
    clearError();
    setFailure("");
    setChecking(true);
    setCheck(undefined);
    try {
      setCheck(await api<Check>("/sources/test", draft));
    } catch (e) {
      setFailure((e as Error).message);
    } finally {
      setChecking(false);
    }
  }
  const complete = !!(
    draft?.name.trim() &&
    draft.db_path.trim() &&
    draft.model_path.trim()
  );
  const ws = studio.workspace;
  return (
    <>
      <header className="config-top">
        <button
          className="icon-button"
          aria-label="返回"
          disabled={locked}
          onClick={draft ? cancel : back}
        >
          <Icon name="back" size={19} />
        </button>
        <span className="tile">
          <Icon name="db" size={19} />
        </span>
        <div>
          <h2>{draft ? (draft.id ? "编辑数据源" : "添加数据源") : "数据源"}</h2>
          <div className="caption">{draft ? "本地 DuckDB" : "工作区配置"}</div>
        </div>
      </header>
      <div className="config-body" key={draft ? "form" : "list"}>
        {!draft ? (
          <>
            <p className="description">管理本地数据库与对应的语义模型。</p>
            <section className="config-card">
              <div className="row card-heading">
                <div>
                  <h3>已配置的数据源</h3>
                  <p className="caption">
                    每个数据源绑定一份语义模型，切换时一起生效。
                  </p>
                </div>
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() => edit()}
                >
                  <Icon name="add" />
                  添加数据源
                </button>
              </div>
              {error && (
                <div className="warning" role="alert">
                  {error}
                </div>
              )}
              {!studio.sources.length && (
                <div className="empty">
                  <Icon name="db" size={26} />
                  <strong>还没有配置数据源</strong>
                  <span>
                    添加本地 .duckdb 文件和 YAML 语义模型后，即可开始分析。
                  </span>
                </div>
              )}
              {studio.sources.map((s) => {
                const current = studio.active_id === s.id;
                return (
                  <article className="source-item" key={s.id}>
                    <div className="row">
                      <span className="tile">
                        <Icon name="db" size={19} />
                      </span>
                      <div className="min-w-0">
                        <div className="row">
                          <strong className="truncate" title={s.name}>
                            {s.name}
                          </strong>
                          {current && (
                            <span className="tag">
                              <i className={ws.ready ? "online" : ""} />
                              {ws.ready ? "使用中" : "待检查"}
                            </span>
                          )}
                        </div>
                        <p className="caption">DuckDB · 本地文件</p>
                      </div>
                    </div>
                    <dl>
                      <dt>数据库</dt>
                      <dd>{s.db_path}</dd>
                      <dt>语义模型</dt>
                      <dd>
                        <strong>{s.model_name}</strong> · {s.metric_count}{" "}
                        个指标<div>{s.model_path}</div>
                      </dd>
                    </dl>
                    {current && !ws.ready && (
                      <div className="warning">
                        {ws.error?.message || "文件不可用，请检查路径。"}
                      </div>
                    )}
                    <div className="actions">
                      {removing === s.id ? (
                        <>
                          <span className="caption">
                            仅移除配置，保留本地文件和历史会话。
                          </span>
                          <button
                            disabled={busy}
                            onClick={() => setRemoving(undefined)}
                          >
                            取消
                          </button>
                          <button
                            className="danger"
                            disabled={busy}
                            onClick={() =>
                              change("/sources/" + s.id + "/remove", {}, false)
                            }
                          >
                            确认移除
                          </button>
                        </>
                      ) : (
                        <>
                          <button
                            className="remove"
                            disabled={busy}
                            onClick={() => setRemoving(s.id)}
                          >
                            <Icon name="trash" size={14} />
                            移除
                          </button>
                          <button disabled={busy} onClick={() => edit(s)}>
                            编辑
                          </button>
                          {current && ws.ready ? (
                            <>
                              <button disabled={busy} onClick={openModel}>
                                查看语义模型
                              </button>
                              <button
                                className="primary"
                                disabled={busy}
                                onClick={back}
                              >
                                进入工作台
                              </button>
                            </>
                          ) : (
                            <button
                              className="primary"
                              disabled={busy}
                              onClick={() =>
                                change(
                                  "/sources/" + s.id + "/activate",
                                  {},
                                  true,
                                )
                              }
                            >
                              {current ? "重新连接" : "使用此数据源"}
                            </button>
                          )}
                        </>
                      )}
                    </div>
                  </article>
                );
              })}
            </section>
          </>
        ) : (
          <form
            className="config-card source-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (complete && !locked) void change("/sources", draft, true);
            }}
          >
            <h3>连接配置</h3>
            <p className="caption">
              Studio 只读访问本地文件。可填写绝对路径、以 ~/
              开头的路径或相对启动目录的路径。
            </p>
            <fieldset disabled={locked}>
              <label htmlFor="sourceName">数据源名称</label>
              <input
                id="sourceName"
                placeholder="例如，电商数仓"
                required
                maxLength={80}
                value={draft.name}
                onChange={(e) => update({ name: e.target.value })}
              />
              {(["db", "model"] as const).map((kind) => {
                const db = kind === "db";
                return (
                  <div key={kind}>
                    <label htmlFor={kind}>
                      {db ? "DuckDB 文件" : "语义模型文件"}{" "}
                      <span>{db ? ".duckdb" : ".yaml / .yml"}</span>
                    </label>
                    <div className="row">
                      <input
                        id={kind}
                        required
                        maxLength={4096}
                        value={db ? draft.db_path : draft.model_path}
                        placeholder={
                          db ? "warehouse.duckdb" : "models/model.yaml"
                        }
                        onChange={(e) =>
                          update(
                            db
                              ? { db_path: e.target.value }
                              : { model_path: e.target.value },
                          )
                        }
                      />
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => setPicker(kind)}
                        aria-label={
                          db ? "选择 DuckDB 文件" : "选择语义模型文件"
                        }
                      >
                        <Icon name="folder" />
                        浏览
                      </button>
                    </div>
                  </div>
                );
              })}
            </fieldset>
            {picker && (
              <Files
                kind={picker}
                close={() => setPicker(undefined)}
                select={(value) => {
                  update(
                    picker === "db"
                      ? {
                          db_path: value,
                          name:
                            draft.name ||
                            value
                              .split("/")
                              .pop()!
                              .replace(/\.duckdb$/i, "")
                              .slice(0, 80),
                        }
                      : { model_path: value },
                  );
                  setPicker(undefined);
                }}
              />
            )}
            {(error || failure) && (
              <div role="alert" className="warning">
                {error || failure}
              </div>
            )}
            {check && (
              <div className="checked" role="status">
                <Icon name="check" />
                连接成功 · {check.model_name} · {check.dataset_count} 个数据集 ·{" "}
                {check.metric_count} 个指标{check.strict ? "" : " · 兼容模式"}
              </div>
            )}
            <div className="actions">
              <button
                type="button"
                className="mr-auto"
                onClick={test}
                disabled={!complete || locked}
              >
                {checking ? "正在检查…" : "测试连接"}
              </button>
              <button type="button" disabled={locked} onClick={cancel}>
                取消
              </button>
              <button
                className="primary"
                type="submit"
                disabled={!complete || locked}
              >
                {busy ? "保存中…" : "保存并使用"}
              </button>
            </div>
          </form>
        )}
      </div>
    </>
  );
}
