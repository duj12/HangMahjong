# v5 / v6 相对 v3 的改动一览（2026-10-01）

`SmartV5Policy` 与 `SmartV6Policy` **都继承 `SmartV3Policy`**（v6 不继承 v5，理由见
STRATEGY §10：继承 v5 会让「v6 的改进」与「v5 继承来的行为」分不清）。
所以两者的改动都是**叠在 v3 上的增补**，v3 本体 (`SmartV3Policy`) 不受影响。

## 一、总览

| | v3 | v5 | v6 |
|---|---|---|---|
| 类 | `SmartV3Policy` | `SmartV5Policy(SmartV3Policy)` | `SmartV6Policy(SmartV3Policy)` |
| 相对 v3 的改动 | — | **5 条**（v5 §1~§5） | **9 条**（v6 §1~§9）+ **1 项隐式** |
| 开关 | 无 | 5 个 `HZ_V5_*` | 9 个 `HZ_V6_*` + 4 个子参数 + `HZ_V6_SHAPE_DECOMP` |
| **全关后 = v3？** | — | ✅ 实测 **0/5874 决策点分歧** | ✅ 实测 **0/5874**（2026-10-01 补锚点后） |
| 默认相对 v3 的偏离 | — | 1.72%（§3/§4 本就默认关，只剩 §1/§2/§5） | 待测 |

> 实测口径：同一批 5874 个真服决策点（22 个房，`玄武-2346` 所在局），逐点比对
> `decide`/`decide_claim`/`decide_hu`/`decide_gang` 的返回。

## 二、v5 的 5 条（全部只在 `SmartV5Policy` 生效）

| § | 内容 | 作用面 | env（关掉） | 默认 |
|---|---|---|---|---|
| §1 | **七对保护**：门清 + 七对路线 → 不碰不吃不明杠 | 副露 | `HZ_V5_SEVEN=0` | 开 |
| §2 | **七对弃牌**：存量优先 + 保刻子（含平手确定性随机 `HZ_V5_SEED`） | 弃牌 | `HZ_V5_SEVEN_DISCARD=0` | 开 |
| §3 | **转单骑**：副露侧 `reform_to_tanki` + 弃牌侧 `_tanki_discard`，**仅闲家** | 副露 + 弃牌 | `HZ_V5_TANKI=1`（开） | **关**（2026-09-17 起，因「宽听上开刀」） |
| §4 | **k1 分档门**：白数 × 墙深 × 庄闲 + 对手副露门（有人 3 副露则自摸直接胡） | 判胡 | `HZ_V5_K1=1`（开） | **关** |
| §5 | **爆头听时的飘财副露例外**：爆头听 + 副露后切白仍任意即胡 + 还有摸牌机会 → 记飘 ×2 | 副露 | `HZ_V5_DRIFT=0` | 开 |

**设计上就保证了可回退**：`tests/test_v5.py::V5FallbackTest` 钉住「关掉全部 v5 开关 ≡ v3」。
v5 只做三处增补（派发表加 `"v5"`、`decide_hu` 的 k1 抽成钩子、`decide_claim` 前置两条新路径），
其余路径**逐字**走 v3。

## 三、v6 的 9 条

| § | 内容 | 作用面 | env | 默认（括号内 = v3 值） |
|---|---|---|---|---|
| §1 | 非听牌同级副露（朝爆头/单骑靠） | 副露 | `HZ_V6_OPEN_SAME=0` 关 | 开 |
| §2 | 吃法**跨吃法比较**取最优（v3 是首个通过就 return） | 副露 | `HZ_V6_CHI_BEST=0` | 开 |
| §3 | **对子 > 边坎**（碰可碰三家、吃只吃上家，v3 无此建模） | 弃牌主键 | `HZ_V6_PAIR_W` | 250 → 2.5（v3 = 150 → 1.5） |
| §4 | 早旬暗刻留手，等摸白杠爆 | 杠 | `HZ_V6_HOLD_TRIP=0`；`_WALL` | 开 / 活墙 ≥ 32 |
| §5 | **刻子不拆**：刻子拆形代价 30 → 60；听牌态另加「破刻子罚 4 张」 | 弃牌主键 | `HZ_V6_TRIP_LOSS` / `TRIP_WAIT_PENALTY` | 60 / 4（v3 = 30 / 无） |
| §6 | **碰门**：绝张不硬拒 —— 只要碰后爆头 tier 改善，见四张也碰 | 副露 | `HZ_V6_PENG_GATE=0` | 开 |
| §7 | 七对 / 豪华七对（从 v5 的 `seven.py` 照抄实现，不继承 v5 的 §5） | 副露 + 弃牌 | `HZ_V6_SEVEN=0` | 开 |
| §8 | **保留有关联的牌**：`_connection_score` 折进主键 + 听牌态关联张罚 | 弃牌主键 | `HZ_V6_CONNECT_W` / `CONNECT_WAIT_PENALTY` | 10 → 0.1 / 2（v3 = 0 / 无） |
| §9 | **早旬弃胡追爆头**（白≥1、≥5 张爆头进张、非七对、活墙 ≥ 44） | 判胡 | `HZ_V6_EARLY_CHASE=0` | **开** |

**2026-10-01 新增（用户逐手校准批次，16 提交，详见 [STRATEGY §11](STRATEGY.md)）**：

| 开关 | 内容 | 默认 |
|---|---|---|
| `HZ_V6_EXT_NEEDS_BLOCKS` | 刻子延伸张保护**只在缺块或缺将时**生效 | 开 |
| `HZ_V6_BREAK_FACE` | 听牌态「保面子」降为破平项（**未听牌态**仍最优先） | 开 |
| `HZ_V6_RANK_FACES` | rank 硬筛：面子优先；`lost_non_float` 只在候选含孤张时参与 | 开 |
| `HZ_V6_PAIR_LIVE` | §3 对子权/拆对罚只在**对子还有剩张**时生效 | 开 |
| `HZ_V6_TENPAI_BAOTOU` | 听牌键加**爆头潜力**（排听口之前） | 开 |
| `HZ_V6_RETUNE_LOSS` | 听口枚数损失上限（碰/换听门） | 2 |
| `HZ_V6_TENPAI_RETUNE` | 听牌态副露允许换听（+交换率：爆头摸张增量 ≥ 听口损失） | 开 |
| `HZ_V6_TANKI_NEEDS_WHITE` | **无白时不转单骑**（按听牌存量切） | 开 |
| `HZ_V6_SHAPE_DECOMP` | 拆法用 `decompose_v6`（原为**无开关**的裸类属性） | 开 |
| `HZ_V6_SHAPE_RANK` | 形状键作硬筛（**仅诊断** —— 关掉会挂 §8 两个回归） | 开 |

**无开关的改动**：`_reduces_faces`（拆面子判据 = 完整面子块数不减）统一三处；
副露「不进向听」要求进张 ≥ +2；留杠 = 早旬 **且** 杠完真单骑；
**`ukeire` 自持含副露**（引擎级，v3/v5/v6 共用）。

另有两条**子参数**不在上表的主开关里，但同样要一起关才回到 v3：
`HZ_V6_PAIR_WAIT_PENALTY`（听牌态拆对罚，默认 3）、`HZ_V6_TRIP_EXTENSION`
（刻子延伸张加价，默认 300 → 3.0）。

## 四、v6 的「隐式项」—— 原先没有任何开关（2026-10-01 补齐）

这是本轮发现的问题：**光关掉上面那些 + 两条子参数，v6 仍不是 v3**（实测 455/5874 = 7.75% 分歧）。

| 隐式项 | 说明 | 状态 |
|---|---|---|
| `shape_decomp = True` | 拆法用 `blocks.decompose_v6`；同时驱动 `rank_key`、`_cut_loss_v6`、`_v6_chase_discard` | **原为裸类属性** → 本轮加 `HZ_V6_SHAPE_DECOMP=0` |
| `rank_key = _v6_shape_key` | 弃牌时**先按形状键硬筛**（组外直接淘汰），主键只在组内比 | 由 `shape_decomp` 驱动 |
| `win_key = tenpai_key` | 爆头听平手时的取法；v3 传 `None`（取首个命中） | 随 `_pick_discard_v6`，无独立开关 |
| `_v6_chase_discard` | 追爆头时改弃张（保对子/刻子）；已有 `if not shape_decomp: return fallback` | 由 `shape_decomp` 驱动 |

**后果**：把 `rank_key` 当硬筛（而不是破平键）会让形状键**压过主键**。实例（`玄武-2346`
第 2 局那手 `2w4w7w7w8w8b9b1t1t1t2t4t4t4t`）：最优桶只剩「弃 8w / 弃 2t」，
v6 主键 2t(14.0) > 8w(11.5)，本该切 2t（v3、v7、真人都切 2t）——但 `_v6_shape_key`
把 2t 筛掉，主键没机会比。同 `_pick_discard_v6` 里那句 `score_tolerance=0.25`
（本意「近似平手才破平」）在 `rank_key` 这条路上**被绕过**。

**本轮补齐**：`SmartV6Policy.v3_equivalent` 判定 + 各入口点整体回退 →
全旋钮回 v3 口径时 **0/5874 分歧**（与 v5 同级）。

```python
# 判定用「值」而不是开关名 —— 这样 HZ_V6_PAIR_W=150 这类"把值调回 v3"也认得到
v3_equivalent = (not open_same / chi_best / peng_gate / seven / hold_trip / early_chase
                 and not shape_decomp
                 and pair_w == PAIR_W and trip_loss == FACE_LOSS and not connect_w
                 and not trip_extension_penalty and not trip_wait_penalty
                 and not pair_wait_penalty and not connect_wait_penalty)
```

回退点：`_discard_eff()` → `"v3"`（弃牌换 `_pick_discard_v3`）、`_discard_kwargs()` → `{}`、
`decide_gang()` → `value_gang(ctx)`、`decide_claim()` 原有三开关锚点也含在本条件里。

## 五、想做消融时的注意

- **v5 可以直接「关全部 = 基线」**；v6 在本轮补锚点之前**不行**——拿「九条全关」当
  基线臂，会把 7.75% 的弃牌差异算进「九条的效应」。
- v6 的 §3/§5/§8 是**主键系数**，但它们只在 `rank_key` 筛过之后才生效 ——
  单独关它们常常看不出差别（实测九个消融臂 n1~n9 在同一手上全给同一答案）。
