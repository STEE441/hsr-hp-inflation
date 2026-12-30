#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
崩坏星穹铁道 · 终局玩法血量膨胀数据抓取器
数据源: hsr.nanoka.cc (SvelteKit 静态 JSON)

抓取四种终局玩法各【正式服】版本的最高难度血量：
  - 混沌回忆   (moc,  /maze)
  - 虚构叙事   (pf,   /story)
  - 末日幻影   (as,   /boss)
  - 异相仲裁   (peak, /peak)

血量公式（与站点源码一致）：
  怪物本体HP = HPBase × HPModifyRatio × 精英组HPRatio × 等级HPRatio × Σ(阶段倍率)
  - 普通战斗用 EliteGroup.json 的 HPRatio
  - 无限刷怪战斗用 InfiniteEliteGroup.json 的 HPRatio
  - Boss 多阶段乘以 PhaseList 各 phase_max_hp_ratio 之和

贪饕侵蚀（invasion）：
  怪物本体被打死后会额外出现一条「贪饕血条」，按等级取不同的初始上限，
  且玩家对它造成伤害时，当前血量按上限的 2 倍速度下降
  （1 点伤害 = 当前血量 -2、最大生命上限 -1）。
  因此站点原来那种 `hp × (1 + maze_buff_param[1])` 的写法是错的，见下方
  INVASION_* 常量与 invasion_extra_damage() 的完整说明。
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
import requests

# 数据时间统一用北京时间（UTC+8）：GitHub Actions 的 runner 是 UTC，
# 直接用系统本地时间会让「更新于」在北京时间早上 8 点前显示成前一天
# （2026-12-28 早上 7:44 抓到数据、页面却显示 12-27，用户以为当天没更新）。
CST = timezone(timedelta(hours=8))


def now_cn():
    return datetime.now(CST)


def stamp_iso():
    return now_cn().strftime("%Y-%m-%dT%H:%M:%S%z")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
SITE = "https://hsr.nanoka.cc"
STATIC = "https://static.nanoka.cc/hsr"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})

# 每个玩法抓取用到的参考数据（懒加载缓存）
_cache = {}


# ---------------------------------------------------------------------------
# 贪饕侵蚀（invasion）模型
# ---------------------------------------------------------------------------
# 机制（依据游戏内实测，2026-10 校准）：
#   1. 怪物本体被打死后并不会消失，而是进入「贪饕血条」状态，获得一条额外的血条。
#   2. 贪饕血条的初始最大生命：
#        - 单阶段一条命的怪：本体总血量 × k
#        - 多阶段多条命的怪：最后一阶段血量 × k
#   3. 玩家对贪饕血条造成伤害时，会同时扣除「当前血量」与「最大生命上限」，
#      且当前血量的下降速度是上限的 2 倍：
#        1 点伤害 = 扣 2 点当前血量 + 扣 1 点最大生命上限。
#      例：贪饕条 100/100，打 5 点伤害 → 上限 95、当前 90。
#      因此打空当前血量需要 M/2 点伤害，打完后上限恰好剩 M/2。
#   4. 只有当「贪饕血条归零」且「此刻的最大生命上限已低于初始上限的 θ」时，
#      怪物才会被彻底消灭；否则贪饕条会直接回满到当前的最大生命上限，循环下去。
#
# 由 2/3/4 可以推出「打空一条 M 的贪饕条」需要 M/2 点伤害，
# 且打完后最大生命也恰好降到 M/2。于是轮次完全由 θ 决定：
#   θ = 0.60 → 0.5 < 0.6，一轮打死           → 消耗 0.500 × M0
#   θ = 0.40 → 0.5 未达标，二轮 0.25 < 0.4    → 消耗 0.750 × M0
#   θ = 0.23 → 0.5、0.25 连续未达标，三轮 0.125 → 消耗 0.875 × M0
#
# 站点要展示的是「通关所需的总伤害」，因此：
#   最终血量 = 本体血量（各阶段之和） + 贪饕条等效伤害（消耗比例 × M0）
# ---------------------------------------------------------------------------

# 贪饕等级（invasion.level，直接取上游数字，不做任何偏移）→ 贪饕血条初始上限系数
# 注：终局玩法实际只会出现 2/3/4 级（1 级为理论预留，保留以便将来上游启用）。
INVASION_K_SINGLE = {1: 0.20, 2: 0.40, 3: 0.80, 4: 1.20}   # 单阶段：本体血量 × k
INVASION_K_MULTI = {1: 0.40, 2: 0.72, 3: 1.44, 4: 1.80}    # 多阶段：最后一阶段血量 × k

# 贪饕等级 → 彻底消灭所需的「最大生命 / 初始上限」阈值
INVASION_THRESHOLD = {1: 0.60, 2: 0.60, 3: 0.40, 4: 0.23}

# 「哪些怪带贪饕」的唯一判据：上游 event.invasion.monster_list 里标记的怪物 ID。
# 不在名单里的怪，即使同场、即使长得像，也一律视为无贪饕（不做任何推断兜底）。
# 因此末日幻影那种「名单列配套精英、stage 只出场 BOSS」的结构会自然落到「无贪饕」，
# 这是符合预期的结果，不是 bug。


def invasion_spent(level):
    """打空一条贪饕血条需要消耗的等效伤害（以初始上限 M0 为单位）。

    返回 (消耗比例, 轮数)。例如 3 级 → (0.75, 2)，表示要打穿两条。
    """
    th = INVASION_THRESHOLD.get(level)
    if th is None:
        return 0.0, 0
    m = 1.0       # 当前最大生命 / M0
    spent = 0.0   # 已消耗伤害 / M0
    rounds = 0
    while True:
        d = m / 2.0      # 打空当前血量所需伤害：每点伤害扣 2 点进度
        spent += d
        m -= d           # 最大生命同步流失，打完后恰好减半
        rounds += 1
        if m < th:       # 归零时上限已低于阈值 → 彻底消灭
            break
        # 未达标：贪饕条回满到当前上限，继续下一轮
        if rounds >= 10:   # 防御性上限，正常永不到达
            break
    return spent, rounds


# ---------------------------------------------------------------------------
# BOSS 阶段比例修正（上游 monstervalue 的 PhaseList 与游戏内实测不符时用）
# ---------------------------------------------------------------------------
# key = monstervalue 键（怪物 ID 前 7 位）
#   ratios       : 各阶段血条比例 —— **仅在上游 PhaseList 缺失时兜底**
#   phase1_scale : 实测第一阶段 / 上游算出第一阶段 的修正系数（上游基础值偏低时用）
#   force        : True 时无视上游 PhaseList，强制用这里的比例（上游本身配错时才加）
#
# 2026-12-27 起 resolve_phases 改为「上游优先」：数据包补上 PhaseList 就用上游值
# （例：4.8.51 里亚婆离 5034010 后来补了 2 阶段 [1, 2]），不再用本地推算盖掉。
PHASE_OVERRIDE = {
    # 亚婆离：早先上游 MaxMonsterPhase / PhaseList 均为空（会被当单阶段），
    # 当时按实测 1:2 兜底；2026-12-27 上游已补成 PhaseList [1, 2]，resolve_phases
    # 会自动改用上游值。这条保留只为兼容上游又缺字段的情况，勿删。
    "5034010": {
        "ratios": [1.0, 2.0],
        "phase1_scale": 1.0,
        "note": "亚婆离 2 阶段 1:2（上游已补 PhaseList，本项仅作缺失兜底）",
    },
    # 归寂：上游 PhaseList = [1.0, 1.0, 1.9]（和 3.9），与实测不符。
    # 实测三阶段 16,768,365 / 20,122,038 / 27,667,802，比例精确为 1 : 1.2 : 1.65。
    # phase1_scale 保持 1.0：上游 child 801503006 的 HPModifyRatio=0.375 已经能精确
    # 还原实测第一阶段（14880 × 0.375 × 6.2 × 484.690862 = 16,768,365），
    # 再加任何缩放都会重复放大（曾误乘 8/7，导致三阶段总值虚高 12.5%）。
    "8015030": {
        "ratios": [1.0, 1.2, 1.65],
        "phase1_scale": 1.0,
        "force": True,   # 上游 PhaseList [1, 1, 1.9] 与实测不符，必须强制覆盖
        "note": "归寂 3 阶段，实测比例 1:1.2:1.65（上游配错，force 覆盖）",
    },
    # 二相乐园（「将杀王棋」，怪 503501202；页面名「贪欢的神颅」）：
    # 上游 MaxMonsterPhase / PhaseList 均为 null，会被静默当成单阶段，
    # 只算出第一条血。游戏内实测三条血，比例 1 : 1 : 2.35。
    # 第 2 条血另带一个「隐藏」的贪饕 4 级效果：上游 event.invasion 是 null，
    # 名单里也没有这只怪，所以必须在这里显式声明，否则整段额外伤害静默消失。
    # k 是这只怪自己的贪饕系数（= 第 2 条血的多少倍）：
    #   2026-11-14 实测 1.8（多阶段默认），11-15 修正为 1.6，
    #   11-17 官方改机制 → 1.0（贪饕条上限就等于第 2 条血本身）。
    # share 是「打空这条贪饕条需要消耗的等效伤害 / M₀」：
    #   默认按 invasion_spent()（把压到斩杀线以下的上限当白拿，Lv.4 = 0.875）；
    #   2026-11-19 实测：上限压到 θ=23% 后不再产生灰血，剩余当前血必须 1:1 实打，
    #   普通队（1:2 削血）实耗 = 0.98。这只 BOSS 单独按实测值覆盖。
    "5035012": {
        "ratios": [1.0, 1.0, 2.35],
        "phase1_scale": 1.0,
        "force": True,   # 2026-12-29：上游 4.8.52 把三阶段写成 2.222222，实测仍是 235%，强制锁回
        "hidden_inv": {"level": 4, "phase": 2, "k": 1.0, "share": 0.98},
        "note": "二相乐园 3 阶段，实测 1:1:2.35（上游 4.8.52 改成 2.222222，force 锁回）；第 2 条血隐藏贪饕 IV，条 = 该阶段 ×1.0，实耗 0.98",
    },
    # ---- 5.0（测试服 4.8.51 数据包）：上游 PhaseList 全为 null，会把多阶段怪按单阶段算 ----
    # 以下 5 只都只有 1 条血被算进来（body = ×1）；按实测补上阶段比例后总量按 Σ比例 放大。
    # 年兽 / 欧泊 / 迷亡录音师 1:1 → 总量 ×2；夜光虫 1:3 → 总量 ×4（第 1 条血不变，第 2 条 = 3 倍）。
    "6024010": {
        "ratios": [1.0, 1.0],
        "phase1_scale": 1.0,
        "note": "「年兽」2 阶段，1:1（2026-12-27 用户指出；上游无 PhaseList）",
    },
    "8034020": {
        "ratios": [1.0, 1.0],
        "phase1_scale": 1.0,
        "note": "「石心十人」盘剥欧泊 2 阶段，1:1（暂定，2026-12-27 用户指出；上游无 PhaseList）",
    },
    "3024024": {
        "ratios": [1.0, 3.0],
        "phase1_scale": 1.0,
        "note": "火烌犹在的夜光虫 2 阶段，1:3（2026-12-27 用户指出；上游无 PhaseList）",
    },
    "6013010": {
        "ratios": [1.0, 1.0],
        "phase1_scale": 1.0,
        "note": "迷亡录音师 2 阶段，1:1（2026-12-27 用户指出；上游无 PhaseList）",
    },
    "6014010": {
        "ratios": [1.0, 1.0],
        "phase1_scale": 1.0,
        "note": "终局•迷亡录音师 2 阶段，1:1（与「迷亡录音师」同族，异相 13 骑士 1 出场）",
    },
}


def resolve_phases(mv_key, mv):
    """返回 (各阶段比例列表, 第一阶段修正系数)。

    **上游优先**：上游 PhaseList 有值就用它（数据包更新后上游会自行补全，
    例如亚婆离 5034010 在 4.8.51 里补上了 [1, 2]）。
    只有下面两种情况才退回 PHASE_OVERRIDE：
      1. 上游 PhaseList 缺失（null / 空）—— 年兽、欧泊、夜光虫、录音师；
      2. 上游配错且 override 标了 force —— 归寂（上游 [1,1,1.9] vs 实测 1:1.2:1.65）。
    """
    ov = PHASE_OVERRIDE.get(str(mv_key))
    phase = (mv or {}).get("PhaseList") or []
    ratios = [float(p.get("phase_max_hp_ratio", 1) or 1) for p in phase]
    if ratios and not (ov and ov.get("force")):
        return ratios, 1.0
    if ov:
        return [float(x) for x in ov["ratios"]], float(ov.get("phase1_scale", 1.0))
    return [1.0], 1.0



def fetch_json(url, retries=3, timeout=60):
    """抓取 JSON，带重试"""
    for attempt in range(retries):
        try:
            r = SESSION.get(url, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if attempt == retries - 1:
                raise
            time.sleep(1 + attempt)
    return None


def fetch_text(url, retries=3, timeout=60):
    for attempt in range(retries):
        try:
            r = SESSION.get(url, timeout=timeout)
            r.raise_for_status()
            return r.text
        except Exception as e:
            if attempt == retries - 1:
                raise
            time.sleep(1 + attempt)
    return None


def detect_data_version():
    """解析当前数据包版本号（如 4.5.54）

    首页 data-url 指向的就是官方最新数据包（含正式服已开放的赛季）。
    正式服 / 未上线的区分交给 detect_live_versions() 依据 live_begin 判定，
    这里不再对包号做向下收敛（那样会丢掉最新一期正式服数据）。

    环境变量 HSR_PACKAGE 可强制指定包号：只用来「补记漏抓的历史快照」
    （CI 某天没跑时，拿旧包补一条基线），此时 main() 不会写任何数据文件。
    """
    forced = os.environ.get("HSR_PACKAGE", "").strip()
    if forced:
        print(f"（HSR_PACKAGE={forced}：按指定数据包解析，仅补记快照）")
        return forced
    # 2026-12-29：GitHub Actions 在境外，hsr.nanoka.cc/maze/ 的 SSR 页面返回内容
    # 不再带 /hsr/<版本>/（CI 连续两次 "无法从首页解析数据版本号" 失败）。
    # 改为先读 static.nanoka.cc 的 manifest.json（CDN 上的 JSON，稳定且全球可达），
    # 读不到再回退解析 /maze/ 页面。
    try:
        manifest = fetch_json("https://static.nanoka.cc/manifest.json")
        hsr = (manifest or {}).get("hsr") or {}
        latest = str(hsr.get("latest") or "").strip()
        if re.fullmatch(r"\d+\.\d+\.\d+", latest):
            return latest
    except Exception as e:
        print(f"  manifest.json 解析失败（{e}），回退解析 /maze/ 页面")
    html = fetch_text(f"{SITE}/maze/")
    m = re.search(r"/hsr/([\d.]+)/", html)
    if not m:
        raise RuntimeError("无法解析数据版本号（manifest.json 与 /maze/ 页面均无版本号）")
    return m.group(1)


def load_reference(ver, name):
    """加载并缓存参考数据文件

    注意：缓存键必须带版本号前缀。早期实现只用文件名作键，
    一旦跨版本调用就会命中上一版本的数据，造成血量为旧版本的值。
    """
    key = f"{ver}/{name}"
    if key not in _cache:
        url = f"{STATIC}/{ver}/{name}"
        _cache[key] = fetch_json(url)
    return _cache[key]


def build_lookup_tables(ver):
    """构建血量计算所需的查找表"""
    monstervalue = load_reference(ver, "monstervalue.json")
    monster = load_reference(ver, "monster.json")
    hard_level = load_reference(ver, "HardLevelGroup.json")
    elite_group = load_reference(ver, "EliteGroup.json")
    infinite_elite = load_reference(ver, "InfiniteEliteGroup.json")
    # 我见奇旅的禁用命途/角色 / 试用角色 / 吉运角色要查名字与命途（缺了也别中断抓取）
    try:
        character = load_reference(ver, "character.json") or {}
    except Exception:
        character = {}

    hard_map = {}
    hard_rec = {}
    for r in hard_level:
        hard_map[(r["HardLevelGroup"], r["Level"])] = r.get("HPRatio", 1)
        hard_rec[(r["HardLevelGroup"], r["Level"])] = r

    elite_map = {r["EliteGroup"]: r.get("HPRatio", 1) for r in elite_group}
    infinite_elite_map = {r["EliteGroup"]: r.get("HPRatio", 1) for r in infinite_elite}
    elite_rec = {r["EliteGroup"]: r for r in elite_group}
    inf_elite_rec = {r["EliteGroup"]: r for r in infinite_elite}

    return {
        "monstervalue": monstervalue,
        "monster": monster,
        "hard_map": hard_map,
        "elite_map": elite_map,
        "infinite_elite_map": infinite_elite_map,
        # 面板用的完整记录：速度/韧性要按 EliteGroup.SpeedRatio / HardLevelGroup.StanceRatio 算
        "hard_rec": hard_rec,
        "elite_rec": elite_rec,
        "inf_elite_rec": inf_elite_rec,
        "character": character,
    }


def wave_multiplier(elite_gid, bonus, tables, is_infinite=False):
    """波次倍率：精英组 × (1 + 波次加成)。同一波里所有怪共用这个值。

    注意它和「单只怪的血量系数」不是一个东西：单只还要再乘 child 的 HPModifyRatio
    （同一波里按怪不同，如正阳狮鹫 1.384615）。波次倍率只用于波次标题上的标注。
    """
    r = tables["elite_map"].get(elite_gid)
    if r is None and is_infinite:
        r = tables["infinite_elite_map"].get(elite_gid)
    return float(r or 1.0) * (1.0 + float(bonus or 0))


def calc_monster_hp_parts(mid, elite_gid, hard_g, level, tables, is_infinite=False, infinite_bonus=0.0, invasion_level=0):
    """计算单个怪物的血量构成。

    返回 dict：
      hp       通关等效总伤害 = body + invHp（与旧版 calc_monster_hp 返回值逐位一致）
      body     本体各阶段之和
      phaseHp  各阶段血量（单只口径），长度 = 阶段数
      invHp    贪饕血条额外需要造成的等效伤害

    注意：body 仍用「单阶段基准 × Σratios」这一原算式，而不是 Σ(unit × r)，
    以免浮点结合律差异导致 round 后偶发差 1。
    """
    key = str(mid)[:7]  # 怪物 ID 取前 7 位作为 monstervalue 键
    mv = tables["monstervalue"].get(key)
    if not mv:
        return {"hp": 0.0, "body": 0.0, "phaseHp": [0.0], "invHp": 0.0}

    hp_base = float(mv.get("HPBase", 0) or 0)

    # child 匹配（精确 Id > 数字相等 > child[0]）
    child = mv.get("child") or []
    m = None
    for c in child:
        if int(c.get("Id", 0)) == int(mid):
            m = c
            break
    if m is None:
        for c in child:
            if str(c.get("Id", "")) == key:
                m = c
                break
    if m is None and child:
        m = child[0]

    hp_modify = float(m.get("HPModifyRatio", 1) or 1) if m else 1.0

    # 精英组倍率：先查普通 EliteGroup，找不到且是无限战斗才回退 InfiniteEliteGroup
    # （站点源码逻辑：eliteGroupMap.get(id) ?? infiniteEliteGroupMap.get(id)）
    elite_ratio = 1.0
    if elite_gid in tables["elite_map"]:
        elite_ratio = float(tables["elite_map"][elite_gid] or 1)
    elif is_infinite and elite_gid in tables["infinite_elite_map"]:
        elite_ratio = float(tables["infinite_elite_map"][elite_gid] or 1)

    # 等级倍率
    hard_ratio = float(tables["hard_map"].get((hard_g, level), 1) or 1)

    unit = hp_base * hp_modify * elite_ratio * hard_ratio

    # 无限刷怪波次的血量加成：×(1 + param_list[1])（虚构叙事等玩法）
    unit *= 1.0 + float(infinite_bonus or 0)

    # 「血量系数」= 精英组倍率 × 该怪自己的 HPModifyRatio ×（1 + 波次加成）。
    # 必须带上 HPModifyRatio：同一波里它按怪不同（例：正阳狮鹫 402301001 = 1.384615，
    # 同波的金人勾魂使 = 1.0），漏掉它就会把 1315% 的狮鹫显示成 950%
    # （2026-12-04 用户对照其他网站指出）。
    # 不含 hard_ratio —— 那是等级曲线（Lv100 就有 484 倍），乘进去会变成 3005%。
    hp_mul = elite_ratio * hp_modify * (1.0 + float(infinite_bonus or 0))

    # Boss 多阶段：各阶段血条比例之和（PHASE_OVERRIDE 可覆盖上游配错的情况）
    ratios, phase1_scale = resolve_phases(key, mv)
    ratios = [r * phase1_scale for r in ratios]

    body_raw = unit * sum(ratios)             # 本体总血量（浮点，贪饕按它算）
    hp_last_phase = unit * ratios[-1]         # 最后一阶段血量（多阶段贪饕血条的基准）
    phase_hp_raw = [unit * r for r in ratios] # 各阶段血量（浮点）
    # 展示用阶段：多阶段按「基准取整 × 比例」取整（见 round_phases），
    # 且「本体血量」直接取阶段之和 —— 否则总量与阶段差 1 时上下对不上
    # （例：夜光虫 1:3 总量 93,446,351 vs 阶段和 93,446,352）。
    phase_hp = round_phases(phase_hp_raw, ratios)
    body = float(sum(phase_hp)) if len(ratios) > 1 else body_raw

    # 贪饕侵蚀：本体打死后多一条贪饕血条，按等级追加「等效消耗伤害」。
    # 贪饕仍用原始浮点 body / 末阶段，避免取整误差传进额外伤害。
    inv_hp = invasion_extra_damage(body_raw, hp_last_phase, len(ratios), invasion_level) if invasion_level else 0.0
    inv_level_eff = int(invasion_level or 0)
    inv_after = len(ratios)   # 贪饕条出现在第几阶段之后（默认末阶段之后）

    # 隐藏贪饕：上游没写 invasion，但实测某一条血打完会额外刷一条贪饕条。
    # 只在「上游没标」时生效，避免和 event.invasion 重复计算。
    if not inv_level_eff:
        spec = (PHASE_OVERRIDE.get(key) or {}).get("hidden_inv")
        if spec:
            inv_hp, inv_level_eff = hidden_invasion_extra(unit, ratios, spec)
            # 游戏里的血条顺序是「1 → 2 → 贪饕 → 3」，明细要按这个顺序展示
            inv_after = int(spec.get("phase") or len(ratios))

    return {"hp": body + inv_hp, "body": body, "phaseHp": phase_hp, "invHp": inv_hp,
            "invLevel": inv_level_eff, "invAfter": inv_after,
            "lv": int(level or 0),
            "hpMul": hp_mul,
            "spd": monster_speed(mv, m, elite_gid, hard_g, level, tables, is_infinite),
            "tough": monster_toughness(mv, m, elite_gid, hard_g, level, tables, is_infinite),
            "weak": monster_weak(mid, m, tables),
            "art": monster_art(mid, tables)}


def _panel_ratio(rec, field):
    """从 EliteGroup / HardLevelGroup 记录里取倍率，缺失按 1 处理"""
    if not rec:
        return 1.0
    v = rec.get(field)
    try:
        return float(v) if v is not None else 1.0
    except (TypeError, ValueError):
        return 1.0


def _panel_groups(elite_gid, hard_g, level, tables, is_infinite):
    """面板用的 (精英组记录, 难度组记录)，与血量取同一套表"""
    er = tables["elite_rec"].get(elite_gid)
    if er is None and is_infinite:
        er = tables["inf_elite_rec"].get(elite_gid)
    hr = tables["hard_rec"].get((hard_g, level))
    return er, hr


def monster_speed(mv, m, elite_gid, hard_g, level, tables, is_infinite=False):
    """速度 = SpeedBase × 个体倍率 × 精英组 SpeedRatio × 难度组 SpeedRatio + 个体附加值

    与 nanoka 怪物详情页同一套公式（源码 node 24：speed_base × speed_modify_ratio ×
    elite.SpeedRatio × hard.SpeedRatio + speed_modify_value）。
    """
    er, hr = _panel_groups(elite_gid, hard_g, level, tables, is_infinite)
    base = float(mv.get("SpeedBase") or 0)
    mod = float((m or {}).get("SpeedModifyRatio") or 1)
    add = float((m or {}).get("SpeedModifyValue") or 0)
    return base * mod * _panel_ratio(er, "SpeedRatio") * _panel_ratio(hr, "SpeedRatio") + add


def monster_toughness(mv, m, elite_gid, hard_g, level, tables, is_infinite=False):
    """韧性（Toughness）= StanceBase × 个体倍率 × 精英组 StanceRatio × 难度组 StanceRatio + 附加值"""
    er, hr = _panel_groups(elite_gid, hard_g, level, tables, is_infinite)
    base = float(mv.get("StanceBase") or 0)
    mod = float((m or {}).get("StanceModifyRatio") or 1)
    add = float((m or {}).get("StanceModifyValue") or 0)
    return base * mod * _panel_ratio(er, "StanceRatio") * _panel_ratio(hr, "StanceRatio") + add


def monster_weak(mid, m, tables):
    """弱点属性：优先用 child 的 StanceWeakList，退回怪物表的 weak"""
    seq = (m or {}).get("StanceWeakList")
    if not isinstance(seq, list) or not seq:
        info = tables["monster"].get(str(mid)) or tables["monster"].get(str(mid)[:7]) or {}
        seq = info.get("weak") or []
    return [str(x) for x in seq if x]


def monster_art(mid, tables):
    """立绘文件名（nanoka 的静态资源都是 .webp）：
    monster.icon = "SpriteOutput/MonsterFigure/Monster_5035010.png" → "Monster_5035010.webp"
    """
    key = str(mid)
    info = tables["monster"].get(key) or tables["monster"].get(key[:7]) or {}
    icon = str(info.get("icon") or "")
    if not icon:
        return ""
    name = icon.split("/")[-1]
    return name[:-4] + ".webp" if name.lower().endswith(".png") else name


def calc_monster_hp(mid, elite_gid, hard_g, level, tables, is_infinite=False, infinite_bonus=0.0, invasion_level=0):
    """兼容旧调用：只取通关等效总伤害"""
    return calc_monster_hp_parts(
        mid, elite_gid, hard_g, level, tables, is_infinite, infinite_bonus, invasion_level
    )["hp"]


def invasion_extra_damage(hp_body, hp_last_phase, phase_count, level):
    """贪饕侵蚀额外需要造成的伤害（等效血量）。

    - 单阶段怪：贪饕条初始上限 M0 = 本体血量 × INVASION_K_SINGLE[level]
    - 多阶段怪：贪饕条初始上限 M0 = 最后一阶段血量 × INVASION_K_MULTI[level]
    再乘以打空所需的消耗比例（见 invasion_spent）。
    """
    multi = phase_count > 1
    k = (INVASION_K_MULTI if multi else INVASION_K_SINGLE).get(level)
    if not k:
        return 0.0
    m0 = (hp_last_phase if multi else hp_body) * k
    spent, _ = invasion_spent(level)
    return m0 * spent


def hidden_invasion_extra(unit, ratios, spec):
    """PHASE_OVERRIDE.hidden_inv 的等效伤害，返回 (额外伤害, 生效等级)。

    有些 BOSS 的贪饕是「隐藏」的：上游 event.invasion 为 null、名单里也没这只怪，
    但游戏内某一条血打完会额外刷出一条贪饕条（例如二相乐园的第 2 条血）。

    条上限 M0 = 该阶段血量 × k，再乘打空所需的消耗比例。
    k 默认取多阶段口径 INVASION_K_MULTI[level]（Lv.4 → 1.8，与归寂「末阶段 ×1.8」同源），
    个别 BOSS 的贪饕条比例是单独一档的，用 spec["k"] 显式覆盖
    （二相乐园第 2 条血：先 1.6，后按新机制改为 1.0）。
    消耗比例默认走 invasion_spent()；spec["share"] 可按实测覆盖 ——
    上限压到 θ 之后剩余的血要 1:1 实打，Lv.4 普通队实耗 0.98（旧的 0.875 把那段当白拿）。
    """
    lv = int(spec.get("level") or 0)
    idx = int(spec.get("phase") or len(ratios)) - 1
    k = float(spec["k"]) if spec.get("k") is not None else INVASION_K_MULTI.get(lv)
    if not k or not (0 <= idx < len(ratios)):
        return 0.0, 0
    m0 = unit * ratios[idx] * k
    if spec.get("share") is not None:
        spent = float(spec["share"])
    else:
        spent, _ = invasion_spent(lv)
    return m0 * spent, lv



def clean_text(s):
    """清理 HTML 标签（如 <unbreak>01</unbreak>、<color=#xx>）"""
    if not isinstance(s, str):
        return s
    return re.sub(r"<[^>]+>", "", s)


def monster_rank(mid, tables):
    """获取怪物 rank（用于区分 Elite/BOSS 与小怪）"""
    key = str(mid)[:7]
    m = tables["monster"].get(str(mid)) or tables["monster"].get(key) or {}
    return m.get("rank") or ""


def monster_name(mid, tables):
    key = str(mid)[:7]
    m = tables["monster"].get(str(mid)) or tables["monster"].get(key) or {}
    return m.get("zh") or m.get("en") or ""


def round_phases(values, ratios=None):
    """把各阶段血量取整：**先取整单阶段基准，再按比例放大**。

    不能逐阶段各自 round：1:2 / 1:3 这类整数比会差 1——例：
      夜光虫 1:3  原始 23,361,587.75 / 70,084,763.25
                   → 旧版 [23,361,588, 70,084,763]（二阶段少 1，应 = 3×）
      亚婆离 1:2  原始 23,529,802.67 / 47,059,605.33
                   → 旧版 [23,529,803, 47,059,605]（二阶段少 1，应 = 2×）
    用户 2026-12-27 指出后改为：base = round(第一阶段/第一阶段比例)，
    阶段 i = round(base × 该阶段比例)，这样 1:1 / 1:2 / 1:3 严格成比例，
    非整数比（1.2 / 1.65 / 2.35）也与「基准 × 比例」四舍五入一致。
    阶段之和就是本体血量（调用方用 ΣphaseHp），总量随阶段走、不再差 1。
    """
    vals = [float(v) for v in values]
    if not vals:
        return []
    if all(float(v).is_integer() for v in vals):
        return [int(v) for v in vals]
    if len(vals) == 1:
        return [int(round(vals[0]))]
    if ratios and len(ratios) == len(vals):
        r0 = float(ratios[0] or 0)
        if r0 > 0:
            base = round(vals[0] / r0)
            return [int(round(base * float(r) / r0)) for r in ratios]
    if vals[0]:
        base = round(vals[0])
        return [int(round(base * v / vals[0])) for v in vals]
    return [int(round(v)) for v in vals]


def monster_entry(mid, hp, invasion_level, tables, contribution=None, count=1, parts=None):
    """构造一只怪物的明细条目（供前端核对「总血量是怎么组成的」）

    - hp       单只怪物血量（含贪饕血条折算的等效值）
    - contrib  这一行实际计入本波总量的血量。多数情况等于 hp × count，
               但虚构叙事第二/三波只把 BOSS 的 40% 计入，小怪按 10 只计入。
    - count    本波内该怪出现的只数（同一 ID 多次出现合并成一行）
    - parts    calc_monster_hp_parts 的返回值；有它才能输出阶段/贪饕拆分。
               单阶段不写 phaseHp、无贪饕不写 invHp，避免给 90% 的行白增体积。
    """
    key = str(mid)[:7]
    mv = tables["monstervalue"].get(key) or {}
    try:
        ratios, _ = resolve_phases(key, mv)
        phases = len(ratios)
    except Exception:
        phases = 1

    entry = {
        "id": str(mid),
        "name": monster_name(mid, tables) or "",
        "hp": round(hp),
        "contrib": round(contribution if contribution is not None else hp * count),
        "count": count,
        "phases": phases,
        # 隐藏贪饕（PHASE_OVERRIDE.hidden_inv）在上游没有字段，等级由 parts 带回来，
        # 否则明细里会出现「有贪饕额外伤害、却没有贪饕标签」的怪。
        "inv": int((parts or {}).get("invLevel") or invasion_level or 0),
    }

    if parts:
        ph = parts.get("phaseHp") or []
        if len(ph) > 1:
            entry["phases"] = len(ph)
            entry["phaseHp"] = round_phases(ph)
        inv_hp = parts.get("invHp") or 0.0
        if inv_hp > 0:
            # 明细要能直接相加核对：让「各阶段之和 + 贪饕 = 单只总量」严格成立。
            # 阶段逐项独立取整（见 round_phases），这里把 ±1 的差额全部丢给贪饕条。
            if len(ph) > 1:
                entry["invHp"] = entry["hp"] - sum(entry["phaseHp"])
            else:
                entry["invHp"] = round(inv_hp)
            # 贪饕条插在第几阶段之后：只在「不是末阶段之后」时才写，
            # 避免给所有常规贪饕行白增一个字段（默认值就是末阶段）
            aft = int(parts.get("invAfter") or 0)
            if aft and len(ph) > 1 and aft != len(ph):
                entry["invAfter"] = aft
        elif len(ph) > 1:
            # 没有贪饕条可吸收差额：把「单只血量」改成阶段之和，
            # 否则卡片上「血量」会比下面各阶段相加多/少 1（看不到对上会以为是算错）
            entry["hp"] = sum(entry["phaseHp"])

        # 面板信息：等级 / 弱点 / 速度 / 韧性 / 立绘文件名（前端拼 nanoka 静态资源 URL）
        if parts.get("lv"):
            entry["lv"] = int(parts["lv"])
        if parts.get("weak"):
            entry["weak"] = list(parts["weak"])[:6]
        if parts.get("art"):
            entry["art"] = parts["art"]
        if parts.get("spd"):
            entry["spd"] = round(float(parts["spd"]), 1)
        if parts.get("tough"):
            entry["tough"] = round(float(parts["tough"]), 2)
        if parts.get("hpMul"):
            # 卡片角标「620%」用；前端 ×100 显示
            entry["hpMul"] = round(float(parts["hpMul"]), 3)

    return entry


def sum_contrib(waves):
    """把明细里的波次贡献加起来（用于一致性断言）"""
    return sum(m.get("contrib", 0) for w in waves for m in w.get("monsters", []))


def event_monster_ids(event):
    """提取 event 的 monster_list 里所有怪物 ID"""
    ids = []
    for wave in event.get("monster_list") or []:
        for k, v in wave.items():
            if k.startswith("monster"):
                ids.append(v)
    return ids


# ---------------------------------------------------------------------------
# 混沌回忆 (moc)
# ---------------------------------------------------------------------------
def fetch_chaos_memory(ver, tables, live_versions, details=None):
    """混沌回忆：每版本最高层，星启三路(或两路)怪物血量总和"""
    maze = load_reference(ver, "maze.json")
    version_map = fetch_json(f"{STATIC}/{ver}/zh/maze/version.json")

    # 先把「版本 → 赛季」摊平并按版本排序，再补「还没分配版本号的新赛季」（见下）。
    pairs = [(v, str(ids[0])) for v, ids in version_map.items()
             if v != "static" and v in live_versions and ids]
    pairs.sort(key=lambda x: version_sort_key(x[0]))

    # 4.8 这类赛季刚进数据包、`version.json` 还没给它版本号，条目根本不在表里。
    # 判据：`maze.json` 里编号比已知最大赛季更大、且有中文名的条目。
    # 版本号按混沌序列外推（4.7 → 4.8），前端再靠 meta.testVersions 把它标成测试服。
    known = {sid for _, sid in pairs}
    max_sid = max((int(s) for s in known if s.isdigit()), default=0)
    extra = sorted(
        (str(k) for k, info in maze.items()
         if str(k).isdigit() and int(k) > max_sid and str(k) not in known and (info or {}).get("zh")),
        key=int,
    )
    versions = [v for v, _ in pairs]
    for sid in extra:
        versions.append(extend_version(versions, len(versions)))
        pairs.append((versions[-1], sid))
        print(f"  · 新赛季 {sid}（{maze[sid].get('zh')}）按序列外推为 {versions[-1]}")

    data = []
    for version, season_id in pairs:
        detail = fetch_json(f"{STATIC}/{ver}/zh/maze/{season_id}.json")
        if not isinstance(detail, list) or not detail:
            continue

        # 普通层（有 name）与星启元素（有 pre_id）
        normal = [e for e in detail if e.get("name")]
        star = [e for e in detail if "pre_id" in e]

        if not normal:
            continue

        # 星启元素挂载到 pre_id 指向的最高层
        star_by_pre = {e["pre_id"]: e for e in star}

        # 最高层 = 最后一个普通层
        top = normal[-1]

        lanes_hp = []
        lanes_detail = [] if details is not None else None
        for key in ("event_id_list1", "event_id_list2"):
            for event in top.get(key, []):
                wd = [] if details is not None else None
                hp = event_total_hp(event, tables, is_infinite=False, detail=wd)
                lanes_hp.append(hp)
                if lanes_detail is not None:
                    lanes_detail.append({"label": f"第 {len(lanes_hp)} 路", "hp": round(hp), "waves": wd})

        # 星启第三路：仅当本版本详情里确实带有星启副本时才计入。
        # maze/version.json 并不随星启开放在本期同步更新，尚未开星启的版本
        # 容易误命中上一期遗留的 star 元素，从而把上一期星启血量错记到本期。
        star_elem = star_by_pre.get(top["id"])
        if star_elem:
            for event in star_elem.get("event_id_list", []):
                wd = [] if details is not None else None
                hp = event_total_hp(event, tables, is_infinite=False, detail=wd)
                lanes_hp.append(hp)
                if lanes_detail is not None:
                    lanes_detail.append({"label": f"第 {len(lanes_hp)} 路（星启）", "hp": round(hp), "waves": wd})

        total_hp = sum(lanes_hp)
        name = maze.get(season_id, {}).get("zh") or top.get("name") or ""
        data.append({
            "version": version,
            "seasonId": season_id,
            "name": clean_text(name),
            "hp": round(total_hp),
            "lanes": len(lanes_hp),
            "lanesHp": [round(x) for x in lanes_hp],
        })
        if details is not None:
            # 当期 Buff：normal 列表里 12 层描述相同，取最高层（其十二）的 name + desc
            buff = None
            if top.get("desc"):
                bp = top.get("param")
                bparams = bp if isinstance(bp, list) else ([bp] if bp is not None else [])
                buff = {"name": clean_text(top.get("name") or ""),
                        "desc": format_tag_desc(top.get("desc") or "", bparams)}
            details[season_id] = {"name": clean_text(name), "total": round(total_hp),
                                  "buff": buff, "lanes": lanes_detail}

    data.sort(key=lambda x: version_sort_key(x["version"]))
    return data


# ---------------------------------------------------------------------------
# 版本号对齐：把末日/虚构的赛季号映射为与混沌回忆一致的游戏版本号
# ---------------------------------------------------------------------------
# 锚点依据（三重印证）：
#   1) 4.3 官方更新说明列出当期三玩法为「末日·遗忘冽风 / 虚构·借虚成真 / 混沌·学院怪谈」，
#      与本项目 s3018 / s2024 / 1033 的名称逐一对应；
#   2) 星启模式自 4.3 起上线，三者恰在同期首次出现星启关卡；
#   3) 各玩法在 4.x 期间均为一版本一期。
# 由此：末日 s3018=4.3、虚构 s2024=4.3，最新一期（s3020 / s2026）即 4.5。
ALIGN_ANCHORS = {
    "apocalypticShadow": ("3018", "4.3"),
    "pureFiction": ("2024", "4.3"),
}


def align_versions(result):
    """把末日幻影 / 虚构叙事的赛季按锚点回填为游戏版本号（与混沌回忆一致）"""
    chaos = result.get("chaosMemory", {}).get("data") or []
    chaos_versions = [p["version"] for p in chaos]
    if not chaos_versions:
        return result

    for mode_key, (anchor_sid, anchor_ver) in ALIGN_ANCHORS.items():
        mode = result.get(mode_key)
        if not mode:
            continue
        items = mode.get("data") or []
        if not items:
            continue

        # 锚点所在索引
        aidx = next((i for i, p in enumerate(items) if str(p.get("seasonId")) == anchor_sid), None)
        if aidx is None:
            continue
        # 锚点版本在混沌序列中的索引（以混沌版本序列为统一标尺）
        if anchor_ver not in chaos_versions:
            continue
        cidx = chaos_versions.index(anchor_ver)

        for i, p in enumerate(items):
            v_idx = cidx + (i - aidx)
            # 超出混沌已知范围时，向前延拓（1.x 早期版本按步长递减）
            if 0 <= v_idx < len(chaos_versions):
                p["version"] = chaos_versions[v_idx]
            else:
                p["version"] = extend_version(chaos_versions, v_idx)
            p["seasonId"] = p.get("seasonId")

        # 用版本号排序（升序），保证与混沌同一标尺
        items.sort(key=lambda x: version_sort_key(x["version"]))

    return result


def next_version(v):
    """下一个游戏版本号：小版本最大到 .8，之后进位大版本（4.8 → 5.0）。
    历史：3.8 → 4.0；4.8 → 5.0（2026-12-27 用户指出：4.8 之后是 5.0，不是 4.9）。
    1.x/2.x 的 .6/.7 上限只影响很久以前的列表，外推只用在这里的「最新之后」。"""
    major, minor = (int(x) for x in str(v).split(".")[:2])
    if minor >= 8:
        return f"{major + 1}.0"
    return f"{major}.{minor + 1}"


def extend_version(chaos_versions, idx):
    """索引超出混沌序列时，按相邻步长向前/向后延拓版本号"""
    if idx < 0:
        first = chaos_versions[0]
        major, minor = (int(x) for x in first.split("."))
        # 向前按 0.1 步长递减（1.0 之前）
        minor = minor + idx  # idx 为负
        while minor < 0:
            major -= 1
            minor += 10
        return f"{major}.{minor}"
    cur = chaos_versions[-1]
    overflow = idx - (len(chaos_versions) - 1)
    for _ in range(max(0, overflow)):
        cur = next_version(cur)
    return cur

def fetch_apocalyptic_shadow(ver, tables, details=None):
    """末日幻影：每赛季最高难度(难度04)，星启三路(或两路)血量总和"""
    boss_map = load_reference(ver, "maze_boss.json")
    data = []
    for season_id, info in boss_map.items():
        if not info.get("zh"):
            continue
        # live 判断：live_begin 字段存在 = 正式服
        if "live_begin" not in info:
            continue
        detail = fetch_json(f"{STATIC}/{ver}/zh/boss/{season_id}.json")
        if not isinstance(detail, dict):
            continue
        levels = detail.get("level") or []
        if not levels:
            continue

        # 难度01-04（有 name），星启（pre_id）
        normal = [e for e in levels if e.get("name")]
        star = [e for e in levels if "pre_id" in e]
        if not normal:
            continue
        top = normal[-1]  # 难度04

        lanes_hp = []
        lanes_detail = [] if details is not None else None

        def _lane_effects(idx):
            """每关对应的三个赛季效果：buff_list1 / buff_list2 / buff_list3"""
            return _effect_list(detail.get(f"buff_list{idx}"))

        for key in ("event_id_list1", "event_id_list2"):
            for event in top.get(key, []):
                wd = [] if details is not None else None
                hp = event_total_hp(event, tables, is_infinite=False, detail=wd)
                lanes_hp.append(hp)
                if lanes_detail is not None:
                    lanes_detail.append({"label": f"第 {len(lanes_hp)} 路", "hp": round(hp), "waves": wd,
                                         "effects": _lane_effects(len(lanes_hp))})

        star_elem = star[0] if star else None
        if star_elem:
            for event in star_elem.get("event_id_list", []):
                wd = [] if details is not None else None
                hp = event_total_hp(event, tables, is_infinite=False, detail=wd)
                lanes_hp.append(hp)
                if lanes_detail is not None:
                    lanes_detail.append({"label": f"第 {len(lanes_hp)} 路（星启）", "hp": round(hp), "waves": wd,
                                         "effects": _lane_effects(len(lanes_hp))})

        total_hp = sum(lanes_hp)
        data.append({
            "version": "",  # 由 align_versions() 统一回填游戏版本号
            "seasonId": season_id,
            "name": clean_text(info.get("zh") or ""),
            "hp": round(total_hp),
            "lanes": len(lanes_hp),
            "lanesHp": [round(x) for x in lanes_hp],
        })
        if details is not None:
            bs = detail.get("buff") or {}
            season_buff = None
            if bs.get("name"):
                bp = bs.get("param")
                bparams = bp if isinstance(bp, list) else ([bp] if bp is not None else [])
                season_buff = {"name": clean_text(bs.get("name") or ""),
                               "desc": format_tag_desc(bs.get("desc") or "", bparams)}
            details[season_id] = {
                "name": clean_text(info.get("zh") or ""),
                "total": round(total_hp),
                "buff": season_buff,
                "lanes": lanes_detail,
            }

    data.sort(key=lambda x: int(x["seasonId"]))
    return data


# ---------------------------------------------------------------------------
# 虚构叙事 (pf)
# ---------------------------------------------------------------------------
def fetch_pure_fiction(ver, tables, details=None):
    """
    虚构叙事：每赛季最高难度(其四)，星启三路(或两路)。
    每路 3 波：
      第一波 = Σ(非集合体小怪血量)   [虚构集合体血量不计入]
      第二/三波 = Σ(小怪血量) + BOSS血量 × max(0, 1 - 3% × 小怪数)
    """
    story_map = load_reference(ver, "maze_extra.json")
    # 「新赛季刚进数据包、live_begin 字段还没写」的（如 4.8 的添笔生境 2029）：
    # 只放行「赛季编号比已收录的最大编号更大」的条目。早期 1.x 残留数据同样没有
    # live_begin 字段，但编号更小，会被这条规则挡住。
    live_sids = [int(s) for s, i in story_map.items() if (i or {}).get("zh") and "live_begin" in i]
    max_live_sid = max(live_sids) if live_sids else 0

    data = []
    for season_id, info in story_map.items():
        if not info.get("zh"):
            continue
        if "live_begin" not in info:
            if not (str(season_id).isdigit() and int(season_id) > max_live_sid):
                continue
            print(f"  · 新赛季 {season_id}（{info.get('zh')}）尚无 live_begin，按编号收录")
        detail = fetch_json(f"{STATIC}/{ver}/zh/story/{season_id}.json")
        if not isinstance(detail, dict):
            continue
        levels = detail.get("level") or []
        if not levels:
            continue

        normal = [e for e in levels if e.get("name")]
        star = [e for e in levels if "pre_id" in e]
        if not normal:
            continue
        top = normal[-1]  # 其四

        # 两路：event_id_list1/2 + infinite_list1/2
        lane_waves = []
        for key in ("1", "2"):
            ev_list = top.get(f"event_id_list{key}", [])
            inf_list = top.get(f"infinite_list{key}", {})
            lane_waves.append((ev_list, inf_list, top))

        # 星启第三路
        star_elem = star[0] if star else None
        if star_elem:
            lane_waves.append((star_elem.get("event_id_list", []), star_elem.get("infinite_list", {}), star_elem))

        lanes_hp = []
        lanes_detail = [] if details is not None else None
        for li, (ev_list, inf_list, source) in enumerate(lane_waves, 1):
            wd = [] if details is not None else None
            lane_hp = calc_pf_lane_hp(ev_list, inf_list, source, tables, detail=wd)
            lanes_hp.append(lane_hp)
            if lanes_detail is not None:
                label = f"第 {li} 路（星启）" if li == 3 else f"第 {li} 路"
                lanes_detail.append({"label": label, "hp": round(lane_hp), "waves": wd})

        total_hp = sum(lanes_hp)
        data.append({
            "version": "",  # 由 align_versions() 统一回填游戏版本号
            "seasonId": season_id,
            "name": clean_text(info.get("zh") or ""),
            "hp": round(total_hp),
            "lanes": len(lanes_hp),
            "lanesHp": [round(x) for x in lanes_hp],
        })
        if details is not None:
            details[season_id] = {
                "name": clean_text(info.get("zh") or ""),
                "total": round(total_hp),
                "lanes": lanes_detail,
            }

    data.sort(key=lambda x: int(x["seasonId"]))
    return data


# ---------------------------------------------------------------------------
# 我见奇旅 (odyssey) — 5.0 起接替虚构叙事的终局玩法
# ---------------------------------------------------------------------------
# 只收「逆旅模式」难度下的三个「最终试炼」关卡（Ⅰ / Ⅱ / Ⅲ）：
#   · 最终试炼Ⅰ / Ⅲ：两波硬打（4 只小怪 → 1 只 BOSS），Σ 全部怪物血量；
#   · 最终试炼Ⅱ：虚构叙事式的 3 波（infinite 波次带 ability）：
#       第 1 波剔除「途中的怪物们」（等价于虚构的「虚构集合体」，不单独记血），其余 Σ；
#       第 2 / 3 波与虚构完全同口径：40% × 真 BOSS + 每种小怪 ×10。
#     判据用「该关卡任一 infinite 波次带 ability」——Ⅰ / Ⅲ 的波次 ability 是空串。
ODYSSEY_DIFFICULTY_KEY = "逆旅"
ODYSSEY_TRIAL_PREFIX = "最终试炼"
ODYSSEY_TRIAL_KEYS = ("t1", "t2", "t3")
# 不单独计入血量的「集合体」类怪物（按名字剔除）：虚构叙事 / 我见奇旅共用
ODYSSEY_AGGREGATE_NAMES = {"虚构集合体", "途中的怪物们"}

# 命途 / 属性 → 中文（我见奇旅的禁用命途、禁用属性、角色面板用）
PATH_CN = {
    "Warrior": "毁灭", "Knight": "存护", "Mage": "智识", "Shaman": "同谐",
    "Rogue": "巡猎", "Priest": "丰饶", "Warlock": "虚无", "Memory": "记忆",
    "Elation": "欢愉", "Finality": "终末",
}
ELEM_CN = {
    "Physical": "物理", "Fire": "火", "Ice": "冰", "Wind": "风",
    "Thunder": "雷", "Lightning": "雷", "Quantum": "量子", "Imaginary": "虚数",
}


def _char_brief(cid, tables):
    """角色 ID → {id, name, element, path}（头像/命途图标由前端按 id 拼 nanoka 静态资源）"""
    chars = tables.get("character") or {}
    c = chars.get(str(cid)) or {}
    return {
        "id": str(cid),
        "name": clean_text(c.get("zh") or c.get("en") or f"角色 {cid}"),
        "element": c.get("damageType"),
        "path": c.get("baseType"),
    }


def _effect_list(items):
    """关卡效果（buff / debuff）：{name, desc}，占位符按 param 渲染。"""
    out = []
    for e in (items or []):
        if not isinstance(e, dict):
            continue
        name = clean_text(e.get("name") or "")
        if not name:
            continue
        p = e.get("param")
        params = p if isinstance(p, list) else ([p] if p is not None else [])
        out.append({"name": name, "desc": format_tag_desc(e.get("desc") or "", params)})
    return out


def _target_text(t):
    """挑战目标 / 基础目标：把 #1[i] 换成 param 并剥掉颜色标签。"""
    if not isinstance(t, dict) or not t.get("name"):
        return ""
    p = t.get("param")
    params = p if isinstance(p, list) else ([p] if p is not None else [])
    return format_tag_desc(t["name"], params)


def odyssey_rules(detail, tables):
    """本期规则：禁用属性、禁用命途、不受限制角色、试用角色、增益角色（吉运）。"""
    rules = {
        "banPath": [{"key": str(k), "name": PATH_CN.get(str(k), str(k))}
                    for k in (detail.get("ban_path") or [])],
        "banElement": [{"key": str(k), "name": ELEM_CN.get(str(k), str(k))}
                       for k in (detail.get("ban_element") or [])],
        "exempt": [_char_brief(i, tables) for i in (detail.get("exempt_avatar") or [])],
        "trial": [_char_brief(i, tables) for i in (detail.get("trial_avatar") or [])],
    }
    fortune = []
    for f in (detail.get("fortune_avatar") or []):
        if isinstance(f, dict):
            c = _char_brief(f.get("id"), tables)
            c["level"] = int(f.get("level") or 0)
            fortune.append(c)
    rules["fortune"] = fortune
    return rules


def calc_odyssey_trial(level, tables, detail=None):
    """我见奇旅 · 单个最终试炼的总血量（口径见上方注释）。

    detail 传入列表时按波次收集明细（结构与虚构叙事一致：label/hp/rule/mul/monsters）。
    """
    inf = level.get("infinite_list") or {}
    waves = [w for w in inf.values()
             if isinstance(w, dict) and w.get("monster_group_id_list")]
    waves.sort(key=lambda w: int(w.get("infinite_wave_id") or 0))
    ev = (level.get("event_id_list") or [{}])[0] or {}
    if not waves:
        if not ev:
            return 0.0
        return event_total_hp(ev, tables, is_infinite=False, detail=detail)

    hg = ev.get("hard_level_group", 0) or 0
    lv = ev.get("level", 0) or 0
    polluted, inv_level = parse_invasion(ev)
    # 带无限波次词缀的关卡（最终试炼Ⅱ）走虚构口径；Ⅰ / Ⅲ 是两波硬打
    pf_style = any(str(w.get("ability") or "").strip() for w in waves)

    total = 0.0
    for i, wave in enumerate(waves):
        eg = wave.get("elite_group", 0)
        bonus = wave_hp_bonus(wave)
        entries = []
        for mid in wave["monster_group_id_list"]:
            if pf_style and monster_name(mid, tables) in ODYSSEY_AGGREGATE_NAMES:
                continue          # 「途中的怪物们」= 虚构集合体：不单独记血
            r = inv_level if mid in polluted else 0
            p = calc_monster_hp_parts(mid, eg, hg, lv, tables,
                                      is_infinite=True, infinite_bonus=bonus, invasion_level=r)
            entries.append((mid, p))
        if not entries:
            continue

        if (not pf_style) or i == 0:
            # 普通关卡 / 虚构式首波：Σ(单只血量 × 数量)
            wave_total = sum(p["hp"] for _, p in entries)
            rule = None if not pf_style else "sum_first"
            agg = {}
            for mid, p in entries:
                a = agg.setdefault(mid, {"hp": p["hp"], "parts": p, "count": 0})
                a["count"] += 1
            rows = [
                monster_entry(mid, a["hp"], inv_level if mid in polluted else 0, tables,
                              count=a["count"], parts=a["parts"])
                for mid, a in agg.items()
            ]
        else:
            # 虚构式第 2 / 3 波：真 BOSS 只计 40%、每种小怪按 10 只计
            mid_hp, mid_parts, mid_count = {}, {}, {}
            for mid, p in entries:
                mid_hp[mid] = p["hp"]
                mid_parts[mid] = p
                mid_count[mid] = mid_count.get(mid, 0) + 1
            boss_mid = max(mid_hp, key=lambda m: mid_hp[m])
            boss_hp = mid_hp[boss_mid]
            others = [hp for m, hp in mid_hp.items() if m != boss_mid]
            second_max = max(others) if others else 0
            if boss_hp > second_max * 5:
                minion_total = 10.0 * sum(hp for m, hp in mid_hp.items() if m != boss_mid)
                wave_total = 0.4 * boss_hp + minion_total
                rule = "boss40"
                rows = []
                for mid, hp in mid_hp.items():
                    inv = inv_level if mid in polluted else 0
                    if mid == boss_mid:
                        rows.append(monster_entry(mid, hp, inv, tables,
                                                  contribution=0.4 * hp, count=1, parts=mid_parts[mid]))
                    else:
                        rows.append(monster_entry(mid, hp, inv, tables,
                                                  contribution=10.0 * hp, count=10, parts=mid_parts[mid]))
            else:
                wave_total = sum(hp * mid_count[m] for m, hp in mid_hp.items())
                rule = "sum_all"
                rows = [
                    monster_entry(mid, hp, inv_level if mid in polluted else 0, tables,
                                  count=mid_count[mid], parts=mid_parts[mid])
                    for mid, hp in mid_hp.items()
                ]

        total += wave_total
        if detail is not None:
            detail.append({
                "label": f"波次 {i + 1}",
                "hp": round(wave_total),
                "rule": rule,
                "mul": round(wave_multiplier(eg, bonus, tables, True), 3),
                "monsters": rows,
            })
    return total


def fetch_odyssey(ver, tables, chaos=None, details=None):
    """我见奇旅：只收「逆旅模式」下的三个最终试炼关卡。

    版本号与混沌回忆对齐：两边 begin 日期相同（通常差 1 秒），
    用 chaos 已定好的 version 反查，未来新赛季不用手工登记。
    """
    summary = load_reference(ver, "maze_odyssey.json") or {}
    maze = load_reference(ver, "maze.json") or {}
    ver_by_day = {}
    for c in (chaos or []):
        b = str((maze.get(str(c.get("seasonId"))) or {}).get("begin") or "")[:10]
        if b:
            ver_by_day[b] = c.get("version")

    data = []
    for season_id, info in summary.items():
        name = clean_text((info or {}).get("zh") or "")
        if not name:
            continue
        detail = fetch_json(f"{STATIC}/{ver}/zh/odyssey/{season_id}.json")
        if not isinstance(detail, dict):
            continue
        diff = next((d for d in (detail.get("difficulty") or [])
                     if ODYSSEY_DIFFICULTY_KEY in str(d.get("name") or "")), None)
        if not diff:
            print(f"  · 我见奇旅 {season_id}（{name}）缺「{ODYSSEY_DIFFICULTY_KEY}模式」难度，跳过")
            continue
        levels = [l for l in (diff.get("level") or [])
                  if str(l.get("name") or "").startswith(ODYSSEY_TRIAL_PREFIX)]
        levels.sort(key=lambda l: int(l.get("order") or 0))
        if len(levels) != 3:
            print(f"  · 我见奇旅 {season_id}（{name}）最终试炼关卡数 = {len(levels)}（预期 3）")

        day = str((info or {}).get("begin") or detail.get("begin_time") or "")[:10]
        version = ver_by_day.get(day, "")
        if not version:
            print(f"  · 我见奇旅 {season_id}（{name}）begin={day} 找不到同批开放的混沌赛季，版本号留空")

        item = {"version": version, "seasonId": str(season_id), "name": name, "hp": 0}
        groups = [] if details is not None else None
        total = 0.0
        for i, lv in enumerate(levels[:3]):
            key = ODYSSEY_TRIAL_KEYS[i]
            wd = [] if details is not None else None
            hp = calc_odyssey_trial(lv, tables, detail=wd)
            lname = clean_text(lv.get("name") or key)
            item[key] = round(hp)
            total += hp
            if details is not None:
                targets = []
                for lbl, fld in (("基础目标", "target"), ("挑战目标", "challenge_target")):
                    txt = _target_text(lv.get(fld))
                    if txt:
                        targets.append({"label": lbl, "text": txt})
                unit = {
                    "label": lname, "hp": round(hp), "waves": wd,
                    "buffs": _effect_list(lv.get("buff")),
                    "debuffs": _effect_list(lv.get("debuff")),
                    "targets": targets,
                }
                groups.append({"key": key, "label": lname, "hp": round(hp), "units": [unit]})
        item["hp"] = round(total)
        data.append(item)
        if details is not None:
            rules = odyssey_rules(detail, tables)
            rules["modeName"] = clean_text(diff.get("name") or "")
            rules["avatarCount"] = diff.get("avatar_count")
            details[str(season_id)] = {
                "name": name,
                "total": round(total),
                "rules": rules,
                "groups": groups,
            }

    data.sort(key=lambda x: version_sort_key(x["version"] or "0"))
    return data


def wave_hp_bonus(wave):
    """无限刷怪波次的血量加成系数 param_list[1]"""
    pl = wave.get("param_list") or []
    return pl[1] if len(pl) > 1 and pl[1] is not None else 0.0


def parse_invasion(event):
    """解析贪饕侵蚀：返回 (被侵蚀怪物ID集合, 侵蚀等级 1~4)。

    等级直接取 invasion.level。上游每个 event 的 invasion 对象自成一体
    （自带 maze_buff_param 与 monster_list），因此这里天然是「该 event 的等级」。
    注意：旧版曾把 level 忽略、改用 maze_buff_param[1] 当加成系数，那是错的——
    maze_buff_param[1] 只是旧口径的百分比，与贪饕血条机制无关。
    """
    inv = event.get("invasion")
    if not inv:
        return set(), 0

    lv = inv.get("level")
    if isinstance(lv, (list, tuple)):
        raise RuntimeError(f"invasion.level 变成多值 {lv}，贪饕分级逻辑需重新实现")
    try:
        level = int(lv) if lv is not None else 0
    except (TypeError, ValueError):
        level = 0

    polluted = {m.get("monster_id") for m in inv.get("monster_list", []) if m.get("monster_id")}

    # 等级缺失但确实配了侵蚀：不能静默按 0 处理（会悄悄少算一大截血量），
    # 宁可让抓取失败、保留旧数据。
    if level <= 0 and inv.get("monster_list"):
        raise RuntimeError(
            f"event(stage_id={event.get('stage_id')}) 有 invasion.monster_list 但 level={lv!r}，"
            f"无法确定贪饕等级"
        )
    if level > 4:
        raise RuntimeError(f"贪饕等级 {level} 超出已知范围(1~4)，系数表需补充")

    return polluted, level


def event_total_hp(event, tables, is_infinite=False, detail=None):
    """计算一个 event 的怪物总血量（含贪饕侵蚀）

    detail 传入列表时，按波次收集每只怪物明细（同一波内同 ID 合并成一行）。
    明细里的 contrib 之和恒等于返回值，供写盘前做一致性断言。
    """
    polluted, inv_level = parse_invasion(event)
    eg = event.get("elite_group", 0)
    hg = event.get("hard_level_group", 0)
    lv = event.get("level", 0)
    total = 0.0

    waves = event.get("monster_list") or []
    for wi, wave in enumerate(waves, 1):
        wave_total = 0.0
        agg = {}  # mid -> {"hp": 单只血量, "count": 只数, "inv": 侵蚀等级, "parts": 构成}
        for k, mid in wave.items():
            if not k.startswith("monster"):
                continue
            lvl = inv_level if mid in polluted else 0
            p = calc_monster_hp_parts(mid, eg, hg, lv, tables, is_infinite=is_infinite, invasion_level=lvl)
            wave_total += p["hp"]
            a = agg.setdefault(mid, {"hp": p["hp"], "count": 0, "inv": lvl, "parts": p})
            a["count"] += 1
        total += wave_total
        if detail is not None and agg:
            detail.append({
                "label": f"波次 {wi}",
                "hp": round(wave_total),
                "mul": round(wave_multiplier(eg, 0, tables, is_infinite), 3),
                "monsters": [
                    monster_entry(mid, a["hp"], a["inv"], tables, count=a["count"], parts=a["parts"])
                    for mid, a in agg.items()
                ],
            })
    return total


def calc_pf_lane_hp(ev_list, inf_list, source, tables, detail=None):
    """计算虚构叙事单路血量（3波，含集合体剔除与BOSS削减）

    detail 传入列表时按波次收集明细；contrib 已折算实际计入口径：
    第一波按只数直加，第二/三波 BOSS 只计 40%、小怪每种按 10 只计。
    """
    # 从 infinite_list 取所有 wave（按 infinite_wave_id 排序）
    waves = []
    if isinstance(inf_list, dict):
        for wid, wave in inf_list.items():
            if isinstance(wave, dict) and wave.get("monster_group_id_list"):
                waves.append(wave)
    waves.sort(key=lambda w: w.get("infinite_wave_id", 0))

    if not waves:
        # 无 infinite 数据时回退到 event 的 monster_list
        return calc_pf_lane_hp_fallback(ev_list, source, tables, detail=detail)

    # 等级信息整路统一，从 event 取（event_id_list1/2 的 event 含 hard_level_group + level）
    ev = (ev_list or [{}])[0] if ev_list else {}
    hg = ev.get("hard_level_group", 0) or 0
    lv = ev.get("level", 0) or 0

    # 贪饕侵蚀（invasion 在 event 层级，作用于整路所有波次）
    polluted, inv_level = parse_invasion(ev)

    total = 0.0
    for i, wave in enumerate(waves):
        eg = wave.get("elite_group", 0)
        ids = wave["monster_group_id_list"]
        bonus = wave_hp_bonus(wave)

        # 计算每个怪物的血量，剔除虚构集合体
        entries = []  # (mid, parts)
        for mid in ids:
            if monster_name(mid, tables) == "虚构集合体":
                continue
            r = inv_level if mid in polluted else 0
            p = calc_monster_hp_parts(mid, eg, hg, lv, tables, is_infinite=True, infinite_bonus=bonus, invasion_level=r)
            entries.append((mid, p))

        if not entries:
            continue

        if i == 0:
            # 第一波：小怪均匀刷新，直接求和（集合体已剔除）
            wave_total = sum(p["hp"] for _, p in entries)
            total += wave_total
            rule = "sum_first"
            agg = {}
            for mid, p in entries:
                a = agg.setdefault(mid, {"hp": p["hp"], "parts": p, "count": 0})
                a["count"] += 1
            rows = [
                monster_entry(mid, a["hp"], inv_level if mid in polluted else 0, tables,
                              count=a["count"], parts=a["parts"])
                for mid, a in agg.items()
            ]
        else:
            # 第二/三波：先判断该波次是否存在「真 BOSS」（血量明显高于小怪）
            # 统计每种怪物的单只血量与数量
            mid_hp = {}
            mid_count = {}
            mid_parts = {}
            for mid, p in entries:
                mid_hp[mid] = p["hp"]
                mid_parts[mid] = p
                mid_count[mid] = mid_count.get(mid, 0) + 1

            boss_mid = max(mid_hp, key=lambda m: mid_hp[m])
            boss_hp = mid_hp[boss_mid]
            others = [hp for m, hp in mid_hp.items() if m != boss_mid]
            second_max = max(others) if others else 0

            if boss_hp > second_max * 5:
                # 有真 BOSS（2011 赛季起）：40%×BOSS + 每种小怪×10
                #   —— 每种小怪击杀 10 只（共 20 只），各 -3% 共削减 60% BOSS，剩 40% 补刀
                minion_total = 10.0 * sum(hp for m, hp in mid_hp.items() if m != boss_mid)
                wave_total = 0.4 * boss_hp + minion_total
                total += wave_total
                rule = "boss40"
                rows = []
                for mid, hp in mid_hp.items():
                    inv = inv_level if mid in polluted else 0
                    if mid == boss_mid:
                        rows.append(monster_entry(mid, hp, inv, tables,
                                                  contribution=0.4 * hp, count=1, parts=mid_parts[mid]))
                    else:
                        rows.append(monster_entry(mid, hp, inv, tables,
                                                  contribution=10.0 * hp, count=10, parts=mid_parts[mid]))
            else:
                # 无真 BOSS（早期赛季）：直接 Σ(单只血量 × 数量)
                wave_total = sum(hp * mid_count[m] for m, hp in mid_hp.items())
                total += wave_total
                rule = "sum_all"
                rows = [
                    monster_entry(mid, hp, inv_level if mid in polluted else 0, tables,
                                  count=mid_count[mid], parts=mid_parts[mid])
                    for mid, hp in mid_hp.items()
                ]

        if detail is not None:
            detail.append({"label": f"波次 {i + 1}", "hp": round(wave_total),
                           "rule": rule,
                           "mul": round(wave_multiplier(eg, bonus, tables, True), 3),
                           "monsters": rows})

    return total


def calc_pf_lane_hp_fallback(ev_list, source, tables, detail=None):
    """无 infinite 数据时的回退：直接对 event monster_list 求和"""
    total = 0.0
    for li, event in enumerate(ev_list, 1):
        wd = [] if detail is not None else None
        total += event_total_hp(event, tables, is_infinite=False, detail=wd)
        if detail is not None:
            detail.extend(wd)
    return total


def format_tag_desc(desc, params):
    """把 debuff 描述里的 #1[i]% 占位符换成实际数值，并去掉富文本标签。

    上游描述形如「损失自身最大生命值<color=#f29e38ff><unbreak>#1[i]%</unbreak></color>」，
    param = [0.5]。带 % 的占位符按百分比换算（0.5 → 50%），不带的直接取值。
    """
    if not isinstance(desc, str):
        return ""

    def repl(m):
        idx = int(m.group(1)) - 1
        is_pct = m.group(2) == "%"
        val = params[idx] if 0 <= idx < len(params) else None
        if val is None:
            return "?"
        try:
            v = float(val)
        except (TypeError, ValueError):
            return str(val)
        if is_pct:
            v *= 100
            txt = f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.2f}".rstrip("0").rstrip(".")
            return txt + "%"
        return f"{v:g}"

    # 占位符有两种写法：#1[i]（整数）与 #1[f1]（浮点/一位小数），都要替换，
    # 否则页面上会直接露出 "#1[f1]%"（2026-11-24 用户截图里就出现过）。
    s = re.sub(r"#(\d+)\[[a-z]\d*\](%?)", repl, desc)
    s = re.sub(r"<[^>]+>", "", s)
    return s.replace("\\n", " ").replace("\n", " ").strip()


def tag_debuffs(group):
    """异相仲裁每个关卡自带的专属 debuff（tag_list）→ [{name, desc}]"""
    out = []
    for t in ((group or {}).get("tag_list") or []):
        name = clean_text(t.get("name") or "")
        if not name:
            continue
        out.append({"name": name, "desc": format_tag_desc(t.get("desc") or "", t.get("param") or [])})
    return out


# 上游 peak/version.json 有时会把「刚进测试服、还没定档」的赛季塞进 "unknown" 桶。
# 不登记就不入表，只在日志里提示；登记后按 赛季ID → 版本号 入表。
# 2026-11-20：赛季 12（喜笑与悲泣 / 贪欢的神颅）登记为 4.8 —— 前端默认只显示正式服，
# 它会落在「含测试服」视图里，正式服视图看不到。等 nanoka 正式分配后可保留（值相同）。
# 2026-12-27：赛季 13（逆行恶童）登记为 5.0 —— 4.8 之后是 5.0，不是 4.9。
#   同一天 unknown 桶里同时有 [12, 13]，旧代码只取 ids[0]（=12），13 被静默丢掉，
#   这就是「5.0 的异相仲裁没抓出来」的直接原因；下面改成逐个登记。
PEAK_VERSION_FIX = {"12": "4.8", "13": "5.0"}

# 上游个别赛季的 name 是占位串：赛季 8 的 name 写成「<unbreak>4.4</unbreak>异相仲裁」，
# 清完标签就是「4.4异相仲裁」，不是赛季名。这里按 赛季ID → 正式名 覆盖，
# **只影响显示名，不碰任何数值**。4.4 的正式名是「尘世卷中」（用户 2026-11-25 指出）。
PEAK_NAME_FIX = {"8": "尘世卷中"}


def peak_season_name(season_id, peak_map, detail):
    """赛季显示名：本地修正优先，其次上游 maze_peak 的 zh，最后 peak/<id>.json 的 name。"""
    fixed = PEAK_NAME_FIX.get(str(season_id))
    if fixed:
        return fixed
    return clean_text(peak_map.get(season_id, {}).get("zh") or detail.get("name") or "")


# ---------------------------------------------------------------------------
# 异相仲裁 (peak)
# ---------------------------------------------------------------------------
def fetch_divergent_arbitration(ver, tables, live_versions, details=None):
    """异相仲裁：每版本 3骑士总和 + 王棋 + 绝境王棋"""
    peak_map = load_reference(ver, "maze_peak.json")
    version_map = fetch_json(f"{STATIC}/{ver}/zh/peak/version.json")

    data = []
    unassigned = []
    # versionMap → [(版本号, 赛季ID)]。unknown 桶可能有多个赛季（2026-12-27 实测 [12, 13]），
    # 必须逐个按 PEAK_VERSION_FIX 登记——以前只取 ids[0]，13 就这么被静默丢掉了。
    resolved = []
    for version, ids in version_map.items():
        if version == "unknown":
            for sid in (ids or []):
                fixed = PEAK_VERSION_FIX.get(str(sid))
                if not fixed:
                    unassigned.append(str(sid))
                    continue
                resolved.append((fixed, str(sid)))
        elif version in live_versions:
            resolved.append((version, str(ids[0])))
    resolved.sort(key=lambda x: (version_sort_key(x[0]), int(x[1]) if x[1].isdigit() else 0))

    for version, season_id in resolved:
        detail = fetch_json(f"{STATIC}/{ver}/zh/peak/{season_id}.json")
        if not isinstance(detail, dict):
            continue

        # 3 骑士
        knights = 0.0
        knight_details = []
        knight_units = [] if details is not None else None
        for ki, knight in enumerate(detail.get("pre_level") or [], 1):
            khp = 0.0
            kw = [] if details is not None else None
            for event in knight.get("event_id_list", []):
                khp += peak_event_hp(event, knight.get("infinite_list", {}), tables, detail=kw)
            knights += khp
            knight_details.append(round(khp))
            if knight_units is not None:
                knight_units.append({"label": f"骑士 {ki}", "hp": round(khp), "waves": kw,
                                     "debuffs": tag_debuffs(knight)})

        # 王棋
        king = 0.0
        king_waves = [] if details is not None else None
        for event in detail.get("boss_level", {}).get("event_id_list", []):
            king += peak_event_hp(event, detail["boss_level"].get("infinite_list", {}), tables, detail=king_waves)

        # 绝境王棋
        king_abyss = 0.0
        abyss_waves = [] if details is not None else None
        for event in detail.get("boss_config", {}).get("event_id_list", []):
            king_abyss += peak_event_hp(event, detail["boss_config"].get("infinite_list", {}), tables, detail=abyss_waves)

        data.append({
            "version": version,
            "seasonId": season_id,
            "name": peak_season_name(season_id, peak_map, detail),
            "knights": round(knights),
            "knightDetails": knight_details,
            "king": round(king),
            "kingAbyss": round(king_abyss),
        })
        if details is not None:
            # 王棋 / 绝境王棋 共用的三个赛季效果（boss_config.buff_list）
            season_effects = _effect_list((detail.get("boss_config") or {}).get("buff_list"))
            details[season_id] = {
                "name": peak_season_name(season_id, peak_map, detail),
                "total": round(knights + king + king_abyss),
                "groups": [
                    {"key": "knights", "label": "三骑士", "hp": round(knights), "units": knight_units},
                    {"key": "king", "label": "王棋", "hp": round(king),
                     "units": [{"label": "王棋", "hp": round(king), "waves": king_waves,
                                "debuffs": tag_debuffs(detail.get("boss_level")),
                                "effects": season_effects}]},
                    {"key": "kingAbyss", "label": "绝境王棋", "hp": round(king_abyss),
                     "units": [{"label": "绝境王棋", "hp": round(king_abyss), "waves": abyss_waves,
                                "debuffs": tag_debuffs(detail.get("boss_config")),
                                "effects": season_effects}]},
                ],
            }

    data.sort(key=lambda x: version_sort_key(x["version"]))
    if unassigned:
        print(f"  未定版本、暂不入表: {', '.join(unassigned)}"
              f"（如需上表，在 PEAK_VERSION_FIX 里登记）")
    return data


def peak_event_hp(event, inf_list, tables, detail=None):
    """异相仲裁单个 event 的血量（无限刷怪用 infinite_list，含贪饕侵蚀）

    detail 传入列表时按波次收集明细（保持原有遍历顺序，不改变数值）。
    """
    polluted, inv_level = parse_invasion(event)
    if isinstance(inf_list, dict) and inf_list:
        # 用 infinite_list 的 monster_group_id_list（完整刷怪序列）
        total = 0.0
        hg = event.get("hard_level_group", 0)
        lv = event.get("level", 0)
        for wi, (wid, wave) in enumerate(inf_list.items(), 1):
            if not isinstance(wave, dict):
                continue
            eg = wave.get("elite_group", 0)
            bonus = wave_hp_bonus(wave)
            wave_total = 0.0
            agg = {}
            for mid in wave.get("monster_group_id_list", []):
                r = inv_level if mid in polluted else 0
                p = calc_monster_hp_parts(mid, eg, hg, lv, tables, is_infinite=True, infinite_bonus=bonus, invasion_level=r)
                wave_total += p["hp"]
                a = agg.setdefault(mid, {"hp": p["hp"], "count": 0, "inv": r, "parts": p})
                a["count"] += 1
            total += wave_total
            if detail is not None and agg:
                label = wave.get("infinite_wave_id", wi)
                detail.append({
                    "label": f"波次 {label}",
                    "hp": round(wave_total),
                    "mul": round(wave_multiplier(eg, bonus, tables, True), 3),
                    "monsters": [
                        monster_entry(mid, a["hp"], a["inv"], tables, count=a["count"], parts=a["parts"])
                        for mid, a in agg.items()
                    ],
                })
        return total
    else:
        # 普通 event
        return event_total_hp(event, tables, is_infinite=False, detail=detail)


# ---------------------------------------------------------------------------
# 版本过滤
# ---------------------------------------------------------------------------
def version_sort_key(v):
    """版本号排序键（如 4.5 > 3.8 > 1.0）"""
    parts = v.split(".")
    return [int(p) if p.isdigit() else 0 for p in parts]


def detect_live_versions(ver):
    """
    确定正式服（live）版本集合。
    规则：混沌回忆 version.json 中，对应关卡在 maze.json 里 live_begin 字段存在的版本 = live。
    """
    maze = load_reference(ver, "maze.json")
    version_map = fetch_json(f"{STATIC}/{ver}/zh/maze/version.json")
    live = set()
    for version, ids in version_map.items():
        if version == "static":
            continue
        sid = str(ids[0])
        info = maze.get(sid, {})
        # live_begin 字段存在（值可为空字符串）= 正式服
        if "live_begin" in info and info.get("live_begin") is not None:
            live.add(version)
    return live


def classify_versions(ver):
    """按「数据包版本 = 当前正式服客户端版本」切出 (已上线集合, 测试服集合)。

    判据：数据包号的前两段就是正式服客户端版本（4.7.52 → 4.7）。
    nanoka 的数据包里会同时夹带下一版（甚至下下版）的测试内容，
    但包号跟着**正式服**走：4.6 还是正式服时包号是 4.6.54，即使里面已经有 4.7 的赛季；
    4.7 上线后包号才变 4.7.52。所以「版本号 > 包号前两段」= 测试服。

    ⚠️ 不要用 `maze.json` 的 `live_begin` 判版本是否上线 —— 那是「这一期混沌的开放时间」，
    不是版本上线时间：4.7 的混沌要 2026-12-14 才轮换（`live_begin` 在未来），
    但 4.7 版本本身 2026-11-19 就已经在正式服了。按 `live_begin` 判会把 4.7 误标成测试服。
    """
    cur = version_sort_key(ver)[:2]            # 4.7.52 → [4, 7]
    version_map = fetch_json(f"{STATIC}/{ver}/zh/maze/version.json")
    live_now, test = set(), set()
    for version in version_map:
        if version == "static":
            continue
        (test if version_sort_key(version)[:2] > cur else live_now).add(version)
    return live_now, test


def load_overrides_file():
    """读取 data/overrides.json，找不到或解析失败时返回 (None, 路径)"""
    candidates = [
        "data/overrides.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "overrides.json"),
    ]
    path = next((c for c in candidates if os.path.exists(c)), None)
    if not path:
        return None, None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), path
    except Exception as e:
        print(f"警告: overrides.json 解析失败，忽略覆盖层: {e}")
        return None, path


def apply_monster_overrides(details_by_mode, result):
    """按怪物 ID 修正明细，并自下而上重算 波次 → 路/组 → 总量。

    overrides.json 里的 "_monsters" 段（与版本级修正是两个独立通道）：
        {
          "_monsters": {
            "chaosMemory": { "1036": { "5013010": { "hp": 4000000, "_note": "实测偏低" } } }
          }
        }

    这是最省事的打补丁方式：只改一只怪，上层三级数字全部自动跟着变，
    不用手工同步 wave / lane / total，也不会出现「改了明细但总数没动」的矛盾。
    """
    ov, _ = load_overrides_file()
    mo = (ov or {}).get("_monsters") or {}
    if not isinstance(mo, dict):
        return 0

    applied = 0
    for mode_key, versions in mo.items():
        if not isinstance(versions, dict):
            continue
        det = details_by_mode.get(mode_key) or {}
        mode = result.get(mode_key) or {}
        items = {str(x.get("seasonId")): x for x in (mode.get("data") or [])}

        for vid, patches in versions.items():
            d = det.get(str(vid))
            item = items.get(str(vid))
            if not d or not item or not isinstance(patches, dict):
                continue

            hit = 0
            for unit in (d.get("lanes") or d.get("groups") or []):
                for w in unit.get("waves") or []:
                    for m in w.get("monsters") or []:
                        patch = patches.get(str(m.get("id")))
                        if not isinstance(patch, dict) or patch.get("hp") is None:
                            continue
                        old = float(m.get("hp") or 0)
                        new = float(patch["hp"])
                        if old > 0 and new > 0:
                            # 用同一个系数同步缩放明细里的所有派生值，
                            # 否则会出现「阶段和 ≠ 本体」或「贪饕占比跳变」
                            k = new / old
                            # contrib 按同比例缩放，保持「40% BOSS / ×10 小怪」等口径不变
                            m["contrib"] = round(float(m.get("contrib") or 0) * k)
                            if m.get("phaseHp"):
                                m["phaseHp"] = [round(float(v) * k) for v in m["phaseHp"]]
                            if m.get("invHp") is not None:
                                m["invHp"] = round(float(m["invHp"]) * k)
                        m["hp"] = round(new)
                        if patch.get("_note"):
                            m["note"] = patch["_note"]
                        hit += 1
            if not hit:
                continue

            # 自下而上重算
            for unit in (d.get("lanes") or d.get("groups") or []):
                for w in unit.get("waves") or []:
                    w["hp"] = sum(int(x.get("contrib") or 0) for x in (w.get("monsters") or []))
                unit["hp"] = sum(int(w.get("hp") or 0) for w in (unit.get("waves") or []))

            units = d.get("lanes") or d.get("groups") or []
            if mode_key == "divergentArbitration":
                for g in units:
                    if g.get("units"):
                        g["hp"] = sum(int(u.get("hp") or 0) for u in g["units"])
                d["total"] = sum(int(g.get("hp") or 0) for g in units)
                for g in units:
                    if g.get("key") in item:
                        item[g["key"]] = int(g.get("hp") or 0)
                knight_units = next((g.get("units") for g in units if g.get("key") == "knights"), None)
                if knight_units:
                    item["knightDetails"] = [int(u.get("hp") or 0) for u in knight_units]
            else:
                d["total"] = sum(int(u.get("hp") or 0) for u in units)
                item["hp"] = d["total"]
                item["lanesHp"] = [int(u.get("hp") or 0) for u in units]
                item["lanes"] = len(units)

            item["overrideNote"] = "含怪物级人工修正"
            applied += hit
            print(f"  怪物级修正重算: {mode_key} 赛季 {vid}（{hit} 只）→ 总量 {d['total']:,}")

    if applied:
        print(f"已应用 {applied} 条怪物级修正（overrides.json 的 _monsters 段）")
    return applied


def apply_overrides(result):
    """应用手动修正覆盖层 data/overrides.json（与自动抓取数据分离，互不污染）"""
    import os
    candidates = [
        "data/overrides.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "overrides.json"),
    ]
    ov_path = next((c for c in candidates if os.path.exists(c)), None)
    if not ov_path:
        return result
    try:
        with open(ov_path, encoding="utf-8") as f:
            ov = json.load(f)
    except Exception as e:
        print(f"警告: overrides.json 解析失败，忽略覆盖层: {e}")
        return result

    applied = 0
    for mode_key, entries in (ov or {}).items():
        if mode_key.startswith("_") or mode_key == "meta" or not isinstance(entries, dict):
            continue
        mode = result.get(mode_key)
        if not mode:
            continue
        for ver_id, patch in entries.items():
            if not isinstance(patch, dict):
                continue
            note = patch.pop("_note", None) or patch.pop("note", None)
            for item in mode.get("data", []):
                if str(item.get("version")) == str(ver_id) or str(item.get("seasonId")) == str(ver_id):
                    item.update(patch)
                    if note:
                        item["overrideNote"] = note
                    applied += 1
    if applied:
        print(f"已应用 {applied} 条手动修正（overrides.json）")
    return result


# ---------------------------------------------------------------------------
# 怪物明细：一致性断言 + 写盘
# ---------------------------------------------------------------------------
def verify_details(result, details_by_mode):
    """明细与主数据的一致性断言。

    这是「核对总血量组成」的技术保证，也是算法偏颇的自动报警器：
    任何一层对不上就直接抛错，宁可这次不更新，也不写一份自相矛盾的数据出去。

    比对层级：怪物贡献 → 波次 → 路/组 → 主数据总量。
    带 overrides 修正的条目只做内部自洽检查（因为总量已被人工改写）。
    """
    def close(a, b, tol=2.0):
        return abs(float(a) - float(b)) <= tol

    for mode_key, det in details_by_mode.items():
        mode = result.get(mode_key) or {}
        items = {str(x.get("seasonId")): x for x in (mode.get("data") or [])}
        for sid, d in det.items():
            item = items.get(sid)
            if item is None:
                continue
            units = d.get("lanes") or d.get("groups") or []

            # 1) 波次内部：怪物贡献之和 == 波次血量
            for unit in units:
                for w in unit.get("waves") or []:
                    ms = w.get("monsters") or []
                    s = sum(x.get("contrib", 0) for x in ms)
                    if not close(s, w.get("hp", 0), max(2.0, len(ms) * 1.0)):
                        raise RuntimeError(
                            f"[明细不一致] {mode_key} 赛季 {sid} · {unit.get('label')} · {w.get('label')}："
                            f"怪物贡献合计 {s:,} ≠ 波次血量 {w.get('hp', 0):,}"
                        )

                    # 阶段/贪饕拆分必须自洽：ΣphaseHp + invHp == 单只总量
                    # 容差随阶段数放宽——逐项 round 的累计误差上限就是 len(phaseHp)
                    for m in ms:
                        ph = m.get("phaseHp")
                        inv_hp = float(m.get("invHp") or 0)
                        total_m = float(m.get("hp") or 0)
                        who = m.get("name") or m.get("id")
                        if ph:
                            if not close(sum(ph) + inv_hp, total_m, max(2.0, len(ph) + 2.0)):
                                raise RuntimeError(
                                    f"[明细不一致] {mode_key} 赛季 {sid} · {who}："
                                    f"阶段和 {sum(ph):,} + 贪饕 {inv_hp:,.0f} ≠ 单只总量 {total_m:,.0f}"
                                )
                            if int(m.get("phases") or 1) != len(ph):
                                raise RuntimeError(
                                    f"[明细不一致] {mode_key} 赛季 {sid} · {who}："
                                    f"phases={m.get('phases')} 与 phaseHp 长度 {len(ph)} 不符"
                                )
                        if inv_hp > total_m + 2:
                            raise RuntimeError(
                                f"[明细不一致] {mode_key} 赛季 {sid} · {who}："
                                f"贪饕额外 {inv_hp:,.0f} 超过单只总量 {total_m:,.0f}"
                            )

            # 2) 组/路 → 主数据
            patched = bool(item.get("overrideNote"))
            if mode_key in ("divergentArbitration", "odyssey"):
                for g in units:
                    us = sum(u.get("hp", 0) for u in (g.get("units") or []))
                    if not close(us, g.get("hp", 0), max(2.0, len(g.get("units") or []))):
                        raise RuntimeError(
                            f"[明细不一致] {mode_key} 赛季 {sid} · {g.get('label')}："
                            f"子项合计 {us:,} ≠ 组血量 {g.get('hp', 0):,}"
                        )
                    if not patched and not close(g.get("hp", 0), item.get(g.get("key"), 0)):
                        raise RuntimeError(
                            f"[明细不一致] {mode_key} 赛季 {sid} · {g.get('label')}："
                            f"明细 {g.get('hp', 0):,} ≠ 主数据 {item.get(g.get('key'), 0):,}"
                        )
            else:
                lhp = item.get("lanesHp") or []
                if len(units) != len(lhp):
                    raise RuntimeError(
                        f"[明细不一致] {mode_key} 赛季 {sid}：明细 {len(units)} 路 ≠ 主数据 {len(lhp)} 路"
                    )
                if not patched:
                    for lane, v in zip(units, lhp):
                        if not close(lane.get("hp", 0), v):
                            raise RuntimeError(
                                f"[明细不一致] {mode_key} 赛季 {sid} · {lane.get('label')}："
                                f"明细 {lane.get('hp', 0):,} ≠ 主数据 {v:,}"
                            )
    return True


def write_details(details_by_mode, out_path):
    """把 4 个玩法的明细各写一份 JSON（紧凑格式，减小体积）"""
    base = os.path.dirname(os.path.abspath(out_path))
    ddir = os.path.join(base, "details")
    os.makedirs(ddir, exist_ok=True)
    stamp = stamp_iso()
    out = []
    for mode_key, det in details_by_mode.items():
        payload = {"mode": mode_key, "generatedAt": stamp, "versions": det}
        path = os.path.join(ddir, f"{mode_key}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        out.append((mode_key, len(det), os.path.getsize(path)))
    for mode_key, n, size in out:
        print(f"  明细 {mode_key:<22} {n:>3} 期  {size / 1024:>7.1f} KB")
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 测试服版本对比
# ---------------------------------------------------------------------------
TEST_SNAP_KEEP = 12     # 只留最近 12 个数据包的快照，够回溯又不至于让仓库变大


def _pkg_tuple(pkg):
    """'4.7.55' → (4, 7, 55)。用来按数字比大小，不能按字符串比（4.7.9 > 4.7.10）。"""
    try:
        return tuple(int(x) for x in str(pkg).split(".") if x.isdigit())
    except Exception:
        return (0,)


def _flatten_units(mode_key, season):
    """把某一期明细压平成「一只怪一条」的血量表，供跨数据包逐单位比对。

    key 里不放赛季 ID：对比的两边都是同一玩法的测试服那一期，赛季号变了也要能对上；
    换期换怪的风险由 value 里的 id 兜住（id 不同就当作新增，不标改动）。
    """
    out = {}
    season = season or {}
    conts = season.get("groups") or season.get("lanes") or []
    for gi, cont in enumerate(conts):
        units = cont.get("units") or [cont]
        for ui, u in enumerate(units):
            for wi, w in enumerate(u.get("waves") or []):
                for mi, m in enumerate(w.get("monsters") or []):
                    ph = m.get("phaseHp") or []
                    if len(ph) > 1:
                        body = sum(int(x) for x in ph)          # 多阶段：本体 = 各阶段之和
                    else:
                        body = max(0, int(m.get("hp") or 0) - int(m.get("invHp") or 0))
                    out[f"{mode_key}|{gi}|{ui}|{wi}|{mi}"] = {
                        "id": str(m.get("id") or ""),
                        "n": m.get("name") or "",
                        "b": body,
                        "p": [int(x) for x in ph] if ph else None,
                        "i": int(m.get("invHp") or 0),
                    }
    return out


def _test_values(result, details_by_mode=None):
    """取「测试服那一版」每个玩法的关键数值 + 逐只怪的血量（对比用）。"""
    vers = result["meta"].get("testVersions") or []
    if not vers:
        return {}
    tv = vers[-1]
    out, units = {}, {}
    for key in ("chaosMemory", "apocalypticShadow", "pureFiction", "divergentArbitration", "odyssey"):
        for p in (result.get(key) or {}).get("data") or []:
            if str(p.get("version")) != str(tv):
                continue
            if key == "divergentArbitration":
                out[key] = {"knights": p.get("knights"), "king": p.get("king"),
                            "kingAbyss": p.get("kingAbyss")}
            elif key == "odyssey":
                out[key] = {"hp": p.get("hp"), "t1": p.get("t1"), "t2": p.get("t2"), "t3": p.get("t3")}
            else:
                out[key] = {"hp": p.get("hp")}
            if details_by_mode:
                season = (details_by_mode.get(key) or {}).get(str(p.get("seasonId")))
                units.update(_flatten_units(key, season))
            break
    return {"version": tv, "values": out, "units": units}


def _delta(old, new):
    """一个数字的前后变化；没变返回 None（None 不进 JSON，省体积）。"""
    if old is None or new is None or old == new:
        return None
    return {"old": old, "new": new,
            "pct": round((new - old) / old * 100, 2) if old else None}


def build_test_diff(result, out_path, details_by_mode=None):
    """只跟「紧邻的上一数据包」比（4.7.55 ↔ 4.7.54），结果写进 meta.testDiff。

    比的是测试服那一版（如 4.8），分两层：
      · changes：玩法总量（曲线图上的百分比）
      · units  ：逐只怪的本体血量 / 各阶段 / 贪饕条（明细卡片上划掉旧值）
    中间漏抓的包（如某天 CI 没跑）没快照就跳过，取「比当前小的最大包号」，
    这样标注上的 from 永远是真实存在的基线，不会出现凭空捏造的数字。
    首次运行（没有更早的包）时返回 None，前端拿不到 testDiff 就把按钮藏起来。
    """
    snap_path = os.path.join(os.path.dirname(os.path.abspath(out_path)), "test_snapshot.json")
    cur_pkg = str(result["meta"].get("dataVersion") or "")
    cur = _test_values(result, details_by_mode)
    if not cur or not cur_pkg:
        return None

    snaps = []
    if os.path.exists(snap_path):
        try:
            with open(snap_path, encoding="utf-8") as f:
                snaps = json.load(f) or []
        except Exception:
            snaps = []

    # 基线：优先「同测试版本」里包号严格小于当前的最大包（4.8.52 vs 4.8.51）；
    # 若当前测试版本是第一次出现（如 4.8 → 5.0），退回「包号严格小于当前的最大包」，
    # 即拿测试服 5.0 与上一个版本 4.8 的数值比 —— 右上角开着「含测试服」时
    # 曲线末点 / 明细横幅显示的就是这个「较上个小版本」的变动比例。
    cur_t = _pkg_tuple(cur_pkg)
    lower = [r for r in snaps if _pkg_tuple(r.get("package")) < cur_t]
    same_ver = [r for r in lower if str(r.get("version")) == str(cur["version"])]
    pool = same_ver or lower
    prev = max(pool, key=lambda r: _pkg_tuple(r.get("package"))) if pool else None
    cross_version = bool(prev) and str(prev.get("version")) != str(cur["version"])

    diff = None
    if prev is not None:
        changes = {}
        for key, vals in (cur.get("values") or {}).items():
            old = (prev.get("values") or {}).get(key) or {}
            for field, new_v in vals.items():
                d = _delta(old.get(field), new_v)
                if d:
                    changes[f"{key}.{field}"] = d

        # 逐只怪：本体变了标 hp，阶段变了标 ph[i]，贪饕条变了标 inv。
        # 跨版本（4.8 → 5.0）只比总量：阵容/关卡结构都换了，按位置对怪会误标。
        prev_units = {} if cross_version else (prev.get("units") or {})
        units = {}
        for k, cv in (cur.get("units") or {}).items():
            pv = prev_units.get(k)
            if not pv or str(pv.get("id")) != str(cv.get("id")):
                continue                      # 新增 / 换怪：没有可比基线，不标改动
            item = {"n": cv.get("n") or "", "id": cv.get("id")}
            hp = _delta(pv.get("b"), cv.get("b"))
            if hp:
                item["hp"] = hp
            p_old, p_new = pv.get("p"), cv.get("p")
            if p_old and p_new and len(p_old) == len(p_new):
                ph = [_delta(o, n) for o, n in zip(p_old, p_new)]
                if any(ph):
                    item["ph"] = ph
            inv = _delta(pv.get("i"), cv.get("i"))
            if inv:
                item["inv"] = inv
            if len(item) > 2:
                units[k] = item

        # 基线里有哪些指标（前端判断「这个指标在上个版本是否存在」：
        # 新玩法如 5.0 我见奇旅没有基线 → 不显示 0% 横幅）
        base_keys = []
        for key, vals in (prev.get("values") or {}).items():
            for field in vals:
                base_keys.append(f"{key}.{field}")
        # 只要有基线就产出 diff（即使 changes / units 都为空）：
        # 前端靠这个对象显示「较上一版 0%」——否则上游只升包号、数值没变时，
        # 测试服改动横幅会整块消失（2026-12-29 4.8.51 → 4.8.52 踩到）。
        diff = {"version": cur["version"], "from": prev.get("package"),
                "to": cur_pkg, "changes": changes, "units": units,
                "baselineKeys": base_keys}
        if cross_version:
            diff["crossVersion"] = True
            diff["fromVersion"] = prev.get("version")

    # 本次快照：同一个数据包补全一次（早期记录没有 units，重跑时补齐；
    # 包号相同说明是同一份数据，数值不会变，刷新没有副作用）
    rec = next((r for r in snaps if str(r.get("package")) == cur_pkg), None)
    if rec is None:
        rec = {"package": cur_pkg, "version": cur["version"],
               "at": stamp_iso()}
        snaps.append(rec)
        added = True
    else:
        added = False
    rec["version"] = cur["version"]
    rec["values"] = cur["values"]
    rec["units"] = cur["units"]
    snaps.sort(key=lambda r: _pkg_tuple(r.get("package")))
    snaps = snaps[-TEST_SNAP_KEEP:]
    with open(snap_path, "w", encoding="utf-8") as f:
        json.dump(snaps, f, ensure_ascii=False, indent=1)
    print(f"  测试服快照: {'+' if added else '≈'}{cur_pkg}（共 {len(snaps)} 条）")

    if diff:
        pct = ", ".join(f"{k} {v['pct']:+.2f}%" for k, v in list(diff["changes"].items())[:4])
        cross = "（跨版本，只比总量）" if diff.get("crossVersion") else ""
        print(f"  测试服对比: {diff['from']} → {diff['to']}{cross}，{len(diff['changes'])} 项总量变化"
              f"（{pct or '无'}）、{len(diff['units'])} 只怪有改动")
        for k, it in list(diff["units"].items())[:6]:
            print(f"    · {it['n']}({it['id']}) {k}：{it.get('hp') or it.get('inv') or it.get('ph')}")
    else:
        base = prev.get("package") if prev else "无"
        print(f"  测试服对比: {cur_pkg} vs {base}：无变化或首跑")
    return diff


def main():
    global out_path_arg
    out_path_arg = sys.argv[1] if len(sys.argv) > 1 else "data/health_data.json"
    print("=" * 60)
    print("崩坏星穹铁道 · 终局玩法血量膨胀数据抓取")
    print("=" * 60)

    ver = detect_data_version()
    print(f"数据包版本: {ver}")

    tables = build_lookup_tables(ver)
    print("参考数据已加载: monstervalue / HardLevelGroup / EliteGroup / InfiniteEliteGroup")

    live_versions = detect_live_versions(ver)
    # 「正式服」以数据包号前两段为准（4.8.51 → 4.8）：上游 maze/version.json 常滞后，
    # 不能只拿它反推（本轮 version.json 只写到 4.7，会把 4.8 当成测试服藏起来）。
    pkg_live = ".".join(str(ver).split(".")[:2])
    if pkg_live not in live_versions:
        live_versions.add(pkg_live)
    print(f"正式服版本(live): {sorted(live_versions, key=version_sort_key)}")
    live_now_versions, test_versions = classify_versions(ver)
    print(f"已上线(≤ 数据包版本 {pkg_live}): "
          f"{sorted(live_now_versions, key=version_sort_key)[-4:]}")
    print(f"测试服(未上线): {sorted(test_versions, key=version_sort_key)}")

    details_by_mode = {
        "chaosMemory": {},
        "apocalypticShadow": {},
        "pureFiction": {},
        "divergentArbitration": {},
        "odyssey": {},
    }

    print("\n[1/5] 抓取混沌回忆...")
    chaos = fetch_chaos_memory(ver, tables, live_versions, details=details_by_mode["chaosMemory"])
    print(f"  -> {len(chaos)} 个版本")

    print("[2/5] 抓取末日幻影...")
    shadow = fetch_apocalyptic_shadow(ver, tables, details=details_by_mode["apocalypticShadow"])
    print(f"  -> {len(shadow)} 个赛季")

    print("[3/5] 抓取虚构叙事...")
    fiction = fetch_pure_fiction(ver, tables, details=details_by_mode["pureFiction"])
    print(f"  -> {len(fiction)} 个赛季")

    print("[4/5] 抓取异相仲裁...")
    peak = fetch_divergent_arbitration(ver, tables, live_versions, details=details_by_mode["divergentArbitration"])
    print(f"  -> {len(peak)} 个版本")

    print("[5/5] 抓取我见奇旅（逆旅模式 · 三个最终试炼）...")
    odyssey = fetch_odyssey(ver, tables, chaos=chaos, details=details_by_mode["odyssey"])
    print(f"  -> {len(odyssey)} 个赛季")

    result = {
        "meta": {
            "dataVersion": ver,
            "generatedAt": stamp_iso(),
            "source": SITE,
            # 「正式服」= 数据包号前两段（4.8.51 → 4.8）。版号本身已说明正式服客户端版本，
            # 不以 live_begin 为准（4.7 的混沌 live_begin 在 12-14，但 4.7 版本 11 月就上线了）。
            "liveVersion": pkg_live,
            "testVersions": [],
        },
        "chaosMemory": {"name": "混沌回忆", "data": chaos},
        "apocalypticShadow": {"name": "末日幻影", "data": shadow},
        "pureFiction": {"name": "虚构叙事", "data": fiction},
        "divergentArbitration": {"name": "异相仲裁", "data": peak},
        "odyssey": {"name": "我见奇旅", "data": odyssey},
    }

    result = align_versions(result)

    # ---- 测试服版本清单（前端「仅正式服 / 含测试服」开关的判据）----
    # 版本号比数据包前两段（pkg_live）更新的都算测试服：
    # 4.8.51 包里 5.0 的混沌/末日/异相/我见奇旅 → 5.0 进测试服清单，4.8 仍是正式服。
    max_live = pkg_live
    for key in ("chaosMemory", "apocalypticShadow", "pureFiction", "divergentArbitration", "odyssey"):
        for p in (result.get(key) or {}).get("data") or []:
            if version_sort_key(str(p.get("version") or "0")) > version_sort_key(max_live):
                test_versions.add(str(p["version"]))
    result["meta"]["testVersions"] = sorted(test_versions, key=version_sort_key)
    print(f"测试服数据点(前端可隐藏): {result['meta']['testVersions']}")

    # 怪物级修正优先：改一只怪 → 自动重算 波次/路/总量
    apply_monster_overrides(details_by_mode, result)
    # 版本级修正殿后：整体兜底，会覆盖上面的重算结果
    result = apply_overrides(result)

    # ---- 测试服版本对比（只跟紧邻的上一数据包比）----
    print("\n测试服版本对比")
    result["meta"]["testDiff"] = build_test_diff(result, out_path_arg, details_by_mode)

    # 指定包号运行 = 只补记快照。到此为止，下面的校验与写入全部跳过，
    # 避免拿旧包的数据覆盖线上文件。
    if os.environ.get("HSR_PACKAGE", "").strip():
        print("\n[仅补记快照] 已写入 test_snapshot.json，本次不修改数据文件与 index.html")
        return

    # ---- 明细一致性断言：任何一层对不上就一个文件都不写 ----
    # 放在写主数据之前，保证「有问题的数据不落地」。
    try:
        verify_details(result, details_by_mode)
        print("\n✓ 明细与主数据一致（怪物 → 波次 → 路/组 → 总量）")
    except RuntimeError as e:
        print(f"\n✗ {e}", file=sys.stderr)
        print("✗ 已中止：明细与主数据对不上，现有文件未被修改。", file=sys.stderr)
        sys.exit(1)

    out_path = out_path_arg

    # ---- 安全写入：先落临时文件 → 校验 → 通过后才替换正式文件 ----
    # 直接覆盖正式文件是有风险的：一旦上游改版导致某个玩法抓成空列表，
    # 写出去的就是一份「全空」的数据，网站曲线会静默消失。所以这里拆成两步。
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 60)
    print("校验抓取结果")
    print("=" * 60)
    if not run_validation(tmp_path, out_path):
        # 校验失败：删掉临时文件，正式数据分毫未动，以非 0 退出码让 CI 标红
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        print("\n✗ 已中止：现有数据文件未被修改。", file=sys.stderr)
        sys.exit(1)

    # 校验通过：原子替换（同目录内 rename 是原子操作，不会出现半个文件）
    os.replace(tmp_path, out_path)

    # ---- 怪物明细：按玩法拆 4 个文件，前端点开某一期时才加载 ----
    print("\n明细文件:")
    write_details(details_by_mode, out_path)

    # 同步输出 JS 版本（供页面 <script> 直接加载，规避 file:// CORS）
    # 用紧凑格式 + 末尾换行，避免把整个文件挤成一行导致 diff 无意义
    js_path = out_path.rsplit(".", 1)[0] + ".js"
    js_tmp = js_path + ".tmp"
    with open(js_tmp, "w", encoding="utf-8") as f:
        f.write("window.HP_DATA = " + json.dumps(result, ensure_ascii=False, separators=(",", ":")) + ";\n")
    os.replace(js_tmp, js_path)
    print(f"\n完成！输出: {out_path} + {js_path}")

    # ---- 自动更新 index.html 的缓存破除串 ----
    # 数据文件通过 <script src="data/health_data.js?v=YYYYMMDDHHMM"> 加载，
    # 查询串不变的话，浏览器与 CDN 会一直命中旧缓存，访问者看不到新数据。
    # 以前这一步需要人工记得改，实际上总会忘，所以交给脚本自动完成。
    # 缓存串带「年月日时分」而不是只带日期：每天有两次抓取（12:20 / 04:10），
    # 只用日期的话两轮共用同一个查询串，中午那轮的新数据会被访客的浏览器
    # 缓存挡住；精确到分后每轮都有独立缓存键，分钟位还顺带记录了实际执行
    # 时间（GitHub 排队造成的推迟一眼可见）。
    stamp = now_cn().strftime("%Y%m%d%H%M")
    if update_cache_buster(stamp):
        print(f"已同步 index.html 缓存串为 v={stamp}")
    else:
        print("提示: index.html 中未找到缓存串，或已是当前版本，无需更新")

    print_summary(result)


def run_validation(new_path, prev_path):
    """调用 validate.py 校验抓取结果。返回 True 表示通过。

    校验脚本与本文件同目录，用 sys.executable 调用以复用同一个解释器。
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "validate.py")
    cmd = [sys.executable, script, new_path]
    if os.path.exists(prev_path):
        cmd.append(prev_path)
    try:
        p = subprocess.run(cmd, text=True)
        return p.returncode == 0
    except FileNotFoundError:
        # 校验脚本缺失时选择「继续」还是「中止」？
        # 这里选中止 —— 校验是防止坏数据上线的唯一闸门，不能因为文件丢了就放行。
        print("✗ 找不到 scripts/validate.py，为保证数据安全已中止写入", file=sys.stderr)
        return False


def update_cache_buster(stamp):
    """把 index.html 里 health_data.js?v=... 的查询串更新为 stamp。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "index.html")
    if not os.path.exists(path):
        return False
    with open(path, encoding="utf-8") as f:
        html = f.read()
    new_html, n = re.subn(
        r'(src="data/health_data\.js\?v=)(\d+)(")',
        lambda m: m.group(1) + stamp + m.group(3),
        html,
    )
    if n == 0 or new_html == html:
        return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_html)
    return True


def print_summary(result):
    print("\n" + "=" * 60)
    print("数据摘要")
    print("=" * 60)
    for key in ("chaosMemory", "apocalypticShadow", "pureFiction", "divergentArbitration", "odyssey"):
        mode = result[key]
        d = mode["data"]
        if not d:
            print(f"{mode['name']}: 无数据")
            continue
        if key == "divergentArbitration":
            first = d[0]
            last = d[-1]
            print(f"{mode['name']}: {len(d)}版本  首[{first['version']}] 骑士={first['knights']:,} 王棋={first['king']:,} 绝境={first['kingAbyss']:,}")
            print(f"            末[{last['version']}] 骑士={last['knights']:,} 王棋={last['king']:,} 绝境={last['kingAbyss']:,}")
        elif key == "odyssey":
            first = d[0]
            last = d[-1]
            print(f"{mode['name']}: {len(d)}赛季  首[{first['version']}] 合计={first['hp']:,}"
                  f"（{first.get('t1', 0):,} / {first.get('t2', 0):,} / {first.get('t3', 0):,}）")
            print(f"            末[{last['version']}] 合计={last['hp']:,}"
                  f"（{last.get('t1', 0):,} / {last.get('t2', 0):,} / {last.get('t3', 0):,}）")
        else:
            first = d[0]
            last = d[-1]
            print(f"{mode['name']}: {len(d)}版本  首[{first['version']}] HP={first['hp']:,}")
            print(f"            末[{last['version']}] HP={last['hp']:,}  (膨胀 {last['hp']/first['hp']:.2f}x)")


if __name__ == "__main__":
    main()
