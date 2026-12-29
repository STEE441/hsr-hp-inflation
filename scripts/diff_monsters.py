#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""列出「当前工作区数据」相对某个 git 版本，怪物血量（本体/各阶段/贪饕）发生了哪些变化。

用途：用户回来提改进时，先跑这个脚本，把 nanoka 这段时间改过的怪物列给用户确认：
哪些改动可以采纳、哪些要加补丁（PHASE_OVERRIDE / overrides.json）。

用法：
    python scripts/diff_monsters.py                # 对比 origin/main（已发布版本）
    python scripts/diff_monsters.py HEAD~1         # 对比任意 git ref
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DETAIL_DIR = os.path.join(ROOT, "data", "details")
MODES = {
    "chaosMemory": "混沌回忆",
    "apocalypticShadow": "末日幻影",
    "pureFiction": "虚构叙事",
    "divergentArbitration": "异相仲裁",
    "odyssey": "我见奇旅",
}


def flatten(doc, mode):
    out = {}
    for sid, season in (doc.get("versions") or {}).items():
        conts = season.get("groups") or season.get("lanes") or []
        for gi, cont in enumerate(conts):
            for ui, unit in enumerate(cont.get("units") or [cont]):
                for wi, wave in enumerate(unit.get("waves") or []):
                    for mi, m in enumerate(wave.get("monsters") or []):
                        out[(sid, gi, ui, wi, mi)] = {
                            "season": season.get("name") or sid,
                            "where": f"{cont.get('label', '')} / {unit.get('label', '')} / {wave.get('label', '')}".strip(" /"),
                            "id": m.get("id"), "name": m.get("name"),
                            "hp": m.get("hp"), "phaseHp": m.get("phaseHp"),
                            "invHp": m.get("invHp"), "count": m.get("count"),
                        }
    return out


def git_json(ref, path):
    raw = subprocess.run(["git", "-C", ROOT, "show", f"{ref}:{path}"],
                         capture_output=True)
    return json.loads(raw.stdout.decode("utf-8")) if raw.returncode == 0 and raw.stdout else {}


def main():
    ref = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    total = 0
    for mode, cn in MODES.items():
        path = f"data/details/{mode}.json"
        old = flatten(git_json(ref, path), mode)
        cur_path = os.path.join(DETAIL_DIR, f"{mode}.json")
        if not os.path.exists(cur_path):
            continue
        new = flatten(json.load(open(cur_path, encoding="utf-8")), mode)
        for k in sorted(set(old) | set(new)):
            a, b = old.get(k), new.get(k)
            if a == b:
                continue
            total += 1
            nm = (b or a)["name"]
            print(f"[{cn}] {(b or a)['season']} · {(b or a)['where']} · {nm}({(b or a)['id']})")
            if not a:
                print(f"    新增：hp {b['hp']:,}  阶段 {b.get('phaseHp')}")
            elif not b:
                print(f"    移除：原 hp {a['hp']:,}  阶段 {a.get('phaseHp')}")
            else:
                if a["hp"] != b["hp"]:
                    d = b["hp"] - a["hp"]
                    print(f"    本体血量  {a['hp']:,} → {b['hp']:,}  ({d:+,})")
                if a.get("phaseHp") != b.get("phaseHp"):
                    print(f"    阶段血量  {a.get('phaseHp')} → {b.get('phaseHp')}")
                if a.get("invHp") != b.get("invHp"):
                    print(f"    贪饕条    {a.get('invHp')} → {b.get('invHp')}")
    print(f"\n共 {total} 处与 {ref} 不同。" if total else f"\n与 {ref} 相比：怪物血量没有任何变化。")


if __name__ == "__main__":
    main()
