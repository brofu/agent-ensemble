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

(async () => {
  const browser = await chromium.launch();
  try {
    await { flow, stale, preview, answers, dashboard }[SCENARIO](browser);
    assert.deepStrictEqual(errors, []);
  } finally {
    await browser.close();
    process.stdin.destroy();
  }
})().catch((e) => { console.error(e, errors); process.exit(1); });
