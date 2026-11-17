#!/bin/zsh
# 把截圖放到 repo 的 pr-assets 分支（不進 main），印出可以貼進 PR 的 markdown。
# 用法：pr-shot.sh <owner/repo> <分支名> <圖檔...>
set -euo pipefail
repo=$1 branch=$2; shift 2
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if git ls-remote --exit-code --heads "https://github.com/$repo.git" pr-assets >/dev/null 2>&1; then
  git clone -q --depth 1 --branch pr-assets "https://github.com/$repo.git" "$tmp/a"
else
  git init -q -b pr-assets "$tmp/a"
  git -C "$tmp/a" remote add origin "https://github.com/$repo.git"
fi
mkdir -p "$tmp/a/$branch"
for f in "$@"; do cp "$f" "$tmp/a/$branch/"; done
git -C "$tmp/a" add -A
git -C "$tmp/a" commit -qm "截圖：$branch" || true
for i in 1 2 3 4; do git -C "$tmp/a" push -q origin pr-assets && break || sleep $((i*3)); done
for f in "$@"; do
  n=${f:t}
  print "![${n:r}](https://github.com/$repo/blob/pr-assets/$branch/${n// /%20}?raw=true)"
done
