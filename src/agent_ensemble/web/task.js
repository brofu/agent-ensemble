// 任务相关的部件：契约、决定卡片、交付和产物、任务详情页。
import {
  ACTORS, OUTCOMES, PROFILES, REASONS, STATES, TIERS,
  api, button, confirmBox, dependents, dollars, el, localize, money, poll, reconcile, size, time,
} from "./ui.js";

const TEXT_LIMIT = 200 * 1024;
const IMAGES = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp", gif: "image/gif" };

const goalLine = (task) => task.contract.goal.trim().split("\n")[0].slice(0, 80);
const taskLink = (id, label) => el("a", { href: `#/t/${id}` }, label || `任务 ${id}`);

export function stateText(task) {
  return STATES[task.state] + (task.reason ? `（${REASONS[task.reason] || task.reason}）` : "");
}

export const badge = (task) => el("span", { class: `badge ${task.state}` }, stateText(task));

export const waitingText = (task) =>
  task.waiting_for === "等前台答复提问" ? "前台正在处理提问" : localize(task.waiting_for);

/** 前置和后续任务的链接；都没有则 null。 */
export function links(task) {
  const named = (title, ids) => ids?.length
    ? [el("span", {}, `${title}：`, ids.map((id, n) => [n ? "、" : "", taskLink(id)]))] : [];
  const parts = [...named("前置", task.needs?.map((n) => n.task_id)), ...named("后续", task.needed_by)];
  return parts.length ? parts.flatMap((p, n) => n ? [" · ", p] : [p]) : null;
}

// ---- 契约 ----

const fold = (title, ...body) => el("details", {}, el("summary", {}, title), body);

const list = (items) => el("ul", {}, items.map((t) => el("li", {}, t)));

function bullets(title, items) {
  return items?.length ? [el("h4", {}, title), list(items)] : [];
}

/** 契约里的清单：超过 3 条先收起。 */
const briefBullets = (title, items) =>
  items?.length > 3 ? fold(`${title}（${items.length} 条）`, list(items)) : bullets(title, items);

/** 长目标只露第一段，最多 200 字。 */
function goalView(goal) {
  const first = goal.trim().split(/\n\s*\n/)[0];
  const chars = [...first];
  const short = chars.length > 200 ? `${chars.slice(0, 200).join("")}……` : first;
  if (short === goal.trim()) return el("p", { class: "pre" }, goal);
  return [el("p", { class: "pre" }, short), fold("完整目标", el("p", { class: "pre" }, goal))];
}

const KINDS = { program: "程序", model: "模型按规则", human: "你来判" };
const GROUPS = { program: "程序检查", model: "模型按规则", human: "由你判断" };
const JUDGED = { program: "程序检查", model: "按规则判", human: "由你判断" };
const MODEL_FIRST = "模型先给意见，最后由你拍板";
const VERDICTS = { pass: "建议通过", fail: "建议不通过", unsure: "不确定" };

const tag = (i) => (i.regression ? "（回归）" : "") + i.description;
const command = (i) => fold("命令", el("pre", {}, i.command));
const rulesText = (i) => fold("判定规则", el("p", { class: "pre muted" }, i.rules));

/** 要人判的项。model 项模型只给意见，仍由人判。 */
const judged = (c) => c.acceptance.filter((i) => i.kind !== "program");

/** 按三类分组，每类一个小标题；空的不显示。 */
function grouped(items, kindOf, titles, render) {
  return Object.entries(titles).flatMap(([kind, title]) => {
    const found = items.filter((i) => kindOf(i) === kind);
    return found.length ? [el("h4", {}, title), render(found)] : [];
  });
}

/** acceptance 是批准卡片里可以改类别的验收项，不给就只展示。 */
export function contractView(task, acceptance) {
  const c = task.contract;
  return el("div", { class: "contract" },
    el("h4", {}, "目标"), goalView(c.goal),
    briefBullets("不做", c.non_goals), briefBullets("约束", c.constraints), briefBullets("假设", c.assumptions),
    c.check_network ? el("p", { class: "warn" }, "注意：检查时会联网，结果可能随时间变化") : null,
    acceptance || grouped(c.acceptance, (i) => i.kind, GROUPS, (found) => el("ul", {}, found.map((i) =>
      el("li", {}, tag(i), i.kind === "program" ? command(i) : null, i.kind === "model" ? rulesText(i) : null)))),
    Object.entries(c.check_files || {}).map(([path, text]) =>
      el("details", {}, el("summary", {}, `检查文件 ${path}`), el("pre", {}, text))),
    task.input ? el("p", { class: "muted" },
      `带入的项目：${task.input.files} 个文件，${size(task.input.size)}`) : null);
}

// ---- 决定卡片 ----

function card(title, task, ...body) {
  return el("article", { class: "card decide", "data-task": String(task.id) },
    el("h3", {}, title),
    el("p", { class: "muted" }, taskLink(task.id, `任务 ${task.id}`),
      ` · ${PROFILES[task.profile] || task.profile} · 预算 ${money(task.budget_micros)}，已花 ${money(task.spent_micros)}`),
    body);
}

function cancelButton(task, refresh) {
  return button("取消任务", async () => {
    const also = dependents(await api("GET", "/v1/tasks"), task.id);
    if (!await confirmBox(`取消任务 ${task.id}？取消后不能恢复。`
      + (also.length ? `依赖它的任务 ${also.join("、")} 会一起取消。` : ""), "取消任务")) return;
    await api("POST", `/v1/tasks/${task.id}/cancel`, {});
    refresh();
  }, { kind: "danger" });
}

/** 一条验收项的“由谁判”。how 是上次没起草成时填过的检查办法。 */
function kindField(item, name, how) {
  const choices = Object.entries(KINDS).map(([value, label]) =>
    el("label", { class: "choice" }, el("input", { type: "radio", name, value }), label));
  const rules = el("textarea", { rows: "3", maxlength: "8000" });
  rules.value = item.rules || "";
  const original = rules.value;
  const method = el("textarea", { rows: "2" });
  method.value = how || "";
  const rulesLabel = el("label", {}, "判定规则（看什么、怎样算过）", rules);
  const methodLabel = el("label", {}, "怎么用程序检查", method);
  const slow = el("p", { class: "muted" }, "保存时会请模型按说明重新起草，需要等几分钟。");
  const notYet = el("p", { class: "muted" }, `${MODEL_FIRST}。`);
  const vague = el("p", { class: "muted" }, "不再由程序检查，结果会变得不那么确定。");
  const chosen = () => choices.find((c) => c.firstChild.checked).firstChild.value;
  const sync = () => {
    const kind = chosen();
    rulesLabel.hidden = notYet.hidden = kind !== "model";
    methodLabel.hidden = slow.hidden = kind !== "program" || item.kind === "program";
    vague.hidden = kind === "program" || item.kind !== "program";
  };
  const first = how !== undefined && item.kind !== "program" ? "program" : item.kind;
  choices[Object.keys(KINDS).indexOf(first)].firstChild.checked = true;
  sync();
  const node = el("fieldset", { class: "kind", onchange: sync }, el("legend", {}, tag(item)),
    el("div", { role: "radiogroup", "aria-label": "由谁判" }, el("p", { class: "muted" }, "由谁判"), choices),
    item.kind === "program" ? command(item) : null, rulesLabel, notYet, methodLabel, slow, vague);
  /** 和现在的契约不同才返回改动。 */
  const change = () => {
    const kind = chosen();
    if (kind === item.kind && (kind !== "model" || rules.value === original)) return null;
    return { item, kind, rules: rules.value, how: method.value };
  };
  return { item, node, change };
}

function approvalCard(task, questions, refresh, drafted) {
  const version = task.contract_version;
  const ready = task.contract.acceptance.length > 0;
  const failure = [...task.events].reverse().find((e) => e.kind === "draft_failed" || e.kind === "contract");
  const feedback = el("textarea", { rows: "2", "aria-label": "修改意见" });
  const edit = el("div", { class: "edit", hidden: ready },
    el("label", {}, ready ? "修改意见（要回答模型的问题也写在这里）" : "补充意见（可以不填）", feedback),
    button(ready ? "提交修改意见" : "让模型起草", async () => {
      if (node.dataset.dirty) throw new Error("“由谁判”有没保存的改动，请先保存或改回去");
      if (ready && !feedback.value.trim()) throw new Error("请先填写修改意见");
      const result = await api("POST", `/v1/tasks/${task.id}/draft`, { version, feedback: feedback.value });
      drafted.set(`${task.id}:${result.contract_version}`, result.questions);
      node.dataset.version = "";  // 自己要来的新版本，直接换上
      refresh();
    }, { busy: "模型正在起草，可能要几分钟……" }));
  const approve = button("批准", async () => {
    await api("POST", `/v1/tasks/${task.id}/approve`, { version });  // 只批准眼前这一版
    refresh();
  }, { kind: "primary approve", busy: "正在试跑验收项，可能要几分钟，请不要关闭页面……" });
  const noteKey = `note:${task.id}`;  // 上次只存下了一部分
  const note = drafted.get(noteKey);
  const fields = ready ? task.contract.acceptance.map((item, n) =>
    kindField(item, `kind-${task.id}-${version}-${n}`, note?.hows[item.id])) : [];
  const changed = () => fields.map((f) => f.change()).filter(Boolean);
  const lock = (on) => {
    for (const f of fields) f.node.disabled = on;
    edit.inert = on;
  };
  const save = button("保存改动", async () => {
    const changes = changed();
    for (const c of changes) {
      if (c.kind === "model" && !c.rules.trim()) throw new Error(`请填写“${c.item.description}”的判定规则`);
      if (c.kind === "program" && !c.how.trim()) throw new Error(`请说明“${c.item.description}”怎么用程序检查`);
    }
    const others = changes.filter((c) => c.kind !== "program");
    const programs = changes.filter((c) => c.kind === "program");
    const named = (list) => list.map((c) => `“${c.item.description}”`).join("、");
    node.dataset.saving = "1";  // 存到一半时不换卡片
    lock(true);
    try {
      let at = version;
      if (others.length) {
        const items = Object.fromEntries(others.map((c) =>
          [c.item.id, c.kind === "model" ? { kind: c.kind, rules: c.rules } : { kind: c.kind }]));
        at = (await api("POST", `/v1/tasks/${task.id}/kinds`, { version, items })).contract_version;
        drafted.set(`${task.id}:${at}`, questions || []);
      }
      drafted.delete(noteKey);
      if (programs.length) {
        const feedback = "把下面这些验收项改为程序检查（kind=program），按人的说明写 command，需要的检查内容放进 check_files：\n"
          + programs.map((c) => `- [${c.item.id}] ${c.item.description}\n  怎么检查：${c.how}`).join("\n");
        try {
          const result = await api("POST", `/v1/tasks/${task.id}/draft`, { version: at, feedback });
          drafted.set(`${task.id}:${result.contract_version}`, result.questions);
        } catch (e) {
          if (!others.length) throw e;
          drafted.set(noteKey, {
            hows: Object.fromEntries(programs.map((c) => [c.item.id, c.how])),
            message: `${named(others)}的改动已保存为第 ${at} 版。${named(programs)}改成程序检查还没有做成：${e.message}`,
          });
        }
      }
      node.dataset.version = node.dataset.dirty = "";  // 自己要来的新版本，直接换上
    } finally {
      node.dataset.saving = "";
      lock(false);
    }
    refresh();
  }, { kind: "primary", busy: "正在保存；改成程序检查的项要等模型重新起草，可能要几分钟……" });
  let status = null;
  if (!ready) {
    status = failure?.kind === "draft_failed"
      ? el("p", { class: "error" }, `契约没有起草成：${localize(failure.data.error)}`)
      : el("p", { class: "muted" }, "契约正在起草。模型起草完会出现在这里。");
  }
  const node = card(`${ready ? "待批准" : "起草中"}：${goalLine(task)}`, task,
    ready ? contractView(task, grouped(fields, (f) => f.item.kind, GROUPS, (found) => found.map((f) => f.node))) : status,
    ready ? el("p", { class: "muted" },
      `契约第 ${version} 版 · 模型档位：${TIERS[task.lead_tier]} / ${TIERS[task.worker_tier]}`) : null,
    questions?.length ? [el("h4", {}, "起草时模型的问题"), el("ul", {}, questions.map((q) => el("li", {}, q)))] : null,
    note ? el("p", { class: "error", role: "alert" }, note.message) : null,
    el("div", { class: "actions" },
      ready ? [approve, save] : null,
      ready ? button("要求修改", () => { edit.hidden = !edit.hidden; if (!edit.hidden) feedback.focus(); }) : null,
      cancelButton(task, refresh)),
    edit);
  node.dataset.version = ready ? String(version) : "";
  const update = () => {
    const dirty = changed().length > 0;
    approve.hidden = dirty;
    save.hidden = !dirty;
    node.dataset.dirty = dirty ? "1" : "";
  };
  node.addEventListener("input", update);
  node.addEventListener("change", update);
  update();
  return node;
}

/** 契约换了版本：旧卡片不能再批准，等人点开新版本。 */
function staleApproval(node, version, rebuild) {
  const shown = node.dataset.version;
  if (node.dataset.saving) return true;
  if (!shown) return false;
  // 有没保存的改动或没交的意见时不重建
  if (shown === String(version)) return Boolean(node.dataset.dirty || node.querySelector(".edit textarea").value);
  node.rebuild = rebuild;
  for (const b of node.querySelectorAll("button.primary, .edit button")) {
    b.disabled = true;
    b.dataset.locked = "1";
  }
  let notice = node.querySelector(".stale");
  if (!notice) {
    node.append(notice = el("div", { class: "stale", role: "alert" }, el("p"),
      el("button", { type: "button", onclick: () => {
        const next = node.rebuild();
        next.dataset.key = node.dataset.key;
        next.dataset.sig = node.dataset.next;
        node.replaceWith(next);
      } }, "查看新版本")));
  }
  notice.firstChild.textContent = `契约已更新到第 ${version} 版，这里显示的是旧版，不能再批准或保存改动。`;
  return true;
}

function checkedRun(task) {
  const run = task.runs.at(-1);
  if (task.state !== "accepting" || !run) return null;
  return task.events.some((e) => e.kind === "checked" && e.run_id === run.id) ? run : null;
}

/** 某次 Run 的验收记录。 */
function acceptance(task, run) {
  const found = { results: {}, evidence: {}, items: {}, kinds: {}, comment: "" };
  for (const e of task.events) {
    if (e.run_id !== run.id || !e.data.results) continue;
    Object.assign(found.results, e.data.results);
    Object.assign(found.evidence, e.data.evidence || {});
    Object.assign(found.items, e.data.items || {});
    Object.assign(found.kinds, e.data.kinds || {});
    found.comment = e.data.comment || found.comment;
  }
  return found;
}

function acceptanceView(task, run) {
  const { results, evidence, items, kinds, comment } = acceptance(task, run);
  const row = ([id, ok]) => {
    const e = evidence[id];
    return el("li", {}, el("span", { class: ok ? "pass" : "fail" }, ok ? "通过" : "不通过"), " ", items[id] || id,
      e ? el("details", {}, el("summary", {}, "命令和输出"),
        el("pre", {}, [
          `$ ${e.command}`,
          e.exit_code === undefined ? "" : `退出码 ${e.exit_code}${e.timed_out ? "，超时" : ""}`,
          e.note, e.stdout, e.stderr,
        ].filter(Boolean).join("\n"))) : null);
  };
  // 旧记录没有类别：带证据的是程序项
  const kindOf = ([id]) => kinds[id] || (evidence[id] ? "program" : "human");
  const rows = Object.entries(results);
  return rows.length ? el("div", {}, el("h4", {}, "验收结果"),
    grouped(rows, kindOf, JUDGED, (found) => el("ul", { class: "results" }, found.map(row))),
    comment ? el("p", { class: "pre" }, `你的意见：${comment}`) : null) : null;
}

// ---- 模型意见 ----

/** 某次 Run 的评判记录：结论事件，还没有则 null。 */
const judgement = (task, run) =>
  task.events.find((e) => e.run_id === run.id && (e.kind === "judged" || e.kind === "judge_failed")) || null;

/** 模型写的内容只经 textContent 进页面。 */
function opinionView(found, id) {
  const head = el("strong", {}, "模型意见，仅供参考");
  if (!found) return el("div", { class: "opinion" }, head, el("p", { class: "muted" }, "正在评判……可以不等，直接判定。"));
  if (found.kind === "judge_failed") {
    return el("div", { class: "opinion" }, head,
      el("p", { class: "muted" }, `没有评判成，请直接判定。原因：${localize(found.data.error)}`));
  }
  const o = found.data.opinions[id];
  return el("div", { class: "opinion" }, head,
    el("p", { class: `verdict ${o.verdict}` }, VERDICTS[o.verdict], o.note ? `（${o.note}）` : ""),
    el("p", { class: "pre" }, o.reason),
    o.evidence.length ? el("details", {}, el("summary", {}, `原文摘录（${o.evidence.length} 条）`),
      o.evidence.map((e) => el("div", {}, el("p", { class: "muted" }, e.path, e.found ? "" : "（找不到）"),
        el("pre", {}, e.quote)))) : el("p", { class: "muted" }, "没有给出摘录"),
    el("p", { class: "muted" }, `型号：${found.data.model}`));
}

const notesView = (found) => found?.data.notes ? el("div", { class: "opinion" },
  el("strong", {}, "模型在规则之外的发现（仅供参考，不影响判定）"), el("p", { class: "pre" }, found.data.notes)) : null;

function reviewCard(task, run, refresh) {
  const comment = el("textarea", { rows: "2" });
  const found = judgement(task, run);
  const notes = el("div", {}, notesView(found));
  const choices = judged(task.contract).map((item, n) => {
    const name = `review-${task.id}-${run.id}-${n}`;
    const radio = (label) => el("label", { class: "choice" }, el("input", { type: "radio", name }), label);
    const pass = radio("通过"), fail = radio("不通过");
    const slot = item.kind === "model" ? el("div", {}, opinionView(found, item.id)) : null;
    const rules = slot ? [el("p", { class: "muted" }, MODEL_FIRST), rulesText(item), slot] : null;
    return { item, slot, pass, fail,
      node: el("fieldset", {}, el("legend", {}, item.description), rules, pass, fail) };
  });
  const node = card(`待判定：${goalLine(task)}`, task,
    deliveryView(task, run),
    acceptanceView(task, run),
    el("h4", {}, "请逐项判定"),
    grouped(choices, (c) => c.item.kind, JUDGED, (found) => found.map((c) => c.node)),
    notes,
    el("label", {}, "意见（有不通过时必填，会交给下一次执行）", comment),
    el("div", { class: "actions" },
      button("提交判定", async () => {
        const results = {};
        for (const c of choices) {
          const pass = c.pass.firstChild.checked;
          if (!pass && !c.fail.firstChild.checked) throw new Error("请把每一项都选上通过或不通过");
          results[c.item.id] = pass;
        }
        if (Object.values(results).includes(false) && !comment.value.trim()) {
          throw new Error("判为不通过时必须写意见");
        }
        await api("POST", `/v1/tasks/${task.id}/review`, { run_id: run.id, results, comment: comment.value });
        refresh();
      }, { kind: "primary" }),
      cancelButton(task, refresh)));
  node.dataset.review = String(run.id);
  node.dataset.judged = String(Boolean(found));
  /** 意见晚到时只换意见那几块，已经点选和写下的不动。 */
  node.judged = (now) => {
    if (node.dataset.judged === String(Boolean(now))) return;
    node.dataset.judged = String(Boolean(now));
    for (const c of choices) c.slot?.replaceChildren(opinionView(now, c.item.id));
    notes.replaceChildren(notesView(now) || "");
  };
  return node;
}

function answerCard(task, question, refresh) {
  const text = el("textarea", { rows: "3" });
  return card(`待答复：${goalLine(task)}`, task,
    el("p", { class: "pre" }, question.question),
    el("label", {}, "你的答复", text),
    el("div", { class: "actions" },
      button("发送答复", async () => {
        await api("POST", `/v1/tasks/${task.id}/answer`, { text: text.value, question_id: question.id });
        refresh();
      }, { kind: "primary" }),
      cancelButton(task, refresh)));
}

function reopenForm(task, refresh, ...more) {
  const exhausted = task.reason === "budget_exhausted";
  const budget = el("input", { type: "text", inputmode: "decimal",
    placeholder: exhausted ? "" : `不填则保持 ${money(task.budget_micros)}` });
  return [
    el("label", {}, `新的预算上限（美元，含已花掉的部分${exhausted ? "，必填" : ""}）`, budget),
    el("div", { class: "actions" }, button("重开任务", async () => {
      const body = {};
      if (budget.value.trim()) body.budget_micros = dollars(budget.value);
      await api("POST", `/v1/tasks/${task.id}/reopen`, body);
      refresh();
    }, { kind: "primary" }), more),
  ];
}

function exhaustedCard(task, refresh) {
  return card(`预算用完：${goalLine(task)}`, task,
    el("p", {}, "这个任务把预算花完了。提高预算后重开，或者就让它停在这里。"),
    reopenForm(task, refresh, cancelButton(task, refresh)));
}

/** 失败的任务后面有人等着：由人决定重开还是取消。 */
function stalledCard(task, stalled, refresh) {
  return card(`任务 ${task.id} 失败，任务 ${stalled.join("、")} 停住了`, task,
    el("p", {}, goalLine(task), task.reason ? `。失败原因：${REASONS[task.reason] || task.reason}` : ""),
    reopenForm(task, refresh, cancelButton(task, refresh)));
}

/**
 * 这个任务现在要人做的决定，没有则 null。返回 reconcile 用的条目。
 * questions(task) 给出起草时的问题；drafted 记着本页起草得到的问题。
 * 归前台处理的提问只在任务详情页（detail）给答复框。
 */
export function decision(task, questions, refresh, drafted, { detail = false, stalled = [] } = {}) {
  const key = `decide-${task.id}`;
  if (task.state === "proposed") {
    const asked = drafted.get(`${task.id}:${task.contract_version}`) || questions(task);
    const failures = task.events.filter((e) => e.kind === "draft_failed").length;
    const sig = ["approve", task.contract_version, task.budget_micros, asked, failures];
    const build = () => approvalCard(task, asked, refresh, drafted);
    return { key, sig, build, stale: (node) => {
      node.dataset.next = JSON.stringify(sig);
      return staleApproval(node, task.contract_version, build);
    } };
  }
  const run = checkedRun(task);
  if (run) {
    const found = judgement(task, run);
    return { key, sig: ["review", run.id, Boolean(found)], build: () => reviewCard(task, run, refresh),
      stale: (node) => {
        if (node.dataset.review !== String(run.id)) return false;
        node.judged(found);
        return true;
      } };
  }
  const question = task.questions.find((q) => q.answer === null);
  if (task.state === "waiting" && question && (detail || question.with === "human")) {
    return { key, sig: ["answer", question.id], build: () => answerCard(task, question, refresh) };
  }
  if (task.state === "failed" && task.profile !== "front" && stalled.length) {
    return { key, sig: ["stalled", stalled, task.reason, task.budget_micros],
      build: () => stalledCard(task, stalled, refresh) };
  }
  if (task.state === "failed" && task.reason === "budget_exhausted" && task.profile !== "front") {
    return { key, sig: ["budget", task.budget_micros], build: () => exhaustedCard(task, refresh) };
  }
  return null;
}

// ---- 交付和产物 ----

const filePath = (task, run, path) =>
  `/v1/tasks/${task.id}/runs/${run.id}/files/${path.split("/").map(encodeURIComponent).join("/")}`;

async function showFile(task, run, file, box) {
  const type = IMAGES[file.path.split(".").pop().toLowerCase()];
  if (!type && file.size > TEXT_LIMIT) throw new Error("文件太大，请下载后查看");
  const r = await fetch(filePath(task, run, file.path));
  if (!r.ok) throw new Error((await r.json()).error);
  const data = await r.arrayBuffer();
  if (type) {
    const url = URL.createObjectURL(new Blob([data], { type }));
    box.replaceChildren(el("img", { src: url, alt: file.path, onload: () => URL.revokeObjectURL(url) }));
    return;
  }
  let text;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(data);
  } catch {
    throw new Error("这不是文本文件，请下载后查看");
  }
  box.replaceChildren(el("pre", {}, text));
}

function fileRow(task, run, file) {
  const box = el("div", { class: "shown" });
  const toggle = button("查看", async () => {
    if (box.firstChild) box.replaceChildren();
    else await showFile(task, run, file, box);
    toggle.textContent = box.firstChild ? "收起" : "查看";
  }, { kind: "small" });
  return el("li", {},
    el("div", { class: "file" },
      el("span", { class: "name" }, file.path), el("span", { class: "muted" }, size(file.size)), toggle,
      el("a", { href: filePath(task, run, file.path), download: file.path.split("/").pop() }, "下载")),
    box);
}

function previewView(task, run) {
  const box = el("div", { class: "preview" });
  const open = button("打开网页预览", async () => {
    const { url, entries } = await api("POST", `/v1/tasks/${task.id}/runs/${run.id}/preview`, {});
    const src = (entry) => url + entry.split("/").map(encodeURIComponent).join("/");
    const frame = el("iframe", { sandbox: "allow-scripts", title: "网页预览", src: src(entries[0]) });
    const select = entries.length > 1 ? el("label", {}, "入口页面",
      el("select", { onchange: (e) => { frame.src = src(e.target.value); } },
        entries.map((p) => el("option", { value: p }, p)))) : null;
    box.replaceChildren(
      el("p", { class: "muted" },
        "预览在隔离的框里运行，链接 1 小时有效。页面里用 localStorage 等浏览器存储会报错，这是预期的限制。"),
      select || "", frame,
      el("button", { type: "button", onclick: () => box.replaceChildren(open) }, "关闭预览"));
  });
  box.append(open);
  return box;
}

export function deliveryView(task, run) {
  const delivery = run.delivery;
  const files = el("ul", { class: "files" }, el("li", { class: "muted" }, "正在读取产物清单……"));
  const preview = el("div");
  api("GET", `/v1/tasks/${task.id}/runs/${run.id}/files`).then((found) => {
    files.replaceChildren(...found.files.slice(0, 200).map((f) => fileRow(task, run, f)));
    if (found.total > 200) files.append(el("li", { class: "muted" }, `共 ${found.total} 个文件，只列出前 200 个`));
    if (!found.total) files.append(el("li", { class: "muted" }, "没有文件"));
    if (found.files.some((f) => /\.html?$/i.test(f.path))) preview.replaceChildren(previewView(task, run));
  }).catch((e) => files.replaceChildren(el("li", { class: "error" }, e.message)));
  return el("div", { class: "delivery" },
    el("h4", {}, "交付说明（执行者自述）"), el("p", { class: "pre" }, delivery.summary || "无"),
    bullets("遗留问题", delivery.known_issues),
    preview, el("h4", {}, "产物"), files);
}

// ---- 任务详情 ----

function eventText(e) {
  const d = e.data;
  if (e.kind === "created") return "建立任务";
  if (e.kind === "contract") {
    const changes = Object.entries(d.changes || {}).map(([id, c]) => `${id} ${KINDS[c.from]} → ${KINDS[c.to]}`);
    return `契约改为第 ${d.version} 版${changes.length ? `（改由谁判：${changes.join("，")}）` : ""}`;
  }
  if (e.kind === "input") return `带入项目（${d.files} 个文件）`;
  if (e.kind === "checked") return "程序项验收完，等人判定";
  if (e.kind === "judging") return "开始模型评判";
  if (e.kind === "judged") {
    return `模型给出意见（仅供参考）：${Object.entries(d.opinions).map(([id, o]) => `${id} ${VERDICTS[o.verdict]}`).join("，")}`;
  }
  if (e.kind === "judge_failed") return `没有评判成，请直接判定：${localize(d.error)}`;
  if (e.kind === "reviewed") return `判定${Object.values(d.results).every(Boolean) ? "通过" : "不通过"}`;
  if (e.kind === "released") return `释放执行环境：${localize(d.detail || "")}`;
  if (e.kind === "partial") return d.error ? `未完成的产物没能保存：${localize(d.error)}` : "保存了未完成的产物";
  if (e.kind === "draft_failed") return `契约起草失败：${localize(d.error)}`;
  if (e.kind === "redraft") return `要求重新起草：${d.feedback}`;
  if (e.kind === "budget") return `总预算改为 ${money(d.budget_micros)}`;
  if (e.kind === "state") {
    const move = `${e.from_state ? `${STATES[e.from_state]} → ` : ""}${STATES[e.to_state]}`;
    const why = d.reason ? `（${REASONS[d.reason] || d.reason}）` : "";
    return move + why + (d.by === "front" ? "（前台代答）" : "") + (d.detail ? `：${localize(d.detail).slice(0, 500)}` : "");
  }
  return "记录";
}

function runView(task, run) {
  const outcome = run.outcome ? OUTCOMES[run.outcome] : "进行中";
  const why = run.reason ? `（${REASONS[run.reason] || run.reason}）` : "";
  return el("article", { class: "card" },
    el("h3", {}, `第 ${task.runs.indexOf(run) + 1} 次执行：${outcome}${why}`),
    el("p", { class: "muted" }, `${time(run.started_at)} 开始${run.ended_at ? `，${time(run.ended_at)} 结束` : ""}`,
      ` · ${run.lead_model} / ${run.worker_model}`),
    acceptanceView(task, run),
    // 判定之后仍能回看当时的模型意见
    judgement(task, run) && run.id !== checkedRun(task)?.id ? [
      task.contract.acceptance.filter((i) => judgement(task, run).data.opinions?.[i.id])
        .map((i) => el("div", {}, el("p", {}, i.description), opinionView(judgement(task, run), i.id))),
      notesView(judgement(task, run))] : null,
    // 等人判定的那次，产物已经在上面的卡片里
    run.delivery && run.id !== checkedRun(task)?.id ? deliveryView(task, run) : null);
}

/** 一个提问的答复，标明谁答的。 */
function answerText(q, task) {
  if (q.answer === null) return task.state === "waiting" && q.with === "front" ? "还没有答复，前台正在处理" : "还没有答复";
  const who = q.answered_by === "front" ? "前台代答" : "你答复的";
  const basis = q.basis ? `，依据你说的：“${q.basis.text}”` : "";
  return `${q.answer}\n（${who}${basis}）`;
}

const section = (key, sig, title, ...body) => ({
  key, sig, build: () => el("section", {}, title ? el("h2", {}, title) : null, body.map((b) => b())),
});

export function taskPage(root, id, signal) {
  const main = el("main", { class: "page detail" }, el("p", { class: "muted" }, "正在读取……"));
  root.replaceChildren(main);
  const drafted = new Map();
  let started = false;
  const refresh = poll(async () => {
    const task = await api("GET", `/v1/tasks/${id}`, undefined, signal);
    let questions = [];
    if (task.parent_id && task.state === "proposed") {
      const { messages } = await api("GET", `/v1/projects/${task.parent_id}/messages`, undefined, signal);
      questions = draftQuestions(messages, task);
    }
    const stalled = task.state === "failed" && task.needed_by.length
      ? dependents(await api("GET", "/v1/tasks", undefined, signal), task.id) : [];
    if (signal.aborted) return;
    if (!started) { main.replaceChildren(); started = true; }
    const back = task.parent_id ? `#/p/${task.parent_id}` : "#/";
    const front = task.profile === "front";
    const pending = decision(task, () => questions, refresh, drafted, { detail: true, stalled });
    const asked = task.state === "waiting" ? task.questions.find((q) => q.answer === null) : null;
    const ended = ["done", "cancelled", "failed"].includes(task.state);
    reconcile(main, [
      section("head", [task.state, task.reason, task.spent_micros, task.budget_micros, task.waiting_for,
        task.needs, task.needed_by], null,
        () => el("a", { href: back }, task.parent_id ? "← 回到 project" : "← 回到列表"),
        () => el("h1", {}, `任务 ${task.id}`, " ", badge(task)),
        () => el("p", {}, `预算 ${money(task.budget_micros)}，已花 ${money(task.spent_micros)}`,
          task.waiting_for ? ` · 正在等：${waitingText(task)}` : ""),
        () => links(task) && el("p", { class: "muted" }, links(task)),
        () => front ? el("p", {}, el("a", { href: `#/p/${task.id}` }, "打开对话")) : null),
      ...(asked?.with === "front" ? [section("front", [asked.id], null,
        () => el("p", { class: "muted" }, "前台正在处理提问。你也可以直接在下面答复，先到的算数。"))] : []),
      // 归属从前台换到人时卡片不重建，正在输入的答复不丢
      ...(pending ? [pending] : []),
      ...(task.state === "failed" && !front && pending === null
        ? [section("reopen", [task.budget_micros, task.reason], "重开", () => reopenForm(task, refresh, cancelButton(task, refresh)))] : []),
      section("contract", [task.contract_version], "契约", () => contractView(task)),
      ...(task.questions.length ? [section("questions", task.questions, "提问和答复", () =>
        el("dl", {}, task.questions.map((q) => [el("dt", { class: "pre" }, q.question),
          el("dd", { class: "pre" }, answerText(q, task))])))] : []),
      ...task.runs.slice().reverse().map((run) => ({
        key: `run-${run.id}`,
        sig: [run.outcome, task.events.filter((e) => e.run_id === run.id && e.data.results).length,
          Boolean(judgement(task, run)),
          checkedRun(task)?.id === run.id],
        build: () => runView(task, run),
      })),
      section("timeline", [task.events.length], "时间线", () => el("ol", { class: "timeline" },
        task.events.map((e) => el("li", {},
          el("span", { class: "muted" }, `${time(e.at)} · ${ACTORS[e.actor] || e.actor}`),
          el("span", { class: "pre" }, eventText(e)))))),
      ...(!ended && !pending && !front
        ? [section("cancel", [], null, () => el("div", { class: "actions" }, cancelButton(task, refresh)))] : []),
    ]);
    // 还归前台的提问不算“等你决定”
    if (asked) main.querySelector(`[data-key="decide-${task.id}"]`)?.classList.toggle("decide", asked.with === "human");
  }, 3000, signal);
}

/** 前台的系统消息里带着起草时的问题；之后契约又改过就作废。 */
export function draftQuestions(messages, task) {
  const note = messages.findLast((m) => m.sender === "system" && m.data.kind === "drafted" && m.data.task_id === task.id);
  const saved = task.events.findLast((e) => e.kind === "contract");
  return note && (!saved || note.at >= saved.at) ? note.data.questions : [];
}
