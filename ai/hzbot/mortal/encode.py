"""把杭麻一局的“记录流”转成某座自视角的 mjai 事件序列（纯 python，喂给 libriichi 编码 obs）。

关键点：
- 自视角：start_kyoku 他家 tehai 全 '?'、他家 tsumo pai 全 '?'（不泄底）；dahai/副露牌是真牌。
- 财神（白）具体化：mortal 不懂百搭。先对“手中仍持有的白”做替身（见 subst），再在事件流里
  只把“存活到决策点”的白出现处改写成替身真牌；已打出/已副露的白仍是真 P（公开牌）。
  因为同种牌等价，改写只按出现顺序确定，不改写任何后来被打出的白 → 历史事件自洽。
- 无 dora：start_kyoku 用恒定哨兵 marker；杠后补发一条同 marker 的 dora 事件（对齐 mjai 惯例）。
- 本模块只产 dict 事件，不 import riichi；由 adviser 逐个 json.dumps 并 react。

record 定义（与 sim/game 录制的 trace 项一一对应；元素均为 int/tuple 基本类型）：
  ('draw',     seat, tile_id)
  ('discard',  seat, tile_id, tsumogiri: bool)
  ('peng',     seat, target, tile_id)
  ('chi',      seat, target, tile_id, consumed_ids: tuple[int,int])
  ('gang_an',  seat, tile_id)
  ('gang_bu',  seat, tile_id)          # 补杠(kakan)
  ('gang_ming',seat, target, tile_id)  # 明杠(daiminkan)
  ('hu', seat) / 其它 → 忽略
"""
from __future__ import annotations

from hzbot.engine.tiles import BAI, parse
from hzbot.mortal import const as C
from hzbot.mortal import subst



def _sim_own(initial_codes: list, seat: int, records: list) -> tuple:
    """按记录回放本座暗牌，返回 (实际当前手 ids, 存活白 token→替身 由调用方注入占位)。"""
    # token: 唯一编号；同一数值多张靠 token 区分（白按先入先出被弃，好确认“存活”白）
    hand: list = []                       # [(token, value)]
    tok = 0
    for v in parse(initial_codes):
        hand.append((tok, v))
        tok += 1
    for rec in records:
        k = rec[0]
        if k == "draw":
            if rec[1] == seat:
                hand.append((tok, rec[2]))
                tok += 1
        elif rec[1] != seat:
            continue
        elif k == "discard":
            _pop(hand, rec[2])
        elif k == "peng":
            for _ in range(2):
                _pop(hand, rec[3])
        elif k == "chi":
            for v in rec[4]:
                _pop(hand, v)
        elif k == "gang_an":
            for _ in range(4):
                _pop(hand, rec[2])
        elif k == "gang_bu":
            _pop(hand, rec[2])
        elif k == "gang_ming":
            for _ in range(3):
                _pop(hand, rec[3])
    return hand, tok


def _pop(hand, value) -> None:
    """移除一张 value：同种多张取最早到的 token（等价 FIFO，白便于判定存活）。"""
    for i, (_, v) in enumerate(hand):
        if v == value:
            hand.pop(i)
            return
    # 找不到（账目不一致）就删最后的白兜底，避免崩溃
    for i in range(len(hand) - 1, -1, -1):
        hand.pop(i)
        return


def _diff(a: list, b: list) -> list:
    """多重集差 a - b（保持 a 的顺序，去掉 b 中出现的）。"""
    r = list(a)
    for x in b:
        if x in r:
            r.remove(x)
    return r


def conversion_for(initial_codes, seat, records, concrete_ids):
    """返回 (conv: dict[token,int], actual_cur: list[int])。

    conv 只含“存活到决策点的白”token → 替身真牌。actual_cur 为实际当前暗牌（含白）。
    """
    hand, _ = _sim_own(initial_codes, seat, records)
    actual_cur = [v for _, v in hand]
    real_cur = [v for _, v in hand if v != BAI]
    added = _diff(list(concrete_ids), real_cur)
    held = [(tok, v) for tok, v in hand if v == BAI]
    conv: dict = {}
    if held:
        # 把 concrete_ids 中多出来的真牌按值升序分给存活白（token 升序）
        added_sorted = sorted(added)
        for (tok, _), val in zip(sorted(held), added_sorted):
            conv[tok] = val
    return conv, actual_cur



def build_mjai_events(*, seat, dealer, round_no, initial_self, records, concrete_ids):
    """合成 mjai 事件（含触发本座决策的最后一条记录）。

    initial_self: 本座起手 13 牌码（可能含白）。records 须已含触发 decide 的那条记录。
    concrete_ids: subst.concretize_hand 对本座当前暗牌的具体化结果。
    返回 list[dict]，依序 replay 即得 obs。
    """
    conv, actual_cur = conversion_for(initial_self, seat, records, concrete_ids)
    self_initial_ids = parse(initial_self)

    # 起手 tehai：本座存活白(token 0..12)→替身；他家 '?'
    tehai = [["?"] * 13 for _ in range(4)]
    self_tehai = [conv.get(i, v) for i, v in enumerate(self_initial_ids)]
    tehai[seat] = [C.hz_id_to_mjai(v) for v in self_tehai]

    events = [{
        "type": "start_kyoku", "bakaze": "E", "dora_marker": C.DORA_SENTINEL,
        "kyoku": (round_no % 4) + 1, "honba": 0, "kyotaku": 0, "oya": dealer,
        "scores": [25000] * 4, "tehais": tehai,
    }]

    # 重建 token 顺序供 draw 改写（与 _sim_own 完全一致的 token 分配：起手 0..12，其后自摸递增）
    tok = len(self_initial_ids)

    def _own_draw_pai(v: int, rec_tok: int) -> str:
        if v == BAI and rec_tok in conv:
            return C.hz_id_to_mjai(conv[rec_tok])
        return C.hz_id_to_mjai(v)

    for rec in records:
        k = rec[0]
        a = rec[1]
        if k == "draw":
            v = rec[2]
            if a == seat:
                pai = _own_draw_pai(v, tok)
                tok += 1
                events.append({"type": "tsumo", "actor": seat, "pai": pai})
            else:
                events.append({"type": "tsumo", "actor": a, "pai": "?"})
        elif k == "discard":
            v = rec[2]
            tsumogiri = bool(rec[3])
            events.append({"type": "dahai", "actor": a, "pai": C.hz_id_to_mjai(v),
                           "tsumogiri": tsumogiri})
        elif k == "peng":
            v = rec[3]
            events.append({"type": "pon", "actor": a, "target": rec[2], "pai": C.hz_id_to_mjai(v),
                           "consumed": [C.hz_id_to_mjai(v)] * 2})
        elif k == "chi":
            v = rec[3]
            consumed = [C.hz_id_to_mjai(x) for x in rec[4]]
            events.append({"type": "chi", "actor": a, "target": rec[2], "pai": C.hz_id_to_mjai(v),
                           "consumed": consumed})
        elif k in ("gang_an", "gang_bu", "gang_ming"):
            if k == "gang_an":
                v = rec[2]
                events.append({"type": "ankan", "actor": a,
                               "consumed": [C.hz_id_to_mjai(v)] * 4})
            elif k == "gang_bu":
                v = rec[2]
                events.append({"type": "kakan", "actor": a, "pai": C.hz_id_to_mjai(v),
                               "consumed": [C.hz_id_to_mjai(v)] * 3})
            else:
                v = rec[3]
                events.append({"type": "daiminkan", "actor": a, "target": rec[2],
                               "pai": C.hz_id_to_mjai(v),
                               "consumed": [C.hz_id_to_mjai(v)] * 3})
            events.append({"type": "dora", "dora_marker": C.DORA_SENTINEL})
        # 'hu' 等结束事件忽略（adviser 只在胡判定前被问）
    return events


# ---- 便捷：从牌码转 id（测试/调用方用）----
def ids_of(codes) -> list:
    return parse(codes)


def build_for_view(*, seat, dealer, round_no, initial_self, records, my_hand, my_melds,
                   visible):
    """统一入口：从 sim view 构造触发决策的 mjai 事件序列（内部先做财神具体化）。"""
    ids = parse(my_hand)
    concrete, _ = subst.concretize_hand(ids, list(my_melds or []), visible)
    return build_mjai_events(seat=seat, dealer=dealer, round_no=round_no,
                             initial_self=initial_self, records=records,
                             concrete_ids=concrete)
