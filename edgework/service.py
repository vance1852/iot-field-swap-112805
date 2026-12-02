"""边缘作业服务门面：装载输入 → 重建班次 → 覆盖/几何/调度/交验/季节。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .coverage import evaluate_coverage
from .dispatch import build_holds, dispatch_summary, evaluate_requests
from .handover import HandoverLedger, reconcile_checks
from .model import ServiceConfig, load_config
from .reconstruct import reconstruct
from .season import SeasonStore


def read_ndjson(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path} 第 {line_number} 行不是合法 JSON: {exc}") from exc
    return rows


def run_analysis(
    records: list[dict[str, Any]],
    config: ServiceConfig,
    season: SeasonStore | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对一批合成班次记录执行完整边缘作业分析，返回可 JSON 序列化报告。"""
    state = reconstruct(records, config)
    coverage = evaluate_coverage(state, config)

    season_store: SeasonStore | None = None
    if isinstance(season, SeasonStore):
        season_store = season
        season_data = season.data
    elif isinstance(season, dict):
        season_data = season
    else:
        season_data = None

    ledger = HandoverLedger.from_season_state(season_data)
    verdicts = reconcile_checks(state, config, ledger)
    holds = build_holds(state, config)
    decisions = evaluate_requests(state, config, coverage, verdicts, holds)
    dispatch = dispatch_summary(decisions, holds)

    run_table = []
    for key in sorted(state.runs):
        run = state.runs[key]
        impl = config.implement(run.implement_id)
        run_table.append(
            {
                "device": run.device,
                "generation": run.generation,
                "implement": run.implement_id,
                "implement_width_m": impl.width if impl else None,
                "implement_turn_m": impl.turn if impl else None,
                "attach_source": run.attach_source,
                "attach_cursor": run.attach_cursor,
                "lower_cursors": [low.cursor for low in run.lowers],
                "lower_points_x": [low.x for low in run.lowers],
                "trace_cursors": [t.cursor for t in run.traces],
                "assignments": run.assignments,
                "readback_status": run.readback_status,
                "down_confirmed": run.down_confirmed,
                "down_state": run.down_state,
                "trace_intervals": [t.interval.as_list() for t in run.traces],
                "error_bounds": [t.error for t in run.traces],
            }
        )

    alerts: list[dict[str, str]] = []
    for warning in state.warnings:
        alerts.append({"level": "warning", "code": "generation_scoping", "message": warning})
    for intrusion in coverage.protected_intrusions:
        alerts.append(
            {
                "level": "alert",
                "code": "protected_touch",
                "message": (
                    f"cursor={intrusion['cursor']} {intrusion['device']}#{intrusion['generation']} "
                    f"名义段 {intrusion['interval']} 与留种带相交 {intrusion['protected_overlap']}"
                ),
            }
        )
    for decision in decisions:
        if decision.decision == "blocked":
            alerts.append(
                {
                    "level": "block",
                    "code": "dispatch_blocked",
                    "message": (
                        f"{decision.device} 经 {decision.entrance} 请求 {decision.target} "
                        f"被禁止排产：{'；'.join(decision.blocking_reasons)}"
                    ),
                }
            )

    report: dict[str, Any] = {
        "service": "edge-work-service",
        "schema_version": "1.0",
        "input": {
            "record_count": len(records),
            "cursor_range": [
                min((int(r["cursor"]) for r in records), default=None),
                max((int(r["cursor"]) for r in records), default=None),
            ],
            "event_kinds": sorted({str(r.get("event")) for r in records}),
        },
        "field": {
            "id": config.field.field_id,
            "width_m": config.field.width,
            "lat_m": config.field.lat,
            "working_domain": config.field.domain.as_list(),
            "protected": [s.as_list() for s in config.field.protected],
            "access": config.field.access,
            "entrances": {
                eid: {
                    "gate_x": e.gate_x,
                    "direction": e.direction,
                    "name": e.name,
                    "lift_zone": e.lift_zone,
                }
                for eid, e in config.entrances.items()
            },
            "lift_zones": {
                zid: {"interval": z.interval.as_list(), "name": z.name}
                for zid, z in config.lift_zones.items()
            },
        },
        "generation_runs": run_table,
        "scoping_audit": [item.__dict__ for item in state.audits],
        "warnings": state.warnings,
        "coverage": coverage.to_dict(),
        "handovers": {
            "verdicts": [v.to_dict() for v in verdicts],
            "ledger": ledger.to_list(),
        },
        "dispatch": dispatch,
        "season": season_store.summary() if season_store is not None else (
            SeasonStore(data=season_data).summary() if season_data is not None else None
        ),
        "alerts": alerts,
        "conclusions": build_conclusions(coverage, decisions, verdicts, holds, ledger),
    }
    return report


def _fmt_interval(value: Any) -> str:
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], (int, float)):
        return f"[{value[0]:g},{value[1]:g}]"
    return str(value)


def build_conclusions(
    coverage: CoverageReport,
    decisions: list[Any],
    verdicts: list[Any],
    holds: list[Any],
    ledger: HandoverLedger,
) -> list[str]:
    """生成给农户/调度员的中文结论条目。"""
    out: list[str] = []
    L = coverage.lengths
    protected_text = "、".join(_fmt_interval(p) for p in coverage.protected)
    domain_text = _fmt_interval(coverage.domain)
    out.append(
        f"田块 {coverage.field_id} 登记横坐标域 {domain_text} 米，留种带 {protected_text} "
        f"禁入；确定覆盖 {L['definite_covered']:g} 米，边缘可能覆盖 "
        f"{L['edge_possible']:g} 米，下放未证实待查 {L['provisional']:g} 米，"
        f"无证据缺口 {L['uncovered']:g} 米。"
    )
    for gap in coverage.gap_segments:
        out.append(
            f"畦段 {_fmt_interval(gap['interval'])}（{gap['length_m']:g} 米）"
            f"[{gap['status']}]：{gap['reason']}。"
        )
    for hold in holds:
        if hold.status == "received_unresolved":
            out.append(
                f"旧机计划 {hold.plan_id}（{_fmt_interval(hold.interval)}）已收讫但实际起止未查清，"
                "该区间列为交叉作业持有区，下一台车不得安排作业重叠。"
            )
    for decision in decisions:
        target_text = _fmt_interval(decision.target)
        if decision.decision == "verified_close":
            closure = decision.independent_closure or {}
            out.append(
                f"{decision.device} 经 {decision.entrance} 的区段 {target_text} "
                f"已凭独立入口证据与农户交验（{closure.get('sign_id')}）闭环，"
                "不必等待整片查清。"
            )
        elif decision.decision == "blocked":
            line = (
                f"补作请求 {decision.device}/{decision.entrance}/{target_text} "
                f"按原区间核对未通过，禁止直接排产："
                f"{'；'.join(decision.blocking_reasons)}。"
            )
            maneuver = decision.maneuver or {}
            if maneuver.get("safe_target"):
                line += (
                    f" 当前误差/余量下可改为约束排产段 {_fmt_interval(maneuver['safe_target'])}，"
                    "残余边缘段需更高精度定位或人工验土；"
                    "若先把 S1 与 V1#1 晨班证据显式关联销项，持有区约束可解除。"
                )
            out.append(line)
        elif decision.decision == "approve_with_constraints":
            maneuver = decision.maneuver or {}
            out.append(
                f"补作请求 {decision.device}/{decision.entrance}/{target_text} "
                f"可在约束下排产：建议收窄至 {_fmt_interval(maneuver.get('safe_target'))} "
                "或提高定位精度，转向包络已核对留种带。"
            )
        else:
            out.append(
                f"补作请求 {decision.device}/{decision.entrance}/{target_text} "
                "机动包络核对通过，可排产。"
            )
    for verdict in verdicts:
        out.append(
            f"交验 {verdict.check_cursor} 段 {_fmt_interval(verdict.registered_interval)} "
            f"对账结论：{verdict.verdict}（证据面积 {verdict.evidence_area_nominal} ㎡ / "
            f"登记 {verdict.registered_area} ㎡），签条 {verdict.sign_id} 已入追溯账本。"
        )
    out.append(f"交验追溯账本共 {len(ledger.signoffs)} 条签区间，历史签条与返工修订均保留。")
    return out


def analyze_paths(
    trace_path: str | Path = "fixtures/shift.ndjson",
    site_path: str | Path = "fixtures/site.json",
    edge_path: str | Path | None = "config/edge.json",
    season_path: str | Path | None = "fixtures/season_2027.json",
) -> dict[str, Any]:
    records = read_ndjson(trace_path)
    config = load_config(site_path, edge_path)
    season = SeasonStore.load(season_path) if season_path and Path(season_path).exists() else None
    return run_analysis(records, config, season)
