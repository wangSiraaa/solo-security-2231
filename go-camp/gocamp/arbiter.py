"""馆方受托裁判与离馆后的离线收件席。

- :class:`Arbiter` 留在馆内，持有私史与签名密钥；只按练习题族和答询
  名额出具**有范围的准/禁见证**，私史本身不出馆。
- :class:`OfflineJudge` 是教练带走的教具：能离线复核基本合法性与提子、
  裁定本地重复；涉及旧私史的局面只凭见证下结论，无见证即挂起。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .attestation import (
    ALLOWED,
    FORBIDDEN,
    Attestation,
    AttestationError,
    fresh_nonce,
)
from .board import BLACK, Board, IllegalMove, Play, opponent
from .game import GameRecord, RepetitionViolation
import time

PENDING = "pending"
LOCAL_DENIED = "locally_forbidden"


class QuotaExceeded(Exception):
    """单课答询名额用尽——这条路线不能预签所有争点。"""


class ScopeViolation(Exception):
    """见证被用在练习题族或获准根之外。"""


@dataclass
class Family:
    """一道练习题族：获准根局面集合 + 有限答询名额。"""

    family_id: str
    size: int
    licensed_roots: dict[str, Board]
    root_next_color: dict[str, int]
    query_quota: int
    queries_used: int = 0
    reusable: bool = False  # 可换题教具：开放全套，不受单课名额限制


class Arbiter:
    """馆内裁判：保管私史，按范围签发见证。"""

    def __init__(self, signing_key: bytes):
        self._key = signing_key
        self._records: dict[str, GameRecord] = {}
        self._families: dict[str, Family] = {}

    # ---- 私史入库（不出馆） ---------------------------------------
    def register_record(self, label: str, record: GameRecord) -> None:
        if label in self._records:
            raise ValueError(f"私谱代号已存在: {label}")
        self._records[label] = record

    def register_family(self, family_id: str, size: int,
                        roots: dict[str, Board], root_next_color: dict[str, int],
                        query_quota: int, reusable: bool = False) -> Family:
        family = Family(
            family_id=family_id,
            size=size,
            licensed_roots=dict(roots),
            root_next_color=dict(root_next_color),
            query_quota=query_quota,
            reusable=reusable,
        )
        self._families[family_id] = family
        return family

    def licensed_root_ids(self, family_id: str) -> frozenset[str]:
        return frozenset(self._families[family_id].licensed_roots)

    # ---- 有范围见证签发 -------------------------------------------
    def issue(self, family_id: str, record_label: str,
              subject_id: Optional[str] = None,
              anonymous: bool = False,
              include_captures: bool = False) -> Attestation:
        family = self._families[family_id]
        record = self._records[record_label]
        root_id = record.setup.position_id()
        if root_id not in family.licensed_roots:
            raise ScopeViolation(
                f"私谱 {record_label} 的根 {root_id[:12]} 不在族 {family_id} 获准根内"
            )
        if not family.reusable:
            if family.queries_used >= family.query_quota:
                raise QuotaExceeded(
                    f"族 {family_id} 答询名额 {family.query_quota} 已用尽"
                )
            family.queries_used += 1
        if subject_id is None:
            # 默认查询“当前盘的下一手若回到当前盘”这一类候选，调用方通常显式给候选。
            raise ValueError("必须指定候选复现局面 subject_id")
        verdict = FORBIDDEN if subject_id in record.seen else ALLOWED
        att = Attestation(
            family_id=family_id,
            root_id=root_id,
            subject_id=subject_id,
            verdict=verdict,
            issued_at=time.time_ns(),
            nonce=fresh_nonce(),
            # 匿名见证只用根指纹定位私史，不把内部私谱代号写进外借包。
            record_label=None if anonymous else record_label,
            # 提子数是独立公布字段：默认不带，避免等价私谱的口径差异外泄。
            published_captures=record.published_captures() if include_captures else None,
        )
        return att.sign(self._key)

    # ---- 外借包：不含私史 -----------------------------------------
    def export_package(self, family_id: str,
                       attestations: list[Attestation]) -> dict:
        family = self._families[family_id]
        for att in attestations:
            att.verify(self._key)
            if att.family_id != family_id:
                raise ScopeViolation("见证不属于该练习题族")
            if att.root_id not in family.licensed_roots:
                raise ScopeViolation("见证绑定的根不在获准集合内")
        return {
            "format": "gocamp-offline/1",
            "rule": "positional-superko",
            "family_id": family_id,
            "size": family.size,
            "reusable": family.reusable,
            "licensed_roots": [
                {
                    "root_id": root_id,
                    "next_color": family.root_next_color[root_id],
                    "grid": board.grid,
                }
                for root_id, board in sorted(family.licensed_roots.items())
            ],
            "attestations": [att.to_dict() for att in attestations],
            # 注意：不含任何 GameRecord 的 moves / seen，旧私史留馆。
        }


@dataclass
class Ruling:
    """收件席对一手棋的裁定。"""

    play: Play
    accepted: bool
    reason: str
    captured: int = 0
    subject_id: str = ""
    attestation: Optional[Attestation] = None


class OfflineJudge:
    """离馆后的本地裁定器，只信任验签通过且在范围内的见证。"""

    def __init__(self, package: dict, verify_key: bytes):
        self.package = package
        self._key = verify_key
        self.family_id = package["family_id"]
        self.size = package["size"]
        self.roots: dict[str, Board] = {}
        self.root_next_color: dict[str, int] = {}
        for entry in package["licensed_roots"]:
            board = Board(self.size)
            board.grid = [row[:] for row in entry["grid"]]
            if board.position_id() != entry["root_id"]:
                raise AttestationError("外借包根局面指纹不自洽")
            self.roots[entry["root_id"]] = board
            self.root_next_color[entry["root_id"]] = entry["next_color"]
        self.attestations: dict[tuple[str, str], Attestation] = {}
        for data in package["attestations"]:
            att = Attestation.from_dict(data)
            att.verify(verify_key)
            if att.family_id != self.family_id:
                raise ScopeViolation("见证族号不匹配")
            if att.root_id not in self.roots:
                raise ScopeViolation("见证根不在外借包获准根内")
            self.attestations[(att.root_id, att.subject_id)] = att
        # 离馆后本地会话：同根可开多个并行会话（同一局面的不同应对各走各的）。
        self._sessions: dict[tuple[str, int], GameRecord] = {}
        self._session_seq = 0

    def start_session(self, root_id: str) -> tuple[str, int]:
        """在获准根上开题，返回 (root_id, 会话句柄)。"""
        if root_id not in self.roots:
            raise ScopeViolation(f"根 {root_id[:12]} 未获许可，不能开题")
        self._session_seq += 1
        handle = (root_id, self._session_seq)
        session = GameRecord.from_setup(self.roots[root_id], self.root_next_color[root_id])
        self._sessions[handle] = session
        return handle

    def session(self, handle: tuple[str, int]) -> GameRecord:
        if handle not in self._sessions:
            raise ScopeViolation("未知会话句柄")
        return self._sessions[handle]

    def adjudicate(self, handle: tuple[str, int], play: Play) -> Ruling:
        """裁定离馆后新走出的一手。"""
        root_id, _seq = handle
        session = self.session(handle)
        # 1) 基本围棋规则（占点/越界/自杀/轮次），不合法直接拒；同形判断分开做。
        try:
            if play.color != session.next_color:
                raise IllegalMove("轮次不符")
            if play.is_pass():
                board_after, captured = session.replay_board(), 0
            else:
                board_after, captured = session.replay_board().play(play)
        except IllegalMove as exc:
            return Ruling(play=play, accepted=False, reason=f"基本规则不合法: {exc}")

        subject_id = board_after.position_id()
        # 虚着不改变盘面，不参与同形判定，直接记入会话并换手。
        if play.is_pass():
            session.append_unchecked(play)
            return Ruling(play=play, accepted=True, reason=ALLOWED,
                          captured=0, subject_id=subject_id)
        # 2) 本地重复：离馆后自己走过的局面，收件席可直接裁定。
        if subject_id in session.seen:
            return Ruling(play=play, accepted=False, reason=LOCAL_DENIED,
                          captured=captured, subject_id=subject_id)
        # 3) 旧私史重合问题：只认范围内见证。
        att = self.attestations.get((root_id, subject_id))
        if att is None:
            return Ruling(play=play, accepted=False, reason=PENDING,
                          captured=captured, subject_id=subject_id)
        if att.verdict == FORBIDDEN:
            return Ruling(play=play, accepted=False, reason=FORBIDDEN,
                          captured=captured, subject_id=subject_id,
                          attestation=att)
        # ALLOWED：落子并由本地记录提子。
        session.append_unchecked(play)
        return Ruling(play=play, accepted=True, reason=ALLOWED,
                      captured=captured, subject_id=subject_id,
                      attestation=att)

    def accept_pending(self, handle: tuple[str, int], play: Play,
                       supplemental: Attestation) -> Ruling:
        """补来见证后，重新裁定此前挂起的一手。"""
        root_id, _seq = handle
        supplemental.verify(self._key)
        if supplemental.family_id != self.family_id or supplemental.root_id != root_id:
            raise ScopeViolation("补件超出本族/本根范围")
        self.attestations[(root_id, supplemental.subject_id)] = supplemental
        return self.adjudicate(handle, play)
