// 计划卡片：同时等批准的任务有两个以上时，一次看完、一次批准。
import { api, button, confirmBox, el, localize, money, reconcile } from "./ui.js";
import { decision } from "./task.js";

const REDRAFT = "前置任务的标准后来改过。请按前置任务现在的目标、约束和验收项核对并修改本任务的标准，让路径和格式对得上。";
const JUDGES = { program: "程序", model: "模型", human: "你" };
let tick = 0;

/** reconcile 的条目：节点只建一次，之后交给它自己的 update，展开状态和填写中的内容不丢。 */
const live = (key, build, data) => {
  const update = (node) => { node.update(data); return true; };
  return { key, sig: [++tick], stale: update, build: () => { const node = build(); update(node); return node; } };
};

/** 内容变了才重画。 */
function fill(node, sig, build) {
  const mark = JSON.stringify(sig);
  if (node.dataset.sig === mark) return;
  node.dataset.sig = mark;
  node.replaceChildren(...build().filter(Boolean));
}

/** 展开的标准卡片里有没有正在填、还没交出去的内容。 */
export const typed = (card) => Boolean(card.dataset.dirty || card.querySelector(".edit textarea")?.value);

/** 依赖顺序：前置在前，同一层按编号。 */
function ordered(tasks) {
  const by = new Map(tasks.map((t) => [t.id, t]));
  const depth = (t) => Math.max(0, ...t.needs.map((n) => by.has(n.task_id) ? depth(by.get(n.task_id)) + 1 : 0));
  return tasks.slice().sort((a, b) => depth(a) - depth(b) || a.id - b.id);
}

/** 有没有一个任务直接或间接依赖其余全部任务（可以经过已在进行或完成的任务）。 */
function merged(plan, all) {
  const by = new Map(all.map((t) => [t.id, t]));
  const behind = (id, found = new Set()) => {
    for (const { task_id: n } of by.get(id)?.needs || []) {
      if (!found.has(n)) behind(n, found.add(n));
    }
    return found;
  };
  return plan.some((t) => {
    const found = behind(t.id);
    return plan.every((o) => o === t || found.has(o.id));
  });
}

function planRow(cards, id) {
  const head = el("div"), warns = el("div"), changed = el("div", { class: "changed", hidden: true });
  const failed = el("p", { class: "failed-approval", hidden: true });
  const inner = el("div");
  const details = el("details", {}, el("summary", {}, "完整标准和修改"), inner);
  const node = el("li", { "data-task": String(id) }, el("section", {}, head, warns, changed, failed, details));
  let task, data;

  const card = () => inner.firstElementChild;
  const renderCard = () => {
    const entry = decision(task, data.questions, data.refresh, data.drafted);
    reconcile(inner, [entry]);
    // 展开着的卡片已经是最新版（比如自己刚改过），就算看过了
    if (card().dataset.version === String(task.contract_version)) node.seen = task.contract_version;
  };
  /** 人说看过了：换上最新的标准；有没交出去的内容时旧卡片留着，由它自己提示。 */
  const look = () => {
    node.seen = task.contract_version;
    if (card() && card().dataset.version !== String(node.seen) && !typed(card())) inner.replaceChildren();
    if (details.open) renderCard();
    data.changed();
  };
  changed.append("标准已更新，请重新看 ", el("button", { type: "button", class: "small", onclick: look }, "看过了"));
  details.addEventListener("toggle", () => {
    if (!details.open) return;
    if (card() && typed(card())) renderCard();
    else if (node.seen !== undefined) look();
    else renderCard();
    data.changed();
  });
  // 在卡片里点了“查看新版本”之后
  details.addEventListener("click", () => {
    if (card()?.dataset.version === String(task.contract_version) && node.seen !== task.contract_version) look();
  });
  // 从单张卡片换成计划时，正在填的那张原样搬进来
  const single = cards.querySelector(`:scope > [data-key="decide-${id}"]`);
  if (single && typed(single)) {
    inner.append(single);
    node.seen = Number(single.dataset.version) || undefined;
    details.open = true;
  }

  node.fail = (message) => {
    failed.textContent = message || "";
    failed.hidden = !message;
  };
  node.update = (now) => {
    ({ task } = now);
    data = now;
    const c = task.contract, version = task.contract_version;
    const ready = c.acceptance.length > 0;
    const last = task.events.findLast((e) => e.kind === "draft_failed" || e.kind === "contract");
    const error = last?.kind === "draft_failed" ? localize(last.data.error) : "";
    const questions = data.drafted.get(`${task.id}:${version}`) || data.questions(task);
    if (ready && node.seen === undefined) node.seen = version;
    if (failed.dataset.version !== String(version)) node.fail("");
    failed.dataset.version = String(version);
    node.ready = ready;

    const unmet = task.needs.filter((n) => n.state !== "done");
    const broken = unmet.filter((n) => n.state === "failed").map((n) => n.task_id);
    const wait = broken.length ? `前置任务 ${broken.join("、")} 失败，要先处理它`
      : unmet.length ? `等任务 ${unmet.map((n) => n.task_id).join("、")} 通过后开始` : "可以马上开始";
    const judges = Object.entries(JUDGES).map(([kind, name]) =>
      [name, c.acceptance.filter((i) => i.kind === kind).length]).filter(([, n]) => n)
      .map(([name, n]) => `${name} ${n} 条`).join("、");
    const state = ready ? "可以批准" : error ? "起草失败" : "起草中";
    const goal = c.goal.trim().split("\n")[0].slice(0, 80);
    fill(head, [goal, state, wait, judges, task.budget_micros], () => [
      el("a", { href: `#/t/${task.id}` }, `任务 ${task.id} · ${goal}`), " ",
      el("span", { class: `badge ${ready ? "proposed" : error ? "failed" : ""}` }, state),
      el("div", { class: "muted" }, [wait, judges && `由谁判：${judges}`, `预算 ${money(task.budget_micros)}`]
        .filter(Boolean).join(" · "))]);

    const notes = [
      error && `${ready ? "重新起草没有成" : "标准没有起草成"}：${error}`,
      ready && !c.acceptance.some((i) => i.kind === "program") && "没有程序检查，做得对不对要靠模型或人判断。",
      c.assumptions?.length && `起草时替你补了 ${c.assumptions.length} 条假设，展开可以看。`,
      ...questions.map((q) => `起草时的问题：${q}`),
      task.stale_contract && "前置任务的标准后来改过，可能对不上，可以重新起草。",
    ].filter(Boolean);
    node.warnings = notes.length;
    fill(warns, [notes, task.stale_contract && version], () => [
      ...notes.map((text) => el("p", { class: "note" }, text)),
      task.stale_contract && button("重新起草", async () => {
        const result = await api("POST", `/v1/tasks/${task.id}/draft`, { version, feedback: REDRAFT });
        data.drafted.set(`${task.id}:${result.contract_version}`, result.questions);
        data.refresh();
      }, { kind: "small", busy: "模型正在起草，可能要几分钟……" }),
    ]);
    if (details.open) renderCard();
    changed.hidden = node.seen === undefined || node.seen === version;
  };
  return node;
}

function planCard(cards) {
  const title = el("h3"), total = el("p", { class: "muted" });
  const rows = el("ul", { class: "plan-rows" });
  const apart = el("p", { class: "note" }, "没有任务负责检查合起来的结果。");
  const why = el("p", { class: "muted" });
  let data, sending = false;
  const all = () => [...rows.children];

  const approve = button("", async () => {
    // 提交页面上正显示的版本
    const versions = Object.fromEntries(all().map((r) => [r.dataset.task, r.seen]));
    const dirty = all().find((r) => r.querySelector('[data-dirty="1"]'));
    if (dirty) throw new Error(`任务 ${dirty.dataset.task} 的“由谁判”有没保存的改动，请先保存或改回去`);
    for (const row of all()) row.fail("");
    const count = all().reduce((n, r) => n + r.warnings, apart.hidden ? 0 : 1);
    if (!await confirmBox(`批准这 ${all().length} 个任务并开始？合计预算 ${money(data.budget)}。`
      + (count ? `还有 ${count} 条提醒没处理。` : ""), "批准并开始", "primary")) return;
    const busy = el("p", { class: "busy", role: "status" }, "正在试跑检查，可能要几分钟，请不要关闭页面……");
    node.append(busy);
    sending = true;
    try {
      await api("POST", `/v1/projects/${data.project}/approve`, { tasks: versions });
      data.refresh();
    } catch (e) {
      const [, id, message] = e.message.match(/^任务 (\d+)：([\s\S]*)/) || [];
      all().find((r) => r.dataset.task === id)?.fail(`没有通过批准：${message}`);
      throw e;
    } finally {
      sending = false;
      busy.remove();
      setTimeout(gate);
    }
  }, { kind: "primary" });

  /** 全部起草好、更新过的都看过了，才能批准。 */
  const gate = () => {
    const drafting = all().some((r) => !r.ready);
    const unseen = all().some((r) => r.ready && r.seen !== data.versions.get(r.dataset.task));
    why.textContent = drafting ? "全部起草好才能批准。" : unseen ? "有任务的标准更新了，看过后才能批准。" : "";
    approve.dataset.locked = drafting || unseen ? "1" : "";
    if (!sending) approve.disabled = drafting || unseen;
  };
  const node = el("article", { class: "card decide plan" }, title, total, rows, apart, why,
    el("div", { class: "actions" }, approve));

  node.update = (now) => {
    data = now;
    const plan = ordered(data.plan);
    data.budget = plan.reduce((n, t) => n + t.budget_micros, 0);
    data.versions = new Map(plan.map((t) => [String(t.id), t.contract_version]));
    title.textContent = `一份计划，${plan.length} 个任务`;
    total.textContent = `合计预算 ${money(data.budget)}，批准后 project 还剩 ${money(Math.max(0, data.left))} 没有占用`;
    approve.textContent = `全部批准并开始（${plan.length} 个）`;
    reconcile(rows, plan.map((task) => live(String(task.id), () => planRow(cards, task.id),
      { ...data, task, changed: gate })));
    apart.hidden = !(plan.length >= 3 || plan.some((t) => t.needs.length)) || merged(plan, data.all);
    gate();
  };
  return node;
}

/** plan 是等批准任务的完整记录，all 是 project 视图里的全部任务。 */
export const planEntry = (cards, data) => live("plan", () => planCard(cards), data);
