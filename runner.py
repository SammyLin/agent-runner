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
import subprocess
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
    # 工作 shell 的 CLAUDE_CODE_OAUTH_TOKEN 會蓋掉本機 OAuth 憑證，讓 claude -p 直接
    # 401 token_revoked（而 claude auth status 還說已登入）。拿掉它就會走本機憑證。
    if env.pop("CLAUDE_CODE_OAUTH_TOKEN", None):
        log("已移除環境變數 CLAUDE_CODE_OAUTH_TOKEN，改用本機 OAuth 憑證")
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


def tick():
    lk = lock_or_exit()
    if not workspace_ready():
        return
    items = []
    for app in APPS.values():
        subprocess.run(["git", "-C", app["repo_dir"], "fetch", "-q", "origin", "main"])
        for it in pr_feedback(app):
            items.append((app, it))
        new, done, done_file = merged_followups(app)
        for p in new:
            items.append((app, f"C. 已合併：PR {p['url']}（分支 {p['headRefName']}）。把對應 Linear 卡改成 Done、拿掉「{CFG['REVIEW_LABEL']}」、留言「🤖 已合併，會跟下一次 release 一起發」；移除這個分支的本機 worktree（`git worktree remove`，有未提交的改動就不要刪）。"))
            done.add(p["url"])
        done_file.write_text(json.dumps(sorted(done)))

    projects = "、".join(f"「{a['linear_project']}」" for a in APPS.values())
    schema = {"type": "object", "properties": {
        k: {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "project": {"type": "string"}}, "required": ["id", "project"]}}
        for k in ("todo", "replied")}, "required": ["todo", "replied"]}
    chk = claude(fill("check.md", PROJECTS=projects), CFG["CHECK_MODEL"], 300, schema=schema,
                 tools=["mcp__claude_ai_Linear__list_issues", "mcp__claude_ai_Linear__list_comments",
                        "mcp__claude_ai_Linear__get_issue"], tag="check")
    found = (chk or {}).get("structured_output") or {"todo": [], "replied": []}
    by_project = {a["linear_project"]: a for a in APPS.values()}
    for kind, label in (("replied", "B. 回饋：Linear 卡 {id} 有負責人的新留言"),
                        ("todo", "A. 新卡：Linear {id}")):
        for card in found.get(kind, []):
            app = by_project.get(card["project"])
            if app:
                items.append((app, label.format(id=card["id"])))

    if not items:
        log("沒事")
        return
    for app, item in items[: int(CFG["MAX_ITEMS_PER_TICK"])]:
        log(f"處理 {app['name']}：{item}")
        # 每張卡開一個 Discord 討論串，後續回報都集中在那個串裡
        card_id = ""
        m = re.search(r"(OTT-\d+)", item)
        if m:
            card_id = m.group(1)
        thread_id = None
        if card_id:
            thread_id = thread_for(app, card_id)
            if not thread_id:
                thread_id = notify_mod.open_thread(f"{app['name']} {card_id}")
                if thread_id:
                    remember_thread(app, card_id, thread_id)
        notify_thread(f"🚀 開始做：{app['name']} — {item}", thread_id)
        out = claude(fill("work.md", ITEM=item, **app_vars(app)),
                     CFG["WORK_MODEL"], int(CFG["WORK_TIMEOUT_SEC"]), tag=f"work-{app['key']}")
        result = (out or {}).get("result", "")
        last = (result.strip().splitlines() or ["(沒有輸出)"])[-1][:300]
        log("  " + last)
        # RESULT 裡有 PR 連結就一起回報
        pr_url = ""
        pm = re.search(r"https://github\.com/\S+/pull/\d+", result)
        if pm:
            pr_url = pm.group(0)
        if (out or {}).get("is_error"):
            notify_thread(f"⚠️ 失敗：{app['name']} — {item}\n{last}", thread_id)
        else:
            tail = f"\n📋 PR：{pr_url}" if pr_url else ""
            notify_thread(f"✅ 完成：{app['name']} — {item}\n{last}{tail}", thread_id)
        # 截圖直接上傳到 Discord（private repo 的 GitHub raw 連結在 Discord 看得到，
        # 但沒權限的人看到的是 404）
        shots = re.findall(r"^SHOT:\s*(\S+)", result, flags=re.M)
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
                notify_mod.upload_images(shot_files, thread_id, "🖼 截圖")



# ---------- release ----------

def release():
    lk = lock_or_exit()  # 跟 tick 共用鎖：模擬器、磁碟、建置工具不要同時搶
    if dt.datetime.now().hour < int(CFG.get("RELEASE_HOUR", 21)):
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
        subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", "main"])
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
