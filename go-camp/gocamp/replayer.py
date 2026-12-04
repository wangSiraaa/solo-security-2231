"""离线落子器：按导出的 SGF/分支逐手实际落子，而不是只读文本。

回放只执行基本围棋规则（轮流、占点、自杀、提子）并复算提子数；
同形禁例不在回放器内裁决——它依赖私史，应由收件席结合见证处理。
"""
from __future__ import annotations

from dataclasses import dataclass

from .board import BLACK, Board, Play
from .sgf import ImportedGame


@dataclass
class ReplayedBranch:
    index: int
    moves: int
    final_board: Board
    total_captured: int
    per_move_captures: list[int]


class Replayer:
    """逐手实际落子的回放器，任何一手基本规则不合法即整体失败。"""

    def replay(self, imported: ImportedGame, branch_index: int) -> ReplayedBranch:
        line = imported.lines[branch_index]
        board = imported.setup.clone()
        color = imported.next_color
        total = 0
        per_move: list[int] = []
        for play in line:
            if play.color != color:
                raise ValueError(
                    f"分支 {branch_index} 轮次不符：期望 {color}，实际 {play.color}"
                )
            if play.is_pass():
                per_move.append(0)
            else:
                board, captured = board.play(play)
                per_move.append(captured)
                total += captured
            color = 3 - color
        return ReplayedBranch(
            index=branch_index, moves=len(line), final_board=board,
            total_captured=total, per_move_captures=per_move,
        )

    def replay_all(self, imported: ImportedGame) -> list[ReplayedBranch]:
        return [self.replay(imported, i) for i in range(len(imported.lines))]
