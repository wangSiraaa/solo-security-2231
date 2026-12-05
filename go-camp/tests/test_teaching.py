"""讲台路径复原、授权、换师同意、讲位冲突与台账查询测试。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from gocamp.board import BLACK, WHITE, Board, Play
from gocamp.sgf import export_sgf, import_sgf, paths_from_imported
from gocamp.teaching import (
    AuthorizationError,
    ConsentError,
    PodiumConflictError,
    ProgressSequenceError,
    TeachingService,
    build_desk_service,
    build_public_repertoire,
    main,
    run_desk_scenario,
)


class SgfContinuousPathTests(unittest.TestCase):
    def test_two_move_chain_survives_roundtrip_and_one_step_path(self):
        root = Board(3)
        two_step = [Play(WHITE, (0, 1)), Play(BLACK, (2, 2))]
        one_step = [two_step[0]]

        sgf = export_sgf(
            root, WHITE, [two_step, one_step],
            "path-test-family", root.position_id(),
        )
        # 修复前 _line_to_nodes 不链接父子，导出会把三手都变成根的兄弟分支。
        self.assertIn("(;W[ba];B[cc])(;W[ba])", sgf)

        imported = import_sgf(sgf)
        self.assertEqual(imported.lines, [two_step, one_step])

        paths = paths_from_imported(imported, ["two", "one"])
        two, one = paths
        self.assertEqual([step.ordinal for step in two.steps], [1, 2])
        self.assertEqual(len(one.steps), 1)
        # 一步枝的唯一节点就是两步枝第一手后的同一前缀节点。
        self.assertEqual(two.step(1).node_id, one.step(1).node_id)
        self.assertNotEqual(two.step(2).node_id, two.step(1).node_id)


class TeachingScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = build_public_repertoire()

    def test_public_path_fork_and_same_coordinate_distinct_nodes(self):
        checks = self.public.path_checks
        self.assertTrue(checks["two_step_consecutive_after_roundtrip"])
        self.assertTrue(checks["one_step_read_back"])
        self.assertEqual(checks["common_prefix_jia_yi_steps"], 2)
        self.assertEqual(checks["fork_after_step"], 2)
        self.assertEqual(checks["jia_next_after_fork"], "白 A1")
        self.assertEqual(checks["yi_next_after_fork"], "白 A2")
        self.assertTrue(checks["same_move_collisions_are_distinct_nodes"])

        jia = self.public.repertoire_paths["JIA"]
        yi = self.public.repertoire_paths["YI"]
        bing = self.public.repertoire_paths["BING"]
        # 甲第3手与丙第1手都是白 A1；甲/乙共享第2手与丙第2手都是黑 C1。
        self.assertEqual(jia.step(3).play.point, bing.step(1).play.point)
        self.assertEqual(jia.step(2).play.point, bing.step(2).play.point)
        self.assertNotEqual(jia.step(3).node_id, bing.step(1).node_id)
        self.assertNotEqual(jia.step(2).node_id, bing.step(2).node_id)
        # 甲乙在共享两手中的节点确实相同，第三手才沿不同分叉。
        self.assertEqual(jia.node_id_at(2), yi.node_id_at(2))
        self.assertNotEqual(jia.node_id_at(3), yi.node_id_at(3))

    def test_full_selected_onsite_plan_conflict_extra_branch_and_ledger_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "teaching-ledger.json"
            result = run_desk_scenario(ledger)
            service = result.service

            self.assertEqual(
                [item["teacher_name"] for item in result.feasibility["09:00 YI steps1-2"]],
                ["沈路"],
            )
            self.assertEqual(
                [item["teacher_name"] for item in result.feasibility["09:15 YI steps3-4"]],
                ["顾续"],
            )
            self.assertEqual(result.feasibility["09:15 JIA steps3-4"], [])
            self.assertEqual(
                [item["teacher_name"] for item in result.feasibility["10:00 JIA steps1-4"]],
                ["韩全"],
            )
            self.assertEqual(
                [item["teacher_name"] for item in result.feasibility["11:00 BING steps1-2"]],
                ["温行"],
            )

            yi = service.class_report("CLASS-YI-02")
            self.assertTrue(yi["complete"])
            self.assertEqual(yi["taught_through"], 4)
            self.assertEqual(
                [(step["ordinal"], step["teacher_name"]) for step in yi["taught_steps"]],
                [(1, "沈路"), (2, "沈路"), (3, "顾续"), (4, "顾续")],
            )
            segments = {segment["commitment_id"]: segment for segment in yi["segments"]}
            self.assertEqual(segments["CMM-YI-01"]["teacher_name"], "沈路")
            self.assertEqual(segments["CMM-YI-01"]["start_step"], 1)
            self.assertEqual(segments["CMM-YI-01"]["end_step"], 2)
            self.assertEqual(segments["CMM-YI-02"]["teacher_name"], "顾续")
            self.assertEqual(segments["CMM-YI-02"]["start_step"], 3)
            self.assertEqual(segments["CMM-YI-02"]["end_step"], 4)
            self.assertEqual(
                segments["CMM-YI-02"]["consent_id"], "CONSENT-YI-HANDOFF-001"
            )

            consent = service.consents[0]
            self.assertEqual(consent.from_teacher_id, "T-SHEN-0900")
            self.assertEqual(consent.to_teacher_id, "T-GU-0915")
            self.assertEqual(consent.after_step, 2)
            self.assertEqual(consent.node_id, self.public.repertoire_paths["YI"].node_id_at(2))
            self.assertTrue(consent.agreed)

            # 甲枝十点方案虽有具名全段教师，但讲位已被早课方案占用，未产生进度。
            jia = service.class_report("CLASS-JIA-01")
            self.assertFalse(jia["complete"])
            self.assertEqual(jia["taught_through"], 0)
            self.assertEqual(jia["taught_steps"], [])
            decision = result.conflict_decision
            self.assertFalse(decision["accepted"])
            self.assertEqual(decision["error_type"], "PodiumConflictError")
            self.assertEqual(
                decision["destination"], "waitlist:2026-12-06:one-on-site-podium"
            )
            self.assertEqual(service.podium.plan_id, "PLAN-YI-EARLY")
            self.assertEqual(service.podium.allocation_id, "PODIUM-ALLOC-20261205-01")
            self.assertEqual(
                [(item.commitment_id, item.status) for item in service.podium.occupations],
                [("CMM-YI-01", "FULFILLED"), ("CMM-YI-02", "FULFILLED")],
            )

            # 同一服务下另一条未用过的丙枝由具名教师完整带完。
            bing = service.class_report("CLASS-BING-03")
            self.assertTrue(bing["complete"])
            self.assertEqual(bing["taught_through"], 2)
            self.assertEqual(
                [(step["ordinal"], step["teacher_name"], step["move_label"])
                 for step in bing["taught_steps"]],
                [(1, "温行", "白 A1"), (2, "温行", "黑 C1")],
            )

            # JSON 台账读回后，按班号查到的具名段与原内存报告逐项一致。
            self.assertTrue(result.ledger_roundtrip["class_reports_identical"])
            self.assertTrue(result.ledger_roundtrip["podium_report_identical"])
            loaded = TeachingService.load(ledger)
            self.assertEqual(loaded.class_report("CLASS-YI-02"), yi)
            self.assertEqual(loaded.class_report("CLASS-BING-03"), bing)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["query", "CLASS-BING-03", "--store", str(ledger)])
            self.assertEqual(rc, 0)
            queried = json.loads(buf.getvalue())
            self.assertTrue(queried["complete"])
            self.assertEqual(
                [step["teacher_name"] for step in queried["taught_steps"]],
                ["温行", "温行"],
            )

    def test_teacher_without_other_branch_license_cannot_open_even_with_free_podium(self):
        service = build_desk_service(self.public)
        # 顾续只有 YI 第 3-4 步许可；把它用于 BING 枝时应在占讲位前被拒。
        with self.assertRaises(AuthorizationError):
            service.register_commitment(
                "CMM-GU-WRONG-BRANCH",
                "CLASS-BING-03",
                "T-GU-0915",
                "AUTH-GU-YI-3-4",
                1, 2,
                "11:00", "11:20",
                "10:45",
                "PLAN-BING-REGULAR",
            )
        self.assertEqual(service.podium.allocation_id, None)
        self.assertEqual(service.steps, [])

    def test_handoff_cannot_skip_untaught_steps(self):
        service = build_desk_service(self.public)
        service.select_plan("PLAN-YI-EARLY", "ALLOC-SKIP-TEST")
        service.register_commitment(
            "CMM-YI-LATE-ONLY",
            "CLASS-YI-02",
            "T-GU-0915",
            "AUTH-GU-YI-3-4",
            3, 4,
            "09:15", "09:30",
            "08:40",
            "PLAN-YI-EARLY",
        )
        with self.assertRaises(ProgressSequenceError):
            service.teach_segment("CMM-YI-LATE-ONLY")
        self.assertEqual(service.steps, [])

    def test_teacher_switch_requires_matching_consent(self):
        yi_path = self.public.repertoire_paths["YI"]
        service = build_desk_service(self.public)
        service.select_plan("PLAN-YI-EARLY", "ALLOC-CONSENT-TEST")
        service.register_commitment(
            "CMM-YI-01", "CLASS-YI-02", "T-SHEN-0900", "AUTH-SHEN-YI-1-2",
            1, 2, "09:00", "09:15", "08:40", "PLAN-YI-EARLY",
        )
        service.teach_segment("CMM-YI-01")
        service.register_commitment(
            "CMM-YI-02", "CLASS-YI-02", "T-GU-0915", "AUTH-GU-YI-3-4",
            3, 4, "09:15", "09:30", "08:40", "PLAN-YI-EARLY",
        )

        with self.assertRaises(ConsentError):
            service.teach_segment("CMM-YI-02")
        # 学生尚未同意后段时，前段记录必须原样保留，后段不得被打成已读。
        self.assertEqual([step.ordinal for step in service.steps], [1, 2])

        # 同意边界停在第1手节点，与实际讲到的第2手节点不符。
        wrong_consent = service.record_consent(
            "CONSENT-WRONG-BOUNDARY",
            "CLASS-YI-02",
            "T-SHEN-0900",
            "T-GU-0915",
            after_step=1,
            time="09:14",
            statement="边界错配",
        )
        wrong_consent.node_id = yi_path.node_id_at(1)  # record_consent 已按 after_step 派生
        with self.assertRaises(ConsentError):
            service.teach_segment("CMM-YI-02", consent_id="CONSENT-WRONG-BOUNDARY")
        self.assertEqual([step.ordinal for step in service.steps], [1, 2])

        service.record_consent(
            "CONSENT-YI-OK",
            "CLASS-YI-02",
            "T-SHEN-0900",
            "T-GU-0915",
            after_step=2,
            time="09:14",
            statement="按实际第2手节点同意接讲",
        )
        steps = service.teach_segment("CMM-YI-02", consent_id="CONSENT-YI-OK")
        self.assertEqual([step.ordinal for step in steps], [3, 4])
        self.assertTrue(service.class_complete("CLASS-YI-02"))

    def test_daily_podium_allows_only_one_plan_and_no_overlapping_booking(self):
        service = build_desk_service(self.public)
        service.select_plan("PLAN-YI-EARLY", "ALLOC-PODIUM-TEST")
        with self.assertRaises(PodiumConflictError):
            service.select_plan("PLAN-JIA-10-FULL", "ALLOC-JIA-SECOND")

        service.register_commitment(
            "CMM-YI-01", "CLASS-YI-02", "T-SHEN-0900", "AUTH-SHEN-YI-1-2",
            1, 2, "09:00", "09:15", "08:40", "PLAN-YI-EARLY",
        )
        with self.assertRaises(PodiumConflictError):
            service.register_commitment(
                "CMM-YI-OVERLAP",
                "CLASS-YI-02",
                "T-SHEN-0900",
                "AUTH-SHEN-YI-1-2",
                1, 2,
                "09:10", "09:14",
                "08:41",
                "PLAN-YI-EARLY",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
