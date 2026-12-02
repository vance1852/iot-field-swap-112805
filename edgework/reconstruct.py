"""把回放消息流重建为“车—机具—挂接代次—下放状态—轮迹”作业链。

核心不变量：

1. 每条 ``lower`` / ``trace`` 都自带代次号，只归入对应的
   ``(device, generation)`` 运行链；换挂之后到达的旧代次回执，永远
   不会成为新代次作业的下放证据或覆盖来源。
2. 代次对应的机具优先取 ``attach`` 事件；回放窗口开始前已挂接的
   设备（如 V3 的 1 代 rice）由车辆台账（设备状态）补齐。
3. ``accepted`` 的作业指派按其到达时该车最新已知代次关联；
   ``readback`` 按指派号回写实际机具状态（``unknown`` 即未证实）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import (
    AcceptedMsg,
    AttachMsg,
    CheckMsg,
    ConnectionMsg,
    IssuedMsg,
    LowerMsg,
    Message,
    ReadbackMsg,
    RequestMsg,
    ServiceConfig,
    TraceMsg,
    parse_message,
    parse_typed,
)

# 机具读回中视为“确认下放/作业中”的状态词。
DOWN_CONFIRM_STATES = {"down", "lowered", "working", "ok", "active", "true"}
UP_CONFIRM_STATES = {"up", "raised", "idle", "false"}


@dataclass
class GenerationRun:
    """一台车的一个挂接代次的完整作业证据链。"""

    device: str
    generation: int
    implement_id: str | None = None
    attach_cursor: int | None = None
    attach_source: str = "attach"  # attach | device_registry
    lowers: list[LowerMsg] = field(default_factory=list)
    traces: list[TraceMsg] = field(default_factory=list)
    assignments: list[str] = field(default_factory=list)
    readback_status: str | None = None
    readback_cursor: int | None = None

    @property
    def has_lower_receipt(self) -> bool:
        return bool(self.lowers)

    @property
    def down_confirmed(self) -> bool:
        """实际下放状态是否有确定证据。

        有本代次的 lower 回执即确认；否则要看关联指派的机具读回是否
        明确为下放/作业中。``unknown`` 不算确认。
        """
        if self.lowers:
            return True
        if self.readback_status is not None:
            return self.readback_status.lower() in DOWN_CONFIRM_STATES
        return False

    @property
    def down_state(self) -> str:
        if self.lowers:
            return "lower_receipt"
        if self.readback_status is not None:
            if self.readback_status.lower() in DOWN_CONFIRM_STATES:
                return "readback_down"
            if self.readback_status.lower() in UP_CONFIRM_STATES:
                return "readback_up"
            return f"readback_{self.readback_status}"
        return "no_evidence"


@dataclass
class ScopingAuditItem:
    cursor: int
    device: str
    generation: int
    event: str
    detail: str
    attribution: str
    effect: str


@dataclass
class ShiftState:
    records: list[dict[str, Any]]
    messages: list[Message]
    runs: dict[tuple[str, int], GenerationRun]
    attachments: list[AttachMsg]
    lowers: list[LowerMsg]
    traces: list[TraceMsg]
    plans: list[IssuedMsg]
    acceptances: list[AcceptedMsg]
    connections: list[ConnectionMsg]
    requests: list[RequestMsg]
    readbacks: list[ReadbackMsg]
    checks: list[CheckMsg]
    audits: list[ScopingAuditItem]
    connection_snapshots: dict[int, dict[str, bool]]
    warnings: list[str]

    def run(self, device: str, generation: int) -> GenerationRun | None:
        return self.runs.get((device, generation))

    def runs_for(self, device: str) -> list[GenerationRun]:
        return [run for key, run in sorted(self.runs.items()) if key[0] == device]

    def max_observed_error(self) -> float:
        return max((t.error for t in self.traces), default=0.0)


def reconstruct(records: list[dict[str, Any]], config: ServiceConfig) -> ShiftState:
    """解析全部记录并重建作业链。``records`` 为 ndjson 原始行字典列表。"""
    messages = [parse_message(record) for record in records]
    typed = [parse_typed(msg) for msg in messages]

    attachments: list[AttachMsg] = []
    lowers: list[LowerMsg] = []
    traces: list[TraceMsg] = []
    plans: list[IssuedMsg] = []
    acceptances: list[AcceptedMsg] = []
    connections: list[ConnectionMsg] = []
    requests: list[RequestMsg] = []
    readbacks: list[ReadbackMsg] = []
    checks: list[CheckMsg] = []
    audits: list[ScopingAuditItem] = []
    warnings: list[str] = []

    runs: dict[tuple[str, int], GenerationRun] = {}

    def get_run(device: str, generation: int) -> GenerationRun:
        key = (device, generation)
        run = runs.get(key)
        if run is None:
            run = GenerationRun(device=device, generation=generation)
            runs[key] = run
            device_cfg = config.device(device)
            # 窗口开始前已挂接的代次（台账 current_generation 对齐）。
            if device_cfg is not None and generation == device_cfg.current_generation:
                run.implement_id = device_cfg.current_implement
                run.attach_source = "device_registry"
        return run

    current_gen: dict[str, int] = {}
    assignment_gen: dict[str, tuple[str, int]] = {}
    connected: dict[str, bool] = {}
    connection_snapshots: dict[int, dict[str, bool]] = {}

    for item in typed:
        cursor = item.cursor
        if isinstance(item, AttachMsg):
            attachments.append(item)
            run = get_run(item.device, item.generation)
            run.implement_id = item.implement
            run.attach_cursor = item.cursor
            run.attach_source = "attach"
            current_gen[item.device] = item.generation
            audits.append(
                ScopingAuditItem(
                    cursor=cursor,
                    device=item.device,
                    generation=item.generation,
                    event="attach",
                    detail=f"挂接机具 {item.implement}（挂接代次 {item.generation}）",
                    attribution=f"{item.device}#{item.generation}:{item.implement}",
                    effect="建立新挂接代次；此后消息一律按自带代次号归链",
                )
            )
        elif isinstance(item, LowerMsg):
            lowers.append(item)
            run = get_run(item.device, item.generation)
            run.lowers.append(item)
            current = current_gen.get(item.device)
            late_for_current = current is not None and item.generation != current
            audits.append(
                ScopingAuditItem(
                    cursor=cursor,
                    device=item.device,
                    generation=item.generation,
                    event="lower",
                    detail=(
                        f"下放读点 x={item.x:g}；回放顺序中该车最新挂接代次为 {current}"
                    ),
                    attribution=f"{item.device}#{item.generation}",
                    effect=(
                        f"仅作为 {item.device} 代次 {item.generation} 的实际下放证据"
                        + (
                            f"；不得追加到换挂后代次 {current} 的覆盖"
                            if late_for_current
                            else ""
                        )
                    ),
                )
            )
            if late_for_current:
                warnings.append(
                    f"cursor={cursor} 的 lower 属于旧代次 {item.generation}，"
                    f"在代次 {current} 挂接之后才回放到达；已隔离到 "
                    f"{item.device}#{item.generation}，不向 {item.device}#{current} "
                    "追加覆盖或下放确认"
                )
        elif isinstance(item, TraceMsg):
            traces.append(item)
            run = get_run(item.device, item.generation)
            run.traces.append(item)
            if run.implement_id is None:
                device_cfg = config.device(item.device)
                if device_cfg is not None:
                    run.implement_id = device_cfg.current_implement
            if run.implement_id is None:
                warnings.append(
                    f"cursor={cursor} trace 对应 {item.device}#{item.generation} "
                    "缺少机具登记，幅宽按未知处理"
                )
        elif isinstance(item, IssuedMsg):
            plans.append(item)
        elif isinstance(item, AcceptedMsg):
            acceptances.append(item)
            current = current_gen.get(item.device)
            if current is None:
                device_cfg = config.device(item.device)
                current = device_cfg.current_generation if device_cfg else None
            if current is not None:
                assignment_gen[item.assignment] = (item.device, current)
                run = get_run(item.device, current)
                run.assignments.append(item.assignment)
            audits.append(
                ScopingAuditItem(
                    cursor=cursor,
                    device=item.device,
                    generation=current if current is not None else -1,
                    event="accepted",
                    detail=f"指派 {item.assignment} 经 {item.entrance} 入口接受",
                    attribution=(
                        f"{item.device}#{current}"
                        if current is not None
                        else f"{item.device}:{item.assignment}"
                    ),
                    effect="建立入地许可/作业指派与挂接代次的关联",
                )
            )
        elif isinstance(item, ConnectionMsg):
            connections.append(item)
            connected[item.device] = item.online
            if item.online:
                current_gen[item.device] = item.generation
        elif isinstance(item, RequestMsg):
            requests.append(item)
        elif isinstance(item, ReadbackMsg):
            readbacks.append(item)
            target = assignment_gen.get(item.assignment)
            if target is not None:
                device, gen = target
                run = get_run(device, gen)
                run.readback_status = item.status
                run.readback_cursor = item.cursor
            else:
                warnings.append(
                    f"cursor={cursor} readback 指派 {item.assignment} 无法关联到已知代次"
                )
        elif isinstance(item, CheckMsg):
            checks.append(item)

        connection_snapshots[cursor] = dict(connected)

    return ShiftState(
        records=records,
        messages=messages,
        runs=runs,
        attachments=attachments,
        lowers=lowers,
        traces=traces,
        plans=plans,
        acceptances=acceptances,
        connections=connections,
        requests=requests,
        readbacks=readbacks,
        checks=checks,
        audits=audits,
        connection_snapshots=connection_snapshots,
        warnings=warnings,
    )
