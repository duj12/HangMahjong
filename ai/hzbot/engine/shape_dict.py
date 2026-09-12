"""立直麻将牌形词典 v1.0 —— 结构化形式（纯数据 + 展开，不做任何决策）。

来源：仓库根目录 `Riichi Mahjong Shape Dictionary v1.0.md`（用户提供）。

**本模块只负责两件事**：
1. 把词典里的牌形族（3~5 张）展开成「具体数字串 → 牌形」的查表；
2. 提供 `lookup()` 给测试、日志、排查脚本用。

**不参与弃牌决策**——词典 §8 的 S/A/B/C/D 是主观标注（§12 也明说"不需要真的使用这个数学公式"），
只做命名与提示。决策由 `engine/shape.py` 的枚举器按实测指标给出。

用户口径（2026-09-13）：牌形识别只是第一步，**"多重解释能力"才是要学的**（词典 §17）。
所以一个牌形允许有多个归类，用 `primary` + `also` 表达，不是数据错误。

## 词典内部冲突的落地口径（用户已认可）

| # | 冲突 | 处理 |
|---|---|---|
| 1 | `34468` 既是 `RYANMEN_RYANKAN`(§5.5) 又是 `RYANMEN_RYANKAN_SPECIAL`(§6.3) | primary 取 §5.5，另一个进 `also` |
| 2 | `35568` 既是 `TOITSU_RYANMEN_COMPOSITE`(§6.2) 又是 `TOITSU_RYANKAN_SPECIAL`(§6.4) | primary 取 §6.2，另一个进 `also` |
| 3 | `23456789` 既是 `RENZOKU_8`(§7.3) 又是 `RYANMEN_X2`(§7.4) | 属 8 张，本轮（3~5 张）不在范围内，留待 P4 |
| 4 | `4556` 同归 中膨形(§4.2) 与 亚两面(§4.3) | primary 取 NAKANOBI，`亚两面` 进 `also` |
| 5 | `12`/`89` 在 §2.1 列为两面、§2.3 列为边张 | primary 取 `TAATSU_PENCHAN`（§2.3 自己写了"完成牌只有一端"），`TAATSU_RYANMEN` 进 `also` |
| 6 | §8 等级表的 `19` 不是合法两张形 | 忽略（数量牌不存在跨花色的 1-9 搭） |
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class Shape:
    digits: tuple[int, ...]          # 具体数字串（已排序），如 (4, 5, 5, 6)
    name: str                        # 中文名，如 "中膨形"
    type_code: str                   # 机器码，如 "NAKANOBI"
    grade: str                       # S/A/B/C/D（§8，主观标注，不直接进决策）
    also: tuple[str, ...] = ()       # 副归类（§0.2 一个牌形可有多个结构解释）
    structures: tuple[str, ...] = ()  # 词典 §14 的 structures
    decompositions: tuple[str, ...] = ()   # 词典给的拆法（只有代表形有）
    effective_tiles: tuple[int, ...] = ()  # 词典给的受入（只有代表形有，用于对拍）
    improvement: tuple[int, ...] = ()
    potential: tuple[str, ...] = ()
    decision: str = ""
    auto: bool = False               # True = 自动枚举层（结构名，非词典手工命名）

    @property
    def size(self) -> int:
        return len(self.digits)

    @property
    def text(self) -> str:
        return "".join(str(d) for d in self.digits)


# ---------------------------------------------------------------- 展开工具


def _mirror(digits: tuple[int, ...]) -> tuple[int, ...]:
    """左右对称（词典 §0.6「左右对称的牌形视为同一类」）。

    数量牌 1..9 的镜像是 **``10 - d``**（1↔9、2↔8…），不是 ``9 - d``（那会差一位、
    把 `12` 映到 `78`）。词典 §6.1 自己点名的对称形 `67889` 就是 `12234` 的镜像：
    `10-{1,2,2,3,4} = {9,8,8,7,6}` → `67889` ✓。
    """
    return tuple(sorted(10 - d for d in digits))


def _instances(offsets: tuple[int, ...], bases: tuple[int, ...]) -> list[tuple[int, ...]]:
    """按 (偏移, 起始) 生成具体数字串，并附上镜像实例（去重）。"""
    out: list[tuple[int, ...]] = []
    for b in bases:
        d = tuple(sorted(b + o for o in offsets))
        if d[0] < 1 or d[-1] > 9:            # 出界（§0.7 边界牌不能简单平移）
            continue
        for t in (d, _mirror(d)):
            if t not in out:
                out.append(t)
    return out


# ---------------------------------------------------------------- 词典数据
# 每条 = 一个牌形族：offsets 是相对偏移，bases 是允许的起始位（1~9）。
# 只收 **2~5 张**（用户定的首轮范围）；6~8 张留 P4。
#
# 字段顺序：(offsets, bases, name, type_code, grade, also)

_TEMPLATES: tuple[tuple, ...] = (
    # ---- §2 基础塔子 ----
    # 两面只收 23~78（§2.3 明说 12/89「完成牌只有一端」→ 归边张，见下一行）
    ((0, 1), tuple(range(2, 8)), "两面", "TAATSU_RYANMEN", "B", ()),
    ((0, 1), (1, 8), "边张", "TAATSU_PENCHAN", "B", ("两面",)),
    ((0, 2), tuple(range(1, 8)), "嵌张", "TAATSU_KANCHAN", "C", ()),
    ((0, 0), tuple(range(1, 10)), "对子", "TOITSU", "B", ()),
    # ---- §1 完成面子 ----
    ((0, 1, 2), tuple(range(1, 8)), "顺子", "MENTSU_SHUNTSU", "S", ()),
    ((0, 0, 0), tuple(range(1, 10)), "刻子", "MENTSU_KOUTSU", "S", ()),
    # ---- §3 三张复合形 ----
    ((0, 2, 4), (1, 2, 3, 4, 5), "两嵌形", "RYANKAN", "A", ()),
    ((0, 0, 1), tuple(range(1, 9)), "对子+相邻牌", "TAATSU_TOITSU_COMPOSITE", "A", ()),
    ((0, 1, 1), tuple(range(1, 9)), "对子+相邻牌", "TAATSU_TOITSU_COMPOSITE", "A", ()),
    ((0, 0, 2), tuple(range(1, 8)), "对子+跳牌", "TOITSU_KANCHAN_COMPOSITE", "B", ()),
    ((0, 2, 2), tuple(range(1, 8)), "对子+跳牌", "TOITSU_KANCHAN_COMPOSITE", "B", ()),
    # ---- §4 四张复合形 ----
    ((0, 1, 2, 3), tuple(range(1, 7)), "四连形", "YONREN", "S", ()),
    ((0, 1, 1, 2), tuple(range(2, 7)), "中膨形", "NAKANOBI", "S", ("亚两面",)),
    ((0, 0, 0, 1), (3, 4, 5, 6, 7), "刻子+邻牌", "KOUTSU_ADJACENT", "A", ()),
    # ---- §5 五张形 ----
    ((0, 1, 2, 3, 4), tuple(range(1, 6)), "五连形", "GORREN", "S", ("面子+两面",)),
    ((0, 1, 2, 4, 5), (1, 2, 3), "面子+嵌张", "MENTSU_KANCHAN", "B", ()),
    ((0, 1, 3, 4), (1, 2, 3, 4), "两面+两面", "RYANMEN_RYANMEN", "A", ()),
    # ---- §6 特殊五张形（单实例，bases 只给那一个）----
    ((0, 1, 1, 3, 5), (3,), "两面+两嵌", "RYANMEN_RYANKAN", "A",
     ("两面+两嵌(Special)",)),                 # §5.5 与 §6.3 是同一个 34468
    ((0, 2, 4, 6, 8), (1,), "两嵌+两嵌", "RYANKAN_RYANKAN", "A", ()),
    ((0, 1, 1, 2, 3), (1,), "边张+两面复合", "PENCHAN_RYANMEN", "A", ()),
    ((0, 2, 2, 3, 5), (3,), "对子+两面+浮牌", "TOITSU_RYANMEN_COMPOSITE", "B",
     ("对子+两嵌+Special",)),                  # §6.2 与 §6.4 是同一个 35568
)


# 词典明确给出「具体形 + 拆法 + 受入」的代表形（只有这些有手写值，其余靠枚举器算）
_REPRESENTATIVES: tuple[dict, ...] = (
    dict(digits=(4, 5, 5, 6), structures=(
            "45: 两面", "56: 两面", "455: 两面+对子复合", "556: 对子+两面复合"),
         decompositions=("45 + 56", "455 + 6", "4 + 556"),
         effective_tiles=(3, 4, 5, 6, 7), improvement=(3, 7),
         potential=("两个面子", "面子+雀头", "雀头+面子"),
         decision="通常保留，不应轻易拆除"),
    dict(digits=(3, 4, 5, 6), decompositions=("345 + 6", "34 + 56", "3 + 456"),
         decision="不应轻易拆成一个面子 + 一张浮牌"),
    dict(digits=(1, 3, 5), structures=("13: 嵌张", "35: 嵌张"), effective_tiles=(2, 4),
         decision="比单独一个嵌张更强"),
    dict(digits=(4, 5, 5), structures=("45: 两面", "55: 对子"),
         decision="同时拥有两面候选 + 雀头候选 + 刻子候选"),
    dict(digits=(1, 3, 5, 7, 9), effective_tiles=(2, 4, 6, 8),
         decision="有效牌必须去重（§13 错误4），不是 6 张"),
    dict(digits=(1, 2, 2, 3, 4), structures=("12 + 234", "122 + 34"),
         decision="不应只把 12 当成固定塔子"),
    dict(digits=(3, 5, 5, 6, 8), structures=("35 + 568", "55 + 68"),
         decision="不能简单切掉重复牌"),
    dict(digits=(3, 4, 5, 6, 7), decompositions=("345 + 67", "34 + 567", "3456 + 7", "3 + 4567")),
    dict(digits=(2, 3, 3, 4), decompositions=("233 + 4", "2 + 334", "23 + 34")),
    dict(digits=(5, 5, 5, 6), decompositions=("555 + 6", "56 + 55"),
         decision="不能机械地把 555 当作已经完成的刻子"),
    dict(digits=(1, 2, 4, 5), structures=("12", "45"), decision="两个独立塔子"),
    dict(digits=(3, 4, 4, 6, 8), structures=("34 + 468",), decision="34 两面 + 468 两嵌"),
    dict(digits=(1, 2, 3, 5, 6), structures=("123 + 56", "12 + 356")),
)

# ---------------------------------------------------------------- 注册表


def _build() -> dict[tuple[int, ...], Shape]:
    table: dict[tuple[int, ...], Shape] = {}
    for offsets, bases, name, code, grade, also in _TEMPLATES:
        if not bases:
            continue
        for d in _instances(offsets, bases):
            prev = table.get(d)
            if prev is not None and prev.type_code != code:
                # 同一数字串被两族命中 —— 词典 §0.2 允许，但主标签只能有一个。
                # 保留先注册的（_TEMPLATES 里更基础的在前），把后者记进 also。
                merged = tuple(dict.fromkeys(prev.also + (name,)))
                table[d] = Shape(d, prev.name, prev.type_code, prev.grade, merged,
                                 prev.structures, prev.decompositions,
                                 prev.effective_tiles, prev.improvement,
                                 prev.potential, prev.decision)
                continue
            table[d] = Shape(d, name, code, grade, also)
    for rep in _REPRESENTATIVES:
        d = tuple(sorted(rep["digits"]))
        base = table.get(d) or Shape(d, "未命名", "UNKNOWN", "C")
        table[d] = Shape(d, base.name, base.type_code, base.grade, base.also,
                         rep.get("structures", base.structures),
                         rep.get("decompositions", base.decompositions),
                         rep.get("effective_tiles", base.effective_tiles),
                         rep.get("improvement", base.improvement),
                         rep.get("potential", base.potential),
                         rep.get("decision", base.decision))
    return table


SHAPES: dict[tuple[int, ...], Shape] = _build()


def lookup(digits) -> Shape | None:
    """按键查找牌形。``digits`` 是已排序的数字序列（1~9，同花色）。"""
    return SHAPES.get(tuple(sorted(digits)))


def all_shapes() -> list[Shape]:
    """全部已收录牌形，按 (张数, 数字串) 排序。"""
    return sorted(SHAPES.values(), key=lambda s: (s.size, s.digits))


def parse_decomp(text: str) -> tuple[tuple[int, ...], ...]:
    """把词典的 ``"45 + 56"`` 解析成 ``((4,5),(5,6))``（测试断言用）。"""
    out = []
    for part in text.split("+"):
        p = part.strip()
        if p:
            out.append(tuple(int(ch) for ch in p))
    return tuple(out)


# ---------------------------------------------------------------- 自动枚举层
#
# 词典 v1.0 是**手工归纳**的，只命名了最重要的形。实测覆盖缺口：
#   **3 张：0 个**（词典 51 个形已覆盖全部 165 种组合里的复合形）；
#   4 张：254 个复合形里只命名了 26 → 缺 228；
#   5 张：1201 个里只命名了 18 → 缺 1183。
# 手工命名 700+ 个不现实，故按**规范拆法**自动推导结构名（`6788` → 「两面+对子」），
# grade 一律 B、`auto=True`，且**永不覆盖手写条目**。
#
# 这样 `lookup()` 对任何同花色 3~5 张都返回非 None，机器的「多重解释」不再依赖人工收录。

_STRUCT_ORDER = ("face", "pair", "ryanmen", "kanchan", "penchan", "float")
_STRUCT_CN = {"face": "面子", "pair": "对子", "ryanmen": "两面",
              "kanchan": "坎张", "penchan": "边张", "float": "浮牌"}
_STRUCT_CODE = {"face": "MENTSU", "pair": "TOITSU", "ryanmen": "RYANMEN",
                "kanchan": "KANCHAN", "penchan": "PENCHAN", "float": "FLOAT"}


def _struct_name(digits: tuple[int, ...]) -> tuple[str, str]:
    """从规范拆法推导结构名与机器码（只用于词典未命名的形）。

    **必须在规范形（镜像取小）上推导**：`blocks.decompose` 用的 RANK 读法**不带镜像不变性**
    （边界的取舍不同），直接对原形推会让 `58889` 与它的镜像 `12225` 拿到不同的名字，
    违反词典 §0.6「左右对称视为同一类」。先归一到 ``min(d, mirror(d))`` 即可保证同族同名。
    """
    from hzbot.engine import blocks          # 局部导入，避免模块级循环

    canon = min(digits, _mirror(digits))
    dec = blocks.decompose([d - 1 for d in canon])    # 同花色 → 平移到万区间
    kinds = sorted({b.kind for b in dec},
                   key=lambda k: _STRUCT_ORDER.index(k))
    name = "+".join(_STRUCT_CN[k] for k in kinds)
    code = "AUTO_" + "_".join(_STRUCT_CODE[k] for k in kinds)
    return name, code


def _is_grouped(digits: tuple[int, ...]) -> bool:
    """这组牌是否**真的成组**（用户口径 2026-09-13）：

    > 4 张如果没啥相关的，根本不用放到一个组合里面吧……你是不是枚举了很多散乱的四张牌？

    判据：**每张牌都必须有另一张牌在 ±2 之内**。散牌（如 `1478` 里的 1 和 4，
    最近的同组牌都在 3 以外）不成组，不给牌形名——它们就是几张孤张。
    保留的例：`4556`（中膨形）、`5556`（刻子+邻牌，6 挨着 5）、`34468`（8 距 6 为 2）、
    `13579`（逐个相差 2）、`1245`（12 与 45 两段，各自连通）。
    """
    s = sorted(digits)
    for i, d in enumerate(s):
        if any(abs(d - o) <= 2 for j, o in enumerate(s) if j != i):
            continue
        return False
    return True


def _generate_all(max_size: int = 5) -> dict[tuple[int, ...], Shape]:
    """枚举同花色 3~``max_size`` 张里**成组**的组合，给未命名的补结构名。"""
    from itertools import combinations_with_replacement
    from collections import Counter

    out: dict[tuple[int, ...], Shape] = {}
    for n in range(3, max_size + 1):
        for c in combinations_with_replacement(range(1, 10), n):
            if max(Counter(c).values()) > 4 or c in SHAPES:
                continue
            if not _is_grouped(c):          # 散牌不成组 → 就是几张孤张，不给牌形名
                continue
            name, code = _struct_name(c)
            if name == "浮牌":
                continue
            out[c] = Shape(c, name, code, "B", auto=True)
    return out


def _merge(main: dict, extra: dict) -> None:
    for k, v in extra.items():
        main.setdefault(k, v)


_merge(SHAPES, _generate_all())
