"""给模型的工具：沙箱里执行命令和读写文件，加上只给主 agent 的 submit、ask。

模型给的参数和沙箱返回的内容都不可信。
"""

from __future__ import annotations

import asyncio
import base64
import io
import posixpath
import tarfile
import time

from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

from ..sandbox.provider import workspace_path
from .services import End, Http, Kernel, Unknown, Unreachable, reply

MAX_OUTPUT = 30000
SUBMIT_TIMEOUT = 1800  # 内核要取完全部产物才回复
# 解析链接后的路径、类型和权限。echo x 用来保住名字结尾的换行
PROBE = r"""p=$(realpath -m -- "$1" && echo x) || exit 1
p=${p%??}
printf '%s\0' "$p"
if [ -d "$p" ]; then printf d; elif [ -f "$p" ]; then stat -c 'f%a' -- "$p"; elif [ -e "$p" ]; then printf o; fi"""


class ToolError(Exception):
    """原样告诉模型，让它改正。"""


def clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    head, tail = MAX_OUTPUT * 2 // 3, MAX_OUTPUT // 3
    return f"{text[:head]}\n……（省略了 {len(text) - head - tail} 个字符）……\n{text[-tail:]}"


def _path(value: str) -> str:
    try:
        return workspace_path(posixpath.join("/workspace", value))
    except (ValueError, TypeError):
        raise ToolError("路径不合法：只能访问 /workspace 之下") from None


class Sandbox:
    def __init__(self, http: Http, id: str) -> None:
        self.http, self.base = http, f"/v1/sandboxes/{id}"

    async def call(self, method: str, what: str, *, safe: bool = False, timeout: float = 150, **kw) -> bytes:
        try:
            status, data = await self.http.request(method, self.base + what, safe=safe, timeout=timeout, **kw)
        except Unreachable:
            raise End("fail", "crashed", "连不上沙箱服务") from None
        except Unknown as e:
            if safe:
                raise End("fail", "crashed", "沙箱服务连接反复中断") from None
            raise ToolError(f"{e}，请先检查是否已经生效") from None
        if status == 200:
            return data
        body = reply(data)
        if status == 401 or body.get("kind") == "sandbox_not_found":
            raise End("fail", "crashed", f"沙箱不可用：{status} {body.get('kind')}")
        raise ToolError(f"沙箱服务拒绝：{body.get('error', status)}")

    async def exec(self, cmd: list[str], timeout: float) -> dict:
        data = await self.call("POST", "/exec", timeout=timeout + 60, json={"cmd": cmd, "timeout": timeout})
        result = reply(data)
        for name in ("stdout", "stderr"):
            result[name] = base64.b64decode(result[name])
        return result

    async def probe(self, path: str) -> tuple[str, str]:
        """返回解析链接后的路径，以及类型：空（不存在）、d、o、f<权限>。"""
        result = await self.exec(["/bin/sh", "-c", PROBE, "sh", _path(path)], 30)
        if result["exit_code"] != 0:
            raise ToolError("无法访问路径：" + clip(result["stderr"].decode("utf-8", "replace")))
        real, _, kind = result["stdout"].partition(b"\0")
        try:
            return _path(real.decode()), kind.decode().strip()
        except UnicodeError:
            raise ToolError("路径指向无法表示的文件名") from None

    async def read(self, path: str) -> tuple[str, str, int]:
        real, kind = await self.probe(path)
        if not kind.startswith("f"):
            raise ToolError("是目录或特殊文件" if kind else "文件不存在")
        data = await self.call("GET", "/files", safe=True, params={"path": real})
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            members = [m for m in tar if m.isreg()]
            if len(members) != 1:
                raise ToolError("读取失败")
            content = tar.extractfile(members[0]).read()
        try:
            return content.decode(), real, int(kind[1:], 8)
        except UnicodeError:
            raise ToolError(f"这是二进制文件（非 UTF-8），共 {len(content)} 字节") from None

    async def write(self, real: str, content: str, mode: int) -> None:
        data = content.encode()
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo(posixpath.basename(real))
            info.size, info.mode, info.mtime = len(data), mode, int(time.time())
            tar.addfile(info, io.BytesIO(data))
        await self.call("PUT", "/files", params={"path": posixpath.dirname(real)}, data=out.getvalue())


def _check(value, kind, name: str):
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ToolError(f"参数 {name} 的类型不对")
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeError:
            raise ToolError(f"参数 {name} 含有无法编码的字符") from None
    return value


def _strings(value, name: str) -> list[str]:
    return [_check(item, str, name) for item in _check(value, list, name)]


def definer(run):
    """工具的共同部分：排队、检查必填参数、把错误变成模型可读的文字。

    run 提供 turn（本轮已提交或提问）、lock、end()、stopped()、scrub()。
    """

    def text(value: str, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": run.scrub(value)}], "is_error": error}

    def define(name: str, description: str, required: dict, optional: dict | None = None):
        fields = {**required, **(optional or {})}
        schema = {"type": "object", "required": list(required), "properties": {
            k: t if isinstance(t, dict) else {"type": t, **({"items": {"type": "string"}} if t == "array" else {})}
            for k, t in fields.items()}}

        def wrap(handler):
            async def call(args: dict) -> dict:
                async with run.lock:  # 并行调用排队，保证提交或提问之后没有别的操作
                    if run.turn or run.stopped():
                        return text("本轮已经结束，不再执行任何工具", True)
                    try:
                        if missing := set(required) - set(args):
                            raise ToolError(f"缺少参数：{', '.join(sorted(missing))}")
                        return text(await handler(args))
                    except ToolError as e:
                        return text(str(e), True)
                    except End as e:
                        run.end(e)
                        await asyncio.Event().wait()  # 不返回结果，模型没有下一步，由主流程收尾
                    except Exception as e:
                        return text(f"工具出错：{type(e).__name__}", True)

            return tool(name, description, schema, ToolAnnotations(maxResultSizeChars=100_000))(call)

        return wrap

    return define


def build(run, sandbox: Sandbox, kernel: Kernel) -> dict:

    define = definer(run)

    @define("bash", "在沙箱里执行命令，工作目录是 /workspace。timeout_s 默认 120，上限 600",
            {"command": "string"}, {"timeout_s": "number"})
    async def bash(args):
        command = _check(args["command"], str, "command")
        timeout = args.get("timeout_s", 120)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 600:
            raise ToolError("timeout_s 须大于 0 且不超过 600")
        r = await sandbox.exec(["/bin/bash", "-c", command], timeout)
        status = f"退出码 {r['exit_code']}"
        if r["timed_out"]:
            status += "；超时"
        if r["truncated"]:
            status += "；输出过长，沙箱已截断"
        output = r["stdout"].decode("utf-8", "replace")
        if r["stderr"]:
            output += "\n[stderr]\n" + r["stderr"].decode("utf-8", "replace")
        return f"{clip(output)}\n[{status}]"

    @define("read_file", "读取 /workspace 下的 UTF-8 文件。offset 是起始行号（从 1 起），limit 是行数",
            {"path": "string"}, {"offset": "integer", "limit": "integer"})
    async def read_file(args):
        offset = _check(args.get("offset", 1), int, "offset")
        limit = _check(args.get("limit", 2000), int, "limit")
        if offset < 1 or limit < 1:
            raise ToolError("offset 和 limit 须不小于 1")
        text, _, _ = await sandbox.read(_check(args["path"], str, "path"))
        lines = text.split("\n")
        if not lines[-1]:
            lines.pop()
        if offset == 1 and limit >= len(lines):
            return clip(text)
        part = lines[offset - 1:offset - 1 + limit]
        return clip("\n".join(part)) + f"\n[第 {offset} 行起 {len(part)} 行，全文 {len(lines)} 行]"

    @define("write_file", "写入 /workspace 下的文件，覆盖原内容", {"path": "string", "content": "string"})
    async def write_file(args):
        content = _check(args["content"], str, "content")
        real, kind = await sandbox.probe(_check(args["path"], str, "path"))
        if kind and not kind.startswith("f"):
            raise ToolError("目标是目录或特殊文件")
        await sandbox.write(real, content, int(kind[1:], 8) if kind else 0o644)
        return "已写入"

    @define("edit_file", "把文件里的 old 换成 new。old 须唯一出现，除非 replace_all",
            {"path": "string", "old": "string", "new": "string"}, {"replace_all": "boolean"})
    async def edit_file(args):
        old, new = _check(args["old"], str, "old"), _check(args["new"], str, "new")
        every = _check(args.get("replace_all", False), bool, "replace_all")
        text, real, mode = await sandbox.read(_check(args["path"], str, "path"))
        count = text.count(old) if old else 0
        if not count:
            raise ToolError("找不到 old，文件未改动")
        if count > 1 and not every:
            raise ToolError(f"old 出现了 {count} 次，文件未改动；给出更长的上下文或用 replace_all")
        await sandbox.write(real, text.replace(old, new), mode)
        return f"已替换 {count} 处"

    async def post(path: str, body: dict, timeout: float = 30) -> dict:
        try:
            status, data = await kernel.call("POST", path, json=body, timeout=timeout)
        except Unreachable:
            raise End("fail", "crashed", "连不上内核") from None
        except Unknown as e:
            raise ToolError(str(e)) from None
        if status != 200:
            raise ToolError(f"内核拒绝：{data.get('error', status)}")
        return data

    @define("submit", "提交交付包申请验收。artifacts 是 /workspace 下的路径。成功后 Run 结束",
            {"summary": "string", "artifacts": "array"}, {"known_issues": "array"})
    async def submit(args):
        await post("/v1/run/submit", {
            "summary": _check(args["summary"], str, "summary"),
            "artifacts": [_path(p) for p in _strings(args["artifacts"], "artifacts")],
            "known_issues": _strings(args.get("known_issues", []), "known_issues")},
            timeout=SUBMIT_TIMEOUT)
        run.turn = "submit"
        return "已提交"

    @define("ask", "向人提问并等待决定。只用于必须由人决定的事", {"question": "string"})
    async def ask(args):
        data = await post("/v1/run/ask", {"question": _check(args["question"], str, "question")})
        if not isinstance(data.get("question_id"), int):
            raise End("fail", "crashed", "内核没有返回 question_id")
        run.question, run.turn = data["question_id"], "ask"
        return "已提问，答复会作为新消息发给你"

    return {name: create_sdk_mcp_server(name, tools=tools) for name, tools in (
        ("sandbox", [bash, read_file, write_file, edit_file]), ("kernel", [submit, ask]))}
