"""任务状态机（design.md 6.3、6.4）。这里没有列出的转移一律拒绝。"""

from enum import StrEnum


class State(StrEnum):
    PROPOSED = "proposed"
    READY = "ready"
    RUNNING = "running"
    ACCEPTING = "accepting"
    WAITING = "waiting"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Actor(StrEnum):
    HUMAN = "human"
    SCHEDULER = "scheduler"
    RUN = "run"  # 执行者，只能提出请求
    VERIFIER = "verifier"
    MODEL = "model"  # 起草契约；不能触发任何状态转移


class Reason(StrEnum):
    BUDGET_EXHAUSTED = "budget_exhausted"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    ACCEPTANCE_FAILED = "acceptance_failed"
    TIMEOUT = "timeout"
    CRASHED = "crashed"
    MODEL_REFUSED = "model_refused"
    DEPENDENCY_FAILED = "dependency_failed"


# 重来一次有可能成功的原因。其余原因直接失败，等人处理。
RETRYABLE = frozenset(
    {Reason.PROVIDER_UNAVAILABLE, Reason.ACCEPTANCE_FAILED, Reason.TIMEOUT, Reason.CRASHED}
)

S, A = State, Actor

_ONE: dict[tuple[State, State], Actor] = {
    (S.PROPOSED, S.READY): A.HUMAN,
    (S.READY, S.RUNNING): A.SCHEDULER,
    (S.RUNNING, S.ACCEPTING): A.RUN,
    (S.RUNNING, S.WAITING): A.RUN,
    (S.RUNNING, S.READY): A.SCHEDULER,
    (S.RUNNING, S.FAILED): A.SCHEDULER,
    (S.ACCEPTING, S.DONE): A.VERIFIER,
    (S.ACCEPTING, S.READY): A.VERIFIER,
    (S.ACCEPTING, S.FAILED): A.VERIFIER,
    (S.WAITING, S.READY): A.HUMAN,
    (S.FAILED, S.READY): A.HUMAN,
    **{
        (s, S.CANCELLED): A.HUMAN
        # 失败的也能取消：人放弃它，依赖它的任务随之取消
        for s in (S.PROPOSED, S.READY, S.RUNNING, S.ACCEPTING, S.WAITING, S.FAILED)
    },
}

# 只给前台用的转移，适用哪些任务由内核限定：唤醒前台、人结束 project、撤销刚派生的子任务、代人答复子任务
FRONT_ONLY = frozenset({
    (S.WAITING, S.READY, A.SCHEDULER),
    (S.WAITING, S.DONE, A.HUMAN),
    (S.PROPOSED, S.CANCELLED, A.SCHEDULER),
    (S.WAITING, S.READY, A.RUN),
})

# 一个转移可以有多个触发者
TRANSITIONS: dict[tuple[State, State], frozenset[Actor]] = {
    pair: frozenset({actor}) for pair, actor in _ONE.items()}
for _current, _target, _actor in FRONT_ONLY:
    TRANSITIONS[_current, _target] = TRANSITIONS.get((_current, _target), frozenset()) | {_actor}


class IllegalTransition(Exception):
    pass


def check(current: State, target: State, actor: Actor) -> None:
    allowed = TRANSITIONS.get((current, target))
    if allowed is None:
        raise IllegalTransition(f"不允许从 {current} 变为 {target}")
    if actor not in allowed:
        raise IllegalTransition(
            f"{current} -> {target} 只能由 {'、'.join(sorted(allowed))} 触发，不能由 {actor} 触发")
