"""命令行工具 ens。"""

import argparse
import difflib
import hashlib
import json
import logging
import os
import posixpath
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import project
from .kernel import contract as contracts
from .kernel.profiles import TIERS

MAX_USAGE = 2.0

STATE_NAMES = {
    "proposed": "提议", "ready": "就绪", "running": "执行中", "accepting": "待验收",
    "waiting": "等待决定", "done": "完成", "failed": "失败", "cancelled": "已取消",
}
OUTCOME_NAMES = {None: "未结束", "submitted": "已交付", "failed": "失败", "cancelled": "已取消",
                 "released": "已释放"}
HOST, PORT = "127.0.0.1", 8700
PROBE_WAIT = 1800  # 批准和重开要等内核试跑完验收项
DRAFT_WAIT = 1300  # 起草最多调两次模型，每次 600 秒
UPLOAD_WAIT = 300
OUTPUT_LINES = 10
MOCK_NOTE = "mock：模型是假的，花费是模拟的"
SUBSCRIPTION_NOTE = "订阅模式（实验，仅限本人）：消耗订阅额度，花费是按 API 价格折算的模拟值"


def home() -> Path:
    return Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))


def port() -> int:
    return int(os.environ.get("ENS_KERNEL_PORT", PORT))


def mode() -> str:
    try:
        return (home() / "mode").read_text().strip()
    except FileNotFoundError:
        return "real"


def is_mock() -> bool:
    return mode() == "mock"


def note_mode() -> None:
    if note := {"mock": MOCK_NOTE, "subscription": SUBSCRIPTION_NOTE}.get(mode()):
        print(note, flush=True)


def dollars(text: str) -> int:
    try:
        micros = Decimal(text) * 1_000_000
    except InvalidOperation:
        raise argparse.ArgumentTypeError("预算必须是数字") from None
    if not micros.is_finite() or micros <= 0 or micros != micros.to_integral_value():
        raise argparse.ArgumentTypeError("预算必须大于 0，最多 6 位小数")
    return int(micros)


def task_id(text: str) -> int:
    digits = text.removeprefix("T").removeprefix("t")
    if not digits.isascii() or not digits.isdigit():
        raise argparse.ArgumentTypeError("任务编号形如 T1")
    return int(digits)


def call(method: str, path: str, body: Any = None, timeout: float = 30, raw: bool = False) -> Any:
    """body 是 bytes 时原样发送；raw 时返回内容不按 JSON 解析。"""
    try:
        token = (home() / "token").read_text().strip()
    except FileNotFoundError:
        sys.exit("还没有启动过内核。请先运行：ens up（开发时用 ens serve）")
    url = os.environ.get("ENS_URL", f"http://{HOST}:{port()}")
    request = urllib.request.Request(
        url + path, method=method,
        data=body if body is None or isinstance(body, bytes) else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/x-tar" if isinstance(body, bytes) else "application/json"})
    # 内核在本机，不走系统代理，免得凭证外泄
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read() if raw else json.load(response)
    except urllib.error.HTTPError as e:
        try:
            message = json.load(e)["error"]
        except (ValueError, KeyError, TypeError):
            message = f"内核返回错误 {e.code}"
        sys.exit(f"失败：{clean(str(message))}")
    except urllib.error.URLError as e:
        sys.exit(f"连不上内核（{e.reason}）。请先运行：ens up（开发时用 ens serve）")


def money(micros: int) -> str:
    return f"${micros / 1_000_000:.2f}"


def line(t: dict[str, Any]) -> str:
    reason = f"（{t['reason']}）" if t["reason"] else ""
    goal = clean(t["contract"]["goal"].strip().splitlines()[0][:50])
    return (f"T{t['id']}  {STATE_NAMES[t['state']]}{reason}  花费 ${t['spent_micros'] / 1_000_000:.4f} / 预算 {money(t['budget_micros'])}"
            f"  尝试 {t['attempts_used']}/{t['max_attempts']}  {goal}")


def needed(t: dict[str, Any]) -> str:
    """前置任务一行，没有则为空。"""
    if not t.get("needs"):
        return ""
    found = "，".join(f"T{n['task_id']}（{clean(n['alias'])}，{STATE_NAMES[n['state']]}）" for n in t["needs"])
    stale = "\n    前置任务的标准在本任务起草后改过，可能对不上" if t.get("stale_contract") else ""
    return f"\n    前置任务：{found}{stale}"


def size(n: int) -> str:
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KiB" if n < 1 << 20 else f"{n / (1 << 20):.1f} MiB"


def local(path: str) -> Path:
    """记录里是内核那边的路径；内核在容器里时换成本机 ENS_HOME 下的。"""
    return Path(path) if Path(path).exists() else home() / "artifacts" / Path(path).name


def show_delivery(run_id: int, delivery: dict[str, Any]) -> None:
    print(f"    自述：{indent(delivery.get('summary', ''))}")
    for issue in delivery.get("known_issues", []):
        print(f"    遗留问题：{indent(issue)}")
    for a in delivery.get("artifacts", []):
        skipped = a["skipped"]["total"]
        print(f"    产物 {clean(a['path'])} -> {home() / 'artifacts' / f'run-{run_id}' / a['file']}"
              f"（{size(a['size'])}，sha256 {a['sha256'][:12]}" + (f"，跳过 {skipped} 项" if skipped else "") + "）")


def clean(text: str) -> str:
    """来自沙箱和模型的文字：去掉控制字符，免得操纵终端。"""
    return "".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in text)


def indent(text: str) -> str:
    """过 clean() 并缩进续行，免得模型的文字冒充别的行。"""
    return clean(text).replace("\n", "\n      ")


def acceptance(t: dict[str, Any], run_id: int) -> tuple[dict, dict, dict, str]:
    """某次 Run 的验收记录：结果、程序项证据、描述、人的意见。"""
    results: dict[str, bool] = {}
    evidence: dict[str, dict] = {}
    items: dict[str, str] = {}
    comment = ""
    for e in t["events"]:
        if e["run_id"] == run_id and "results" in e["data"]:
            results.update(e["data"]["results"])
            evidence.update(e["data"].get("evidence") or {})
            items.update(e["data"].get("items", {}))
            comment = e["data"].get("comment") or comment
    return results, evidence, items, comment


def show_acceptance(t: dict[str, Any], run_id: int) -> None:
    results, evidence, items, comment = acceptance(t, run_id)
    kinds = {k: v for e in t["events"] if e["run_id"] == run_id for k, v in e["data"].get("kinds", {}).items()}
    for id, ok in results.items():
        mark = "（按规则判）" if kinds.get(id) == "model" else ""
        print(f"    验收 [{clean(id)}] {'通过' if ok else '不通过'}  {mark}{clean(items.get(id, ''))}")
        if ok or not (e := evidence.get(id)):
            continue
        if "exit_code" in e:
            print(f"      退出码 {e['exit_code']}" + ("，超时" if e["timed_out"] else ""))
        for name, label in (("note", "说明"), ("stdout", "输出"), ("stderr", "错误输出")):
            for text in clean(e.get(name, "")).splitlines()[-OUTPUT_LINES:]:
                print(f"      {label}| {text[-300:]}")
    if comment:
        print(f"    人的意见：{clean(comment)}")


def judging(t: dict[str, Any]) -> tuple[int, list[dict]] | None:
    """在等人判定时返回 Run 编号和人工项。"""
    if t["state"] != "accepting" or not t["runs"]:
        return None
    run_id = t["runs"][-1]["id"]
    if not any(e["kind"] == "checked" and e["run_id"] == run_id for e in t["events"]):
        return None
    return run_id, contracts.judged(t["contract"])


VERDICT_NAMES = {"pass": "建议通过", "fail": "建议不通过", "unsure": "不确定"}


def opinion_lines(judged: dict | None, failed: str, id: str) -> list[str]:
    """模型对一项的意见。内容来自模型，过 clean()。"""
    if not judged:
        return [f"模型评判没有做成，请直接判定：{clean(failed)}" if failed else "模型意见：正在评判（可以不等，直接判定）"]
    opinion = judged["opinions"][id]
    rows = [f"模型意见（仅供参考，{clean(judged['model'])}）：{VERDICT_NAMES[opinion['verdict']]}"
            + (f"（{opinion['note']}）" if opinion.get("note") else ""),
            f"  理由：{indent(opinion['reason'])}"]
    return rows + [f"  摘录 {clean(e['path'])}{'' if e['found'] else '（找不到）'}：{indent(e['quote'])}"
                   for e in opinion["evidence"]]


def show_to_judge(t: dict[str, Any], run_id: int, items: list[dict]) -> None:
    events = {e["kind"]: e["data"] for e in t["events"] if e["run_id"] == run_id}
    judged, failed = events.get("judged"), events.get("judge_failed", {}).get("error", "")
    for item in items:
        mark = "（按规则判）" if item["kind"] == "model" else ""
        print(f"    待你判定 [{clean(item['id'])}] {clean(item['description'])}{mark}")
        if mark:
            print("      规则：" + clean(item["rules"]).replace("\n", "\n        "))
            for row in opinion_lines(judged, failed, item["id"]):
                print(f"      {row}")
    if judged and judged["notes"]:
        print(f"    模型在规则之外的发现（仅供参考，不影响判定）：{indent(judged['notes'])}")


def contract_lines(c: dict[str, Any], files: bool = False) -> list[str]:
    """给人看的契约。内容可能来自模型：过 clean()，续行缩进，免得冒充别的行。"""
    rows = [f"目标：{c['goal']}"]
    for key, label in (("non_goals", "不做"), ("constraints", "约束"), ("assumptions", "假设")):
        rows += [f"{label}：{text}" for text in c.get(key, [])]
    for item in c.get("acceptance", []):
        if item["kind"] == "program":
            check = f"  $ {item['command']}"
        elif item["kind"] == "model":
            check = f"  （按规则判：模型先给意见，最后由你拍板）\n规则：{item['rules']}"
        else:
            check = "  （由你判断）"
        mark = "（回归）" if item.get("regression") else ""
        rows.append(f"验收 [{item['id']}] {mark}{item['description']}{check}")
    if not c.get("acceptance"):
        rows.append("验收：还没有，批准前必须补上")
    if c.get("check_network"):
        rows.append("注意：检查时会联网，结果可能随时间变化")
    lines = [line for row in rows for line in ("  " + clean(row).replace("\n", "\n    ")).split("\n")]
    for path, text in c.get("check_files", {}).items():
        lines.append(f"  检查文件 {path}（{size(len(text.encode()))}）")
        if files:  # 批准的人要看到内容
            lines += [f"    | {row}" for row in clean(text).splitlines()]
    return lines


def show_contract(t: dict[str, Any], *, files: bool = False) -> None:
    print(f"契约第 {t['contract_version']} 版", *contract_lines(t["contract"], files), sep="\n")


def answered(q: dict[str, Any], state: str) -> str:
    if q["answer"] is None:
        return "前台正在处理（也可以用 ens answer 直接答复）" if state == "waiting" and q["with"] == "front" else "等待你答复"
    if q["answered_by"] != "front":
        return q["answer"]
    basis = f"，依据你说的：{q['basis']['text'][:200]}" if q["basis"] else ""
    return f"{q['answer']}\n（前台代答{basis}）"


def show(t: dict[str, Any]) -> None:
    print(line(t) + needed(t))
    if t.get("waiting_for"):
        print(f"  正在等：{t['waiting_for']}")
    print(f"  档位：主模型 {t['lead_tier']}，干活模型 {t['worker_tier']}")
    if record := t.get("input"):
        print(f"  带入的项目：{record['files']} 个文件，{size(record['size'])}，sha256 {record['sha256'][:12]}")
    show_contract(t)
    for q in t["questions"]:
        print(f"  提问：{indent(q['question'])}\n  答复：{indent(answered(q, t['state']))}")
    for r in t["runs"]:
        reason = f"（{r['reason']}）" if r["reason"] else ""
        print(f"  Run {r['id']}：主模型 {r['lead_model']}，干活模型 {r['worker_model']}，"
              f"结果 {OUTCOME_NAMES[r['outcome']]}{reason}")
        if r["delivery"]:
            show_delivery(r["id"], r["delivery"])
        for e in t["events"]:
            if e["kind"] == "partial" and e["run_id"] == r["id"]:
                print(f"    未完成的产物：{local(e['data']['path'])}" if "path" in e["data"]
                      else f"    未完成的产物没能保存：{e['data']['error']}")
        show_acceptance(t, r["id"])
    if waiting := judging(t):
        show_to_judge(t, *waiting)
        print(f"  判定：ens accept T{t['id']}，或 ens reject T{t['id']} \"意见\"")
    diff_hint(t)
    print("历史")
    for e in t["events"]:
        if e["kind"] == "partial":
            continue
        if e["kind"] == "contract":
            what = f"契约改为第 {e['data']['version']} 版"
            if changes := e["data"].get("changes"):
                what += "（改由谁判：" + "，".join(
                    f"{clean(i)} {c['from']} -> {c['to']}" for i, c in changes.items()) + "）"
        elif e["kind"] == "input":
            what = f"带入项目（{e['data']['files']} 个文件，sha256 {e['data']['sha256'][:12]}）"
        elif e["kind"] == "checked":
            what = f"Run {e['run_id']} 的程序项验收完，等人判定"
        elif e["kind"] == "judging":
            what = f"Run {e['run_id']} 开始模型评判"
        elif e["kind"] == "judged":
            what = f"模型对 Run {e['run_id']} 给出意见（仅供参考）：" + "，".join(
                f"{clean(i)} {VERDICT_NAMES[o['verdict']]}" for i, o in e["data"]["opinions"].items())
        elif e["kind"] == "judge_failed":
            what = f"Run {e['run_id']} 没有评判成，请直接判定：{clean(e['data']['error'])[:300]}"
        elif e["kind"] == "reviewed":
            verdict = "通过" if all(e["data"]["results"].values()) else "不通过"
            what = f"人判定 Run {e['run_id']} {verdict}"
        elif e["kind"] == "draft_failed":
            what = f"契约起草失败：{clean(e['data']['error'])[:300]}"
        elif e["kind"] == "redraft":
            what = f"要求重新起草：{clean(e['data']['feedback'])[:200]}"
        elif e["kind"] == "budget":
            what = f"总预算改为 {money(e['data']['budget_micros'])}"
        elif e["kind"] == "released":
            what = f"释放 Run {e['run_id']}：{e['data']['detail'][:200]}"
        else:
            old = f"{STATE_NAMES[e['from_state']]} -> " if e["from_state"] else ""
            why = f"（{e['data']['reason']}）" if e["data"].get("reason") else ""
            what = f"{old}{STATE_NAMES[e['to_state']]}{why}"
            if e["data"].get("by") == "front":
                what += "（前台代答）"
            if detail := e["data"].get("detail"):
                what += f"：{detail[:200]}"
        print(f"  {e['at'][:19].replace('T', ' ')} UTC  {e['actor']:<9} {what}")


def diff_hint(t: dict[str, Any]) -> None:
    if t.get("input") and any(r["outcome"] == "submitted" for r in t["runs"]):
        print(f"  查看改动：ens diff T{t['id']}；导出补丁：ens diff T{t['id']} --output T{t['id']}.patch"
              "（应用前先看改动）")


def read_contract(path: str) -> Any:
    try:
        return json.loads(sys.stdin.read() if path == "-" else Path(path).read_text("utf-8"))
    except (OSError, ValueError) as e:
        sys.exit(f"读不了契约文件：{e}")


def serve(_: argparse.Namespace) -> None:
    from aiohttp import web

    from .kernel.dispatcher import Config, Dispatcher
    from .kernel.kernel import Kernel
    from .kernel.server import make_app
    from .kernel.store import SchemaMismatch
    from .tokens import load_or_create

    token = load_or_create(home() / "token")
    try:
        kernel = Kernel(home() / "kernel.db")
    except SchemaMismatch as e:
        sys.exit(f"启动失败：{e}。请把旧库移走，或用 ENS_HOME 指定新目录")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    hosts = [h.strip() for h in os.environ.get("ENS_LISTEN", HOST).split(",") if h.strip()] or [HOST]
    app = make_app(kernel, token, Dispatcher(kernel, Config.from_env(home())))
    started = "、".join(f"http://{h}:{port()}" for h in hosts)
    web.run_app(app, host=hosts, port=port(), shutdown_timeout=5,
                print=lambda _: print(f"内核已启动：{started}", flush=True))


def up(a: argparse.Namespace) -> None:
    from . import deploy

    if a.max_usage is not None and not a.subscription:
        sys.exit("--max-usage 只用于 --subscription")
    deploy.up(a.key, a.mock, a.subscription, MAX_USAGE if a.max_usage is None else a.max_usage)


def down(_: argparse.Namespace) -> None:
    from . import deploy

    deploy.down()


def open_web(a: argparse.Namespace) -> None:
    """用本机凭证换一次性登录链接。登录码放在 # 后面，不会进访问日志。"""
    code = call("POST", "/v1/login", {})["code"]
    url = f"{os.environ.get('ENS_URL', f'http://{HOST}:{port()}').rstrip('/')}/login#{code}"
    print(f"在浏览器里打开（60 秒内有效，只能用一次）：\n{url}", flush=True)
    if not a.no_open:
        try:
            webbrowser.open(url)
        except (webbrowser.Error, OSError):
            pass


def percent(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError("须大于 0 且不超过 100")
    return value


def show_usage() -> None:
    u = call("GET", "/v1/usage")
    if u["windows"]:
        rises = "，".join(f"{clean(name)} 窗口 +{rise:.2f}" for name, rise in u["windows"].items())
        print(f"订阅用量自启动以来（百分点，上限 {u['max']:g}）：{rises}")
    else:
        print(f"订阅用量涨幅：未知（上游响应里还没有用量数据；上限 {u['max']:g} 个百分点）")
    if u["paused"]:
        print(clean(u["paused"]))


def tiers(a: argparse.Namespace) -> dict[str, str]:
    """只带上用户指定了的档位。"""
    return {k: v for k, v in (("lead_tier", a.lead), ("worker_tier", a.worker)) if v}


def new(a: argparse.Namespace) -> None:
    note_mode()
    packed = read_project(a) if a.input is not None else None  # 打包不成就不建任务
    if a.context and packed is None:
        sys.exit("--context 只能和 --input 一起用")
    t = call("POST", "/v1/tasks", {
        "goal": a.goal, "budget_micros": a.budget, "profile": a.profile,
        "max_attempts": a.attempts, "timeout_s": a.timeout * 60, **tiers(a)})
    if packed:
        query = urllib.parse.urlencode([("context", c) for c in a.context])
        try:
            t = call("PUT", f"/v1/tasks/{t['id']}/input?{query}", packed, UPLOAD_WAIT)
        except SystemExit:
            call("POST", f"/v1/tasks/{t['id']}/cancel", {})
            print(f"项目没有传上去，T{t['id']} 已取消", file=sys.stderr)
            raise
    show(t)
    print(f"可以让模型起草契约：ens draft T{t['id']}")


def read_project(a: argparse.Namespace) -> bytes:
    """打包要带入的目录，上传前说清楚带了什么。"""
    try:
        data, info = project.pack(a.input, exclude=home())
    except (OSError, ValueError, tarfile.TarError) as e:
        sys.exit(f"带不了项目：{clean(str(e))}")
    a.context = list(dict.fromkeys(posixpath.normpath(c) for c in a.context))
    if missing := [c for c in a.context if c not in info["files"]]:
        sys.exit("带入的文件里没有 --context 指定的：" + clean("、".join(missing)) + "（用相对 --input 目录的路径）")
    changes = {None: "不是 git 仓库，目录里的文件全部带上", True: "含未提交的改动", False: "没有未提交的改动"}
    print(f"带入 {len(info['files'])} 个文件，{size(info['size'])}；{changes[info['dirty']]}")
    for key, label in (("secrets", "文件名像凭证，没有带上"), ("special", "不是普通文件或链接，已跳过")):
        if names := info[key]:
            print(f"{label}：{clean('、'.join(names[:50]))}" + (f" 等 {len(names)} 个" if len(names) > 50 else ""))
    if not is_mock():
        print("起草和执行时，这些内容会发给模型（Anthropic API）。", flush=True)
    return data


def draft(a: argparse.Namespace) -> None:
    note_mode()
    old = call("GET", f"/v1/tasks/{a.id}")
    print(f"正在请 {TIERS[old['lead_tier']]} 起草（可能要几分钟）……", flush=True)
    body = {"version": old["contract_version"], "feedback": a.feedback}
    t = call("POST", f"/v1/tasks/{a.id}/draft", body, DRAFT_WAIT)
    show_contract(t, files=True)
    if old["contract"]["acceptance"]:  # 首次起草没有可比的上一版
        print(f"\n相比第 {old['contract_version']} 版的变化：")
        diff = list(difflib.unified_diff(
            contract_lines(old["contract"], True), contract_lines(t["contract"], True),
            f"第 {old['contract_version']} 版", f"第 {t['contract_version']} 版", lineterm=""))
        print(*diff or ["（没有变化）"], sep="\n")
    if t["questions"]:
        print("\n模型的问题（要回答就写进修改意见）：")
        for q in t["questions"]:
            print("  - " + clean(q).replace("\n", "\n    "))
    print(f"\n起草的花费记在任务上：已入账 ${t['spent_micros'] / 1_000_000:.4f} / 预算 {money(t['budget_micros'])}"
          f"（入账有延迟，稍后用 ens status T{a.id} 查看）")
    print(f"下一步：ens draft T{a.id} \"修改意见\" 再起草；"
          f"ens contract T{a.id} > 文件，改好后 ens contract T{a.id} --set 文件；或 ens approve T{a.id}")


def readable_json(value: Any) -> str:
    """不可见字符写成 \\u 转义：内容不变，也操纵不了终端。"""
    text = json.dumps(value, ensure_ascii=False, indent=2)
    return "".join(c if c.isprintable() or c == "\n" else json.dumps(c)[1:-1] for c in text)


def contract(a: argparse.Namespace) -> None:
    if a.set:
        show_contract(call("PUT", f"/v1/tasks/{a.id}/contract", {"contract": read_contract(a.set)}))
    else:
        print(readable_json(call("GET", f"/v1/tasks/{a.id}")["contract"]))


def approve(a: argparse.Namespace) -> None:
    t = call("GET", f"/v1/tasks/{a.id}")
    show_contract(t, files=True)
    print(f"  预算：{money(t['budget_micros'])}")
    if not a.yes:
        try:
            confirmed = input("批准后契约冻结。确认批准？[y/N] ").strip().lower() == "y"
        except EOFError:
            confirmed = False
        if not confirmed:
            sys.exit("没有批准")
    print("正在试跑验收项……", flush=True)
    body = {"version": t["contract_version"]}
    print(line(call("POST", f"/v1/tasks/{a.id}/approve", body, PROBE_WAIT)))


def status(a: argparse.Namespace) -> None:
    note_mode()
    if mode() == "subscription":
        show_usage()
    if a.id is not None:
        return show(call("GET", f"/v1/tasks/{a.id}"))
    tasks = call("GET", "/v1/tasks")
    if not tasks:
        return print("还没有任务。用 ens new 新建一个")
    for t in tasks:
        print(line(t) + needed(t) + (f"\n    正在等：{t['waiting_for']}" if t.get("waiting_for") else ""))


def answer(a: argparse.Namespace) -> None:
    print(line(call("POST", f"/v1/tasks/{a.id}/answer", {"text": a.text})))


def cancel(a: argparse.Namespace) -> None:
    print(line(call("POST", f"/v1/tasks/{a.id}/cancel", {})))


def reopen(a: argparse.Namespace) -> None:
    body: dict[str, Any] = tiers(a)
    if a.budget is not None:
        body["budget_micros"] = a.budget
    if a.contract:
        body["contract"] = read_contract(a.contract)
        print("正在试跑验收项……", flush=True)
    print(line(call("POST", f"/v1/tasks/{a.id}/reopen", body, PROBE_WAIT)))


def waiting_review(a: argparse.Namespace) -> tuple[dict[str, Any], int, list[dict]]:
    t = call("GET", f"/v1/tasks/{a.id}")
    if not (found := judging(t)):
        sys.exit(f"T{a.id} 现在没有在等你判定（{STATE_NAMES[t['state']]}）")
    return t, *found


def review(task: int, run_id: int, results: dict[str, bool], comment: str) -> None:
    body = {"run_id": run_id, "results": results, "comment": comment}
    t = call("POST", f"/v1/tasks/{task}/review", body)
    print(line(t))
    if t["state"] == "done":
        diff_hint(t)


def accept(a: argparse.Namespace) -> None:
    t, run_id, items = waiting_review(a)
    print(line(t))
    show_delivery(run_id, t["runs"][-1]["delivery"])
    show_acceptance(t, run_id)
    show_to_judge(t, run_id, items)
    if not a.yes:
        try:
            confirmed = input("把以上人工项全部判为通过？[y/N] ").strip().lower() == "y"
        except EOFError:
            confirmed = False
        if not confirmed:
            sys.exit("没有判定")
    review(a.id, run_id, {i["id"]: True for i in items}, "")


def reject(a: argparse.Namespace) -> None:
    _, run_id, items = waiting_review(a)
    ids = [i["id"] for i in items]
    failed = set(a.item or ids)
    if unknown := failed - set(ids):
        sys.exit(f"没有这些人工项：{'、'.join(sorted(unknown))}（人工项：{'、'.join(ids)}）")
    review(a.id, run_id, {i: i not in failed for i in ids}, a.comment)


def fetch(a: argparse.Namespace) -> None:
    """把最近一次交付的产物解包到新目录。产物来自沙箱，不可信。"""
    t = call("GET", f"/v1/tasks/{a.id}")
    run = next((r for r in reversed(t["runs"]) if r["outcome"] == "submitted"), None)
    if not run:
        sys.exit(f"T{a.id} 还没有交付过产物")
    target = Path(a.directory).absolute()
    if target.is_symlink() or target.exists() and (not target.is_dir() or any(target.iterdir())):
        sys.exit(f"{target} 已存在且不是空目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 先解到临时目录，全部没问题才改名
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".ens-fetch-") as tmp:
            unpack(run["id"], run["delivery"].get("artifacts", []), Path(tmp) / "out")
            (Path(tmp) / "out").replace(target)
    except (OSError, ValueError, tarfile.TarError) as e:
        sys.exit(f"取产物失败：{clean(str(e))}")
    print(f"Run {run['id']} 的产物已解包到 {target}")


def diff(a: argparse.Namespace) -> None:
    """把最近一次交付和带入的项目比较。两边都只在内存里读。"""
    t = call("GET", f"/v1/tasks/{a.id}")
    if not (record := t.get("input")):
        sys.exit(f"T{a.id} 没有带入项目，用 ens fetch 取产物")
    run = next((r for r in reversed(t["runs"]) if r["outcome"] == "submitted"), None)
    if not run:
        sys.exit(f"T{a.id} 还没有交付过产物")
    item = run["delivery"]["artifacts"][0]
    original = call("GET", f"/v1/tasks/{a.id}/input", timeout=UPLOAD_WAIT, raw=True)
    try:
        delivered = (home() / "artifacts" / f"run-{run['id']}" / item["file"]).read_bytes()
        for data, expected in ((original, record["sha256"]), (delivered, item["sha256"])):
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("归档与记录不一致")
        old, _ = project.entries(original)
        new, skipped = project.entries(delivered)
        changes, text, patch = project.diff(old, new)
        if a.output:
            Path(a.output).write_bytes(patch)
    except (OSError, ValueError, tarfile.TarError) as e:
        sys.exit(f"比较失败：{clean(str(e))}")
    # 安装目录里的不算（虚拟环境常有指到外面的链接），它们本来就不交付
    listed = item["skipped"]["names"]
    dropped = [n for n in [*listed, *skipped]
               if not {".git", ".home", *project.CACHES} & set(n.split("/"))]
    if dropped or item["skipped"]["total"] > len(listed):
        print(f"注意：交付物里有不安全的内容（例如指到外面的链接）被丢掉了，下面的改动可能因此不全："
              f"{clean('、'.join(dropped[:20]))}")
    if not changes:
        return print(f"Run {run['id']} 的交付和带入的项目相比没有改动")
    names = {"A": "新增", "M": "修改", "D": "删除", "T": "类型改变"}
    print(f"Run {run['id']} 相对带入项目的改动：")
    for kind, path, binary in changes:
        print(f"  {names.get(kind, kind)}  {indent(path)}" + ("（二进制）" if binary else ""))
    if a.output:
        print(f"补丁已写到 {a.output}。应用前请先看改动。然后在原项目目录运行：git apply {Path(a.output).absolute()}\n"
              "（原目录是某个 git 仓库的子目录时，在仓库根目录运行，并加 --directory=子目录）")
    else:
        print()
        # 按 \n 分行，免得 \r 被当成换行
        print(clean(text.decode("utf-8", "replace")), end="")
        print(f"\n看过没问题后导出补丁：ens diff T{a.id} --output T{a.id}.patch，再在原项目目录 git apply")


def unpack(run_id: int, artifacts: list[dict[str, Any]], root: Path) -> None:
    root.mkdir()
    real = os.path.realpath(root)

    def inside(path: str | Path) -> bool:
        return os.path.realpath(path) == real or os.path.realpath(path).startswith(real + os.sep)

    for item in artifacts:
        source = home() / "artifacts" / f"run-{run_id}" / item["file"]
        with open(source, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != item["sha256"]:
                raise ValueError(f"{source} 与交付记录不一致")
        relative = posixpath.relpath(item["path"], "/workspace")
        if not item.get("dir"):
            relative = posixpath.dirname(relative)
        if posixpath.isabs(relative) or ".." in relative.split("/") or not inside(root / relative):
            raise ValueError(f"产物路径不合法：{item['path']}")
        (root / relative).mkdir(parents=True, exist_ok=True)
        with tarfile.open(source, "r:") as tar:
            tar.extractall(root / relative, filter="data")
    # 几个归档的链接接在一起也不能指到外面
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            if os.path.islink(path) and (os.path.isabs(os.readlink(path)) or not inside(path)):
                raise ValueError(f"链接指向目录之外：{os.path.relpath(path, root)}")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ens", description="通用任务基础设施")
    sub = p.add_subparsers(required=True, metavar="命令")

    def add(name: str, fn: Any, text: str, *, needs_id: bool = True) -> argparse.ArgumentParser:
        s = sub.add_parser(name, help=text, description=text)
        s.set_defaults(fn=fn)
        if needs_id:
            s.add_argument("id", type=task_id, help="任务编号，如 T1")
        return s

    def add_tiers(s: argparse.ArgumentParser, default: str) -> None:
        s.add_argument("--lead", choices=list(TIERS), help=f"主模型档位，省略则{default}")
        s.add_argument("--worker", choices=list(TIERS), help=f"干活模型档位，省略则{default}")

    s = add("up", up, "用 Docker Compose 启动全部服务", needs_id=False)
    s.add_argument("--key", action="store_true", help="更换 Anthropic API key（订阅模式下更换登录凭证）")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--mock", action="store_true", help="用假模型按剧本走示例任务，不需要 API key，用来检查安装")
    g.add_argument("--subscription", action="store_true", help="实验：用你自己的 Claude 订阅，仅限本人")
    s.add_argument("--max-usage", type=percent, help=f"订阅用量最多涨几个百分点就暂停，默认 {MAX_USAGE:g}")
    add("down", down, "停止全部服务，保留数据", needs_id=False)
    add("serve", serve, "只启动内核（开发用）", needs_id=False)
    s = add("web", open_web, "打开网页界面", needs_id=False)
    s.add_argument("--no-open", action="store_true", help="只打印链接，不自动打开浏览器")
    s = add("new", new, "新建任务", needs_id=False)
    s.add_argument("goal", help="目标")
    s.add_argument("--budget", type=dollars, required=True, help="预算上限，美元")
    s.add_argument("--profile", default="coding", help="环境模板：coding、web（带浏览器，做网页用）或 research")
    s.add_argument("--attempts", type=int, default=3, help="最多尝试几次")
    s.add_argument("--timeout", type=int, default=60, help="每次执行的时长上限，分钟")
    add_tiers(s, "用模板默认值")
    s.add_argument("--input", metavar="目录", help="带入已有项目，在它的副本上改（不会写这个目录）")
    s.add_argument("--context", metavar="相对路径", action="append", default=[],
                   help="起草时额外给模型看的项目文件，可多次")
    s = add("draft", draft, "让模型起草或修改契约")
    s.add_argument("feedback", nargs="?", default="", help="修改意见")
    s = add("contract", contract, "查看或修改契约（JSON）")
    s.add_argument("--set", metavar="文件", help="用文件内容替换契约，- 表示标准输入")
    s = add("approve", approve, "批准并冻结契约")
    s.add_argument("--yes", action="store_true", help="不再询问")
    s = sub.add_parser("status", help="查看任务", description="查看任务")
    s.add_argument("id", type=task_id, nargs="?", help="任务编号，省略则列出全部")
    s.set_defaults(fn=status)
    s = add("answer", answer, "答复任务的提问")
    s.add_argument("text", help="答复内容")
    add("cancel", cancel, "取消任务")
    s = add("accept", accept, "把人工项全部判为通过")
    s.add_argument("--yes", action="store_true", help="不再询问")
    s = add("reject", reject, "判人工项不通过")
    s.add_argument("comment", help="意见，会交给下一次执行")
    s.add_argument("--item", nargs="+", action="extend", metavar="id", help="不通过的人工项，省略则全部")
    s = add("fetch", fetch, "把产物解包到新目录")
    s.add_argument("directory", help="目标目录，须不存在或为空")
    s = add("diff", diff, "查看交付相对带入项目的改动")
    s.add_argument("--output", metavar="文件", help="写成 git apply 能用的补丁")
    s = add("reopen", reopen, "重开失败的任务")
    s.add_argument("--budget", type=dollars, help="新的预算总上限，美元，含已花掉的部分")
    s.add_argument("--contract", metavar="文件", help="新的契约")
    add_tiers(s, "保持原值")
    return p


def main() -> None:
    args = parser().parse_args()
    args.fn(args)


if __name__ == "__main__":  # 容器里用 python -m agent_ensemble.cli serve
    main()
