"""ens up --mock 用的假模型服务：Anthropic Messages API 的一小部分，按固定剧本“写一个 add 函数”回复。

不记状态，下一步只看请求内容，重启、重试、多个任务同时跑都不乱。python -m agent_ensemble.mock
"""

from __future__ import annotations

import json
import os
import secrets
from typing import Any

from aiohttp import web

PORT = 8703
FAILED_BEFORE = "上一次失败的原因："  # 调度器写进系统提示的历史

TEST = "from add import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
CONTRACT = {
    "goal": "【mock 示例】在 /workspace/add.py 实现 add(a, b)，返回两数之和。模型是假的，剧本固定为写 add 函数，与输入的目标无关",
    "assumptions": ["这是 mock 示例：模型按剧本回复，花费是模拟的"],
    "acceptance": [
        {"id": "tests", "kind": "program", "description": "add 的测试通过",
         "command": "python -m pytest --noconftest -q test_add.py"},
        {"id": "readable", "kind": "human", "description": "代码易读"},
    ],
    "check_files": {"test_add.py": TEST},
}


# ---- 回复的编码，测试里的假模型也用 ----

def message(id: str, model: str, content: list, stop: str, usage: dict) -> dict:
    return {"id": id, "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": usage}


async def respond(request: web.Request, stream: bool, reply: dict) -> web.StreamResponse:
    """按请求要求，整个返回或拆成 SSE 事件。"""
    if not stream:
        return web.json_response(reply)
    response = web.StreamResponse(headers={"content-type": "text/event-stream"})
    await response.prepare(request)

    async def event(kind: str, **data: Any) -> None:
        await response.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())

    await event("message_start", message={**reply, "content": [], "stop_reason": None})
    for index, block in enumerate(reply["content"]):
        if block["type"] == "text":
            start, delta = {**block, "text": ""}, {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        await event("content_block_start", index=index, content_block=start)
        await event("content_block_delta", index=index, delta=delta)
        await event("content_block_stop", index=index)
    await event("message_delta", delta={"stop_reason": reply["stop_reason"], "stop_sequence": None},
                usage=reply["usage"])
    await event("message_stop")
    return response


# ---- 剧本 ----

def steps(retry: bool) -> list[tuple[str, dict]]:
    """一次 Run 里依次调用的工具。第一次故意写成减法。"""
    operator = "+" if retry else "-"
    summary = ("mock 示例（模型是假的）：按上次失败的验收结果，改回加法" if retry
               else "mock 示例（模型是假的）：按剧本故意把 add 写成了减法，预期验收不通过")
    return [
        ("mcp__sandbox__write_file", {"path": "/workspace/add.py", "content":
            f'def add(a, b):\n    """两数之和。mock 示例。"""\n    return a {operator} b\n'}),
        ("mcp__sandbox__bash",
         {"command": "python -c 'from add import add; print(\"add(2, 3) =\", add(2, 3))'"}),
        ("mcp__kernel__submit", {"summary": summary, "artifacts": ["/workspace/add.py"]}),
    ]


def script(body: dict) -> tuple[list, str]:
    """这个请求该回什么：(content, stop_reason)。"""
    names = {t.get("name") for t in body.get("tools") or []}
    call = None
    if "mcp__judge__submit_judgement" in names:  # 评判 model 项：mock 不看产物，一律答不确定
        data = json.loads(text(body["messages"][0]["content"]))
        call = ("mcp__judge__submit_judgement", {"items": [
            {"id": i["id"], "verdict": "unsure", "reason": "mock 示例（模型是假的）：没有看产物", "evidence": []}
            for i in data["要评判的项"]]})
    elif "contract" in names:  # 起草契约
        call = ("contract", CONTRACT)
    elif "mcp__kernel__submit" in names:  # 执行任务
        done = sum(b.get("type") == "tool_use"
                   for m in body["messages"] if m["role"] == "assistant" and isinstance(m["content"], list)
                   for b in m["content"])
        todo = steps(FAILED_BEFORE in json.dumps(body.get("system"), ensure_ascii=False))
        if done < len(todo):
            call = todo[done]
    if not call:
        return [{"type": "text", "text": "mock：剧本里没有下一步了"}], "end_turn"
    return [{"type": "tool_use", "id": f"toolu_{secrets.token_hex(12)}", "name": call[0], "input": call[1]}], "tool_use"


def text(content: Any) -> str:
    return content if isinstance(content, str) else content[-1]["text"]


def tokens(value: Any) -> int:
    """粗略估计用量，花费由 LiteLLM 按型号价格算。"""
    return len(json.dumps(value, ensure_ascii=False)) // 4 + 1


async def messages(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    content, stop = script(body)
    usage = {"input_tokens": tokens(body), "output_tokens": tokens(content)}
    reply = message(f"msg_{secrets.token_hex(12)}", body["model"], content, stop, usage)  # 花费记录按 id 区分
    return await respond(request, bool(body.get("stream")), reply)


async def count_tokens(request: web.Request) -> web.Response:
    return web.json_response({"input_tokens": tokens(await request.json())})


def make_app() -> web.Application:
    app = web.Application(client_max_size=1 << 26)
    app.router.add_post("/v1/messages", messages)
    app.router.add_post("/v1/messages/count_tokens", count_tokens)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=os.environ.get("ENS_LISTEN", "127.0.0.1"), port=PORT,
                print=lambda _: print("mock 模型服务已启动", flush=True))
