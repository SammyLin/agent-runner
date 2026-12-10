"""驗證 runner 對 codex 輸出的 RESULT 判定。

背景（2026-12-10 OTT-459 實測）：
codex 的輸出會回顯 prompt 裡的教學文字，其中就寫著「以 `RESULT: blocked` 收尾」。
原本用全文比對 `"result: blocked" in low`，那行教學文字會被誤觸，
明明開了 PR 卻被判成 blocked、卡片被標「卡住」退回 Todo。

修法：只看真正的那一行 RESULT（以 RESULT: 開頭的行，取最後一行）。

跑：python3 tests/test_result_judge.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def judge(raw):
    """跟 runner.py 裡的判定邏輯一致。"""
    result_lines = [ln.strip().lower() for ln in (raw or "").splitlines()
                    if ln.strip().lower().startswith("result:")]
    last = result_lines[-1] if result_lines else ""
    blocked = last.startswith("result: blocked")
    failed = raw is None or last.startswith("result: failed")
    if last.startswith("result: pr"):
        blocked = False
    return ("blocked" if blocked else "failed" if failed else "pr"), last


def main():
    logs = Path(__file__).resolve().parent.parent / "logs"
    cases = []

    # 真實輸出：prompt 回顯教學文字，最後 RESULT: pr
    for name, mid in (("OTT-460", "20261210-211953"), ("OTT-459", "20261210-213302")):
        f = logs / f"{mid}-work-costco-codex.txt"
        if f.exists():
            cases.append((f"{name} 真實輸出", f.read_text(), "pr"))

    # 教學文字 + 真的 blocked
    teach = ("3. 需求不清楚 → 然後以 `RESULT: blocked` 收尾。\n"
             "…\nRESULT: blocked OTT-460 待 Sammy 確認彈窗的價格通路\n")
    cases.append(("教學文字 + 真的 blocked", teach, "blocked"))

    # 教學文字 + 真的 failed
    cases.append(("教學文字 + 真的 failed",
                  teach.replace("blocked", "failed"), "failed"))

    # 真的 pr（乾淨輸出）
    cases.append(("乾淨 pr", "…\nRESULT: pr OTT-459 已開 PR #209\n", "pr"))

    # 沒有 RESULT 行
    cases.append(("沒有 RESULT 行", "就這樣結束了\n", "pr"))

    ok = True
    for name, raw, want in cases:
        got, last = judge(raw)
        mark = "✅" if got == want else "❌"
        if got != want:
            ok = False
        print(f"{mark} {name} → {got}（預期 {want}）｜最後 RESULT 行：{last[:50]}")

    print("\n全部通過 ✅" if ok else "\n有失敗 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
