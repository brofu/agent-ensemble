// 路由，以及列表和 project 主页。
import {
  PROFILES, api, button, confirmBox, dependents, dollars, el, localize, markdown, money, poll, reconcile, time,
} from "./ui.js";
import { dashboardPage } from "./dashboard.js";
import { badge, decision, draftQuestions, links, taskPage, waitingText } from "./task.js";
import { planEntry, typed } from "./plan.js";

const app = document.getElementById("app");
const goalLine = (goal) => goal.trim().split("\n")[0].slice(0, 80);

function field(label, props) {
  const input = el("input", { type: "text", autocomplete: "off", ...props });
  return [input, el("label", {}, label, input)];
}

function projectState(task) {
  if (task.state === "done") return el("span", { class: "badge done" }, "已结束");
  if (task.state === "cancelled" || task.state === "failed") return badge(task);
  return el("span", { class: "badge running" }, "进行中");
}

const taskRow = (t) => el("li", {},
  el("a", { href: `#/t/${t.id}` }, `任务 ${t.id} · ${goalLine(t.goal ?? t.contract.goal)}`),
  el("span", { class: "meta" }, badge(t), ` ${PROFILES[t.profile]} · ${money(t.spent_micros)} / ${money(t.budget_micros)}`,
    t.waiting_for ? ` · ${waitingText(t)}` : ""),
  links(t) && el("span", { class: "meta" }, links(t)));

// ---- 列表 ----

function listPage(signal) {
  const [name, nameLabel] = field("名称", { required: true });
  const [budget, budgetLabel] = field("总预算（美元）", { inputmode: "decimal", value: "5" });
  const projects = el("ul", { class: "list" });
  const others = el("ul", { class: "list" });
  const otherSection = el("section", { hidden: true }, el("h2", {}, "其他任务"), others);
  app.replaceChildren(el("main", { class: "page" },
    el("div", { class: "top" }, el("h1", {}, "project"),
      el("nav", {}, el("a", { href: "#/dashboard" }, "仪表盘总览"),
        button("退出登录", async () => { await api("POST", "/logout", {}); location.replace("/"); }))),
    el("form", { class: "card new" }, el("h2", {}, "新建 project"), nameLabel, budgetLabel,
      button("新建", async () => {
        if (!name.value.trim()) throw new Error("请填写名称");
        const made = await api("POST", "/v1/projects", { name: name.value, budget_micros: dollars(budget.value) });
        location.hash = `#/p/${made.root.id}`;
      }, { kind: "primary", type: "submit" })),
    el("section", {}, projects), otherSection));
  poll(async () => {
    const [chats, tasks] = await Promise.all([
      api("GET", "/v1/projects", undefined, signal), api("GET", "/v1/tasks", undefined, signal)]);
    reconcile(projects, chats.slice().reverse().map((t) => ({
      key: String(t.id), sig: [t.state, t.spent_micros, t.budget_micros],
      build: () => el("li", {}, el("a", { href: `#/p/${t.id}` }, goalLine(t.contract.goal)),
        el("span", { class: "meta" }, projectState(t), ` 总预算 ${money(t.budget_micros)} · ${time(t.created_at)}`)),
    })));
    const plain = tasks.filter((t) => t.parent_id === null && t.profile !== "front").reverse();
    otherSection.hidden = !plain.length;
    reconcile(others, plain.map((t) => ({
      key: String(t.id), sig: [t.state, t.spent_micros, t.waiting_for], build: () => taskRow(t),
    })));
  }, 5000, signal);
}

// ---- 对话 ----

function chat(id, signal, onMessage) {
  const log = el("div", { class: "log", role: "log", "aria-label": "对话", tabindex: "0" });
  const status = el("p", { class: "status muted", role: "status" });
  const text = el("textarea", { rows: "2", "aria-label": "消息", placeholder: "输入消息，Enter 发送，Shift+Enter 换行" });
  const seen = new Map();  // 编号 -> 节点
  const messages = [];
  const said = new Map();  // 编号 -> 原文，代答时引用

  const near = () => log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  const taskLink = (m) => el("a", { href: `#/t/${m.task_id}` }, "查看任务");
  const bubble = (m) => {
    if (m.kind === "question") {
      return el("div", { class: "msg question" }, el("strong", {}, `任务 ${m.task_id} 的提问`),
        el("div", { class: "pre" }, m.text), taskLink(m));
    }
    if (m.kind === "answer") {
      const basis = said.get(m.data.basis);
      return el("div", { class: "msg answer" },
        el("strong", {}, m.sender === "front" ? `前台代答（任务 ${m.task_id}）` : `你答复了任务 ${m.task_id}`),
        el("div", { class: "pre" }, m.text),
        basis === undefined ? null : el("div", { class: "pre muted" }, `依据你说的：“${basis}”`), taskLink(m));
    }
    if (m.sender === "system") {
      return el("div", { class: "msg system" }, el("span", {}, localize(m.text)),
        m.data.error ? el("span", {}, `：${localize(m.data.error)}`) : "",
        m.data.task_id ? el("a", { href: `#/t/${m.data.task_id}` }, "查看任务") : "");
    }
    return el("div", { class: `msg ${m.sender}` },
      el("span", { class: "sr" }, m.sender === "human" ? "你：" : "前台："),
      m.sender === "front" ? markdown(m.text) : el("div", { class: "pre" }, m.text));
  };
  // 已确认的消息按编号排，还在发送的排在最后
  const place = (node, number) => {
    node.dataset.id = String(number);
    const after = [...log.children].find((n) => !n.dataset.id || Number(n.dataset.id) > number);
    log.insertBefore(node, after || null);
  };
  const add = (m) => {
    said.set(m.id, m.text);
    if (seen.has(m.id)) return;
    const stick = near();
    const node = bubble(m);
    seen.set(m.id, node);
    messages.push(m);
    place(node, m.id);
    if (stick) log.scrollTop = log.scrollHeight;
  };

  let sending = false;
  const send = button("发送", async () => {
    const value = text.value;
    if (!value.trim() || sending) return;
    sending = true;
    const pending = bubble({ sender: "human", kind: "chat", text: value });
    pending.classList.add("pending");
    log.append(pending);
    log.scrollTop = log.scrollHeight;
    text.value = "";
    try {
      const { id: number } = await api("POST", `/v1/projects/${id}/messages`, { text: value });
      pending.classList.remove("pending");
      said.set(number, value);
      if (seen.has(number)) pending.remove();  // 长轮询先到了
      else { seen.set(number, pending); place(pending, number); }
      onMessage();
    } catch (e) {
      pending.remove();
      text.value = value;
      throw e;
    } finally {
      sending = false;
    }
  }, { kind: "primary" });
  text.addEventListener("keydown", (e) => {
    // 输入法组词时的回车不发送
    if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    send.click();
  });

  (async () => {
    let after = 0, delay = 500;
    while (!signal.aborted) {
      try {
        const found = await api("GET", `/v1/projects/${id}/messages?after=${after}&wait=${after ? 25 : 0}`,
          undefined, signal);
        for (const m of found.messages) {
          add(m);
          after = Math.max(after, m.id);
        }
        delay = 500;
        document.getElementById("offline").hidden = true;
        if (found.messages.length) onMessage();
        else if (!after) await new Promise((r) => setTimeout(r, 1000));  // 还没有消息时不长轮询
      } catch (e) {
        if (signal.aborted || e.status === 404 || e.status === 401) return;
        document.getElementById("offline").hidden = false;
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 2, 10000);
      }
    }
  })();

  const node = el("section", { class: "chat" }, log, status,
    el("form", { class: "composer" }, text, send));
  return { node, status, messages, input: text, send };
}

// ---- project 主页 ----

function budgetSection(id, refresh) {
  const numbers = el("div");
  const [amount, label] = field("新的总预算（美元）", { inputmode: "decimal" });
  const raise = el("details", {}, el("summary", {}, "提高总预算"), el("form", {}, label,
    button("确认提高", async () => {
      await api("POST", `/v1/projects/${id}/budget`, { budget_micros: dollars(amount.value) });
      amount.value = "";
      raise.open = false;
      refresh();
    }, { type: "submit" })));
  const node = el("section", { class: "card" }, el("h3", {}, "预算"), numbers, raise);
  let last = "";
  const update = (p) => {
    const total = p.root.budget_micros;
    const left = total - p.committed_micros - p.front_spent_micros;
    const sig = JSON.stringify([total, p.committed_micros, p.front_spent_micros, p.total_spent_micros]);
    raise.hidden = ["done", "cancelled"].includes(p.root.state);
    if (p.root.reason === "budget_exhausted" && p.root.state === "failed") {
      node.classList.add("decide");
      raise.open = true;
    } else {
      node.classList.remove("decide");
    }
    if (sig === last) return;
    last = sig;
    const part = (cls, value) => {
      const span = el("span", { class: cls });
      span.style.width = `${Math.max(0, Math.min(100, value / total * 100))}%`;
      return span;
    };
    const row = (cls, name, value) => [el("dt", {}, el("i", { class: cls }), name), el("dd", {}, money(value))];
    numbers.replaceChildren(
      el("div", { class: "bar", role: "img", "aria-label": `总预算 ${money(total)}，剩余 ${money(left)}` },
        part("tasks", p.committed_micros), part("front", p.front_spent_micros)),
      el("dl", { class: "numbers" },
        row("", "总预算", total), row("tasks", "子任务占用", p.committed_micros),
        row("front", "前台已花", p.front_spent_micros), row("left", "剩余", Math.max(0, left))));
  };
  return { node, update };
}

function projectPage(id, signal) {
  const title = el("h1", {}, "……");
  const head = el("span", { class: "meta" });
  const cards = el("div", { class: "cards" });
  const tasks = el("ul", { class: "list" });
  const actions = el("div", { class: "actions" });
  const drafted = new Map();
  let refresh = () => {};
  const talk = chat(id, signal, () => refresh());
  const budget = budgetSection(id, () => refresh());
  const count = el("span", { class: "count" });
  const panel = el("aside", { class: "panel", "aria-label": "内核记录" },
    el("h2", {}, "等你决定"), cards, budget.node,
    el("section", { class: "card" }, el("h3", {}, "任务"), tasks, el("a", { href: `#/p/${id}/dashboard` }, "打开仪表盘")),
    el("section", {}, actions), el("p", { class: "muted" }, "这一栏来自系统记录，不是 AI 的转述。"));
  const layout = el("div", { class: "project show-chat" });
  const tab = (name, ...label) => el("button", { type: "button", "data-tab": name, onclick: () => {
    layout.className = `project show-${name}`;
    for (const b of tabs.children) b.setAttribute("aria-pressed", String(b.dataset.tab === name));
  }, "aria-pressed": String(name === "chat") }, ...label);
  const tabs = el("div", { class: "tabs" }, tab("chat", "对话"), tab("panel", "记录", count));
  layout.append(
    el("header", {}, el("a", { href: "#/", "aria-label": "回到列表" }, "←"), title,
      el("a", { href: `#/p/${id}/dashboard` }, "仪表盘"), head), tabs, talk.node, panel);
  app.replaceChildren(layout);

  refresh = poll(async () => {
    const p = await api("GET", `/v1/projects/${id}`, undefined, signal);
    // 要人决定的子任务读完整记录
    const full = await Promise.all(p.tasks
      .filter((t) => ["proposed", "accepting", "waiting"].includes(t.state)
        || t.state === "failed" && (t.reason === "budget_exhausted" || dependents(p.tasks, t.id).length))
      .map((t) => api("GET", `/v1/tasks/${t.id}`, undefined, signal)));
    if (signal.aborted) return;
    const root = p.root;
    title.textContent = goalLine(root.contract.goal);
    head.replaceChildren(projectState(root),
      ` 已用 ${money(p.total_spent_micros)} / 总预算 ${money(root.budget_micros)}`);

    const ended = ["done", "cancelled"].includes(root.state);
    const ask = (task) => draftQuestions(talk.messages, task);
    const plan = full.filter((t) => t.state === "proposed");
    const planned = plan.length > 1;  // 两个以上一起批准
    const pending = full.filter((t) => !planned || t.state !== "proposed")
      .map((t) => decision(t, ask, () => refresh(), drafted, { stalled: dependents(p.tasks, t.id) }))
      .filter(Boolean);
    if (planned) {
      pending.unshift(planEntry(cards, { plan, all: p.tasks, drafted, questions: ask, refresh: () => refresh(),
        project: id, left: root.budget_micros - p.committed_micros - p.front_spent_micros }));
    } else {  // 计划只剩一个任务时，展开里正在填的卡片搬出来接着用
      for (const node of cards.querySelectorAll('.plan [data-key^="decide-"]')) if (typed(node)) cards.append(node);
    }
    if (root.state === "failed" && root.reason === "budget_exhausted") {
      pending.unshift({ key: "root-budget", sig: [root.budget_micros], build: () => el("article",
        { class: "card decide" }, el("h3", {}, "总预算用完了"),
        el("p", {}, "提高下面的总预算后，前台才能继续。")) });
    }
    reconcile(cards, pending.length ? pending
      : [{ key: "none", sig: [], build: () => el("p", { class: "muted" }, "现在没有要你决定的事。") }]);
    count.textContent = pending.length ? String(pending.length) : "";
    budget.update(p);
    reconcile(tasks, p.tasks.length ? p.tasks.map((t) => ({
      key: String(t.id), sig: [t.state, t.spent_micros, t.budget_micros, t.waiting_for, t.goal, t.needs, t.needed_by],
      build: () => taskRow(t),
    })) : [{ key: "none", sig: [], build: () => el("li", { class: "muted" }, "还没有任务") }]);

    reconcile(actions, ended ? [] : [
      { key: "close", sig: [], build: () => button("结束 project", async () => {
        if (!await confirmBox("结束这个 project？结束后不能再对话，剩余预算退回。", "结束")) return;
        await api("POST", `/v1/projects/${id}/close`, {});
        refresh();
      }) },
      { key: "cancel", sig: [], build: () => button("取消 project", async () => {
        if (!await confirmBox("取消这个 project？没结束的任务会一起取消，不能恢复。", "取消 project")) return;
        await api("POST", `/v1/tasks/${id}/cancel`, {});
        refresh();
      }, { kind: "danger" }) },
    ]);

    const busy = root.state === "running" ? "前台正在处理……"
      : root.state === "ready" && root.waiting_for !== "等你发消息" ? `前台：${localize(root.waiting_for)}`
        : root.state === "failed" ? `前台停下了：${localize(root.reason || "")}。${
          root.reason === "budget_exhausted" ? "请在记录栏提高总预算。" : "再发一条消息可以重试。"}`
          : ended ? `project 已${root.state === "done" ? "结束" : "取消"}` : "";
    talk.status.textContent = busy;
    talk.input.disabled = ended;
    talk.send.disabled = ended;
    talk.send.dataset.locked = ended ? "1" : "";
  }, 2000, signal);
}

// ---- 路由 ----

let controller;

function route() {
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  document.getElementById("offline").hidden = true;
  const [, kind, id, sub] = location.hash.split("/");
  const number = /^\d{1,15}$/.test(id || "") ? Number(id) : 0;
  if (kind === "p" && number && (sub === "dashboard" || sub === "board")) dashboardPage(app, number, sub, signal);
  else if (kind === "p" && number) projectPage(number, signal);
  else if (kind === "t" && number) taskPage(app, number, signal);
  else if (kind === "dashboard" || kind === "board") dashboardPage(app, 0, kind, signal);
  else listPage(signal);
  window.scrollTo(0, 0);
}

window.addEventListener("hashchange", route);
route();
