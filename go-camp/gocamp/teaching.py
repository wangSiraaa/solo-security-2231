"""讲台路径、授权、换师同意、讲位占用与授课进度台账。

这条模块把题目中的“讲台合同”落成可执行、可序列化、可按班号查询的服务：

- 所有进度都引用 :class:`gocamp.sgf.BranchPath` 上的有序节点，而不是只看坐标；
- 教师只能登记其授权覆盖的 ``(枝号, 步号区间, 时间窗)``；
- 接讲必须从该班已连续讲到的下一手开始，不能跳步，也不能把另一枝的同坐标手
  计成本枝进度；
- 换师必须有与“实际讲到的节点”对齐的学生同意记录；
- 当日现场讲位只做一次日级分配；选中一套现场方案后，不能再开第二套现场方案；
- 台账可 JSON 落盘并原样读回，验收者可用班号查具名教师与讲到的段。

本模块只依赖标准库和项目内 SGF/落子器；不引入第三方服务。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from .board import Play
from .fixtures import FAMILY_ID, build_offline_judge, build_scenario, issue_training_attestations
from .replayer import Replayer
from .sgf import (
    BranchPath,
    PathStep,
    export_sgf,
    import_sgf,
    paths_from_imported,
)

DAY = "2026-12-05"
DEFAULT_LEDGER_PATH = "/tmp/gocamp-teaching-ledger.json"
ON_SITE = "onsite_podium"
REGULAR_DESK = "regular_desk"

# 同一棵公开谱上的四条合法路径。坐标为 (row, col)，SGF 编码见 sgf._encode_point。
# 共享前两手正是开篇所说“两条应对有一段相同”的两步连续枝。
COMMON_TWO: list[Play] = [
    Play(color=2, point=(0, 1)),  # W B3 / SGF ba：共享第一手
    Play(color=1, point=(2, 2)),  # B C1 / SGF cc：共享第二手
]
COMMON_ONE: list[Play] = [COMMON_TWO[0]]
JIA_TAIL: list[Play] = [
    Play(color=2, point=(2, 0)),  # W A1：甲枝在共享两后手分叉
    Play(color=1, point=(0, 2)),  # B C3：提两子
]
YI_TAIL: list[Play] = [
    Play(color=2, point=(1, 0)),  # W A2：乙枝在同一分叉点选另一手
    Play(color=1, point=(2, 0)),  # B A1
]
BING_BRANCH: list[Play] = [
    Play(color=2, point=(2, 0)),  # W A1：与甲枝第 3 手同坐标，但父路径不同
    Play(color=1, point=(2, 2)),  # B C1：与共享第 2 手同坐标，但父路径不同
]
JIA_PATH_MOVES = COMMON_TWO + JIA_TAIL
YI_PATH_MOVES = COMMON_TWO + YI_TAIL


# ---- 异常与时间工具 -------------------------------------------------------


class TeachingError(Exception):
    """讲台业务错误基类。"""


class PathVerificationError(TeachingError):
    """路径/节点身份与原谱分叉不一致。"""


class AuthorizationError(TeachingError):
    """教师没有对应枝步与时间的带教许可。"""


class ConsentError(TeachingError):
    """换师缺少或错配学生同意记录。"""


class ProgressSequenceError(TeachingError):
    """接讲试图跳过未讲步骤或重复落账。"""


class PodiumConflictError(TeachingError):
    """当日讲位已分配给另一套现场方案或时段冲突。"""


class LedgerError(TeachingError):
    """台账序列化/读回失败。"""


def parse_hm(value: str) -> int:
    hour, minute = value.split(":", 1)
    return int(hour) * 60 + int(minute)


def format_hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def add_minutes(value: str, delta: int) -> str:
    return format_hm(parse_hm(value) + delta)


def window_covers(window: tuple[str, str], start: str, end: str) -> bool:
    return parse_hm(window[0]) <= parse_hm(start) and parse_hm(end) <= parse_hm(window[1])


def intervals_overlap(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    return max(parse_hm(start_a), parse_hm(start_b)) < min(parse_hm(end_a), parse_hm(end_b))


def go_coord(point: Optional[tuple[int, int]], size: int = 3) -> str:
    if point is None:
        return "pass"
    row, col = point
    columns = "ABCDEFGHJ"
    return f"{columns[col]}{size - row}"


def play_label(play: Play, size: int = 3) -> str:
    color = "黑" if play.color == 1 else "白"
    return f"{color} {go_coord(play.point, size)}"


# ---- 台账数据结构 ---------------------------------------------------------


@dataclass(frozen=True)
class TimeWindow:
    start: str
    end: str


@dataclass
class Teacher:
    teacher_id: str
    name: str
    windows: tuple[TimeWindow, ...]

    def available(self, start: str, end: str) -> bool:
        return any(window_covers((w.start, w.end), start, end) for w in self.windows)


@dataclass
class Authorization:
    auth_id: str
    teacher_id: str
    repertoire_id: str
    route_id: str
    start_step: int
    end_step: int
    windows: tuple[TimeWindow, ...]

    def covers(
        self,
        repertoire_id: str,
        route_id: str,
        start_step: int,
        end_step: int,
        start_time: str,
        end_time: str,
    ) -> bool:
        if self.repertoire_id != repertoire_id or self.route_id != route_id:
            return False
        if not (self.start_step <= start_step and end_step <= self.end_step):
            return False
        return any(window_covers((w.start, w.end), start_time, end_time) for w in self.windows)


@dataclass
class ClassSession:
    class_id: str
    name: str
    student: str
    route_id: str
    accepted_mode: str  # full_branch 或 segmented_handoff
    arrival_at: str
    leave_at: Optional[str]
    windows: tuple[TimeWindow, ...]


@dataclass
class ConsentRecord:
    consent_id: str
    class_id: str
    student: str
    from_teacher_id: str
    to_teacher_id: str
    route_id: str
    after_step: int
    node_id: str
    time: str
    statement: str
    agreed: bool = True


@dataclass
class Commitment:
    commitment_id: str
    class_id: str
    route_id: str
    teacher_id: str
    auth_id: str
    start_step: int
    end_step: int
    start_time: str
    end_time: str
    registered_at: str
    plan_id: str
    channel: str = ON_SITE
    status: str = "REGISTERED"  # REGISTERED / FULFILLED


@dataclass
class TaughtStep:
    record_id: str
    class_id: str
    route_id: str
    ordinal: int
    node_id: str
    play: Play
    teacher_id: str
    teacher_name: str
    commitment_id: str
    taught_at: str
    consent_id: Optional[str] = None


@dataclass
class TeachingRequest:
    request_id: str
    class_id: str
    route_id: str
    desired_start: str
    desired_end: str
    candidate_teacher_id: str
    candidate_auth_id: str
    received_at: str
    status: str = "RECEIVED"
    destination: Optional[str] = None
    reason: Optional[str] = None
    decision_at: Optional[str] = None


@dataclass
class PodiumOccupation:
    occupation_id: str
    allocation_id: str
    plan_id: str
    commitment_id: str
    class_id: str
    teacher_id: str
    start_time: str
    end_time: str
    status: str = "BOOKED"  # BOOKED / FULFILLED


@dataclass
class Podium:
    podium_id: str
    day: str
    allocation_id: Optional[str] = None
    plan_id: Optional[str] = None
    occupations: list[PodiumOccupation] = field(default_factory=list)

    def allocate_day(self, plan_id: str, allocation_id: str) -> str:
        """日级唯一讲位：同一方案可续占；另一套方案直接拒绝。"""
        if self.allocation_id is not None and self.plan_id != plan_id:
            raise PodiumConflictError(
                f"讲位 {self.podium_id} 当日已分配给方案 {self.plan_id}，"
                f"不能再为 {plan_id} 开第二套现场方案"
            )
        self.allocation_id = allocation_id
        self.plan_id = plan_id
        return allocation_id

    def assert_plan_allocated(self, plan_id: str) -> None:
        if self.allocation_id is None or self.plan_id != plan_id:
            raise PodiumConflictError(
                f"现场承诺所属方案 {plan_id} 尚未取得当日讲位；"
                f"当前讲位方案={self.plan_id or '无'}"
            )

    def assert_time_free(self, start: str, end: str, exclude_commitment: Optional[str] = None) -> None:
        for occupation in self.occupations:
            if occupation.commitment_id == exclude_commitment:
                continue
            if intervals_overlap(start, end, occupation.start_time, occupation.end_time):
                raise PodiumConflictError(
                    f"讲位时段 {start}-{end} 与已登记占用 "
                    f"{occupation.start_time}-{occupation.end_time}（{occupation.commitment_id}）冲突"
                )


@dataclass
class Plan:
    plan_id: str
    title: str
    class_id: str
    route_id: str
    mode: str
    created_at: str
    rationale: str
    selected: bool = False
    status: str = "PROPOSED"  # PROPOSED / SELECTED / EXECUTED / BLOCKED
    commitment_ids: list[str] = field(default_factory=list)
    consent_ids: list[str] = field(default_factory=list)


# ---- 教学服务 -------------------------------------------------------------


class TeachingService:
    """持有路径目录、授权、承诺、同意、已讲步骤、请求去向和讲位状态。"""

    def __init__(
        self,
        repertoire_id: str,
        paths: dict[str, BranchPath],
        teachers: Optional[dict[str, Teacher]] = None,
        authorizations: Optional[dict[str, Authorization]] = None,
        classes: Optional[dict[str, ClassSession]] = None,
    ) -> None:
        self.repertoire_id = repertoire_id
        self.paths = dict(paths)
        self.teachers: dict[str, Teacher] = teachers or {}
        self.authorizations: dict[str, Authorization] = authorizations or {}
        self.classes: dict[str, ClassSession] = classes or {}
        self.consents: list[ConsentRecord] = []
        self.commitments: dict[str, Commitment] = {}
        self.steps: list[TaughtStep] = []
        self.requests: dict[str, TeachingRequest] = {}
        self.plans: dict[str, Plan] = {}
        self.podium = Podium("PODIUM-MAIN", DAY)

    # ---- 基础登记 ---------------------------------------------------------

    def add_teacher(self, teacher: Teacher) -> None:
        self.teachers[teacher.teacher_id] = teacher

    def add_authorization(self, authorization: Authorization) -> None:
        self.authorizations[authorization.auth_id] = authorization

    def add_class(self, session: ClassSession) -> None:
        self.classes[session.class_id] = session

    def add_plan(self, plan: Plan) -> None:
        self.plans[plan.plan_id] = plan

    def path(self, route_id: str) -> BranchPath:
        try:
            return self.paths[route_id]
        except KeyError as exc:
            raise PathVerificationError(f"路径目录中没有枝 {route_id}，不能追到原分叉") from exc

    def submit_request(self, request: TeachingRequest) -> TeachingRequest:
        self.requests[request.request_id] = request
        return request

    def available_teachers(
        self,
        route_id: str,
        start_step: int,
        end_step: int,
        start_time: str,
        end_time: str,
    ) -> list[dict[str, str]]:
        """列出在指定时段同时持有该枝步许可且本人可用的具名教师。"""
        found: dict[str, dict[str, str]] = {}
        for auth in self.authorizations.values():
            if not auth.covers(
                self.repertoire_id, route_id, start_step, end_step, start_time, end_time
            ):
                continue
            teacher = self.teachers.get(auth.teacher_id)
            if teacher is None or not teacher.available(start_time, end_time):
                continue
            found[teacher.teacher_id] = {
                "teacher_id": teacher.teacher_id,
                "teacher_name": teacher.name,
                "auth_id": auth.auth_id,
            }
        return [found[key] for key in sorted(found)]

    def select_plan(self, plan_id: str, allocation_id: str) -> Plan:
        plan = self.plans.get(plan_id)
        if plan is None:
            raise TeachingError(f"方案不存在: {plan_id}")
        self.podium.allocate_day(plan_id, allocation_id)
        plan.selected = True
        plan.status = "SELECTED"
        return plan

    def record_consent(
        self,
        consent_id: str,
        class_id: str,
        from_teacher_id: str,
        to_teacher_id: str,
        after_step: int,
        time: str,
        statement: str,
        student: Optional[str] = None,
    ) -> ConsentRecord:
        session = self.classes.get(class_id)
        if session is None:
            raise TeachingError(f"班号不存在: {class_id}")
        if from_teacher_id == to_teacher_id:
            raise ConsentError("换师同意必须指向另一位教师")
        if from_teacher_id not in self.teachers or to_teacher_id not in self.teachers:
            raise AuthorizationError("同意记录中的教师未登记")
        path = self.path(session.route_id)
        if not 0 <= after_step <= len(path.steps):
            raise ConsentError(f"换师边界第 {after_step} 手超出枝 {session.route_id} 范围")
        node_id = path.node_id_at(after_step)
        consent = ConsentRecord(
            consent_id=consent_id,
            class_id=class_id,
            student=student or session.student,
            from_teacher_id=from_teacher_id,
            to_teacher_id=to_teacher_id,
            route_id=session.route_id,
            after_step=after_step,
            node_id=node_id,
            time=time,
            statement=statement,
        )
        self.consents.append(consent)
        plan = self._plan_for_class(class_id)
        if plan is not None and consent_id not in plan.consent_ids:
            plan.consent_ids.append(consent_id)
        return consent

    def _plan_for_class(self, class_id: str) -> Optional[Plan]:
        for plan in self.plans.values():
            if plan.class_id == class_id:
                return plan
        return None

    def register_commitment(
        self,
        commitment_id: str,
        class_id: str,
        teacher_id: str,
        auth_id: str,
        start_step: int,
        end_step: int,
        start_time: str,
        end_time: str,
        registered_at: str,
        plan_id: str,
        channel: str = ON_SITE,
    ) -> Commitment:
        session = self.classes.get(class_id)
        if session is None:
            raise TeachingError(f"班号不存在: {class_id}")
        teacher = self.teachers.get(teacher_id)
        if teacher is None:
            raise AuthorizationError(f"教师未登记: {teacher_id}")
        auth = self.authorizations.get(auth_id)
        if auth is None:
            raise AuthorizationError(f"带教许可不存在: {auth_id}")
        if auth.teacher_id != teacher_id:
            raise AuthorizationError("许可不属于该教师")
        path = self.path(session.route_id)
        if not (1 <= start_step <= end_step <= len(path.steps)):
            raise PathVerificationError(
                f"承诺步区间 {start_step}-{end_step} 超出 {session.route_id}（{len(path.steps)} 手）"
            )
        if not auth.covers(
            self.repertoire_id, session.route_id, start_step, end_step, start_time, end_time
        ):
            raise AuthorizationError(
                f"教师 {teacher.name}({teacher_id}) 无权在 {start_time}-{end_time} "
                f"带教 {session.route_id} 第 {start_step}-{end_step} 步"
            )
        if not teacher.available(start_time, end_time):
            raise AuthorizationError(f"教师 {teacher.name} 在 {start_time}-{end_time} 不可用")
        if not any(window_covers((w.start, w.end), start_time, end_time) for w in session.windows):
            raise TeachingError(f"班级 {class_id} 的在场/可上课时间不覆盖 {start_time}-{end_time}")
        if parse_hm(end_time) <= parse_hm(start_time):
            raise TeachingError("承诺结束时间必须晚于开始时间")
        if parse_hm(registered_at) > parse_hm(session.arrival_at):
            raise TeachingError(
                f"承诺 {commitment_id} 的登记时间 {registered_at} 晚于学员到台时间 "
                f"{session.arrival_at}；到台前必须先登记可兑现承诺"
            )
        if parse_hm(registered_at) > parse_hm(start_time):
            raise TeachingError(f"承诺 {commitment_id} 的登记时间晚于开讲时间")

        plan = self.plans.get(plan_id)
        if plan is None:
            raise TeachingError(f"方案不存在: {plan_id}")
        if plan.class_id != class_id or plan.route_id != session.route_id:
            raise TeachingError("承诺与方案的班号/枝号不一致")

        allocation_id: Optional[str] = None
        if channel == ON_SITE:
            # 先验授权与路径，再占唯一讲位；无权枝即使有空位也不能现场开讲。
            self.podium.assert_plan_allocated(plan_id)
            self.podium.assert_time_free(start_time, end_time)
            allocation_id = self.podium.allocation_id
        elif channel != REGULAR_DESK:
            raise TeachingError(f"未知授课通道: {channel}")

        commitment = Commitment(
            commitment_id=commitment_id,
            class_id=class_id,
            route_id=session.route_id,
            teacher_id=teacher_id,
            auth_id=auth_id,
            start_step=start_step,
            end_step=end_step,
            start_time=start_time,
            end_time=end_time,
            registered_at=registered_at,
            plan_id=plan_id,
            channel=channel,
        )
        self.commitments[commitment_id] = commitment
        plan.commitment_ids.append(commitment_id)
        if channel == ON_SITE and allocation_id is not None:
            self.podium.occupations.append(
                PodiumOccupation(
                    occupation_id=f"OCC-{commitment_id}",
                    allocation_id=allocation_id,
                    plan_id=plan_id,
                    commitment_id=commitment_id,
                    class_id=class_id,
                    teacher_id=teacher_id,
                    start_time=start_time,
                    end_time=end_time,
                )
            )
        return commitment

    # ---- 落已讲步骤 -------------------------------------------------------

    def taught_through(self, class_id: str) -> int:
        ordinals = {step.ordinal for step in self.steps if step.class_id == class_id}
        through = 0
        while through + 1 in ordinals:
            through += 1
        if ordinals and any(ordinal > through for ordinal in ordinals):
            raise ProgressSequenceError(f"班 {class_id} 的已讲步骤存在缺口，不能继续接讲")
        return through

    def _validate_handoff_consent(
        self,
        class_id: str,
        commitment: Commitment,
        through: int,
        consent_id: Optional[str],
    ) -> Optional[ConsentRecord]:
        if through == 0:
            return None
        last_step = max(
            (step for step in self.steps if step.class_id == class_id and step.ordinal == through),
            key=lambda step: step.record_id,
        )
        if commitment.teacher_id == last_step.teacher_id:
            return None
        if consent_id is None:
            raise ConsentError(
                f"班 {class_id} 从 {self.teachers[last_step.teacher_id].name} 换至 "
                f"{self.teachers[commitment.teacher_id].name}，必须提供学生同意换师记录"
            )
        consent = next((item for item in self.consents if item.consent_id == consent_id), None)
        if consent is None:
            raise ConsentError(f"同意记录不存在: {consent_id}")
        path = self.path(commitment.route_id)
        expected_node = path.node_id_at(through)
        checks = {
            "班号": consent.class_id == class_id,
            "枝号": consent.route_id == commitment.route_id,
            "原教师": consent.from_teacher_id == last_step.teacher_id,
            "接讲教师": consent.to_teacher_id == commitment.teacher_id,
            "边界步号": consent.after_step == through,
            "实际节点": consent.node_id == expected_node,
            "同意有效": consent.agreed,
            "同意早于开讲": parse_hm(consent.time) <= parse_hm(commitment.start_time),
        }
        failed = [name for name, ok in checks.items() if not ok]
        if failed:
            raise ConsentError(f"换师同意与实际接续依据不一致: {', '.join(failed)}")
        return consent

    def teach_segment(
        self,
        commitment_id: str,
        consent_id: Optional[str] = None,
    ) -> list[TaughtStep]:
        commitment = self.commitments.get(commitment_id)
        if commitment is None:
            raise TeachingError(f"授课承诺不存在: {commitment_id}")
        if commitment.status == "FULFILLED":
            raise ProgressSequenceError(f"承诺 {commitment_id} 已履约，不能重复落已讲步骤")

        session = self.classes[commitment.class_id]
        path = self.path(commitment.route_id)
        through = self.taught_through(commitment.class_id)
        if commitment.start_step != through + 1:
            raise ProgressSequenceError(
                f"接讲区间必须从已连续讲到的第 {through + 1} 手开始；"
                f"承诺却从第 {commitment.start_step} 手开始。接讲不能跳过未讲，"
                "也不能把另一枝碰巧相同的手计为进度"
            )
        existing = {step.ordinal for step in self.steps if step.class_id == commitment.class_id}
        for ordinal in range(commitment.start_step, commitment.end_step + 1):
            if ordinal in existing:
                raise ProgressSequenceError(f"第 {ordinal} 手已经有具名讲授记录")
            if ordinal > len(path.steps):
                raise PathVerificationError("承诺步超出原谱路径")

        # 执行时再次核验许可，防止承诺后授权口径变化。
        auth = self.authorizations[commitment.auth_id]
        if not auth.covers(
            self.repertoire_id,
            commitment.route_id,
            commitment.start_step,
            commitment.end_step,
            commitment.start_time,
            commitment.end_time,
        ):
            raise AuthorizationError("执行时发现教师许可不再覆盖该段")
        consent = self._validate_handoff_consent(commitment.class_id, commitment, through, consent_id)
        teacher = self.teachers[commitment.teacher_id]

        duration = parse_hm(commitment.end_time) - parse_hm(commitment.start_time)
        count = commitment.end_step - commitment.start_step + 1
        created: list[TaughtStep] = []
        for offset, ordinal in enumerate(range(commitment.start_step, commitment.end_step + 1)):
            step_path = path.step(ordinal)
            step_time = add_minutes(
                commitment.start_time,
                (offset + 1) * max(1, duration // (count + 1)),
            )
            record = TaughtStep(
                record_id=f"STEP-{commitment.class_id}-{ordinal:02d}",
                class_id=commitment.class_id,
                route_id=commitment.route_id,
                ordinal=ordinal,
                node_id=step_path.node_id,
                play=step_path.play,
                teacher_id=teacher.teacher_id,
                teacher_name=teacher.name,
                commitment_id=commitment.commitment_id,
                taught_at=step_time,
                consent_id=consent.consent_id if consent is not None else None,
            )
            self.steps.append(record)
            created.append(record)

        commitment.status = "FULFILLED"
        for occupation in self.podium.occupations:
            if occupation.commitment_id == commitment.commitment_id:
                occupation.status = "FULFILLED"
        plan = self.plans.get(commitment.plan_id)
        if plan is not None and self.class_complete(commitment.class_id):
            if all(
                self.commitments[cid].status == "FULFILLED"
                for cid in plan.commitment_ids
                if cid in self.commitments
            ):
                plan.status = "EXECUTED"
        return created

    def class_complete(self, class_id: str) -> bool:
        session = self.classes.get(class_id)
        if session is None:
            return False
        path = self.path(session.route_id)
        return self.taught_through(class_id) == len(path.steps) and len(
            {step.ordinal for step in self.steps if step.class_id == class_id}
        ) == len(path.steps)

    # ---- 查询与审计 -------------------------------------------------------

    def steps_for_class(self, class_id: str) -> list[TaughtStep]:
        return sorted(
            (step for step in self.steps if step.class_id == class_id),
            key=lambda step: step.ordinal,
        )

    def class_report(self, class_id: str) -> dict[str, Any]:
        session = self.classes.get(class_id)
        if session is None:
            raise TeachingError(f"班号不存在: {class_id}")
        path = self.path(session.route_id)
        steps = self.steps_for_class(class_id)
        through = self.taught_through(class_id)
        segment_reports: list[dict[str, Any]] = []
        for commitment_id, group in _group_by(self.steps_for_class(class_id), key=lambda s: s.commitment_id):
            commitment = self.commitments[commitment_id]
            teacher = self.teachers[commitment.teacher_id]
            segment_reports.append(
                {
                    "commitment_id": commitment_id,
                    "teacher_id": teacher.teacher_id,
                    "teacher_name": teacher.name,
                    "route_id": commitment.route_id,
                    "start_step": commitment.start_step,
                    "end_step": commitment.end_step,
                    "time_window": [commitment.start_time, commitment.end_time],
                    "channel": commitment.channel,
                    "status": commitment.status,
                    "consent_id": next((step.consent_id for step in group if step.consent_id), None),
                    "steps": [
                        {
                            "ordinal": step.ordinal,
                            "move": play_label(step.play),
                            "play": _play_dict(step.play),
                            "node_id": step.node_id,
                            "taught_at": step.taught_at,
                        }
                        for step in group
                    ],
                }
            )
        return {
            "class_id": class_id,
            "class_name": session.name,
            "student": session.student,
            "route_id": session.route_id,
            "path_id": path.path_id,
            "path_moves": [play_label(play) for play in path.moves],
            "accepted_mode": session.accepted_mode,
            "arrival_at": session.arrival_at,
            "leave_at": session.leave_at,
            "taught_through": through,
            "total_steps": len(path.steps),
            "complete": self.class_complete(class_id),
            "segments": segment_reports,
            "taught_steps": [_step_dict(step) for step in steps],
        }

    def podium_report(self) -> dict[str, Any]:
        return {
            "podium_id": self.podium.podium_id,
            "day": self.podium.day,
            "allocation_id": self.podium.allocation_id,
            "allocated_plan_id": self.podium.plan_id,
            "occupations": [asdict(item) for item in self.podium.occupations],
        }

    def request_report(self) -> list[dict[str, Any]]:
        return [asdict(request) for request in self.requests.values()]

    def audit(self) -> dict[str, Any]:
        return {
            "day": DAY,
            "repertoire_id": self.repertoire_id,
            "selected_plan_id": self.podium.plan_id,
            "podium": self.podium_report(),
            "classes": {class_id: self.class_report(class_id) for class_id in self.classes},
            "requests": self.request_report(),
            "consents": [asdict(item) for item in self.consents],
            "plans": [asdict(plan) for plan in self.plans.values()],
        }

    # ---- JSON 原样台账 -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": "gocamp-teaching-ledger/1",
            "day": DAY,
            "repertoire_id": self.repertoire_id,
            "paths": [_path_dict(path) for path in self.paths.values()],
            "teachers": [_teacher_dict(t) for t in self.teachers.values()],
            "authorizations": [_authorization_dict(a) for a in self.authorizations.values()],
            "classes": [_class_dict(c) for c in self.classes.values()],
            "consents": [asdict(c) for c in self.consents],
            "commitments": [asdict(c) for c in self.commitments.values()],
            "steps": [_step_dict(s) for s in self.steps],
            "requests": [asdict(r) for r in self.requests.values()],
            "plans": [asdict(p) for p in self.plans.values()],
            "podium": {
                "podium_id": self.podium.podium_id,
                "day": self.podium.day,
                "allocation_id": self.podium.allocation_id,
                "plan_id": self.podium.plan_id,
                "occupations": [asdict(o) for o in self.podium.occupations],
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TeachingService":
        try:
            paths = {item["route_id"]: _path_from_dict(item) for item in data["paths"]}
            service = cls(repertoire_id=data["repertoire_id"], paths=paths)
            service.teachers = {item["teacher_id"]: _teacher_from_dict(item) for item in data["teachers"]}
            service.authorizations = {
                item["auth_id"]: _authorization_from_dict(item) for item in data["authorizations"]
            }
            service.classes = {item["class_id"]: _class_from_dict(item) for item in data["classes"]}
            service.consents = [ConsentRecord(**item) for item in data["consents"]]
            service.commitments = {
                item["commitment_id"]: Commitment(**item) for item in data["commitments"]
            }
            service.steps = [_step_from_dict(item) for item in data["steps"]]
            service.requests = {
                item["request_id"]: TeachingRequest(**item) for item in data["requests"]
            }
            service.plans = {item["plan_id"]: Plan(**item) for item in data["plans"]}
            podium_data = data["podium"]
            service.podium = Podium(
                podium_id=podium_data["podium_id"],
                day=podium_data["day"],
                allocation_id=podium_data.get("allocation_id"),
                plan_id=podium_data.get("plan_id"),
                occupations=[PodiumOccupation(**item) for item in podium_data.get("occupations", [])],
            )
            return service
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise LedgerError(f"教学台账格式损坏，无法原样读回: {exc}") from exc

    @classmethod
    def load(cls, path: str | Path) -> "TeachingService":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise LedgerError(f"台账文件不存在: {path}") from exc
        except json.JSONDecodeError as exc:
            raise LedgerError(f"台账 JSON 损坏: {exc}") from exc
        return cls.from_dict(data)


def _group_by(items: list[TaughtStep], key) -> list[tuple[str, list[TaughtStep]]]:
    groups: list[tuple[str, list[TaughtStep]]] = []
    for item in items:
        group_key = key(item)
        if not groups or groups[-1][0] != group_key:
            groups.append((group_key, [item]))
        else:
            groups[-1][1].append(item)
    return groups


def _play_dict(play: Play) -> dict[str, Any]:
    return {"color": play.color, "point": list(play.point) if play.point is not None else None}


def _play_from_dict(data: dict[str, Any]) -> Play:
    point = data.get("point")
    return Play(color=int(data["color"]), point=tuple(point) if point is not None else None)


def _path_dict(path: BranchPath) -> dict[str, Any]:
    return {
        "route_id": path.route_id,
        "root_id": path.root_id,
        "path_id": path.path_id,
        "steps": [
            {
                "ordinal": step.ordinal,
                "node_id": step.node_id,
                "play": _play_dict(step.play),
            }
            for step in path.steps
        ],
    }


def _path_from_dict(data: dict[str, Any]) -> BranchPath:
    steps = tuple(
        PathStep(
            ordinal=int(item["ordinal"]),
            node_id=item["node_id"],
            play=_play_from_dict(item["play"]),
        )
        for item in data["steps"]
    )
    return BranchPath(
        route_id=data["route_id"],
        root_id=data["root_id"],
        steps=steps,
        path_id=data["path_id"],
    )


def _teacher_dict(teacher: Teacher) -> dict[str, Any]:
    return {
        "teacher_id": teacher.teacher_id,
        "name": teacher.name,
        "windows": [asdict(window) for window in teacher.windows],
    }


def _teacher_from_dict(data: dict[str, Any]) -> Teacher:
    return Teacher(
        teacher_id=data["teacher_id"],
        name=data["name"],
        windows=tuple(TimeWindow(**window) for window in data["windows"]),
    )


def _authorization_dict(auth: Authorization) -> dict[str, Any]:
    return {
        "auth_id": auth.auth_id,
        "teacher_id": auth.teacher_id,
        "repertoire_id": auth.repertoire_id,
        "route_id": auth.route_id,
        "start_step": auth.start_step,
        "end_step": auth.end_step,
        "windows": [asdict(window) for window in auth.windows],
    }


def _authorization_from_dict(data: dict[str, Any]) -> Authorization:
    return Authorization(
        auth_id=data["auth_id"],
        teacher_id=data["teacher_id"],
        repertoire_id=data["repertoire_id"],
        route_id=data["route_id"],
        start_step=int(data["start_step"]),
        end_step=int(data["end_step"]),
        windows=tuple(TimeWindow(**window) for window in data["windows"]),
    )


def _class_dict(session: ClassSession) -> dict[str, Any]:
    return {
        "class_id": session.class_id,
        "name": session.name,
        "student": session.student,
        "route_id": session.route_id,
        "accepted_mode": session.accepted_mode,
        "arrival_at": session.arrival_at,
        "leave_at": session.leave_at,
        "windows": [asdict(window) for window in session.windows],
    }


def _class_from_dict(data: dict[str, Any]) -> ClassSession:
    return ClassSession(
        class_id=data["class_id"],
        name=data["name"],
        student=data["student"],
        route_id=data["route_id"],
        accepted_mode=data["accepted_mode"],
        arrival_at=data["arrival_at"],
        leave_at=data.get("leave_at"),
        windows=tuple(TimeWindow(**window) for window in data["windows"]),
    )


def _step_dict(step: TaughtStep) -> dict[str, Any]:
    return {
        "record_id": step.record_id,
        "class_id": step.class_id,
        "route_id": step.route_id,
        "ordinal": step.ordinal,
        "node_id": step.node_id,
        "play": _play_dict(step.play),
        "move_label": play_label(step.play),
        "teacher_id": step.teacher_id,
        "teacher_name": step.teacher_name,
        "commitment_id": step.commitment_id,
        "taught_at": step.taught_at,
        "consent_id": step.consent_id,
    }


def _step_from_dict(data: dict[str, Any]) -> TaughtStep:
    return TaughtStep(
        record_id=data["record_id"],
        class_id=data["class_id"],
        route_id=data["route_id"],
        ordinal=int(data["ordinal"]),
        node_id=data["node_id"],
        play=_play_from_dict(data["play"]),
        teacher_id=data["teacher_id"],
        teacher_name=data["teacher_name"],
        commitment_id=data["commitment_id"],
        taught_at=data["taught_at"],
        consent_id=data.get("consent_id"),
    )


# ---- 公开棋谱复原与当日完整方案 ------------------------------------------


@dataclass
class PublicRepertoire:
    root_id: str
    root_color: int
    preservation_sgf: str
    preservation_paths: list[BranchPath]
    repertoire_sgf: str
    repertoire_paths: dict[str, BranchPath]
    preservation_replay: list[dict[str, Any]]
    repertoire_replay: list[dict[str, Any]]
    path_checks: dict[str, Any]


def build_public_repertoire() -> PublicRepertoire:
    """从既有公开样例取同一共享盘，导出“两步枝+一步枝”和三条授课枝并回读。"""
    scenario = build_scenario()
    root = scenario.root_shared
    root_id = root.position_id()
    root_color = scenario.root_shared_color

    preservation_sgf = export_sgf(
        root,
        root_color,
        [COMMON_TWO, COMMON_ONE],
        FAMILY_ID,
        root_id,
        comments=[
            "共享第一手 W B3：它本身也是那条一步枝的真实路径",
            "共享第二手 B C1：两步枝的第二手必须与第一手保持父子连续",
        ],
    )
    preservation_import = import_sgf(preservation_sgf)
    if len(preservation_import.lines) != 2:
        raise PathVerificationError("两步枝/一步枝回读后分支数不是 2")
    if preservation_import.lines[0] != COMMON_TWO:
        raise PathVerificationError("两步枝的连续两手在 SGF 往返后被拆散或改变")
    if preservation_import.lines[1] != COMMON_ONE:
        raise PathVerificationError("一步枝没有按真实路径读回")
    preservation_paths = paths_from_imported(
        preservation_import, ["COMMON_TWO", "COMMON_ONE"]
    )
    preservation_replay = _replay_summary(preservation_import, ["COMMON_TWO", "COMMON_ONE"])

    # 完整授课谱仍走现有导出/导入；收件席校验族号与获准根，落子器逐手复核。
    attestations = issue_training_attestations(scenario)
    judge = build_offline_judge(scenario, attestations)
    repertoire_sgf = export_sgf(
        root,
        root_color,
        [JIA_PATH_MOVES, YI_PATH_MOVES, BING_BRANCH],
        FAMILY_ID,
        root_id,
    )
    repertoire_import = import_sgf(repertoire_sgf, judge=judge)
    expected_lines = [JIA_PATH_MOVES, YI_PATH_MOVES, BING_BRANCH]
    if repertoire_import.lines != expected_lines:
        raise PathVerificationError("完整谱往返后路径序列不一致")
    repertoire_paths_list = paths_from_imported(
        repertoire_import, ["JIA", "YI", "BING"]
    )
    repertoire_paths = {path.route_id: path for path in repertoire_paths_list}
    repertoire_replay = _replay_summary(repertoire_import, ["JIA", "YI", "BING"])

    common_two_path = preservation_paths[0]
    common_one_path = preservation_paths[1]
    jia = repertoire_paths["JIA"]
    yi = repertoire_paths["YI"]
    bing = repertoire_paths["BING"]

    same_move_collisions = [
        {
            "coordinate": go_coord(BING_BRANCH[1].point),
            "move": play_label(BING_BRANCH[1]),
            "on_bing": {"route": "BING", "ordinal": 2, "node_id": bing.node_id_at(2)},
            "on_common_prefix": {
                "route": "JIA/YI 共享段",
                "ordinal": 2,
                "node_id": jia.node_id_at(2),
            },
            "same_node": bing.node_id_at(2) == jia.node_id_at(2),
        },
        {
            "coordinate": go_coord(JIA_PATH_MOVES[2].point),
            "move": play_label(JIA_PATH_MOVES[2]),
            "on_jia": {"route": "JIA", "ordinal": 3, "node_id": jia.node_id_at(3)},
            "on_bing": {"route": "BING", "ordinal": 1, "node_id": bing.node_id_at(1)},
            "same_node": jia.node_id_at(3) == bing.node_id_at(1),
        },
    ]
    path_checks = {
        "root_id": root_id,
        "root_next_color": root_color,
        "two_step_consecutive_after_roundtrip": True,
        "one_step_read_back": True,
        "two_step_moves": [play_label(play) for play in COMMON_TWO],
        "one_step_moves": [play_label(play) for play in COMMON_ONE],
        "common_prefix_jia_yi_steps": jia.common_prefix_length(yi),
        "fork_after_step": jia.fork_after(yi),
        "fork_node_id": jia.node_id_at(2),
        "jia_next_after_fork": play_label(jia.step(3).play),
        "yi_next_after_fork": play_label(yi.step(3).play),
        "common_two_matches_jia_prefix": common_two_path.path_id == jia.prefix(2).path_id,
        "common_one_matches_prefix": common_one_path.path_id == jia.prefix(1).path_id,
        "same_move_collisions_are_distinct_nodes": all(
            not item["same_node"] for item in same_move_collisions
        ),
        "same_move_collisions": same_move_collisions,
        "replay": {
            "preservation": preservation_replay,
            "repertoire": repertoire_replay,
        },
    }
    return PublicRepertoire(
        root_id=root_id,
        root_color=root_color,
        preservation_sgf=preservation_sgf,
        preservation_paths=preservation_paths,
        repertoire_sgf=repertoire_sgf,
        repertoire_paths=repertoire_paths,
        preservation_replay=preservation_replay,
        repertoire_replay=repertoire_replay,
        path_checks=path_checks,
    )


def _replay_summary(imported, route_ids: list[str]) -> list[dict[str, Any]]:
    branches = Replayer().replay_all(imported)
    return [
        {
            "route_id": route_ids[index],
            "moves": branch.moves,
            "total_captured": branch.total_captured,
            "per_move_captures": branch.per_move_captures,
        }
        for index, branch in enumerate(branches)
    ]


def build_desk_service(public: PublicRepertoire) -> TeachingService:
    """登记题目中的教师、许可、班级和两套候选现场方案（尚未开讲）。"""
    service = TeachingService(
        repertoire_id=FAMILY_ID,
        paths=public.repertoire_paths,
    )

    shen = Teacher(
        "T-SHEN-0900", "沈路",
        (TimeWindow("08:50", "09:15"),),
    )
    gu = Teacher(
        "T-GU-0915", "顾续",
        (TimeWindow("09:15", "09:30"),),
    )
    han = Teacher(
        "T-HAN-1000", "韩全",
        (TimeWindow("09:55", "10:40"),),
    )
    wen = Teacher(
        "T-WEN-EXTRA", "温行",
        (TimeWindow("10:55", "11:25"),),
    )
    for teacher in (shen, gu, han, wen):
        service.add_teacher(teacher)

    service.add_authorization(
        Authorization(
            "AUTH-SHEN-JIA-1-2", shen.teacher_id, FAMILY_ID, "JIA", 1, 2,
            (TimeWindow("08:50", "09:15"),),
        )
    )
    service.add_authorization(
        Authorization(
            "AUTH-SHEN-YI-1-2", shen.teacher_id, FAMILY_ID, "YI", 1, 2,
            (TimeWindow("08:50", "09:15"),),
        )
    )
    service.add_authorization(
        Authorization(
            "AUTH-GU-YI-3-4", gu.teacher_id, FAMILY_ID, "YI", 3, 4,
            (TimeWindow("09:15", "09:30"),),
        )
    )
    service.add_authorization(
        Authorization(
            "AUTH-HAN-JIA-1-4", han.teacher_id, FAMILY_ID, "JIA", 1, 4,
            (TimeWindow("09:55", "10:40"),),
        )
    )
    service.add_authorization(
        Authorization(
            "AUTH-WEN-BING-1-2", wen.teacher_id, FAMILY_ID, "BING", 1, 2,
            (TimeWindow("10:55", "11:25"),),
        )
    )

    service.add_class(
        ClassSession(
            "CLASS-JIA-01", "甲班", "林甲", "JIA",
            accepted_mode="full_branch_or_licensed_handoff",
            arrival_at="09:55", leave_at=None,
            windows=(TimeWindow("10:00", "11:00"),),
        )
    )
    service.add_class(
        ClassSession(
            "CLASS-YI-02", "乙班", "周乙", "YI",
            accepted_mode="full_branch_or_licensed_handoff",
            arrival_at="08:55", leave_at="09:30",
            windows=(TimeWindow("09:00", "09:30"),),
        )
    )
    service.add_class(
        ClassSession(
            "CLASS-BING-03", "丙班（验收加练）", "吴丙", "BING",
            accepted_mode="full_branch",
            arrival_at="10:55", leave_at="11:25",
            windows=(TimeWindow("11:00", "11:20"),),
        )
    )

    service.add_plan(
        Plan(
            "PLAN-YI-EARLY",
            "乙枝早课分段接续：09:00 沈路讲共享首两段，09:15 顾续接乙枝后两段",
            "CLASS-YI-02", "YI", "segmented_handoff",
            created_at="08:35",
            rationale=(
                "沈路有甲乙两枝首段许可；顾续仅有乙枝 3-4 步许可；乙班 09:30 离场，"
                "两个获准时段恰好覆盖乙枝完整 4 手。"
            ),
        )
    )
    service.add_plan(
        Plan(
            "PLAN-JIA-10-FULL",
            "甲枝十点整枝：韩全具名讲授甲枝 1-4 步",
            "CLASS-JIA-01", "JIA", "full_branch",
            created_at="08:35",
            rationale=(
                "韩全在 10:00 有甲枝全段许可，甲班仍在；但当日只有一个现场讲位，"
                "若早课方案先占日级讲位，本方案不能再开第二套现场承诺。"
            ),
        )
    )
    service.add_plan(
        Plan(
            "PLAN-BING-REGULAR",
            "验收加练：温行在常规服务席带完此前未用过的丙枝两步",
            "CLASS-BING-03", "BING", "full_branch",
            created_at="10:40",
            rationale="不占用当日唯一现场讲位；使用同一套路径、授权和台账服务完成新枝。",
        )
    )

    service.submit_request(
        TeachingRequest(
            "REQ-YI-02", "CLASS-YI-02", "YI",
            "09:00", "09:30", "T-SHEN-0900", "AUTH-SHEN-YI-1-2",
            received_at="08:30",
        )
    )
    service.submit_request(
        TeachingRequest(
            "REQ-JIA-10", "CLASS-JIA-01", "JIA",
            "10:00", "10:30", "T-HAN-1000", "AUTH-HAN-JIA-1-4",
            received_at="08:30",
        )
    )
    service.submit_request(
        TeachingRequest(
            "REQ-BING-03", "CLASS-BING-03", "BING",
            "11:00", "11:20", "T-WEN-EXTRA", "AUTH-WEN-BING-1-2",
            received_at="10:40",
        )
    )
    return service


@dataclass
class DeskScenarioResult:
    service: TeachingService
    public: PublicRepertoire
    ledger_path: Optional[str]
    ledger_roundtrip: dict[str, Any]
    conflict_decision: dict[str, Any]
    feasibility: dict[str, list[dict[str, str]]]


def build_daily_feasibility(service: TeachingService) -> dict[str, list[dict[str, str]]]:
    """按题给时间窗核验每个关键枝段是否真有可兑现的具名教师。"""
    return {
        "09:00 YI steps1-2": service.available_teachers("YI", 1, 2, "09:00", "09:15"),
        "09:15 YI steps3-4": service.available_teachers("YI", 3, 4, "09:15", "09:30"),
        "09:15 JIA steps3-4": service.available_teachers("JIA", 3, 4, "09:15", "09:30"),
        "10:00 JIA steps1-4": service.available_teachers("JIA", 1, 4, "10:00", "10:30"),
        "11:00 BING steps1-2": service.available_teachers("BING", 1, 2, "11:00", "11:20"),
    }


def run_desk_scenario(ledger_path: str | Path | None = DEFAULT_LEDGER_PATH) -> DeskScenarioResult:
    """执行题目指定的唯一现场方案，并完成验收加练与台账原样读回。"""
    public = build_public_repertoire()
    service = build_desk_service(public)
    feasibility = build_daily_feasibility(service)

    # 08:40，学员到台之前：选中唯一现场方案并登记两个可兑现承诺。
    service.select_plan("PLAN-YI-EARLY", "PODIUM-ALLOC-20261205-01")
    service.register_commitment(
        "CMM-YI-01", "CLASS-YI-02", "T-SHEN-0900", "AUTH-SHEN-YI-1-2",
        1, 2, "09:00", "09:15", "08:40", "PLAN-YI-EARLY", ON_SITE,
    )
    service.register_commitment(
        "CMM-YI-02", "CLASS-YI-02", "T-GU-0915", "AUTH-GU-YI-3-4",
        3, 4, "09:15", "09:30", "08:40", "PLAN-YI-EARLY", ON_SITE,
    )
    service.requests["REQ-YI-02"].status = "COMMITMENT_REGISTERED"
    service.requests["REQ-YI-02"].destination = "onsite_podium:PLAN-YI-EARLY"

    # 09:00 沈路按真实共享链落前两手。
    first_steps = service.teach_segment("CMM-YI-01")
    assert [step.ordinal for step in first_steps] == [1, 2]
    assert service.class_report("CLASS-YI-02")["taught_through"] == 2

    # 09:14 换手前，学生按“实际讲到的分叉节点”同意顾续接乙枝后段。
    yi_path = public.repertoire_paths["YI"]
    consent = service.record_consent(
        consent_id="CONSENT-YI-HANDOFF-001",
        class_id="CLASS-YI-02",
        from_teacher_id="T-SHEN-0900",
        to_teacher_id="T-GU-0915",
        after_step=2,
        time="09:14",
        statement=(
            "我看到沈老师已沿同一棵谱讲到共享两手中的第2手 C1，"
            "实际节点是 " + yi_path.node_id_at(2) + "；"
            "同意 09:15 由顾续老师从乙枝第3手 A2 接着讲，不把甲枝 A1 当成同一进度。"
        ),
    )
    service.plans["PLAN-YI-EARLY"].consent_ids.append(consent.consent_id)

    # 09:15 顾续从第3手连续讲到第4手；09:30 乙班离场前完整完成。
    second_steps = service.teach_segment("CMM-YI-02", consent_id=consent.consent_id)
    assert [step.ordinal for step in second_steps] == [3, 4]
    yi_report = service.class_report("CLASS-YI-02")
    assert yi_report["complete"] is True
    assert yi_report["taught_through"] == 4
    yi_request = service.requests["REQ-YI-02"]
    yi_request.status = "FULFILLED"
    yi_request.destination = "onsite_podium:PLAN-YI-EARLY"
    yi_request.decision_at = "09:30"

    # 10:00 甲班与韩全都在，但日级讲位已由早课方案占用；不能开第二套现场补选。
    conflict_decision = _attempt_jia_10_conflict(service)

    # 验收要求：在同一套授课服务下，另带完一条此前未用过的丙枝。
    service.register_commitment(
        "CMM-BING-03", "CLASS-BING-03", "T-WEN-EXTRA", "AUTH-WEN-BING-1-2",
        1, 2, "11:00", "11:20", "10:45", "PLAN-BING-REGULAR", REGULAR_DESK,
    )
    bing_steps = service.teach_segment("CMM-BING-03")
    assert [step.ordinal for step in bing_steps] == [1, 2]
    bing_report = service.class_report("CLASS-BING-03")
    assert bing_report["complete"] is True
    bing_request = service.requests["REQ-BING-03"]
    bing_request.status = "FULFILLED"
    bing_request.destination = "regular_desk:PLAN-BING-REGULAR"
    bing_request.decision_at = "11:20"

    # 旧进度原样落盘并读回；按班号比较完整报告。
    roundtrip: dict[str, Any] = {"saved": False}
    path_text: Optional[str] = None
    if ledger_path is not None:
        ledger = service.save(ledger_path)
        path_text = str(ledger)
        loaded = TeachingService.load(ledger)
        compare_classes = ["CLASS-YI-02", "CLASS-JIA-01", "CLASS-BING-03"]
        identical = all(
            json.dumps(service.class_report(class_id), ensure_ascii=False, sort_keys=True)
            == json.dumps(loaded.class_report(class_id), ensure_ascii=False, sort_keys=True)
            for class_id in compare_classes
        )
        loaded_podium = loaded.podium_report()
        podium_identical = (
            json.dumps(service.podium_report(), ensure_ascii=False, sort_keys=True)
            == json.dumps(loaded_podium, ensure_ascii=False, sort_keys=True)
        )
        roundtrip = {
            "saved": True,
            "path": path_text,
            "class_reports_identical": identical,
            "podium_report_identical": podium_identical,
            "loaded_yi_teachers": [
                step["teacher_name"]
                for step in loaded.class_report("CLASS-YI-02")["taught_steps"]
            ],
        }
        assert identical and podium_identical

    return DeskScenarioResult(
        service=service,
        public=public,
        ledger_path=path_text,
        ledger_roundtrip=roundtrip,
        conflict_decision=conflict_decision,
        feasibility=feasibility,
    )


def _attempt_jia_10_conflict(service: TeachingService) -> dict[str, Any]:
    request = service.requests["REQ-JIA-10"]
    decision: dict[str, Any] = {
        "request_id": request.request_id,
        "class_id": request.class_id,
        "candidate_teacher_id": request.candidate_teacher_id,
        "candidate_teacher_name": service.teachers[request.candidate_teacher_id].name,
        "desired_time": [request.desired_start, request.desired_end],
        "candidate_path_licensed": True,
        "onsite_commitment_created": False,
    }
    try:
        service.register_commitment(
            "CMM-JIA-10", "CLASS-JIA-01", request.candidate_teacher_id,
            request.candidate_auth_id, 1, 4,
            request.desired_start, request.desired_end, "09:50",
            "PLAN-JIA-10-FULL", ON_SITE,
        )
    except PodiumConflictError as exc:
        request.status = "BLOCKED_PODIUM_ALLOCATION"
        request.destination = "waitlist:2026-12-06:one-on-site-podium"
        request.reason = str(exc)
        request.decision_at = "09:50"
        service.plans["PLAN-JIA-10-FULL"].status = "BLOCKED"
        decision.update(
            accepted=False,
            error_type=type(exc).__name__,
            reason=str(exc),
            status=request.status,
            destination=request.destination,
        )
        return decision
    # 理论上不应到达：当日讲位已分配给乙方案。
    request.status = "COMMITMENT_REGISTERED"
    request.destination = "onsite_podium:PLAN-JIA-10-FULL"
    decision.update(accepted=True, status=request.status, destination=request.destination)
    return decision


# ---- 命令行验收入口 -------------------------------------------------------


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def cmd_verify_sgf() -> int:
    public = build_public_repertoire()
    report = {
        "ok": all(
            [
                public.path_checks["two_step_consecutive_after_roundtrip"],
                public.path_checks["one_step_read_back"],
                public.path_checks["common_prefix_jia_yi_steps"] == 2,
                public.path_checks["same_move_collisions_are_distinct_nodes"],
            ]
        ),
        "sgf_preservation": public.path_checks,
        "preservation_sgf": public.preservation_sgf,
        "repertoire_sgf": public.repertoire_sgf,
    }
    _print_json(report)
    return 0 if report["ok"] else 1


def cmd_run(store: str) -> int:
    result = run_desk_scenario(store)
    service = result.service
    summary = {
        "ok": True,
        "day": DAY,
        "selected_onsite_plan": service.podium.plan_id,
        "podium_allocation": service.podium.allocation_id,
        "path_preservation": result.public.path_checks,
        "yi_class": service.class_report("CLASS-YI-02"),
        "jia_class": service.class_report("CLASS-JIA-01"),
        "bing_class": service.class_report("CLASS-BING-03"),
        "jia_conflict_decision": result.conflict_decision,
        "feasibility": result.feasibility,
        "requests": service.request_report(),
        "consents": [asdict(item) for item in service.consents],
        "podium": service.podium_report(),
        "ledger_roundtrip": result.ledger_roundtrip,
    }
    _print_json(summary)
    return 0


def cmd_query(class_id: str, store: str) -> int:
    service = TeachingService.load(store)
    _print_json(service.class_report(class_id))
    return 0


def cmd_audit(store: str) -> int:
    service = TeachingService.load(store)
    _print_json(service.audit())
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m gocamp.teaching",
        description="Go 棋谱路径复原与讲台排课/交接/台账验收",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("verify-sgf", help="验证两步枝连续、一步枝真实路径读回")

    run_parser = subparsers.add_parser("run", help="运行完整当日方案并写 JSON 台账")
    run_parser.add_argument("--store", default=DEFAULT_LEDGER_PATH, help="台账 JSON 路径")

    query_parser = subparsers.add_parser("query", help="按班号查询具名已讲步骤与段")
    query_parser.add_argument("class_id")
    query_parser.add_argument("--store", default=DEFAULT_LEDGER_PATH)

    audit_parser = subparsers.add_parser("audit", help="查询讲位、请求去向、同意与全部班级")
    audit_parser.add_argument("--store", default=DEFAULT_LEDGER_PATH)

    args = parser.parse_args(argv)
    if args.command == "verify-sgf":
        return cmd_verify_sgf()
    if args.command == "run":
        return cmd_run(args.store)
    if args.command == "query":
        return cmd_query(args.class_id, args.store)
    if args.command == "audit":
        return cmd_audit(args.store)
    parser.error(f"未知命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
