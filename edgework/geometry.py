"""补作转向与禁入区域的几何核对。

合作社的安全政策是保守的：候选补作计划在排产之前，必须把
* 定位误差导致的作业段端点漂移、
* 入口转向所需的最小转弯尺度（机具 ``turn``）与幅宽半宽外扫、
* 配置的安全余量，

合成一个“机动包络”，逐段核对是否侵入留种带（protected）或与
“已收讫但实际起止未查清”的旧计划持有区（hold）发生**作业重叠**。

只在轮迹/行驶走廊上经过持有区而机具保持抬起，记为 ``route_crossing``
（可带条件放行）；作业包络与禁入/持有区相交才是硬冲突。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .intervals import Span, merge_spans
from .model import EntranceConfig, ImplementConfig, LiftZone, Policy


@dataclass
class EnvelopeComponent:
    name: str
    interval: list[float]
    kind: str  # work | entry_turn | approach | exit_turn


@dataclass
class Conflict:
    hazard_id: str
    hazard_kind: str  # protected | hold
    hazard_interval: list[float]
    component: str
    overlap: list[float]
    severity: str  # hard | warning


@dataclass
class ManeuverReport:
    feasible: bool
    target: list[float]
    device: str
    implement_id: str | None
    entrance: str
    position_error: float
    safety_margin: float
    components: list[EnvelopeComponent]
    conflicts: list[Conflict]
    route_crossings: list[Conflict]
    lift_zone_ok: bool | None
    lift_zone_detail: str
    required_clearance: float
    safe_target: list[float] | None
    reasons: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feasible": self.feasible,
            "target": self.target,
            "device": self.device,
            "implement_id": self.implement_id,
            "entrance": self.entrance,
            "position_error": self.position_error,
            "safety_margin": self.safety_margin,
            "required_clearance_m": self.required_clearance,
            "safe_target": self.safe_target,
            "lift_zone_ok": self.lift_zone_ok,
            "lift_zone_detail": self.lift_zone_detail,
            "components": [c.__dict__ for c in self.components],
            "conflicts": [c.__dict__ for c in self.conflicts],
            "route_crossings": [c.__dict__ for c in self.route_crossings],
            "reasons": self.reasons,
            "recommendations": self.recommendations,
        }


def candidate_position_error(
    device_error: float | None,
    observed_max_error: float,
    policy: Policy,
) -> float:
    """候选车辆没有自己的定位观测时，按政策取台账误差或全场最大误差界。"""
    if device_error is not None:
        return float(device_error)
    if policy.use_max_observed_error and observed_max_error > 0:
        return observed_max_error
    return policy.default_position_error


def check_maneuver(
    *,
    device: str,
    target: Span,
    implement: ImplementConfig | None,
    entrance: EntranceConfig | None,
    position_error: float,
    policy: Policy,
    protected: list[Span],
    holds: list[tuple[str, Span]],
    lift_zones: dict[str, LiftZone] | None = None,
    travel_direction: int | None = None,
) -> ManeuverReport:
    """核对一个补作候选的机动包络是否避开禁入带与旧计划持有区。"""
    reasons: list[str] = []
    recommendations: list[str] = []
    components: list[EnvelopeComponent] = []
    conflicts: list[Conflict] = []
    route_crossings: list[Conflict] = []

    margin = policy.safety_margin
    e = position_error
    w = implement.width if implement else 0.0
    r = implement.turn if implement else 0.0
    sweep = r + w / 2.0  # 转向时机具外缘相对车中心的保守纵向投影

    # 1) 作业段漂移包络。
    work_env = target.dilate(e)
    if margin:
        work_env = work_env.dilate(margin / 2.0)
    components.append(
        EnvelopeComponent("作业幅宽漂移包络", work_env.as_list(), "work")
    )

    # 2) 入口转向包络与进场行驶走廊。
    gate = entrance.gate_x if entrance else (target.lo if travel_direction == 1 else target.hi)
    direction = travel_direction or (entrance.direction if entrance else 1)
    turn_depth = sweep + e + margin
    turn_env = Span(min(gate, gate + direction * turn_depth),
                    max(gate, gate + direction * turn_depth))
    if entrance is not None:
        components.append(
            EnvelopeComponent(
                f"入口 {entrance.entrance_id} 转向包络（r={r:g}, w/2={w / 2:g}）",
                turn_env.as_list(),
                "entry_turn",
            )
        )
        # 入口闸门到作业段最近端之间的轮迹走廊（抬机行驶）。
        nearest_end = target.lo if abs(target.lo - gate) <= abs(target.hi - gate) else target.hi
        approach = Span(min(gate, nearest_end), max(gate, nearest_end))
        if approach.length > 1e-9:
            components.append(
                EnvelopeComponent("进场轮迹走廊（机具抬起）", approach.as_list(), "approach")
            )
    else:
        approach = None
        reasons.append("未登记入口几何，转向包络按作业段端点保守估算")

    # 3) 升降区核对：入口登记的升降区应覆盖入口转向/下放位置。
    lift_ok: bool | None = None
    lift_detail = "未配置升降区"
    if lift_zones and entrance is not None and entrance.lift_zone:
        zone = lift_zones.get(entrance.lift_zone)
        if zone is None:
            lift_ok = False
            lift_detail = f"入口 {entrance.entrance_id} 引用的升降区 {entrance.lift_zone} 不存在"
        else:
            lift_ok = zone.interval.contains(gate) or zone.interval.intersects(turn_env)
            lift_detail = (
                f"入口升降区 {zone.zone_id} {zone.interval.as_list()}（{zone.name}）"
                + ("覆盖入口转向/下放点" if lift_ok else "未覆盖入口转向/下放点")
            )
            if not lift_ok and policy.require_lift_zone:
                reasons.append(lift_detail)
    elif policy.require_lift_zone:
        lift_detail = "策略要求升降区但入口未绑定升降区"
        lift_ok = False
        reasons.append(lift_detail)

    # 4)  Hazard 核对：留种带是硬禁入；持有区区分作业重叠与行驶经过。
    hazard_specs: list[tuple[str, str, Span]] = [
        ("protected:" + str(i), "protected", span.dilate(margin))
        for i, span in enumerate(merge_spans(protected))
    ]
    hazard_specs += [
        (f"hold:{hold_id}", "hold", span.dilate(margin)) for hold_id, span in holds
    ]

    work_components = [c for c in components if c.kind == "work"]
    turn_components = [c for c in components if c.kind in ("entry_turn", "exit_turn")]
    route_components = [c for c in components if c.kind == "approach"]

    for hazard_id, kind, hazard_span in hazard_specs:
        for comp in work_components + turn_components:
            comp_span = Span.parse(comp.interval)
            hit = comp_span.intersection(hazard_span)
            if hit is None:
                continue
            # 端点相接在保守策略下也算冲突（touch_is_conflict 已由闭区间体现）。
            conflicts.append(
                Conflict(
                    hazard_id=hazard_id,
                    hazard_kind=kind,
                    hazard_interval=hazard_span.as_list(),
                    component=comp.name,
                    overlap=hit.as_list(),
                    severity="hard" if kind == "protected" else "hard",
                )
            )
        for comp in route_components:
            comp_span = Span.parse(comp.interval)
            hit = comp_span.intersection(hazard_span)
            if hit is not None:
                route_crossings.append(
                    Conflict(
                        hazard_id=hazard_id,
                        hazard_kind=kind,
                        hazard_interval=hazard_span.as_list(),
                        component=comp.name,
                        overlap=hit.as_list(),
                        severity="warning",
                    )
                )

    # 去重（同一 hazard/component 可能因 work+turn 近似重复）。
    conflicts = _dedupe_conflicts(conflicts)
    route_crossings = _dedupe_conflicts(route_crossings)

    protected_conflicts = [c for c in conflicts if c.hazard_kind == "protected"]
    hold_conflicts = [c for c in conflicts if c.hazard_kind == "hold"]

    feasible = not conflicts and (lift_ok is not False or not policy.require_lift_zone)
    if protected_conflicts:
        for c in protected_conflicts:
            reasons.append(
                f"机动包络与留种带 {c.hazard_interval} 在 {c.component} 相交于 {c.overlap}"
            )
        recommendations.append(
            "不得按原区间排产；应收窄作业端、提高定位精度或改用不侵入留种带的入口/机具"
        )
    if hold_conflicts:
        for c in hold_conflicts:
            reasons.append(
                f"作业/转向包络与旧计划持有区 {c.hazard_id} {c.hazard_interval} 重叠于 {c.overlap}"
            )
        recommendations.append("旧计划实际起止未查清前，禁止安排覆盖该持有区的作业")
    if route_crossings:
        for c in route_crossings:
            recommendations.append(
                f"进场轮迹经过 {c.hazard_id} {c.hazard_interval}：须保持机具抬起、"
                "不得在该区下放，并在调度单注明"
            )
    if not protected_conflicts and not hold_conflicts:
        recommendations.append("包络核对通过：可按登记入口与区间安排补作")

    # 5) 反推安全目标段：若冲突来自高端边界漂移，给出当前误差下可保证的端点。
    safe_target: list[float] | None = None
    protected_raw = merge_spans(protected)
    high_bands = [p for p in protected_raw if p.lo >= target.hi - sweep - e - margin]
    low_bands = [p for p in protected_raw if p.hi <= target.lo + sweep + e + margin]
    new_hi = target.hi
    new_lo = target.lo
    for band in high_bands:
        candidate_hi = band.lo - e - margin
        if candidate_hi < new_hi:
            new_hi = candidate_hi
    for band in low_bands:
        candidate_lo = band.hi + e + margin
        if candidate_lo > new_lo:
            new_lo = candidate_lo
    if new_hi > new_lo and (new_hi < target.hi - 1e-9 or new_lo > target.lo + 1e-9):
        safe_target = [round(new_lo, 3), round(new_hi, 3)]
        recommendations.append(
            f"在当前误差界 e={e:g} 与余量 {margin:g} 下，可保证不侵带的收窄段为 {safe_target}"
        )

    required_clearance = round(e + margin + sweep, 4)

    return ManeuverReport(
        feasible=feasible,
        target=target.as_list(),
        device=device,
        implement_id=implement.implement_id if implement else None,
        entrance=entrance.entrance_id if entrance else "",
        position_error=e,
        safety_margin=margin,
        components=components,
        conflicts=conflicts,
        route_crossings=route_crossings,
        lift_zone_ok=lift_ok,
        lift_zone_detail=lift_detail,
        required_clearance=required_clearance,
        safe_target=safe_target,
        reasons=reasons,
        recommendations=recommendations,
    )


def _dedupe_conflicts(items: list[Conflict]) -> list[Conflict]:
    seen: set[tuple[str, str, str, tuple[float, float]]] = set()
    out: list[Conflict] = []
    for item in items:
        key = (
            item.hazard_id,
            item.component,
            tuple(item.overlap),
        )  # type: ignore[arg-type]
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out
