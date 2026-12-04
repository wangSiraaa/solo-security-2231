"""小棋盘围棋核心：轮流落子、无气连块提去、局面规范化标识。

只实现训练营合同需要的最小规则面：
- 固定小棋盘，黑白轮流（调用方负责轮转）；
- 落子后先提走无气的对方连块，再判己方自杀；
- 不实现贴目、数目；同形禁例放在 :mod:`gocamp.game` 层处理。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Tuple

EMPTY = 0
BLACK = 1
WHITE = 2

Coord = Tuple[int, int]


def opponent(color: int) -> int:
    if color == BLACK:
        return WHITE
    if color == WHITE:
        return BLACK
    raise ValueError(f"不是棋子颜色: {color!r}")


@dataclass(frozen=True)
class Play:
    """一手落子；``point`` 为 ``None`` 表示虚着（pass）。"""

    color: int
    point: Optional[Coord]

    def is_pass(self) -> bool:
        return self.point is None


class Board:
    """固定尺寸的棋盘，网格用 ``grid[row][col]`` 存储。"""

    def __init__(self, size: int = 5):
        if size < 1 or size > 9:
            raise ValueError("训练棋盘只支持 1..9 路")
        self.size = size
        self.grid = [[EMPTY] * size for _ in range(size)]

    # ---- 基本读写 -------------------------------------------------
    def clone(self) -> "Board":
        other = Board(self.size)
        other.grid = [row[:] for row in self.grid]
        return other

    def in_bounds(self, point: Coord) -> bool:
        r, c = point
        return 0 <= r < self.size and 0 <= c < self.size

    def at(self, point: Coord) -> int:
        r, c = point
        return self.grid[r][c]

    def _set(self, point: Coord, color: int) -> None:
        r, c = point
        self.grid[r][c] = color

    # ---- 连块与气 -------------------------------------------------
    def group_at(self, start: Coord) -> Tuple[frozenset[Coord], int]:
        """返回 ``start`` 处同色连块的点集与该连块的气数。"""
        color = self.at(start)
        if color == EMPTY:
            raise ValueError("空点上没有连块")
        seen = {start}
        stack = [start]
        liberties: set[Coord] = set()
        while stack:
            point = stack.pop()
            for nbr in self._neighbors(point):
                value = self.at(nbr)
                if value == EMPTY:
                    liberties.add(nbr)
                elif value == color and nbr not in seen:
                    seen.add(nbr)
                    stack.append(nbr)
        return frozenset(seen), len(liberties)

    def _neighbors(self, point: Coord) -> Iterable[Coord]:
        r, c = point
        if r > 0:
            yield (r - 1, c)
        if r + 1 < self.size:
            yield (r + 1, c)
        if c > 0:
            yield (r, c - 1)
        if c + 1 < self.size:
            yield (r, c + 1)

    # ---- 落子（不做同形判断） -------------------------------------
    def play(self, play: Play) -> "Board":
        """在克隆盘上执行一手，返回新盘与被提的子数。"""
        if play.is_pass():
            return self.clone(), 0
        point = play.point
        if not self.in_bounds(point):
            raise IllegalMove(f"越界落点: {point}")
        if self.at(point) != EMPTY:
            raise IllegalMove(f"该点已有棋子: {point}")

        nxt = self.clone()
        nxt._set(point, play.color)
        captured = 0
        # 先提走落子后无气的对方连块。
        for nbr in list(nxt._neighbors(point)):
            if nxt.at(nbr) == opponent(play.color):
                group, liberties = nxt.group_at(nbr)
                if liberties == 0:
                    for stone in group:
                        nxt._set(stone, EMPTY)
                    captured += len(group)
        # 再判己方连块：无气即自杀，本训练规则禁止。
        _, liberties = nxt.group_at(point)
        if liberties == 0:
            raise IllegalMove(f"{play.color} 落在 {point} 后己方无气（自杀禁着）")
        return nxt, captured

    def raw_legal_moves(self, color: int) -> list[Play]:
        """枚举围棋基本规则（除同形禁例外）全部合法的落子与虚着。"""
        moves: list[Play] = [Play(color, None)]
        for r in range(self.size):
            for c in range(self.size):
                point = (r, c)
                if self.at(point) != EMPTY:
                    continue
                try:
                    self.play(Play(color, point))
                except IllegalMove:
                    continue
                moves.append(Play(color, point))
        return moves

    # ---- 规范化标识 -----------------------------------------------
    def position_id(self) -> str:
        """盘面子集指纹（不含轮次信息），整盘同形禁例据此判定。"""
        rows = ("".join(str(v) for v in row) for row in self.grid)
        body = "/".join(rows)
        return f"pos:{body}:{hashlib_sha1(body)}"

    def text(self) -> str:
        glyph = {EMPTY: ".", BLACK: "X", WHITE: "O"}
        lines = []
        for r, row in enumerate(self.grid):
            lines.append(f"{self.size - r:>2} " + " ".join(glyph[v] for v in row))
        cols = "   " + " ".join("ABCDEFGHJ"[: self.size][c] for c in range(self.size))
        lines.append(cols)
        return "\n".join(lines)


class IllegalMove(Exception):
    """基本围棋规则下不合法的一手（自杀、占点、越界）。"""


def hashlib_sha1(body: str) -> str:
    import hashlib

    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]
