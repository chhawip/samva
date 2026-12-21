"""The hand-written agent loop.

`step()` does exactly ONE thing per call (one model call, or one tool call, or finishing the
run) and records it as one event. A run is just `step()` until it's done. Because every
decision comes from the log, a brand-new AgentLoop (after a crash, on another machine) can
pick up any run where it stopped.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

from samva.llm.provider import ModelProvider
from samva.runtime.decide import (
    Action,
    CallModel,
    CallTool,
    Complete,
    Fail,
    Limits,
    RunFinished,
    build_messages,
    next_action,
)
from samva.runtime.events import TERMINAL_STATES, EventType, RunState
from samva.runtime.store import Run, RunStore
from samva.runtime.tools import Ok, ToolContext, ToolRegistry


@dataclass
class AgentSpec:
    name: str
    system_prompt: str
    tools: ToolRegistry
    limits: Limits = field(default_factory=Limits)
    max_tokens: int = 16_000  # per model reply


class StepOutcome(StrEnum):
    CONTINUE = "continue"
    DONE = "done"


# Called before each action runs, so a CLI or a test can watch progress.
StepObserver = Callable[[UUID, Action], None]


class AgentLoop:
    def __init__(
        self,
        store: RunStore,
        provider: ModelProvider,
        agents: dict[str, AgentSpec],
        observer: StepObserver | None = None,
    ) -> None:
        self._store = store
        self._provider = provider
        self._agents = agents
        self._observer = observer

    async def step(self, run_id: UUID) -> StepOutcome:
        run, events = await self._store.load(run_id)
        if run.state in TERMINAL_STATES:
            return StepOutcome.DONE
        agent = self._agents[run.agent]
        try:
            action = next_action(events, agent.limits)
        except RunFinished:
            return StepOutcome.DONE
        if self._observer:
            self._observer(run_id, action)

        match action:
            case CallModel(turn=turn):
                response = await self._provider.complete(
                    system=agent.system_prompt,
                    messages=build_messages(events),
                    tools=[s.to_api() for s in agent.tools.specs()],
                    max_tokens=agent.max_tokens,
                )
                await self._store.append(
                    run_id,
                    expected_version=run.version,
                    type=EventType.MODEL_RESPONDED,
                    payload={
                        "turn": turn,
                        "content": response.content,
                        "stop_reason": response.stop_reason,
                        "stop_details": response.stop_details,
                        "usage": response.usage.to_dict(),
                        "model": response.model,
                    },
                    input_tokens=response.usage.input_tokens,
                    output_tokens=response.usage.output_tokens,
                )
                return StepOutcome.CONTINUE

            case CallTool(turn=turn, step_id=sid, tool_use_id=tuid, name=name, args=args):
                ctx = ToolContext(run_id=run.id, user_id=run.user_id, step_id=sid)
                result = await agent.tools.execute(name, args, ctx)
                ok = isinstance(result, Ok)
                await self._store.append(
                    run_id,
                    expected_version=run.version,
                    type=EventType.TOOL_COMPLETED,
                    payload={
                        "turn": turn,
                        "step_id": sid,
                        "tool_use_id": tuid,
                        "name": name,
                        "ok": ok,
                        "content": agent.tools.render(result),
                        "error_code": None if ok else result.code,
                        "retryable": False if ok else result.retryable,
                    },
                )
                return StepOutcome.CONTINUE

            case Complete(answer=answer):
                await self._store.append(
                    run_id,
                    expected_version=run.version,
                    type=EventType.RUN_COMPLETED,
                    payload={"answer": answer},
                    new_state=RunState.COMPLETED,
                )
                return StepOutcome.DONE

            case Fail(reason=reason, detail=detail):
                await self._store.append(
                    run_id,
                    expected_version=run.version,
                    type=EventType.RUN_FAILED,
                    payload={"reason": reason, "detail": detail},
                    new_state=RunState.FAILED,
                )
                return StepOutcome.DONE

        raise AssertionError(f"unhandled action {action!r}")

    async def run_to_completion(self, run_id: UUID, max_steps: int = 100) -> Run:
        for _ in range(max_steps):
            if await self.step(run_id) == StepOutcome.DONE:
                break
        run, _ = await self._store.load(run_id)
        return run

    # Resuming is not a special code path: it is the same loop over the same log.
    resume = run_to_completion
