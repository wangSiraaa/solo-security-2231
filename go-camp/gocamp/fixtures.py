"""确定性训练样例：构造同盘异史的两份私谱与可离线完成的练习族。

样例冻结在 3 路棋盘（BFS 可秒级复现）：
- 私谱 H1：从空盘出发的完整私史，含一次位置复现；
- 私谱 H2：只以 H1 的当前盘开题，私史仅含根；
- 两者当前盘逐点相同、公布提子数相同，但对同一手触发棋给出不同结论。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .arbiter import Arbiter, Family, OfflineJudge
from .attestation import ALLOWED, FORBIDDEN, Attestation
from .board import BLACK, Board, Play
from .game import GameRecord
from .search import RepetitionPair, find_repetition_pair, second_legal_response

FAMILY_ID = "camp-2026-ko-01"


@dataclass
class Scenario:
    pair: RepetitionPair
    h1: GameRecord
    h2: GameRecord
    root_empty: Board
    root_shared: Board
    root_shared_color: int
    public_line: list[Play]          # 获准公开的、从空盘到共享盘的着法
    trigger: Play
    trigger_subject: str             # 触发手落子后的局面指纹
    alternative: Play
    alternative_subject: str
    arbiter: Arbiter
    family: Family


def build_scenario(size: int = 3, quota: int = 4) -> Scenario:
    pair = find_repetition_pair(size=size)
    if pair is None:
        raise RuntimeError(f"{size} 路棋盘未找到复现对")
    h1, h2 = pair.record_a, pair.record_b
    shared = h1.replay_board()
    next_color = h1.next_color
    assert shared.grid == h2.replay_board().grid
    # 提子数是合同允许公布的字段，但长/短私史的累计口径不同：
    # H2 从根开题，历史提子不计入其私史；外借包各自只带自己的公布口径。

    root_empty = Board(size)
    public_line = [rec.play for rec in h1.moves]
    trigger = pair.trigger
    trigger_board, _ = shared.play(trigger)
    trigger_subject = trigger_board.position_id()
    assert trigger_subject == pair.repeated_position

    alternative = second_legal_response(h2, trigger)
    if alternative is None:
        raise RuntimeError("共享盘上找不到第二种合法应对")
    alt_board, _ = shared.play(alternative)
    alternative_subject = alt_board.position_id()

    key = b"training-archive-demo-key"
    arbiter = Arbiter(key)
    arbiter.register_record("H1-full-history", h1)
    arbiter.register_record("H2-short-history", h2)
    family = arbiter.register_family(
        family_id=FAMILY_ID,
        size=size,
        roots={root_empty.position_id(): root_empty, shared.position_id(): shared},
        root_next_color={root_empty.position_id(): BLACK, shared.position_id(): next_color},
        query_quota=quota,
    )
    return Scenario(
        pair=pair, h1=h1, h2=h2,
        root_empty=root_empty, root_shared=shared,
        root_shared_color=next_color,
        public_line=public_line, trigger=trigger,
        trigger_subject=trigger_subject,
        alternative=alternative, alternative_subject=alternative_subject,
        arbiter=arbiter, family=family,
    )


def issue_training_attestations(scn: Scenario) -> list[Attestation]:
    """按单课答询名额，取齐两种合法应对所需的有范围见证。

    根 R0（空盘）绑定 H1 私史，根 R1（共享盘）绑定 H2 私史；
    见证只含根/候选局面指纹与准禁结论，不含着法序列。
    """
    arb = scn.arbiter
    r0 = scn.root_empty.position_id()
    r1 = scn.root_shared.position_id()
    atts = [
        # 触发手：在 H1 长私史下禁，在 H2 短私史下准——同盘异史的核心。
        # 匿名见证只用“根指纹 + 候选指纹”定位，不把 H1/H2 内部代号写进外借包。
        arb.issue(FAMILY_ID, "H1-full-history", scn.trigger_subject, anonymous=True),
        arb.issue(FAMILY_ID, "H2-short-history", scn.trigger_subject, anonymous=True),
        # 第二种合法应对：两种私史下均不在 seen 中，均为准。
        arb.issue(FAMILY_ID, "H1-full-history", scn.alternative_subject, anonymous=True),
        arb.issue(FAMILY_ID, "H2-short-history", scn.alternative_subject, anonymous=True),
    ]
    # 健全性检查：同一候选、不同根（私史），结论可以不同。
    by_key = {(a.root_id, a.subject_id): a.verdict for a in atts}
    assert by_key[(r0, scn.trigger_subject)] == FORBIDDEN
    assert by_key[(r1, scn.trigger_subject)] == ALLOWED
    return atts


def build_offline_judge(scn: Scenario,
                        attestations: list[Attestation]) -> OfflineJudge:
    package = scn.arbiter.export_package(FAMILY_ID, attestations)
    return OfflineJudge(package, b"training-archive-demo-key")
