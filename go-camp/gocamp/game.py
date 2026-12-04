"""带私史的对局记录与整盘同形禁例（positional superko）。

同形禁例是*有状态*的：能否落某一手，不仅取决于当前盘，还取决于这条私史
曾经出现过哪些局面。两份走到同一当前盘的私谱，可以因此对同一手给出
不同的准/禁结论——这正是只公开残局时离线裁判无法自决的原因。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .board import BLACK, Board, IllegalMove, Play, opponent


@dataclass
class MoveRecord:
    """一手落子的可审计记录。"""

    play: Play
    captured: int
    position_id: str  # 落子并提子后的局面指纹


class RepetitionViolation(IllegalMove):
    """触发整盘同形禁例：目标局面曾在本私史中出现。"""


@dataclass
class GameRecord:
    """一条完整私史：起始盘、每一手、曾出现的局面集合、累计提子数。"""

    size: int
    setup: Board
    next_color: int
    moves: list[MoveRecord] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    captured_black: int = 0  # 黑方被提走的子数（白提黑）
    captured_white: int = 0  # 白方被提走的子数（黑提白）

    @classmethod
    def new(cls, size: int = 5, first: int = BLACK) -> "GameRecord":
        board = Board(size)
        record = cls(size=size, setup=board, next_color=first)
        record.seen.add(board.position_id())
        return record

    @classmethod
    def from_setup(cls, setup: Board, next_color: int) -> "GameRecord":
        """从一个获准作为开局的局面开题（私史只含该根局面）。"""
        record = cls(size=setup.size, setup=setup.clone(), next_color=next_color)
        record.seen.add(setup.position_id())
        return record

    # ---- 状态 -----------------------------------------------------
    @property
    def board(self) -> Board:
        return self.replay_board()

    def replay_board(self) -> Board:
        board = self.setup.clone()
        for rec in self.moves:
            if not rec.play.is_pass():
                board, _ = board.play(rec.play)
        return board

    def published_captures(self) -> dict:
        """合同允许公布的提子数：双方累计被提子数。"""
        return {"black_captured": self.captured_black, "white_captured": self.captured_white}

    # ---- 落子 -----------------------------------------------------
    def is_repetition(self, board_after: Board) -> bool:
        return board_after.position_id() in self.seen

    def legal_plays(self) -> list[Play]:
        """同形禁例下当前真正可走的全部着法（含虚着）。"""
        result: list[Play] = []
        for play in self.replay_board().raw_legal_moves(self.next_color):
            if play.is_pass():
                result.append(play)
                continue
            board_after, _ = self.replay_board().play(play)
            if not self.is_repetition(board_after):
                result.append(play)
        return result

    def check_play(self, play: Play) -> None:
        """只检查不落子，区分基本禁着与同形禁例。"""
        current = self.replay_board()
        if play.color != self.next_color:
            raise IllegalMove(f"轮到 {self.next_color}，不能由 {play.color} 落子")
        if play.is_pass():
            return
        board_after, _ = current.play(play)  # 基本规则不过会抛 IllegalMove
        if self.is_repetition(board_after):
            raise RepetitionViolation(
                f"落 {play.point} 后重现旧局 {board_after.position_id()}，整盘同形禁例禁止"
            )

    def play(self, play: Play) -> MoveRecord:
        self.check_play(play)
        current = self.replay_board()
        if play.is_pass():
            board_after = current
            captured = 0
        else:
            board_after, captured = current.play(play)
        pos_id = board_after.position_id()
        self.seen.add(pos_id)
        rec = MoveRecord(play=play, captured=captured, position_id=pos_id)
        self.moves.append(rec)
        if captured:
            if play.color == BLACK:
                self.captured_white += captured
            else:
                self.captured_black += captured
        self.next_color = opponent(self.next_color)
        return rec

    def append_unchecked(self, play: Play) -> MoveRecord:
        """回放外来源时使用：执行基本规则但不套用同形禁例。

        离线裁定新走的提子时，本地只做基本围棋规则检查；同形问题交给
        见证或挂起流程，不能让本地记录替旧私史下结论。
        """
        current = self.replay_board()
        if play.is_pass():
            board_after, captured = current, 0
        else:
            board_after, captured = current.play(play)
        pos_id = board_after.position_id()
        self.seen.add(pos_id)
        rec = MoveRecord(play=play, captured=captured, position_id=pos_id)
        self.moves.append(rec)
        if captured:
            if play.color == BLACK:
                self.captured_white += captured
            else:
                self.captured_black += captured
        self.next_color = opponent(self.next_color)
        return rec

    def tail_branch(self, length: int, root: Optional[Board] = None,
                    next_color: Optional[int] = None) -> "GameRecord":
        """截取末尾 ``length`` 手作为可外借的公开分支，旧私史留在馆内。"""
        if length < 0 or length > len(self.moves):
            raise ValueError("截取长度超出私史范围")
        if root is None:
            # 默认回放到分支起点，作为新根（仅盘面，不带旧 seen 集合）。
            root = self.setup.clone()
            for rec in self.moves[: len(self.moves) - length]:
                if not rec.play.is_pass():
                    root, _ = root.play(rec.play)
            color = self.moves[len(self.moves) - length].play.color if length else self.next_color
        else:
            color = self.next_color if next_color is None else next_color
        branch = GameRecord.from_setup(root, color)
        for rec in self.moves[len(self.moves) - length:]:
            branch.append_unchecked(rec.play)
        return branch
