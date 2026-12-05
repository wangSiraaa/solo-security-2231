"""SGF 导出/导入：已交分支可用普通棋谱阅读器打开，回放器可复核。

只用标准 SGF 属性（GM/SZ/AB/AW/B/W/C），自定义元信息放进 GC 注释，
普通阅读器会忽略未知/注释内容。导入时强制根局面是外借包内的获准根，
未许可的旧私谱不能附在根节点上。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Optional

from .arbiter import OfflineJudge, ScopeViolation
from .board import BLACK, WHITE, Board, Play

GAME_INFO_MARK = "gocamp-family"


def _encode_point(point) -> str:
    r, c = point
    return chr(ord("a") + c) + chr(ord("a") + r)


def _decode_point(text: str, size: int):
    if text == "" or text == "tt":  # SGF 虚着
        return None
    c = ord(text[0]) - ord("a")
    r = ord(text[1]) - ord("a")
    if not (0 <= r < size and 0 <= c < size):
        raise ValueError(f"SGF 坐标越界: {text!r}")
    return (r, c)


def _color_token(color: int) -> str:
    return "B" if color == BLACK else "W"


def _stone_additions(board: Board) -> tuple[list[str], list[str]]:
    black, white = [], []
    for r in range(board.size):
        for c in range(board.size):
            value = board.at((r, c))
            if value == BLACK:
                black.append(_encode_point((r, c)))
            elif value == WHITE:
                white.append(_encode_point((r, c)))
    return black, white


@dataclass
class SgfNode:
    props: dict[str, list[str]] = field(default_factory=dict)
    children: list["SgfNode"] = field(default_factory=list)

    def add(self, key: str, value: str) -> None:
        self.props.setdefault(key, []).append(value)


def export_sgf(setup: Board, next_color: int, lines: list[list[Play]],
               family_id: str, root_id: str, comments: Optional[list[str]] = None) -> str:
    """导出一棵 SGF 树：共享根 + 若干条已交分支（着法序列）。"""
    root = SgfNode()
    root.add("GM", "1")
    root.add("FF", "4")
    root.add("SZ", str(setup.size))
    root.add("AP", "gocamp:1")
    root.add("GC", f"{GAME_INFO_MARK}={family_id};root={root_id};next={next_color}")
    black, white = _stone_additions(setup)
    for p in black:
        root.add("AB", p)
    for p in white:
        root.add("AW", p)

    if not lines:
        return _serialize([root])
    # 第一条作为主线，其余作为根节点下的并列分支。
    main_head = _line_to_chain(lines[0], comments)
    if main_head is not None:
        root.children.append(main_head)
    for line in lines[1:]:
        # 每条输入序列必须保持为一条父子链；不能把链上的每一手都挂成根的兄弟。
        head = _line_to_chain(line, None)
        if head is not None:
            root.children.append(head)
    return _serialize([root])


def _line_to_chain(plays: list[Play], comments: Optional[list[str]]) -> Optional[SgfNode]:
    """把一条有序着法序列建成 SGF 节点链，返回链首节点。"""
    head: Optional[SgfNode] = None
    previous: Optional[SgfNode] = None
    for i, play in enumerate(plays):
        node = SgfNode()
        token = _color_token(play.color)
        node.add(token, "" if play.is_pass() else _encode_point(play.point))
        if comments and i < len(comments):
            node.add("C", comments[i])
        if head is None:
            head = node
        if previous is not None:
            previous.children.append(node)
        previous = node
    return head


def _serialize(roots: list[SgfNode]) -> str:
    out = []

    def walk(nodes: list[SgfNode], top: bool):
        for node in nodes:
            out.append(";")
            for key, values in node.props.items():
                for value in values:
                    out.append(f"{key}[{_escape(value)}]")
            if len(node.children) > 1:
                for child in node.children:
                    out.append("(")
                    walk([child], False)
                    out.append(")")
            elif node.children:
                walk(node.children, False)

    out.append("(")
    walk(roots, True)
    out.append(")")
    return "".join(out)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("]", "\\]")


# ---- 最小 SGF 解析器（满足本项目导出文件） -------------------------

def _parse(text: str) -> list[SgfNode]:
    i = 0
    n = len(text)

    def skip_ws():
        nonlocal i
        while i < n and text[i].isspace():
            i += 1

    def parse_tree() -> SgfNode:
        nonlocal i
        skip_ws()
        assert text[i] == "("
        i += 1
        root_node = None
        seq_anchor = None
        while i < n and text[i] != ")":
            skip_ws()
            if text[i] == "(":  # 分支
                child = parse_tree()
                if seq_anchor is not None:
                    seq_anchor.children.append(child)
                else:
                    raise ValueError("分支前缺少节点")
                continue
            if text[i] == ";":
                node = parse_node()
                if root_node is None:
                    root_node = node
                    seq_anchor = node
                else:
                    seq_anchor.children.append(node)
                    seq_anchor = node
        assert text[i] == ")"
        i += 1
        return root_node

    def parse_node() -> SgfNode:
        nonlocal i
        assert text[i] == ";"
        i += 1
        node = SgfNode()
        while i < n:
            skip_ws()
            if i >= n or text[i] in ";()":
                break
            key = ""
            while i < n and text[i].isalpha():
                key += text[i]
                i += 1
            if not key:
                break
            skip_ws()
            while i < n and text[i] == "[":
                i += 1
                value = []
                while i < n and text[i] != "]":
                    if text[i] == "\\":
                        i += 1
                    value.append(text[i])
                    i += 1
                i += 1  # 跳过 ]
                node.add(key, "".join(value))
        return node

    trees = []
    skip_ws()
    while i < n:
        trees.append(parse_tree())
        skip_ws()
    return trees


@dataclass
class ImportedGame:
    family_id: str
    root_id: str
    next_color: int
    setup: Board
    lines: list[list[Play]]


def play_canonical(play: Play) -> str:
    """一手在路径中的稳定文本（颜色 + SGF 坐标；虚着单独标识）。"""
    if play.is_pass():
        return f"{_color_token(play.color)}[pass]"
    return f"{_color_token(play.color)}[{_encode_point(play.point)}]"


def moves_canonical(moves: list[Play]) -> str:
    return "|".join(play_canonical(play) for play in moves)


def _fingerprint(prefix: str) -> str:
    return hashlib.sha1(prefix.encode("utf-8")).hexdigest()[:16]


def step_node_id(root_id: str, prefix: list[Play]) -> str:
    """由根指纹和从根开始的完整有序前缀派生节点身份。

    同一前缀在不同导出/服务中得到同一 node_id；仅坐标相同而父路径不同的手
    会得到不同 node_id，因此不能把“碰到同一着”误算成同一枝进度。
    """
    body = root_id + "\n" + moves_canonical(prefix)
    return f"node:{_fingerprint(body)}"


def branch_path_id(root_id: str, moves: list[Play]) -> str:
    body = root_id + "\n" + moves_canonical(moves)
    return f"path:{_fingerprint(body)}"


@dataclass(frozen=True)
class PathStep:
    ordinal: int  # 从根之后第 1 手开始，1-based
    play: Play
    node_id: str


@dataclass(frozen=True)
class BranchPath:
    """一条可验证路径：语义枝号 + 根 + 有序步 + 每步的路径节点身份。"""

    route_id: str
    root_id: str
    steps: tuple[PathStep, ...]
    path_id: str

    @classmethod
    def from_moves(cls, route_id: str, root_id: str, moves: list[Play]) -> "BranchPath":
        steps: list[PathStep] = []
        prefix: list[Play] = []
        for ordinal, play in enumerate(moves, start=1):
            prefix.append(play)
            steps.append(PathStep(ordinal, play, step_node_id(root_id, prefix)))
        return cls(
            route_id=route_id,
            root_id=root_id,
            steps=tuple(steps),
            path_id=branch_path_id(root_id, moves),
        )

    @property
    def moves(self) -> list[Play]:
        return [step.play for step in self.steps]

    def step(self, ordinal: int) -> PathStep:
        if not 1 <= ordinal <= len(self.steps):
            raise IndexError(f"枝 {self.route_id} 没有第 {ordinal} 手（共 {len(self.steps)} 手）")
        return self.steps[ordinal - 1]

    def node_id_at(self, ordinal: int) -> str:
        """第 ordinal 手落子后的节点；ordinal=0 表示原根。"""
        if ordinal == 0:
            return self.root_id
        return self.step(ordinal).node_id

    def prefix(self, last_ordinal: int) -> "BranchPath":
        if not 0 <= last_ordinal <= len(self.steps):
            raise IndexError("前缀长度超出路径")
        return BranchPath(
            route_id=self.route_id,
            root_id=self.root_id,
            steps=self.steps[:last_ordinal],
            path_id=branch_path_id(self.root_id, self.moves[:last_ordinal]),
        )

    def common_prefix_length(self, other: "BranchPath") -> int:
        if self.root_id != other.root_id:
            return 0
        count = 0
        for left, right in zip(self.steps, other.steps):
            if left.node_id != right.node_id or left.play != right.play:
                break
            count += 1
        return count

    def fork_after(self, other: "BranchPath") -> int:
        """两条路径共同连续到第几手之后分叉。"""
        return self.common_prefix_length(other)

    def segment(self, start_ordinal: int, end_ordinal: int) -> "PathSegment":
        return PathSegment(self, start_ordinal, end_ordinal)


@dataclass(frozen=True)
class PathSegment:
    """一条路径上的连续教学段（闭区间步号），边界节点可独立核验。"""

    path: BranchPath
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 1 or self.end < self.start or self.end > len(self.path.steps):
            raise ValueError(f"非法教学段: {self.start}-{self.end} for {self.path.route_id}")

    @property
    def route_id(self) -> str:
        return self.path.route_id

    @property
    def steps(self) -> tuple[PathStep, ...]:
        return self.path.steps[self.start - 1 : self.end]

    @property
    def from_node_id(self) -> str:
        return self.path.node_id_at(self.start - 1)

    @property
    def to_node_id(self) -> str:
        return self.path.node_id_at(self.end)

    @property
    def segment_id(self) -> str:
        return f"seg:{self.path.route_id}:{self.start}-{self.end}:{self.to_node_id[:16]}"

    def contains_step(self, ordinal: int, node_id: str) -> bool:
        return self.start <= ordinal <= self.end and self.path.step(ordinal).node_id == node_id


def paths_from_imported(imported: ImportedGame, route_ids: Optional[list[str]] = None) -> list[BranchPath]:
    """把导入后的每条有序线恢复成带稳定节点身份的路径。"""
    paths: list[BranchPath] = []
    for index, line in enumerate(imported.lines):
        route_id = route_ids[index] if route_ids and index < len(route_ids) else f"line-{index + 1}"
        paths.append(BranchPath.from_moves(route_id, imported.root_id, line))
    return paths


def import_sgf(text: str, judge: Optional[OfflineJudge] = None) -> ImportedGame:
    """解析 SGF 并（在给定收件席时）强制根节点为获准根。"""
    trees = _parse(text)
    if len(trees) != 1:
        raise ValueError("只接受单棵 SGF 树")
    root = trees[0]
    size = int(root.props["SZ"][0])
    setup = Board(size)
    for value in root.props.get("AB", []):
        point = _decode_point(value, size)
        setup.grid[point[0]][point[1]] = BLACK
    for value in root.props.get("AW", []):
        point = _decode_point(value, size)
        setup.grid[point[0]][point[1]] = WHITE

    gc = "".join(root.props.get("GC", []))
    meta = dict(kv.split("=", 1) for kv in gc.split(";") if "=" in kv)
    family_id = meta.get(GAME_INFO_MARK, "")
    root_id = meta.get("root", setup.position_id())
    next_color = int(meta.get("next", str(BLACK)))

    if judge is not None:
        if family_id != judge.family_id:
            raise ScopeViolation("SGF 练习题族与外借包不符，禁止挂载")
        if root_id not in judge.roots or setup.position_id() != root_id:
            raise ScopeViolation("SGF 根节点不是获准根，未许可旧谱不能附上")

    lines: list[list[Play]] = []

    def collect(node: SgfNode, acc: list[Play]):
        for token, values in node.props.items():
            if token not in ("B", "W"):
                continue
            color = BLACK if token == "B" else WHITE
            point = _decode_point(values[0], size)
            acc.append(Play(color, point))
        if not node.children:
            lines.append(acc)
            return
        for child in node.children:
            collect(child, acc[:])

    for child in root.children:
        collect(child, [])
    if not root.children:
        lines.append([])
    return ImportedGame(
        family_id=family_id, root_id=root_id, next_color=next_color,
        setup=setup, lines=lines,
    )


def replay_lines(imported: ImportedGame) -> list[Board]:
    """回放器逐线复核，返回每条分支的终盘。"""
    finals = []
    for line in imported.lines:
        board = imported.setup.clone()
        color = imported.next_color
        for play in line:
            if play.color != color:
                raise ValueError("SGF 轮次与声明的 next_color 不一致")
            if not play.is_pass():
                board, _ = board.play(play)
            color = 3 - color
        finals.append(board)
    return finals
