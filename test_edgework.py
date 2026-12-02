"""边缘作业服务的规则测试。

覆盖任务说明中的每条硬性约束：

* 误差界侵蚀：只有收缩核算确定覆盖，边带单列；
* 晚到的旧挂接代次 lower 回执不得给换挂后的机具追加覆盖；
* 窄畦补作的入口转向包络必须核对留种带；
* 已收讫但起止未查清的旧计划形成持有区，阻断交叉作业；
* 独立入口的完整证据区段可先行交验闭环；
* 交验面积按进地证据对账，签区间返工可追溯；
* 新季保留畦/许可/设备状态/请求结转；
* HTTP 读口契约与对 feed.py 回放口的续读集成。
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.request import urlopen

from edgework.coverage import evaluate_coverage
from edgework.dispatch import build_holds, evaluate_requests
from edgework.geometry import check_maneuver
from edgework.handover import HandoverLedger, SignOff, reconcile_checks
from edgework.httpapi import EdgeServer
from edgework.intervals import Span, merge_spans, parse_intervals, subtract_spans
from edgework.model import load_config
from edgework.reconstruct import reconstruct
from edgework.season import SeasonStore
from edgework.service import analyze_paths, read_ndjson, run_analysis

ROOT = Path(__file__).resolve().parent
TRACE = ROOT / "fixtures" / "shift.ndjson"
SITE = ROOT / "fixtures" / "site.json"
EDGE = ROOT / "config" / "edge.json"
SEASON = ROOT / "fixtures" / "season_2027.json"


def load_fixture_report() -> dict:
    return analyze_paths(TRACE, SITE, EDGE, SEASON)


class IntervalTests(unittest.TestCase):
    def test_erode_and_empty_core(self):
        self.assertEqual(Span(2, 8).erode(0.4), Span(2.4, 7.6))
        self.assertIsNone(Span(0, 1).erode(0.6))  # 段短于两倍误差界

    def test_merge_subtract_and_gap(self):
        merged = merge_spans([Span(6, 9), Span(2, 8), Span(13, 16)])
        self.assertEqual(merged, [Span(2, 9), Span(13, 16)])
        holes = subtract_spans(Span(0, 20), [Span(9, 11)])
        self.assertEqual(holes, [Span(0, 9), Span(11, 20)])
        self.assertEqual(Span(7, 9).gap_to(Span(2, 6)), 1.0)

    def test_parse_flat_and_nested_intervals(self):
        self.assertEqual(parse_intervals([9, 11]), [Span(9, 11)])
        self.assertEqual(
            parse_intervals([[9, 11], [13, 16]]), [Span(9, 11), Span(13, 16)]
        )

    def test_touch_semantics(self):
        self.assertTrue(Span(7, 9).intersects(Span(9, 11)))
        self.assertFalse(Span(7, 9).intersects(Span(9, 11), touch=False))


class FixtureReconstructionTests(unittest.TestCase):
    def setUp(self):
        self.records = read_ndjson(TRACE)
        self.config = load_config(SITE, EDGE)
        self.state = reconstruct(self.records, self.config)

    def test_record_contract(self):
        self.assertEqual(
            [r["cursor"] for r in self.records], list(range(1, 17))
        )
        self.assertEqual(len(self.records), 16)

    def test_runs_grouped_by_device_and_generation(self):
        self.assertIn(("V1", 1), self.state.runs)
        self.assertIn(("V1", 2), self.state.runs)
        self.assertIn(("V3", 1), self.state.runs)
        v1g1 = self.state.run("V1", 1)
        self.assertEqual(v1g1.implement_id, "rice")
        self.assertEqual([low.cursor for low in v1g1.lowers], [2, 8])
        self.assertTrue(v1g1.down_confirmed)
        v1g2 = self.state.run("V1", 2)
        self.assertEqual(v1g2.implement_id, "veg")
        self.assertEqual(v1g2.lowers, [])  # cursor=8 的 lower 是代次1
        self.assertEqual(v1g2.readback_status, "unknown")
        self.assertFalse(v1g2.down_confirmed)
        self.assertEqual(v1g2.down_state, "readback_unknown")
        v3g1 = self.state.run("V3", 1)  # 窗口内无 attach，由设备台账补齐
        self.assertEqual(v3g1.implement_id, "rice")
        self.assertEqual(v3g1.attach_source, "device_registry")
        self.assertTrue(v3g1.down_confirmed)

    def test_late_lower_is_scoped_to_old_generation(self):
        audit8 = next(a for a in self.state.audits if a.cursor == 8 and a.event == "lower")
        self.assertEqual(audit8.generation, 1)
        self.assertIn("不得追加到换挂后代次 2", audit8.effect)
        self.assertTrue(any("cursor=8" in w and "已隔离" in w for w in self.state.warnings))

    def test_config_parses_single_protected_interval(self):
        self.assertEqual(self.config.field.protected, [Span(9, 11)])
        self.assertEqual(self.config.field.domain, Span(0, 20))
        self.assertEqual(self.config.implement("veg").width, 2)
        self.assertEqual(self.config.implement("veg").turn, 2)
        self.assertEqual(self.config.entrance("south").gate_x, 20.0)


class CoverageTierTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(SITE, EDGE)
        self.state = reconstruct(read_ndjson(TRACE), self.config)
        self.coverage = evaluate_coverage(self.state, self.config)

    def test_definite_edge_provisional_spans(self):
        c = self.coverage.to_dict()["tiers"]
        self.assertEqual(c["definite_covered"], [[2.4, 7.6], [13.1, 15.9]])
        self.assertEqual(
            c["edge_possible"],
            [[2.0, 2.4], [7.6, 8.0], [13.0, 13.1], [15.9, 16.0]],
        )
        self.assertEqual(c["provisional_unconfirmed"], [[6.0, 9.0]])
        self.assertEqual(c["uncovered"], [[0.0, 2.0], [11.0, 13.0], [16.0, 20.0]])

    def test_gap_partition_is_disjoint_and_covers_domain_except_protected(self):
        segments = self.coverage.gap_segments
        intervals = [Span.parse(g["interval"]) for g in segments]
        # 相邻段不重叠
        for left, right in zip(intervals, intervals[1:]):
            self.assertLessEqual(left.hi, right.lo + 1e-9)
        statuses = {g["status"] for g in segments}
        self.assertIn("no_evidence", statuses)
        self.assertIn("provisional_unconfirmed", statuses)
        narrow = [g for g in segments if g["interval"][0] >= 7.0 and g["interval"][1] <= 9.0]
        self.assertEqual({g["status"] for g in narrow},
                         {"edge_and_provisional", "provisional_unconfirmed"})

    def test_areas(self):
        areas = self.coverage.areas
        self.assertAlmostEqual(areas["nominal_corridor_m2"], 42.0)   # 24 + 6 + 12
        self.assertAlmostEqual(areas["definite_guaranteed_m2"], 32.0)  # 20.8 + 11.2
        self.assertAlmostEqual(areas["provisional_unconfirmed_m2"], 6.0)

    def test_stale_receipt_does_not_extend_new_generation_coverage(self):
        """构造同路线换挂场景：旧代次 late lower 不得确认/扩展新代次。"""
        records = [
            {"cursor": 1, "event": "attach", "values": ["V1", "rice", 1]},
            {"cursor": 2, "event": "trace", "values": ["V1", 1, [2, 8], 0.4]},
            {"cursor": 3, "event": "attach", "values": ["V1", "veg", 2]},
            {"cursor": 4, "event": "trace", "values": ["V1", 2, [6, 9], 0.7]},
            # 换挂之后才回放到达的旧代次下放回执
            {"cursor": 5, "event": "lower", "values": ["V1", 1, 18]},
        ]
        state = reconstruct(records, self.config)
        coverage = evaluate_coverage(state, self.config).to_dict()
        v1g2 = state.run("V1", 2)
        self.assertFalse(v1g2.down_confirmed)
        self.assertEqual(coverage["tiers"]["definite_covered"], [[2.4, 7.6]])
        self.assertEqual(coverage["tiers"]["provisional_unconfirmed"], [[6.0, 9.0]])

        # 对照：新代次有自己的 lower 后，收缩核才进入确定覆盖
        records.append({"cursor": 6, "event": "lower", "values": ["V1", 2, 9]})
        state2 = reconstruct(records, self.config)
        coverage2 = evaluate_coverage(state2, self.config).to_dict()
        self.assertTrue(state2.run("V1", 2).down_confirmed)
        # 新代次收缩核 [6.7,8.3] 与晨班核 [2.4,7.6] 重叠，合并为 [2.4,8.3]
        self.assertEqual(coverage2["tiers"]["definite_covered"], [[2.4, 8.3]])
        gen2_detail = next(
            t for t in coverage2["trace_details"]
            if t["device"] == "V1" and t["generation"] == 2
        )
        self.assertEqual(gen2_detail["core"], [6.7, 8.3])
        self.assertEqual(gen2_detail["tier"], "confirmed")


class GeometryTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(SITE, EDGE)
        self.policy = self.config.policy
        self.protected = self.config.field.protected
        self.holds = [("S1", Span(2, 6))]

    def test_narrow_bed_turn_check_flags_protected_envelope(self):
        report = check_maneuver(
            device="V2",
            target=Span(7, 9),
            implement=self.config.implement("veg"),
            entrance=self.config.entrance("north"),
            position_error=0.5,
            policy=self.policy,
            protected=self.protected,
            holds=self.holds,
            lift_zones=self.config.lift_zones,
        )
        self.assertFalse(report.feasible)
        protected_conflicts = [c for c in report.conflicts if c.hazard_kind == "protected"]
        self.assertTrue(protected_conflicts)
        self.assertEqual(protected_conflicts[0].overlap, [8.8, 9.6])
        self.assertEqual(report.safe_target, [7.0, 8.3])
        self.assertTrue(report.lift_zone_ok)

    def test_clear_south_plan_passes(self):
        report = check_maneuver(
            device="V3",
            target=Span(14, 15),
            implement=self.config.implement("rice"),
            entrance=self.config.entrance("south"),
            position_error=0.1,
            policy=self.policy,
            protected=self.protected,
            holds=self.holds,
            lift_zones=self.config.lift_zones,
        )
        self.assertTrue(report.feasible, [c.__dict__ for c in report.conflicts])
        self.assertEqual(report.conflicts, [])

    def test_plan_inside_protected_is_hard_block(self):
        report = check_maneuver(
            device="V2",
            target=Span(9, 10),
            implement=self.config.implement("veg"),
            entrance=self.config.entrance("north"),
            position_error=0.1,
            policy=self.policy,
            protected=self.protected,
            holds=[],
            lift_zones=self.config.lift_zones,
        )
        self.assertFalse(report.feasible)
        self.assertTrue(any(c.hazard_kind == "protected" for c in report.conflicts))

    def test_hold_work_overlap_is_conflict_but_route_crossing_is_warning(self):
        # 作业段直接压在 S1 持有区上 -> 硬冲突
        hard = check_maneuver(
            device="V2", target=Span(3, 5), implement=self.config.implement("veg"),
            entrance=self.config.entrance("north"), position_error=0.0,
            policy=self.policy, protected=self.protected, holds=self.holds,
            lift_zones=self.config.lift_zones,
        )
        self.assertTrue(any(c.hazard_id == "hold:S1" for c in hard.conflicts))
        # V2 窄畦的进场轮迹经过 S1，但作业段不重叠 -> route_crossings 提示
        cross = check_maneuver(
            device="V2", target=Span(7, 9), implement=self.config.implement("veg"),
            entrance=self.config.entrance("north"), position_error=0.5,
            policy=self.policy, protected=self.protected, holds=self.holds,
            lift_zones=self.config.lift_zones,
        )
        self.assertTrue(any(c.hazard_id == "hold:S1" for c in cross.route_crossings))


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(SITE, EDGE)
        self.records = read_ndjson(TRACE)
        self.state = reconstruct(self.records, self.config)
        self.coverage = evaluate_coverage(self.state, self.config)
        self.ledger = HandoverLedger()
        self.verdicts = reconcile_checks(self.state, self.config, self.ledger)
        self.holds = build_holds(self.state, self.config)
        self.decisions = evaluate_requests(
            self.state, self.config, self.coverage, self.verdicts, self.holds
        )
        self.by_cursor = {d.cursor: d for d in self.decisions}

    def test_s1_is_received_unresolved_hold_with_possible_evidence(self):
        self.assertEqual(len(self.holds), 1)
        hold = self.holds[0]
        self.assertEqual(hold.plan_id, "S1")
        self.assertEqual(hold.status, "received_unresolved")
        self.assertEqual(hold.interval, [2.0, 6.0])
        self.assertTrue(hold.possible_evidence)  # V1#1 trace 几何重叠但无计划号

    def test_v2_narrow_bed_goes_through_protected_gate(self):
        decision = self.by_cursor[10]
        self.assertEqual(decision.device, "V2")
        self.assertEqual(decision.entrance, "north")
        self.assertEqual(decision.bed_id, "B-NARROW-7-9")
        self.assertEqual(decision.decision, "blocked")
        self.assertFalse(decision.eligible)
        joined = "；".join(decision.blocking_reasons)
        self.assertIn("留种带", joined)
        maneuver = decision.maneuver
        self.assertIsNotNone(maneuver)
        self.assertEqual(maneuver["safe_target"], [7.0, 8.3])

    def test_v3_south_closes_independently_without_waiting(self):
        decision = self.by_cursor[11]
        self.assertEqual(decision.decision, "verified_close")
        self.assertTrue(decision.eligible)
        closure = decision.independent_closure
        self.assertEqual(closure["sign_id"], "SIGN-0016")
        self.assertIn("V3", closure["evidence_devices"])

    def test_unregistered_device_is_blocked_by_ledger_gate(self):
        records = self.records + [
            {"cursor": 17, "event": "request", "values": ["X9", "north", [1, 2]]}
        ]
        state = reconstruct(records, self.config)
        coverage = evaluate_coverage(state, self.config)
        ledger = HandoverLedger()
        verdicts = reconcile_checks(state, self.config, ledger)
        holds = build_holds(state, self.config)
        decisions = evaluate_requests(state, self.config, coverage, verdicts, holds)
        x9 = next(d for d in decisions if d.device == "X9")
        self.assertEqual(x9.decision, "blocked")
        self.assertTrue(any("设备台账" in r for r in x9.blocking_reasons))


class HandoverTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(SITE, EDGE)

    def test_fixture_check_reconciled_to_v3_evidence(self):
        state = reconstruct(read_ndjson(TRACE), self.config)
        ledger = HandoverLedger()
        verdicts = reconcile_checks(state, self.config, ledger)
        self.assertEqual(len(verdicts), 1)
        v = verdicts[0]
        self.assertEqual(v.check_cursor, 16)
        self.assertEqual(v.verdict, "verified")
        self.assertEqual(v.registered_interval, [13.0, 16.0])
        self.assertAlmostEqual(v.registered_area, 12.0)
        self.assertAlmostEqual(v.evidence_area_nominal, 12.0)
        self.assertAlmostEqual(v.evidence_area_definite, 11.2)
        cursors = {c["cursor"] for c in v.evidence_chain if "cursor" in c}
        self.assertIn(11, cursors)  # request
        self.assertIn(14, cursors)  # trace
        self.assertIn(15, cursors)  # lower
        self.assertIn(16, cursors)  # field_checked
        self.assertEqual(ledger.get("SIGN-0016").verdict, "verified")

    def test_registered_area_mismatch_is_partial(self):
        records = [
            {"cursor": 1, "event": "request", "values": ["V3", "south", [13, 16]]},
            {"cursor": 2, "event": "trace", "values": ["V3", 1, [13, 16], 0.1]},
            {"cursor": 3, "event": "lower", "values": ["V3", 1, 21]},
            {"cursor": 4, "event": "field_checked", "values": ["F1", [13, 16], 999.0]},
        ]
        state = reconstruct(records, self.config)
        ledger = HandoverLedger()
        verdicts = reconcile_checks(state, self.config, ledger)
        v = verdicts[0]
        self.assertEqual(v.verdict, "partially_verified")
        self.assertTrue(any("差异" in r for r in v.reasons))

    def test_unsupported_check_without_evidence(self):
        records = [
            {"cursor": 1, "event": "field_checked", "values": ["F1", [1, 2]]},
        ]
        state = reconstruct(records, self.config)
        ledger = HandoverLedger()
        verdicts = reconcile_checks(state, self.config, ledger)
        self.assertEqual(verdicts[0].verdict, "unsupported")

    def test_signoff_lineage_survives_rework(self):
        ledger = HandoverLedger([
            SignOff(sign_id="SIGN-OLD", field_id="F1", interval=[6, 8],
                    source="season-store", verdict="signed",
                    note="返工前已签区间"),
        ])
        ledger.register_rework(
            "SIGN-OLD", "SIGN-NEW", [6, 9], cursor=20,
            note="换挂 veg 后补作修订",
        )
        chain = ledger.chain("SIGN-NEW")
        self.assertEqual([s.sign_id for s in chain], ["SIGN-OLD", "SIGN-NEW"])
        self.assertEqual(ledger.get("SIGN-OLD").superseded_by, "SIGN-NEW")
        # 旧签条仍在账本中，可独立追溯
        self.assertIsNotNone(ledger.get("SIGN-OLD"))
        self.assertEqual(len(ledger.signoffs), 2)


class SeasonTests(unittest.TestCase):
    def test_seed_season_summary(self):
        store = SeasonStore.load(SEASON)
        self.assertEqual(store.season_id, "2027-spring")
        self.assertEqual(len(store.retained_beds), 2)
        self.assertEqual(len(store.permits), 3)
        self.assertIn("V1", store.device_status)
        self.assertEqual(len(store.signed_intervals), 1)

    def test_carryover_preserves_state_and_marks_permits(self):
        source = SeasonStore.load(SEASON)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "season_2028.json"
            carried = source.carry_over("2028-spring")
            carried.save(target)
            reloaded = SeasonStore.load(target)
            self.assertEqual(reloaded.season_id, "2028-spring")
            self.assertEqual(reloaded.data["carried_from"], "2027-spring")
            self.assertEqual(len(reloaded.retained_beds), 2)
            self.assertEqual(len(reloaded.signed_intervals), 1)
            self.assertTrue(
                all(p["status"] == "carried_pending_renewal" for p in reloaded.permits)
            )
            self.assertEqual(
                reloaded.device_status["V1"]["status"], "needs_readback_check"
            )
            notes = " ".join(reloaded.data["carryover_notes"])
            self.assertIn("续期", notes)

            renewed = source.carry_over("2028-spring", renew_permits=True)
            self.assertTrue(all(p["status"] == "renewed" for p in renewed.permits))


class ReportAndHttpTests(unittest.TestCase):
    def test_full_report_structure(self):
        report = load_fixture_report()
        for key in ("service", "input", "field", "generation_runs", "scoping_audit",
                    "coverage", "handovers", "dispatch", "season", "alerts", "conclusions"):
            self.assertIn(key, report)
        self.assertEqual(report["input"]["record_count"], 16)
        self.assertTrue(any("S1" in c for c in report["conclusions"]))
        self.assertTrue(any("SIGN-0016" in c for c in report["conclusions"]))
        # 报告必须可 JSON 序列化
        json.dumps(report, ensure_ascii=False)

    def test_http_analysis_and_observations_contract(self):
        report = load_fixture_report()
        records = read_ndjson(TRACE)
        with tempfile.TemporaryDirectory() as folder:
            outbox = Path(folder) / "sent.ndjson"
            server = EdgeServer(0, records, report, outbox)
            worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(base + "/health", timeout=5) as reply:
                    self.assertEqual(json.load(reply)["ok"], True)
                with urlopen(base + "/analysis", timeout=5) as reply:
                    self.assertEqual(json.load(reply)["service"], "edge-work-service")
                with urlopen(base + "/coverage", timeout=5) as reply:
                    self.assertIn("tiers", json.load(reply))
                with urlopen(base + "/observations?limit=3", timeout=5) as reply:
                    first = json.load(reply)
                self.assertEqual([r["cursor"] for r in first["items"]], [1, 2, 3])
                self.assertEqual(first["after"], 3)
                with urlopen(base + "/observations?after=3&limit=3", timeout=5) as reply:
                    second = json.load(reply)
                self.assertEqual([r["cursor"] for r in second["items"]], [4, 5, 6])
                sent = {"device": "sim-reader", "command": {"op": "status"}}
                request = __import__("urllib.request", fromlist=["Request"]).Request(
                    base + "/outbox", data=json.dumps(sent).encode(), method="POST"
                )
                with urlopen(request, timeout=5) as reply:
                    self.assertEqual(reply.status, 202)
                    self.assertEqual(json.load(reply), {"captured": True})
                self.assertEqual(json.loads(outbox.read_text(encoding="utf-8").strip()), sent)
            finally:
                server.shutdown()
                worker.join(timeout=2)
                server.server_close()

    def test_feed_client_pulls_from_legacy_replay(self):
        """服务客户端能续读既有 feed.py 的回环读口。"""
        from feed import Replay
        from edgework.feed_client import fetch_batch, pull_observations

        records = read_ndjson(TRACE)
        with tempfile.TemporaryDirectory() as folder:
            server = Replay(0, records, Path(folder) / "sent.ndjson")
            worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                batch1, after1 = fetch_batch(base, 0, limit=3)
                self.assertEqual([r["cursor"] for r in batch1], [1, 2, 3])
                self.assertEqual(after1, 3)
                batch2, after2 = fetch_batch(base, after1, limit=3)
                self.assertEqual([r["cursor"] for r in batch2], [4, 5, 6])
                self.assertEqual(after2, 6)
                pulled = pull_observations(base, limit=3)
                self.assertEqual([r["cursor"] for r in pulled], list(range(1, 17)))
            finally:
                server.shutdown()
                worker.join(timeout=2)
                server.server_close()

    def test_cli_watch_single_poll_ingests_and_analyzes(self):
        """watch --max-polls 1 经 cursor 续读完整班次并落盘报告。"""
        from feed import Replay
        from edgework.cli import main

        records = read_ndjson(TRACE)
        with tempfile.TemporaryDirectory() as folder:
            server = Replay(0, records, Path(folder) / "sent.ndjson")
            worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            watch_json = Path(folder) / "watch.json"
            try:
                rc = main([
                    "watch",
                    "--from-http", f"http://127.0.0.1:{server.server_port}",
                    "--site", str(SITE), "--config", str(EDGE), "--season", str(SEASON),
                    "--max-polls", "1", "--interval", "0",
                    "--json-out", str(watch_json),
                ])
                self.assertEqual(rc, 0)
                report = json.loads(watch_json.read_text(encoding="utf-8"))
                self.assertEqual(report["input"]["record_count"], 16)
            finally:
                server.shutdown()
                worker.join(timeout=2)
                server.server_close()

    def test_cli_analyze_to_json_file(self):
        from edgework.cli import main

        with tempfile.TemporaryDirectory() as folder:
            out_json = Path(folder) / "analysis.json"
            stdout = io.StringIO()
            old_stdout = sys.stdout
            sys.stdout = stdout
            try:
                rc = main([
                    "analyze", "--trace", str(TRACE), "--site", str(SITE),
                    "--config", str(EDGE), "--season", str(SEASON),
                    "--json-out", str(out_json),
                ])
            finally:
                sys.stdout = old_stdout
            self.assertEqual(rc, 0)
            report = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(report["input"]["record_count"], 16)
            self.assertIn("conclusions", report)

    def test_module_invocation_with_default_paths(self):
        """从仓库根以 python -m edgework 运行，默认路径可用。"""
        with tempfile.TemporaryDirectory() as folder:
            out_json = Path(folder) / "r.json"
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            proc = subprocess.run(
                [sys.executable, "-m", "edgework", "analyze",
                 "--json-out", str(out_json)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_json.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
