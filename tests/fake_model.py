"""流式的假模型服务：按脚本返回工具调用、文本或错误，并记录每个请求。

脚本是主 agent、worker、前台和评判各一个步骤列表，每个带工具的请求取下一步：
("bash", {...}) 调一个工具；[(...), (...)] 并行调几个；"文字" 结束本轮；
Fail(状态码, 内容) 返回错误；REFUSE 返回 refusal；CUT 是超过输出上限被截断；Wait(秒, 步骤) 先等一会。
步骤用完后回文字 "done"。
并行的任务要分开给脚本时，在 steps 里用 "goal:<契约目标>" 作键。
"""

import asyncio
import json
import re
from collections import namedtuple

from aiohttp import web

from agent_ensemble.mock import message, respond

Fail = namedtuple("Fail", "status body")
Wait = namedtuple("Wait", "seconds step")
REFUSE = object()
CUT = object()

SHORT = {"bash": "mcp__sandbox__bash", "read_file": "mcp__sandbox__read_file",
         "write_file": "mcp__sandbox__write_file", "edit_file": "mcp__sandbox__edit_file",
         "submit": "mcp__kernel__submit", "ask": "mcp__kernel__ask",
         **{n: f"mcp__front__{n}" for n in (
             "propose_task", "propose_plan", "list_tasks", "read_task", "suggest_change", "answer_task", "read_artifact")}}


def blocks(message):
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def text_of(value):
    return value if isinstance(value, str) else "".join(b.get("text", "") for b in value)


class Model:
    def __init__(self, lead=(), worker=(), front=(), judge=()):
        self.steps = {"lead": list(lead), "worker": list(worker), "front": list(front), "judge": list(judge)}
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
        who = "other" if not tools else "judge" if any(t.startswith("mcp__judge__") for t in tools) \
            else "lead" if "mcp__kernel__submit" in tools \
            else "front" if any(t.startswith("mcp__front__") for t in tools) else "worker"
        self.requests.append({"who": who, "body": body, "headers": dict(request.headers)})
        steps = self.steps.get(who)
        if who == "lead" and (goal := re.search(r'"goal": "([^"]*)"', text_of(body.get("system", "")))):
            steps = self.steps.get(f"goal:{goal[1]}", steps)  # 几个任务同时跑时按目标分开给脚本
        step = steps.pop(0) if steps else "done"
        if isinstance(step, Wait):
            await asyncio.sleep(step.seconds)
            step = step.step
        if isinstance(step, Fail):
            return web.json_response(step.body, status=step.status, headers={"retry-after": "0"})
        stop = "end_turn"
        if step is REFUSE:
            content, stop = [], "refusal"
        elif step is CUT:
            content, stop = [{"type": "text", "text": "写到一半"}], "max_tokens"
        elif isinstance(step, str):
            content = [{"type": "text", "text": step}]
        else:
            content, stop = [], "tool_use"
            for name, args in step if isinstance(step, list) else [step]:
                self.count += 1
                content.append({"type": "tool_use", "id": f"toolu_{self.count:04d}",
                                "name": SHORT.get(name, name), "input": args})
        if body.get("stream"):  # 起草契约用的是非流式请求
            self.count += 1
        reply = message(f"msg_{self.count}", body["model"], content, stop, dict(self.usage))
        return await respond(request, bool(body.get("stream")), reply)
