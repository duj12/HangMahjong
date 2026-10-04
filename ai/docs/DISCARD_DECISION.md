# smart8 弃牌（切牌）决策逻辑：两个入口 + 两级主键链

smart8 = **v6 的副露/杠/判胡 + 全新的弃牌层**（`_pick_discard_v8`）。本文件把**切牌**这一层
画全 —— **摸牌后**与**副露后**两个入口走的是**同一条链**（2026-10-04 起，见 §0）。

> 代码唯一真源：`hzbot/strategy/smart.py::_pick_discard_v8`；入口分发在 `SmartPolicy.decide`。
> 阈值全部是 `SmartV8Policy` 的类属性 / env。本文件**由图对码**，改代码必须同步改这里。
> 相关：[HU_DECISION.md](HU_DECISION.md)（判胡那层）、[DISCARD_CHAIN.md](DISCARD_CHAIN.md)（设计沿革）、
> [STRATEGY.md §3](STRATEGY.md)（v2/v3/v4 对照）。

## 0. 两个入口（走同一条链）

| 入口 | 谁调用 | 手牌形态 |
|---|---|---|
| **摸牌后** | `SmartPolicy.decide(board)` → `_discard_eff()` → `_pick_discard_v8` | 14−3M 张，含刚摸那张 |
| **副露后** | `claim._v6_candidate`（认领评估）→ **同一个** `_pick_discard_v8` | 副露成立后的手 −1（弃完 = 13−3M′） |

> ⚠️ **2026-10-04 之前**副露后走的是 `_pick_discard_v6`（v6 老键，`(-爆头tier, 摸张)` 排在
> 进张之前）—— 即 smart8 的**副露后切牌从来没走过 v8**，是"第三套逻辑"。
> 现按 `_discard_eff()` 分流：`v8` → `_pick_discard_v8`；其余仍是 v6（**v6 逐字未动**）。
> 见 `claim.py::_v6_candidate` 的注释与 commit `a7c4e6e`。

**副露后还有一层连带**：`_v6_candidate` 是用**弃张之后的手**去算 key（`-sh1, -tier1, n1, eff1`）
决定*要不要副露*的 —— 所以切牌换成 v8 之后，**少数手的"要不要副露"本身也会跟着变**（必然：
否则 key 描述的是一个我们不会有的手）。

## 1. 候选池（硬约束，与 v3 逐字相同）

- 从 `ids` 里取所有**不同的**张，排除 **财神（白，永不打）** 与 `hold`（`protected_tiles`
  保护的"捏着的杠张"）。
- **若候选被清空** → 解除保护兜底（只排除白）。
- 每个候选只保留**向听最小**的那批（`shanten(after, melds).best`）。这是**硬筛**，不是一层键。
- **抓打圈**：`decide` 在更上层短路 —— 圈内只打刚摸的那张（`board.catch_play and drawn_tile`）。

## 2. 第 1 层：容差带（**唯一**有权淘汰候选的维度）

```
top[t] = 听牌态 ? _wait_quality(after)   # 听口枚数（存量加权）
                : _eff_total(after)      # 进张枚数（存量加权 win+advance）
ΔE     = 非听 且 best ≥ 3 ? chain_band_far(2) : chain_band(0)
band   = { t : max(top) − top[t] ≤ ΔE }
```

`ΔE` 是**唯一的取向旋钮**：`0` = 纯进张/听口（形状与番数只在完全打平时说话）；
调大越偏形状。远态（≥3 向听）默认放到 2，因为"离听牌还远、进张集合会变"，形状更值钱。

**听牌态还有两条扩展**（它们也往带里**加**候选 —— 这是 v8"爆头进带内"的落点）：

### 2a. 有白 · 爆头交换率（2026-10-03）

只当 **听牌 + 有白 + `chain_baotou`**：对未进带的 `t`，若

```
爆头摸张(a) − 基准组爆头摸张  ≥  听口损失(t) − slack
```

就把它也放进带。基准 = **听口最好的那一组**（该组的爆头摸张取最大）。
`slack = HZ_V8_BAOTOU_SLACK`（默认 0 = 原式；试过放宽，语料单调变差，见 §5 注）。

> **无白时自动退化**：`爆头摸张` 恒 0 ⇒ 越不了级 ⇒ 带 = 纯 ΔE 带。

### 2b. 无白 · 愚形 · 保爆头期权（2026-10-03）

只当 **听牌 + 无白 + `keep_baotou_on_gyokei`**，且**听口最好的那一组里没有两面听**：
在 `tmax − top[t] ≤ keep_baotou_tol(2)` 内，若 `one_draw_to_any(a)`（存在一张牌使
"再切一张即进爆头"）→ 该 `t` 进 `_keep_baotou` 集合并入带。

> 这是**存在性**判据而不是张数判据：无白局面里 `baotou_tier` 看不到这条期权
> （`skip_white=1` 时无白恒 tier 2），只能靠 `one_draw_to_any` 显式问"能不能"。

**兜底**：`band` 为空时 → 取听口/进张最大的那一组。

## 3. 第 2 层：带内按序比较（每维**唯一槽位**、**无否决权**）

`chain_key(t, a)` 返回元组，**越大越好**（`max` 取值）：

| # | 槽位 | 含义 | 开关 |
|---|---|---|---|
| 2.-1 | `1 if t in _keep_baotou else 0` | 走 §2b 那条期权 | 仅当 `_keep_baotou` 非空 |
| 2.0′ | `top[t]` | **期权集合内部的听口序**（2026-10-04 加） | 同上 |
| 2.1 | `−爆头tier, 爆头摸张` | 番数潜力。**听牌态排在这里**（`cut_loss` 之前） | `chain_baotou` |
| 2.2 | `−cut_loss(t, a)` | **被切那张自身**的代价（浮张/孤张最便宜、字牌孤张 0、面子 `FACE_LOSS`） | — |
| 2.1′ | `−爆头tier, 爆头摸张` | **非听牌**才用的位置（番数在 `cut_loss` **之后**） | `chain_baotou` |
| 2.3 | `cut_priority(t)` | 字牌 > 边 > 中的弃张优先级 | — |
| 2.4 | `_v8_keep_blocks(...)` | 保块数（面子/刻子/延伸张/活对子） | `chain_keep_blocks` |
| 2.5 | `_shape_terms(a, ...)` | 形状质量（量的是**剩余手**） | `chain_shape_terms` |
| 2.6 | `_connection_score(a)` | 关联分（孤张 vs 关联张，§8 本意） | `chain_connect` |
| 2.7 | `_struct_score(a, pub)` | 末位兜底 | — |

⚠️ **2.1 与 2.1′ 的次序是刻意的**（2026-10-04）：听牌态把**番数潜力提到 `cut_loss` 之前** ——
否则交换率放行进来的候选又被 `cut_loss` 否掉，第 2.1 维根本轮不到（实测 4177 个听牌决策点，
一致率 91.6% → 92.9%）。**非听牌保持原序**（2026-10-03 的"进张全平时字牌先切"依赖它）。

## 4. 流程图

```mermaid
flowchart TD
    A(["入口：摸牌后 decide / 副露后 _v6_candidate"]) --> B["候选池：排除 财神 + hold<br/>（清空→解除保护）"]
    B --> C["硬筛：只留**向听最小**那批"]
    C --> D{"向听 = 0（听牌）？"}
    D -- 是 --> E1["top[t] = 听口 _wait_quality"]
    D -- 否 --> E2["top[t] = 进张 _eff_total"]
    E1 --> F["带 = top 落在 ΔE 内<br/>ΔE = chain_band(0)，非听且≥3 向听用 band_far(2)"]
    E2 --> F
    F --> G{"听牌 且 有白 且 chain_baotou？"}
    G -- 是 --> G1["2a 交换率：Δ爆头摸张 ≥ Δ听口 − slack<br/>（爆头候选也进带）"]
    G -- 否 --> H
    G1 --> H{"听牌 且 无白 且 听口组无两面？"}
    H -- 是 --> H1["2b 期权：tol(2) 内 one_draw_to_any 的候选进带<br/>（记入 _keep_baotou）"]
    H -- 否 --> I
    H1 --> I["兜底：带为空 → 取 top 最大那组"]
    I --> J["带内比 chain_key（越大越好）"]
    J --> K(["返回 max(band, key=chain_key)"])

    classDef pick fill:#e8f5e9,stroke:#2e7d32
    classDef ext fill:#fff3e0,stroke:#ef6c00
    class K pick
    class G1,H1 ext
```

### 纯文本版

```
入口（摸牌后 / 副露后）
├─ 候选池：排除 财神 与 hold（保护张）；清空则解除保护
├─ 硬筛：只留**向听最小**那批          ← 唯一有权淘汰的硬条件
├─ 第 1 层（带，唯一有权淘汰的维度）
│   ├─ 非听 → top = 进张 _eff_total
│   ├─ 听牌 → top = 听口 _wait_quality
│   ├─ ΔE：非听且 ≥3 向听用 band_far(2)，其余 chain_band(0)
│   ├─ 扩展 2a（听牌·有白）：Δ爆头摸张 ≥ Δ听口 − slack → 也进带
│   ├─ 扩展 2b（听牌·无白·愚形）：tol(2) 内 one_draw_to_any → 进带并记 _keep_baotou
│   └─ 兜底：带空 → 取 top 最大那组
└─ 第 2 层（带内键，越大越好，每维唯一槽位、无否决权）
    2.-1 是否在 _keep_baotou
    2.0′ 期权集合内部：听口 top[t]        （仅 _keep_baotou 非空时）
    2.1  听牌态：番数潜力 −tier, 摸张      ← 排在 cut_loss **之前**
    2.2  −cut_loss（被切那张自身代价）
    2.1′ 非听牌：番数潜力 −tier, 摸张      ← 排在 cut_loss **之后**
    2.3  cut_priority（字牌 > 边 > 中）
    2.4  保块数        （chain_keep_blocks）
    2.5  形状质量（剩余手）（chain_shape_terms）
    2.6  关联分        （chain_connect）
    2.7  _struct_score（末位兜底）
```

## 5. 阈值速查

| 类属性 / env | 默认 | 管哪一条 |
|---|---|---|
| `chain_band` / `HZ_V8_BAND` | **0** | ΔE 容差带宽度（**唯一的取向旋钮**） |
| `chain_band_far` / `HZ_V8_BAND_FAR` | 2 | 非听牌且 ≥3 向听时的 ΔE |
| `chain_baotou` / `HZ_V8_BAOTOU` | 1 | 2.1 番数潜力是否进链 + 2a 交换率是否启用 |
| `chain_baotou_skip_white` / `HZ_V8_BAOTOU_SKIP_WHITE` | 1 | **不把「摸白」算成爆头进张** |
| `keep_baotou_on_gyokei` / `HZ_V8_KEEP_BAOTOU` | 1 | 2b 无白·愚形保爆头期权 |
| `keep_baotou_tol` / `HZ_V8_KEEP_BAOTOU_TOL` | 2 | 2b 允许的听口损失上限（张） |
| `HZ_V8_BAOTOU_SLACK` | 0 | 2a 交换率的松弛（`Δ爆头 ≥ Δ听口 − slack`） |
| `chain_keep_blocks` / `HZ_V8_BLOCKS` | 1 | 2.4 保块数 |
| `chain_shape_terms` / `HZ_V8_SHAPE` | 1 | 2.5 形状质量 |
| `chain_connect` / `HZ_V8_CONNECT` | 1 | 2.6 关联分 |

> **注（`HZ_V8_BAOTOU_SLACK`）**：试过放宽到 1/2，语料实测**单调变差**
> （玄武一致率 85.6% / 82.6% / 79.9%）—— 加法 slack 在听口侧没有上界，收下"丢 4 赚 2"
> 的同时也放进"丢 15 赚 13"。**维持 0**。
>
> 名词：**进张/听口** = `ukeire` 的**存量加权**（`4 − 已现 − 自持`）；**爆头 tier/摸张** =
> `ev.baotou_tier`（tier 越小越接近爆头）；**cut_loss** = `engine.blocks.cut_loss`
> （按被切那张在块里的角色定价）；**期权** = `ev.one_draw_to_any`（存在一张牌使"再切一张即进爆头"）。
