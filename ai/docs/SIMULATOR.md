# 本地模拟器口径（SIMULATOR）说明

> 离线 lab 的地基 `ai/hzbot/sim/`。本文件逐条列出与真服/既有 net 代码的口径对照与**已知差异**，
> 供 P0→P3 各阶段验收对拍时参照。更新口径须同步本文件。

## 与真服一致（按 STRATEGY.md §0 实现）

- 136 张（34 种 ×4），白板 = 财神 = 百搭；不能吃/碰/杠/胡白，只能留/打/补牌。
- 只能自摸胡（无点炮、禁抢杠胡）。
- 胡 = 4 面子 + 1 将；七对仅门清；副露后仍可普通胡。
- 抓打圈：打出财神后，其余玩家不能吃/碰/明杠（可暗杠与自摸胡），出牌只能打刚摸的；以打白者再出牌为界。
- 牌底：最后 10 墩（20 张）不摸且禁杠；无墙可摸 → 流局；流局庄家连庄。
- 吃最多 2 摊、碰/杠不限（吃当前版本引擎尚未实现 chi——P0 旧口径同 net/game_loop）。

## 口径差异（离线 vs net/真服客户端）——务必知晓

1. **杠后补摸胡（杠上花）判定**
   - 离线 `_can_win` 用**结构性口径**：杠计 1 组面子，补摸后 concealed 恒为 `14-3M`，partition 能分即胡 → **杠上花可正常判出**。
   - `net/engine/hu.py` `win_from_state` 默认 `gang_extra_credit=True` 会为每个杠补 1 个虚拟白，导致"杠后补摸"11 张判定为 False（只有 10 张才 True）。经实测这是客户端**潜在 bug**（杠上花基本判不出）。
   - 决策：离线取正确口径；真服侧修复（`gang_extra_credit` 置 False 或等价重构）留待 P2 与 fan-calc 校准一并处理。

2. **爆头判定成本优化**：爆头 = "摸任意 1 张即胡" 在无财神时不可能（13 张无白至多单钓）。引擎在摸牌前仅当手牌含白板才做 `is_baotou` 预检；不影响结果，只省计算。注意 `is_baotou` 语义本身（4 白不算爆头）与 net 一致。

3. **出牌后庄家归属（连庄口径，2026-09-12 用户确认，不再是假设）**：
   - 默认 `dealer_rule="winner"`：**胡家上庄 + 流局庄家连庄**（庄家自摸胡即庄家连庄；闲家胡则赢家坐庄）。
     注意这条口径下"赢一把就立刻继承庄位 ×8"，庄位跟着手热走。
   - 备选 `dealer_rule="classic"`：庄家胡连庄 / 闲家胡**庄家下家**上庄 / 流局连庄。
   - 两口径**只在"闲家胡牌后谁坐庄"分歧**；流局、庄家胡完全一致。
   - 实现在 `game.next_dealer_seat(rule, winner, dealer)`（单一真源），`play_round(..., dealer_rule=)`
     写入 `RoundResult.next_dealer`，`sim.runner.run_match` 用它串场。
   - **连庄不额外翻倍**：赔付仍按 `scoring.score_round` 固定 ×8/×1，连庄只改变谁长期吃庄位。
     若要"连庄 N 次 ×N"，需另在 score_round 层乘系数（当前未做，留作扩展位）。
   - 仍**未与真服对拍**：以上为用户口径确认，非服务端实测；若日后拿到真服跨局庄位日志，用
     `next_dealer_seat` 对拍校准。

3b. **连庄整场 bench**（`eval/bench.py`）：`--rounds N` 每场 N 局连庄串联（默认 8=开连庄，
   `--rounds 1` 回到旧的单局口径）；`--dealer-rule {winner,classic}`。座位与起庄按场次 m 轮换。
   **CI 按"场"聚合**（同场各局因连庄相关，按局算会低估方差）。

4. **得点近似**：`_settle` 用"底分1 × 分支(七对×2) × 2^杠数 × 4白×2 × 爆头×2 × 庄闲(8/1)"，**未校准**；P2 用真服 fan-calc fixtures 换成 `engine/scoring.py` 精确口径。P0 内只用其作相对排序，不用于精确分数结论。

5. **baseline/random 永不胡**：它们 `hu_on_win=False`，离线引擎不会替它们提交自摸胡（真服有服务端超时自动胡兜底，离线无）→ 它们只能当"送分/拖慢"对手；作强度对手时应使用 `hz`（或后续 SmartPolicy）。

6. **旧 hz 离线速度**：hz 的 `pick_discard` 每手对候选做多次 `wait_tiles`（34×递归），4×hz 约 20 局/s；P1 用 `eval_hand`（向听/进张，缓存）替换决策评估后提速。

## 确定性约定

- 整局墙序与随机流由显式 `random.Random(seed)` 决定；bench 对 `RandomPolicy` 等依赖全局 `random` 的策略另做 `random.seed(seed)`。
- 同 seed + 同策略组合 → 逐字节一致的 `RoundResult`（有单测锁定）。

## 待办（后续阶段回填）

- P2：`engine/scoring.py` 精确番型/得点 + 真服 fan-calc fixtures 校准；同步修 `hu.py` 杠上花口径。
- P3：`sim/game.py` 补 chi（吃）窗口与"吃≤2"约束；claim 决策迁往 `strategy/claim.py`。
- P4：`_Game` 需支持从任意中途态快照续跑（mid-game resume）供 MC rollout。
- P5：用真服历史局（logs）与离线重放对拍，逐条把差异冻结回本文件。
- **连庄口径待真服对拍**：`winner`/`classic` 是用户确认口径，尚无服务端跨局庄位日志验证；
  拿到后用 `next_dealer_seat` 逐局对拍。
