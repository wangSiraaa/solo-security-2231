"""合同不变量测试（标准库 unittest，无需第三方依赖）。"""
import unittest

from gocamp.arbiter import (
    LOCAL_DENIED,
    PENDING,
    Arbiter,
    OfflineJudge,
    QuotaExceeded,
    ScopeViolation,
)
from gocamp.attestation import ALLOWED, FORBIDDEN, AttestationError
from gocamp.board import BLACK, WHITE, Board, IllegalMove, Play
from gocamp.fixtures import (
    FAMILY_ID,
    build_offline_judge,
    build_scenario,
    issue_training_attestations,
)
from gocamp.game import GameRecord, RepetitionViolation
from gocamp.search import find_repetition_pair, verify_pair
from gocamp.sgf import export_sgf, import_sgf, replay_lines

KEY = b"unit-test-key"


class BoardRuleTests(unittest.TestCase):
    def test_capture_group(self):
        # 逐手构造白两子竖列 a2-a3，黑收紧到仅剩 b2 一口气后落 b2 提两子。
        # 坐标 (row,col)，a 列=col0；a3=(0,0) a2=(1,0) a1=(2,0)，b2=(1,1)。
        b = Board(3)
        seq = [
            (BLACK, (2, 1)),  # b1
            (WHITE, (1, 0)),  # a2
            (BLACK, (2, 2)),  # c1
            (WHITE, (0, 0)),  # a3（与 a2 连成两子）
            (BLACK, (2, 0)),  # a1：堵住下方出路
            (WHITE, (0, 2)),  # 白他处投子
            (BLACK, (0, 1)),  # b3：堵住上方出路
        ]
        for color, p in seq:
            b, _ = b.play(Play(color, p))
        # 白块 a2/a3 此刻仅剩 b2=(1,1) 一口气。
        group, liberties = b.group_at((1, 0))
        self.assertEqual(liberties, 1)
        after, captured = b.play(Play(BLACK, (1, 1)))
        self.assertEqual(captured, 2)
        self.assertEqual(after.at((1, 0)), 0)
        self.assertEqual(after.at((0, 0)), 0)

    def test_suicide_forbidden(self):
        # 黑占住中心 (1,1) 的四口气，白落中心即无气且无对方可提。
        b = Board(3)
        seq = [
            (BLACK, (0, 1)), (WHITE, (0, 0)),
            (BLACK, (1, 0)), (WHITE, (0, 2)),
            (BLACK, (1, 2)), (WHITE, (2, 0)),
            (BLACK, (2, 1)),
        ]
        for color, p in seq:
            b, _ = b.play(Play(color, p))
        with self.assertRaises(IllegalMove):
            b.play(Play(WHITE, (1, 1)))

    def test_occupied_and_turn(self):
        rec = GameRecord.new(size=3)
        rec.play(Play(BLACK, (0, 0)))
        with self.assertRaises(IllegalMove):
            rec.play(Play(WHITE, (0, 0)))
        with self.assertRaises(IllegalMove):
            rec.play(Play(BLACK, (0, 1)))  # 轮次应为白


class RepetitionPairTests(unittest.TestCase):
    def test_same_board_different_verdicts(self):
        pair = find_repetition_pair(size=3)
        self.assertIsNotNone(pair)
        info = verify_pair(pair)
        self.assertTrue(info["same_board"])
        self.assertTrue(info["trigger_blocked_in_long_history"])
        self.assertTrue(info["trigger_allowed_in_short_history"])
        self.assertGreater(info["seen_size_long"], info["seen_size_short"])

        with self.assertRaises(RepetitionViolation):
            pair.record_a.check_play(pair.trigger)
        # 短私史下同一手必须通过（同形是唯一阻碍）。
        pair.record_b.check_play(pair.trigger)


class ScenarioAndAttestationTests(unittest.TestCase):
    def setUp(self):
        self.scn = build_scenario()
        self.atts = issue_training_attestations(self.scn)

    def test_package_leaks_no_private_history(self):
        package = self.scn.arbiter.export_package(FAMILY_ID, self.atts)
        # 外借包只含根盘、族号、见证；不得含着法序列或 seen 集合。
        serialized = repr(package)
        self.assertNotIn("moves", serialized)
        self.assertNotIn("seen", serialized)
        for att in package["attestations"]:
            self.assertIsNone(att["record_label"])  # 私谱代号不外露
            self.assertIsNone(att["published_captures"])  # 提子口径默认不外露

    def test_offline_two_responses_both_adjudicated(self):
        judge = build_offline_judge(self.scn, self.atts)
        r1 = self.scn.root_shared.position_id()
        h1 = judge.start_session(r1)
        h2 = judge.start_session(r1)
        ra = judge.adjudicate(h1, self.scn.trigger)
        rb = judge.adjudicate(h2, self.scn.alternative)
        self.assertTrue(ra.accepted)
        self.assertTrue(rb.accepted)

    def test_trigger_forbidden_under_long_history_root(self):
        # 同一候选局面，在空盘根（绑 H1 长私史）下的见证必须是“禁”。
        judge = build_offline_judge(self.scn, self.atts)
        r0 = self.scn.root_empty.position_id()
        key = (r0, self.scn.trigger_subject)
        self.assertIn(key, judge.attestations)
        self.assertEqual(judge.attestations[key].verdict, FORBIDDEN)
        r1 = self.scn.root_shared.position_id()
        self.assertEqual(
            judge.attestations[(r1, self.scn.trigger_subject)].verdict, ALLOWED
        )

    def test_pending_then_supplement(self):
        scn = build_scenario(quota=8)
        atts = issue_training_attestations(scn)[:2]
        judge = build_offline_judge(scn, atts)
        r1 = scn.root_shared.position_id()
        handle = judge.start_session(r1)
        ruling = judge.adjudicate(handle, scn.alternative)
        self.assertFalse(ruling.accepted)
        self.assertEqual(ruling.reason, PENDING)
        supp = scn.arbiter.issue(
            FAMILY_ID, "H2-short-history",
            scn.alternative_subject, anonymous=True,
        )
        ok = judge.accept_pending(handle, scn.alternative, supp)
        self.assertTrue(ok.accepted)

    def test_local_repetition_needs_no_attestation(self):
        judge = build_offline_judge(self.scn, self.atts)
        r1 = self.scn.root_shared.position_id()
        handle = judge.start_session(r1)
        judge.adjudicate(handle, self.scn.trigger)
        # 找一个目标已在会话 seen 中的回着手。
        sess = judge.session(handle)
        board = sess.replay_board()
        found = False
        for p in board.raw_legal_moves(sess.next_color):
            if p.is_pass():
                continue
            after, _ = board.play(p)
            if after.position_id() in sess.seen:
                ruling = judge.adjudicate(handle, p)
                self.assertFalse(ruling.accepted)
                self.assertEqual(ruling.reason, LOCAL_DENIED)
                found = True
                break
        self.assertTrue(found)

    def test_tampered_attestation_rejected(self):
        package = self.scn.arbiter.export_package(FAMILY_ID, self.atts)
        package["attestations"][0]["verdict"] = ALLOWED  # 篡改
        with self.assertRaises(AttestationError):
            OfflineJudge(package, KEY)

    def test_wrong_key_rejected(self):
        package = self.scn.arbiter.export_package(FAMILY_ID, self.atts)
        with self.assertRaises(AttestationError):
            OfflineJudge(package, b"wrong-key")

    def test_quota_blocks_extra_queries(self):
        scn = build_scenario(quota=1)
        scn.arbiter.issue(FAMILY_ID, "H2-short-history",
                          scn.trigger_subject, anonymous=True)
        with self.assertRaises(QuotaExceeded):
            scn.arbiter.issue(FAMILY_ID, "H2-short-history",
                              scn.alternative_subject, anonymous=True)

    def test_reusable_family_has_no_quota(self):
        scn = build_scenario()
        scn.arbiter._families[FAMILY_ID].reusable = True
        scn.arbiter._families[FAMILY_ID].query_quota = 0
        for _ in range(10):
            scn.arbiter.issue(FAMILY_ID, "H2-short-history",
                              scn.trigger_subject, anonymous=True)

    def test_unlicensed_root_cannot_open_session(self):
        judge = build_offline_judge(self.scn, self.atts)
        with self.assertRaises(ScopeViolation):
            judge.start_session("pos:nonexistent")


class SgfTests(unittest.TestCase):
    def test_roundtrip_and_rogue_rejected(self):
        scn = build_scenario()
        judge = build_offline_judge(scn, issue_training_attestations(scn))
        r1 = scn.root_shared.position_id()
        sgf = export_sgf(
            scn.root_shared, scn.root_shared_color,
            [[scn.trigger], [scn.alternative]],
            FAMILY_ID, r1,
        )
        imported = import_sgf(sgf, judge=judge)
        self.assertEqual(len(imported.lines), 2)
        finals = replay_lines(imported)
        self.assertEqual(len(finals), 2)

        rogue = export_sgf(scn.root_shared, scn.root_shared_color,
                           [[scn.trigger]], "other-family", "pos:rogue")
        with self.assertRaises(ScopeViolation):
            import_sgf(rogue, judge=judge)

    def test_reader_can_open_without_judge(self):
        scn = build_scenario()
        sgf = export_sgf(
            scn.root_shared, scn.root_shared_color,
            [[scn.trigger]], FAMILY_ID,
            scn.root_shared.position_id(),
        )
        imported = import_sgf(sgf)  # 不给裁判：普通阅读器路径
        self.assertEqual(imported.setup.grid, scn.root_shared.grid)


class HistoryAndReplayTests(unittest.TestCase):
    def test_changing_history_flips_verdict(self):
        scn = build_scenario()
        att_long = scn.arbiter.issue(
            FAMILY_ID, "H1-full-history", scn.trigger_subject, anonymous=True
        )
        att_short = scn.arbiter.issue(
            FAMILY_ID, "H2-short-history", scn.trigger_subject, anonymous=True
        )
        self.assertEqual(att_long.verdict, FORBIDDEN)
        self.assertEqual(att_short.verdict, ALLOWED)
        # 同一 subject，区别只在绑定的根（即背后的私史）。
        self.assertEqual(att_long.subject_id, att_short.subject_id)
        self.assertNotEqual(att_long.root_id, att_short.root_id)

    def test_replayer_applies_captures(self):
        from gocamp.replayer import Replayer
        scn = build_scenario()
        sgf = export_sgf(
            scn.root_shared, scn.root_shared_color,
            [[scn.trigger], [scn.alternative]],
            FAMILY_ID, scn.root_shared.position_id(),
        )
        judge = build_offline_judge(scn, issue_training_attestations(scn))
        imported = import_sgf(sgf, judge=judge)
        branches = Replayer().replay_all(imported)
        self.assertEqual(branches[0].total_captured, 1)
        self.assertEqual(branches[1].total_captured, 0)
        # 终盘必须与收件席裁定接受后的盘面一致。
        handle = judge.start_session(scn.root_shared.position_id())
        ruling = judge.adjudicate(handle, scn.trigger)
        self.assertTrue(ruling.accepted)
        self.assertEqual(
            branches[0].final_board.grid,
            judge.session(handle).replay_board().grid,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
