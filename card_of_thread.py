#!/usr/bin/env python3
"""查一個 Discord 討論串對應到哪張 Linear 卡。

為什麼需要這個工具：Hermes 在 Discord 裡回話時，唯一知道的是「我在哪個討論串」。
要動某張卡的東西（開 PR、改 Linear、併 PR）之前，必須先確認這個討論串
對應哪張卡 —— 否則就會出現「人在 460 的討論串裡，卻把 459 的 PR 合了」這種錯。

用法：
    python3 card_of_thread.py 1580568736052809891
    python3 card_of_thread.py --list
    python3 card_of_thread.py --list-by-repo

回傳：卡號（或空），exit code 0 = 找得到，1 = 找不到。
"""
import json
import sys
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"


def load_all():
    """讀回所有 app 的 thread 對應表：{app_key: {card_id: thread_id}}。"""
    out = {}
    for f in sorted(STATE.glob("*.threads.json")):
        app_key = f.name.replace(".threads.json", "")
        try:
            out[app_key] = json.loads(f.read_text()) or {}
        except Exception:
            out[app_key] = {}
    return out


def card_of_thread(thread_id):
    """反查：thread_id → card_id。找不到回 None。"""
    thread_id = str(thread_id).strip()
    for app_key, mapping in load_all().items():
        for card_id, tid in mapping.items():
            if str(tid) == thread_id:
                return app_key, card_id
    return None, None


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    if args[0] == "--list":
        for app_key, mapping in load_all().items():
            for card_id, tid in mapping.items():
                print(f"{app_key}\t{card_id}\t{tid}")
        return 0
    if args[0] == "--list-by-repo":
        # 依 repo 分組，方便看「這台機器現在管哪幾個專案、每個專案有幾張卡」
        for app_key, mapping in load_all().items():
            print(f"{app_key}: {len(mapping)} 張卡")
            for card_id, tid in mapping.items():
                print(f"    {card_id}  →  {tid}")
        return 0
    app_key, card_id = card_of_thread(args[0])
    if not card_id:
        print(f"查無此討論串：{args[0]}", file=sys.stderr)
        return 1
    print(card_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
