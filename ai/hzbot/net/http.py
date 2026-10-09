"""异步 HTTP(S) JSON 客户端：Bearer 认证 + 自签证书 + 429 退避。

服务端为 caddy 自签证书，需 verify=False；429 按 2s 退避重试（上限数次），
其余非 2xx 抛 ApiError（body 里通常是 {"error": CODE, "message": 中文}）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time

import httpx

from hzbot.net.latency import ClockEstimator

log = logging.getLogger("hzbot.http")

# 从路径里抠出对局 id（`/api/games/<gid>/state?...`），用于逐桌请求计数。
# **两种前缀都要认**：`a_` = 自由对战/正赛，`t_` = 测试房（只认 `a_` 会让测试房跑批的
# 逐桌统计整片空掉，而"空掉"看着像"没问题"）。
_GAME_IN_PATH = re.compile(r"/api/games/([at]_[0-9a-f]{12})")

# 每令牌请求上限（指南 §2.3：state 轮询与 action 同桶、跨对局聚合；notify SSE 不占额度）。
# 实测顶到文档上限 16/s 会打出 409~1216 次 429/轮（每次退避 sleep 1s），反而拖慢摄入；
# 收到 10/s 时 429 只有 47~111。故默认 10——速率不是并发那条约束，别顶满。
# 令牌桶速率。**门户 §2.3 配额表**（权威）：state 轮询 16 次/秒、每用户并发挂起轮询 ≤32、
# 自动匹配 10 次/分。曾经这里写 10、"并发上限 ~8"——那是**旧架构下的经验推断**，不是门户规定；
# 按门户我们可以用满 16/s（留一点余量取 15），且 10 条长轮询远在 32 并发之内。
# ★ 2026-10-08：桶参数**按摄入模式分别标定**（`HZ_LONGPOLL`，见 game_loop）。
#   长轮询模式：每次返回都**自带内容** ⇒ 需求量 ≈ 事件率。门户 v11 原文就是按这个形状算的
#   ——「M=10-11 桌事件驱动 bot 需求 ≈10×事件率 1.34/s ≈ **13.4/s**，16/s 下全覆盖」
#   ⇒ 取平台口径上限 16，把余量用满（旧默认 15 是 SSE 形状下标定的）。
#   SSE 模式（回退）：需求 10.47/s + 第二跳，维持 15 不动，保住 R0–R14 选出来的那个点。
_LONGPOLL_MODE = os.environ.get("HZ_LONGPOLL", "1") != "0"
TOTAL_RPS = float(os.environ.get("HZ_TOTAL_RPS", "16" if _LONGPOLL_MODE else "15"))
# 2026-09-12 M10 专项：并发 6→10（10 桌各挂一条长轮询，6 个槽位意味着永远有 4 桌在排队）。
# 速率同步 10→12：10 桌 × ~1 轮询/s 恰好占满 10/s，零余量；不提则测试结果会被令牌桶掩盖。
# ★ 2026-10-08：桶容量（突发额度）。**默认 1 = 任何时候最多攒 1 个令牌**，含义是
#   "任何同拍突发都被串行化"——10 桌在事件到达的同一瞬间一起重挂长轮询，最后一条要等
#   ~0.56s 才发得出去，而它在等的正是**下一个 1s 窗口**。
# ⚠️ R9 第 1 轮实测：需求量 `(GET+429)/时长 = (6914+916)/631 = **12.4/s**`（< 16 上限），
#   却仍然排出 `GET_bucket` p99 中位 **1413ms** —— 说明排队不是"均值超了"，是**同拍突发**：
#   10 张桌的 poll 在事件到达的同一瞬间一起返回、一起重挂。桶容量必须能一次吃下整波，
#   否则最后几条要等 ~0.5s，而它们等的正是下一个 1s 窗口。
#   ⚠️ 若 429/s 随容量上升，说明服务端对突发敏感，回落到 1~2。
# ★★ 2026-10-09 R12：**10 → 24**。R11b 三轮把因果摊开了：
#    · 第 1 轮 `GET_bucket` p50 = **0ms**（完全不排队）⇒ 副露失败 **1.0%**；
#    · 第 2/3 轮 p50 = **86~172ms** ⇒ 副露失败 ~11.5%。
#   机制：10 张桌的 poll 同拍返回时**一次抽走 10 个令牌**，而容量正好是 10 ⇒
#   **桶被抽空**，随后 ~625ms 内到达的请求全在等（`TOTAL_RPS=16` 要 625ms 才补回 10 个）。
#   等待期间这张桌**没有 poll 在飞**（与"空窗"等价）⇒ 摄入变晚 ⇒ 碰窗丢。
#   ⇒ 容量必须明显大于"一波的大小"（10），让一波之后桶里还剩得下：取 24。
#     这**不改线上节奏**（仍是 ≤16/s 均值、仍是同样的同拍突发），只是不再自我排队。
TOTAL_BURST = float(os.environ.get("HZ_TOTAL_BURST", "24" if _LONGPOLL_MODE else "1"))
# ---- 分层令牌桶（2026-10-07 Phase 1.2；同日由 R1/R2/R2b/R3 四臂实测定稿）----
# 四条臂（M=10 测试房，同一房同一指标）：
#   R1  严格 15/s            p99 1651ms · 超窗 11.9% · 代打 24 · 429 1132
#   R2  超发 + **记负债**     p99 2622ms · 超窗 14.2% · 代打 84 · 429 1303
#   R2b 超发 + **不记负债**   p99 **188ms** · 超窗 **5.1%** · 代打 **3** · 429 10810
#   R3  严格 + 长轮询         p99 1872ms · 超窗 12.2% · 代打 87 · 429 636
# 三条结论：
#   ① **严格限流在 M=10 下无解**。10 桌被同一帧 SSE 唤醒 ⇒ 10 个 GET 被桶串行化 0.67s，
#      排在最后那桌的 1s 碰窗必丢。要 p99<150ms 得把 ρ 压到 0.3 以下（需求 <4/s），
#      而"每事件一次 GET"的结构性地板就是 ~10/s（四臂实测请求总量都在 ~8000/角色，一样）。
#   ② **长轮询不是出路**（R3）：它没有第二跳，但每个事件仍要重挂一次，请求数一样、
#      桶一样饱和 ⇒ 和 R1 同形。参考项目能扛住是因为它**不做严格限速**。
#   ③ **负债才是毒药，不是超发**。R2 与 R2b 只差 `STRICT_TOKENS`，p99 2622→188ms：
#      超发把桶扣成负几千 ⇒ 撞墙守卫一收回超发权，"等一下"就从 67ms 变成秒级。
# 所以默认：增量与动作**有界超发且不记负债**，`bg`（快照/补拉）严格且封顶。
PRIO_SPLIT_ON = os.environ.get("HZ_PRIO_SPLIT", "1") != "0"
BG_RPS = float(os.environ.get("HZ_BG_RPS", "3"))          # bg 硬上限，绝不超发
# 超发档等桶的**上限**：拿不到就直接发（记 `_n_hot_over`）。
# 为什么不给超发档免桶：10 桌一起免桶就一起撞墙，429 连动作一起挡，比病更糟。
HOT_WAIT = float(os.environ.get("HZ_HOT_WAIT", "0.15"))
# 增量 `/state` **是否允许有界超发**（默认 1 = 现在行为）。
# 关掉（`HZ_HOT_OVER=0`）⇒ hot 转严格排队。`bg` 另有 3/s 硬上限，饿不死 hot，所以
# 最坏等待 ≈ 桶回填间隔（`TOTAL_BURST`/`TOTAL_RPS` ≈ 67ms）× 队列深度，不是秒级。
# ★ 为什么会有这个开关（2026-10-08 真服自由对战实测）：超发是**在测试房里**定案的
#   （R2b 超窗 5.1% vs R1 严格 11.9%），但那一轮里"要不要超发"是与**房间负载**耦合的。
#   真服自由对战的一轮里，10 桌外侧还有别的账号在抢同一个服务端，`hot_over` 累计
#   **2996 次 = 全部 GET 的 37.6%**，而被拒率从旧码的 2.3% 涨到 **18.3%** ——
#   同一轮里我们发的 GET **更少**（7966 vs 8355）、429 却 **8 倍**（1461 vs 194）。
#   超发把请求打进服务端墙里，每个 429 又让那条 hot 拉取晚一拍。所以这里必须可关、可测。
HOT_OVER = os.environ.get("HZ_HOT_OVER", "1") != "0"
# 墙守卫：最近 5s 内 429 超过这个数 ⇒ 关掉 hot 超发，冷却若干秒后自动恢复。
# 这是"想顶满又不撞墙"的答案——撞墙的信号由服务端自己给，不用我们猜。
WALL_429_GUARD = int(os.environ.get("HZ_WALL_429_GUARD", "3"))
# 墙守卫**是否也数 GET 的 429**（默认 0 = 判据不变：只数动作）。
# ★ 2026-10-08 真服自由对战：一轮里 POST 429 = **0**，429 100% 是 GET（三次实测：
#   1461/1461、5334/5334、7394/7394 全是 GET）⇒ 守卫**全程 `wall_gated=0`，从没触发过**。
#   这是真服与测试房的结构性差别（测试房四个座位都是我们自己，动作 429 才会出现）。
#   开成 1 时务必同步调大 `WALL_429_GUARD`：真服 GET 429 约 10 次/5s，仍按 3 会让守卫常开
#   ⇒ 等于关掉超发 ⇒ `GET_bucket` p99 回到 2.3s（见 R1 实测）。
WALL_GUARD_GET = os.environ.get("HZ_WALL_GUARD_GET", "0") != "0"
WALL_COOLDOWN = float(os.environ.get("HZ_WALL_COOLDOWN", "5.0"))
# 非动作请求吃到 429 后的退避上限（秒）。旧值 1.5s/1.0s：桶以 ~12/s 回填 ⇒ 0.2~0.5s
# 就够重试，而 1.0s 对一个 1s 的碰窗**等于判死刑**。
# ⚠️ 原注释说"删退避 429 翻倍"，那是在**严格记账（1.1）之前**测的 ⇒ R2 必须重测；
#    真翻倍就回退到 0.5。
NORM_429_BACKOFF = float(os.environ.get("HZ_NORM_429_BACKOFF", "0.35"))
NORM_429_BACKOFF_CAP = float(os.environ.get("HZ_NORM_429_BACKOFF_CAP", "0.6"))
# 严格记账（Phase 1.1）：超发时**扣令牌记为负债**，后续请求要把它等回来。
# ★ 2026-10-07 实测**默认关闭**——负债本身就是毒药：
#   R2（超发 + 记负债，全量 hot）= `GET_bucket` p99 中位 **2622ms**、超窗率 **14.2%**、代打 84；
#   R2b（同样的超发，**不记负债**）= p99 **188ms**、超窗率 **5.1%**、代打 3。
#   两臂只差这一个开关。机理：超发把桶扣成负几千 ⇒ 一旦撞墙守卫临时收回超发权，
#   "等一下"就从 1/15s=67ms 变成要等几千个令牌 ⇒ 秒级排队 ⇒ 窗口全丢。
#   而**不记负债**时桶永远 ≥0，最坏也只是 67ms —— 超发权收回与否都不致命。
# 关掉也意味着桶不再是速率闸（超发免费）⇒ 服务端会看到我们的突发并回 429（R2b：32% GET 被拒）。
#   这是**明知的取舍**：429 会被重试接住（POST 429 = 0），代价记在服务端而不是我们的窗口上。
#   要回到"严格限速、宁可丢窗也不撞墙"就把这里设 1。
#   ⚠️ 2026-10-08 真服自由对战补测：上面那条取舍**在真服不成立**（超发买不到超窗率、
#      429 涨 8 倍）⇒ 见 `HOT_OVER`。这里保持默认关（= 不记负债），否则会回到 R2 的秒级排队。
STRICT_TOKENS = os.environ.get("HZ_STRICT_TOKENS", "0") != "0"
# 并发在飞上限：服务端掐的是"并发在飞请求"，实测 >~8 即 429（顶到 10 会打出一千多次 429，
# 每次退避 sleep 1s，反而把摄入拖慢）。默认 6——配合下方 SSE 驱动摄入（不再常挂长轮询）时
# 根本用不满；HZ_MAX_CONC 可调。
MAX_CONC = int(os.environ.get("HZ_MAX_CONC", "10"))   # 门户 §2.3：并发挂起轮询 ≤32
# ★ 2026-10-08：**挂起的长轮询单独一条额度**，不吃 `_conc`。
#   门户 §2.3 明写「每用户并发挂起轮询 ≤32」，而 `_conc` 本意是"在飞干活"的闸（默认 10）
#   —— 10 张桌各挂一条长轮询就把它占满，于是快照 / cursor 补拉 / 任何别的 GET 全排到后面
#   （R2/R3 那两轮长轮询臂的错误归因就在这：指标变差被记到"长轮询"头上，其实是并发槽被自己占满）。
#   挂起期间不占 CPU、不发字节（服务端不推就不动）⇒ 给它一条独立的宽闸。
HANG_CONC = int(os.environ.get("HZ_HANG_CONC", "24"))
# 挂起档是否走"严格等令牌"。**默认 0 = 有界超发**（2026-10-09 R13 按 25 轮实测改的默认；
# 见 `_acquire` 里 hang 分支的推导：严格档会让这桌在桶里排到 ~800ms，那段时间没有 poll 在飞）。
HANG_STRICT = os.environ.get("HZ_HANG_STRICT", "0") != "0"
# 动作 POST 为并发槽位最多等多久（秒）。见 request() 里的说明：绝不为槽位久等。
ACT_CONC_WAIT = float(os.environ.get("HZ_ACT_CONC_WAIT", "0.15"))
# 动作 POST 吃到 429 后的退避（秒）。服务端给的建议退避是 1s，但碰/吃窗口只有 1s
# —— 老实退 1s 等于判死刑（实测 M10 下 429 达 ~9/分钟，每次瞎 1 秒）。故动作改短退避。
ACT_429_BACKOFF = float(os.environ.get("HZ_ACT_429_BACKOFF", "0.1"))
# ★★ 2026-10-08 R6：**重试风暴**的治理。真服实测（R0，900s）：**物理发送 10324 次 vs
# 逻辑请求 7966 次 = +29.6%**，多出来的 **2358 次全是重试**，占全部发送量的 22.8%。
# 而重试的两条路都在**把重试重新同步**（= 雷群，thundering herd）：
#   ① `ACT_429_BACKOFF=0.1` 是**常数** ⇒ 同一瞬 429 的 N 个请求，0.1s 后**又同时**回来；
#   ② `_acquire` 在**重试循环里面**（`request()`），⇒ 重试**和首发享有同一条白送权**，
#      等 150ms 拿不到令牌就一起发出去。
# 而桶**本来就是错开器**：`TOTAL_RPS=15` ⇒ 每 67ms 放一个令牌 ⇒ N 个重试只要**真去排队**
# 就自然摊成 N×67ms（10 个 → 670ms）。上面两条把它绕过了。
# 三个开关**默认全 0 = 今日行为**（照 R5 的纪律：先跑臂，赢了再改默认）：
#   `HZ_RETRY_STRICT=1`      —— 重试不许白送：改走严格等待（**不记负债**，见下面 `over` 的推导）
#   `HZ_RETRY_JITTER=1`      —— hot 的退避改成抖动指数（随机数只负责打散"同时醒来"这件事）
#   `HZ_RETRY_WINDOW_ONLY=1` —— 平峰（没有窗口开着）的增量拉取**不重试**：`seq=N` 的语义是
#                               "给我 N 之后的所有事件"，下一次唤醒会一次补回来
RETRY_STRICT = os.environ.get("HZ_RETRY_STRICT", "0") != "0"
RETRY_JITTER = os.environ.get("HZ_RETRY_JITTER", "0") != "0"
RETRY_BASE = float(os.environ.get("HZ_RETRY_BASE", "0.35"))    # 抖动退避的基数（秒）
RETRY_CAP = float(os.environ.get("HZ_RETRY_CAP", "1.0"))       # 抖动退避的上限（秒）
# 动作 POST 自身的超时（秒）。出牌窗 DiscardTimeoutSec=3s，超过这个再返回也已经丢窗，
# 但不设超时的后果**严重得多**：半开连接上它既不返回也不抛错 → `_submit` 的
# `except ApiError` 永不触发 → 该桌整局静默、无异常无日志、只有 heartbeat 才救得回。
ACT_TIMEOUT = float(os.environ.get("HZ_ACT_TIMEOUT", "5.0"))
# httpx 连接池上限。**必须显式配置**：默认值 100 在"泄漏的 SSE 流 + 池等待无超时"
# 组合下会让**所有**请求永久阻塞（httpx 的 `Timeout(None)` 连 pool 获取超时一起关掉）。
# ★ 2026-10-09 R14：32 → **96**，keepalive 16 → 32。理由来自繁忙时段的失败现场：
#   当轮 `提交`（= POST 全程，含 `_client.request` **内部的连接池等待**）在失败样本上
#   是 **717 / 1109 / 1177 / 1196 / 1212 / 2491ms**，而我们的两道闸已经封了顶
#   （`POST_bucket` p99 172ms、`POST_conc` p99 ~150ms）⇒ 那 0.4~2.5s 只能出在
#   "等连接 + 服务端"。悬停的长轮询**整段占着连接**（10 桌 = 10 条常年不放），
#   再叠上短拉/补拉/快照，32 条的上限在繁忙时段本来就吃紧；`keepalive=16` 还会
#   让空闲连接反复被回收、**每次重连都要 TCP+TLS 握手**。宁可把池子开大。
#
#   为什么不需要担心服务端：并发挂起 ≤32 是**每用户**的额度，而这里说的是**本机
#   连接池容量**——池子大只是让我们能同时持有更多连接，不代表会更猛地打服务端
#   （请求速率仍由 `TOTAL_RPS` 令牌桶管着）。
MAX_CONN = int(os.environ.get("HZ_MAX_CONN", "96"))
MAX_KEEPALIVE = int(os.environ.get("HZ_MAX_KEEPALIVE", "32"))
# 同时挂着的 SSE（/notify）流上限。正常 = 桌数 M（一轮会话 1 个 token 带 M 张桌）。
# 留足余量（桌数 M=10 + 换局/重建期的重叠），但**不能不管**：泄漏的任务会一直开新流，
# 实测单桌打出 12208 条 /notify。取 16：既有余量，又能在真泄漏时把风暴挡住。
MAX_SSE = int(os.environ.get("HZ_MAX_SSE", "16"))
# SSE 流的**空闲**读超时（秒）：两次数据之间的上限，不是整条流的寿命。
# 取值必须**宽**——/notify 的推帧清单不含"发牌"，局间/局末空闲几分钟是正常的，
# 取小了会把健康流反复掐断（`ccc393e` 用 60s，实测重连数 5.6×，随即被回退）。
# 这里只负责最终发现 TCP 半开；活跃性由 `_notify_loop` 的退避负责。
SSE_IDLE = float(os.environ.get("HZ_SSE_IDLE", "300"))
# 取 SSE 流槽位的等待上限（秒）；拿不到就报错让 `_notify_loop` 退避重试。
SSE_SLOT_WAIT = float(os.environ.get("HZ_SSE_SLOT_WAIT", "5.0"))
# 非 urgent 请求等并发槽位的上限（秒）。超时抛 ApiError(0) 交给上层退避——
# 宁可少打一次，也不能让 MAX_CONC 个卡住的请求把整桌主循环永久堵死。
CONC_WAIT = float(os.environ.get("HZ_CONC_WAIT", "5.0"))

# ---- 探针分桶（R7a，2026-10-08）------------------------------------------------
_SNAP_SEQ0 = re.compile(r"[?&]seq=0\b")


def _net_label(method: str, url, timeout) -> str:
    """把一次请求归到「路径类别 / 超时档」，供 `GET_net[<label>]` 分段统计。

    ★ 为什么要**超时档**（这一版的关键，不是可有可无的细分）：
    `_poll_short`（read=**1.5s**）与 `_poll`（read=**45s**）打的是**同一个 URL** ——
    `/api/games/{gid}/state?seq=N`，只有超时不同。于是「`GET_net` p99 秒级」这句话
    现在有两种完全相反的解释：
      · 短拉自己就慢 ⇒ 真问题，得修；
      · 长轮询在等（局间等发牌本来就是几十秒的事）⇒ **良性**，一分钱不用花。
    一个**成功**耗时 4.9s 的 GET，在短拉下**不可能**（1.5s 就断了）⇒ 那批只能是长轮询。
    不分超时档，就会把良性的局间等待算成「我们的摄入延迟」—— 这是本次归因最容易踩的坑。

    另一处只有分桶才能看见的：`seq=0` **全量快照**（历史上 5132 次把 429 打爆的那个）
    与增量 `/state` 打的是同一个 endpoint，混在一起时分不清是谁在拖尾巴。
    """
    p = str(url).split("?", 1)[0]
    if p.endswith("/api/me"):
        return "me"
    if p.endswith("/state"):
        if _SNAP_SEQ0.search(str(url)):
            return "snap"
        # 只有 state 需要分短/长：其余路径的超时基本固定，分了也没信息量。
        t = getattr(timeout, "read", timeout)
        if t is None:
            return "state.long"          # 不带超时 ⇒ 走 default(45s) ⇒ 长轮询
        return "state.short" if float(t) <= 5.0 else "state.long"
    if p.endswith("/action"):
        return "act"
    if p.endswith("/match"):
        return "match"
    if "/tournaments" in p:
        return "tourn"
    return "other"


# ---- 链路级共享退避 ----
# 任一请求吃到"连接层错误"就**全体让路**：10 桌各退各的会合成持续压力，把恢复拖长
# （实测 0914 夜場冻结期 10 桌 × 每 2.5s 重试 ≈ 4 次/秒的无效请求，持续 6 分钟）。
LINK_BACKOFF_BASE = float(os.environ.get("HZ_LINK_BACKOFF_BASE", "1.0"))
# 上限取 5s（不是 15s）：这个闸只拦非 urgent 的轮询，而轮询正是"摄入闭环"的输入端 ——
# 压太久等于让整桌看不见事件（越压越晚、越晚越超窗）。
LINK_BACKOFF_CAP = float(os.environ.get("HZ_LINK_BACKOFF_CAP", "5.0"))
# **默认关**（2026-09-14 实测后改）：闸的收益是"真断链时别各退各的"（**未证实**），
# 代价是"摄入被压晚"（**已实测**：房 a_f7da20bbc114 那轮闸启用 27 次，代打率 1.9/局,
# 是基线 0.21 的 25 倍）。既然轮询变晚**直接**造成超时摸切，而"重试风暴拖长恢复"只是推测，
# 默认就该关。**链路不可达/恢复的计数与日志全部保留**（那是诊断价值所在，零延迟代价）——
# 想开闸压重试风暴用 `HZ_LINK_GATE=1`。
LINK_GATE_ON = os.environ.get("HZ_LINK_GATE", "0") != "0"
# **连续**失败到这个数才启动全会话退避。门限不能是 1：实测 2026-09-14 12:12 那轮，
# 孤立的一次 ConnectTimeout 每 ~20s 就出现一次（平台/代理侧抖动），若第一次就全体让路
# 1 秒，等于把"某一桌抖一下"放大成"10 桌每 20s 集体停 1 秒"——反而制造了更多晚提交。
# 真正的断链是"多桌在同一秒一起失败"（实测 12:12:25 一次 7 桌），那时才该全体让路。
LINK_MIN_FAILS = int(os.environ.get("HZ_LINK_MIN_FAILS", "3"))
# 算作"链路不可达"的异常。**不含裸 ReadTimeout**：短轮询本来就是靠读超时表示
# "这段时间没事件"，把它当断链会让正常空闲被判成故障。
_LINK_ERRORS = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout",
                          "RemoteProtocolError", "WriteError", "WriteTimeout"})
# 读超时算不算断链，看这次请求本来的超时值：长轮询（≥10s）读到超时=长时间无事件=异常。
_LINK_READ_TIMEOUT_MIN = float(os.environ.get("HZ_LINK_READ_TIMEOUT_MIN", "10.0"))


class ApiError(Exception):
    def __init__(self, status: int, body):
        self.status = status
        self.body = body
        self.code = ""
        if isinstance(body, dict):
            self.code = body.get("error") or body.get("code") or ""
        super().__init__(f"HTTP {status} {self.code} {body}")


class Client:
    # 类级兜底：单测常用 `Client.__new__` 绕过 `__init__`（避免真建 httpx/令牌桶），
    # 这里保证 `default_timeout` 一定存在。实例化时会被 `__init__` 覆盖。
    default_timeout: "httpx.Timeout" = httpx.Timeout(45.0, connect=10.0)
    # 类级兜底，同 `default_timeout`：单测用 `Client.__new__` 绕过 `__init__` 时也得有它。
    # 类级那个是**共享**的（会攒各测试的样本），只用于兜底，实例化时必被覆盖。
    clock: "ClockEstimator" = ClockEstimator()
    _link_until: float = 0.0
    _link_fails: int = 0
    _link_kinds: dict = {}
    _sse_live: int = 0
    # 分层桶 / 墙守卫的类级兜底（同 `_link_until`：`__new__` 绕过 `__init__` 时也得有）。
    # ⚠️ 可变容器（`_429_t` / `_n_by_gid`）**不**放类级默认 —— 那会跨实例共享、互相污染，
    #    改用 `getattr(self, ..., None)` 惰性建（见 `_wall_blocked` / `_tick_request`）。
    _hot_tokens: float = TOTAL_BURST
    _hot_last: float = 0.0
    _bg_tokens: float = TOTAL_BURST
    _bg_last: float = 0.0
    _n_hot_over: int = 0
    _n_wall_gated: int = 0
    _wall_until: float = 0.0

    def __init__(
        self,
        server: str,
        token: str,
        *,
        timeout: float = 45.0,
        max_429_retries: int = 2,
    ):
        self.server = server.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_429_retries = max_429_retries
        # ★ `timeout=None` 的语义是"**没有任何超时**"（httpx 连 connect/pool 一起关掉），
        #   不是"用默认值"。旧代码 `get()/post()` 的默认参数就是 `None`，于是**所有**
        #   没显式传超时的调用（含出牌/吃/碰/杠的动作 POST、/notify 流）都在裸奔。
        #   这里把它显式化成"用客户端默认超时"——一处修好所有调用点。
        self.default_timeout = httpx.Timeout(timeout, connect=10.0)
        self._client = httpx.AsyncClient(
            base_url=self.server,
            verify=False,  # 自签证书
            timeout=self.default_timeout,
            limits=httpx.Limits(max_connections=MAX_CONN,
                                max_keepalive_connections=min(MAX_CONN, MAX_KEEPALIVE)),
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        self._probes: dict[str, list[float]] = {}
        # 服务器时钟偏移估计（摄入延迟探针用；**零额外请求**——白嫖每条响应自带的 Date 头）。
        # 事件 `ts` 是整秒、本机钟慢 ~3s，没有它就没有任何"端到端延迟"可言（见 net/latency.py）。
        self.clock = ClockEstimator()
        self._tok_lock = asyncio.Lock()
        self._conc = asyncio.Semaphore(MAX_CONC)   # 并发在飞上限（服务端 >~8 即 429）
        self._hang = asyncio.Semaphore(HANG_CONC)  # 挂起的长轮询**专用**额度（不吃 _conc）
        self._sse_slots = asyncio.Semaphore(MAX_SSE)   # SSE 流槽位（治泄漏任务刷连接）
        self._sse_live = 0                             # 当前活着的 SSE 流数（探针/告警用）
        # 链路级共享退避（见 `_note_link_fail`）
        self._link_until = 0.0
        self._link_fails = 0
        self._link_kinds: dict[str, int] = {}
        self._tokens = TOTAL_BURST           # 令牌桶：全请求(GET+POST)共享，容量=BURST
        self._tok_last = 0.0
        # ---- 分层桶状态（`HZ_PRIO_SPLIT=0` 时全部退化成**单桶**，精确恢复今日行为）----
        # `_tokens` 允许为负 = **令牌负债**：超发的请求事后仍要从桶里扣回来，后续非 hot
        # 请求会把债等回去 ⇒ 总量不再越墙。这是 Phase 1.1（严格记账）的核心。
        self._hot_tokens = TOTAL_BURST
        self._hot_last = 0.0
        self._bg_tokens = TOTAL_BURST
        self._bg_last = 0.0
        self._n_hot_over = 0        # hot 有界超发次数（拿不到令牌也发了）
        self._n_act_over = 0        # action 有界超发次数（与 hot 分开，见 `_acquire`）
        self._n_wall_gated = 0      # 因撞墙守卫而**放弃**超发的次数
        self._429_t: list[float] = []   # 最近**动作** 429 的时刻（墙守卫用；GET 的不进）
        self._wall_until = 0.0          # 墙守卫冷却到期时刻
        self._n_by_gid: dict[str, int] = {}   # 逐桌请求计数（饿死与否可测）
        # ---- 每秒请求剖面（429/代打归因用；每 5s 一行）----
        self._attempt_t = []     # 最近请求尝试的 monotonic 时刻
        self._stat_at = 0.0      # 上次统计时刻
        self._n_get = 0
        self._n_post = 0
        self._n_429 = 0
        self._n_seq0 = 0
        # R6：**物理发送**计数（含 429 重试）。`_n_get`/`_n_post` 是**逻辑请求**（`request()`
        # 入口记一次），所以 `SEND / (GET+POST)` 就是重试放大倍数 —— 真服基线 10324/8784 = 1.18
        # （只算 GET 是 10324/7966 = 1.30）。目标 <1.05。
        self._n_send = 0

    def _probe(self, key: str, ms: float):
        """按段记请求耗时（M10 排查用）：桶等待 / 并发槽等待 / 实际网络往返。

        M10 每桌一条长轮询 → 需要 10 个并发槽，而槽位与速率都是共享的。到底卡在哪一层，
        靠这一个分段探针直接看出来（每 300 样本打一行分位数）。
        """
        buf = self._probes.setdefault(key, [])
        buf.append(ms)
        if len(buf) >= 300:
            self._emit_probe(key, buf, final=False)

    def _emit_probe(self, key: str, buf: list, final: bool) -> None:
        if not buf:
            return
        s = sorted(buf)

        def q(p):
            return s[min(int(len(s) * p), len(s) - 1)]

        # ★ 2026-10-07：`final=True` 是**收工 flush**，标 `[final]` 以便与周期行区分。
        #   为什么必须 flush：动作 POST 每角色一轮只有 ~110 次，**永远攒不满 300**
        #   ⇒ `POST_bucket/_conc/_net` 这三段虽然一直在采，却从未落盘过一行。
        #   上一轮排查"POST 要 1~2.2s"时，我们手上其实一个 POST 分段样本都没有。
        log.info("[http-probe]%s %s n=%d p50=%.0f p90=%.0f p99=%.0f max=%.0f",
                 " [final]" if final else "", key, len(s), q(.5), q(.9), q(.99), s[-1])
        buf.clear()

    def flush_probes(self) -> None:
        """收工时把**所有**探针缓冲无条件打出来（不足 300 的也打）。

        零样本纪律：`_probes` 里根本不存在的键**不打**（那说明这条路径一次都没走），
        但只要有样本就一行不落 —— 宁可打一堆 n=37 的行，也不要"看不见"。
        """
        for key in sorted(self._probes):
            self._emit_probe(key, self._probes[key], final=True)

    def _wall_blocked(self) -> bool:
        """墙守卫：最近 5s 内**动作 POST** 的 429 超过 `WALL_429_GUARD` ⇒ 暂停超发。

        ★ 2026-10-07 改判据：**只数 `action` 的 429，不数 GET**（原来两者一起数）。
        依据（R4 实测）：默认配置下 GET 的 429 是**常态**（32% 被拒），守卫因此全程开着
        （`wall_gated=971` vs `hot_over=135`），把刚判明有效的超发权又收走 ⇒ `GET_bucket`
        p99 回到 1.2~2.3s。而 R2b（同样的超发、守卫未被调用）p99 是 **188ms**。
        语义上也是对的：GET 吃到 429 不是"撞墙"，是**我们主动超发的结果**，且会被重试接住；
        真正说明服务端在硬掐我们的是**动作 POST 被拒** —— 那意味着碰/吃/出牌发不出去。
        四臂实测这一项**恒为 0**，所以守卫平时不介入（= R2b 的行为）；一旦服务端开始挡动作
        就立刻刹车。冷却 `WALL_COOLDOWN` 后自动恢复 —— 主桶以 `TOTAL_RPS` 回填。

        ★★ 2026-10-08 真服自由对战**推翻了上面这条推理的前提**：在真服，"动作 429 恒为 0"
        不是"守卫很少需要"，而是"**守卫是死的**"—— 一轮里 429 全部来自 GET
        （三次实测 1461/1461、5334/5334、7394/7394 都是 GET），于是 `wall_gated` **全程 0**、
        超发从不被收回，`hot_over` 单轮爬到 2996~9218。测试房之所以看不见这一层，
        是因为那里四个座位都是我们自己、动作 429 才会出现。
        ⇒ 真服要它生效得开 `WALL_GUARD_GET=1`，并同步调大 `WALL_429_GUARD`
        （真服 GET 429 约 10 次/5s，仍按 3 会把守卫变成常开 = 关掉超发）。
        """
        now = time.monotonic()
        if now < getattr(self, "_wall_until", 0.0):
            return True
        t = getattr(self, "_429_t", None)
        if t is None:
            t = self._429_t = []
        cutoff = now - 5.0
        while t and t[0] < cutoff:
            t.pop(0)
        if len(t) > WALL_429_GUARD:
            self._wall_until = now + WALL_COOLDOWN
            log.warning("[http-probe] 撞墙守卫：5s 内**动作**429=%d 次 > %d ⇒ 暂停超发 %.0fs",
                        len(t), WALL_429_GUARD, WALL_COOLDOWN)
            return True
        return False

    async def _acquire(self, urgent: bool, priority: str = "", force_strict: bool = False):
        """令牌桶取令牌。`action`/`hot` **有界超发**；`normal`/`bg` 严格排队。

        `force_strict`（R6）：即使 `prio` 是 `hot`/`action` 也**不许超发**，改成严格等令牌。
        只给**重试**用（`HZ_RETRY_STRICT`）—— 首发那一次照旧有界超发，因为"10 桌同拍唤醒，
        严格排队 = 排在最后的必丢 1s 碰窗"这条理由对**首发**仍然成立；而重试是**已经晚了的
        数据**，让它去排队反而正确：桶每 67ms 放一个令牌，N 个重试自然摊成 N×67ms。

        ⚠️ 这里是 `allow_over=False` 的严格等待，**不是** `STRICT_TOKENS` 的负债路径
        —— 负债会让桶变负几千，撞墙守卫一收权就从 67ms 变成秒级排队（R2 2622ms vs R2b 188ms）。

        四档语义（Phase 1.1 + 1.2；2026-10-07 由 R1/R2/R2b/R3 四臂实测定稿）：

        · `action` —— 碰/杠/吃/出牌的 POST。窗只有 1~3s，等不起：等 `HOT_WAIT` 拿不到就超发。
        · `hot` —— 增量 `/state`（SSE 唤醒后的那一拉）。**同样有界超发**，理由见 `get()`：
          10 桌同拍唤醒，严格排队 = 排在最后的必丢 1s 碰窗（实测 p99 1.8s vs 188ms）。
        · `normal` —— 严格排队。留给"丢了也没关系、但别抢令牌"的调用点。
        · `bg` —— `seq=0` 全量快照、cursor 补拉。`BG_RPS` 是**附加**硬上限：先过它，**再**过
          主桶。两道的意义是"bg 永远吃不掉属于增量那部分额度"，而不是把额度切走
          （分桶在一侧空闲时白白浪费额度，而需求已逼近总量）。

        超发**是否记负债**由 `STRICT_TOKENS` 决定，默认关 —— 负债会让桶变负几千，
        撞墙守卫一收权就从 67ms 变成秒级排队（R2 p99 2622ms vs R2b 188ms，只差这一个开关）。

        `HZ_PRIO_SPLIT=0` ⇒ 退回单桶，超发档仍只有 `action`/`hot`。
        """
        prio = priority or ("action" if urgent else "normal")
        if not PRIO_SPLIT_ON:
            # 单桶模式下 `HZ_HOT_OVER=0` 同样生效（开关不能只在分桶路径上有效）。
            # `force_strict` 同样必须生效：否则 R6 的"重试不许白送"在单桶臂上会静默失效。
            single_over = (True if prio != "hot" else HOT_OVER) and not force_strict
            return await self._acquire_one("single", TOTAL_RPS,
                                           0.10 if prio in ("action", "hot") else None,
                                           single_over)
        if prio == "bg":
            # ★ 两道闸：先 bg 自己的天花板，再主桶。顺序不能反 —— 反过来会先扣掉一个主桶
            #   令牌再干等 bg，等于 bg 排队时白占着主桶额度（正是要修的那类浪费）。
            await self._acquire_one("bg", BG_RPS, None, False)
            return await self._acquire_one("hot", TOTAL_RPS, None, False)
        if prio == "hang":
            # ★★ 2026-10-09 R13：**默认改回"有界超发"**（`HZ_HANG_STRICT=1` 可退回严格档）。
            #
            # 旧注释说"等令牌零成本"——**25 轮实测证明那句话是错的**：
            #   · `GET_bucket` p90 ≈ **800ms**、`poll_gap` p99max **1.7~4.8s** ⇒
            #     严格档下这桌有相当一段时间**没有 poll 在飞**（在等令牌）；
            #   · 而服务端只在"有请求挂着"时才能投递 ⇒ 这段等待**直接变成投递延迟**；
            #   · 25 轮配对分析（同轮同环境，排除时段混淆）：
            #       碰 前 2s 有 429 → 失败 **16.4%**，无 429 → **6.3%**；
            #       吃 前 2s 有 429 → 失败 **11.8%**，无 429 → **1.9%**；
            #     失败样本的 `提交` p90：碰 1188ms / 吃 1433ms（成功的只有 39 / 189ms）。
            #   ⇒ 「桶排队 → 没有 poll 在飞 → 投递变晚 → 丢窗」这条链是**我们自己的**。
            #
            # R2/R3 当年证伪的是"超发 + 429 睡 0.6s"这个组合 —— 那个 0.6s 才是主因
            # （R11b 才去掉）。**"超发 + 不睡/短退避"从来没被测过**，所以现在补上：
            #   `HOT_WAIT`（0.15s）给等待封顶，超发换来的 429 用**一个令牌间隔**退避重挂
            #   （被拒一字节不丢，见 `_poll` 的 `max_429_retries=0` 与 request() 的 hang 分支）。
            if HANG_STRICT:
                return await self._acquire_one("hot", TOTAL_RPS, None, False)
            wall = self._wall_blocked()
            got = await self._acquire_one("hot", TOTAL_RPS, HOT_WAIT, not wall)
            if got == "over":
                self._n_hot_over += 1
            return None
        if prio == "normal":
            return await self._acquire_one("hot", TOTAL_RPS, None, False)
        # action / hot：有界超发（撞墙守卫会临时禁掉超发权，转成严格等待）
        # `HZ_HOT_OVER=0` ⇒ **只让 `action` 超发**，hot 转严格排队（见 `HOT_OVER` 的注释）。
        # ⚠️ 开关关掉的超发**不记进 `_n_wall_gated`**：那个数是"墙守卫实际拦了多少"，
        #    被开关关掉是配置、不是撞墙，混进去会让体检误读成"守卫在起作用"。
        wall = self._wall_blocked()
        off_by_switch = (not wall) and prio == "hot" and not HOT_OVER
        # `force_strict`（R6 重试）在最后一道否决：重试即使够格也不许白送。
        over = (not wall) and not off_by_switch and not force_strict
        got = await self._acquire_one("hot", TOTAL_RPS, HOT_WAIT, over)
        if got == "over":
            # ★ 两个来源**分开计数**（2026-10-08 加）：合在一起时"`hot_over` 还在涨"
            #   分不清是 hot 还是 action 在超发——R1 那一轮的整轮判据只能是
            #   "`hot_over` ≤ POST 总数 ⇒ hot 超发为 0"。分开后直接可读。
            if prio == "action":
                self._n_act_over += 1
            else:
                self._n_hot_over += 1
        elif wall:
            # 在墙守卫冷却期内**没有**拿到超发权（老老实实等令牌）—— 这个数就是守卫的实际拦截量。
            self._n_wall_gated += 1

    async def _acquire_one(self, bucket: str, rps: float, max_wait: float | None,
                           allow_over: bool):
        """单桶取令牌。返回 `"ok"` | `"over"`（超发；桶已记负债）。

        负令牌 = 负债：`_tokens` 可以扣成负数，后续请求自然要把它等回来 ⇒ 速率不越墙。
        """
        if bucket == "bg":
            tok_attr, last_attr = "_bg_tokens", "_bg_last"
        elif bucket == "hot":
            tok_attr, last_attr = "_hot_tokens", "_hot_last"
        else:
            tok_attr, last_attr = "_tokens", "_tok_last"
        t0 = time.monotonic()
        while True:
            async with self._tok_lock:
                now = time.monotonic()
                v = min(TOTAL_BURST, getattr(self, tok_attr) + (now - getattr(self, last_attr)) * rps)
                setattr(self, tok_attr, v)
                setattr(self, last_attr, now)
                if v >= 1.0:
                    setattr(self, tok_attr, v - 1.0)
                    return "ok"
            if max_wait is None:
                # 严格档（normal/bg）：没有超时，一直等到有令牌为止。
                # `bg` 靠这条拿到 `BG_RPS` 硬上限——它**永远不会超发**，所以饿不死 hot。
                await asyncio.sleep(0.02)
                continue
            if (time.monotonic() - t0) >= max_wait:
                if allow_over and STRICT_TOKENS:
                    async with self._tok_lock:
                        # ★ 严格记账：超发也**扣掉一个令牌**（可以是负的 ⇒ 负债）。
                        #   旧代码这里是裸 `return`（白送），把 rps1s 推过墙 —— 那才是 429 的源头。
                        setattr(self, tok_attr, getattr(self, tok_attr) - 1.0)
                if allow_over:
                    return "over"
                max_wait = None        # 不许超发 ⇒ 转成严格等待
                continue
            await asyncio.sleep(0.02)

    def _tick_request(self, method: str, path: str):
        now = time.monotonic()
        t = getattr(self, "_attempt_t", None)
        if t is None:
            t = self._attempt_t = []
        t.append(now)
        # 只留 5s 窗口
        cutoff = now - 5.0
        while t and t[0] < cutoff:
            t.pop(0)
        if method == "POST":
            self._n_post += 1
        else:
            self._n_get += 1
            if "seq=0" in path:
                self._n_seq0 += 1
        # 逐桌计数（Phase 1.2）：分桶之后"有没有哪张桌被饿死"必须**可测**，不能靠感觉。
        g = _GAME_IN_PATH.search(path)
        if g:
            by = getattr(self, "_n_by_gid", None)
            if by is None:
                by = self._n_by_gid = {}
            by[g.group(1)] = by.get(g.group(1), 0) + 1
        if now - self._stat_at >= 5.0:
            n1 = sum(1 for x in t if x > now - 1.0)
            # ★ R6 取证（零行为改动）：**最近 1 秒内相邻请求的间隔**里有多少对 ≤20ms。
            # 这是"10 桌是不是真的同拍唤醒"的直接证据 —— 若大量堆在 0~20ms，同拍成立，
            # "首发错峰"才有意义；若本来就铺开，那错峰根本不需要（只治重试侧即可）。
            # 日志前缀只有整秒，量不出这个，只能在这里算（`_attempt_t` 本来就是单调时钟）。
            w = [x for x in t if x > now - 1.0]
            tight = sum(1 for a, b in zip(w, w[1:]) if b - a <= 0.02)
            burst = " burst=%d/%d" % (tight, max(0, len(w) - 1))
            # 饿死检测：最少的桌 vs 中位数。差得离谱就说明分桶/超发把某桌挤掉了。
            gids = sorted(getattr(self, "_n_by_gid", {}).values())
            spread = ""
            if len(gids) >= 3:
                spread = " gid_min=%d gid_med=%d" % (gids[0], gids[len(gids) // 2])
            log.info("[req] rps1s=%d rps5s=%.1f GET=%d seq0=%d POST=%d 429=%d hot_over=%d "
                     "act_over=%d wall_gated=%d send=%d%s%s",
                     n1, len(t) / 5.0, self._n_get,
                     self._n_seq0, self._n_post, self._n_429,
                     getattr(self, "_n_hot_over", 0), getattr(self, "_n_act_over", 0),
                     getattr(self, "_n_wall_gated", 0), getattr(self, "_n_send", 0), burst, spread)
            self._stat_at = now

    def _note_link_fail(self, kind: str, path: str) -> None:
        """连接层失败 → 连续够多次才启动会话级共享退避（全体让路）。

        门限见 `LINK_MIN_FAILS`：孤立单次失败只记数、不拦请求（各桌自己那 0.2~1s 退避
        已经够了）；多桌同时失败才是真断链，这时让全体一起等，别合成 4 次/秒的重试压力。
        """
        self._link_fails += 1
        self._link_kinds[kind] = self._link_kinds.get(kind, 0) + 1
        if self._link_fails < LINK_MIN_FAILS:
            return
        delay = min(LINK_BACKOFF_BASE * (2 ** (self._link_fails - LINK_MIN_FAILS)), LINK_BACKOFF_CAP)
        if LINK_GATE_ON:
            self._link_until = max(self._link_until, time.monotonic() + delay)
        if self._link_fails == LINK_MIN_FAILS or self._link_fails % 10 == 0:
            log.error("[net-health] 链路不可达（%s on %s，连续 %d 次）%s",
                      kind, path, self._link_fails,
                      f"→ 全会话退避 {delay:.1f}s" if LINK_GATE_ON else "（仅记录，未压请求）")

    def _note_link_ok(self) -> None:
        if self._link_fails:
            log.warning("[net-health] 链路恢复（此前连续 %d 次连接层失败：累计 %s）",
                        self._link_fails, dict(self._link_kinds))
        self._link_fails = 0
        self._link_kinds = {}
        self._link_until = 0.0

    async def _link_gate(self, urgent: bool) -> None:
        """共享退避闸：把"10 桌各自狂重试"变成"全体一起等"。加抖动避免同刻齐醒。

        **urgent（出牌/吃/碰/杠）一律不拦**（2026-09-14 实测教训）。
        这些请求的窗口只有 DiscardTimeoutSec=3s，而退避是按 2^(连续失败次数) 涨的：
        连续 5 次 ConnectTimeout 就退避 4 秒 —— 正好把整个出牌窗盖住。实测房
        `a_f7da20bbc114_r1_b1_t0` 第 3 局第一手：13:29:39 决策出 1t，POST 被这个闸
        压到 13:29:43 才发出 → 409 → 服务端代打，把刚摸到的**白（财神）**打了出去。
        链路真断时急发一次也无害（立刻失败、交给上层重试）；链路没断时压它才是纯亏。
        `_send` 里 urgent 路径"绝不为并发槽排队"是同一个道理。

        **默认不开**（见 `LINK_GATE_ON`）：只在显式 `HZ_LINK_GATE=1` 时压轮询。
        """
        if urgent or not LINK_GATE_ON:
            return
        now = time.monotonic()
        if now < self._link_until:
            wait = self._link_until - now + random.uniform(0.0, 0.3)
            self._probe("link_wait", wait * 1000.0)
            await asyncio.sleep(wait)

    async def close(self):
        # ★ 收工 flush：不这么做，样本数够不到 300 的分段（尤其是动作 POST 的
        #   `POST_bucket/_conc/_net`）就永远不会出现在日志里（见 `flush_probes`）。
        self.flush_probes()
        await self._client.aclose()

    async def request(self, method: str, path: str, *, body=None, timeout: float | None = None,
                      urgent: bool = False, priority: str = "", max_429_retries: int | None = None):
        """`max_429_retries`（R6）：本次调用的重试上限**覆盖**实例默认值。
        `0` = 一次都不重试（429 直接当失败），给"平峰的增量拉取"用 —— 见 `HZ_RETRY_WINDOW_ONLY`。"""
        url = self._client.base_url.join(path)
        await self._link_gate(urgent)
        prio = priority or ("action" if urgent else "normal")
        tries = self.max_429_retries if max_429_retries is None else max(0, max_429_retries)
        self._tick_request(method, path)
        for attempt in range(tries + 1):
            # ★ 每次**真实尝试**都过桶（Phase 1.1）：旧版只在循环外取一次令牌，429 重试
            #   等于白送请求 —— 实测把 `rps1s` 推到 16~23（越墙），越墙又打出更多 429。
            #   只有第一次的桶等待进探针（重试的等待没有诊断价值，还会污染分位）。
            # ★ R6：重试**不再享有超发权**（`force_strict`）—— 首发照旧有界超发，重试去排队。
            _t0 = time.monotonic()
            await self._acquire(prio == "action", prio,
                                force_strict=RETRY_STRICT and attempt > 0)
            if attempt == 0:
                self._probe(f"{method}_bucket", (time.monotonic() - _t0) * 1000.0)
            self._n_send = getattr(self, "_n_send", 0) + 1     # R6：物理发送（含重试）
            try:
                r = await self._send(method, url, body, timeout, urgent, prio)
            except httpx.HTTPError as e:
                kind = type(e).__name__
                # 判"链路不可达"：连接类错误一律算；读超时只在"这次本来等很久"时算
                # （短轮询靠读超时表示"这段时间没事件"，那是正常空闲，不是断链）。
                if kind in _LINK_ERRORS or (kind == "ReadTimeout"
                                            and (timeout is None
                                                 or timeout >= _LINK_READ_TIMEOUT_MIN)):
                    self._note_link_fail(kind, path)
                raise ApiError(0, {"error": "NETWORK", "kind": kind,
                                   "message": str(e)}) from e
            self._note_link_ok()
            if r.status_code == 429:
                self._n_429 += 1
                # ★ 只有**动作**的 429 进墙守卫（`_wall_blocked` 的解释：GET 的 429 是主动
                #   超发的常态，被重试接住；动作被拒才是服务端在真掐我们）。
                # ★★ 2026-10-08 真服自由对战推翻了这条判据的前提：真服一轮里 **POST 429 = 0**，
                #   429 **100% 是 GET**（1461/1461、5334/5334、7394/7394 三次全是 GET）
                #   ⇒ 守卫**全程 `wall_gated=0`，一次都没触发** —— 那个闸门在真服是死的。
                #   所以加 `HZ_WALL_GUARD_GET=1` 把 GET 也数进来（默认 0 = 判据不变）。
                #   ⚠️ 数进来之后 `WALL_429_GUARD` 的阈值必须同步调大：真服 GET 429 是
                #   ~10/5s 量级，还按 3 就变成"守卫常开" = 关掉超发（退回 R1 的 2.3s 排队）。
                #   判据见 `_wall_blocked` 的 docstring。
                if prio == "action" or (WALL_GUARD_GET and prio in ("hot", "normal")):
                    self._429_t.append(time.monotonic())
                retry_after = float(r.headers.get("retry-after", 1))
                if prio == "hang":
                    # ★★ 2026-10-09 R11b：**挂起的长轮询吃到 429 一觉都不睡**。
                    #   原来它落进下面的 `else` ⇒ 睡 `NORM_429_BACKOFF_CAP`（**0.6s**）才收手，
                    #   即使调用方传了 `max_429_retries=0`（"不重试"）也照样睡。那 0.6s 里
                    #   这桌**完全没有 poll 在飞**，别人打的牌收不到。现场（R11 第 1 轮）：
                    #     02:04:32 GET b2_t0/state?seq=143 → 429，backoff 0.60s
                    #     02:04:33 重挂、拿到那张弃牌 → bot 自己算出「窗剩 −740ms」→ peng 被拒
                    #   ⇒ **一次 429 就让掉一个 1s 碰窗**。同轮 25 次副露失败里 12 次是
                    #   "提交只有 9~24ms 仍被拒"，形状与这条完全一致。
                    #   不睡也不会空转：重挂要过**严格桶**（`TOTAL_RPS=16` ⇒ ~67ms 一个令牌），
                    #   且 `/state?seq=N` 被拒**一字节不丢**（下次 poll 全带回来）。
                    # ⚠️ 2026-10-09 R12b 修正：**不能是 0**。R12 实测 `rps1s=16` 而 `429=1013`
                    #   ⇒ 我们**报价 17.8/s > 墙 16/s**；此时"429 立刻再发"会让**桶里的积压
                    #   一轮比一轮长**（每来一个 429 就多压一个请求进桶），越排越晚。
                    #   取**一个令牌间隔**（1/TOTAL_RPS ≈ 62ms）作为退避：既不像旧版那样瞎 0.6s，
                    #   也不让报价超过桶的回填速度。
                    backoff = 1.0 / max(TOTAL_RPS, 1.0)
                    log.warning("429 RATE_LIMITED on %s %s (hang：不重试，退 %.0fms 再挂)",
                                method, path, backoff * 1000)
                elif prio in ("action", "hot"):
                    # 动作（碰/吃/杠/出牌）与有窗帧：窗只有 1~3s，服务端建议的 1s 退避等于判死刑。
                    # 改短退避 + 用满重试次数，把"被挡一下"变成"还能赶上"。
                    if prio == "hot" and RETRY_JITTER:
                        # R6：hot 的**常数** 0.1s 是个同步器 —— 同一瞬 429 的 N 个请求 0.1s 后
                        # 又同时回来（雷群）。改成抖动指数：基数 0.35s × 2^attempt，再乘 U(0.5,1.5)。
                        # 随机数在这里只负责**打散"同时醒来"**，主力错开仍靠桶（见 `RETRY_STRICT`）。
                        # 动作 POST 的 0.1s 不动 —— 那条"退 1s = 判死刑"的理由只对它成立。
                        backoff = min(RETRY_CAP, RETRY_BASE * (2 ** attempt)) * random.uniform(0.5, 1.5)
                    else:
                        backoff = ACT_429_BACKOFF
                    log.warning("429 RATE_LIMITED on %s %s (%s attempt %d/%d); 快退避 %.2fs%s",
                                method, path, prio, attempt + 1, tries + 1, backoff,
                                "（抖动）" if prio == "hot" and RETRY_JITTER else "")
                else:
                    # 普通/normal/bg：短退避（Phase 1.3）。桶以 ~12/s 回填 ⇒ 0.2~0.6s ≈ 2~7 个令牌，
                    # 够重试；而旧的 1.0~1.5s 对 1s 碰窗等于判死刑。
                    backoff = min(max(retry_after, NORM_429_BACKOFF), NORM_429_BACKOFF_CAP)
                    log.warning("429 RATE_LIMITED on %s %s (%s attempt %d); backoff %.2fs",
                                method, path, prio, attempt + 1, backoff)
                await asyncio.sleep(backoff)
                continue
            try:
                payload = r.json()
            except Exception:
                payload = r.text
            if r.status_code >= 400:
                raise ApiError(r.status_code, payload)
            return payload
        raise ApiError(429, {"error": "RATE_LIMITED", "message": "exhausted retries"})

    def _probe_net(self, method: str, url, timeout, t1: float, err=None) -> None:
        """网络段探针：**整体**（`GET_net`，与旧行同键、体检照旧读得到）+ **分桶**。

        分桶键形如 `GET_net[state.short]` / `GET_neterr[state.short/ReadTimeout]`。

        ★ 这里顺带补了一个旧探针的**盲区**（R7a）：非 urgent 路径原来把 `_probe` 放在
        `try/finally` **之后**，请求一抛异常就直接出去了 ⇒ **失败样本一个都进不了统计**，
        于是「`GET_net` max 4.9s」看着像"最慢的成功请求"，其实 `ConnectTimeout`/`ReadTimeout`
        那些**更慢**的失败全被丢掉了。现在成功与失败分两个键记，失败键同时给出异常类型。
        """
        dt = (time.monotonic() - t1) * 1000.0
        self._probe(f"{method}_net", dt)
        lab = _net_label(method, url, timeout)
        if err is None:
            self._probe(f"{method}_net[{lab}]", dt)
        else:
            self._probe(f"{method}_neterr[{lab}/{type(err).__name__}]", dt)

    async def _send(self, method: str, url, body, timeout, urgent: bool, priority: str = ""):
        """发请求；并发在飞 ≤MAX_CONC（服务端 >~8 即 429 的根治）。

        **动作 POST 绝不为了并发槽位久等**（2026-09-12，M10 碰窗专项）：10 桌各挂一条长轮询
        （一挂几秒）会把 MAX_CONC 槽位长期占满，动作若老实排队就等于排到碰/吃窗口外——
        实测 claim 的 POST 被拖到 587 / 1202 / 2336ms（正常只要 ~120ms）。故 urgent 只等
        ``ACT_CONC_WAIT``（默认 0.15s），拿不到就**超发一个**：短暂 MAX_CONC+1 在飞，
        远好过丢窗（429 有退避兜底，且窗口丢了不可追）。

        **非 urgent 等待也必须有上限**（2026-09-14 修）：旧版是裸 `async with self._conc`。
        只要有 MAX_CONC 个请求卡在网络上（半开连接、池等待），**其余所有请求永久排队**，
        主循环再也转不动（实测 0914 夜場冻结期那两桌触发 `心跳僵死 60s/74s`）。
        现在超时即抛 `ApiError(0)`，让上层退避重试 —— 宁可少打一次，不可全局僵死。

        ★ 2026-10-08 新增 `priority="hang"`（挂起的长轮询）：**走 `_hang` 那条独立额度，
        完全不吃 `_conc`**。理由见 `HANG_CONC` 的注释：挂起不占 CPU、不发字节，而 10 张桌
        各挂一条正好把"在飞"的 10 个槽占满，快照/补拉/动作全被排在后面。
        """
        # ★ 2026-10-05：`timeout` 传 **float** 时，语义是「**读**超时」（调用方只想说
        #   "这段时间没事件就算了"），但 httpx 收到 float 会包成 `Timeout(t)` ——
        #   **connect/read/write/pool 四个一起变 t**。于是短拉的 pool 超时被压到
        #   1.5s（`_poll_short` 默认）甚至 0.6s（`_CURSOR_BACKFILL_SECS`），
        #   而客户端默认 pool 是 45s ⇒ **池子一忙，短拉立刻 PoolTimeout**；
        #   `_poll_short` 又把它当"没有新事件"静默吞掉 ⇒ 该桌什么都收不到 ⇒ **服务端摸切**。
        #   真服 2026-10-05 16:58 房 `a_fe5b96a46092`：一分钟内 10 桌集体失联、
        #   提交 62/min → 1/min、代打 27/min，PoolTimeout 累计 100。
        #   ⚠️ **urgent（动作 POST）不采用这套** —— 出牌窗只有 3s，给它 45s 的 pool 等待
        #   毫无意义（等到也丢窗），保持原样（float 全套）。
        if timeout is None:
            to = self.default_timeout
        elif urgent or isinstance(timeout, httpx.Timeout):
            to = timeout
        else:
            to = httpx.Timeout(timeout,
                               connect=self.default_timeout.connect,
                               write=self.default_timeout.write,
                               pool=self.default_timeout.pool)
        if priority == "hang":
            # 挂起的长轮询：专用额度 + **不设等待上限**（挂起本来就是它的工作方式）。
            t0 = time.monotonic()
            await self._hang.acquire()
            self._probe(f"{method}_hangslot", (time.monotonic() - t0) * 1000.0)
            t1 = time.monotonic()
            err = None
            try:
                r = await self._client.request(
                    method, str(url), json=body if body is not None else None, timeout=to)
                self.clock.note_response(t1, time.monotonic(), r.headers.get("date"))
                return r
            except BaseException as e:                 # noqa: BLE001 记完就原样抛出
                err = e
                raise
            finally:
                self._probe_net(method, url, timeout, t1, err)
                self._hang.release()
        if not urgent:
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(self._conc.acquire(), timeout=CONC_WAIT)
            except asyncio.TimeoutError as e:
                self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
                raise ApiError(0, {"error": "CONC_BUSY",
                                   "message": f"并发槽 {MAX_CONC} 全满，等满 "
                                              f"{CONC_WAIT:.1f}s 仍无位"}) from e
            self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
            t1 = time.monotonic()
            try:
                r = await self._client.request(
                    method, str(url), json=body if body is not None else None, timeout=to
                )
            except BaseException as e:                 # noqa: BLE001 记完就原样抛出
                self._probe_net(method, url, timeout, t1, e)
                raise
            finally:
                self._conc.release()
            self._probe_net(method, url, timeout, t1)
            # 白嫖 Date 头估服务器时钟偏移（`_probe` 只看网络往返，这里补"时钟"那一维）
            self.clock.note_response(t1, time.monotonic(), r.headers.get("date"))
            return r
        acquired = False
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(self._conc.acquire(), timeout=ACT_CONC_WAIT)
            acquired = True
        except asyncio.TimeoutError:
            pass                                  # 槽位被长轮询占满 → 超发，不排队
        self._probe(f"{method}_conc", (time.monotonic() - t0) * 1000.0)
        t1 = time.monotonic()
        err = None
        try:
            r = await self._client.request(
                method, str(url), json=body if body is not None else None, timeout=to
            )
            self.clock.note_response(t1, time.monotonic(), r.headers.get("date"))
            return r
        except BaseException as e:                     # noqa: BLE001 记完就原样抛出
            err = e
            raise
        finally:
            # urgent 分支原来就在 `finally` 里记（失败样本不丢），保持语义、只加标签。
            self._probe_net(method, url, timeout, t1, err)
            if acquired:
                self._conc.release()

    async def get(self, path: str, *, timeout: float | None = None, priority: str = "hot",
                  max_429_retries: int | None = None):
        """`priority`：`hot`（增量 `/state`，**有界超发**，默认）/ `normal`（严格排队）/ `bg`。

        ★ 默认 `hot`（超发）而不是 `normal`（严格）—— 这是**实测选出来的**，不是推理：
        严格限流的两条臂（R1 15/s、R3 长轮询）`GET_bucket` p99 都是 **~1.8s**、超窗率 12%；
        超发的 R2b p99 **188ms**、超窗率 **5.1%**。原因是结构性的：10 桌被同一帧 SSE 唤醒
        ⇒ 瞬间 10 个 GET 被桶串行化 0.67s，排在最后那桌的 1s 碰窗就没了。要 p99<150ms
        得把 ρ 压到 0.3 以下（需求 <4/s），而"每事件一次 GET"的地板就是 ~10/s —— **严格
        限流在 M=10 下无解**，只能超发。
        `bg` 仍传严格档（`seq=0` 快照、cursor 补拉是 best-effort，不值得抢令牌）。
        """
        return await self.request("GET", path, timeout=timeout, priority=priority,
                                  max_429_retries=max_429_retries)

    async def post(self, path: str, body=None, *, timeout: float | None = None):
        return await self.request("POST", path, body=body, timeout=timeout, urgent=True)

    async def sse_frames(self, path: str):
        """消费 /api/games/{id}/notify 的 SSE 流，逐帧 yield（dict 或原样 payload）。

        **超时必须显式给全**：旧版 `stream(..., timeout=None)` 的语义是"没有任何超时"
        （httpx 把 connect/read/pool 一起关掉），TCP 半开时 `aiter_lines()` 永久阻塞 ——
        不抛错、不返回、不触发重连。实测 2026-09-13 通宵轮第 37 轮就是这样静默卡死到天亮。
        这里给 `read=SSE_IDLE`（**宽**值，只管最终发现半开），connect/pool 都有限 ——
        活跃性由 `_notify_loop` 的退避负责，不靠读超时。
        （反例：`ccc393e` 曾用 60s 读超时，把空闲但健康的流反复掐断、重连数 5.6×，
          已被 `4137504` 回退。读超时的值只能往宽了取。）

        **另设连接槽位上限**：`/notify` 不吃 state 的 16/s 额度（门户 §2.3），所以它既不受
        令牌桶约束、也不占 `_conc` —— 一个泄漏的循环能无限刷连接（实测 12208 条）。
        拿不到槽位就抛错，让 `_notify_loop` 退避重试。
        """
        t_slot = time.monotonic()
        try:
            await asyncio.wait_for(self._sse_slots.acquire(), timeout=SSE_SLOT_WAIT)
        except asyncio.TimeoutError as e:
            raise ApiError(0, {"error": "SSE_SLOT_BUSY",
                               "message": f"SSE 流已达上限 {MAX_SSE}（疑似有泄漏的订阅）"}) from e
        self._probe("sse_slot", (time.monotonic() - t_slot) * 1000.0)
        self._sse_live += 1
        if self._sse_live > 0 and self._sse_live == MAX_SSE:
            log.warning("SSE 流已达上限 %d（正常应≈桌数）—— 查是否有泄漏的 notify 任务",
                        MAX_SSE)
        url = self._client.base_url.join(path)
        to = httpx.Timeout(connect=10.0, read=SSE_IDLE, write=10.0, pool=10.0)
        try:
            async with self._client.stream("GET", str(url), timeout=to) as resp:
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue                       # ':' keepalive / 空行忽略
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        import json  # noqa: PLC0415
                        yield json.loads(payload)
                    except Exception:  # noqa: BLE001
                        yield payload
        finally:
            self._sse_live -= 1
            self._sse_slots.release()
