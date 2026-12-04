"""端到端演示 CLI：离线教具制备、离馆裁定、挂起补件、SGF 合规。

运行：
    python -m gocamp.demo scenario     打印同盘异史两份私谱与触发手结论
    python -m gocamp.demo offline      演示离馆后两种合法应对均可离线裁定
    python -m gocamp.demo pending      演示未取证局面挂起、补见证后放行
    python -m gocamp.demo quota        演示有限答询名额（不能预签所有争点）
    python -m gocamp.demo history      演示改历史翻转结论、换根/换目标直接办理
    python -m gocamp.demo replay       另一台落子器实际回放导出 SGF
    python -m gocamp.demo sgf          演示已交分支可被阅读器解析、旧谱被拒
"""
from __future__ import annotations

from .arbiter import PENDING, ALLOWED, FORBIDDEN, LOCAL_DENIED, QuotaExceeded, ScopeViolation
from .board import Play
from .fixtures import FAMILY_ID, build_offline_judge, build_scenario, issue_training_attestations
from .game import RepetitionViolation
from .sgf import export_sgf, import_sgf, replay_lines

KEY = b"training-archive-demo-key"
REASON_TEXT = {
    ALLOWED: "准（有范围内见证）",
    FORBIDDEN: "禁（旧私史已见此局）",
    LOCAL_DENIED: "禁（本地会话已见此局）",
    PENDING: "挂起（无见证，待补）",
}


def _print_ruling(title, ruling):
    print(f"  {title}: {REASON_TEXT.get(ruling.reason, ruling.reason)} "
          f"accepted={ruling.accepted} captured={ruling.captured}")


def cmd_scenario():
    scn = build_scenario()
    print(f"练习题族 {FAMILY_ID}（{scn.h1.size} 路，整盘同形禁例）")
    print("公开着法（从空盘到共享当前盘）:")
    for i, rec in enumerate(scn.h1.moves, 1):
        print(f"  {i:>2}. {rec.play.color} {rec.play.point} 提 {rec.captured}")
    print("\n共享当前盘：")
    print(scn.root_shared.text())
    print(f"公布口径提子数 H1={scn.h1.published_captures()} H2={scn.h2.published_captures()}"
          "（字段可公布，但外借见证默认不带，避免口径差异外泄）")
    print(f"私史 seen 规模：H1={len(scn.h1.seen)}  H2={len(scn.h2.seen)}（差异留馆）")
    print(f"\n触发手 {scn.trigger.color} {scn.trigger.point}：")
    try:
        scn.h1.check_play(scn.trigger)
    except RepetitionViolation:
        print("  H1 长私史：重现旧局 -> 禁")
    try:
        scn.h2.check_play(scn.trigger)
        print("  H2 短私史：私史仅含根，无旧局可撞 -> 准")
    except RepetitionViolation as exc:  # pragma: no cover
        print(f"  H2 异常: {exc}")
    print(f"另一种合法应对：{scn.alternative.color} {scn.alternative.point}")


def _find_local_cycle(judge, handle):
    """找一组 (回着手, 后续手)，回着手的目标局面已在本会话出现。"""
    sess = judge.session(handle)
    board = sess.replay_board()
    color = sess.next_color
    for p in board.raw_legal_moves(color):
        if p.is_pass():
            continue
        b2, _ = board.play(p)
        if b2.position_id() not in sess.seen:
            continue
        for q in b2.raw_legal_moves(3 - color):
            if q.is_pass():
                continue
            try:
                b3, _ = b2.play(q)
            except Exception:
                continue
            if b3.position_id() == board.position_id():
                return p, q
    return None


def cmd_offline():
    scn = build_scenario()
    atts = issue_training_attestations(scn)
    judge = build_offline_judge(scn, atts)
    r1 = scn.root_shared.position_id()
    print("离馆，仅持外借包（无根私史、无 seen 集合）")
    print(f"获准根 {len(judge.roots)} 个，见证 {len(judge.attestations)} 条\n")

    # 两种合法应对要从同一局面各自独立裁定，因此各开一个并行会话。
    handle_a = judge.start_session(r1)
    r_trig = judge.adjudicate(handle_a, scn.trigger)
    _print_ruling("应对一（触发手）", r_trig)
    assert r_trig.accepted

    handle_b = judge.start_session(r1)  # 第二个并行会话，回到同一根局面
    r_alt = judge.adjudicate(handle_b, scn.alternative)
    _print_ruling("应对二", r_alt)
    assert r_alt.accepted

    # 本地重复：从会话当前局面找一个回到本会话已见局面的实着。
    # 小棋盘上局部劫争的回着手目标就是根/已见局面，收件席无需馆方见证即可拒。
    cycle = _find_local_cycle(judge, handle_a)
    assert cycle is not None
    first, second = cycle
    r_local = judge.adjudicate(handle_a, first)
    _print_ruling("局部循环回着手（目标已在本会话出现）", r_local)
    assert not r_local.accepted and r_local.reason == LOCAL_DENIED


def cmd_pending():
    # 名额留足，保证“挂起”是因教练只选了部分候选，而不是名额耗尽。
    scn = build_scenario(quota=8)
    # 只取触发手的两条见证，第二种应对故意不取证。
    atts = issue_training_attestations(scn)[:2]
    judge = build_offline_judge(scn, atts)
    r1 = scn.root_shared.position_id()
    handle = judge.start_session(r1)

    r_pending = judge.adjudicate(handle, scn.alternative)
    _print_ruling("未取证的第二种应对", r_pending)
    assert not r_pending.accepted and r_pending.reason == PENDING

    # 补一条该候选的见证后重新裁定。
    supplement = scn.arbiter.issue(
        FAMILY_ID, "H2-short-history", scn.alternative_subject, anonymous=True
    )
    r_ok = judge.accept_pending(handle, scn.alternative, supplement)
    _print_ruling("补见证后", r_ok)
    assert r_ok.accepted


def cmd_history():
    """改掉触发旧局的历史，原分支结论翻转；恢复私谱/换根则可直接办理。"""
    scn = build_scenario()
    r1 = scn.root_shared.position_id()
    trigger = scn.trigger

    # 1) 完整私史 H1：触发手撞旧局，馆方出“禁”。
    att_long = scn.arbiter.issue(
        FAMILY_ID, "H1-full-history", scn.trigger_subject, anonymous=True
    )
    print(f"完整私史 H1 对触发手 {trigger.point} 的见证：{att_long.verdict}")
    assert att_long.verdict == FORBIDDEN

    # 2) 改掉这段历史：从共享盘重新开题（私史仅含根），同一手不再撞旧局。
    #    这对应“改掉会触发同形的历史，原解相应分支须改变”。
    att_short = scn.arbiter.issue(
        FAMILY_ID, "H2-short-history", scn.trigger_subject, anonymous=True
    )
    print(f"改掉历史后（仅以共享盘开题）同一手的见证：{att_short.verdict}")
    assert att_short.verdict == ALLOWED

    # 3) 恢复私谱后只切换目标：换一个候选局面，馆方仍有依据，可直接办理。
    other = scn.alternative
    att_other = scn.arbiter.issue(
        FAMILY_ID, "H2-short-history", scn.alternative_subject, anonymous=True
    )
    print(f"恢复私谱、仅把目标切换为 {other.point}：{att_other.verdict}（可直接办理）")
    assert att_other.verdict == ALLOWED

    # 4) 从另一获准根（空盘 R0）开题，服务对该根有私史依据，亦可直接办理。
    att_r0 = scn.arbiter.issue(
        FAMILY_ID, "H1-full-history", scn.trigger_subject, anonymous=True
    )
    print(f"改从另一获准根（空盘 R0）开题，同一候选：{att_r0.verdict}（按 H1 私史办理）")
    assert att_r0.root_id == scn.root_empty.position_id()

    # 5) 若要求对一个从未取证、且不在任何获准根私史内的候选出件，
    #    收件席只能挂起——指出要补的是哪一次见证。
    judge = build_offline_judge(scn, [att_short])
    handle = judge.start_session(r1)
    missing = judge.adjudicate(handle, other)
    print(f"缺少备选目标的见证时离线裁定：{missing.reason}，"
          f"须补 subject={missing.subject_id[:16]}… 的见证")
    assert missing.reason == PENDING


def cmd_replay():
    """另一台落子器实际回放导出的 SGF，逐手复算提子并校验终盘。"""
    from .replayer import Replayer
    scn = build_scenario()
    r1 = scn.root_shared.position_id()
    sgf = export_sgf(
        scn.root_shared, scn.root_shared_color,
        [[scn.trigger], [scn.alternative]],
        FAMILY_ID, r1,
    )
    judge = build_offline_judge(scn, issue_training_attestations(scn))
    imported = import_sgf(sgf, judge=judge)
    for branch in Replayer().replay_all(imported):
        print(f"分支 {branch.index}：{branch.moves} 手，"
              f"累计提子 {branch.total_captured}，逐手提 {branch.per_move_captures}")
        print(branch.final_board.text())


def cmd_quota():
    scn = build_scenario(quota=1)
    scn.arbiter.issue(FAMILY_ID, "H2-short-history",
                      scn.trigger_subject, anonymous=True)
    print("单课名额=1，已用 1 次；第二次取见证：")
    try:
        scn.arbiter.issue(FAMILY_ID, "H2-short-history",
                          scn.alternative_subject, anonymous=True)
    except QuotaExceeded as exc:
        print(f"  拒绝：{exc}")
    print("结论：单课路线不能预签所有开局的所有争点；需要全争点须申请可换题教具。")


def cmd_sgf():
    scn = build_scenario()
    r1 = scn.root_shared.position_id()
    sgf = export_sgf(
        setup=scn.root_shared,
        next_color=scn.root_shared_color,
        lines=[[scn.trigger], [scn.alternative]],
        family_id=FAMILY_ID,
        root_id=r1,
        comments=["触发手分支（R1 下获准）", "第二种应对分支"],
    )
    print("导出的 SGF（普通阅读器可打开）：")
    print(sgf, "\n")

    atts = issue_training_attestations(scn)
    judge = build_offline_judge(scn, atts)
    imported = import_sgf(sgf, judge=judge)
    finals = replay_lines(imported)
    print(f"导入校验通过：{len(imported.lines)} 条分支，终盘 {len(finals)} 个")

    # 未许可旧谱：伪造一个族号/根不匹配的 SGF。
    rogue = export_sgf(
        setup=scn.root_shared, next_color=scn.root_shared_color,
        lines=[[scn.trigger]], family_id="other-family",
        root_id="pos:rogue",
    )
    try:
        import_sgf(rogue, judge=judge)
    except ScopeViolation as exc:
        print(f"未许可旧谱被拒：{type(exc).__name__}: {exc}")


COMMANDS = {
    "scenario": cmd_scenario,
    "offline": cmd_offline,
    "pending": cmd_pending,
    "quota": cmd_quota,
    "history": cmd_history,
    "replay": cmd_replay,
    "sgf": cmd_sgf,
}


def main(argv=None):
    import sys
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in COMMANDS:
        print(__doc__)
        return 1
    COMMANDS[args[0]]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
