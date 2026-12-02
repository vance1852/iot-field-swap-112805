"""覆盖核算：误差界下的“确定覆盖 / 边缘可能 / 待证实”三档台账。

规则（对应作业要求）：

* 每条定位观测 ``[a,b]`` 带误差界 ``e``。真实位置可能整体漂移不超过
  ``e``，因此只有收缩核 ``[a+e, b-e]`` 能保证“确定位于作业幅宽所
  记录的区段内”；两端 ``e`` 宽的边带单列为“边缘可能覆盖”。
* 只有**本挂接代次**有下放回执（或机具读回明确为下放）的运行，其
  收缩核才计入确定覆盖。换挂前的旧代次回执由重建层隔离，不会给新
  代次追加任何覆盖。
* 中线有记录但实际下放状态未证实（如读回 ``unknown`` 且无本代次
  lower）的运行，其整段只能进入 ``provisional``（待证实），不得
  计入农户可验收的已覆盖面积。
* 留种带是禁入域，不参与“待整畦”缺口计算；任何证据包络与留种带
  相交都作为侵入告警单列。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .intervals import Span, merge_spans, overlap_spans, subtract_spans, union_length
from .model import ServiceConfig, TraceMsg
from .reconstruct import GenerationRun, ShiftState


@dataclass
class TraceCoverage:
    cursor: int
    device: str
    generation: int
    implement_id: str | None
    width: float | None
    turn: float | None
    nominal: list[float]
    error: float
    core: list[float] | None
    edge: list[list[float]]
    down_confirmed: bool
    down_state: str
    tier: str  # confirmed | provisional
    area_nominal: float
    area_definite: float
    protected_hits: list[list[float]]


@dataclass
class CoverageReport:
    field_id: str
    domain: list[float]
    protected: list[list[float]]
    definite: list[list[float]]
    edge_possible: list[list[float]]
    provisional: list[list[float]]
    uncovered: list[list[float]]
    gap_segments: list[dict[str, Any]]
    trace_details: list[TraceCoverage]
    protected_intrusions: list[dict[str, Any]]
    lengths: dict[str, float]
    areas: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id,
            "domain": self.domain,
            "protected": self.protected,
            "tiers": {
                "definite_covered": self.definite,
                "edge_possible": self.edge_possible,
                "provisional_unconfirmed": self.provisional,
                "uncovered": self.uncovered,
            },
            "gap_segments": self.gap_segments,
            "trace_details": [t.__dict__ for t in self.trace_details],
            "protected_intrusions": self.protected_intrusions,
            "lengths_m": self.lengths,
            "areas_m2": self.areas,
        }


def _spans_as_lists(spans: list[Span]) -> list[list[float]]:
    return [span.as_list() for span in spans]


def evaluate_coverage(state: ShiftState, config: ServiceConfig) -> CoverageReport:
    field = config.field
    domain = field.domain
    protected = merge_spans(field.protected)

    definite_spans: list[Span] = []
    edge_spans: list[Span] = []
    provisional_spans: list[Span] = []
    trace_details: list[TraceCoverage] = []
    intrusions: list[dict[str, Any]] = []

    area_nominal_total = 0.0
    area_definite_total = 0.0
    area_provisional = 0.0

    for run in sorted(state.runs.values(), key=lambda r: (r.device, r.generation)):
        impl = config.implement(run.implement_id)
        width = impl.width if impl else None
        turn = impl.turn if impl else None
        for trace in sorted(run.traces, key=lambda t: t.cursor):
            detail = _evaluate_trace(run, trace, width, turn, protected, intrusions)
            trace_details.append(detail)
            nominal = Span.parse(trace.interval)
            core = nominal.erode(trace.error)
            if run.down_confirmed:
                if core is not None:
                    definite_spans.append(core.clip(domain) or core)
                # 边缘边带 = 记录段减去收缩核（左右两段）。
                if core is not None:
                    edge_pieces = subtract_spans(nominal, [core])
                else:
                    edge_pieces = [nominal]
                for piece in edge_pieces:
                    clipped = piece.clip(domain)
                    if clipped is not None:
                        edge_spans.append(clipped)
                if width is not None:
                    area_nominal_total += nominal.length * width
                    area_definite_total += (core.length if core else 0.0) * width
            else:
                provisional_spans.append(nominal.clip(domain) or nominal)
                if width is not None:
                    area_provisional += nominal.length * width
                    area_nominal_total += nominal.length * width

    definite_merged = merge_spans(definite_spans)
    edge_merged = merge_spans(edge_spans)
    provisional_merged = merge_spans(provisional_spans)

    # 缺口/待核实段：把可作业域按所有档边界切成原子段，逐段判定最强
    # 证据状态，再把同状态相邻原子合并，保证各行互不重叠且覆盖全域。
    gap_segments, uncovered = _classify_domain(
        domain=domain,
        protected=protected,
        definite=definite_merged,
        edge=edge_merged,
        provisional=provisional_merged,
    )

    lengths = {
        "domain": round(domain.length, 6),
        "protected": round(union_length(protected), 6),
        "definite_covered": round(union_length(definite_merged), 6),
        "edge_possible": round(union_length(edge_merged), 6),
        "provisional": round(union_length(provisional_merged), 6),
        "uncovered": round(union_length(uncovered), 6),
    }
    areas = {
        "nominal_corridor_m2": round(area_nominal_total, 4),
        "definite_guaranteed_m2": round(area_definite_total, 4),
        "provisional_unconfirmed_m2": round(area_provisional, 4),
    }

    return CoverageReport(
        field_id=field.field_id,
        domain=domain.as_list(),
        protected=_spans_as_lists(protected),
        definite=_spans_as_lists(definite_merged),
        edge_possible=_spans_as_lists(edge_merged),
        provisional=_spans_as_lists(provisional_merged),
        uncovered=_spans_as_lists(uncovered),
        gap_segments=gap_segments,
        trace_details=trace_details,
        protected_intrusions=intrusions,
        lengths=lengths,
        areas=areas,
    )


def _classify_domain(
    *,
    domain: Span,
    protected: list[Span],
    definite: list[Span],
    edge: list[Span],
    provisional: list[Span],
) -> tuple[list[dict[str, Any]], list[Span]]:
    """把可作业域切成互不重叠的状态段。

    状态优先级（用于原子段归类）：留种带 > 确定覆盖 > 边缘+待证实 >
    边缘 > 待证实 > 无证据。返回（缺口/待核实段列表，无证据段并集）。
    """
    buckets = {
        "protected": merge_spans(protected),
        "definite": merge_spans(definite),
        "edge": merge_spans(edge),
        "provisional": merge_spans(provisional),
    }
    boundaries = {domain.lo, domain.hi}
    for spans in buckets.values():
        for span in spans:
            if domain.lo < span.lo < domain.hi:
                boundaries.add(span.lo)
            if domain.lo < span.hi < domain.hi:
                boundaries.add(span.hi)
    cuts = sorted(boundaries)

    def in_any(x: float, spans: list[Span]) -> bool:
        return any(span.contains(x) for span in spans)

    atoms: list[tuple[float, float, str]] = []
    for lo, hi in zip(cuts, cuts[1:]):
        if hi - lo <= 1e-9:
            continue
        mid = (lo + hi) / 2.0
        if in_any(mid, buckets["protected"]):
            status = "protected"
        elif in_any(mid, buckets["definite"]):
            status = "covered_definite"
        elif in_any(mid, buckets["edge"]) and in_any(mid, buckets["provisional"]):
            status = "edge_and_provisional"
        elif in_any(mid, buckets["edge"]):
            status = "edge_possible"
        elif in_any(mid, buckets["provisional"]):
            status = "provisional_unconfirmed"
        else:
            status = "no_evidence"
        atoms.append((lo, hi, status))

    reason_map = {
        "no_evidence": "该段没有任何定位/下放证据，仍有未整过的土",
        "edge_possible": "仅处于误差界边缘带，可能已覆盖，需单列复核",
        "provisional_unconfirmed": "中线有连续记录，但本代次下放状态未证实（读回 unknown/无 lower）",
        "edge_and_provisional": "既是误差边缘带，下放状态又未证实，按未确定覆盖处理",
    }

    # 合并相邻同状态原子。
    merged_atoms: list[tuple[float, float, str]] = []
    for lo, hi, status in atoms:
        if merged_atoms and merged_atoms[-1][2] == status and abs(merged_atoms[-1][1] - lo) < 1e-9:
            merged_atoms[-1] = (merged_atoms[-1][0], hi, status)
        else:
            merged_atoms.append((lo, hi, status))

    gap_segments: list[dict[str, Any]] = []
    uncovered: list[Span] = []
    for lo, hi, status in merged_atoms:
        span = Span(lo, hi)
        if status == "no_evidence":
            uncovered.append(span)
        if status in reason_map:
            gap_segments.append(
                {
                    "interval": span.as_list(),
                    "length_m": round(span.length, 6),
                    "status": status,
                    "reason": reason_map[status],
                }
            )
    return gap_segments, merge_spans(uncovered)


def _evaluate_trace(
    run: GenerationRun,
    trace: TraceMsg,
    width: float | None,
    turn: float | None,
    protected: list[Span],
    intrusions: list[dict[str, Any]],
) -> TraceCoverage:
    nominal = Span.parse(trace.interval)
    core = nominal.erode(trace.error)
    tier = "confirmed" if run.down_confirmed else "provisional"

    hits = overlap_spans([nominal], protected)
    for hit in hits:
        intrusions.append(
            {
                "cursor": trace.cursor,
                "device": trace.device,
                "generation": trace.generation,
                "interval": nominal.as_list(),
                "protected_overlap": hit.as_list(),
                "severity": "historical_nominal_touch",
                "note": "记录段名义区间与留种带相交（含端点相接），需核对实际幅宽边缘",
            }
        )

    edge_pieces: list[list[float]] = []
    if run.down_confirmed:
        source = subtract_spans(nominal, [core]) if core is not None else [nominal]
        edge_pieces = [piece.as_list() for piece in source]

    return TraceCoverage(
        cursor=trace.cursor,
        device=trace.device,
        generation=trace.generation,
        implement_id=run.implement_id,
        width=width,
        turn=turn,
        nominal=nominal.as_list(),
        error=trace.error,
        core=core.as_list() if core is not None else None,
        edge=edge_pieces,
        down_confirmed=run.down_confirmed,
        down_state=run.down_state,
        tier=tier,
        area_nominal=round(nominal.length * width, 4) if width is not None else 0.0,
        area_definite=(
            round((core.length if core else 0.0) * width, 4)
            if width is not None
            else 0.0
        ),
        protected_hits=[hit.as_list() for hit in hits],
    )
