"""SGF 导出/导入：已交分支可用普通棋谱阅读器打开，回放器可复核。

只用标准 SGF 属性（GM/SZ/AB/AW/B/W/C），自定义元信息放进 GC 注释，
普通阅读器会忽略未知/注释内容。导入时强制根局面是外借包内的获准根，
未许可的旧私谱不能附在根节点上。
"""
from __future__ import annotations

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
    main = _line_to_nodes(lines[0], comments)
    root.children.extend(main)
    for line in lines[1:]:
        # 分支首节点直接挂根，避免产生空节点 (; ;...)。
        root.children.extend(_line_to_nodes(line, None))
    return _serialize([root])


def _line_to_nodes(plays: list[Play], comments: Optional[list[str]]) -> list[SgfNode]:
    nodes = []
    for i, play in enumerate(plays):
        node = SgfNode()
        token = _color_token(play.color)
        node.add(token, "" if play.is_pass() else _encode_point(play.point))
        if comments and i < len(comments):
            node.add("C", comments[i])
        nodes.append(node)
    return nodes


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
