"""在小棋盘的基本规则着法图上搜索整盘同形复现对。

做法：对 (盘面, 轮次) 状态做广度优先遍历，忽略同形禁例；第一次走到
*已访问过的局面*时，沿 parent 指针重建两条通向同一盘面的路径——
一条含复现、一条只以该盘面开题，正好对应合同里的两份私谱。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Optional

from .board import BLACK, Board, Play
from .game import GameRecord, RepetitionViolation
from .board import IllegalMove


@dataclass
class RepetitionPair:
    """同盘异史的一对私谱。"""

    record_a: GameRecord          # 含复现循环的完整私史
    record_b: GameRecord          # 仅以 A 的当前盘开题的短私史
    trigger: Play                 # 在 A 中触发同形、在 B 中合法的一手
    repeated_position: str        # 被重现的旧局面指纹
    first_seen_index: int         # 该旧局面第一次出现时的历史下标

    @property
    def shared_board(self) -> Board:
        return self.record_a.replay_board()


def find_repetition_pair(size: int = 5, node_cap: int = 200_000) -> Optional[RepetitionPair]:
    """BFS 着法图，返回找到的第一个位置复现对。"""
    start = Board(size)
    start_key = (start.position_id(), BLACK)
    # parent[状态] = (前驱状态, 从 predecessor 走到该状态的那手 Play)
    parent: dict[tuple[str, int], Optional[tuple[tuple[str, int], Play]]] = {
        start_key: None
    }
    boards: dict[str, Board] = {start.position_id(): start}
    queue: deque[tuple[str, int]] = deque([start_key])
    visited_nodes = 0

    while queue and visited_nodes < node_cap:
        pos_id, color = queue.popleft()
        visited_nodes += 1
        board = boards[pos_id]
        for play in board.raw_legal_moves(color):
            if play.is_pass():
                continue  # 虚着不改变盘面，复现演示只看落子
            nxt, _captured = board.play(play)
            nxt_id = nxt.position_id()
            next_key = (nxt_id, 3 - color)
            boards.setdefault(nxt_id, nxt)
            if next_key not in parent:
                parent[next_key] = ((pos_id, color), play)
                queue.append(next_key)
                continue
            # 着法图中出现回边：nxt_id 是此前已出现的局面。
            cycle_play = Play(color, play.point)
            pair = _build_pair(
                size=size,
                start_key=start_key,
                parent=parent,
                current_key=(pos_id, color),
                repeated_id=nxt_id,
                cycle_play=cycle_play,
            )
            if pair is not None:
                return pair
    return None


def _build_pair(size, start_key, parent, current_key, repeated_id,
                cycle_play) -> Optional[RepetitionPair]:
    path = _path_to(start_key, parent, current_key)
    if not path:
        return None
    record = GameRecord.new(size=size, first=BLACK)
    first_seen_index: Optional[int] = None
    for index, play in enumerate(path, start=1):
        board_after, _ = record.replay_board().play(play)
        if board_after.position_id() == repeated_id and first_seen_index is None:
            first_seen_index = index
        record.append_unchecked(play)
    # 触发手必须在基本规则下成立，保证“同形”是唯一的禁止理由。
    try:
        record.replay_board().play(cycle_play)
    except IllegalMove:
        return None
    if first_seen_index is None:
        return None
    current = record.replay_board()
    short = GameRecord.from_setup(current, record.next_color)
    return RepetitionPair(
        record_a=record,
        record_b=short,
        trigger=cycle_play,
        repeated_position=repeated_id,
        first_seen_index=first_seen_index,
    )


def _path_to(start_key, parent, target_key) -> list[Play]:
    """从起点沿 parent 指针还原到 target 的着手序列。"""
    plays: list[Play] = []
    key = target_key
    while key != start_key:
        edge = parent.get(key)
        if edge is None:
            return []
        prev_key, play = edge
        plays.append(play)
        key = prev_key
    plays.reverse()
    return plays


def build_equivalent_records(pair: RepetitionPair) -> tuple[GameRecord, GameRecord]:
    """整理成两条同盘私史 H1/H2，并断言当前盘逐点相同。"""
    h1, h2 = pair.record_a, pair.record_b
    assert h1.replay_board().grid == h2.replay_board().grid
    return h1, h2


def second_legal_response(record: GameRecord, reserved: Play) -> Optional[Play]:
    """找一手不同于保留着法的*实着*合法应对，用于“两种合法应对的基础课”。

    虚着落子后仍是根局面，会被本地重复规则直接拦下，不能作为离线
    准/禁见证的演示候选，故这里只在实着里挑不同落点。
    """
    for play in record.legal_plays():
        if play.is_pass():
            continue
        if play.point != reserved.point:
            return play
    return None


def verify_pair(pair: RepetitionPair) -> dict:
    """自检：同一手在 A 禁、在 B 准，且当前盘一致。"""
    h1, h2 = pair.record_a, pair.record_b
    a_blocked = False
    try:
        h1.check_play(pair.trigger)
    except RepetitionViolation:
        a_blocked = True
    b_ok = True
    try:
        h2.check_play(pair.trigger)
    except IllegalMove:
        b_ok = False
    return {
        "same_board": h1.replay_board().grid == h2.replay_board().grid,
        "trigger_blocked_in_long_history": a_blocked,
        "trigger_allowed_in_short_history": b_ok,
        "seen_size_long": len(h1.seen),
        "seen_size_short": len(h2.seen),
    }
