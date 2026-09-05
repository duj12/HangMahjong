# 杭州麻将 AI 提升 — 项目进度 (PROGRESS)

> 更新：2026-09-05。目标：先补基础牌效 → 蒙特卡罗 → 多 AI 对战 RL（开发计划见
> `/Users/mac/.claude/plans/immutable-snuggling-seahorse.md`）。

## 已完成里程碑（均有单测，`hzbot` conda 环境全绿；当前 98 项）

### P3b 吃碰杠统一决策 + 杠时机 + 启 chi
- 新增 `strategy/claim.py`（纯决策层：ClaimCtx/GangCtx + 纪律谓词 + legacy 旧口径 +
  value_claim/value_gang/protected_tiles）；`base.Policy` 增 `decide_claim/decide_gang`
  （默认=旧口径 → hz/baseline/random 行为逐字节不变）。
- sim/game.py 副露窗口改 gather+优先级（碰/杠 > 吃，座序最近先；chi 只上家 ≤2 摊）；
  自家杠链走 `decide_gang`；`_apply_chi` 落地。
- SmartPolicy 覆盖（用户口径）：**明杠→先碰**（对手打第 4 张、手有 3 张时碰成明刻、
  留第 4 张捏手待补杠，永不明杠）；**暗杠分情况**（承诺七对/远态捏，已听或 1 向听死刻才杠）；
  **补杠等窗口**（已听才补杠博杠上花，弃牌侧 protected_tiles 保证不打第 4 张）；
  chi 保守（只上家、≤2 摊、明确推进）。`SmartPolicyControl` = smart 弃牌 + 旧口径（A/B 对照）。
- net/game_loop.py `_try_claim/_find_gang` 委托（保留纪律门控 + 409 重同步）；SmartPolicy
  net-safe（`visible_counts`/`pub_counts` 兼容）。服务端 chi 载荷无 log 佐证 → 镜像事件结构
  实现，P5 真服对拍校准。
- 验收：91 单测绿；A/B n=2000 `smart +0.84(CI 0.25~1.42)` vs `smartctl +0.03` vs `hz -0.43`
  → 新副露/杠时机显著优于旧口径与旧 hz。

### P4 前置：模拟器中途续跑
- sim/game.py 回合推进方法化（`_draw_and_check/_finish_turn/_resolve_discard/_one_iteration`），
  `Wall.from_tiles` 支持固定墙序；新增 `GameSnapshot/SeatSnap` + `_Game.snapshot/from_snapshot/
  play_full/play_after(seat, post_draw=True)`。整局直跑 vs 中途快照续跑逐字节一致
  （tests/test_resume.py，含 MC 用的 post_draw 形态）。

### P4 蒙特卡罗决策层（scoped）
- 新增 `strategy/mc.py`：离线 lab 用；从本座可见态采样他家暗牌+墙（只用到 4-visible-own），
  `play_after(post_draw=True)` rollout 到局终，统计各候选弃张 E(净得点)。
  `MCPolicy` = 触发态（已听/将听 + 墙浅 ≤60 + sim BoardView）包装 SmartPolicy，候选=同最优
  向听集；非触发/无 sim 信息回退解析。默认**未启用**。
  tests/test_mc.py 覆盖候选自洽 + 安全回退。
- **P4 消融（2026-09-05，n=240 duplicate）**：`mc −0.21(CI −1.07~0.64) vs smart +0.21(CI
  −0.68~1.10)` —— naive 覆盖层（全廉价“只判胡+打第一张”对手、不副露不杠）尚未胜出纯解析，
  且 ~12 局/s（jobs4）比 smart 慢一个量级。结论：**保持默认关闭**；下一步要上真 MC 先解决
  引擎/rollout 提速与对手模型（放弃“全廉价不碰杠”假设）再消融，或改在更稀的高杠杆态触发。
  bench 里 `mc` 保留供后续消融。

### P0 本地模拟器 + 离线评测 lab
- 新增 `ai/hzbot/sim/{wall,game,board_view,runner}.py`、`ai/hzbot/eval/bench.py`。
- 与真服零耦合的整局引擎：自摸制/白板=财神不吃碰杠/抓打圈/牌底禁杠/流局连庄/旧口径副露(碰+明杠)。
- 旧策略不改一行即可在本地对局；确定性（同 seed 逐字节一致）。
- 用法：`python -m hzbot.eval.bench --n 400 --seats hz hz baseline random --jobs 4`
- 关键差异记录：`ai/docs/SIMULATOR.md`（含"杠上花/杠后补摸胡"在 `hu.win_from_state`
  默认 `gang_extra_credit=True` 下判不出的客户端 bug；离线引擎取正确结构口径，真服侧修复留待后续）。

### P2 本地番型×得点
- 新增 `ai/hzbot/engine/scoring.py`（`FanFactors` 集中待校准因子 / `compute_fan_tally` / `score_round`）
  + `ai/tools/fan_calc_probe.py`（离线自检；在线对拍需平台可达）+ `fan_calc_fixtures.json`。
- 模拟器结算已切换到本模块（替换 P0 近似占位）。数值待真服 fan-calc 校准（字段集中、可配）。

### P1 牌效引擎（重点，含一次方向修正）
- 新增 `ai/hzbot/engine/eval_hand.py` + vendored 权威实现 `ai/hzbot/engine/_shanten_ref.py`
  （来源：MahjongRepository/mahjong `mahjong/shanten.py`，MIT）。
- **方向修正**：用户要求"能复用就复用"，遂直接搬权威向听，弃用从零自研；
  途中发现旧/首版牌效把"孤张多的高向听手"向听系统性低估（孤张13应=8 报成4）——已 v2 修掉并加回归断言。
- v2 保证：无财神普通胡向听与权威实现**逐手一致**（5000 手 0 差异）；成听边界 best==0⟺存在胡张
  在 0..4 张财神下一致；财神路径用"枚举化身+结构判定回正"（性能：0白0.02ms/1白0.6ms/2白6ms/3白43ms）。
- 公开 API：`shanten / tenpai_waits / win_any_draw / ukeire / hand_key`（P3/P4 依赖，勿改签名）。

### P3a 统一弃牌决策 SmartPolicy
- 新增 `ai/hzbot/strategy/smart.py`（`SmartPolicy`）：逐候选比较弃后向听（普通胡/七对取 min，
  天然含七对 vs 普通胡权衡）、听牌态比加权听牌张+爆头/任意胡；永不出财神。
- **A/B 结果**（同吃碰口径，仅弃牌不同）：`smart` vs 旧 `hz` 400 局 → smart 均分 +0.98
  （CI −0.15~2.11）vs hz −0.98（CI −1.59~−0.36），区间不重叠，弃牌升级显著有效。

## 待办
- **P4 续**：MC rollout 提速 + 触发态调参 + duplicate 消融（`mc` vs `smart`）；引擎提速
  （ukeire 缓存/降级向听）后加大 N。
- **P5** 真服验收（需局域网服务器/令牌；`ai/tokens_test.json` 持最新 4 令牌，已 gitignore）：
  已跑通端到端（register→ready→对局→action 提交；hz 碰/明杠与 smart 弃牌/先碰被服务端采纳）。
  **已知待校准**：① smart 的 chi 载荷被 409 INVALID_ACTION（无接入指南佐证，事件结构与 action 不同构）
  → 需拿指南对拍后重试；② 4 机器人互打一轮未见自摸胡/fan detail（多流局或统计口径未命中）→ 建议
  与含人类/更强对手的房间或直读 round_ended 对拍胡/fan。
- **P6** MC教师→BC→对手池（需 GPU/torch；依赖 P4 产数据）。

## 跑法速查（在 `ai/` 下，conda env `hzbot`）
- 全量单测：`python -m unittest discover -s tests`（约 83 项）
- 牌效回归：`python -m unittest tests.test_eval_hand`
- A/B 评测：`python -m hzbot.eval.bench --n 400 --seats smart hz smart hz --jobs 4`
- 结算离线自检：`python -m tools.fan_calc_probe --offline`

## 参考库（放 `/Users/mac/Code/mahjong-refs/`，非仓库内）
- `mahjong/` = MahjongRepository/mahjong（MIT，shanten 已 vendored 进引擎）
- `majiang/` = white0dew/majiang（TS，癞子向听思路参考）
- `Hangzhou-Mahjong-AI/` = CommitHu（GPL，RL 工程范式参考）
