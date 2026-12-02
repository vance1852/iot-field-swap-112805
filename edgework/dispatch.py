"""调度判定：补作请求能不能排、从哪个入口排、哪些区段不必等。

三条调度规则在这里落地：

1. **旧计划持有区**：``issued`` 计划只证明计划信封已收讫；若没有
   显式关联的实际起止证据（trace/lower 不携带计划号，几何重叠不
   能冒认），该计划区间成为 ``hold``。下一台车的作业/转向包络不得
   与之重叠；仅抬机经过轮迹走廊只给条件提示。
2. **窄畦转向核对**：每个补作请求都过
   :func:`edgework.geometry.check_maneuver`，留种带硬避让。
3. **独立入口先行闭环**：某请求若已有完整进地证据链且农户交验
   （如 V3 走 south 完成 [13,16]），直接判 ``verified_close``，
   不等同地块上其他未查清计划（S1/A2）的结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .coverage import CoverageReport
from .geometry import ManeuverReport, candidate_position_error, check_maneuver
from .intervals import Span
from .model import RequestMsg, ServiceConfig
from .reconstruct import ShiftState


@dataclass
class PlanHold:
    plan_id: str
    field_id: str
    interval: list[float]
    cursor: int
    status: str  # received_unresolved | resolved
    reason: str
    possible_evidence: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "field_id": self.field_id,
            "interval": self.interval,
            "cursor": self.cursor,
            "status": self.status,
            "reason": self.reason,
            "possible_evidence": self.possible_evidence,
        }


@dataclass
class RequestDecision:
    cursor: int
    device: str
    entrance: str
    target: list[float]
    bed_id: str | None
    decision: str  # verified_close | approve_with_constraints | approve | blocked
    eligible: bool
    blocking_reasons: list[str]
    maneuver: dict[str, Any] | None
    device_status: dict[str, Any]
    independent_closure: dict[str, Any] | None
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cursor": self.cursor,
            "device": self.device,
            "entrance": self.entrance,
            "target_interval": self.target,
            "bed_id": self.bed_id,
            "decision": self.decision,
            "eligible": self.eligible,
            "blocking_reasons": self.blocking_reasons,
            "maneuver_check": self.maneuver,
            "device_status": self.device_status,
            "independent_closure": self.independent_closure,
            "notes": self.notes,
        }


def build_holds(state: ShiftState, config: ServiceConfig) -> list[PlanHold]:
    """识别“已收讫但实际起止未找到”的旧机计划持有区。"""
    holds: list[PlanHold] = []
    for plan in state.plans:
        # 显式关联判定：计划号出现在任何消息里（当前契约中没有 start/link
        # 事件），或存在引用该计划的交验/接受，才算查清。几何相近的
        # trace 只列为 possible_evidence，不能据此销项。
        explicit = any(
            plan.plan_id in " ".join(str(v) for v in msg.values)
            for msg in state.messages
            if msg.kind != "issued"
        )
        possible: list[dict[str, Any]] = []
        plan_span = plan.interval
        for trace in state.traces:
            hit = Span.parse(trace.interval).intersection(plan_span)
            if hit is not None:
                run = state.run(trace.device, trace.generation)
                possible.append(
                    {
                        "cursor": trace.cursor,
                        "device": trace.device,
                        "generation": trace.generation,
                        "trace_interval": trace.interval.as_list(),
                        "overlap": hit.as_list(),
                        "down_confirmed": run.down_confirmed if run else False,
                        "note": "几何重叠但记录未携带计划号，不能证明就是 S1 的实际起止",
                    }
                )
        if explicit:
            holds.append(
                PlanHold(
                    plan_id=plan.plan_id,
                    field_id=plan.field_id,
                    interval=plan.interval.as_list(),
                    cursor=plan.cursor,
                    status="resolved",
                    reason="存在显式计划关联消息",
                    possible_evidence=possible,
                )
            )
        else:
            holds.append(
                PlanHold(
                    plan_id=plan.plan_id,
                    field_id=plan.field_id,
                    interval=plan.interval.as_list(),
                    cursor=plan.cursor,
                    status="received_unresolved",
                    reason="计划信封已收讫（issued），但没有可关联的实际起止/完工证据",
                    possible_evidence=possible,
                )
            )
    return holds


def _bed_for(request: RequestMsg, config: ServiceConfig) -> str | None:
    for bed in config.beds:
        if bed.entrance == request.entrance and bed.interval.intersects(
            request.interval, touch=True
        ):
            return bed.bed_id
    return None


def _independent_closure(
    request: RequestMsg, state: ShiftState, verdicts: list[Any]
) -> dict[str, Any] | None:
    """若该请求区段已有别的车/独立入口的完整证据 + 农户交验，返回闭环信息。"""
    for verdict in verdicts:
        check_span = Span.parse(verdict.registered_interval)
        if not request.interval.intersects(check_span, touch=True):
            continue
        if verdict.verdict == "verified" and verdict.matching_traces:
            devices = {m["device"] for m in verdict.matching_traces}
            return {
                "sign_id": verdict.sign_id,
                "check_cursor": verdict.check_cursor,
                "verified_interval": verdict.registered_interval,
                "evidence_devices": sorted(devices),
                "entrance": request.entrance,
                "summary": (
                    f"区段 {verdict.registered_interval} 已由 "
                    f"{'、'.join(sorted(devices))} 经独立入口完成并经农户交验"
                ),
            }
    return None


def evaluate_requests(
    state: ShiftState,
    config: ServiceConfig,
    coverage: CoverageReport,
    handover_verdicts: list[Any],
    holds: list[PlanHold],
) -> list[RequestDecision]:
    decisions: list[RequestDecision] = []
    observed_max = state.max_observed_error()
    unresolved_holds = [
        (h.plan_id, Span.parse(h.interval)) for h in holds if h.status == "received_unresolved"
    ]
    protected = config.field.protected

    for request in sorted(state.requests, key=lambda r: r.cursor):
        bed_id = _bed_for(request, config)
        device_cfg = config.device(request.device)
        notes: list[str] = []
        blocking: list[str] = []

        # 设备状态闸门：读回 unknown / 非可用状态不得直接派工。
        device_status: dict[str, Any] = {
            "registered": device_cfg is not None,
            "config_status": device_cfg.status if device_cfg else "unregistered",
            "name": device_cfg.name if device_cfg else request.device,
            "current_implement": device_cfg.current_implement if device_cfg else None,
        }
        if device_cfg is None:
            blocking.append(f"车辆 {request.device} 不在设备台账中，无法核对幅宽与转向尺度")
        elif device_cfg.status in {"needs_readback_check", "maintenance", "offline"}:
            blocking.append(
                f"车辆 {request.device} 当前状态为 {device_cfg.status}，需先核查设备状态"
            )

        closure = _independent_closure(request, state, handover_verdicts)
        if closure is not None:
            decisions.append(
                RequestDecision(
                    cursor=request.cursor,
                    device=request.device,
                    entrance=request.entrance,
                    target=request.interval.as_list(),
                    bed_id=bed_id,
                    decision="verified_close",
                    eligible=True,
                    blocking_reasons=[],
                    maneuver=None,
                    device_status=device_status,
                    independent_closure=closure,
                    notes=[
                        "该区段已有独立入口的完整进地证据与农户签交验，"
                        "可直接闭环，不必等待 S1/A2 等未查清事项"
                    ],
                )
            )
            continue

        implement = config.implement(
            device_cfg.current_implement if device_cfg else None
        )
        entrance = config.entrance(request.entrance)
        if entrance is None:
            blocking.append(f"入口 {request.entrance} 未在配置中登记几何")
        error = candidate_position_error(
            device_cfg.default_error if device_cfg else None,
            observed_max,
            config.policy,
        )

        maneuver = check_maneuver(
            device=request.device,
            target=request.interval,
            implement=implement,
            entrance=entrance,
            position_error=error,
            policy=config.policy,
            protected=protected,
            holds=unresolved_holds,
            lift_zones=config.lift_zones,
        )

        hard_conflicts = [c for c in maneuver.conflicts]
        protected_blocks = [c for c in hard_conflicts if c.hazard_kind == "protected"]
        hold_blocks = [c for c in hard_conflicts if c.hazard_kind == "hold"]
        for c in protected_blocks:
            blocking.append(
                f"留种带避让失败：{c.component} 侵入 {c.hazard_interval}（重叠 {c.overlap}）"
            )
        for c in hold_blocks:
            blocking.append(
                f"旧计划持有区冲突：{c.hazard_id} {c.hazard_interval} 与 {c.component} 重叠"
            )
        if maneuver.lift_zone_ok is False and config.policy.require_lift_zone:
            blocking.append(maneuver.lift_zone_detail)

        if blocking:
            decision = "blocked"
            eligible = False
        elif maneuver.safe_target is not None:
            decision = "approve_with_constraints"
            eligible = True
            notes.append(
                f"原区间在当前误差界下不能全额保证避让；建议按收窄段 {maneuver.safe_target} "
                "或提高定位精度后执行"
            )
        else:
            decision = "approve"
            eligible = True
            notes.extend(maneuver.recommendations)

        notes.extend(maneuver.reasons)
        decisions.append(
            RequestDecision(
                cursor=request.cursor,
                device=request.device,
                entrance=request.entrance,
                target=request.interval.as_list(),
                bed_id=bed_id,
                decision=decision,
                eligible=eligible,
                blocking_reasons=blocking,
                maneuver=maneuver.to_dict(),
                device_status=device_status,
                independent_closure=None,
                notes=notes,
            )
        )
    return decisions


def dispatch_summary(
    decisions: list[RequestDecision], holds: list[PlanHold]
) -> dict[str, Any]:
    return {
        "holds": [h.to_dict() for h in holds],
        "decisions": [d.to_dict() for d in decisions],
        "schedulable_now": [
            {
                "device": d.device,
                "entrance": d.entrance,
                "target": d.target,
                "decision": d.decision,
                "bed_id": d.bed_id,
            }
            for d in decisions
            if d.eligible and d.decision != "verified_close"
        ],
        "closable_independently": [
            {
                "device": d.device,
                "entrance": d.entrance,
                "target": d.target,
                "closure": d.independent_closure,
            }
            for d in decisions
            if d.decision == "verified_close"
        ],
        "blocked": [
            {
                "device": d.device,
                "entrance": d.entrance,
                "target": d.target,
                "reasons": d.blocking_reasons,
            }
            for d in decisions
            if d.decision == "blocked"
        ],
        "wait_investigation": [
            {
                "plan_id": h.plan_id,
                "interval": h.interval,
                "reason": h.reason,
            }
            for h in holds
            if h.status == "received_unresolved"
        ],
    }
