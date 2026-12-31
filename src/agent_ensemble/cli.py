"""命令行工具 ens。"""

import argparse
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .kernel.profiles import TIERS

STATE_NAMES = {
    "proposed": "提议", "ready": "就绪", "running": "执行中", "accepting": "待验收",
    "waiting": "等待决定", "done": "完成", "failed": "失败", "cancelled": "已取消",
}
OUTCOME_NAMES = {None: "未结束", "submitted": "已交付", "failed": "失败", "cancelled": "已取消",
                 "released": "已释放"}
HOST, PORT = "127.0.0.1", 8700


def home() -> Path:
    return Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))


def port() -> int:
    return int(os.environ.get("ENS_KERNEL_PORT", PORT))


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


def call(method: str, path: str, body: Any = None) -> Any:
    try:
        token = (home() / "token").read_text().strip()
    except FileNotFoundError:
        sys.exit("还没有启动过内核。请先运行：ens serve")
    url = os.environ.get("ENS_URL", f"http://{HOST}:{port()}")
    request = urllib.request.Request(
        url + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    # 内核在本机，不走系统代理，免得凭证外泄
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        try:
            message = json.load(e)["error"]
        except (ValueError, KeyError, TypeError):
            message = f"内核返回错误 {e.code}"
        sys.exit(f"失败：{message}")
    except urllib.error.URLError as e:
        sys.exit(f"连不上内核（{e.reason}）。请先运行：ens serve")


def money(micros: int) -> str:
    return f"${micros / 1_000_000:.2f}"


def line(t: dict[str, Any]) -> str:
    reason = f"（{t['reason']}）" if t["reason"] else ""
    goal = t["contract"]["goal"].strip().splitlines()[0][:50]
    return (f"T{t['id']}  {STATE_NAMES[t['state']]}{reason}  花费 ${t['spent_micros'] / 1_000_000:.4f} / 预算 {money(t['budget_micros'])}"
            f"  尝试 {t['attempts_used']}/{t['max_attempts']}  {goal}")


def size(n: int) -> str:
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KiB" if n < 1 << 20 else f"{n / (1 << 20):.1f} MiB"


def show_delivery(run_id: int, delivery: dict[str, Any]) -> None:
    print(f"    自述：{delivery.get('summary', '')}")
    for issue in delivery.get("known_issues", []):
        print(f"    遗留问题：{issue}")
    for a in delivery.get("artifacts", []):
        skipped = a["skipped"]["total"]
        print(f"    产物 {a['path']} -> {home() / 'artifacts' / f'run-{run_id}' / a['file']}"
              f"（{size(a['size'])}，sha256 {a['sha256'][:12]}" + (f"，跳过 {skipped} 项" if skipped else "") + "）")


def show_contract(t: dict[str, Any]) -> None:
    c = t["contract"]
    print(f"契约第 {t['contract_version']} 版\n  目标：{c['goal']}")
    for key, label in (("non_goals", "不做"), ("constraints", "约束"), ("assumptions", "假设")):
        for text in c.get(key, []):
            print(f"  {label}：{text}")
    for item in c.get("acceptance", []):
        check = f"  $ {item['command']}" if item["kind"] == "program" else "  （由你判断）"
        print(f"  验收 [{item['id']}] {item['description']}{check}")
    if not c.get("acceptance"):
        print("  验收：还没有，批准前必须补上")


def show(t: dict[str, Any]) -> None:
    print(line(t))
    if t.get("waiting_for"):
        print(f"  正在等：{t['waiting_for']}")
    print(f"  档位：主模型 {t['lead_tier']}，干活模型 {t['worker_tier']}")
    show_contract(t)
    for q in t["questions"]:
        print(f"  提问：{q['question']}\n  答复：{q['answer'] or '等待你答复'}")
    for r in t["runs"]:
        reason = f"（{r['reason']}）" if r["reason"] else ""
        print(f"  Run {r['id']}：主模型 {r['lead_model']}，干活模型 {r['worker_model']}，"
              f"结果 {OUTCOME_NAMES[r['outcome']]}{reason}")
        if r["delivery"]:
            show_delivery(r["id"], r["delivery"])
        for e in t["events"]:
            if e["kind"] == "partial" and e["run_id"] == r["id"]:
                print(f"    未完成的产物：{e['data']['path']}" if "path" in e["data"]
                      else f"    未完成的产物没能保存：{e['data']['error']}")
    print("历史")
    for e in t["events"]:
        if e["kind"] == "partial":
            continue
        if e["kind"] == "contract":
            what = f"契约改为第 {e['data']['version']} 版"
        elif e["kind"] == "released":
            what = f"释放 Run {e['run_id']}：{e['data']['detail'][:200]}"
        else:
            old = f"{STATE_NAMES[e['from_state']]} -> " if e["from_state"] else ""
            why = f"（{e['data']['reason']}）" if e["data"].get("reason") else ""
            what = f"{old}{STATE_NAMES[e['to_state']]}{why}"
            if detail := e["data"].get("detail"):
                what += f"：{detail[:200]}"
        print(f"  {e['at'][:19].replace('T', ' ')} UTC  {e['actor']:<9} {what}")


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
        sys.exit(f"启动失败：{e}。本版本不支持迁移，请把旧库移走，或用 ENS_HOME 指定新目录")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    hosts = [h.strip() for h in os.environ.get("ENS_LISTEN", HOST).split(",") if h.strip()] or [HOST]
    app = make_app(kernel, token, Dispatcher(kernel, Config.from_env(home())))
    started = "、".join(f"http://{h}:{port()}" for h in hosts)
    web.run_app(app, host=hosts, port=port(), shutdown_timeout=5,
                print=lambda _: print(f"内核已启动：{started}", flush=True))


def tiers(a: argparse.Namespace) -> dict[str, str]:
    """只带上用户指定了的档位。"""
    return {k: v for k, v in (("lead_tier", a.lead), ("worker_tier", a.worker)) if v}


def new(a: argparse.Namespace) -> None:
    show(call("POST", "/v1/tasks", {
        "goal": a.goal, "budget_micros": a.budget, "profile": a.profile,
        "max_attempts": a.attempts, "timeout_s": a.timeout * 60, **tiers(a)}))


def contract(a: argparse.Namespace) -> None:
    if a.set:
        show_contract(call("PUT", f"/v1/tasks/{a.id}/contract", {"contract": read_contract(a.set)}))
    else:
        print(json.dumps(call("GET", f"/v1/tasks/{a.id}")["contract"], ensure_ascii=False, indent=2))


def approve(a: argparse.Namespace) -> None:
    t = call("GET", f"/v1/tasks/{a.id}")
    show_contract(t)
    print(f"  预算：{money(t['budget_micros'])}")
    if not a.yes:
        try:
            confirmed = input("批准后契约冻结。确认批准？[y/N] ").strip().lower() == "y"
        except EOFError:
            confirmed = False
        if not confirmed:
            sys.exit("没有批准")
    print(line(call("POST", f"/v1/tasks/{a.id}/approve", {"version": t["contract_version"]})))


def status(a: argparse.Namespace) -> None:
    if a.id is not None:
        return show(call("GET", f"/v1/tasks/{a.id}"))
    tasks = call("GET", "/v1/tasks")
    if not tasks:
        return print("还没有任务。用 ens new 新建一个")
    for t in tasks:
        print(line(t) + (f"\n    正在等：{t['waiting_for']}" if t.get("waiting_for") else ""))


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
    print(line(call("POST", f"/v1/tasks/{a.id}/reopen", body)))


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

    add("serve", serve, "启动内核", needs_id=False)
    s = add("new", new, "新建任务", needs_id=False)
    s.add_argument("goal", help="目标")
    s.add_argument("--budget", type=dollars, required=True, help="预算上限，美元")
    s.add_argument("--profile", default="coding", help="环境模板：coding 或 research")
    s.add_argument("--attempts", type=int, default=3, help="最多尝试几次")
    s.add_argument("--timeout", type=int, default=60, help="每次执行的时长上限，分钟")
    add_tiers(s, "用模板默认值")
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
    s = add("reopen", reopen, "重开失败的任务")
    s.add_argument("--budget", type=dollars, help="新的预算总上限，美元，含已花掉的部分")
    s.add_argument("--contract", metavar="文件", help="新的契约")
    add_tiers(s, "保持原值")
    return p


def main() -> None:
    args = parser().parse_args()
    args.fn(args)
