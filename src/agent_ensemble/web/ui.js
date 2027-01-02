// 建节点、请求、中文名。所有来自人、模型和产物的文字只经 textContent 进页面。

export const STATES = {
  proposed: "提议", ready: "就绪", running: "执行中", accepting: "待验收",
  waiting: "等待决定", done: "完成", failed: "失败", cancelled: "已取消",
};
export const REASONS = {
  budget_exhausted: "预算用完", provider_unavailable: "模型服务不可用", acceptance_failed: "验收没通过",
  timeout: "超时", crashed: "执行崩溃", model_refused: "模型拒绝", dependency_failed: "依赖的任务失败",
};
export const ACTORS = { human: "你", scheduler: "调度器", run: "执行者", verifier: "验收程序", model: "模型" };
export const OUTCOMES = { submitted: "已交付", failed: "失败", cancelled: "已取消", released: "已释放" };
export const PROFILES = { coding: "编程", web: "网页", research: "调研", front: "前台" };
export const TIERS = { strong: "强", standard: "标准", light: "轻" };

// 内核给人看的文字里夹着的内部英文名
export const localize = (text) => String(text)
  .replace(/（ens [^）]*）/g, "")
  .replace(/\b(proposed|ready|running|accepting|waiting|done|failed|cancelled)\b(?=[ ，。的]|$)/g, (w) => STATES[w])
  .replace(new RegExp(`\\b(${Object.keys(REASONS).join("|")})\\b`, "g"), (w) => REASONS[w]);

export function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child !== undefined && child !== null && child !== false) node.append(child);
  }
  return node;
}

export const money = (micros) => `$${(micros / 1e6).toFixed(2)}`;
export const size = (n) => n < 1024 ? `${n} B` : n < 1 << 20 ? `${(n / 1024).toFixed(1)} KiB`
  : `${(n / (1 << 20)).toFixed(1)} MiB`;
export const time = (at) => new Date(at).toLocaleString("zh-CN", { hour12: false });

export function dollars(text) {
  if (!/^\d+(\.\d{1,6})?$/.test(text.trim()) || !(Number(text) > 0)) {
    throw new Error("预算必须是大于 0 的数字，最多 6 位小数");
  }
  return Math.round(Number(text) * 1e6);
}

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function api(method, path, body, signal) {
  let r;
  try {
    r = await fetch(path, {
      method, signal, headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw new ApiError(0, "连不上内核，请稍后重试。操作是否生效以页面记录为准");
  }
  if (r.status === 401) {
    location.replace("/");  // 会话没了（内核重启过），回到登录提示
    throw new ApiError(401, "请在终端运行 ens web 重新登录");
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(r.status, localize(data.error || `内核返回错误 ${r.status}`));
  return data;
}

function showError(near, message) {
  const box = near.closest(".card, form, section, .page") || near.parentElement;
  let p = box.querySelector(":scope > .error");
  if (!p) box.append(p = el("p", { class: "error", role: "alert" }));
  p.textContent = message;
}

/** 按下立即禁用；出错把内核的说明显示在按钮附近。busy 是进行中的提示。 */
export function button(label, action, { kind = "", busy = "", type = "button" } = {}) {
  const node = el("button", { type, class: kind }, label);
  node.addEventListener("click", async (event) => {
    event.preventDefault();
    const box = node.closest(".card, form, section, .page") || node.parentElement;
    box.querySelector(":scope > .error")?.remove();
    node.disabled = true;
    const hint = busy && el("p", { class: "busy", role: "status" }, busy);
    if (hint) box.append(hint);
    try {
      await action(node);
    } catch (e) {
      showError(node, e.message);
    } finally {
      hint?.remove?.();
      node.disabled = node.dataset.locked === "1";
    }
  });
  return node;
}

/** 二次确认。 */
export function confirmBox(question, yes, kind = "danger") {
  return new Promise((resolve) => {
    const done = (ok) => { dialog.close(); dialog.remove(); resolve(ok); };
    const dialog = el("dialog", { oncancel: () => done(false) },
      el("p", {}, question),
      el("div", { class: "actions" },
        el("button", { type: "button", class: kind, onclick: () => done(true) }, yes),
        el("button", { type: "button", onclick: () => done(false), autofocus: true }, "再想想")));
    document.body.append(dialog);
    dialog.showModal();
  });
}

/** 按 key 增删改 container 里的节点；sig 没变的原样保留，输入中的内容和展开状态不丢。 */
export function reconcile(container, items) {
  const old = new Map([...container.children].map((n) => [n.dataset.key, n]));
  let previous = null;
  for (const { key, sig, build, stale } of items) {
    let node = old.get(key);
    const mark = JSON.stringify(sig);
    if (node && node.dataset.sig !== mark) {
      // 能批准的旧卡片不悄悄换成新版本
      if (!stale?.(node)) {
        const next = build();
        node.replaceWith(next);
        node = next;
        node.dataset.sig = mark;
      }
    } else if (!node) {
      node = build();
      node.dataset.sig = mark;
    }
    node.dataset.key = key;
    old.delete(key);
    const after = previous ? previous.nextSibling : container.firstChild;
    if (node !== after) container.insertBefore(node, after);
    previous = node;
  }
  for (const node of old.values()) if (node.parentNode === container) node.remove();  // 搬到别处的留着
}

/** 定时执行 fn；返回的函数让它立刻再跑一次。 */
export function poll(fn, ms, signal) {
  let wake = () => {};
  let again = false;
  (async () => {
    while (!signal.aborted) {
      again = false;
      try {
        await fn();
        document.getElementById("offline").hidden = true;
      } catch (e) {
        if (signal.aborted) break;
        document.getElementById("offline").hidden = !(e.status === 0 || e.status >= 500);
        if (e.status === 404) document.getElementById("app").replaceChildren(
          el("main", { class: "page" }, el("p", { class: "error" }, e.message), el("a", { href: "#/" }, "回到列表")));
      }
      if (!again) await new Promise((resolve) => { wake = resolve; setTimeout(resolve, ms); });
    }
  })();
  return () => { again = true; wake(); };
}

/** 依赖任务 id（直接或间接）、还没完成也没取消的任务编号：它停住它们也停住，取消它们一起取消。 */
export function dependents(tasks, id) {
  const by = new Map(tasks.map((t) => [t.id, t]));
  const found = new Set();
  const walk = (n) => {
    for (const next of by.get(n)?.needed_by || []) {
      if (!found.has(next)) walk((found.add(next), next));
    }
  };
  walk(id);
  return [...found].filter((n) => !["done", "cancelled"].includes(by.get(n)?.state)).sort((a, b) => a - b);
}

// ---- 前台回复的最小排版：标题、段落、列表、粗体、行内代码、代码块 ----

function inline(text) {
  const out = [];
  const plain = text.replace(/!?\[([^\]\n]*)\]\((?:[^()\n]|\([^()\n]*\))*\)/g, "$1");  // 链接只显示文字
  for (const part of plain.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/)) {
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) out.push(el("code", {}, part.slice(1, -1)));
    else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      out.push(el("strong", {}, part.slice(2, -2)));
    } else if (part) out.push(part);
  }
  return out;
}

export function markdown(text) {
  const root = el("div", { class: "md" });
  let code = null, list = null, para = null;
  for (const line of text.split("\n")) {
    if (line.trimStart().startsWith("```")) {
      if (code) code = null;
      else root.append(el("pre", {}, code = el("code", {})));
      list = para = null;
      continue;
    }
    if (code) { code.append(line + "\n"); continue; }
    const item = line.match(/^\s*(?:([-*+])|\d+[.)])\s+(.*)$/);
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    if (item) {
      const tag = item[1] ? "UL" : "OL";
      if (list?.tagName !== tag) root.append(list = el(tag.toLowerCase(), {}));
      list.append(el("li", {}, inline(item[2])));
      para = null;
    } else if (heading) {
      root.append(el("p", {}, el("strong", {}, inline(heading[1]))));
      list = para = null;
    } else if (!line.trim()) {
      list = para = null;
    } else {
      if (para) para.append(el("br"));
      else root.append(para = el("p", {}));
      para.append(...inline(line));
      list = null;
    }
  }
  return root;
}
