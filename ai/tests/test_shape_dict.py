"""牌形词典结构化（`hzbot/engine/shape_dict.py`）回归。

来源：仓库根 `Riichi Mahjong Shape Dictionary v1.0.md`。三组断言：

1. **词典点名的形逐个核** —— 名字/类型码/等级别抄错；
2. **左右对称**（词典 §0.6）—— 每个形的镜像必须同归类；词典自己点名的对称对（§6.1
   `12234`↔`67889`、§2 `12`↔`89`）单独钉死；
3. **拆法是合法划分** —— 词典给的 `decompositions` 必须恰好用光该形的所有数字（防转写错）。

`effective_tiles` 的实测对拍要等 P2 的枚举器（组级受入），不在此文件。
"""
from __future__ import annotations

import unittest

from hzbot.engine import shape_dict as D


def _digits(text: str) -> tuple[int, ...]:
    return tuple(int(c) for c in text)


class DocNamedShapesTest(unittest.TestCase):
    """词典 §1~§6 点名的形，逐个核对名字与类型码。"""

    CASES = (
        # §2 基础塔子
        ("23", "两面", "TAATSU_RYANMEN"), ("78", "两面", "TAATSU_RYANMEN"),
        ("12", "边张", "TAATSU_PENCHAN"), ("89", "边张", "TAATSU_PENCHAN"),
        ("13", "嵌张", "TAATSU_KANCHAN"), ("79", "嵌张", "TAATSU_KANCHAN"),
        ("11", "对子", "TOITSU"), ("99", "对子", "TOITSU"),
        # §1 完成面子
        ("123", "顺子", "MENTSU_SHUNTSU"), ("789", "顺子", "MENTSU_SHUNTSU"),
        ("111", "刻子", "MENTSU_KOUTSU"), ("555", "刻子", "MENTSU_KOUTSU"),
        # §3 三张复合形
        ("135", "两嵌形", "RYANKAN"), ("246", "两嵌形", "RYANKAN"),
        ("579", "两嵌形", "RYANKAN"),
        ("455", "对子+相邻牌", "TAATSU_TOITSU_COMPOSITE"),
        ("556", "对子+相邻牌", "TAATSU_TOITSU_COMPOSITE"),
        ("335", "对子+跳牌", "TOITSU_KANCHAN_COMPOSITE"),
        ("557", "对子+跳牌", "TOITSU_KANCHAN_COMPOSITE"),
        # §4 四张复合形
        ("1234", "四连形", "YONREN"), ("3456", "四连形", "YONREN"),
        ("6789", "四连形", "YONREN"),
        ("2334", "中膨形", "NAKANOBI"), ("4556", "中膨形", "NAKANOBI"),
        ("6778", "中膨形", "NAKANOBI"),
        ("3334", "刻子+邻牌", "KOUTSU_ADJACENT"), ("5556", "刻子+邻牌", "KOUTSU_ADJACENT"),
        ("7778", "刻子+邻牌", "KOUTSU_ADJACENT"),
        # §5 五张形
        ("12345", "五连形", "GORREN"), ("34567", "五连形", "GORREN"),
        ("56789", "五连形", "GORREN"),
        ("12356", "面子+嵌张", "MENTSU_KANCHAN"),
        ("1245", "两面+两面", "RYANMEN_RYANMEN"), ("4578", "两面+两面", "RYANMEN_RYANMEN"),
        ("34468", "两面+两嵌", "RYANMEN_RYANKAN"),
        ("13579", "两嵌+两嵌", "RYANKAN_RYANKAN"),
        # §6 特殊五张形
        ("12234", "边张+两面复合", "PENCHAN_RYANMEN"),
        ("67889", "边张+两面复合", "PENCHAN_RYANMEN"),
        ("35568", "对子+两面+浮牌", "TOITSU_RYANMEN_COMPOSITE"),
    )

    def test_names_and_type_codes(self):
        for text, name, code in self.CASES:
            with self.subTest(shape=text):
                s = D.lookup(_digits(text))
                self.assertIsNotNone(s, f"{text} 未收录")
                self.assertEqual(s.name, name)
                self.assertEqual(s.type_code, code)

    def test_grades_match_doc_section8(self):
        """§8 的价值等级表（主观标注，只做提示，但转写不能错）。"""
        for text, grade in (("4556", "S"), ("34567", "S"), ("135", "A"), ("455", "A"),
                            ("12234", "A"), ("34468", "A"), ("35568", "B"),
                            ("12", "B"), ("13", "C")):
            with self.subTest(shape=text):
                self.assertEqual(D.lookup(_digits(text)).grade, grade)

    def test_no_unknown_entries(self):
        """注册表里不该有 UNKNOWN —— 有就说明某个族没生成出来（bases 写空过）。"""
        unknown = [s.text for s in D.all_shapes() if s.type_code == "UNKNOWN"]
        self.assertEqual(unknown, [], f"未命中的牌形：{unknown}")


class MirrorSymmetryTest(unittest.TestCase):
    """词典 §0.6：左右对称视为同一类。"""

    def test_every_shape_mirror_is_same_class(self):
        for s in D.all_shapes():
            with self.subTest(shape=s.text):
                m = D.lookup(D._mirror(s.digits))
                self.assertIsNotNone(m, f"{s.text} 的镜像未收录")
                self.assertEqual(m.name, s.name)

    def test_doc_stated_mirror_pairs(self):
        """词典自己点名过的对称形（§6.1）与边界牌（§2）。"""
        self.assertEqual(D._mirror(_digits("12234")), _digits("67889"))   # §6.1 明写
        self.assertEqual(D._mirror(_digits("12")), _digits("89"))
        self.assertEqual(D.lookup(_digits("12234")).name, D.lookup(_digits("67889")).name)

    def test_mirror_is_ten_minus_digit(self):
        """数量牌 1..9 的镜像是 ``10-d``，不是 ``9-d``（差一位会把 12 映到 78）。"""
        self.assertEqual(D._mirror((1, 2)), (8, 9))
        self.assertEqual(D._mirror((1,)), (9,))


class DecompositionIsPartitionTest(unittest.TestCase):
    """词典给的每个拆法必须**恰好用光**该形的数字 —— 转写防错。"""

    def test_all_doc_decompositions_partition_their_shape(self):
        checked = 0
        for s in D.all_shapes():
            for text in s.decompositions:
                with self.subTest(shape=s.text, decomp=text):
                    parts = D.parse_decomp(text)
                    flat = tuple(sorted(d for p in parts for d in p))
                    self.assertEqual(flat, tuple(sorted(s.digits)),
                                     f"{s.text} 的拆法 {text!r} 不是合法划分")
                    checked += 1
        self.assertGreater(checked, 0, "一个拆法都没检查到——词典数据没读进来？")

    def test_representative_values_are_present(self):
        """词典手写给出、供 P2 对拍的那几个值。"""
        self.assertEqual(D.lookup(_digits("4556")).effective_tiles, (3, 4, 5, 6, 7))
        self.assertEqual(D.lookup(_digits("4556")).improvement, (3, 7))
        self.assertEqual(D.lookup(_digits("135")).effective_tiles, (2, 4))
        self.assertEqual(D.lookup(_digits("13579")).effective_tiles, (2, 4, 6, 8),
                         "§13 错误4：两嵌×2 的有效牌必须去重，不是 6 张")


class ConflictResolutionTest(unittest.TestCase):
    """词典内部冲突的落地口径（用户 2026-09-13 认可）。"""

    def test_penchan_beats_ryanmen_at_edges(self):
        """冲突5：`12`/`89` 在 §2.1 列为两面、§2.3 列为边张 → 主标签取边张。"""
        for text in ("12", "89"):
            s = D.lookup(_digits(text))
            self.assertEqual(s.type_code, "TAATSU_PENCHAN")
            self.assertIn("两面", s.also)

    def test_nakanobi_also_ryanmen_composite(self):
        """冲突4：`4556` 同归 中膨形(§4.2) 与 亚两面(§4.3)。"""
        s = D.lookup(_digits("4556"))
        self.assertEqual(s.type_code, "NAKANOBI")
        self.assertIn("亚两面", s.also)

    def test_special_duplicates_land_in_also(self):
        """冲突1/2：`34468`、`35568` 各被 §5.5/§6.3、§6.2/§6.4 给了两个码。"""
        self.assertEqual(D.lookup(_digits("34468")).type_code, "RYANMEN_RYANKAN")
        self.assertTrue(D.lookup(_digits("34468")).also)
        self.assertEqual(D.lookup(_digits("35568")).type_code, "TOITSU_RYANMEN_COMPOSITE")
        self.assertTrue(D.lookup(_digits("35568")).also)


class AutoEnumerationTest(unittest.TestCase):
    """自动枚举层：只给**成组**的牌命名，散牌不给名（用户口径 2026-09-13）。"""

    def test_scattered_sets_are_not_shapes(self):
        """散牌就是几张孤张，不该有牌形名。"""
        for text in ("1478", "1479", "1469", "159", "14789", "1369"):
            with self.subTest(shape=text):
                self.assertFalse(D._is_grouped(_digits(text)), f"{text} 不该算成组")
                self.assertIsNone(D.lookup(_digits(text)), f"{text} 不该有牌形名")

    def test_related_sets_are_named(self):
        """有邻接关系的仍要有名（含词典没命名的复合形）。"""
        for text, name in (("4556", "中膨形"), ("5556", "刻子+邻牌"),
                           ("34468", "两面+两嵌"), ("13579", "两嵌+两嵌"),
                           ("1245", "两面+两面"),
                           ("6788", "对子+两面"),      # 词典未命名，自动层补的
                           ("1333", "对子+坎张"),
                           ("2346", "两面+坎张")):
            with self.subTest(shape=text):
                s = D.lookup(_digits(text))
                self.assertIsNotNone(s, f"{text} 成组却没名字")
                self.assertEqual(s.name, name)

    def test_grouped_and_named_are_equivalent(self):
        """完备性：3~5 张里 **成组 ⟺ 已收录**（不多不少）。"""
        from collections import Counter
        from itertools import combinations_with_replacement

        for n in (3, 4, 5):
            for c in combinations_with_replacement(range(1, 10), n):
                if max(Counter(c).values()) > 4:
                    continue
                with self.subTest(shape="".join(map(str, c))):
                    self.assertEqual(D._is_grouped(c), D.lookup(c) is not None)

    def test_manual_names_are_never_overwritten_by_auto(self):
        """自动层只补空，不覆盖词典手工命名。"""
        for text, name in (("4556", "中膨形"), ("3456", "四连形"), ("12234", "边张+两面复合"),
                           ("34468", "两面+两嵌"), ("35568", "对子+两面+浮牌")):
            s = D.lookup(_digits(text))
            self.assertFalse(s.auto, f"{text} 是手工形，不该被自动层标 auto")
            self.assertEqual(s.name, name)


if __name__ == "__main__":
    unittest.main()
