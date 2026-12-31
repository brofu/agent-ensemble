"""流式的假模型服务：按脚本返回工具调用、文本或错误，并记录每个请求。

脚本是主 agent 和 worker 各一个步骤列表，每个带工具的请求取下一步：
("bash", {...}) 调一个工具；[(...), (...)] 并行调几个；"文字" 结束本轮；
Fail(状态码, 内容) 返回错误；REFUSE 返回 refusal；Wait(秒, 步骤) 先等一会。
步骤用完后回文字 "done"。
"""

import asyncio
import json
from collections import namedtuple

from aiohttp import web

Fail = namedtuple("Fail", "status body")
Wait = namedtuple("Wait", "seconds step")
REFUSE = object()

SHORT = {"bash": "mcp__sandbox__bash", "read_file": "mcp__sandbox__read_file",
         "write_file": "mcp__sandbox__write_file", "edit_file": "mcp__sandbox__edit_file",
         "submit": "mcp__kernel__submit", "ask": "mcp__kernel__ask"}


def blocks(message):
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def text_of(value):
    return value if isinstance(value, str) else "".join(b.get("text", "") for b in value)


class Model:
    def __init__(self, lead=(), worker=()):
        self.steps = {"lead": list(lead), "worker": list(worker)}
        self.requests = []  # {"who", "body", "headers"}
        self.count = 0
        self.usage = {"input_tokens": 10, "output_tokens": 5}  # 每个回复上报的用量，决定花费

    def app(self):
        app = web.Application(client_max_size=1 << 28)
        app.router.add_post("/v1/messages", self.messages)
        app.router.add_route("*", "/{path:.*}", self.other)
        return app

    async def other(self, request):
        self.requests.append({"who": "other", "body": await request.text(), "headers": dict(request.headers)})
        return web.json_response({"input_tokens": 10})

    def results(self, who="lead"):
        """这个 agent 收到过的工具结果：[(工具名, 是否出错, 内容)]，按出现顺序。"""
        names, found, seen = {}, [], set()
        for r in self.requests:
            if r["who"] != who:
                continue
            for message in r["body"]["messages"]:
                for b in blocks(message):
                    if b["type"] == "tool_use":
                        names[b["id"]] = b["name"]
                    elif b["type"] == "tool_result" and b["tool_use_id"] not in seen:
                        seen.add(b["tool_use_id"])
                        found.append((names.get(b["tool_use_id"]), bool(b.get("is_error")),
                                      text_of(b.get("content", ""))))
        return found

    async def messages(self, request):
        body = await request.json()
        tools = [t["name"] for t in body.get("tools", [])]
        who = "other" if not tools else "lead" if "mcp__kernel__submit" in tools else "worker"
        self.requests.append({"who": who, "body": body, "headers": dict(request.headers)})
        steps = self.steps.get(who)
        step = steps.pop(0) if steps else "done"
        if isinstance(step, Wait):
            await asyncio.sleep(step.seconds)
            step = step.step
        if isinstance(step, Fail):
            return web.json_response(step.body, status=step.status, headers={"retry-after": "0"})
        stop = "end_turn"
        if step is REFUSE:
            content, stop = [], "refusal"
        elif isinstance(step, str):
            content = [{"type": "text", "text": step}]
        else:
            content, stop = [], "tool_use"
            for name, args in step if isinstance(step, list) else [step]:
                self.count += 1
                content.append({"type": "tool_use", "id": f"toolu_{self.count:04d}",
                                "name": SHORT.get(name, name), "input": args})
        if not body.get("stream"):  # 起草契约用的是非流式请求
            return web.json_response({
                "id": f"msg_{self.count}", "type": "message", "role": "assistant", "model": body["model"],
                "content": content, "stop_reason": stop, "stop_sequence": None, "usage": dict(self.usage)})
        return await self.stream(request, body["model"], content, stop)

    async def stream(self, request, model, content, stop):
        self.count += 1
        usage = dict(self.usage)
        message = {"id": f"msg_{self.count}", "type": "message", "role": "assistant", "model": model,
                   "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)

        async def event(kind, **data):
            await response.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())

        await event("message_start", message=message)
        for index, block in enumerate(content):
            if block["type"] == "text":
                start, delta = {**block, "text": ""}, {"type": "text_delta", "text": block["text"]}
            else:
                start = {**block, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            await event("content_block_start", index=index, content_block=start)
            await event("content_block_delta", index=index, delta=delta)
            await event("content_block_stop", index=index)
        await event("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage=usage)
        await event("message_stop")
        return response
