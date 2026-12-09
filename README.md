# agent-runner

在自己的 Mac 上無人看管地跑 [Claude Code](https://claude.com/claude-code)：Linear 卡片進來 → Claude 開 worktree 實作、開 PR → 你在 PR 或卡片上留言，它下一輪接著改 → 合併後每天自動發測試版。

## 它做什麼

- **`runner.py tick`**（建議每 20 分鐘）
  - 找 Linear 上標了 `TRIGGER_LABEL`、狀態是 Todo 的卡，叫 Claude 做，開 PR。
  - 找你在 PR 或卡片上的新留言（不是 🤖 開頭的就是你寫的），叫 Claude 照著改。
  - PR 合併後把卡改成 Done、清掉 worktree。
- **`runner.py release`**（建議每小時）
  - 過了 `RELEASE_HOUR`、今天還沒發過，而且 main 有新 commit，就照 App 的 `release_steps` 打包上傳，在發版卡留言。
  - 會讓正式使用者看到的動作（送審、正式版、正式部署）一律先在卡上問你，除非 `release_rules` 寫明不用問。
- **`runner.py status`**：各 App 上次發版到哪。
- **`runner.py prompt <work|release|check> <app>`**：印出組好的提示詞，改設定後用來檢查。

Claude 用你的帳號留言，所以它寫的每則留言都以「🤖 」開頭，下一輪才分得出誰寫的。

## 需要

- macOS、Python 3、`git`、[GitHub CLI](https://cli.github.com/)（已登入）
- Claude Code CLI（`claude`），並接好 Linear 連接器（工具名稱 `mcp__claude_ai_Linear__*`）

## 安裝

```sh
git clone git@github.com:SammyLin/agent-runner.git ~/agent-runner
cd ~/agent-runner
cp config.example.env config.env   # 改成你的 Linear team、標籤、模型、WORKSPACE
cp apps.example.json apps.json     # 每個 repo 一筆
./runner.py status
./runner.py prompt work myapp      # 看提示詞組得對不對
./install-launchd.sh               # 裝成排程（label 前綴可當參數傳）
```

## 設定

個人的東西都不進 git（見 `.gitignore`）：

| 檔案 | 內容 |
|---|---|
| `config.env` | 稱呼、Linear team 與標籤、模型、逾時、發版時間、`WORKSPACE`、金鑰檔路徑 |
| `apps.json` | 每個 repo：Linear 專案、本機路徑、GitHub、發版卡，以及這個 App 的建置測試（`work_notes`）、發版步驟（`release_steps`）、發版授權（`release_rules`） |
| `prompts.local/` | 放同名檔就會蓋過 `prompts/` 的範本 |
| `state/`、`logs/` | 執行紀錄 |

沒有 `release_card` 的 App 只接卡、不自動發版。

`SECRET_ENV_FILE` 填你放金鑰的 shell 檔（例如 `~/.zshrc.local`），執行 claude、gh 前會先 source；金鑰本身不會寫進這個 repo 或任何紀錄。

## 注意

- launchd 起的程式讀 USB 外接碟會被 macOS 隱私權限擋（`Operation not permitted`）。`WORKSPACE` 或 repo 放在外接碟的話，建議另外裝一份專用的 python（例如 `uv python install 3.12 --install-dir ~/.agent-runner-python`），只把它加進「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」，再用 `PYTHON=<那份 python> ./install-launchd.sh` 安裝，範圍比開放 `/usr/bin/python3` 小。
- `pr-shot.sh` 會把截圖推到各 repo 的 `pr-assets` 分支，再貼進 PR。
