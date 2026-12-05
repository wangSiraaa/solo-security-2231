# go-camp：小棋盘整盘同形禁例的离线裁判参考实现

把题目里的“棋社 / 训练营 / 离线裁判”合同落成一套**零第三方依赖**的 Python 标准库实现，
用来回答开篇问题：**只公开一张残局、学员换个次序提子，离线裁判凭什么知道这一手会不会重现旧局？**

答案是：**凭棋盘本身无法知道。** 整盘同形禁例（positional superko）是有状态的——
同一当前盘、同一手棋，在不同私史下结论可以相反。离线裁判只能在“有范围的准/禁见证”
覆盖的候选局面上替旧私史下结论；没有见证的候选只能挂起待补。本仓库把这条边界做成了
可运行、可测的代码。

## 合同条款 → 代码对应

| 合同要求 | 实现位置 |
| --- | --- |
| 小棋盘、轮流落子、提去无气连块 | `gocamp/board.py`（`Board.play` 先提对方无气块、再判自杀） |
| 棋社给定的整盘同形禁例 | `gocamp/game.py`（`GameRecord.seen` + `RepetitionViolation`） |
| 两份旧谱得到相同当前盘、不同禁止再现局面 | `gocamp/search.py`（BFS 着法图找复现对）+ `gocamp/fixtures.py` |
| 只披露约定范围内合法性与公布过的提子数 | `gocamp/arbiter.py`（见证默认不带提子数，`include_captures` 显式开启） |
| 等价私谱的外借包/查询不泄露额外差别 | 见证匿名（不写私谱代号）、外借包不含 `moves`/`seen`，测试 `test_package_leaks_no_private_history` |
| 可换题的离线教具（开放全套） | `Family(reusable=True)`，不受单课答询名额限制 |
| 单课证明：宣布题族、有限答询名额、选候选取见证 | `Arbiter.issue` + `Family.query_quota`，超额抛 `QuotaExceeded` |
| 离馆后自行裁定提子与本地重复 | `OfflineJudge.adjudicate`：基本规则 → 本地重复 → 见证 |
| 未取证且可能撞旧私史的局面须待补 | 返回 `Ruling(reason=PENDING)`，`accept_pending` 补件后重裁 |
| 不能预签所有开局的所有争点 | `test_quota_blocks_extra_queries`；可换题教具才放开 |
| 两种合法应对的基础课离线完成 | `test_offline_two_responses_both_adjudicated`（并行会话） |
| 改触发旧局的历史→分支结论翻转；恢复/换根可直接办理；缺依据指出补哪次见证 | `demo history` + `test_changing_history_flips_verdict` |
| 另一台落子器实际回放导出棋谱 | `gocamp/replayer.py`（逐手落子、复算提子） |
| 普通阅读器可打开已交分支；未许可旧谱不能附在根节点 | `gocamp/sgf.py`（标准 SGF 属性；导入校验族号与根指纹） |
| 两步连续枝往返后仍是父子链，一步枝按真实前缀读回 | `gocamp/sgf.py`（`_line_to_chain`、`BranchPath`/`PathStep` 节点身份）+ `tests/test_teaching.py` |
| 讲台按枝步授权、顺序落账、换师同意、唯一讲位、请求去向与班号查询 | `gocamp/teaching.py`（`TeachingService`、`run_desk_scenario`、JSON 台账） |

## 核心机制：为什么同盘可以异史

`gocamp/search.py` 在“忽略同形禁例的基本规则着法图”上做 BFS，第一次走到已访问局面时，
沿 parent 指针重建两条路径：

- **H1（长私史）**：从空盘到当前盘的完整着法序列，`seen` 含所有历史局面；
- **H2（短私史）**：只以 H1 的当前盘开题，`seen` 仅含根。

两者当前盘逐点相同，但触发手在 H1 命中 `seen` 被禁、在 H2 合法。
`gocamp/fixtures.py` 把这对私史编进一个练习题族（3 路棋盘，秒级可复现）。

## 离线裁定的三级判断（`OfflineJudge.adjudicate`）

1. **基本围棋规则**（占点、越界、自杀、轮次）：本地直接拒；
2. **本地重复**：目标局面在离馆后本会话 `seen` 中，本地直接拒（`locally_forbidden`），无需问馆方；
3. **旧私史重合**：只信任验签通过、且族号/根都在范围内的见证。
   有“禁”见证则拒，有“准”见证则落子，**无见证即挂起（`pending`）**。

## 演示

```bash
cd go-camp
python -m gocamp.demo scenario   # 同盘异史两份私谱与触发手结论
python -m gocamp.demo offline    # 两种合法应对离线裁定 + 本地重复
python -m gocamp.demo pending    # 未取证挂起、补见证后放行
python -m gocamp.demo quota      # 有限答询名额，不能预签所有争点
python -m gocamp.demo history    # 改历史翻转结论、换根/换目标直接办理
python -m gocamp.demo replay     # 另一台落子器实际回放导出 SGF
python -m gocamp.demo sgf        # 阅读器可打开、未许可旧谱被拒
python -m gocamp.teaching verify-sgf  # 两步枝连续 + 一步枝真实路径 + 同坐标异节点
python -m gocamp.teaching run --store /tmp/gocamp-teaching-ledger.json
python -m gocamp.teaching query CLASS-YI-02 --store /tmp/gocamp-teaching-ledger.json
python -m gocamp.teaching query CLASS-BING-03 --store /tmp/gocamp-teaching-ledger.json
python -m gocamp.teaching audit --store /tmp/gocamp-teaching-ledger.json
```

## 讲台路径与当日讲位方案

`gocamp.teaching` 在同一棵 3 路公开谱上复原三条合法路径；所有进度都用
`root_id + 完整有序前缀` 派生的 `node_id` 定位，坐标相同但父路径不同的手不算同一枝：

- 共享两步段：白 `B3`（SGF `ba`）→ 黑 `C1`（SGF `cc`）。
- 甲枝 `JIA`：共享两后接白 `A1`、黑 `C3`，共 4 手；十点由具名教师**韩全**持 1–4 步全段许可。
- 乙枝 `YI`：共享两后在分叉点接白 `A2`、黑 `A1`，共 4 手；09:00 **沈路**持甲乙首段许可讲 1–2，
  09:15 **顾续**仅持乙枝 3–4 步许可接讲，09:14 留有与第 2 手实际节点对齐的学生换师同意。
- 丙枝 `BING`：白 `A1` → 黑 `C1`，共 2 手；这两个坐标虽分别与甲枝第 3 手、共享第 2 手同点，
  但节点身份不同。验收加练由**温行**在常规服务席带完，不占用唯一现场讲位。

当日只拨一个现场讲位，执行并保留的完整现场方案是 `PLAN-YI-EARLY`：

| 时间 | 班号 | 具名教师/段 | 结果 |
| --- | --- | --- | --- |
| 09:00–09:15 | `CLASS-YI-02` | 沈路：YI 第 1–2 手（共享段） | 已落账并占讲位 |
| 09:14 | `CLASS-YI-02` | 周乙同意沈路→顾续，边界=YI 第 2 手节点 | `CONSENT-YI-HANDOFF-001` |
| 09:15–09:30 | `CLASS-YI-02` | 顾续：YI 第 3–4 手（从实际分叉后的 A2 起） | 乙班 09:30 离场前整枝完成 |
| 10:00–10:30 | `CLASS-JIA-01` | 候选韩全：JIA 1–4 手 | 讲位已日级分配给乙方案；请求转 `waitlist:2026-12-06`，无已讲步骤 |
| 11:00–11:20 | `CLASS-BING-03` | 温行：BING 第 1–2 手 | 同一台账服务下另完成一条未用过的分支 |

`run` 会把完整台账写到 `--store` 指定的 JSON；随后 `query <班号>` 可查具名教师、
段区间、每手 `node_id`、时间和同意号。测试覆盖“无权枝即使有空位也拒绝”“跳步拒绝”
“换师同意错配/缺失不落后段”“第二套现场方案被讲位拒绝”“JSON 读回报告一致”。

## 测试

```bash
python -m unittest discover -s tests -v
```

25 个用例覆盖：提子/自杀/轮次、复现对同盘异史、外借包无泄露、篡改/错钥验签失败、
名额限制、可换题教具、挂起补件、本地重复、SGF 往返与旧谱拒收、回放器提子复算，
以及两步连续枝修复、路径节点防同坐标误计、讲台授权/跳步/换师同意/唯一讲位/
冲突请求去向/丙枝加练/台账原样读回。

## 设计边界与生产化提示

- 演示用 **HMAC-SHA256** 做见证签名（标准库即可）。生产部署应换成 **Ed25519 等非对称
  签名**，让收件席只持公钥，无法自行伪造见证；接口 `Attestation.sign/verify` 已隔离这一层。
- 同形判定基于“盘面子集指纹”（`Board.position_id`），不含轮次，符合整盘同形禁例口径。
- BFS 复现搜索在 3/4 路秒级完成；5 路状态空间大，样例刻意固定在 3 路，逻辑与棋盘尺寸无关。
- 虚着（pass）不改变盘面，不参与同形判定，始终放行并换手。
