"""回報到 Discord。

通知是加分不是關鍵路徑：任何失敗都不能讓 runner crash。

頻道／token 由 config.env 控制（DISCORD_NOTIFY_CHANNEL、DISCORD_NOTIFY_TOKEN）。
token 沒設就整個跳過，不影響 runner。

這個模組被 runner.py import，所以 CFG 與 log() 從 runner.py 拿。
"""
import json
import os
import subprocess

API = "https://discord.com/api/v10"


def _cfg(key):
    """config.env 的值優先，沒有再看環境變數。"""
    import runner
    return runner.CFG.get(key, "") or runner.os.environ.get(key, "")


def _api(method, path, payload=None, token=None):
    """呼叫 Discord REST API，回傳 (http_code, body_text)。"""
    import runner
    token = token or _cfg("DISCORD_NOTIFY_TOKEN")
    if not token:
        return 0, "沒有 token"
    cmd = ["curl", "-s", "-o", "-", "-w", "\n%{http_code}", "-X", method, f"{API}{path}",
           "-H", f"Authorization: Bot {token}"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(payload)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception as e:
        return 0, str(e)
    out = p.stdout or ""
    if "\n" not in out:
        return 0, out
    body, code = out.rsplit("\n", 1)
    try:
        return int(code.strip()), body
    except ValueError:
        return 0, body


def open_thread(title, channel=None, token=None):
    """在頻道開一個討論串，回傳 thread_id（失敗回 None）。"""
    import runner
    channel = channel or _cfg("DISCORD_NOTIFY_CHANNEL")
    code, body = _api("POST", f"/channels/{channel}/threads", {"name": title[:95]}, token)
    try:
        data = json.loads(body)
    except Exception:
        data = {}
    if code in (200, 201) and data.get("id"):
        runner.log(f"Discord 討論串已開：{title[:60]}（thread {data['id']}）")
        return data["id"]
    runner.log(f"Discord 討論串開啟失敗 HTTP {code}：{body[:120]}")
    return None


def notify(text, channel=None, token=None):
    """把一段文字貼到 Discord。失敗只記錄，不拋例外。"""
    import runner
    try:
        channel = channel or _cfg("DISCORD_NOTIFY_CHANNEL")
        token = token or _cfg("DISCORD_NOTIFY_TOKEN")
        if not channel or not token:
            runner.log("Discord 通知略過：沒有設定頻道或 token")
            return False
        payload = json.dumps({"content": text[:1900]})
        # curl 在這台機器的 proxy 環境下比 urllib 穩（Muse CONNECTOR.md 記錄過）
        p = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "-X", "POST", f"{API}/channels/{channel}/messages",
             "-H", f"Authorization: Bot {token}",
             "-H", "Content-Type: application/json",
             "-d", payload],
            capture_output=True, text=True, timeout=20)
        code = (p.stdout or "").strip()
        if code.startswith("2"):
            runner.log(f"Discord 通知已送出：{text[:60]}")
            return True
        runner.log(f"Discord 通知失敗 HTTP {code}：{text[:60]}")
        return False
    except Exception as e:  # 通知失敗絕不能讓 runner 掛掉
        runner.log(f"Discord 通知例外（已忽略）：{e}")
        return False


def notify_thread(text, thread_id):
    """把文字貼到某個討論串。失敗只記錄。

    為什麼沒有 thread_id 時不退回頻道：退回頻道會讓每張卡的進度都混在主頻道，
    Sammy 在 3mi-dev 看到的是一坨雜訊，而不是每張卡各自的討論串。
    拿不到 thread_id 應該是「沒有討論串」而不是「貼到別的地方」。
    """
    import runner
    if not thread_id:
        runner.log(f"Discord 討論串訊息略過（沒有討論串 ID）：{text[:60]}")
        return False
    code, body = _api("POST", f"/channels/{thread_id}/messages", {"content": text[:1900]})
    if code in (200, 201):
        runner.log(f"Discord 討論串訊息已送出：{text[:60]}")
        return True
    runner.log(f"Discord 討論串訊息失敗 HTTP {code}：{body[:120]}")
    return False


def upload_images(files, thread_id, text=""):
    """把圖片直接上傳到 Discord 討論串。

    為什麼不用 GitHub raw URL：Sammy 的 repo 是 private，
    無 token 的 raw.githubusercontent.com 對 private repo 一律 404，
    所以 PR 裡的圖 GitHub 自己看得到，Discord 裡看不到。
    直接上傳到 Discord 才看得到。

    用法：files = ["a.png", "b.png"]
    """
    import runner
    if not thread_id or not files:
        return False
    token = _cfg("DISCORD_NOTIFY_TOKEN")
    if not token:
        runner.log("Discord 上傳略過：沒有 token")
        return False
    payload = json.dumps({"content": text[:1900]}) if text else json.dumps({})
    cmd = ["curl", "-s", "-o", "-", "-w", "\n%{http_code}", "-X", "POST",
           f"{API}/channels/{thread_id}/messages",
           "-H", f"Authorization: Bot {token}",
           "-F", f"payload_json={payload};type=application/json"]
    for i, f in enumerate(files):
        if not os.path.exists(f):
            runner.log(f"Discord 上傳略過：找不到檔案 {f}")
            continue
        cmd += ["-F", f"files[{i}]=@{f}"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as e:
        runner.log(f"Discord 上傳例外（已忽略）：{e}")
        return False
    out = p.stdout or ""
    if "\n" not in out:
        runner.log(f"Discord 上傳失敗：{out[:120]}")
        return False
    body, code = out.rsplit("\n", 1)
    try:
        code = int(code.strip())
    except ValueError:
        code = 0
    if code in (200, 201):
        try:
            n = len(json.loads(body).get("attachments", []))
        except Exception:
            n = 0
        runner.log(f"Discord 圖片已上傳（{n} 張）到 thread {thread_id}")
        return True
    runner.log(f"Discord 上傳失敗 HTTP {code}：{body[:150]}")
    return False

