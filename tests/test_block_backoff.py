"""驗證 blocked 熱迴圈防護。

背景（2026-12-10）：
blocked 現在退回 Todo（不標「待審」才不會被略過卡死），但那代表下一輪 tick
會再接一次、再跑一次 codex、又被擋 → 每 20 分鐘燒一次 codex 的熱迴圈。

解法：記每張卡被擋的次數，連續被擋到 max_tries 次就跳過，退避 hours 小時。

跑：python3 tests/test_block_backoff.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import runner  # noqa: E402


def main():
    tmp = Path(tempfile.mkdtemp(prefix="blocktest-"))
    orig_state = runner.STATE
    runner.STATE = tmp
    app = {"key": "testapp", "name": "測試 App"}
    try:
        # 1. 沒被擋過 → 不跳過
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert not skip and tries == 0, (skip, tries)
        print("✅ 沒被擋過 → 不跳過")

        # 2. 記 1 次 → 還是不跳過
        runner.save_block_state(app, {"OTT-999": {"tries": 1, "at": "2026-12-10T21:00:00"}})
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert not skip and tries == 1, (skip, tries)
        print("✅ 被擋 1 次 → 還是不跳過")

        # 3. 記 3 次 → 跳過
        runner.save_block_state(app, {"OTT-999": {"tries": 3, "at": "2026-12-10T21:00:00"}})
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert skip and tries == 3, (skip, tries)
        print("✅ 被擋 3 次 → 跳過（退避中）")

        # 4. 3 次但很久以前 → 不跳過（過了退避期可以再試）
        runner.save_block_state(app, {"OTT-999": {"tries": 3, "at": "2020-01-01T00:00:00"}})
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert not skip and tries == 3, (skip, tries)
        print("✅ 被擋 3 次但已過退避期 → 不跳過")

        # 5. 成功後清掉計數 → 不跳過
        runner.save_block_state(app, {"OTT-999": {"tries": 5, "at": "2026-12-10T21:00:00"}})
        bs = runner.load_block_state(app)
        bs.pop("OTT-999", None)
        runner.save_block_state(app, bs)
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert not skip and tries == 0, (skip, tries)
        print("✅ 成功後清掉計數 → 不跳過")

        # 6. 壞掉的時間格式不應該讓 runner 爆掉
        runner.save_block_state(app, {"OTT-999": {"tries": 9, "at": "不是時間"}})
        skip, tries, at = runner.block_backoff_hit(app, "OTT-999")
        assert not skip, skip
        print("✅ 壞掉的時間格式 → 安全跳過（不跳過重試）")

        print("\n全部通過 ✅")
        return 0
    finally:
        runner.STATE = orig_state
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
