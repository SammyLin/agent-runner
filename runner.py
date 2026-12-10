#!/usr/bin/env python3
"""Linear 卡 → Claude 做 → PR；每天自動發版。

  runner.py tick                      每 20 分鐘：接新卡、處理 PR／卡片回饋、合併後收尾
  runner.py release                   每小時：過了 RELEASE_HOUR 且今天還沒發，就檢查 main 有沒有新東西要發
  runner.py status                    印出目前狀態
  runner.py prompt <範本> <app_key>   印出組好的提示詞（檢查設定用，不會執行）

個人設定都在本機、不進 git：config.env、apps.json、prompts.local/（同名檔會蓋過 prompts/）。
範例見 config.example.env、apps.example.json。
"""
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import subprocess
import threading
import time
import sys
from pathlib import Path

from notify import notify_thread
import importlib
notify_mod = importlib.import_module("notify")

HOME = Path(__file__).resolve().parent
STATE = HOME / "state"
LOGS = HOME / "logs"


def load_config():
    path = HOME / "config.env"
    if not path.exists():
        sys.exit(f"找不到 {path}，請從 config.example.env 複製一份再改")
    cfg = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def load_apps():
    path = HOME / "apps.json"
    if not path.exists():
        sys.exit(f"找不到 {path}，請從 apps.example.json 複製一份再改")
    apps = json.loads(path.read_text())
    for key, app in apps.items():
        app["key"] = key
    return apps


CFG = load_config()
APPS = load_apps()
# 在這個目錄跑 claude，才會讀到同一份 CLAUDE.md 和記憶
WORKSPACE = os.path.expanduser(CFG.get("WORKSPACE", "~"))
# 自己的版本號 PR 不算「新東西」，不會為了它再發一次版
RELEASE_SKIP = re.compile(CFG.get("RELEASE_SKIP_PATTERN", r"/release-|版本號"))


def log(msg):
    LOGS.mkdir(exist_ok=True)
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOGS / f"{dt.date.today()}.log", "a") as f:
        f.write(line + "\n")


def _thread_file(app):
    return STATE / f"{app['key']}.threads.json"


def thread_for(app, card_id):
    """查這張卡之前開過的 Discord 討論串，沒有回 None。"""
    f = _thread_file(app)
    if not f.exists():
        return None
    try:
        return (json.loads(f.read_text()) or {}).get(card_id)
    except Exception:
        return None


def card_of_pr(pr_number, app=None):
    """反查某個 PR 是哪張卡的。查不到回 None。

    為什麼需要：手動合併 PR 的時候（人或 agent 在對話裡直接下指令），
    最容易出錯的就是把別張卡的 PR 合進來。
    合併前先用這個反查，確認 PR 標題/分支對應的卡，
    再確認那張卡的討論串是不是就是自己所在的那個。
    """
    try:
        out = subprocess.run(["gh", "pr", "view", str(pr_number), "--json", "title,headRefName,body"],
                             capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out)
    except Exception:
        return None
    blob = " ".join([data.get("title") or "", data.get("headRefName") or "", data.get("body") or ""])
    m = re.search(r"OTT-\d+", blob, flags=re.I)
    return m.group(0).upper() if m else None


def thread_card_id(thread_id):
    """反查這個討論串是哪張卡的。查不到回 None。

    為什麼需要反查：討論串→卡號的對應只有一個方向存（card → thread），
    但開工前要確認「我現在這個討論串是不是這張卡的」，
    方向相反，所以要反查。查不到代表這是還沒綁卡的討論串。
    """
    f = STATE / "all.threads.json"
    if not f.exists():
        return None
    try:
        return (json.loads(f.read_text()) or {}).get(str(thread_id))
    except Exception:
        return None


def remember_thread(app, card_id, thread_id):
    """記住這張卡對應的 Discord 討論串，下次 tick 直接回同一個串。"""
    f = _thread_file(app)
    f.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(f.read_text()) if f.exists() else {}
    except Exception:
        data = {}
    data[card_id] = thread_id
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    # 反向表：thread → card。開工前要確認「我這個討論串是哪張卡的」，
    # 方向相反所以要另存一份。
    rev_file = STATE / "all.threads.json"
    try:
        rev = json.loads(rev_file.read_text()) if rev_file.exists() else {}
    except Exception:
        rev = {}
    rev[str(thread_id)] = card_id
    rev_file.write_text(json.dumps(rev, ensure_ascii=False, indent=2))


def _claude_credential_ready(env, timeout=90):
    """Claude Code 現在能不能真的跑。

    為什麼不用 env 變數：CLAUDE_CODE_OAUTH_TOKEN 是**短效 access token**
    （實測有效約 20 分鐘），放在 env 裡會過期，而且會**擋住 CLI 自動 refresh**
    ——CLI 只會拿 env 裡那個死掉的 token，於是 401 token_revoked。
    正確做法是**把 env 變數拿掉**，讓 CLI 走 ~/.claude/.credentials.json，
    那裡有 accessToken + refreshToken，CLI 會自己換新。

    但 credentials.json 也可能是舊的（實測 12/8 那份就過期了，
    而 `claude auth status` 還說 loggedIn: true）。所以實際跑一次最小 prompt
    來確認，不靠猜。

    回傳 (能不能用, 失敗原因)
    """
    # 拿掉短效 token 讓 CLI 走 credentials.json
    env = {k: v for k, v in env.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
    try:
        p = subprocess.run(["claude", "-p", "--permission-mode", "bypassPermissions",
                            "--output-format", "text", "回 OK 兩個字"],
                           capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "claude -p 逾時"
    except Exception as e:
        return False, f"claude -p 失敗：{e}"
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    if p.returncode == 0 and out:
        return True, ""
    blob = (out + " " + err).lower()
    if "revoked" in blob or "authenticat" in blob:
        return False, "憑證無效（token revoked），需要重新登入"
    return False, (err or out)[:120]


def _claude_quota_exhausted(raw):
    """這段輸出是不是「Claude 額度用完了」。

    額度用完要換別的 agent（Codex）繼續做，不能當成失敗。

    判定要嚴，不要用寬鬆的子字串：
    寬鬆比對會誤判 —— 輸出裡只要出現「rate limit」三個字（例如 agent 在寫
    程式碼時提到 rate limiter，或 prompt 裡的說明文字）就會被當成額度用完，
    於是每次都白跑一次 Codex。實測「normal output about rate limiter in code」
    就会被寬鬆比對誤觸。
    所以改成要求明確的額度用盡措辭。
    """
    blob = (raw or "").lower()
    hits = (
        "usage limit reached",
        "limit reached",           # Claude Code 的額度訊息
        "you have exceeded your quota",
        "exceeded your quota",
        "insufficient_quota",
        "credit balance is too low",
        "too many requests",       # 429
        "429 too many",
        "rate limit exceeded",     # 要整句，不是單獨三個字
        "quota exceeded",
    )
    return any(h in blob for h in hits)


def run_env():
    """launchd 不讀 shell 設定檔：SECRET_ENV_FILE 有設就 source 它，讓 claude、gh、建置工具拿得到金鑰。"""
    env = dict(os.environ)
    secret_file = CFG.get("SECRET_ENV_FILE", "")
    if secret_file:
        out = subprocess.run(["zsh", "-c", f'source "{os.path.expanduser(secret_file)}" >/dev/null 2>&1; env -0'],
                             capture_output=True, text=True).stdout
        for item in out.split("\0"):
            if "=" in item:
                k, v = item.split("=", 1)
                env[k] = v
    extra = [os.path.expanduser(p) for p in CFG.get("EXTRA_PATH", "").split(":") if p]
    env["PATH"] = ":".join(extra + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                                    "/usr/sbin", "/sbin", str(Path.home() / ".local/bin")])
    # CLAUDE_CODE_OAUTH_TOKEN 是短效 access token（實測約 20 分鐘就過期），
    # 放在 env 裡會過期，而且會擋住 CLI 自動 refresh（CLI 只拿 env 那個死掉的
    # token → 401 token_revoked）。拿掉它，讓 CLI 走 ~/.claude/.credentials.json，
    # 那裡有 refreshToken，CLI 會自己換新。
    # credentials.json 也要是新的：實測 12/8 那份就過期了，而
    # `claude auth status` 還說 loggedIn: true —— 不能靠它判斷。
    if env.pop("CLAUDE_CODE_OAUTH_TOKEN", None):
        log("已移除短效環境變數 CLAUDE_CODE_OAUTH_TOKEN，改用本機憑證（含 refresh token）")
    return env


def lock_or_exit(name="run"):
    STATE.mkdir(exist_ok=True)
    f = open(STATE / f"{name}.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("上一輪還在跑，跳過")
        sys.exit(0)
    return f


def app_vars(app):
    """App 專屬的說明（建置、截圖、發版步驟、發版授權），沒寫就用通用說法。"""
    public = {k: v for k, v in app.items() if k not in ("work_notes", "release_steps", "release_rules")}
    return {
        "APP": json.dumps(public, ensure_ascii=False),
        "APP_KEY": app["key"],
        "REPO_DIR": app["repo_dir"],
        "WORKTREE_PREFIX": app["worktree_prefix"],
        "RELEASE_CARD": app.get("release_card", ""),
        "APP_WORK_NOTES": app.get("work_notes", "照 repo 的 CLAUDE.md 和慣例建置、測試。"),
        "APP_RELEASE_STEPS": app.get("release_steps", "照 repo 的 CLAUDE.md 和記憶裡的 release 步驟打包、上傳。"),
        "APP_RELEASE_RULES": app.get("release_rules", "- **一定要問：** 任何會讓正式使用者看到的動作（送審、正式版、正式環境部署、資料庫 migration）。"),
    }


def fill(template, **kw):
    local = HOME / "prompts.local" / template
    text = (local if local.exists() else HOME / "prompts" / template).read_text()
    base = {"RUNNER_DIR": str(HOME), "WORKSPACE": WORKSPACE, "OWNER_NAME": CFG.get("OWNER_NAME", "負責人")}
    for k, v in {**CFG, **base, **kw}.items():
        text = text.replace("{{" + k + "}}", str(v))
    left = sorted(set(re.findall(r"\{\{([A-Z_]+)\}\}", text)))
    if left:
        log(f"提示詞 {template} 還有沒填的變數：{', '.join(left)}")
    return text


def linear_cmd(args, timeout=60):
    """跑 linear CLI，回傳 (ok, 輸出)。"""
    try:
        p = subprocess.run(["linear", *args], capture_output=True, text=True,
                           env=run_env(), timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "逾時"
    except Exception as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout or "") + (p.stderr or "")


def linear_set_state(card_id, state):
    """把 Linear 卡改成某個狀態（走 API，要 state id 不是名稱）。

    為什麼不用 CLI：CLI 要 name 轉 id 的步驟容易踩到，而且拿不到回饋細節。
    GraphQL 直接查 states 拿 id 再 issueUpdate，錯了會回明確錯誤。
    """
    if not card_id:
        return False
    tid = linear_team_id()
    r = linear_api(f"""query {{ team(id:"{tid}"){{ states{{ nodes{{ id name }} }} }} }}""")
    data = r.get("data") or {}
    nodes = ((data.get("team") or {}).get("states") or {}).get("nodes", []) if isinstance(data, dict) else []
    by_name = {n["name"]: n["id"] for n in nodes}
    sid = by_name.get(state)
    if not sid:
        log(f"  ⚠️ 找不到狀態 {state}（現有：{sorted(by_name)}）")
        return False
    u = linear_api(
        """mutation($id:String!,$sid:String!){ issueUpdate(id:$id,input:{stateId:$sid}){success} }""",
        {"id": card_id, "sid": sid})
    ud = u.get("data") or {}
    upd = (ud.get("issueUpdate") or {}) if isinstance(ud, dict) else {}
    ok = bool(upd.get("success"))
    log(f"  Linear {card_id} → {state}：{'OK' if ok else str(u.get('errors'))[:150]}")
    return ok


def linear_comment(card_id, body):
    """在 Linear 卡上留言。"""
    ok, out = linear_cmd(["issue", "comment", card_id, "--body", body])
    log(f"  Linear {card_id} 留言：{'OK' if ok else out.strip()[:120]}")
    return ok


def linear_api(query, variables=None):
    """直接打 Linear GraphQL。

    linear CLI 只能改 state／comment，改不了既有卡的標籤，
    所以標籤走 API。
    """
    import urllib.request
    import urllib.error
    key = ""
    try:
        for line in (HOME.parent / ".linear").read_text().splitlines():
            if line.startswith("api_key="):
                key = line.split("=", 1)[1].strip()
    except Exception:
        pass
    if not key:
        return {"errors": [{"message": "找不到 Linear API key"}]}
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        "https://api.linear.app/graphql", data=body,
        headers={"Content-Type": "application/json", "Authorization": key})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:800]
        return {"errors": [{"message": f"HTTP {e.code}", "detail": detail}]}
    except Exception as e:
        return {"errors": [{"message": str(e)}]}


def linear_labels(card_id, add=None, remove=None):
    """增減 Linear 標籤（走 API，CLI 沒這個功能）。用名稱，自動查 id。"""
    add, remove = add or [], remove or []
    if not add and not remove:
        return True
    lr = linear_api("query{ issueLabels(first:100){nodes{id name} } }")
    ldata = lr.get("data") or {}
    nodes = (ldata.get("issueLabels") or {}).get("nodes", []) if isinstance(ldata, dict) else []
    by_name = {n["name"]: n["id"] for n in nodes}
    add_ids = [by_name[n] for n in add if n in by_name]
    rm_ids = [by_name[n] for n in remove if n in by_name]
    missing = [n for n in list(add) + list(remove) if n not in by_name]
    if missing:
        log(f"  ⚠️ 找不到標籤 {missing}（現有：{sorted(by_name)[:10]}...）")
    if not add_ids and not rm_ids:
        return False
    # labelIds 是「整組取代」不是「新增」，所以要先讀現有的再 union，
    # 直接傳新加的會把卡上原有的標籤清光（iOS、Feature 之類的就掉了）。
    cur = linear_api("""query($id:String!){ issue(id:$id){ labelIds } }""", {"id": card_id})
    cd = cur.get("data") or {}
    cur_ids = ((cd.get("issue") or {}).get("labelIds") or []) if isinstance(cd, dict) else []
    final = list(cur_ids)
    for i in add_ids:
        if i not in final:
            final.append(i)
    for i in rm_ids:
        if i in final:
            final.remove(i)
    r = linear_api(
        """mutation($id:String!,$add:[String!]){
             issueUpdate(id:$id,input:{labelIds:$add}){success}
           }""",
        {"id": card_id, "add": final})
    data = r.get("data") or {}
    upd = (data.get("issueUpdate") or {}) if isinstance(data, dict) else {}
    ok = bool(upd.get("success"))
    log(f"  Linear {card_id} 標籤 +{add} -{remove}：{'OK' if ok else str(r.get('errors'))[:150]}")
    return ok


def linear_team_id():
    """拿到 Otto 的 team id（GraphQL 的 team 查詢要用 id，不是 name）。"""
    r = linear_api("query{ viewer{ teams{ nodes{ id key name } } } }")
    data = r.get("data") or {}
    teams = (((data.get("viewer") or {}) if isinstance(data, dict) else {}).get("teams") or {}).get("nodes") or []
    want = CFG.get("LINEAR_TEAM", "Otto")
    for t in teams:
        if t.get("name") == want or t.get("key") == want:
            return t["id"]
    return None


def linear_cards_by_state(state_name):
    """查 Otto 裡某個狀態的卡（用於孤兒復原）。"""
    tid = linear_team_id()
    if not tid:
        return []
    r = linear_api(
        """query($tid:String!){
             team(id:$tid){
               issues(first:100, filter:{ state:{ name:{ eq:"__STATE__" } } }){
                 nodes{ identifier title state{ name }
                        labels{ nodes{ name } }
                        comments(first:30){ nodes{ body } } }
               }
             }
           }""".replace("__STATE__", state_name),
        {"tid": tid})
    if r.get("errors"):
        log(f"⚠️ Linear 查 {state_name} 失敗：{str(r['errors'])[:150]}")
        return []
    data = r.get("data") or {}
    team = (data.get("team") or {}) if isinstance(data, dict) else {}
    nodes = ((team.get("issues") or {}).get("nodes") or [])
    out = []
    for n in nodes:
        bodies = [c.get("body") or "" for c in ((n.get("comments") or {}).get("nodes") or [])]
        # runner 接手時一定會留「🤖 開始做了」，這是認領標記
        claimed = any("開始做了" in b for b in bodies)
        out.append({"id": n.get("identifier"), "title": n.get("title"),
                    "claimed": claimed,
                    "labels": [x.get("name") for x in ((n.get("labels") or {}).get("nodes") or [])]})
    return out


def linear_owner_replies(projects):
    """找「負責人在 runner 最後一次留言之後又回覆了」的卡。

    情境：runner 做完了加「待審」標籤等你看；你在卡上留言說「繼續做」，
    但卡片還是「待審」標籤，checker 會一直跳過它——卡就永遠卡住了。

    判斷：留言裡有 runner 的「🤖 開始做了」，而且之後還有非 🤖 的留言
    （那就是你的回覆），而且卡片現在是 Todo + 有「待審」標籤。
    這樣的卡要移除「待審」，讓它重新排隊。

    為什麼看留言而不看狀態：卡被改回 Todo 是你手動做的，
    但「待審」標籤還在，這就是漏接的來源。
    """
    tid = linear_team_id()
    if not tid:
        return []
    r = linear_api(
        """query($tid:String!){
             team(id:$tid){
               issues(filter:{state:{type:{eq:"unstarted"}}},first:100){
                 nodes{ identifier title state{ name } project{ name }
                        labels{ nodes{ name } }
                        comments(first:50){ nodes{ body createdAt } } }
               }
             }
           }""",
        {"tid": tid})
    if r.get("errors"):
        return []
    data = r.get("data") or {}
    team = (data.get("team") or {}) if isinstance(data, dict) else {}
    issues = ((team.get("issues") or {}).get("nodes") or [])
    proj_names = set(projects)
    out = []
    for it in issues:
        pname = ((it.get("project") or {}).get("name")) or ""
        if pname not in proj_names:
            continue
        labels = [n.get("name") for n in ((it.get("labels") or {}).get("nodes") or [])]
        if CFG.get("REVIEW_LABEL") not in labels:
            continue  # 沒有待審 = 不需要解鎖
        comments = (it.get("comments") or {}).get("nodes") or []
        # 找出 runner 最後一次「開始做了」的時間
        last_claim = ""
        for c in comments:
            if "開始做了" in (c.get("body") or ""):
                last_claim = c.get("createdAt") or ""
        if not last_claim:
            continue
        # 之後有非 🤖 的留言 = 負責人回覆了
        replied = [c for c in comments
                   if (c.get("createdAt") or "") > last_claim
                   and not (c.get("body") or "").lstrip().startswith("🤖")]
        if replied:
            out.append({"id": it.get("identifier"), "project": pname,
                        "title": it.get("title"), "reply": replied[-1].get("body")})
    return out


def linear_todo_cards(projects, extra_cards=None):
    """直接查 Linear：指定 project 裡狀態是 Todo 的卡。

    為什麼不用模型去查：這是純資料過濾，GraphQL 查得到而且更快更準。
    模型留給真正需要理解內容的地方（實作程式碼）。

    extra_cards：卡號 → app key 的額外對應。
    為什麼需要：有些卡在 Linear 上沒有掛 project（例如「好多事」的需求卡
    OTT-459／OTT-460），只比對 project name 就會漏掉它們 → 那張卡永遠沒人接。
    這張對應表寫在 apps.json 的 "cards" 欄位，由本機設定決定。
    """
    tid = linear_team_id()
    if not tid:
        log(f"⚠️ 找不到 Linear team {CFG.get('LINEAR_TEAM')}")
        return []
    r = linear_api(
        """query($tid:String!){
             team(id:$tid){
               issues(filter:{state:{type:{eq:"unstarted"}}},first:100){
                 nodes{ id identifier url title description state{ name type } project{ name } labels{ nodes{ name } }
                        comments(first:30){ nodes{ body createdAt } } }
               }
             }
           }""",
        {"tid": tid})
    if r.get("errors"):
        log(f"⚠️ Linear 查詢失敗：{str(r['errors'])[:200]}")
        return []
    data = r.get("data") or {}
    team = (data.get("team") or {}) if isinstance(data, dict) else {}
    issues = ((team.get("issues") or {}).get("nodes") or [])
    proj_names = set(projects)
    extra_cards = extra_cards or {}
    out = []
    for it in issues:
        pname = ((it.get("project") or {}).get("name")) or ""
        cid = it.get("identifier")
        if pname not in proj_names and cid not in extra_cards:
            continue
        st = ((it.get("state") or {}).get("type")) or ""
        if st != "unstarted":
            continue
        cnodes = ((it.get("comments") or {}).get("nodes") or [])
        out.append({"id": cid, "project": pname,
                    "app_key": extra_cards.get(cid),
                    "url": it.get("url") or "",
                    "title": it.get("title"),
                    "description": it.get("description") or "",
                    "comments": [(c.get("body") or "") for c in cnodes],
                    "comment_meta": [{"body": (c.get("body") or ""),
                                      "createdAt": c.get("createdAt") or ""} for c in cnodes],
                    "labels": [n.get("name") for n in ((it.get("labels") or {}).get("nodes") or [])]})
    log(f"Linear Todo 卡（{', '.join(sorted(proj_names))}）：{len(out)} 張")
    for c in out:
        log(f"  {c.get('id')} [{c.get('project') or '（無 project）'}] {str(c.get('title') or '')[:60]}")
    return out


def extract_result(raw):
    """從 codex exec 的純文字輸出裡抓出結果。

    codex exec 不像 claude -p 那樣回 JSON，所以自己解析。
    規則：優先抓 "RESULT:" 那行（含後續直到下一個空白行或 SHOT:），
    抓不到就回整段輸出，至少不要丟掉資訊。
    """
    if not raw:
        return ""
    m = re.search(r"^RESULT:\s*(.+?)(?=\n\s*\n|\nSHOT:|\Z)", raw, flags=re.M | re.S)
    if m:
        return m.group(1).strip()
    return raw.strip()


def _codex_progress(out_file, thread_id, stop_flag, tag):
    """背景進度回報：每 3 分鐘把 codex 正在做什麼說到 Discord 討論串。

    為什麼需要：codex 跑 20–40 分鐘是常態，如果只在開始和結束回報，
    負責人看到的就是一片空白，不知道它是在跑還是在卡住。
    """
    last_len = 0
    last_sent = 0
    while not stop_flag.is_set():
        stop_flag.wait(180)
        if stop_flag.is_set():
            break
        try:
            text = out_file.read_text(errors="replace")
        except Exception:
            continue
        if len(text) == last_len:
            # 沒新輸出：可能是卡住或在做長 build，報一下存活狀態
            mins = int((dt.datetime.now() - dt.datetime.fromtimestamp(
                out_file.stat().st_mtime)).total_seconds() // 60)
            if mins >= 3 and dt.datetime.now().timestamp() - last_sent > 600:
                notify_thread(f"⏳ 進行中：{tag}（{mins} 分鐘沒有新輸出，可能在跑 build）", thread_id)
                last_sent = dt.datetime.now().timestamp()
            continue
        chunk = text[last_len:]
        last_len = len(text)
        summary = summarize_codex(chunk)
        if summary:
            notify_thread(f"🔧 進行中：{summary}", thread_id)
            last_sent = dt.datetime.now().timestamp()


def summarize_codex(chunk):
    """從 codex 輸出一段裡抽出「它現在在做什麼」的一句話。"""
    # codex 的動作格式是：exec\n<指令>\n<輸出>
    cmds = re.findall(r"^/bin/zsh -lc (.+)$", chunk, flags=re.M)
    cmds += re.findall(r"^\$ (.+)$", chunk, flags=re.M)
    if not cmds:
        m = re.findall(r"^(?:Thinking|思考|我將|接下來|Let me|Now)\b.*$", chunk, flags=re.M)
        if m:
            return m[-1].strip()[:180]
        return ""
    cmd = cmds[-1].strip()
    # codex 把指令包在引號裡，還會帶 "in <cwd>" 後綴，先切乾淨
    cmd = re.sub(r"^[\"']", "", cmd)
    cmd = re.sub(r"[\"']\s+in\s+\S+\s*$", "", cmd)
    cmd = cmd.rstrip("\"'")
    # 太長就截前面，指令的重點通常在開頭
    return cmd[:180]


def rex_session_for(card_id):
    """每張卡一個 rex session。

    為什麼要分開（2026-12-10 Sammy 的指示：「確定是哪一個討論串工作，
    這樣才能對應 rex」）：共用一個 session 的話，同一個 app 的兩張卡會互相
    蓋掉對方的 block，負責人在 rex 裡根本分不出哪個 block 是哪張卡的。
    session 名稱帶卡號 → 對應關係看名字就知道。
    """
    base = CFG.get("REX_SESSION", "agent-runner")
    return f"{base}-{card_id.lower()}" if card_id else base


def rex_cleanup_old_blocks(session_label):
    """關掉上一輪留下的 codex/claude block，避免 rex 視窗愈開愈多。

    每輪都新開一個 block 看得見 agent 做事，但不清掉的話幾輪之後
    rex 的 session 會塞滿空視窗，負責人反而找不到當前那一輪。
    2026-12-10 換成 claude 後，舊的 "codex " block 也要一起收掉。
    """
    try:
        out = subprocess.run(["rex", "api", "call", "-s", session_label, "session.list_blocks"],
                             capture_output=True, text=True, timeout=30).stdout
        data = json.loads(out)
    except Exception:
        return
    for b in (data.get("blocks") or []):
        label = b.get("label") or ""
        if not (label.startswith("codex ") or label.startswith("claude ")):
            continue
        bid = b.get("block_id")
        if not bid:
            continue
        subprocess.run(["rex", "api", "call", "-s", session_label, "block.close",
                        json.dumps({"block_id": bid})],
                       capture_output=True, text=True, timeout=30)
        log(f"  已關掉舊的 rex block：{label}")


def rex_claude(prompt, workdir, timeout, tag="run", extra_args=None, thread_id=None,
               card_id=None):
    """透過 rex 跑 Claude Code 做事；額度用完就自動改跑 Codex。

    為什麼從 codex 換成 claude（2026-12-10 Sammy 的指示）：
    - Claude Code 已經能登入、可用（Claude Max 訂閱）
    - 負責人想直接在手機的 Claude Code app 看到開發過程

    為什麼走 rex：rex 是本機的終端多工器，負責人在 REX 裡看得到每個 block、
    可以直接 intervene。

    為什麼輸出寫檔：rex run 跑完就結束，stdout 只剩 block id，
    抓不到 claude 的對話與結論。所以把輸出導進檔案，runner 再讀。

    claude -p 跟 codex exec 的差異（改的時候要注意）：
    - codex: `codex exec --sandbox danger-full-access`
    - claude: `claude -p --permission-mode bypassPermissions --output-format text`
      permission-mode 用 bypassPermissions 才不會在非互動式下卡住問授權
    - claude 的輸出不會自帶 RESULT: 前綴，要靠 prompt 明確要求（見 prompts/work.md）

    額度備援（Sammy：「第一順位 Claude Code，額度不夠就跳 Codex」）：
    額度用完不是失敗，是換人做。偵測到額度用盡就重跑一次，改用 codex。
    """
    LOGS.mkdir(exist_ok=True)
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}"
    out_file = LOGS / f"{stamp}-{tag}-claude.txt"
    args = ["claude", "-p", "--permission-mode", "bypassPermissions",
            "--output-format", "text"]
    args += extra_args or []
    args += [prompt]
    inner = " ".join(shlex.quote(a) for a in args)
    # tee 而不是 >：輸出同時進檔案（runner 要讀結論）也留在 rex 的終端機裡
    # （負責人在 rex 看得到 claude 正在做什麼）。
    # pipefail 一定要加：管線的 exit code 預設是最後一個指令（tee）的，
    # 不加的話 claude 失敗也會回 0，runner 會以為成功。
    guard = (f"cd {shlex.quote(str(workdir))} || exit 90; "
             f"ls -d . >/dev/null 2>&1 || exit 91; ")
    script = f"set -o pipefail; {guard}{inner} 2>&1 | tee {shlex.quote(str(out_file))}"
    session_name = rex_session_for(card_id)
    cmd = ["rex", "run", "-s", session_name, "-c", str(workdir),
           "--wait", "--keep-open", "--label", f"claude {tag}",
           "--", "bash", "-lc", script]
    stop_flag = threading.Event()
    watcher = None
    session_label = session_name
    if thread_id:
        rex_cleanup_old_blocks(session_label)
        watcher = threading.Thread(target=_codex_progress,
                                   args=(out_file, thread_id, stop_flag, tag), daemon=True)
        watcher.start()
    try:
        p = subprocess.Popen(cmd, cwd=workdir, env=run_env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except Exception as e:
        stop_flag.set()
        log(f"[{tag}] rex 啟動失敗：{e}")
        return None
    stall_limit = int(CFG.get("REX_STALL_LIMIT_SEC", 900))
    deadline = time.time() + timeout
    killed_for_stall = False
    last_size = -1
    last_change = time.time()
    while True:
        try:
            p.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            pass
        if time.time() > deadline:
            log(f"[{tag}] rex/claude 逾時 {timeout}s，殺掉")
            p.kill()
            killed_for_stall = True
            break
        try:
            size = out_file.stat().st_size
        except OSError:
            size = 0
        if size != last_size:
            last_size = size
            last_change = time.time()
        elif time.time() - last_change > stall_limit:
            log(f"[{tag}] rex/claude 卡住 {stall_limit}s，殺掉")
            p.kill()
            killed_for_stall = True
            break
        time.sleep(1)
    stop_flag.set()
    try:
        out = p.stdout.read() if p.stdout else ""
    except Exception:
        out = ""
    rc = p.returncode
    log(f"[{tag}] rex/claude exit={rc} 輸出 {len(out)} 字 → {out_file.name}")
    try:
        raw = out_file.read_text(errors="replace")
    except Exception:
        raw = ""
    if not raw.strip():
        raw = out
    # 額度用完 → 換 Codex 做，不要當成失敗
    if _claude_quota_exhausted(raw):
        log(f"[{tag}] Claude 額度用完，改用 Codex 接手")
        return rex_codex(prompt, workdir, timeout, tag=tag, extra_args=extra_args,
                         thread_id=thread_id, card_id=card_id)
    return {"rc": rc, "raw": raw, "out_file": out_file, "killed_for_stall": killed_for_stall}


def rex_codex(prompt, workdir, timeout, tag="run", extra_args=None, thread_id=None,
              card_id=None):
    """透過 rex 跑 Codex 做事。

    為什麼走 rex：rex 是本機的終端多工器，負責人在 REX 裡看得到每個 block、
    可以直接 intervene。這條路徑是「rex 的 codex」而不是裸跑 codex。

    為什麼輸出寫檔：rex run 跑完就結束，block 隨之消失、stdout 只剩 block id，
    抓不到 codex 的對話與結論。所以把輸出導進檔案，runner 再讀。

    為什麼用 --wait：rex run 預設馬上回傳等於 fire-and-forget；
    --wait 會等到終端行程結束並回傳 exit code。
    """
    LOGS.mkdir(exist_ok=True)
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}"
    out_file = LOGS / f"{stamp}-{tag}-codex.txt"
    args = ["codex", "exec", "--sandbox", "danger-full-access"]
    args += extra_args or []
    args += [prompt]
    # 用 bash -lc 包起來：rex 預設不經 shell 解析，直接給字串會 exit 127
    inner = " ".join(shlex.quote(a) for a in args)
    # tee 而不是 >：輸出同時進檔案（runner 要讀結論）也留在 rex 的終端機裡
    # （負責人在 rex 看得到 codex 正在做什麼）。只用 > 的話 rex 視窗是空的，
    # 等於把工作搬到看不見的地方。
    # pipefail 一定要加：管線的 exit code 預設是最後一個指令（tee）的，
    # 不加的話 codex 失敗也會回 0，runner 會以為成功。
    # 啟動前先確認 cwd 讀得到。磁碟斷線時 git rev-parse 會逾時回 False，
    # 但 codex 本身不會那麼客氣——它會卡在讀不到的目錄裡不動。
    # 在腳本開頭自己再擋一次，失敗就立刻結束，不會卡住整輪。
    guard = (f"cd {shlex.quote(str(workdir))} || exit 90; "
             f"ls -d . >/dev/null 2>&1 || exit 91; ")
    script = f"set -o pipefail; {guard}{inner} 2>&1 | tee {shlex.quote(str(out_file))}"
    # -c 很重要：rex session 會沿用上一次的 cwd，不指定的話 codex 會跑在錯的目錄
    # --keep-open：block 結束後不關掉，負責人回頭還看得到 codex 做了什麼
    session_name = rex_session_for(card_id)
    cmd = ["rex", "run", "-s", session_name, "-c", str(workdir),
           "--wait", "--keep-open", "--label", f"codex {tag}",
           "--", "bash", "-lc", script]
    # 進度回報：背景執行緒盯著輸出檔，有新動作就報到討論串
    stop_flag = threading.Event()
    watcher = None
    session_label = session_name
    if thread_id:
        # 上一輪的 block 先關掉，rex 視窗不會愈開愈多
        rex_cleanup_old_blocks(session_label)
        watcher = threading.Thread(target=_codex_progress,
                                   args=(out_file, thread_id, stop_flag, tag), daemon=True)
        watcher.start()
    try:
        p = subprocess.Popen(cmd, cwd=workdir, env=run_env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except Exception as e:
        stop_flag.set()
        log(f"[{tag}] rex 啟動失敗：{e}")
        return None
    # watchdog：rex 可能是壞掉的（磁碟斷線時它會安靜地卡住不動）。
    # 給它一段靜默上限，超過就殺掉，不讓整輪 tick 卡在這裡。
    # 上限比「沒有新輸出就報存活」長很多，避免誤殺正在跑長 build 的情況。
    stall_limit = int(CFG.get("REX_STALL_LIMIT_SEC", 900))
    deadline = time.time() + timeout
    killed_for_stall = False
    last_size = -1
    last_change = time.time()
    while True:
        try:
            p.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            pass
        if time.time() > deadline:
            log(f"[{tag}] rex/codex 逾時 {timeout}s，殺掉")
            p.kill()
            killed_for_stall = True
            break
        # 輸出檔太久沒動 = rex 卡住了
        try:
            size = out_file.stat().st_size
        except OSError:
            size = 0
        now = time.time()
        if size != last_size:
            last_size = size
            last_change = now
        elif now - last_change > stall_limit:
            log(f"[{tag}] rex 輸出 {stall_limit}s 沒動過，判定卡住，殺掉")
            p.kill()
            killed_for_stall = True
            break
    try:
        stdout, stderr = p.communicate(timeout=20)
    except Exception:
        stdout, stderr = "", ""
    stop_flag.set()
    body = out_file.read_text(errors="replace") if out_file.exists() else ""
    if not body:
        body = (stdout or "") + "\n" + (stderr or "")
    code = p.returncode if p.returncode is not None else -1
    log(f"[{tag}] rex/codex exit={code} 輸出 {len(body)} 字 → {out_file.name}")
    if killed_for_stall:
        return None
    # 回傳 dict，跟 rex_claude 一致（介面不一致會讓 fallback 拿到字串就爆）
    return {"rc": code, "raw": body, "out_file": out_file,
            "killed_for_stall": killed_for_stall}


def claude(prompt, model, timeout, schema=None, tools=None, tag="run"):
    args = ["claude", "-p", prompt, "--model", model, "--permission-mode", "auto",
            "--output-format", "json"]
    if schema:
        args += ["--json-schema", json.dumps(schema)]
    if tools:
        args += ["--allowedTools", ",".join(tools)]
    LOGS.mkdir(exist_ok=True)
    try:
        p = subprocess.run(args, cwd=WORKSPACE, env=run_env(), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log(f"[{tag}] 逾時 {timeout}s")
        return None
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}"
    (LOGS / f"{stamp}-{tag}.json").write_text(p.stdout + "\n" + p.stderr[-4000:])
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        log(f"[{tag}] 輸出不是 JSON（exit {p.returncode}）：{p.stderr[-300:]}")
        return None
    log(f"[{tag}] 完成 cost=${out.get('total_cost_usd', 0):.2f} error={out.get('is_error')}")
    return out


def gh_json(args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True, env=run_env())
    if p.returncode != 0:
        log(f"gh {' '.join(args[:3])} 失敗：{p.stderr.strip()[:200]}")
        return None
    return json.loads(p.stdout or "null")


def is_bot(author, body):
    """Claude 和負責人可能共用帳號，所以只看開頭的 🤖。"""
    return (body or "").lstrip().startswith("🤖")


def workspace_ready():
    if Path(WORKSPACE).is_dir():
        return True
    log(f"{WORKSPACE} 不存在（外接碟沒掛載？），跳過")
    return False


# ---------- tick ----------

def pr_feedback(app):
    """claude 標籤的 open PR 裡，負責人在最後一次 push／Claude 回覆之後的新留言。"""
    items = []
    prs = gh_json(["pr", "list", "-R", app["github"], "--label", "claude", "--state", "open",
                   "--json", "number,url,headRefName,comments,reviews,commits"]) or []
    for pr in prs:
        events = []  # (時間, 是不是 Claude)
        for c in pr.get("comments", []):
            events.append((c["createdAt"], is_bot(c["author"]["login"], c["body"])))
        for r in pr.get("reviews", []):
            if r.get("body") or r.get("state") in ("CHANGES_REQUESTED",):
                events.append((r["submittedAt"], is_bot(r["author"]["login"], r.get("body"))))
        inline = gh_json(["api", f"repos/{app['github']}/pulls/{pr['number']}/comments"]) or []
        for c in inline:
            events.append((c["created_at"], is_bot(c["user"]["login"], c["body"])))
        commits = pr.get("commits") or []
        last_push = max((c["committedDate"] for c in commits), default="")
        last_bot = max([t for t, b in events if b] + [last_push])
        fresh = [t for t, b in events if not b and t > last_bot]
        if fresh:
            items.append(f"B. 回饋：PR {pr['url']}（分支 {pr['headRefName']}）有 {len(fresh)} 則負責人的新留言／review。")
    return items


def merged_followups(app):
    done_file = STATE / f"{app['key']}.merged.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    prs = gh_json(["pr", "list", "-R", app["github"], "--label", "claude", "--state", "merged",
                   "--search", f"merged:>={since}", "--json", "number,url,headRefName"]) or []
    new = [p for p in prs if p["url"] not in done and not p["headRefName"].startswith("release-")]
    return new, done, done_file


def card_id_of(item):
    """從 item 文字裡抓 Linear 卡號。

    item 文字有三種來源：
    - "A. 新卡：Linear OTT-388"        → 卡號直接寫在文字裡
    - "B. 回饋：PR <url>（分支 ott-276-social-review）" → 只有分支名
    - "C. 已合併：PR <url>（分支 ott-388-nav-cleanup）" → 只有分支名

    分支名是小寫的、可能帶 owner 前綴（sammylintw/ott-340-...），
    所以用大小寫不敏感的 regex，並容許 ott_340 / ott340 的寫法。
    """
    m = re.search(r"(?i)\bott[-_]?(\d+)\b", item or "")
    return f"OTT-{m.group(1)}" if m else ""


def card_id_by_branch(app, item):
    """item 文字裡沒有卡號時，用分支名反查 Linear 卡。

    分支名通常就是 <卡號>-<短英文>，但有些是 sammylintw/ott-340-...。
    先從分支名解析；解析不到就查 GitHub 上這個 repo 的 open PR，
    看 PR 標題或 body 有沒有提到卡號。
    """
    m = re.search(r"(?i)分支\s+([A-Za-z0-9._/-]+)", item or "")
    if not m:
        return ""
    branch = m.group(1).strip().rstrip("、，。").rsplit("/", 1)[-1]
    m2 = re.search(r"(?i)\bott[-_]?(\d+)\b", branch)
    if m2:
        return f"OTT-{m2.group(1)}"
    # 分支名沒有卡號 → 找這個分支的 PR，看標題
    for pr in gh_json(["pr", "list", "-R", app["github"], "--state", "all",
                       "--search", f"head:{branch}", "--json", "number,title,url"]) or []:
        m3 = re.search(r"(?i)\bott[-_]?(\d+)\b", pr.get("title", "") or "")
        if m3:
            return f"OTT-{m3.group(1)}"
    return ""


def repo_reachable(app, timeout=15):
    """repo 所在的磁碟還在嗎？

    外接碟 USB 層斷線時，git fetch 會永遠卡住（不是失敗，是不回來），
    整輪 tick 就停在那裡，lock 擋住後面所有輪次。
    所以先用有 timeout 的方式探一次，讀不到就跳過這個 app。
    """
    repo_dir = app["repo_dir"]
    if not os.path.isdir(repo_dir):
        log(f"⚠️ {app['name']}：repo 不存在或磁碟沒掛上（{repo_dir}），跳過")
        return False
    try:
        r = subprocess.run(["git", "-C", repo_dir, "rev-parse", "--git-dir"],
                           capture_output=True, timeout=timeout)
        if r.returncode != 0:
            log(f"⚠️ {app['name']}：repo 讀不到（磁碟可能斷線），跳過")
            return False
        return True
    except subprocess.TimeoutExpired:
        log(f"⚠️ {app['name']}：讀 repo 逾時 {timeout}s（磁碟卡住），跳過")
        return False
    except Exception as e:
        log(f"⚠️ {app['name']}：讀 repo 失敗（{e}），跳過")
        return False


def card_has_open_pr(card_id):
    """這張卡有沒有已經開好的 PR（分支名帶卡號）。"""
    key = (card_id or "").lower()
    if not key:
        return None
    for app in APPS.values():
        prs = gh_json(["pr", "list", "-R", app["github"], "--state", "open",
                       "--search", f"head:{key}-", "--json", "number,url,headRefName"]) or []
        for p in prs:
            return p
    return None


def format_card_for_prompt(card):
    """把 Linear 卡的完整內容整理成給 Codex 看的純文字。

    為什麼要這麼做：Codex 沒有 Linear 權限，跑 `linear issue show` 一定失敗。
    之前只給標題，Codex 拿不到需求就回 RESULT: blocked（實測 OTT-375）。
    所以由 runner 端抓下來直接餵進 prompt。
    """
    parts = [f"### 卡片 {card['id']}：{card['title']}", ""]
    desc = (card.get("description") or "").strip()
    parts.append("**描述**：")
    parts.append(desc if desc else "(沒有描述)")
    parts.append("")
    comments = [c for c in (card.get("comments") or []) if (c or "").strip()]
    if comments:
        parts.append("**留言**（由上到下，最後幾則通常是最新的指示）：")
        for c in comments[-8:]:
            parts.append("---")
            parts.append(c.strip())
        parts.append("")
    return "\n".join(parts)


def detect_decision_gate(card):
    """這張卡是不是有「要負責人先決定」的地方？有的話不該自動開工。

    為什麼要這道：prompt 有教 Codex 遇到關卡回 RESULT: blocked，
    但卡片寫法千變萬化（「待決定」「等你回覆才開工」「要先決定方向」
    「開工前先給負責人看」），Codex 很可能自己猜一個方向做完。
    與其賭 Codex 會停下來，不如派工前就先掃一遍，確定沒有才放行。

    回傳 (True/False, 原因)——有原因就是卡上有明確的等待點。
    """
    text = (card.get("title") or "") + "\n" + (card.get("description") or "")
    text += "\n" + "\n".join(card.get("comments") or [])
    # 引用別張卡的連結文字（例如「（睡鯨商店是否關閉）」）不該算本卡的關卡。
    # 把 markdown 連結和裸露的卡號引用拿掉，再掃。
    scan = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", text)
    scan = re.sub(r"OTT-\d+", " ", scan)
    # 這些片語代表「有人要先拍板」。刻意要求句中有等待的語氣，
    # 不然會誤判成「已決定要做什麼」的敘述。
    patterns = [
        (r"待決定", "卡上有「待決定」項目"),
        (r"待確認", "卡上有「待確認」項目"),
        (r"待討論", "卡上有「待討論」項目"),
        (r"等你回覆.{0,10}才開工", "卡上寫「等你回覆才開工」"),
        (r"等你回覆", "卡上寫「等你回覆」"),
        (r"等.{0,12}(才|後)開工", "卡上寫「等…才開工／後開工」"),
        (r"在討論串確認.{0,10}再動手", "卡上寫「在討論串確認做法再動手」"),
        (r"要先決定", "卡上寫「要先決定」"),
        (r"先決定方向", "卡上寫「先決定方向」"),
        (r"開工前先給負責人看", "卡上寫「開工前先給負責人看」"),
        (r"開工前要問負責人", "卡上寫「開工前要問負責人」"),
        (r"由負責人.{0,8}決定", "由負責人決定"),
        (r"要負責人先看", "要負責人先看"),
        (r"等負責人回覆", "等負責人回覆"),
        (r"先看截圖.{0,6}點頭", "要先看截圖再點頭"),
        (r"待查證", "卡上標「待查證」，要先查證再決定"),
        (r"要.{0,10}完成後才做", "有前置依賴，前一步沒完成不能做"),
        (r"哪個.{0,12}(比較安全|比較好|要.{0,4}做)", "步驟裡要負責人選一個做法"),
    ]
    hits = []
    for pat, why in patterns:
        if re.search(pat, scan):
            hits.append(why)
    if not hits:
        return False, ""
    # 同一個原因只留一次
    seen, uniq = set(), []
    for h in hits:
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    return True, "；".join(uniq)


def recover_orphans():
    """把上次中斷的卡退回 Todo。

    情境：runner 被殺、機器重開、磁碟斷線——卡停在 In Progress，
    但其實沒有人在做。下次 tick 只會撿 Todo 的卡，這張就永遠卡住。

    判斷孤兒的三個條件（缺一不可，避免誤傷不是 runner 管的卡）：
      1. state 是 In Progress
      2. 沒有「待審」標籤（有 = 上一輪做完了等人看）
      3. 卡片留言裡有「🤖 開始做了」（= 確定是 runner 接過的）
    這張卡沒有正在跑的 codex 行程，才算孤兒。

    復原方式看情況：已經有開好的 PR → 進 In Review 等你看；
    沒有 PR（真的中斷了）→ 退回 Todo 重新排隊。
    """
    running = set()
    try:
        p = subprocess.run(["ps", "-Ao", "command"], capture_output=True, text=True, timeout=15)
        for line in p.stdout.splitlines():
            m = re.search(r"(?i)\bott[-_]?(\d+)\b", line)
            if m and ("codex exec" in line or "runner.py" in line or "rex run" in line):
                running.add(f"OTT-{m.group(1)}")
    except Exception:
        pass

    for card in linear_cards_by_state("In Progress"):
        cid = card["id"]
        if cid in running:
            continue
        if CFG.get("REVIEW_LABEL") in (card.get("labels") or []):
            continue  # 有待審 = 上一輪做完了等人看，不是孤兒
        if not card.get("claimed"):
            continue  # 沒有 runner 的「開始做了」留言 = 不是 runner 的卡，不動
        pr = card_has_open_pr(cid)
        if pr:
            log(f"  復原 {cid}：PR #{pr['number']} 已開，卡卻停在 In Progress → In Review")
            linear_set_state(cid, "In Review")
            linear_labels(cid, add=[CFG["REVIEW_LABEL"]])
            linear_comment(cid, f"🤖 PR 已開：{pr['url']}\n上次的流程中斷了但 PR 還在，已移到 In Review 等你看。")
        else:
            log(f"  復原 {cid}：In Progress 但沒有人在做、也沒有 PR，退回 Todo")
            linear_set_state(cid, "Todo")
            linear_comment(cid, "🤖 上次處理中斷了，已退回 Todo 重新排隊")


def gate_state_file(app):
    return STATE / f"{app['key']}.gates.json"


def block_state_file(app):
    """blocked 計數：記錄每張卡被擋住幾次、什麼時候擋的。

    為什麼要記：blocked 現在退回 Todo（不標「待審」才不會被略過），
    但那代表下一輪 tick 會再接一次、再跑一次 codex、又被擋。
    每 20 分鐘重跑一次、每次燒 15 分鐘，是熱迴圈。
    連續被擋到一定次數就不自動重試了，等負責人回覆再說。
    """
    return STATE / f"{app['key']}.blocked.json"


def load_block_state(app):
    f = block_state_file(app)
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text()) or {}
    except Exception:
        return {}


def save_block_state(app, data):
    f = block_state_file(app)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def block_backoff_hit(app, card_id, max_tries=3, hours=24):
    """這張卡最近被擋太多次（而且是在退避期內）→ 不該再自動重試。

    回傳 (該不該跳過, 已經擋幾次, 上次擋的時間)。
    """
    rec = (load_block_state(app) or {}).get(card_id) or {}
    tries = int(rec.get("tries") or 0)
    if tries < max_tries:
        return False, tries, rec.get("at")
    try:
        last = dt.datetime.fromisoformat(rec.get("at") or "")
    except Exception:
        return False, tries, rec.get("at")
    age = (dt.datetime.now() - last).total_seconds() / 3600.0
    return age < hours, tries, rec.get("at")


def load_gate_state(app):
    f = gate_state_file(app)
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text()) or {}
    except Exception:
        return {}


def save_gate_state(app, data):
    f = gate_state_file(app)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2))


GATE_MARKER = "⏸️ 這張卡有要你先決定的東西"
GATE_POLL_MARKER = "🎛️ 這題等你按一下"


def owner_user_id():
    """負責人（真人）的 Discord user id。

    投票是任何人都能按的，所以讀票時要篩「只有負責人投的才算拍板」。
    從主頻道抓真人訊息的作者，不要寫死。
    """
    return CFG.get("DISCORD_OWNER_ID") or "598355002972700738"


def owner_tag():
    """負責人的 Discord mention 前綴（例如 `<@598355002972700738>`）。

    為什麼要 tag：負責人在手機上只會收到被 mention 的訊息通知。
    runner 的回報如果只是「貼在討論串裡」，他手機上不會亮通知，就等於沒回報。
    所以「要他點頭」「完成」「失敗」這幾則一定要帶 tag。

    只有需要他行動的回報才 tag：進行中的進度回報不 tag，否則每 3 分鐘響一次會被忽略。
    """
    return f"<@{owner_user_id()}> "


def poll_state_file(app):
    return STATE / f"{app['key']}.polls.json"


def load_poll_state(app):
    f = poll_state_file(app)
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text()) or {}
    except Exception:
        return {}


def save_poll_state(app, data):
    f = poll_state_file(app)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def _question_sounds_like_decision(q):
    """這句話看起來像是要人拍板的問題嗎？"""
    return bool(re.search(r"(要不要|要不要|該不該|需不需要|要.{0,6}嗎|？|\?|哪個|怎麼|如何|請教|拍板|決定|先問|問負責人)", q))


def extract_open_questions(card):
    """把卡片上「待確認／待決定／待討論」區塊裡的項目抽出來。

    為什麼需要：只在討論串貼「這張卡有決策關卡」＝回報沒用。
    負責人看到的是「原因：卡上有「待確認」項目」，但要回什麼？
    把那幾條原文抓出來貼上去，負責人才有東西可以逐條回覆。

    策略（卡片格式很多種，實測四種）：
      1. 先找出所有「關鍵字標題行」：行內去除粗體/井號/括號說明後，
         剩下的正好是關鍵字（待確認／待決定／待討論／待查證）。
         OTT-459 是 `## 待確認`、OTT-280 是 `**待決定**（開工前要問負責人）`。
      2. 標題行之後的內容就是候選清單，直到遇到下一個粗體/井號標題。
      3. 候選清單再用「像不像要人拍板」過濾 —— 否則會把整個「要做什麼」
         的工作清單也抓進來（那不是要你決定的，是照做）。
    """
    text = (card.get("description") or "")
    heads = ["待確認", "待決定", "待討論", "待查證"]
    lines = text.splitlines()

    # 找關鍵字標題行的位置
    head_idx = []
    for i, line in enumerate(lines):
        # 先把所有粗體標記拿掉，再去掉井號與空白。
        # 注意：不能只用 strip("#* ") —— 那只會去掉頭尾的星號，
        # `**待決定**（…）` 會變成 `待決定**（…）`，中段的 ** 還在，
        # 判斷「標題行」就會失效（OTT-280 的待決定區塊因此抓不到）。
        norm = line.strip().replace("*", "").strip().lstrip("#").strip()
        for h in heads:
            if norm.startswith(h):
                rest = norm[len(h):].strip()
                rest = rest.split("（")[0].split("(")[0].strip()
                if rest == "":
                    head_idx.append(i)
                    break

    if not head_idx:
        return []

    picked = []
    for hi in head_idx:
        grabbing = False
        for line in lines[hi + 1:]:
            stripped = line.strip()
            # 遇到下一個標題（粗體或井號）就停
            if stripped.startswith("**") and stripped.endswith("**"):
                break
            if stripped.startswith("#"):
                break
            if not grabbing:
                # 第一個非空行必須是條列或編號，才算進入清單
                if not stripped:
                    continue
                if re.match(r"^\d+[.)]\s+\S", stripped) or stripped.startswith(("* ", "- ")):
                    grabbing = True
                else:
                    break
            if re.match(r"^\d+[.)]\s+\S", stripped):
                picked.append(re.sub(r"^\d+[.)]\s+", "", stripped).strip())
            elif stripped.startswith("* ") or stripped.startswith("- "):
                picked.append(stripped[2:].strip())
            elif stripped and not stripped.startswith(">") and len(stripped) <= 60:
                picked.append(stripped)

    # 去重 + 只留看起來要人拍板的
    seen, out = set(), []
    for q in picked:
        q = re.sub(r"^#+\s*", "", q).strip()
        if not q or q in seen:
            continue
        seen.add(q)
        if _question_sounds_like_decision(q):
            out.append(q)
    return out[:8]


def poll_decision(app, card, tid, questions):
    """在討論串開投票問決策，讀回負責人投的選項。

    為什麼是投票不是 component 按鈕：
    component 按鈕的點擊要有一條活著的 gateway 去接 INTERACTION，
    runner 是無狀態腳本沒有 gateway，而「普烏」這隻 bot 的 gateway
    已被 Hermes 佔著（同一 token 不能兩條 IDENTIFY，會互踢）。
    Discord 原生 poll 的票可以用 REST 讀回來（GET /polls/<msg>/answers/<n>），
    下一輪 tick 就讀得到 —— 按下去就算數，不需要任何常駐連線。

    回傳 (選項文字, 有沒有票)。
    """
    polls = load_poll_state(app)
    rec = polls.get(card["id"]) or {}
    mid = rec.get("message_id")
    answer_ids = rec.get("answer_ids") or {}

    def _read_votes(mid_, ids_):
        votes = notify_mod.poll_votes(mid_, ids_, tid)
        owner = str(owner_user_id())
        for label, voters in votes.items():
            if owner in [str(v) for v in voters]:
                return label, True
        return "", False

    # 已經有投票 → 先讀票
    if mid and answer_ids:
        return _read_votes(mid, answer_ids)

    # 還沒投票 → 開一則
    if not questions:
        return "", False
    # 防止重複開投票：poll state 檔遺失（手動清掉、換版本、搬機器）時，
    # 討論串裡可能已經有一則投票了。再開一則 = Sammy 看到兩個一樣的按鈕，
    # 按了舊的那則新程式又讀不到（state 記的是新的那則）。
    existing = notify_mod.find_poll_messages(tid)
    if existing:
        mid, answer_ids = existing[-1]
        polls[card["id"]] = {
            "message_id": mid,
            "answer_ids": answer_ids,
            "questions": questions,
            "asked_at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        save_poll_state(app, polls)
        log(f"🎛️ {card['id']} 討論串裡已有投票（message {mid}），沿用不重開")
        return _read_votes(mid, answer_ids)
    options = ["照卡上寫的做法（細節我決定）", "照 codex 的建議做（細節見上）", "先不要做，我要自己改需求"]
    header = (f"{GATE_POLL_MARKER}｜**{card['title']}**\n"
              f"Linear：{card.get('url') or ''}\n"
              f"要你拍板的是這題（下面那則投票）：\n"
              + "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1)))
    # poll 的 question 欄位只放短標題 —— 內容再長 Discord 也只顯示一行，
    # 塞整段標題會變成同樣的話出現兩次。細節放在 content。
    mid, answer_ids = notify_mod.create_poll(
        header, options, tid, question=f"要照哪個做法？｜{card['title'][:80]}")
    if not mid:
        return "", False
    polls[card["id"]] = {
        "message_id": mid,
        "answer_ids": answer_ids,
        "questions": questions,
        "asked_at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    save_poll_state(app, polls)
    log(f"🎛️ {card['id']} 已在討論串開投票等負責人按（message {mid}）")
    return "", False


def handle_decision_gate(app, card, why, todo_cards):
    """卡上有「要負責人先拍板」的關卡：開討論串問，等回覆，不自己猜方向。

    三件事要對：
    1. 每次 tick 都重發一次同一段「⏸️ 我先不動」＝洗版。→ 用 state 記錄問過，
       同一張卡、同一個原因只問一次（原因變了才重新問）。
    2. 只在 Discord 回覆沒人接。→ 讀討論串裡負責人的回覆，有回覆就解鎖。
    3. 問了之後這張卡永遠停在 Todo，因為卡上那些字還在。→ 有人回覆過就算拍板，
       把回覆內容帶進 prompt 繼續做。

    回傳 (可以開工, 回覆文字)。
    """
    gated, _ = detect_decision_gate(card)
    cid = card["id"]
    tid = thread_for(app, cid)
    if not tid:
        tid = notify_mod.open_thread(f"{app['name']} {cid}")
        if tid:
            remember_thread(app, cid, tid)

    # 1. 負責人已經在討論串回覆了嗎？（文字回覆優先）
    reply = ""
    if tid:
        reply, _ts = notify_mod.latest_thread_reply(tid, GATE_MARKER)
    if reply:
        gates = load_gate_state(app)
        gates.pop(cid, None)
        save_gate_state(app, gates)
        log(f"✅ {cid} 的關卡有人回覆了（{reply[:40]}），繼續做")
        return True, reply

    # 1b. 負責人按了投票嗎？（投票 = 一次點擊就完成拍板）
    questions = extract_open_questions(card)
    if tid and questions:
        choice, voted = poll_decision(app, card, tid, questions)
        if voted:
            # 「先不要做」不是拍板，是叫停：清掉投票紀錄、維持關卡，
            # 下次 tick 重新開一則新的投票等真正的指示。
            if choice.startswith("先不要做"):
                polls = load_poll_state(app)
                polls.pop(cid, None)
                save_poll_state(app, polls)
                log(f"⏸️ {cid} 投票結果是「先不要做」，維持關卡等新指示")
                return False, ""
            gates = load_gate_state(app)
            gates.pop(cid, None)
            save_gate_state(app, gates)
            polls = load_poll_state(app)
            polls.pop(cid, None)
            save_poll_state(app, polls)
            log(f"✅ {cid} 的關卡投票結果：{choice}，繼續做")
            if choice.startswith("照卡上寫"):
                return True, ("負責人在 Discord 投票選擇：照卡上寫的做法。"
                              "卡片上列的待確認項目已拍板，照做。"
                              "實作層的細節（畫面、文案、預設值、價格怎麼顯示）"
                              "由你自行決定合理做法，並在 PR 說明裡寫下你的假設與理由，"
                              "不要為這些再回頭問負責人。")
            if choice.startswith("照 codex"):
                return True, ("負責人在 Discord 投票選擇：照 codex 的建議做。"
                              "卡片上列的待確認項目已拍板，照做。"
                              "實作層的細節由你自行決定合理做法，"
                              "並在 PR 說明裡寫下你的假設與理由，"
                              "不要為這些再回頭問負責人。")
            return True, f"負責人在 Discord 投票選擇：{choice}"

    # 2. 還沒問過 → 開串問一次
    # 「問過沒」以討論串實際內容為準，不只看 state 檔：
    # runner 改版前問過的卡，state 檔是新的、沒有記錄，
    # 只看 state 會在同一個串裡重複問一次。
    gates = load_gate_state(app)
    rec = gates.get(cid) or {}
    already_asked = rec.get("why") == why
    if not already_asked and tid:
        already_asked = notify_mod.thread_has_marker(tid, GATE_MARKER)
    if not already_asked:
        gates[cid] = {"why": why, "asked_at": dt.datetime.now().isoformat(timespec="seconds")}
        save_gate_state(app, gates)
        if tid:
            qtext = ""
            if questions:
                qtext = ("\n\n**卡上列了這些要你決定的項目，逐條回覆就好：**\n"
                         + "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1)))
            notify_thread(
                f"{GATE_MARKER}，我先不動：\n"
                f"**{card['title']}**\n"
                f"原因：{why}\n"
                f"Linear：{card.get('url') or ''}"
                f"{qtext}\n\n"
                f"你在這裡回覆要怎麼做，我再接著做。",
                tid)
        linear_comment(cid, f"🤖 這張卡有決策關卡（{why}），先不自動開工，等負責人指示")
        log(f"⏸️ {cid} 有決策關卡（{why}），已開討論串等回覆")
    else:
        if rec.get("why") != why:
            gates[cid] = {"why": why, "asked_at": dt.datetime.now().isoformat(timespec="seconds")}
            save_gate_state(app, gates)
        log(f"⏸️ {cid} 有決策關卡（{why}），已經問過了，等回覆中")
    return False, ""


def tick():
    lk = lock_or_exit()
    if not workspace_ready():
        return
    recover_orphans()
    items = []
    for app in APPS.values():
        # 磁碟不可達就跳過這個 app，不要卡住整輪
        if not repo_reachable(app):
            continue
        try:
            subprocess.run(["git", "-C", app["repo_dir"], "fetch", "-q", "origin", "main"],
                           timeout=120)
        except subprocess.TimeoutExpired:
            log(f"⚠️ {app['name']}：git fetch 逾時，跳過這個 app")
            continue
        for it in pr_feedback(app):
            items.append((app, it))
        new, done, done_file = merged_followups(app)
        for p in new:
            items.append((app, f"C. 已合併：PR {p['url']}（分支 {p['headRefName']}）。把對應 Linear 卡改成 Done、拿掉「{CFG['REVIEW_LABEL']}」、留言「🤖 已合併，會跟下一次 release 一起發」；移除這個分支的本機 worktree（`git worktree remove`，有未提交的改動就不要刪）。"))
            done.add(p["url"])
        done_file.write_text(json.dumps(sorted(done)))

    projects = "、".join(f"「{a['linear_project']}」" for a in APPS.values())
    # 直接查 Linear，不跑模型：查卡是純資料篩選，GraphQL 更快更準。
    by_project = {a["linear_project"]: a for a in APPS.values()}
    # 沒有掛 project 的卡也要有人接：apps.json 每個 app 可以用 "cards" 指定
    # 額外的卡號（例如「好多事」的需求卡 OTT-459／OTT-460 掛在 costco 上）。
    extra_cards = {}
    for key, a in APPS.items():
        for cid in (a.get("cards") or []):
            extra_cards[cid.upper()] = key
    todo_cards = linear_todo_cards(list(by_project), extra_cards)

    # 決策關卡要先判斷、而且不能佔掉本輪的工作名額。
    # 舊做法是在 items[:MAX_ITEMS_PER_TICK] 切片裡才判斷 → 兩張有關卡的卡
    # 每 20 分鐘吃掉 2 個名額然後 continue，後面的卡（OTT-280）永遠輪不到。
    gated_cards = []
    ready_cards = []
    for card in todo_cards:
        app = by_project.get(card["project"]) or APPS.get(card.get("app_key") or "")
        if not app:
            continue
        # 卡上已經標「待審」= 上一輪做完等人看，不重複接。
        if CFG.get("REVIEW_LABEL") in (card.get("labels") or []):
            log(f"  略過 {card['id']}：已有「{CFG['REVIEW_LABEL']}」標籤")
            continue
        card["_app"] = app
        if detect_decision_gate(card)[0]:
            gated_cards.append(card)
        else:
            ready_cards.append(card)

    # 有關卡的卡：開串問，但不佔工作名額，也不洗版。
    for card in gated_cards:
        if not repo_reachable(card["_app"]):
            log(f"⚠️ 略過 {card['id']} 的關卡詢問：repo 讀不到")
            continue
        ok, reply = handle_decision_gate(card["_app"], card,
                                         detect_decision_gate(card)[1], todo_cards)
        if ok:
            card["_owner_reply"] = reply
            ready_cards.append(card)

    for card in ready_cards:
        # 熱迴圈防護：這張卡最近被 codex 擋太多次就先不自動重試。
        # 被擋代表「codex 覺得還要人拍板」，再跑一次結果一樣，
        # 每 20 分鐘燒一次 codex 沒有意義。等人回覆或過了退避期再說。
        skip, tries, at = block_backoff_hit(card["_app"], card["id"])
        if skip:
            log(f"  略過 {card['id']}：已被擋 {tries} 次（{at}），退避中不自動重試，等負責人回覆")
            continue
        items.append((card["_app"], f"A. 新卡：Linear {card['id']} — {card['title']}"))

    if not items:
        log("沒事")
        return
    for app, item in items[: int(CFG["MAX_ITEMS_PER_TICK"])]:
        # 磁碟不可達就跳過這張卡。不能只在前面跳過 app：
        # 新卡是從 Linear 撿的，會撿到壞磁碟上那個 project 的卡，
        # 然後 rex 就在讀不到的目錄裡卡住（實測卡了 4 分鐘）。
        if not repo_reachable(app):
            log(f"⚠️ 略過 {app['name']} 的工作：repo 讀不到（磁碟可能斷線）")
            continue
        log(f"處理 {app['name']}：{item}")
        # 每張卡開一個 Discord 討論串，後續回報都集中在那個串裡
        # 卡號可能出現在 item 文字裡（"Linear OTT-276"），
        # 也可能只出現在分支名裡（"分支 ott-276-social-review"），
        # 所以大小寫不敏感、兩種格式都要認。
        card_id = card_id_of(item) or card_id_by_branch(app, item)
        if not card_id:
            log(f"  ⚠️ 抓不到卡號，這則回報只能留在頻道：{item[:120]}")
        thread_id = None
        if card_id:
            thread_id = thread_for(app, card_id)
            if not thread_id:
                thread_id = notify_mod.open_thread(f"{app['name']} {card_id}")
                if thread_id:
                    remember_thread(app, card_id, thread_id)
        # 討論串跟卡號一定要對得上才開工。
        # 錯一次就出事：2026-12-10 有人在 OTT-460 的討論串裡，
        # 把 OTT-459 的 PR 一起合了（459 的討論串是另一個串）。
        # 所以這裡硬性檢查 —— 對不上就不開工、不回報，改回報到主頻道讓人知道。
        if thread_id:
            mapped = thread_card_id(thread_id)
            if mapped and mapped != card_id:
                log(f"  ⚠️ 討論串 {thread_id} 對應的是 {mapped}，不是 {card_id}，略過這張卡")
                notify_thread(
                    f"⚠️ 略過 {card_id}：這個討論串綁的是 {mapped}，"
                    f"怕動到別張卡。{card_id} 應該在別的討論串。", thread_id)
                continue
        notify_thread(f"🚀 開始做：{app['name']} — {item}", thread_id)
        # Linear 卡片：runner 自己更新（Codex 沒有 Linear MCP，文字裡給它 Linear CLI 也沒權限）
        if card_id and item.startswith("A."):
            linear_set_state(card_id, "In Progress")
            # 之前被標「卡住」= 上一輪停在等回覆。現在有人回覆了、真的要開工，
            # 拿掉這個標籤，不然卡片會一直看起來是壞的。
            linear_labels(card_id, remove=[CFG.get("BLOCKED_LABEL")])
            linear_comment(card_id, "🤖 開始做了")
        # 執行層：rex 跑 Claude Code（2026-12-10 從 codex 換成 claude）。
        # claude -p 的輸出是純文字（--output-format text），不是 JSON，
        # 所以自己從裡面抓 RESULT / PR / SHOT。
        # 卡片內容要帶進去：claude 沒有 Linear 存取權限，
        # 拿不到描述和留言就會回 blocked（實測 OTT-375 就是這樣卡住的）。
        item_for_prompt = item
        if card_id:
            full = next((c for c in todo_cards if c["id"] == card_id), None)
            if full:
                item_for_prompt = item + "\n\n" + format_card_for_prompt(full)
                if full.get("_owner_reply"):
                    item_for_prompt += (
                        "\n\n**負責人已在 Discord 討論串回覆（這是已拍板的決定，照這份指示做，"
                        "不要再拿同一個問題回來問）**：\n"
                        + full["_owner_reply"])
        # tag 帶卡號：rex 視窗裡的 block 名稱要看得出是哪張卡，
        # 對應到 Discord 討論串才找得到。
        run = rex_claude(fill("work.md", ITEM=item_for_prompt, **app_vars(app)),
                         app["repo_dir"], int(CFG["WORK_TIMEOUT_SEC"]),
                         tag=f"work-{app['key']}-{card_id or 'nocard'}",
                         thread_id=thread_id, card_id=card_id)
        raw = (run or {}).get("raw") or ""
        result = extract_result(raw)
        last = (result.strip().splitlines() or ["(沒有輸出)"])[-1][:300]
        log("  " + last)
        # RESULT 裡有 PR 連結就一起回報
        pr_url = ""
        pm = re.search(r"https://github\.com/\S+/pull/\d+", result)
        if pm:
            pr_url = pm.group(0)
        # 判斷成功／失敗／卡住，要看 raw（整段輸出）而不是 result：
        # extract_result 會把 "RESULT: " 前綴剝掉，
        # 對 result 做 `"RESULT: blocked" in result` 永遠是 False，
        # blocked 就會被誤判成完成、卡片被推去 Done（實測 OTT-375 就是這樣）。
        low = (raw or "").lower()
        # blocked / failed 只能看「真正的那一行 RESULT」，不能全文比對。
        # codex 的輸出會回顯 prompt 裡的教學文字（例如第 101 行就寫著
        # 「然後以 `RESULT: blocked` 收尾」），全文比對會被這段說明誤觸，
        # 明明開了 PR 卻被判成 blocked（實測 OTT-459）。
        # 取決方式：找所有以 RESULT: 開頭的行，取最後一行（RESULT 規定在最後）。
        result_lines = [ln.strip().lower() for ln in (raw or "").splitlines()
                        if ln.strip().lower().startswith("result:")]
        last_result = result_lines[-1] if result_lines else ""
        blocked = last_result.startswith("result: blocked")
        failed = raw is None or last_result.startswith("result: failed")
        if last_result.startswith("result: pr"):
            blocked = False
        log(f"  判定：{last_result[:60] or '(沒有 RESULT 行)'}")
        # reply_to：截圖要接在這一輪的回報訊息下面（避免多一則通知）
        reply_to = None
        if failed:
            reply_to = notify_thread(f"{owner_tag()}⚠️ 失敗：{app['name']} — {item}\n{last}", thread_id)
            if card_id:
                linear_labels(card_id, add=[CFG["BLOCKED_LABEL"]])
                linear_set_state(card_id, "Todo")
                linear_comment(card_id, "🤖 這次沒做完，已退回 Todo 等下次接手")
        elif blocked:
            # 做到決策關卡就停：等人點頭，不越關。
            reply_to = notify_thread(f"{owner_tag()}⏸️ 等負責人點頭：{app['name']} — {item}\n{last}", thread_id)
            if card_id:
                # blocked = 還沒做完，不能標「待審」：
                # 「待審」是「PR 開了等人看」的意思，而這裡根本沒有 PR。
                # 標了會出兩個問題：
                #   1. 下次 tick 看到「待審」就略過這張卡（見上方略過邏輯）→ 永遠不再接；
                #   2. 卡片顯示 In Review，讓人以為有東西可以看，其實沒 PR。
                # 所以 blocked 只標「卡住」，留在 Todo，等負責人回覆後重來。
                linear_labels(card_id, add=[CFG["BLOCKED_LABEL"]],
                              remove=[CFG.get("REVIEW_LABEL") or "待審"])
                linear_set_state(card_id, "Todo")
                linear_comment(card_id, "🤖 做到決策關卡停下來了，等你點頭")
                # 記被擋次數：連續被擋太多次就不自動重試（熱迴圈）
                bs = load_block_state(app)
                prev = (bs.get(card_id) or {}).get("tries") or 0
                bs[card_id] = {"tries": int(prev) + 1,
                               "at": dt.datetime.now().isoformat(timespec="seconds"),
                               "why": last[:120]}
                save_block_state(app, bs)
                log(f"  {card_id} 已被擋 {int(prev) + 1} 次")
        else:
            tail = f"\n📋 PR：{pr_url}" if pr_url else ""
            reply_to = notify_thread(f"{owner_tag()}✅ 完成：{app['name']} — {item}\n{last}{tail}", thread_id)
            if card_id:
                linear_labels(card_id, add=[CFG["REVIEW_LABEL"]])
                # PR 開了就要進 In Review，卡留在 In Progress 會看起來像還在跑
                linear_set_state(card_id, "In Review" if pr_url else "Done")
                if pr_url:
                    linear_comment(card_id, f"🤖 PR：{pr_url}\n{last}")
                # 成功了就清掉被擋的計數，否則下次這張卡有新回饋時
                # 還在退避中，明明該做卻被跳過。
                if card_id:
                    bs = load_block_state(app)
                    if bs.pop(card_id, None) is not None:
                        save_block_state(app, bs)
        # 截圖直接上傳到 Discord（private repo 的 GitHub raw 連結在 Discord 看得到，
        # 但沒權限的人看到的是 404）
        #
        # 抓 raw 不抓 result：agent 依 prompt 規定把 SHOT: 印在 RESULT: **之前**，
        # 而 extract_result() 只截「RESULT: 那行到空行／下一個 SHOT:」之間的內容，
        # 所以 SHOT 行不在 result 裡 —— 改成抓 result 就等於永遠抓不到圖
        # （實測 2026-12-10 一張圖都沒上傳成功）。
        shots = re.findall(r"^SHOT:\s*(\S+)", raw or "", flags=re.M)
        # agent 的輸出會整段重複一次（prompt 回顯 + 最終回覆），去重但保留順序
        seen_shot, shot_list = set(), []
        for s in shots:
            if s not in seen_shot:
                seen_shot.add(s)
                shot_list.append(s)
        shots = shot_list
        if shots and thread_id:
            shot_files = []
            for s in shots:
                p = Path(s).expanduser()
                if not p.is_absolute():
                    p = Path(app["repo_dir"]) / s
                if p.exists():
                    shot_files.append(str(p))
                else:
                    log(f"  找不到截圖：{s}")
            if shot_files:
                # 截圖接在「完成/失敗」那則訊息下面，並帶 tag：
                # 負責人要在手機上直接看到圖，不是要一條 GitHub 連結。
                notify_mod.upload_images(shot_files, thread_id,
                                        f"{owner_tag()}🖼 截圖", reply_to=reply_to)



# ---------- release ----------

def release():
    lk = lock_or_exit()  # 跟 tick 共用鎖：模擬器、磁碟、建置工具不要同時搶
    # 允許用環境變數覆寫，方便測試（config.env 優先，環境變數只在有設時生效）
    hour = int(os.environ.get("RELEASE_HOUR_OVERRIDE", CFG.get("RELEASE_HOUR", 21)))
    if dt.datetime.now().hour < hour:
        return
    if not workspace_ready():
        return
    for key, app in APPS.items():
        if not app.get("release_card"):  # 沒設發版卡的 App 只接卡、不自動發版
            continue
        stamp = STATE / f"{key}.release_date"
        if stamp.exists() and stamp.read_text().strip() == str(dt.date.today()):
            continue
        repo = app["repo_dir"]
        # 磁碟斷線時 git fetch 會永遠卡住（不回來也不報錯），
        # 整個 release 就停在那裡，lock 擋住後面所有 tick。
        # 先探一次 repo，讀不到就跳過這個 app。
        if not repo_reachable(app):
            log(f"⚠️ 略過 {app['name']} 的發版：repo 讀不到（磁碟可能斷線）")
            continue
        try:
            subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", "main"], timeout=120)
        except subprocess.TimeoutExpired:
            log(f"⚠️ {app['name']}：git fetch 逾時 120s，跳過這個 app")
            continue
        head = subprocess.run(["git", "-C", repo, "rev-parse", "origin/main"],
                              capture_output=True, text=True).stdout.strip()
        last_file = STATE / f"{key}.last_release"
        last = last_file.read_text().strip() if last_file.exists() else head
        logs = subprocess.run(["git", "-C", repo, "log", "--first-parent", "--format=%h %s",
                               f"{last}..{head}"], capture_output=True, text=True).stdout.strip()
        real = [l for l in logs.splitlines() if not RELEASE_SKIP.search(l)]
        if not real:
            log(f"{app['name']}：main 沒有新東西，不發")
            stamp.write_text(str(dt.date.today()))
            continue
        log(f"{app['name']}：{len(real)} 個新 commit，開始發版")
        out = claude(fill("release.md", LAST_SHA=last, HEAD_SHA=head, LOG=logs, **app_vars(app)),
                     CFG["WORK_MODEL"], int(CFG["RELEASE_TIMEOUT_SEC"]), tag=f"release-{key}")
        result = (out or {}).get("result", "")
        if f"RELEASED_SHA: {head}" in result:
            last_file.write_text(head)
        stamp.write_text(str(dt.date.today()))  # 失敗也不重試到明天，免得一直重打包；問題留在 release 卡
        log("  " + (result.strip().splitlines() or ["(沒有輸出)"])[-1][:300])


def status():
    for key, app in APPS.items():
        last = (STATE / f"{key}.last_release").read_text().strip() if (STATE / f"{key}.last_release").exists() else "-"
        day = (STATE / f"{key}.release_date").read_text().strip() if (STATE / f"{key}.release_date").exists() else "-"
        print(f"{app['name']}: 上次發版 main={last[:8]}  最後檢查日={day}")
    print(f"工作目錄: {WORKSPACE}（{'在' if Path(WORKSPACE).is_dir() else '不存在'}）")
    print(f"log: {LOGS}")


# ---------- merge ----------

def merge_pr(repo, number, method="squash"):
    """合併一個 PR。回傳 (ok, message)。"""
    cmd = ["gh", "pr", "merge", str(number), "-R", repo, f"--{method}", "--delete-branch"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=run_env())
    ok = p.returncode == 0
    msg = (p.stdout or p.stderr or "").strip().splitlines()
    return ok, (msg[-1][:300] if msg else ("成功" if ok else "失敗"))


def merge_by_card(card_id, method="squash"):
    """依 Linear 卡號找該卡對應的 PR 並合併。回傳 (ok, message)。"""
    m = re.search(r"(OTT-\d+)", card_id or "")
    if not m:
        return False, "看不出卡號"
    key = m.group(1).lower()
    found = []
    for app in APPS.values():
        prs = gh_json(["pr", "list", "-R", app["github"], "--state", "open",
                       "--search", f"head:{key}-", "--json", "number,url,title,headRefName"]) or []
        for p in prs:
            found.append((app, p))
    if not found:
        return False, f"找不到 {key} 對應的開啟中 PR"
    if len(found) > 1:
        nums = ", ".join(f"#{p['number']}" for _, p in found)
        return False, f"{key} 有多個開啟中的 PR（{nums}），請指定 PR 號碼"
    app, pr = found[0]
    ok, msg = merge_pr(app["github"], pr["number"], method)
    if ok:
        log(f"已合併 {app['github']} PR #{pr['number']}：{msg}")
        # 通知到該卡的討論串
        tid = thread_for(app, m.group(1))
        notify_thread(f"🔀 已合併 PR #{pr['number']}：{pr['url']}\n{msg}", tid)
    else:
        log(f"合併失敗 {app['github']} PR #{pr['number']}：{msg}")
        tid = thread_for(app, m.group(1))
        notify_thread(f"⚠️ 合併失敗 PR #{pr['number']}：{msg}", tid)
    return ok, msg


def cmd_merge(argv):
    """用法：runner.py merge <卡號或PR號碼> [squash|merge|rebase]"""
    if not argv:
        print("用法：runner.py merge <OTT-123 或 123> [squash|merge|rebase]")
        return 2
    target = argv[0]
    method = argv[1] if len(argv) > 1 else "squash"
    if method not in ("squash", "merge", "rebase"):
        print("method 只能是 squash / merge / rebase")
        return 2
    if re.fullmatch(r"(OTT-)?\d+", target, flags=re.I) and not target.upper().startswith("OTT-"):
        # 純數字：先找是哪個 repo 的 PR
        num = target
        found = []
        for app in APPS.values():
            data = gh_json(["pr", "view", num, "-R", app["github"], "--json", "number,url,state"]) or []
            if data:
                found.append((app, data[0]))
        if not found:
            print(f"找不到 PR #{num}")
            return 1
        app, pr = found[0]
        ok, msg = merge_pr(app["github"], pr["number"], method)
    else:
        ok, msg = merge_by_card(target, method)
    print(("✅ " if ok else "❌ ") + msg)
    return 0 if ok else 1


def show_prompt():
    if len(sys.argv) < 4 or sys.argv[3] not in APPS:
        sys.exit(f"用法：runner.py prompt <work|release|check> <{'|'.join(APPS)}>")
    name, app = sys.argv[2], APPS[sys.argv[3]]
    extra = {"ITEM": "A. 新卡：Linear XXX-1", "LAST_SHA": "<上次>", "HEAD_SHA": "<現在>", "LOG": "<commit 列表>",
             "PROJECTS": "、".join(f"「{a['linear_project']}」" for a in APPS.values())}
    print(fill(f"{name}.md", **extra, **app_vars(app)))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "merge":
        sys.exit(cmd_merge(sys.argv[2:]))
    {"tick": tick, "release": release, "status": status, "prompt": show_prompt}[cmd]()
