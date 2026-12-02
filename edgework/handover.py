"""农户交验消息与实际进地证据的对账，以及已签区间的追溯链。

* 每条 ``field_checked`` 是农户交验消息，登记一个交验区间（可选登记
  面积）。服务必须用定位 trace、同代次下放回执、按入口登记的请求
  拼出“实际进地证据链”，再核对登记面积。
* 对账结论分 ``verified`` / ``partially_verified`` / ``unsupported``。
* 已签区间只追加、不删除；返工产生新修订时用 ``revision_of`` 指向
  原签条，原签条保留 ``superseded_by``，形成可追溯链
  （返工前已签的区间仍可追溯）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .intervals import Span, merge_spans
from .model import CheckMsg, ServiceConfig
from .reconstruct import ShiftState


@dataclass
class SignOff:
    sign_id: str
    field_id: str
    interval: list[float]
    source: str  # event:cursor | season-store | manual
    cursor: int | None = None
    claimed_area: float | None = None
    evidence_cursors: list[int] = field(default_factory=list)
    verdict: str = "registered"  # registered | verified | partial | unsupported
    note: str = ""
    revision_of: str | None = None
    superseded_by: str | None = None
    season_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sign_id": self.sign_id,
            "field_id": self.field_id,
            "interval": self.interval,
            "source": self.source,
            "cursor": self.cursor,
            "claimed_area_m2": self.claimed_area,
            "evidence_cursors": self.evidence_cursors,
            "verdict": self.verdict,
            "note": self.note,
            "revision_of": self.revision_of,
            "superseded_by": self.superseded_by,
            "season_id": self.season_id,
        }


@dataclass
class HandoverVerdict:
    check_cursor: int
    field_id: str
    registered_interval: list[float]
    registered_area: float | None
    evidence_chain: list[dict[str, Any]]
    matching_traces: list[dict[str, Any]]
    evidence_interval: list[float] | None
    effective_width: float | None
    evidence_area_nominal: float
    evidence_area_definite: float
    area_ratio: float | None
    verdict: str
    reasons: list[str]
    sign_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_cursor": self.check_cursor,
            "field_id": self.field_id,
            "registered_interval": self.registered_interval,
            "registered_area_m2": self.registered_area,
            "verdict": self.verdict,
            "evidence_chain": self.evidence_chain,
            "matching_traces": self.matching_traces,
            "evidence_interval": self.evidence_interval,
            "effective_width_m": self.effective_width,
            "evidence_area_nominal_m2": round(self.evidence_area_nominal, 4),
            "evidence_area_definite_m2": round(self.evidence_area_definite, 4),
            "area_ratio": self.area_ratio,
            "reasons": self.reasons,
            "sign_id": self.sign_id,
        }


class HandoverLedger:
    """追加式签条账本；可从季节状态文件导入历史签条。"""

    def __init__(self, signoffs: list[SignOff] | None = None) -> None:
        self.signoffs: list[SignOff] = list(signoffs or [])

    def add(self, signoff: SignOff) -> SignOff:
        self.signoffs.append(signoff)
        return signoff

    def get(self, sign_id: str) -> SignOff | None:
        return next((s for s in self.signoffs if s.sign_id == sign_id), None)

    def chain(self, sign_id: str) -> list[SignOff]:
        """返回从最早祖先到最新修订的完整追溯链。"""
        target = self.get(sign_id)
        if target is None:
            return []
        # 向上找祖先。
        root = target
        seen: set[str] = set()
        while root.revision_of and root.revision_of not in seen:
            seen.add(root.sign_id)
            parent = self.get(root.revision_of)
            if parent is None:
                break
            root = parent
        # 向下收集所有修订。
        chain = [root]
        frontier = [root.sign_id]
        while frontier:
            next_frontier: list[str] = []
            for parent_id in frontier:
                for child in self.signoffs:
                    if child.revision_of == parent_id and child.sign_id not in {
                        s.sign_id for s in chain
                    }:
                        chain.append(child)
                        next_frontier.append(child.sign_id)
            frontier = next_frontier
        chain.sort(key=lambda s: (s.cursor is not None, s.cursor or 0, s.sign_id))
        return chain

    def register_rework(
        self,
        parent_sign_id: str,
        new_sign_id: str,
        interval: list[float],
        *,
        source: str = "rework",
        cursor: int | None = None,
        note: str = "",
        season_id: str | None = None,
    ) -> SignOff:
        """登记一次返工/补作后的新签条，并把它挂到原签条的追溯链上。"""
        parent = self.get(parent_sign_id)
        if parent is None:
            raise KeyError(f"原签区间 {parent_sign_id} 不存在，不能建立返工追溯")
        if parent.superseded_by is None:
            parent.superseded_by = new_sign_id
        child = SignOff(
            sign_id=new_sign_id,
            field_id=parent.field_id,
            interval=interval,
            source=source,
            cursor=cursor,
            verdict="registered",
            note=note or f"返工修订，继承自 {parent_sign_id}",
            revision_of=parent_sign_id,
            season_id=season_id or parent.season_id,
        )
        self.add(child)
        return child

    def to_list(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.signoffs]

    @classmethod
    def from_season_state(cls, season: dict[str, Any] | None) -> "HandoverLedger":
        ledger = cls()
        if not season:
            return ledger
        for item in season.get("signed_intervals", []):
            ledger.add(
                SignOff(
                    sign_id=str(item["sign_id"]),
                    field_id=str(item.get("field_id", season.get("field_id", "F1"))),
                    interval=[float(item["interval"][0]), float(item["interval"][1])],
                    source=str(item.get("source", "season-store")),
                    cursor=item.get("cursor"),
                    claimed_area=item.get("claimed_area_m2"),
                    evidence_cursors=list(item.get("evidence_cursors", [])),
                    verdict=str(item.get("verdict", "signed")),
                    note=str(item.get("note", "")),
                    revision_of=item.get("revision_of"),
                    superseded_by=item.get("superseded_by"),
                    season_id=season.get("season_id"),
                )
            )
        return ledger


def reconcile_checks(
    state: ShiftState,
    config: ServiceConfig,
    ledger: HandoverLedger,
    *,
    sign_id_prefix: str = "SIGN",
) -> list[HandoverVerdict]:
    """对每条农户交验消息做进地证据对账，并把签条写入账本。"""
    verdicts: list[HandoverVerdict] = []
    for check in state.checks:
        verdicts.append(_reconcile_one(check, state, config, ledger, sign_id_prefix))
    return verdicts


def _reconcile_one(
    check: CheckMsg,
    state: ShiftState,
    config: ServiceConfig,
    ledger: HandoverLedger,
    sign_id_prefix: str,
) -> HandoverVerdict:
    target = Span.parse(check.interval)
    chain: list[dict[str, Any]] = []
    reasons: list[str] = []

    # 找与交验段吻合的 trace（同田块由消息 field_id 保证；trace 属于该车班次）。
    matching: list[dict[str, Any]] = []
    candidate_traces = [
        t for t in state.traces
        if t.interval and Span.parse(t.interval).intersects(target, touch=True)
    ]
    evidence_spans: list[Span] = []
    widths: list[float] = []

    # 入口请求证据：与交验段相交的 request。
    matched_requests = [
        req for req in state.requests
        if req.interval.intersects(target, touch=True)
    ]
    for req in matched_requests:
        chain.append(
            {
                "kind": "request",
                "cursor": req.cursor,
                "device": req.device,
                "entrance": req.entrance,
                "interval": req.interval.as_list(),
                "detail": f"按入口 {req.entrance} 登记的现场请求",
            }
        )

    for trace in candidate_traces:
        run = state.run(trace.device, trace.generation)
        impl = config.implement(run.implement_id if run else None)
        trace_span = Span.parse(trace.interval)
        hit = trace_span.intersection(target)
        if hit is None:
            continue
        core_span = trace_span.erode(trace.error)
        evidence_spans.append(trace_span)
        if impl is not None:
            widths.append(impl.width)
        lower_cursors = [low.cursor for low in run.lowers] if run else []
        chain.append(
            {
                "kind": "trace",
                "cursor": trace.cursor,
                "device": trace.device,
                "generation": trace.generation,
                "interval": trace.interval.as_list(),
                "error_bound_m": trace.error,
                "implement": run.implement_id if run else None,
                "width_m": impl.width if impl else None,
                "down_confirmed": run.down_confirmed if run else False,
                "down_state": run.down_state if run else "missing_run",
                "lower_cursors": lower_cursors,
            }
        )
        for low in (run.lowers if run else []):
            chain.append(
                {
                    "kind": "lower_receipt",
                    "cursor": low.cursor,
                    "device": low.device,
                    "generation": low.generation,
                    "x": low.x,
                    "detail": "本代次下放回执（实际下放状态证据）",
                }
            )
        matching.append(
            {
                "cursor": trace.cursor,
                "device": trace.device,
                "generation": trace.generation,
                "interval": trace.interval.as_list(),
                "core": core_span.as_list() if core_span is not None else None,
                "down_confirmed": run.down_confirmed if run else False,
                "width_m": impl.width if impl else None,
            }
        )

    chain.append(
        {
            "kind": "field_checked",
            "cursor": check.cursor,
            "field_id": check.field_id,
            "interval": target.as_list(),
            "detail": "农户交验消息",
        }
    )

    # 证据区间取与交验段匹配的 trace 并集（裁剪到交验段，避免跨段冒认）。
    clipped = [s.intersection(target) for s in evidence_spans]
    clipped = [s for s in clipped if s is not None]
    evidence_union = merge_spans(clipped)
    evidence_interval = (
        [evidence_union[0].lo, evidence_union[-1].hi] if evidence_union else None
    )

    # 面积：按实际关联机具幅宽 × 证据长度；多机具时分段求和。
    area_nominal = 0.0
    area_definite = 0.0
    any_down = False
    for trace in candidate_traces:
        run = state.run(trace.device, trace.generation)
        impl = config.implement(run.implement_id if run else None)
        if impl is None:
            continue
        hit = Span.parse(trace.interval).intersection(target)
        if hit is None:
            continue
        area_nominal += hit.length * impl.width
        core = Span.parse(trace.interval).erode(trace.error)
        definite_hit = core.intersection(target) if core else None
        area_definite += (definite_hit.length if definite_hit else 0.0) * impl.width
        if run and run.down_confirmed:
            any_down = True

    effective_width = widths[0] if widths else None

    # 登记面积：消息自带 claimed_area 时用之；否则按交验段 × 证据幅宽推算
    # 农户登记口径（并在报告中说明是推算值）。
    registered_area = check.claimed_area
    if registered_area is None and effective_width is not None:
        registered_area = round(target.length * effective_width, 4)
        reasons.append("交验消息未带面积，按交验段长度×实际幅宽推算登记面积")

    ratio: float | None = None
    if registered_area and registered_area > 0:
        ratio = round(area_nominal / registered_area, 4)

    # 结论判定。
    if not matching:
        verdict = "unsupported"
        reasons.append("交验段找不到任何定位 trace 证据，不能按登记面积确认")
    elif not any_down:
        verdict = "partially_verified"
        reasons.append("有中线轨迹但缺少对应代次的下放确认，实际进地作业未证实")
    elif evidence_interval is None:
        verdict = "unsupported"
        reasons.append("证据区间与交验段无有效重合")
    else:
        ev_span = Span.parse(evidence_interval)
        coverage_ratio = overlap_length_sum(evidence_union, target) / target.length
        if coverage_ratio + 1e-9 >= 1.0 and (ratio is None or ratio >= 0.98):
            verdict = "verified"
            reasons.append(
                "请求—轨迹—下放—交验证据链闭合，证据区间覆盖登记交验段"
            )
        elif coverage_ratio >= 0.9:
            verdict = "partially_verified"
            reasons.append(
                f"证据覆盖交验段约 {coverage_ratio:.0%}，存在未证实边缘"
            )
        else:
            verdict = "partially_verified"
            reasons.append(
                f"证据仅覆盖交验段约 {coverage_ratio:.0%}，登记面积需按实查明"
            )
        if ratio is not None and ratio < 0.98:
            reasons.append(
                f"证据面积 {area_nominal:.2f} ㎡ 与登记面积 {registered_area:.2f} ㎡ "
                f"比值 {ratio:.2f}，差异需返工或核减"
            )

    sign_id = f"{sign_id_prefix}-{check.cursor:04d}"
    existing = ledger.get(sign_id)
    if existing is None:
        ledger.add(
            SignOff(
                sign_id=sign_id,
                field_id=check.field_id,
                interval=target.as_list(),
                source=f"event:cursor-{check.cursor}",
                cursor=check.cursor,
                claimed_area=registered_area,
                evidence_cursors=[c["cursor"] for c in chain if "cursor" in c],
                verdict=verdict,
                note="；".join(reasons),
            )
        )
    else:
        existing.verdict = verdict
        existing.note = "；".join(reasons)

    return HandoverVerdict(
        check_cursor=check.cursor,
        field_id=check.field_id,
        registered_interval=target.as_list(),
        registered_area=registered_area,
        evidence_chain=chain,
        matching_traces=matching,
        evidence_interval=evidence_interval,
        effective_width=effective_width,
        evidence_area_nominal=area_nominal,
        evidence_area_definite=area_definite,
        area_ratio=ratio,
        verdict=verdict,
        reasons=reasons,
        sign_id=sign_id,
    )


def overlap_length_sum(evidence_union: list[Span], target: Span) -> float:
    return sum(span.intersection(target).length for span in evidence_union if span.intersection(target))


def append_signoffs_jsonl(ledger: HandoverLedger, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for signoff in ledger.signoffs:
            handle.write(json.dumps(signoff.to_dict(), ensure_ascii=False) + "\n")
