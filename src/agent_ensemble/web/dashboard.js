// 仪表盘：同一份数据的两种视图，表格（默认）和按状态分列。
import { PROFILES, REASONS, STATES, api, el, localize, money, poll, reconcile, time } from "./ui.js";

const STAGES = ["起草", "待批准", "执行", "验收", "人工判定", "完成"];
const MARKS = { proposed: "✎", ready: "…", running: "▶", accepting: "⌛", waiting: "？", done: "✓", failed: "✗", cancelled: "⊘" };
const NOTES = { mock: "mock：模型是假的，花费是模拟的", subscription: "订阅模式：花费是按 API 价格折算的模拟值", real: "" };
const FIELDS = [["input", "输入"], ["cache_read", "缓存读"], ["cache_write", "缓存写"], ["output", "输出"], ["total", "token 合计"]];

const exact = (n) => n.toLocaleString("zh-CN");
const short = (n) => n < 10000 ? exact(n) : n < 1e6 ? `${(n / 1e3).toFixed(1)}K` : `${(n / 1e6).toFixed(2)}M`;
const count = (n) => el("span", { class: "num", title: exact(n) }, short(n));
const cash = (micros) => el("span", { class: "num", title: `$${(micros / 1e6).toFixed(6)}` }, money(micros));
const span = (s) => s < 60 ? `${Math.floor(s)} 秒` : s < 3600 ? `${Math.floor(s / 60)} 分 ${Math.floor(s % 60)} 秒`
  : `${Math.floor(s / 3600)} 小时 ${Math.floor(s % 3600 / 60)} 分`;
const model = (name) => name.replace(/^claude-/, "");

/** 各型号加起来；没有数据返回 null。 */
function sum(usages) {
  const found = usages.filter(Boolean);
  if (!found.length) return null;
  const out = { requests: 0, input: 0, cache_read: 0, cache_write: 0, output: 0 };
  for (const u of found) for (const key of Object.keys(out)) out[key] += u[key];
  out.total = out.input + out.cache_read + out.cache_write + out.output;
  return out;
}
const used = (task) => task.usage && sum(Object.values(task.usage));
const tokens = (u, key) => u ? count(u[key]) : el("span", { class: "muted none" }, "暂无数据");

const name = (t) => t.profile === "front" ? "前台对话" : t.goal;
const stateMark = (t) => el("span", { class: `badge ${t.state}` },
  el("span", { "aria-hidden": "true" }, `${MARKS[t.state]} `), STATES[t.state],
  t.reason ? `（${REASONS[t.reason] || t.reason}）` : "");

function progress(t) {
  if (t.stage === null) return [el("span", {}, t.state === "done" ? "project 已结束" : "按对话进行")];
  const checks = t.checks && (t.checks.passed === null ? `程序项尚未验收（共 ${t.checks.total} 项）`
    : `程序项通过 ${t.checks.passed}/${t.checks.total}`);
  const stopped = t.state === "failed" || t.state === "cancelled";
  return [
    el("ol", { class: "stages", "aria-hidden": "true" }, STAGES.map((label, i) =>
      el("li", { class: i < t.stage ? "past" : i === t.stage ? (stopped ? `now ${t.state}` : "now") : "", title: label }))),
    el("div", {}, `${stopped ? "停在" : ""}${STAGES[t.stage]}（${t.stage + 1}/${STAGES.length}）`),
    el("div", { class: "muted" }, [t.attempts_used ? `第 ${t.attempts_used}/${t.max_attempts} 次尝试` : "还没执行过",
      t.executed_s ? `已执行 ${span(t.executed_s)}` : ""].filter(Boolean).join(" · ")),
    checks ? el("div", { class: "muted" }, checks) : null,
  ];
}

const SORTS = {
  id: ["编号", (t) => t.id], goal: ["目标", name], profile: ["模板", (t) => t.profile],
  state: ["状态", (t) => Object.keys(STATES).indexOf(t.state)], stage: ["进度", (t) => t.stage ?? -1],
  tokens: ["token 合计", (t) => used(t)?.total ?? null], spent: ["花费", (t) => t.spent_micros],
  started: ["开始时间", (t) => t.started_at], activity: ["最近活动", (t) => t.activity_at],
};

function ordered(tasks, key, down) {
  const value = SORTS[key][1];
  return tasks.slice().sort((a, b) => {
    const x = value(a), y = value(b);
    if (x === y) return a.id - b.id;
    if (x === null || y === null) return x === null ? 1 : -1;  // 没有数据的总在后面
    return (x < y ? -1 : 1) * (down ? -1 : 1);
  });
}

/** 一格：内容变了才重画。 */
function fill(cell, sig, build) {
  const mark = JSON.stringify(sig);
  if (cell.dataset.sig === mark) return;
  cell.dataset.sig = mark;
  cell.replaceChildren(...[build()].flat(Infinity).filter((n) => n !== null && n !== undefined && n !== ""));
}

const COLUMNS = ["任务", "状态", "进度", ...FIELDS.map(([, label]) => label), "花费 / 预算", "时间", "前置"];
const needed = (t) => t.needs.map((n) => n.task_id).join("、");
const COLUMN_SORT = { 任务: "id", 状态: "state", 进度: "stage", "token 合计": "tokens", "花费 / 预算": "spent", 时间: "activity" };

export function dashboardPage(root, id, view, signal) {
  // 排序、筛选、展开记在这里，刷新时不丢
  const state = { key: "id", down: false, filter: "", open: new Set(), data: null };
  const note = el("p", { class: "muted" });
  const summary = el("div", { class: "summary" });
  const filter = el("select", { onchange: () => { state.filter = filter.value; draw(); } },
    el("option", { value: "" }, "全部状态"), Object.entries(STATES).map(([k, v]) => el("option", { value: k }, v)));
  const sorter = el("select", { onchange: () => { state.key = sorter.value; draw(); } },
    Object.entries(SORTS).map(([k, [label]]) => el("option", { value: k }, label)));
  const direction = el("button", { type: "button", onclick: () => { state.down = !state.down; draw(); } });
  const heads = COLUMNS.map((label) => {
    const key = COLUMN_SORT[label];
    return el("th", { scope: "col" }, key ? el("button", { type: "button", onclick: () => {
      state.down = state.key === key && !state.down;
      state.key = key;
      draw();
    } }, label) : label);
  });
  const body = el("tbody");
  const foot = el("tfoot");
  const empty = el("p", { class: "muted", hidden: true }, "没有符合条件的任务");
  const table = el("table", { class: "tasks-table" }, el("thead", {}, el("tr", {}, heads)), body, foot);
  const columns = el("div", { class: "board" });
  const path = id ? `#/p/${id}` : "#";
  const tab = (kind, label) => el("a", { href: `${path}/${kind}`, "aria-current": view === kind ? "page" : false }, label);
  root.replaceChildren(el("main", { class: "page wide dashboard" },
    el("a", { href: id ? path : "#/" }, id ? "← 回到 project" : "← 回到列表"),
    el("h1", {}, id ? "仪表盘" : "仪表盘总览"),
    el("nav", { class: "views" }, tab("dashboard", "表格"), tab("board", "分列")),
    note, summary,
    el("div", { class: "toolbar" }, el("label", {}, "筛选状态", filter),
      view === "dashboard" ? [el("label", {}, "排序", sorter), direction] : null),
    view === "dashboard" ? table : columns, empty));

  function stat(label, value) {
    return el("div", {}, el("span", { class: "muted" }, label), el("strong", {}, value));
  }

  function drawSummary({ tasks, totals }) {
    const work = tasks.filter((t) => t.profile !== "front");
    const all = sum(tasks.map(used));
    const partial = all && tasks.some((t) => !t.usage) ? "（部分任务暂无数据）" : "";
    fill(summary, [work.map((t) => t.state), all, partial, totals], () => [
      stat("正在执行", String(work.filter((t) => t.state === "running").length)),
      stat("任务", el("span", {}, String(work.length), el("small", { class: "muted" },
        Object.entries(STATES).map(([k, v]) => [k, v, work.filter((t) => t.state === k).length])
          .filter(([, , n]) => n).map(([, v, n]) => ` ${v} ${n}`).join(" ·")))),
      stat(`总 token${partial}`, tokens(all, "total")),
      stat("总花费 / 总预算", el("span", {}, cash(totals.spent_micros), " / ", cash(totals.budget_micros))),
      stat("剩余", cash(totals.remaining_micros)),
    ]);
  }

  function rowsFor(t) {
    const tr = el("tr", { "data-id": String(t.id), onclick: (e) => {
      if (!e.target.closest("a, button") && !String(getSelection())) location.hash = `#/t/${t.id}`;
    } }, COLUMNS.map((label) => el("td", { "data-label": label })));
    const more = el("tr", { class: "models", hidden: true }, el("td", { colspan: String(COLUMNS.length) }));
    return [tr, more];
  }

  function drawRow(tr, more, t) {
    const [task, status, prog, ...rest] = tr.children;
    const [cost, when, deps] = rest.slice(FIELDS.length);
    fill(task, [t.goal, t.profile, t.lead_model, t.worker_model, t.project], () => [
      el("a", { href: `#/t/${t.id}` }, `任务 ${t.id} · ${name(t)}`),
      el("div", { class: "muted" }, id ? "" : `${t.project} · `, `${PROFILES[t.profile]} · `,
        [t.lead_model, t.worker_model].filter(Boolean).map(model).join(" / "))]);
    fill(status, [t.state, t.reason, t.waiting_for], () => [stateMark(t),
      t.waiting_for ? el("div", { class: "muted" }, localize(t.waiting_for)) : null]);
    fill(prog, [t.stage, t.state, t.attempts_used, t.executed_s, t.checks], () => progress(t));
    const u = used(t);
    tr.classList.toggle("no-usage", !u);
    FIELDS.forEach(([key], i) => fill(rest[i], [u?.[key] ?? null, key === "total" && state.open.has(t.id)], () => [
      tokens(u, key),
      key === "total" && u ? el("button", {
        type: "button", class: "small", "aria-expanded": String(state.open.has(t.id)),
        onclick: () => {
          if (!state.open.delete(t.id)) state.open.add(t.id);
          draw();
          tr.querySelector("button[aria-expanded]").focus();
        },
      }, "各型号") : null]));
    const limit = t.profile === "front" ? "总预算" : "预算";
    fill(cost, [t.spent_micros, t.budget_micros], () => [
      el("div", {}, cash(t.spent_micros), " / ", cash(t.budget_micros)),
      el("div", { class: "muted" }, `${limit}的 ${Math.round(t.spent_micros / t.budget_micros * 100)}%`)]);
    fill(when, [t.started_at, t.elapsed_s, t.activity_at], () => [
      el("div", {}, t.started_at ? `开始 ${time(t.started_at)}` : "未开始"),
      t.elapsed_s === null ? null : el("div", { class: "muted" }, `用时 ${span(t.elapsed_s)}`),
      el("div", { class: "muted" }, `最近活动 ${time(t.activity_at)}`)]);
    fill(deps, [needed(t)], () => needed(t) || "—");
    more.hidden = !(state.open.has(t.id) && t.usage);
    fill(more.firstChild, more.hidden ? null : t.usage, () => more.hidden ? [] : el("table", { class: "by-model" },
      el("thead", {}, el("tr", {}, ["型号", "请求", ...FIELDS.map(([, label]) => label)].map((h) => el("th", {}, h)))),
      el("tbody", {}, Object.entries(t.usage).map(([m, one]) => el("tr", {}, el("td", {}, m),
        el("td", {}, count(one.requests)), FIELDS.map(([key]) => el("td", {}, count(sum([one])[key]))))))));
  }

  const drawn = new Map();  // 编号 -> [行, 型号明细行]

  function drawTable(tasks, shown) {
    const order = [];
    for (const t of ordered(shown, state.key, state.down)) {
      if (!drawn.has(t.id)) drawn.set(t.id, rowsFor(t));
      const [tr, more] = drawn.get(t.id);
      drawRow(tr, more, t);
      order.push(tr, more);
    }
    // 只挪动位置不对的行，焦点和滚动位置不受影响
    order.forEach((node, i) => { if (body.children[i] !== node) body.insertBefore(node, body.children[i] || null); });
    while (body.children.length > order.length) body.lastChild.remove();
    const all = sum(shown.map(used));
    table.classList.toggle("no-tokens", !all);  // 一个都没有时只留合计一列占位
    const spent = shown.reduce((n, t) => n + t.spent_micros, 0);
    fill(foot, [all, spent, shown.length], () => el("tr", {},
      el("td", { colspan: "3" }, `合计（${shown.length} 行）`),
      FIELDS.map(([key, label]) => el("td", { "data-label": label }, tokens(all, key))),
      el("td", { "data-label": "花费" }, cash(spent)), el("td"), el("td")));
    for (const [i, label] of COLUMNS.entries()) {
      heads[i].setAttribute("aria-sort", COLUMN_SORT[label] !== state.key ? "none"
        : state.down ? "descending" : "ascending");
    }
  }

  const card = (t) => el("li", {},
    el("a", { href: `#/t/${t.id}` }, `任务 ${t.id} · ${t.goal}`),
    el("span", { class: "meta" }, stateMark(t), ` ${PROFILES[t.profile]} · `, cash(t.spent_micros), " / ",
      cash(t.budget_micros), t.needs.length ? ` · 前置：${needed(t)}` : "",
      t.waiting_for ? ` · ${localize(t.waiting_for)}` : ""));

  function drawBoard(shown) {
    const work = shown.filter((t) => t.profile !== "front");
    reconcile(columns, Object.keys(STATES).filter((s) => work.some((t) => t.state === s)).map((s) => {
      const found = work.filter((t) => t.state === s);
      return {
        key: s, sig: found.map((t) => [t.id, t.goal, t.spent_micros, t.budget_micros, t.waiting_for, t.reason]),
        build: () => el("section", { class: "column" }, el("h2", {}, `${STATES[s]}（${found.length}）`),
          el("ul", { class: "list" }, found.map(card))),
      };
    }));
  }

  function draw() {
    if (!state.data) return;
    const { tasks } = state.data;
    const shown = tasks.filter((t) => !state.filter || t.state === state.filter);
    direction.textContent = state.down ? "降序 ↓" : "升序 ↑";
    sorter.value = state.key;
    note.textContent = NOTES[state.data.mode];
    drawSummary(state.data);
    empty.hidden = (view === "board" ? shown.filter((t) => t.profile !== "front") : shown).length > 0;
    if (view === "board") drawBoard(shown);
    else drawTable(tasks, shown);
  }

  const refresh = poll(async () => {
    if (document.hidden) return;  // 页面在后台时不取数
    const data = await api("GET", id ? `/v1/projects/${id}/dashboard` : "/v1/dashboard", undefined, signal);
    if (signal.aborted) return;
    state.data = data;
    draw();
  }, 3000, signal);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); }, { signal });
}
