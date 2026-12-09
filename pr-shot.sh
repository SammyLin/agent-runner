#!/bin/zsh
# 把截圖推到 repo 的 pr-assets/<卡號> 分支（不進 main），印出可以貼進 PR 的 markdown。
#
# 用法：pr-shot.sh <owner/repo> <分支名> <圖檔...>
#   <分支名> 應該是 Linear 卡號（例如 ott-388）。圖會放在 pr-assets/<分支名> 分支的根目錄。
#
# 遠端 ref 命名規則：GitHub 不允許同時存在 refs/heads/pr-assets 與 refs/heads/pr-assets/xxx，
# 所以「每張卡一個分支」是唯一可行的佈局，不要改成單一 pr-assets 分支加子目錄。
#
# push 失敗必須讓呼叫者知道（exit 1）——之前 push 失敗卻印出 markdown 且 exit 0，
# 會讓 agent 以為圖已經上傳。
set -euo pipefail

repo=$1 branch=$2; shift 2
if [ $# -eq 0 ]; then
  print -u2 "用法：pr-shot.sh <owner/repo> <分支名> <圖檔...>"
  exit 2
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

target="pr-assets/$branch"
remote="https://github.com/$repo.git"

if git ls-remote --exit-code --heads "$remote" "$target" >/dev/null 2>&1; then
  git clone -q --depth 1 --branch "$target" "$remote" "$tmp/a"
  git -C "$tmp/a" remote set-url origin "$remote"
else
  git init -q -b "$target" "$tmp/a"
  git -C "$tmp/a" remote add origin "$remote"
fi

for f in "$@"; do
  [ -f "$f" ] || { print -u2 "找不到檔案：$f"; exit 2; }
  cp "$f" "$tmp/a/"
done

git -C "$tmp/a" add -A
if git -C "$tmp/a" diff --cached --quiet; then
  print -u2 "pr-shot：沒有新檔案要上傳"
  exit 2
fi
git -C "$tmp/a" -c user.name="the3mi" -c user.email="the3mi@users.noreply.github.com" \
    commit -qm "截圖：$branch"

ok=0
for i in 1 2 3; do
  if git -C "$tmp/a" push -q origin "$target"; then ok=1; break; fi
  sleep $((i*3))
done
if [ $ok -ne 1 ]; then
  print -u2 "pr-shot：push 到 $target 失敗，圖沒有上傳，PR 不要貼圖片連結"
  exit 1
fi

for f in "$@"; do
  n=${f:t}
  print "![${n:r}](https://github.com/$repo/blob/$target/${n// /%20}?raw=true)"
done
