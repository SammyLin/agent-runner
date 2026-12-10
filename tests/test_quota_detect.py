"""驗證 Claude 額度用完的判定。

背景（2026-12-10）：
Sammy 要求「第一順位 Claude Code，額度不夠就跳 Codex」。
額度用完不是失敗，是換人做，所以要偵測得到。

踩過的坑：寬鬆比對會誤判。輸出裡只要出現「rate limit」三個字就觸發，
但 agent 寫程式碼時常提到 rate limiter，或 prompt 裡有說明文字，
於是每次都白跑一次 Codex。判定要嚴。

跑：python3 tests/test_quota_detect.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import runner  # noqa: E402

CASES = [
    # (輸出, 預期是不是額度用完)
    ("Claude usage limit reached. Please try again later.", True),
    ("Claude usage limit reached", True),
    ("Limit reached · Claude usage limit", True),
    ("Your credit balance is too low to access the Anthropic API", True),
    ("HTTP 429 Too Many Requests", True),
    ("rate limit exceeded", True),
    ("You have exceeded your quota", True),
    ("insufficient_quota: 429", True),
    # 這些都「不該」被判成額度用完
    ("RESULT: pr OTT-460 已開 PR #208", False),
    ("normal output about rate limiter in code", False),
    ("Implement rate limiting in the API", False),
    ("quota 查詢用戶配額的 API", False),
    ("", False),
]


def main():
    ok = True
    for raw, want in CASES:
        got = runner._claude_quota_exhausted(raw)
        mark = "✅" if got == want else "❌"
        if got != want:
            ok = False
        print(f"{mark} {raw[:52]!r} → {got}（預期 {want}）")
    print("\n全部通過 ✅" if ok else "\n有失敗 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
