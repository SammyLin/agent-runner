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


def create_poll(text, options, channel, duration_hours=72, token=None, question=None):
    """在頻道開一則投票（Discord 原生 poll = 對話框裡的按鈕）。

    為什麼用 poll 而不是 message component 按鈕：
    - component 按鈕的點擊是 INTERACTION 事件，必須有一個活著的 gateway 連線
      去接（Discord 也需要設定 Interactions Endpoint URL）。
      runner 是每 20 分鐘跑一次的無狀態腳本，沒有 gateway；
      而「普烏」這隻 bot 的 gateway 連線已經被 Hermes 佔著，
      runner 再開一條會互踢（同 token 只能一個 IDENTIFY）。
    - poll 的票可以直接用 REST 讀回來（GET /polls/<msg>/answers/<n>），
      runner 下一輪 tick 就讀得到，不需要任何常駐連線。

    回傳 (message_id, answer_ids)；失敗回 (None, None)。
    """
    import runner
    channel = channel or _cfg("DISCORD_NOTIFY_CHANNEL")
    if not channel or not options:
        return None, None
    answers = []
    for opt in options[:10]:
        answers.append({"text": opt, "poll_media": {"text": opt}})
    payload = {
        "content": text,
        "poll": {
            "question": {"text": (question or (text or "").split("\n")[0])[:300]},
            "answers": answers,
            "duration": int(duration_hours),
            "allow_multiselect": False,
        },
    }
    code, body = _api("POST", f"/channels/{channel}/messages", payload, token)
    try:
        data = json.loads(body)
    except Exception:
        data = {}
    if code in (200, 201) and data.get("id"):
        ids = {}
        for a in ((data.get("poll") or {}).get("answers") or []):
            if a.get("answer_id") is not None:
                ids[str(a["answer_id"])] = (a.get("poll_media") or {}).get("text") or ""
        runner.log(f"Discord 投票已建立（{len(ids)} 個選項，message {data['id']}）")
        return data["id"], ids
    runner.log(f"Discord 投票建立失敗 HTTP {code}：{body[:150]}")
    return None, None


def find_poll_messages(channel, token=None, limit=30):
    """找出頻道裡所有的投票訊息：回傳 [(message_id, {answer_id: 選項文字})]。"""
    import runner
    channel = channel or _cfg("DISCORD_NOTIFY_CHANNEL")
    code, body = _api("GET", f"/channels/{channel}/messages?limit={limit}", None, token)
    try:
        msgs = json.loads(body)
    except Exception:
        msgs = []
    if not isinstance(msgs, list):
        return []
    out = []
    for m in msgs:
        poll = m.get("poll") or {}
        if not poll.get("answers"):
            continue
        ids = {}
        for a in poll.get("answers") or []:
            if a.get("answer_id") is not None:
                ids[str(a["answer_id"])] = (a.get("poll_media") or {}).get("text") or ""
        out.append((m.get("id"), ids))
    return out


def poll_votes(message_id, answer_ids, channel, token=None):
    """讀某則投票的票：回傳 {選項文字: [投票者 user id]}。

    只回傳投票者清單，runner 端再篩「是不是負責人投的」。
    """
    import runner
    channel = channel or _cfg("DISCORD_NOTIFY_CHANNEL")
    out = {}
    for aid, label in (answer_ids or {}).items():
        code, body = _api(
            "GET",
            f"/channels/{channel}/polls/{message_id}/answers/{aid}",
            None, token)
        try:
            data = json.loads(body)
        except Exception:
            data = {}
        voters = []
        for u in (data.get("users") or []):
            uid = u.get("id") if isinstance(u, dict) else u
            if uid:
                voters.append(str(uid))
        out[label] = voters
    return out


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

    回傳訊息 id（成功）或 None——上傳截圖時要 reply 到這則訊息，
    這樣「完成」與截圖合成一個通知，不會響兩次。

    為什麼沒有 thread_id 時不退回頻道：退回頻道會讓每張卡的進度都混在主頻道，
    Sammy 在 3mi-dev 看到的是一坨雜訊，而不是每張卡各自的討論串。
    拿不到 thread_id 應該是「沒有討論串」而不是「貼到別的地方」。
    """
    import runner
    if not thread_id:
        runner.log(f"Discord 討論串訊息略過（沒有討論串 ID）：{text[:60]}")
        return None
    code, body = _api("POST", f"/channels/{thread_id}/messages", {"content": text[:1900]})
    if code in (200, 201):
        runner.log(f"Discord 討論串訊息已送出：{text[:60]}")
        try:
            return json.loads(body).get("id")
        except Exception:
            return None
    runner.log(f"Discord 討論串訊息失敗 HTTP {code}：{body[:120]}")
    return None


def thread_has_marker(thread_id, marker, limit=50):
    """討論串裡是否已經有含 marker 的訊息。

    為什麼需要：runner 改版前已經問過的卡，state 檔是新的、沒有記錄，
    改版後第一次 tick 會再問一次 → 同一個串裡出現兩段一樣的「⏸️ 我先不動」。
    先看串裡有沒有問過，才決定要不要重發。
    """
    import runner
    if not thread_id or not marker:
        return False
    code, body = _api("GET", f"/channels/{thread_id}/messages?limit={int(limit)}")
    if code != 200:
        return False
    try:
        msgs = json.loads(body)
    except Exception:
        return False
    if not isinstance(msgs, list):
        return False
    return any(marker in (m.get("content") or "") for m in msgs)


def latest_thread_reply(thread_id, marker, limit=50):
    """找出討論串裡，負責人在 marker 訊息之後的回覆。

    為什麼需要：runner 在卡上遇到「要負責人先決定」的關卡時會停，
    在討論串問「你回覆要怎麼做，我再接著做」。但 runner 原本只看
    Linear 留言，看不到 Discord 的回覆 → 那張卡就永遠是死路。
    這裡把「marker 訊息之後、不是 bot 發的訊息」找出來，
    讓 runner 知道有人已經拍板了，可以接著做。

    回傳 (回覆文字, 送出時間) 或 (None, None)。
    """
    import runner
    if not thread_id or not marker:
        return None, None
    code, body = _api("GET", f"/channels/{thread_id}/messages?limit={int(limit)}")
    if code != 200:
        runner.log(f"讀討論串訊息失敗 HTTP {code}：{body[:120]}")
        return None, None
    try:
        msgs = json.loads(body)
    except Exception:
        return None, None
    if not isinstance(msgs, list):
        return None, None
    # Discord 由新到舊：msgs[0] 是最新的。
    # marker 訊息之後的回覆＝比 marker 還新＝index 比較小。
    # 所以要在 msgs[:marker_idx] 裡面，由新往舊找第一則非 bot 的訊息。
    marker_idx = None
    for i, m in enumerate(msgs):
        if marker in (m.get("content") or ""):
            marker_idx = i
            break
    if marker_idx is None:
        return None, None
    for m in msgs[:marker_idx]:
        author = m.get("author") or {}
        if author.get("bot"):
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        return content, m.get("timestamp") or ""
    return None, None


def upload_images(files, thread_id, text="", reply_to=None):
    """把圖片直接上傳到 Discord 討論串。

    為什麼不用 GitHub raw URL：Sammy 的 repo 是 private，
    無 token 的 raw.githubusercontent.com 對 private repo 一律 404，
    所以 PR 裡的圖 GitHub 自己看得到，Discord 裡看不到。
    直接上傳到 Discord 才看得到。

    用法：files = ["a.png", "b.png"]，可選 reply_to=<message id> 讓圖接在某則回報下面。
    """
    import runner
    if not thread_id or not files:
        return False
    token = _cfg("DISCORD_NOTIFY_TOKEN")
    if not token:
        runner.log("Discord 上傳略過：沒有 token")
        return False
    body_payload = {}
    if text:
        body_payload["content"] = text[:1900]
    if reply_to:
        body_payload["message_reference"] = {"message_id": str(reply_to)}
    payload = json.dumps(body_payload) if body_payload else json.dumps({})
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

