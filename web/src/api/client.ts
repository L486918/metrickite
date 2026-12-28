import type { Progress } from "../types/studio";

export * from "../types/studio";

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
