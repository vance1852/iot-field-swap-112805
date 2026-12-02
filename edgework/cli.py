"""边缘作业服务命令行。

用法::

    python3 -m edgework analyze [--trace fixtures/shift.ndjson]
                                [--site fixtures/site.json]
                                [--config config/edge.json]
                                [--season fixtures/season_2027.json]
                                [--json-out out/analysis.json] [--json]
    python3 -m edgework serve [--port 9066] ...
    python3 -m edgework season show [--season fixtures/season_2027.json]
    python3 -m edgework season carryover --from fixtures/season_2026.json \
                                        --to state/season_2027.json --season-id 2027-spring
    python3 -m edgework analyze --from-http http://127.0.0.1:9065
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from .feed_client import fetch_batch, pull_observations
from .model import load_config
from .season import SeasonStore
from .service import analyze_paths, run_analysis


def render_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    bar = "=" * 72
    lines.append(bar)
    lines.append("边缘作业服务分析报告（合成演练数据）")
    lines.append(bar)
    inp = report["input"]
    lines.append(
        f"输入记录 {inp['record_count']} 条，cursor {inp['cursor_range'][0]}.."
        f"{inp['cursor_range'][1]}，事件：{', '.join(inp['event_kinds'])}"
    )
    f = report["field"]
    lines.append(
        f"田块 {f['id']}：横坐标域 {f['working_domain']} 米，"
        f"幅宽跨度 {f['width_m']} 米 / 横向 {f['lat_m']} 米；"
        f"留种带 {f['protected']}；入口 {list(f['entrances'])}"
    )

    lines.append("")
    lines.append("-- 作业链（车 / 机具 / 挂接代次 / 下放状态 / 轮迹）--")
    for run in report["generation_runs"]:
        lines.append(
            f"  {run['device']}#{run['generation']} {run['implement']} "
            f"(幅宽 {run['implement_width_m']}m, 转向 {run['implement_turn_m']}m) "
            f"挂接来源={run['attach_source']}@{run['attach_cursor']} "
            f"下放回执cursor={run['lower_cursors']} 状态={run['down_state']} "
            f"确认={run['down_confirmed']}"
        )
        lines.append(
            f"      轮迹段={run['trace_intervals']} 误差界={run['error_bounds']} "
            f"指派={run['assignments']} 读回={run['readback_status']}"
        )

    lines.append("")
    lines.append("-- 代次隔离审计（晚到回执不串代）--")
    for item in report["scoping_audit"]:
        if item["event"] == "lower" or "旧代次" in item["effect"]:
            lines.append(
                f"  cursor={item['cursor']} {item['device']} 代次{item['generation']} "
                f"{item['event']}: {item['detail']} -> {item['effect']}"
            )
    for warning in report["warnings"]:
        lines.append(f"  [隔离] {warning}")

    cov = report["coverage"]
    L = cov["lengths_m"]
    lines.append("")
    lines.append("-- 覆盖分级（米）--")
    lines.append(f"  确定覆盖 definite_covered : {cov['tiers']['definite_covered']}  合计 {L['definite_covered']}")
    lines.append(f"  边缘可能 edge_possible   : {cov['tiers']['edge_possible']}  合计 {L['edge_possible']}")
    lines.append(f"  待证实 provisional       : {cov['tiers']['provisional_unconfirmed']}  合计 {L['provisional']}")
    lines.append(f"  无证据缺口 uncovered     : {cov['tiers']['uncovered']}  合计 {L['uncovered']}")
    lines.append(
        f"  面积（㎡）：名义廊道 {cov['areas_m2']['nominal_corridor_m2']}，"
        f"确定保证 {cov['areas_m2']['definite_guaranteed_m2']}，"
        f"待证实 {cov['areas_m2']['provisional_unconfirmed_m2']}"
    )
    lines.append("  缺口/待核实畦段：")
    for gap in cov["gap_segments"]:
        lines.append(f"    - {gap['interval']} {gap['length_m']}m [{gap['status']}] {gap['reason']}")
    if cov["protected_intrusions"]:
        for intr in cov["protected_intrusions"]:
            lines.append(f"  [留种带接触] cursor={intr['cursor']} {intr['device']}#{intr['generation']} {intr['note']}")

    lines.append("")
    lines.append("-- 调度判定 --")
    dispatch = report["dispatch"]
    for hold in dispatch["holds"]:
        lines.append(
            f"  计划持有区 {hold['plan_id']} {hold['interval']} [{hold['status']}] {hold['reason']}"
        )
    for d in dispatch["decisions"]:
        lines.append(
            f"  请求 cursor={d['cursor']} {d['device']}/{d['entrance']} "
            f"{d['target_interval']} 畦={d['bed_id']} => {d['decision']} "
            f"（eligible={d['eligible']}）"
        )
        for reason in d["blocking_reasons"]:
            lines.append(f"      阻断: {reason}")
        maneuver = d.get("maneuver_check")
        if maneuver:
            lines.append(
                f"      核对: e={maneuver['position_error']} margin={maneuver['safety_margin']} "
                f"可行={maneuver['feasible']} 安全收窄段={maneuver['safe_target']} "
                f"升降区={maneuver['lift_zone_detail']}"
            )
            for conflict in maneuver["conflicts"]:
                lines.append(
                    f"      冲突[{conflict['hazard_kind']}] {conflict['hazard_id']} "
                    f"{conflict['hazard_interval']} via {conflict['component']} "
                    f"重叠 {conflict['overlap']}"
                )
            for cross in maneuver["route_crossings"]:
                lines.append(
                    f"      轮迹经过[{cross['hazard_kind']}] {cross['hazard_id']} "
                    f"重叠 {cross['overlap']}（抬机条件提示）"
                )
        if d.get("independent_closure"):
            lines.append(f"      独立闭环: {d['independent_closure']['summary']}")

    lines.append("")
    lines.append("-- 农户交验对账与签区间追溯 --")
    for v in report["handovers"]["verdicts"]:
        lines.append(
            f"  交验 cursor={v['check_cursor']} 段 {v['registered_interval']} => {v['verdict']} "
            f"登记面积={v['registered_area_m2']} 证据面积={v['evidence_area_nominal_m2']} "
            f"确定={v['evidence_area_definite_m2']} 签条={v['sign_id']}"
        )
        for reason in v["reasons"]:
            lines.append(f"      · {reason}")
    for sign in report["handovers"]["ledger"]:
        chain = f" 修订链->{sign['revision_of']}" if sign["revision_of"] else ""
        sup = f" 被{sign['superseded_by']}替代" if sign.get("superseded_by") else ""
        lines.append(
            f"  签条 {sign['sign_id']} {sign['interval']} [{sign['verdict']}] "
            f"来源={sign['source']}{chain}{sup}"
        )

    season = report.get("season")
    if season:
        lines.append("")
        lines.append(f"-- 新季接续 {season['season_id']}（承自 {season.get('carried_from')}）--")
        lines.append(f"  保留畦 {season['retained_bed_count']} 条：")
        for bed in season["retained_beds"]:
            lines.append(f"    · {bed.get('id')} {bed.get('interval')} {bed.get('crop', '')} {bed.get('note', '')}")
        lines.append(f"  入地许可 {season['permit_count']} 张：")
        for permit in season["entry_permits"]:
            lines.append(
                f"    · {permit.get('id')} {permit.get('device')} {permit.get('entrance')} "
                f"[{permit.get('status')}]"
            )
        for note in season.get("carryover_notes", []):
            lines.append(f"  [接续提示] {note}")

    lines.append("")
    lines.append("-- 结论 --")
    for conclusion in report["conclusions"]:
        lines.append(f"  * {conclusion}")
    lines.append(bar)
    return "\n".join(lines)


def _cmd_analyze(args: argparse.Namespace) -> int:
    if args.from_http:
        records = pull_observations(args.from_http, limit=args.limit)
        config = load_config(args.site, args.config)
        season = (
            SeasonStore.load(args.season)
            if args.season and Path(args.season).exists()
            else None
        )
        report = run_analysis(records, config, season)
    else:
        report = analyze_paths(
            trace_path=args.trace,
            site_path=args.site,
            edge_path=args.config,
            season_path=args.season,
        )
    raw = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(raw + "\n", encoding="utf-8")
        print(f"分析报告已写入 {out_path}（{len(raw)} 字符）", file=sys.stderr)
    if args.json:
        print(raw)
    else:
        print(render_text(report))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .httpapi import build_server

    server = build_server(
        trace_path=args.trace,
        site_path=args.site,
        edge_path=args.config,
        season_path=args.season,
        port=args.port,
        outbox=args.outbox,
    )
    print(f"边缘作业分析读口 http://127.0.0.1:{server.server_port}", flush=True)
    print("端点: /health /observations /analysis /coverage /dispatch /handovers /season", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    """轮询 feed 读口的 cursor 续读，有新消息就重算并落盘报告。"""
    config = load_config(args.site, args.config)
    season = (
        SeasonStore.load(args.season)
        if args.season and Path(args.season).exists()
        else None
    )
    records: list[dict[str, Any]] = []
    after = 0
    polls = 0
    print(f"开始续读 {args.from_http}（间隔 {args.interval:g}s），Ctrl+C 停止", flush=True)
    try:
        while args.max_polls is None or polls < args.max_polls:
            polls += 1
            new_items: list[dict[str, Any]] = []
            while True:
                batch, next_after = fetch_batch(args.from_http, after, limit=args.limit)
                if not batch:
                    break
                new_items.extend(batch)
                after = next_after
                if len(batch) < args.limit:
                    break
            if new_items:
                records.extend(new_items)
                report = run_analysis(records, config, season)
                if args.json_out:
                    out_path = Path(args.json_out)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_text(
                        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                cursors = [item["cursor"] for item in new_items]
                decisions = [
                    f"{d['device']}:{d['decision']}"
                    for d in report["dispatch"]["decisions"]
                ]
                print(
                    f"[poll {polls}] 新增 cursor {cursors}，累计 {len(records)} 条；"
                    f"调度判定 {decisions}；报告 -> {args.json_out}",
                    flush=True,
                )
            else:
                print(f"[poll {polls}] 无新消息（after={after}）", flush=True)
            if args.max_polls is not None and polls >= args.max_polls:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n已停止续读", flush=True)
    return 0


def _cmd_season(args: argparse.Namespace) -> int:
    if args.season_action == "show":
        store = SeasonStore.load(args.season)
        print(json.dumps(store.summary(), ensure_ascii=False, indent=2))
        return 0
    if args.season_action == "carryover":
        source = SeasonStore.load(args.from_path)
        carried = source.carry_over(args.season_id, renew_permits=args.renew)
        target = carried.save(args.to)
        print(f"已生成新季台账 {carried.season_id} -> {target}")
        print(json.dumps(carried.summary(), ensure_ascii=False, indent=2))
        return 0
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edgework",
        description="轮作田机具换装的作业覆盖、避让调度与交验对账服务（标准库实现）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--trace", default="fixtures/shift.ndjson")
    common.add_argument("--site", default="fixtures/site.json")
    common.add_argument("--config", default="config/edge.json")
    common.add_argument("--season", default="fixtures/season_2027.json")

    p_analyze = sub.add_parser("analyze", parents=[common], help="运行完整分析")
    p_analyze.add_argument("--json-out", default=None, help="把 JSON 报告写入该路径")
    p_analyze.add_argument("--json", action="store_true", help="只输出 JSON")
    p_analyze.add_argument("--from-http", default=None, help="从 feed.py 读口 URL 拉取记录")
    p_analyze.add_argument("--limit", type=int, default=250)
    p_analyze.set_defaults(func=_cmd_analyze)

    p_serve = sub.add_parser("serve", parents=[common], help="启动 HTTP 分析读口")
    p_serve.add_argument("--port", type=int, default=9066)
    p_serve.add_argument("--outbox", default="sent.ndjson")
    p_serve.set_defaults(func=_cmd_serve)

    p_watch = sub.add_parser("watch", parents=[common], help="按 cursor 轮询 feed 读口并持续分析")
    p_watch.add_argument("--from-http", default="http://127.0.0.1:9065")
    p_watch.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒")
    p_watch.add_argument("--limit", type=int, default=250)
    p_watch.add_argument("--max-polls", type=int, default=None, help="最多轮询次数（演练/测试用）")
    p_watch.add_argument("--json-out", default="out/watch-analysis.json")
    p_watch.set_defaults(func=_cmd_watch)

    p_season = sub.add_parser("season", help="季节接续台账")
    season_sub = p_season.add_subparsers(dest="season_action", required=True)
    p_show = season_sub.add_parser("show", help="查看季节台账")
    p_show.add_argument("--season", default="fixtures/season_2027.json")
    p_show.set_defaults(func=_cmd_season)
    p_carry = season_sub.add_parser("carryover", help="从上一季台账结转新季")
    p_carry.add_argument("--from", dest="from_path", required=True)
    p_carry.add_argument("--to", required=True)
    p_carry.add_argument("--season-id", required=True)
    p_carry.add_argument("--renew", action="store_true", help="直接把许可标记为已续期")
    p_carry.set_defaults(func=_cmd_season)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
