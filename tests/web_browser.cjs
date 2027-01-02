// 由 test_web_browser.py 驱动。从环境变量读场景和地址；要测试端做事时打印 NEED:xxx，等它回一行。
const { chromium } = require("playwright");
const assert = require("node:assert");
const readline = require("node:readline");

const { SCENARIO, BASE, CODE, PAYLOAD, TASK, SHOTS } = process.env;
const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const need = async (what) => { console.log(`NEED:${what}`); return (await lines.next()).value; };

const errors = [];
const DESKTOP = { width: 1280, height: 860 }, PHONE = { width: 390, height: 844 };

function watch(page) {
  page.on("console", (m) => { if (m.type() === "error") errors.push(`${m.text()} ${m.location().url}`); });
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("dialog", (d) => { errors.push(`弹窗：${d.message()}`); d.dismiss(); });
}

async function open(browser) {
  const context = await browser.newContext({ viewport: DESKTOP, deviceScaleFactor: 2 });
  const page = await context.newPage();
  page.setDefaultTimeout(20000);
  watch(page);
  await page.goto(`${BASE}/login#${CODE}`);
  await page.getByRole("heading", { name: "project", exact: true }).waitFor();
  return page;
}

/** 载荷只应作为文字出现。 */
async function inert(page) {
  assert.strictEqual(await page.evaluate(() => window.pwned), undefined);
  assert.strictEqual(await page.locator('img[src="x"], #app script').count(), 0);
}

async function noSideScroll(page, where) {
  const wide = await page.evaluate(() => [document.documentElement, ...document.querySelectorAll(".panel, .log")]
    .filter((n) => n.scrollWidth > n.clientWidth + 1).map((n) => n.className || n.tagName));
  assert.deepStrictEqual(wide, [], `${where} 有横向滚动`);
}

/** 电脑和手机、浅色和深色各一张；手机上顺便查横向滚动。 */
async function shots(page, name, tab) {
  for (const [device, viewport] of [["desktop", DESKTOP], ["phone", PHONE]]) {
    await page.setViewportSize(viewport);
    if (tab && device === "phone") await page.locator(`button[data-tab="${tab}"]`).click();
    if (device === "phone") await noSideScroll(page, name);
    for (const scheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.waitForTimeout(100);
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}-${device}-${scheme}.png`, fullPage: !tab });
    }
  }
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize(DESKTOP);
}

async function flow(browser) {
  const page = await open(browser);
  const cookies = await page.context().cookies();
  assert(cookies.length === 1 && cookies[0].httpOnly && cookies[0].sameSite === "Strict");
  assert.strictEqual(await page.evaluate(() => document.cookie), "");

  await page.getByLabel("名称").fill("小游戏 " + PAYLOAD);
  await page.getByLabel("总预算（美元）").fill("10");
  await page.getByRole("button", { name: "新建" }).click();
  const box = page.getByRole("textbox", { name: "消息" });
  await box.waitFor();
  // 组词中的回车不发送，Shift+Enter 换行
  await box.fill("帮我做个加法练习");
  await box.evaluate((n) => n.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", isComposing: true })));
  assert.strictEqual(await page.locator(".msg.human").count(), 0);
  await box.press("Shift+Enter");
  await box.pressSequentially(PAYLOAD);
  await box.press("Enter");
  await page.locator(".msg.front", { hasText: "已经提出来了" }).waitFor();
  assert.strictEqual(await page.locator(".msg.human").count(), 1);
  assert((await page.locator(".msg.human").innerText()).includes(PAYLOAD));
  // 前台回复的排版：列表、粗体、代码，链接只剩文字
  const reply = page.locator(".msg.front").first();
  assert.strictEqual(await reply.locator("li").count(), 2);
  assert.strictEqual(await reply.locator("strong").innerText(), "加粗");
  assert.strictEqual(await reply.locator("code").first().innerText(), "add()");
  assert.strictEqual(await reply.locator("a").count(), 0);
  assert((await reply.innerText()).includes("链接\n"));  // 地址整个丢掉

  const card = page.locator("article.decide", { hasText: "待批准" });
  await card.waitFor();
  await card.getByText("起草时模型的问题").waitFor();
  assert((await card.innerText()).includes(PAYLOAD));
  assert(!await card.locator("pre").first().isVisible());  // 命令默认折叠
  await inert(page);
  await page.locator(".msg.front", { hasText: "请批准" }).waitFor();
  await shots(page, "1-chat", "chat");
  await shots(page, "2-approve", "panel");
  await page.locator('button[data-tab="chat"]').evaluate((n) => n.click());

  await card.getByRole("button", { name: "批准" }).click();
  const review = page.locator("article.decide", { hasText: "待判定" });
  await review.waitFor();
  await review.getByText("site/index.html").waitFor();
  await shots(page, "3-review", "panel");
  await page.locator('button[data-tab="chat"]').evaluate((n) => n.click());

  // 任务详情和产物
  await review.getByRole("link", { name: "任务 2" }).click();
  await page.getByRole("heading", { name: "时间线" }).waitFor();
  const detail = page.locator("article.decide");
  const row = detail.locator(".files li", { hasText: "onerror" });
  await row.getByRole("button", { name: "查看" }).click();
  await row.locator("pre").waitFor();
  assert((await row.locator("pre").innerText()).includes("<script>"));
  const image = detail.locator(".files li", { hasText: "dot.png" });
  await image.getByRole("button", { name: "查看" }).click();
  await image.locator("img").evaluate((n) => n.decode());
  const [download] = await Promise.all([page.waitForEvent("download"), row.getByRole("link", { name: "下载" }).click()]);
  assert((await download.path()).length);
  await inert(page);

  // 判定：不通过必须写意见
  await detail.getByRole("radio", { name: "不通过" }).check();
  await detail.getByRole("button", { name: "提交判定" }).click();
  await detail.getByRole("alert").filter({ hasText: "必须写意见" }).waitFor();
  await detail.getByRole("radio", { name: "通过", exact: true }).check();
  await shots(page, "4-task");
  await detail.getByRole("button", { name: "提交判定" }).click();
  await page.locator("h1 .badge", { hasText: "完成" }).waitFor();
  const text = await page.locator("#app").innerText();
  assert(!/\b(proposed|accepting|scheduler|verifier|submitted)\b/.test(text), text);

  await page.getByRole("link", { name: "回到 project" }).click();
  await page.getByRole("link", { name: "打开仪表盘" }).click();
  await page.locator(".tasks-table tbody tr", { hasText: "前台对话" }).waitFor();
  await page.getByRole("link", { name: "分列" }).click();
  await page.locator(".column", { hasText: "完成" }).waitFor();
  await shots(page, "5-board");
  await page.getByRole("link", { name: "回到 project" }).click();

  // 结束要二次确认
  await page.locator(".msg.system", { hasText: "完成了" }).waitFor();
  await page.getByRole("button", { name: "结束 project" }).click();
  await page.locator("dialog").getByRole("button", { name: "再想想" }).click();
  await need("idle");  // 等前台回完话
  await page.getByRole("button", { name: "结束 project" }).click();
  await page.locator("dialog").getByRole("button", { name: "结束", exact: true }).click();
  await page.locator(".project header .badge", { hasText: "已结束" }).waitFor();
  assert(await box.isDisabled());
  await page.getByRole("link", { name: "回到列表" }).click();
  await page.locator(".list li", { hasText: "小游戏" }).waitFor();
  await inert(page);
  await shots(page, "6-list");
  await page.getByRole("button", { name: "退出登录" }).click();
  await page.getByText("请在终端运行").waitFor();
}

async function stale(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/t/${TASK}`);
  const card = page.locator("article.decide");
  await card.getByText("第一版目标").first().waitFor();
  await need("bump");
  await card.locator(".stale").waitFor();
  assert(await card.getByRole("button", { name: "批准" }).isDisabled());
  assert((await card.innerText()).includes("第一版目标") && !(await card.innerText()).includes("第二版目标"));
  assert.strictEqual(errors.length, 0, errors.join("\n"));
  // 旧版本号内核也不认
  const status = await page.evaluate(async (id) => (await fetch(`/v1/tasks/${id}/approve`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ version: 2 }),
  })).status, TASK);
  assert.strictEqual(status, 409);
  errors.length = 0;
  await card.getByRole("button", { name: "查看新版本" }).click();
  await card.getByText("第二版目标").first().waitFor();
  assert.strictEqual(await card.locator(".stale").count(), 0);
  await card.getByRole("button", { name: "批准" }).click();
  await page.locator("h1 .badge", { hasText: /就绪|执行中/ }).waitFor();
}

async function preview(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/t/${TASK}`);
  await page.getByRole("button", { name: "打开网页预览" }).click();
  const element = page.locator(".preview iframe");
  assert.strictEqual(await element.getAttribute("sandbox"), "allow-scripts");
  const body = page.frameLocator(".preview iframe").locator("body");
  await body.locator("#done").waitFor();
  const found = JSON.parse(await body.locator("#done").innerText());
  assert.deepStrictEqual(found, {
    inline: true, module: true, own: "ok", cookie: "blocked", api: "failed", absolute: "failed",
    parent: "blocked", storage: "blocked",
  });
  assert.strictEqual(await page.evaluate(() => document.title), "agent-ensemble");
  // 换入口
  await page.getByLabel("入口页面").selectOption("site/other.html");
  await body.getByText("另一个页面").waitFor();
  await page.getByLabel("入口页面").selectOption("site/index.html");
  await body.locator("#done").waitFor();
  await element.scrollIntoViewIfNeeded();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/7-preview-desktop-light.png` });
  await page.setViewportSize(PHONE);
  await noSideScroll(page, "预览");
  // 预览页里故意做的事会在控制台报错；除此之外不能有别的
  const others = errors.filter((e) => !e.includes("/preview/") && !e.includes("/v1/tasks"));
  assert.deepStrictEqual(others, []);
  errors.length = 0;
}

/** 子任务的提问归前台、代答的显示、归人时才出卡片。 */
async function answers(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/p/${TASK}`);
  const asked = page.locator(".msg.question");
  await asked.getByText("任务 2 的提问").waitFor();
  assert((await asked.innerText()).includes(PAYLOAD));
  await page.locator(".panel .list li", { hasText: "任务 2" }).getByText("前台正在处理提问").waitFor();
  assert.strictEqual(await page.locator("article.decide", { hasText: "待答复" }).count(), 0);
  await inert(page);
  // 任务详情里归前台时也能直接答复，但不算“等你决定”
  await asked.getByRole("link", { name: "查看任务" }).click();
  await page.getByText("前台正在处理提问。你也可以").waitFor();
  await page.getByLabel("你的答复").waitFor();
  assert.strictEqual(await page.locator("article.decide").count(), 0);

  await need("front_answers");
  await page.locator("dl", { hasText: "前台代答，依据你说的：“分隔符用逗号" }).waitFor();
  await page.locator(".timeline li", { hasText: "前台代答" }).waitFor();
  await page.getByRole("link", { name: "回到 project" }).click();
  const answer = page.locator(".msg.answer");
  await answer.getByText("前台代答（任务 2）").waitFor();
  assert((await answer.innerText()).includes("依据你说的：“分隔符用逗号"));
  assert((await answer.innerText()).includes(PAYLOAD));
  await inert(page);
  await shots(page, "11-answered", "chat");

  await need("ask_again");  // 前台回复了却没代答，归人
  const card = page.locator("article.decide", { hasText: "待答复" });
  await card.waitFor();
  assert((await card.innerText()).includes("第二问"));
  await card.getByLabel("你的答复").fill("分号 " + PAYLOAD);
  await card.getByRole("button", { name: "发送答复" }).click();
  await page.locator(".msg.answer", { hasText: "你答复了任务 2" }).waitFor();
  await card.waitFor({ state: "detached" });
  await page.goto(`${BASE}/#/t/2`);
  await page.locator("dl", { hasText: "你答复的" }).waitFor();
  await inert(page);
}

async function dashboard(browser) {
  const page = await open(browser);
  const expected = JSON.parse(process.env.EXPECTED);
  await page.getByRole("link", { name: "仪表盘总览" }).click();
  const rows = page.locator(".tasks-table > tbody > tr:not(.models)");
  const row = (id) => page.locator(`.tasks-table tr[data-id="${id}"]`);
  await rows.first().waitFor();
  assert.strictEqual(await rows.count(), expected.rows);
  // 数字：有数据的按悬停的精确值核对，没有的写“暂无数据”
  const cells = (id) => row(id).locator("td");
  assert.strictEqual(await cells(expected.with).nth(3).locator(".num").getAttribute("title"), expected.input);
  assert.strictEqual(await cells(expected.with).nth(7).locator(".num").getAttribute("title"), expected.total);
  assert.strictEqual(await cells(expected.with).nth(4).innerText(), "2.00M");
  assert.strictEqual(await cells(expected.without).nth(7).innerText(), "暂无数据");
  assert.strictEqual(await page.locator("tfoot td").nth(5).locator(".num").getAttribute("title"), expected.sum);
  assert((await page.locator(".summary").innerText()).includes(`$${expected.spent} / $53.00`));
  assert((await row(expected.judging).innerText()).includes("程序项通过 2/2"));
  assert((await rows.filter({ hasText: "前台对话" }).count()) === 1);
  const text = await page.locator("main").innerText();
  assert(!/\b(proposed|accepting|running|waiting|done|failed|cancelled)\b/.test(text), text);
  await shots(page, "8-dashboard");

  // 展开型号、按花费降序、筛选
  await row(expected.with).getByRole("button", { name: "各型号" }).click();
  const detail = page.locator("tr.models:not([hidden])");
  assert((await detail.innerText()).includes("claude-haiku-5-5"));
  await shots(page, "9-dashboard-models");
  const head = page.getByRole("button", { name: "花费 / 预算" });
  await head.click();
  await head.click();
  const ids = () => rows.evaluateAll((all) => all.map((n) => Number(n.dataset.id)));
  assert.deepStrictEqual((await ids())[0], expected.richest);
  await page.getByLabel("筛选状态").selectOption("accepting");
  assert.strictEqual(await rows.count(), 2);
  await page.getByLabel("筛选状态").selectOption("");
  await head.focus();
  await page.setViewportSize({ width: 1280, height: 500 });
  await page.evaluate(() => window.scrollTo(0, 200));
  const before = { ids: await ids(), scroll: await page.evaluate(() => window.scrollY) };
  await need("spend");  // 花费变了，下次自动刷新应看到
  await row(expected.without).locator(`.num[title="$9.000000"]`).waitFor();
  const after = await ids();
  assert.strictEqual(after[0], expected.without);
  assert.deepStrictEqual(after.slice(1), before.ids.filter((i) => i !== expected.without));
  assert.strictEqual(await detail.count(), 1);
  assert.strictEqual(await page.evaluate(() => window.scrollY), before.scroll);
  assert.strictEqual(await page.evaluate(() => document.activeElement.textContent), "花费 / 预算");
  await page.setViewportSize(DESKTOP);

  // 页面在后台时不取数，回来立刻取
  let requests = 0;
  page.on("request", (r) => { if (r.url().endsWith("/v1/dashboard")) requests++; });
  const hide = (hidden) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
  await hide(true);
  await page.waitForTimeout(500);
  requests = 0;
  await page.waitForTimeout(3500);
  assert.strictEqual(requests, 0);
  await hide(false);
  await page.waitForTimeout(500);
  assert(requests >= 1);

  await page.getByRole("link", { name: "分列" }).click();
  await page.locator(".column").first().waitFor();
  await shots(page, "10-board");
  await page.getByRole("link", { name: "表格" }).click();
  await row(expected.judging).locator("td").nth(1).click();  // 点行进详情
  await page.getByRole("heading", { name: "时间线" }).waitFor();
  assert(page.url().endsWith(`#/t/${expected.judging}`));
  // 单个 project 的仪表盘
  await page.goto(`${BASE}/#/p/${expected.root}/dashboard`);
  await rows.first().waitFor();
  assert.strictEqual(await rows.count(), expected.rows - 1);
}

/** 批准前改由谁判：改类别、填规则、重新起草、旧卡片、判定带 model 项的任务。 */
async function kinds(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/t/${TASK}`);
  const card = page.locator("article.decide");
  const item = (name) => card.getByRole("group", { name });
  const pick = (name, kind) => item(name).getByRole("radio", { name: kind }).check();
  const picked = (name, kind) => item(name).getByRole("radio", { name: kind }).isChecked();
  const approve = card.getByRole("button", { name: "批准" });
  const save = card.getByRole("button", { name: "保存改动" });
  const rules = (name) => item(name).getByLabel("判定规则");
  const method = (name) => item(name).getByLabel("怎么用程序检查");

  await item("能运行").waitFor();
  assert(await picked("能运行", "程序") && await picked("好看", "你来判") && await picked("有依据", "模型按规则"));
  assert.strictEqual(await rules("有依据").inputValue(), PAYLOAD);  // 规则里的 HTML 只当文字
  assert(!await rules("好看").isVisible() && !await method("能运行").isVisible());
  assert(await approve.isVisible() && !await save.isVisible());
  await inert(page);

  await pick("好看", "模型按规则");
  assert(!await approve.isVisible() && await save.isVisible());
  await save.click();
  await card.getByRole("alert").filter({ hasText: "判定规则" }).waitFor();
  await rules("好看").fill("配色不超过三种 " + PAYLOAD);
  // 没保存的改动不会被修改意见冲掉
  await card.getByRole("button", { name: "要求修改" }).click();
  await card.getByLabel("修改意见").fill("别的意见");
  await card.getByRole("button", { name: "提交修改意见" }).click();
  await card.getByRole("alert").filter({ hasText: "有没保存的改动" }).waitFor();
  await card.getByRole("button", { name: "要求修改" }).click();
  await pick("能运行", "你来判");
  await item("能运行").getByText("不那么确定").waitFor();
  await pick("能运行", "程序");
  assert(!await item("能运行").getByText("不那么确定").isVisible());
  await shots(page, "12-kinds");
  await page.waitForTimeout(3500);  // 刷新过后填的还在
  assert.strictEqual(await rules("好看").inputValue(), "配色不超过三种 " + PAYLOAD);
  await save.click();
  await card.getByText("契约第 3 版").waitFor();
  assert(await approve.isVisible() && !await save.isVisible() && await picked("好看", "模型按规则"));
  // 改回原样就又能批准
  await pick("好看", "你来判");
  assert(!await approve.isVisible());
  await pick("好看", "模型按规则");
  assert(await approve.isVisible());

  // 又有改成程序的、又有别的：先存别的，重新起草没成要看得出
  await pick("好看", "程序");
  await item("好看").getByText("需要等几分钟").waitFor();
  await pick("有依据", "你来判");
  await save.click();
  await card.getByRole("alert").filter({ hasText: "怎么用程序检查" }).waitFor();
  await method("好看").fill("数一数样式表里的颜色");
  await need("hold_draft");
  await save.click();
  await card.getByRole("status").waitFor();
  await page.waitForTimeout(3500);  // 别的改动已经成了新版本，等起草时卡片不换
  assert.strictEqual(await card.locator(".stale").count(), 0);
  assert(await card.getByRole("status").isVisible() && await method("好看").isDisabled());
  await need("fail_draft");
  await card.getByRole("alert").filter({ hasText: "已保存为第 4 版" }).waitFor();
  const note = await card.getByRole("alert").innerText();
  assert(note.includes("“有依据”的改动已保存") && note.includes("“好看”改成程序检查还没有做成"), note);
  assert(await picked("有依据", "你来判") && await picked("好看", "程序"));
  assert.strictEqual(await method("好看").inputValue(), "数一数样式表里的颜色");
  assert(!await approve.isVisible());
  assert(errors.every((e) => e.includes("502")), errors.join("\n"));
  errors.length = 0;
  await need("good_draft");
  await save.click();
  await card.getByText("契约第 5 版").waitFor();
  assert(await picked("好看", "程序") && await approve.isVisible());
  assert.strictEqual(await card.getByRole("alert").count(), 0);

  // 旧版本的卡片不能保存改动
  await pick("有依据", "模型按规则");
  await rules("有依据").fill("旧卡片上填的");
  await need("bump");
  await card.locator(".stale").waitFor();
  assert(await save.isDisabled());
  assert.strictEqual(await rules("有依据").inputValue(), "旧卡片上填的");
  await rules("有依据").fill("再改一下");
  assert(await save.isDisabled() && !await approve.isVisible());
  await card.getByRole("button", { name: "查看新版本" }).click();
  await card.getByText("契约第 6 版").waitFor();
  await pick("有依据", "模型按规则");
  await rules("有依据").fill("摘录出现在原文里 " + PAYLOAD);
  await page.setViewportSize(PHONE);
  await noSideScroll(page, "改类别");
  await save.click();
  await card.getByText("契约第 7 版").waitFor();
  await approve.click();
  await page.locator("h1 .badge", { hasText: "就绪" }).waitFor();

  await need("deliver");
  await card.getByText("待判定").waitFor();
  assert((await card.innerText()).includes("模型先给意见，最后由你拍板"));
  await card.locator("summary", { hasText: "判定规则" }).click();
  assert((await card.innerText()).includes("摘录出现在原文里 " + PAYLOAD));
  await card.getByRole("heading", { name: "按规则判" }).last().waitFor();
  await noSideScroll(page, "判定");
  await inert(page);
  await shots(page, "13-judge-rules");
  await card.getByRole("radio", { name: "通过", exact: true }).check();
  await card.getByRole("button", { name: "提交判定" }).click();
  await page.locator("h1 .badge", { hasText: "完成" }).waitFor();
  const results = page.locator("article.card", { hasText: "第 1 次执行" });
  await results.getByRole("heading", { name: "按规则判" }).waitFor();
  await results.getByRole("heading", { name: "程序检查" }).waitFor();
  await inert(page);
}

/** 判定卡片上的模型意见：先是正在评判，晚到的意见不打断人正在做的判定；失败显示原因。 */
async function judge(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/t/${TASK}`);
  const card = page.locator("article.decide");
  const item = (name) => card.getByRole("group", { name });
  await item("有依据").getByText("正在评判").waitFor();
  assert((await item("有依据").innerText()).includes("模型意见，仅供参考"));
  assert.strictEqual(await card.locator("input:checked").count(), 0);
  await item("好看").getByRole("radio", { name: "通过", exact: true }).check();
  await card.getByLabel("意见（有不通过时必填").fill("写到一半");
  await shots(page, "14-judging");
  await need("opine");
  await item("有依据").getByText("建议通过").waitFor();
  // 不预先替人选，已经选的和写的还在
  assert.strictEqual(await card.locator("input:checked").count(), 1);
  assert.strictEqual(await card.getByLabel("意见（有不通过时必填").inputValue(), "写到一半");
  const backed = await item("有依据").innerText();
  assert(backed.includes("有出处 " + PAYLOAD) && backed.includes("型号：claude-opus-5-6"), backed);
  assert((await item("简短").innerText()).includes("不确定（摘录在产物里找不到，或者太短）"));
  assert((await card.innerText()).includes("顺便发现 " + PAYLOAD));
  assert((await card.innerText()).includes("模型在规则之外的发现（仅供参考，不影响判定）"));
  assert(!await item("简短").locator("pre").isVisible());  // 摘录点开看
  await item("简短").getByText("原文摘录（1 条）").click();
  await item("简短").getByText("（找不到）").waitFor();
  assert((await item("简短").locator("pre").innerText()).includes(PAYLOAD));
  await item("有依据").getByText("原文摘录（1 条）").click();
  assert.strictEqual(await item("有依据").locator("pre").innerText(), "<body>加载中");
  await page.waitForTimeout(3500);  // 刷新过后展开的还开着
  assert(await item("简短").locator("pre").isVisible());
  await inert(page);
  await shots(page, "15-opinions");

  for (const name of ["有依据", "简短"]) await item(name).getByRole("radio", { name: "通过", exact: true }).check();
  await card.getByRole("button", { name: "提交判定" }).click();
  await page.locator("h1 .badge", { hasText: "完成" }).waitFor();
  const history = page.locator("article.card", { hasText: "第 1 次执行" });
  await history.getByText("建议通过").waitFor();
  await page.locator(".timeline li", { hasText: "模型给出意见（仅供参考）" }).waitFor();
  await inert(page);

  await need("second");
  await page.goto(`${BASE}/#/t/2`);
  await page.setViewportSize(PHONE);
  await item("有依据").getByText("没有评判成，请直接判定").waitFor();
  assert((await item("有依据").innerText()).includes("两次提交都不合格"));
  assert.strictEqual(await card.locator("input:checked").count(), 0);
  await noSideScroll(page, "评判失败");
  await shots(page, "16-judge-failed");
}

/** 长规则、长目标、长清单默认收起；点开看得到全文，轮询后仍开着。 */
async function long(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/t/${TASK}`);
  const card = page.locator("article.decide");
  const fold = (title) => card.locator("details", { has: page.locator("summary", { hasText: title }) });
  const text = async () => card.innerText();
  const titles = ["完整目标", "约束（11 条）", "假设（4 条）"];

  await fold("完整目标").waitFor();
  assert.strictEqual(await card.locator("details[open]").count(), 0);
  let shown = await text();
  assert(shown.includes("开头" + "长".repeat(198) + "……") && !shown.includes("目标结尾"), shown);
  assert(!shown.includes("约束第 1 条") && !shown.includes("假设第 1 条"));
  // 短的照旧，警告不收起
  assert(shown.includes("不做第 3 条") && shown.includes("检查时会联网"));
  for (const title of titles) await fold(title).locator("summary").click();
  await page.waitForTimeout(3500);
  assert.strictEqual(await card.locator("details[open]").count(), titles.length);
  shown = await text();
  assert(shown.includes("目标结尾") && shown.includes("约束第 11 条") && shown.includes("假设第 4 条"), shown);
  await page.setViewportSize(PHONE);
  await noSideScroll(page, "长契约");
  await shots(page, "17-long");
  await page.setViewportSize(PHONE);

  await card.getByRole("button", { name: "批准" }).click();
  await page.locator("h1 .badge", { hasText: "就绪" }).waitFor();
  await need("deliver");
  await card.getByText("待判定").waitFor();
  const rules = fold("判定规则");
  assert(!(await text()).includes("规则结尾"));
  await rules.locator("summary").click();
  await page.waitForTimeout(3500);
  assert((await rules.innerText()).includes("规则结尾"));
  await noSideScroll(page, "长规则");
  // 任务详情里的契约同样收起
  const contract = page.locator("section", { has: page.getByRole("heading", { name: "契约" }) });
  await contract.locator("summary", { hasText: "判定规则" }).waitFor();
  assert.strictEqual(await contract.locator("details[open]").count(), 0);
  await contract.locator("summary", { hasText: "约束（11 条）" }).click();
  await page.waitForTimeout(3500);
  assert((await contract.innerText()).includes("约束第 11 条"));
}

/** 整份计划：顺序和提醒、起草没好不能批准、展开状态和版本变化、一次批准、前置失败后停住和取消。 */
async function plan(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/p/${TASK}`);
  const card = page.locator("article.plan");
  const row = (id) => card.locator(`li[data-task="${id}"]`);
  const approve = card.getByRole("button", { name: "全部批准并开始（3 个）" });
  await card.getByRole("heading", { name: "一份计划，3 个任务" }).waitFor();
  assert.strictEqual(await page.locator("article.decide").count(), 1);  // 不再逐张批准
  assert.deepStrictEqual(await card.locator("li[data-task]").evaluateAll((all) => all.map((n) => n.dataset.task)),
    ["2", "3", "4"]);
  assert((await card.innerText()).includes("合计预算 $3.00，批准后 project 还剩 $7.00 没有占用"));
  await row(2).getByText("可以马上开始").waitFor();
  await row(4).getByText("等任务 2、3 通过后开始").waitFor();
  await row(4).getByText("起草中").waitFor();
  assert(await approve.isDisabled());
  await need("fail_draft");
  await row(4).getByText("起草失败", { exact: true }).waitFor();
  await row(4).getByText("标准没有起草成：模型服务不可用").waitFor();
  assert(await approve.isDisabled());
  await need("draft");
  await row(4).getByText("可以批准").waitFor();
  assert(await approve.isEnabled());
  assert((await row(4).innerText()).includes("补了 2 条假设"));
  assert((await row(4).innerText()).includes("起草时的问题：结论主要给谁看？") === false);
  assert((await row(3).innerText()).includes("没有程序检查"));
  assert((await row(2).innerText()).includes("由谁判：程序 1 条、你 1 条"));
  assert(!await card.getByText("没有任务负责检查").isVisible());  // 任务 4 依赖其余全部
  if (SHOTS) {
    for (const [device, viewport] of [["desktop", { width: 1280, height: 1100 }], ["phone", { width: 390, height: 1300 }]]) {
      await page.setViewportSize(viewport);
      if (device === "phone") await page.locator('button[data-tab="panel"]').click();
      await card.screenshot({ path: `${SHOTS}/plan-${device}.png` });
    }
    await page.locator('button[data-tab="chat"]').evaluate((n) => n.click());
    await page.setViewportSize(DESKTOP);
  }

  // 展开改由谁判，刷新过后还开着、填的还在
  await row(2).getByText("完整标准和修改").click();
  const first = row(2).locator("article.decide");
  assert(!await first.getByRole("button", { name: "批准", exact: true }).isVisible());
  await first.getByRole("button", { name: "要求修改" }).waitFor();
  await first.getByRole("button", { name: "取消任务" }).waitFor();
  await row(3).getByText("完整标准和修改").click();
  const second = row(3).locator("article.decide");
  await second.getByRole("group", { name: "理由分类有原话支撑" }).getByRole("radio", { name: "你来判" }).check();
  await page.waitForTimeout(4500);
  assert(await first.isVisible() && await second.getByRole("button", { name: "保存改动" }).isVisible());
  await approve.click();
  await card.getByRole("alert").filter({ hasText: "任务 3 的“由谁判”有没保存的改动" }).waitFor();

  // 版本变了：该行提示，看过才算；别的行正在改的不受影响
  await need("bump");
  await row(2).getByText("标准已更新，请重新看").waitFor();
  assert(await approve.isDisabled());
  await row(2).locator(".stale").waitFor();
  assert(await second.getByRole("group", { name: "理由分类有原话支撑" }).getByRole("radio", { name: "你来判" }).isChecked());
  await row(2).getByRole("button", { name: "看过了" }).click();
  await first.locator(".contract").getByText("补上 2026 年下半年").waitFor();
  assert.strictEqual(await row(2).locator(".stale").count(), 0);
  await second.getByRole("group", { name: "理由分类有原话支撑" }).getByRole("radio", { name: "模型按规则" }).check();
  assert(await approve.isEnabled());
  await row(4).getByText("前置任务的标准后来改过").waitFor();
  await row(4).getByRole("button", { name: "重新起草" }).click();
  await row(4).getByText("标准已更新，请重新看").waitFor();
  await row(4).getByText("起草时的问题：结论主要给谁看？").waitFor();
  assert.strictEqual(await row(4).getByText("前置任务的标准后来改过").count(), 0);
  assert(await approve.isDisabled());
  await row(4).getByText("完整标准和修改").click();  // 重新展开也算看过
  await row(4).locator("article.decide").waitFor();
  await row(4).getByText("标准已更新").waitFor({ state: "hidden" });
  await approve.waitFor();
  assert(await approve.isEnabled());
  await page.setViewportSize(PHONE);
  await page.locator('button[data-tab="panel"]').click();
  await noSideScroll(page, "计划卡片");
  await page.setViewportSize(DESKTOP);

  await approve.click();
  const dialog = page.locator("dialog");
  const asked = await dialog.innerText();
  assert(asked.includes("批准这 3 个任务") && asked.includes("$3.00") && /还有 \d+ 条提醒没处理/.test(asked), asked);
  await dialog.getByRole("button", { name: "批准并开始" }).click();
  await card.waitFor({ state: "detached" });
  await page.locator(".panel .list li", { hasText: "任务 4 ·" }).getByText("等任务 2、3 验收通过").waitFor();

  await need("fail_a");
  const stuck = page.locator("article.decide", { hasText: "任务 2 失败，任务 4 停住了" });
  await stuck.getByRole("button", { name: "重开任务" }).waitFor();
  await stuck.getByRole("button", { name: "取消任务" }).click();
  assert((await dialog.innerText()).includes("依赖它的任务 4 会一起取消"));
  await dialog.getByRole("button", { name: "再想想" }).click();
  // 任务详情里同样给出决定和前后关系
  await stuck.getByRole("link", { name: "任务 2", exact: true }).click();
  await page.locator(".page.detail").getByText("后续：任务 4").waitFor();
  await page.locator("article.decide", { hasText: "停住了" }).waitFor();
  await page.goto(`${BASE}/#/p/${TASK}/dashboard`);
  await page.locator('tr[data-id="4"] td[data-label="前置"]', { hasText: "2、3" }).waitFor();
  assert.strictEqual(await page.locator('tr[data-id="2"] td[data-label="前置"]').innerText(), "—");
  await page.setViewportSize(PHONE);
  await noSideScroll(page, "仪表盘");
  await page.getByRole("link", { name: "分列" }).click();
  await page.locator(".column li", { hasText: "前置：2、3" }).waitFor();
  await noSideScroll(page, "分列");
  await page.setViewportSize(DESKTOP);
  await page.goto(`${BASE}/#/p/${TASK}`);
  await stuck.getByRole("button", { name: "取消任务" }).click();
  await dialog.getByRole("button", { name: "取消任务" }).click();
  await stuck.waitFor({ state: "detached" });
  await page.locator(".panel .list li", { hasText: "任务 4 ·" }).getByText("已取消").waitFor();
  await inert(page);
}

/** 单张卡片和计划卡片互换时正在填的不丢；有一个任务的检查是空的，错误标到那一行，一个都不批准。 */
async function vacuous(browser) {
  const page = await open(browser);
  await page.goto(`${BASE}/#/p/${TASK}`);
  const card = page.locator("article.plan");
  const note = page.getByLabel("修改意见");
  await page.getByRole("button", { name: "要求修改" }).click();
  await note.fill("先别急，我还在写");
  await need("more");
  await card.locator('li[data-task="2"] details[open]').waitFor();
  assert.strictEqual(await card.locator('li[data-task="2"]').getByLabel("修改意见").inputValue(), "先别急，我还在写");
  await card.getByText("没有任务负责检查合起来的结果。").waitFor();
  await card.getByRole("button", { name: "全部批准并开始（3 个）" }).click();
  await page.locator("dialog").getByRole("button", { name: "批准并开始" }).click();
  const marked = card.locator('li[data-task="3"] .failed-approval');
  await marked.waitFor();
  assert((await marked.innerText()).includes("在没有任何产物时也能通过"));
  await card.locator(":scope > .error", { hasText: "任务 3：没有批准" }).waitFor();
  assert.strictEqual(await card.locator(".failed-approval:not([hidden])").count(), 1);
  await card.getByText("没有任务负责检查合起来的结果。").waitFor();
  await inert(page);
  await page.setViewportSize(PHONE);
  await page.locator('button[data-tab="panel"]').click();
  await noSideScroll(page, "批准失败");
  assert(errors.every((e) => e.includes("409")), errors.join("\n"));
  errors.length = 0;
  await page.setViewportSize(DESKTOP);
  await need("fewer");
  await card.waitFor({ state: "detached" });
  assert.strictEqual(await note.inputValue(), "先别急，我还在写");
  await page.getByRole("button", { name: "批准", exact: true }).waitFor();
}

(async () => {
  const browser = await chromium.launch();
  try {
    await { flow, stale, preview, answers, dashboard, kinds, judge, long, plan, vacuous }[SCENARIO](browser);
    assert.deepStrictEqual(errors, []);
  } finally {
    await browser.close();
    process.stdin.destroy();
  }
})().catch((e) => { console.error(e, errors); process.exit(1); });
