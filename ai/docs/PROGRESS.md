# 杭州麻将 AI 提升 — 项目进度 (PROGRESS)

> 更新：2026-09-05。目标：先补基础牌效 → 蒙特卡罗 → 多 AI 对战 RL（开发计划见
> `/Users/mac/.claude/plans/immutable-snuggling-seahorse.md`）。

## 已完成里程碑（均有单测，`hzbot` conda 环境全绿）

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
- **P3b** 吃碰杠统一决策 + 杠时机(杠爆/延迟补杠) + 启 chi → 需改引擎决策 hook（用户要点"先碰、
  第4张捏手等爆头窗口再杠爆"落地点）。
- **P4** 蒙特卡罗决策层：前置 = 模拟器"中途态续跑/采样"（`sim/_Game` stepwise + from_state）。
- **P5** 真服验收（需局域网服务器/令牌，本地无法跑）。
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
