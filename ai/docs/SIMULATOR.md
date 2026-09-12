# 本地模拟器口径（SIMULATOR）说明

> 离线 lab 的地基 `ai/hzbot/sim/`。本文件逐条列出**与真服/既有 net 代码的口径对照与已知差异**，
> 供对拍与排查参照。**改口径须同步本文件**；打法口径见 [STRATEGY.md](STRATEGY.md)。

## 与真服一致（按平台规则实现）

- 136 张（34 种 ×4），白板 = 财神 = 百搭；不能吃/碰/杠/胡白，只能留/打/补牌。
- 只能自摸胡（无点炮、禁抢杠胡）。
- 胡 = 4 面子 + 1 将；七对仅门清；副露后仍可普通胡。
- **吃 ≤2 摊、碰/杠不限**；chi 只上家（`_apply_chi`，副露窗口 gather + 优先级：碰/杠 > 吃，座序最近先）。
- 抓打圈：打出财神后，其余玩家不能吃/碰/明杠（可暗杠与自摸胡），出牌只能打刚摸的；
  **打财神者本人不受限**（可吃碰明杠、可任意出牌）；圈内再打财神 = 财飘链 +1、打其他牌 = 链断圈解除。
- 牌底：**最后 10 墩（20 张）不摸且禁杠**；无墙可摸 → 流局。
- 连庄：**胡家上庄 + 流局庄家连庄**（见下 #3）。

## 口径差异（离线 vs net/真服客户端）——务必知晓

1. **~~杠后补摸胡（杠上花）判定~~ 已消解**：`hu.win_from_state` 的 `gang_extra_credit` 已默认
   **False**，与 sim 的结构性口径（杠 = 1 组面子、补摸后 concealed = 14-3M）一致 → 杠上花能判出。
   （注：早期文档把路径写成 `net/engine/hu.py`，实际是 **`hzbot/engine/hu.py`**。）

2. **爆头判定成本优化**：爆头 = "摸任意 1 张即胡" 在无财神时不可能（13 张无白至多单钓），
   故引擎在摸牌前仅当手牌含白板才做 `is_baotou` 预检；不影响结果，只省计算。
   ✅ **4 白口径已对齐平台（2026-09-12 修）**：门户 §1.2（2026-09-07 修订）「正好 4 张白板
   **亦按此判定**」，平台 fan-calc 神谕实测 `3顺+白白白白` → `baotou=1, fan=4`。
   `win_any_draw` / `hu.is_baotou` 里的 `BAI==4 → False` 硬排除已删。

3. **出牌后庄家归属（连庄口径，2026-09-12 用户确认）**：
   - 默认 `dealer_rule="winner"`：**胡家上庄 + 流局庄家连庄**（庄家胡即庄家连庄；闲家胡则赢家坐庄）。
   - 备选 `"classic"`：庄家胡连庄 / 闲家胡**庄家下家**上庄 / 流局连庄。
   - 两口径**只在"闲家胡牌后谁坐庄"分歧**；流局、庄家胡完全一致。
   - 实现在 `game.next_dealer_seat(rule, winner, dealer)`（单一真源），`play_round(..., dealer_rule=)`
     写入 `RoundResult.next_dealer`，`sim.runner.run_match` 用它串场。
   - **连庄不额外翻倍**：赔付仍按 `scoring.score_round` 固定 ×8/×1。
   - **尚未与真服对拍**：门户只说"流局庄家连庄"，未写闲家胡归属；真服可用 `round_ended`
     事件自带的 `dealer` 键对拍。

3b. **连庄整场 bench**（`eval/bench.py`）：`--rounds N` 每场 N 局连庄串联（默认 8 = 开连庄；
   `--rounds 1` 回到单局口径）。此时 **`--n` 是场数**而非局数。`--dealer-rule {winner,classic}`。
   座位与起庄按场次轮换。**CI 按"场"聚合**（同场各局因连庄相关，按局算会低估方差）。

4. **得点**：已切换到 `engine/scoring.py`（`compute_fan_tally` + `score_round`），
   替换了 P0 的 `_settle` 近似占位（该函数已不存在）。口径 = 底分 × 分支(七对×2) ×
   2^动作链(每杠/每飘×2) ×(4白×2)×(爆头×2)，庄闲 ×8/×1 —— 与门户 §1.4 一致。
   ✅ **豪华七对已建模（2026-09-12）**：`FanFactors.seven_quad_coef` 按"组四张"取幂 →
   七对×2 / 豪华×4 / 双豪华×8 / 三豪华×16，**四档已用神谕逐条对拍通过**。
   ⚠️ 仍待**在线**对拍的是 `FanFactors` 其余系数（如 `gang_win_coef`、`drift_coef`）。

5. **baseline/random 永不胡**：它们 `hu_on_win=False`，离线引擎不会替它们提交自摸胡
   （真服有服务端超时自动胡兜底，离线无）→ 只能当"送分/拖慢"对手；作强度对手应用 `smart1/2/3`。

6. **`tsumogiri` 占位臂**：摸啥打啥、不吃碰杠胡，决策 <1ms。用于隔离"决策复杂度"变量
   （net 代打定位时引入），也是 fast 对照臂。

## 确定性约定

- 整局墙序与随机流由显式 `random.Random(seed)` 决定；bench 对 `RandomPolicy` 等依赖全局
  `random` 的策略另做 `random.seed(seed)`。
- 同 seed + 同策略组合 → 逐字节一致的 `RoundResult`（有单测锁定）。
- 中途态可快照续跑（`GameSnapshot`/`from_snapshot`/`play_after`），供 MC rollout 用。

## 待办

- **真服对拍**：① ~~服务端 `wall_remaining` 是否含牌底 20 张死牌~~ **已结案（2026-09-12）**：
  实测**局初 `raw=83 > 64`** → 服务端**含**牌底 20 张，net 的运行时自校准已自动切 `tail=20`；
  ② 连庄口径（`round_ended.dealer`）；③ `FanFactors` 数值（`tools/fan_calc_probe`）。
- **`mc.py` 采样含死牌**：`remaining_by_kind` 把牌底 20 张也算作"可摸" → MC 高估进张。
  低优先（MC 默认关闭、未接入 smart3）。
- **平台 logs 离线重放对拍**：仓库内暂无 replay 工具。
