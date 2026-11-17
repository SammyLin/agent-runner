只查資料，不要修改任何東西。用 Linear 工具查 team「{{LINEAR_TEAM}}」：

1. todo：狀態是 Todo（unstarted）、標籤含「{{TRIGGER_LABEL}}」、project 是 {{PROJECTS}} 其中之一的卡。
2. replied：狀態是 In Progress、標籤含「{{TRIGGER_LABEL}}」的卡裡，最新一則留言**不是**以「🤖」開頭（代表負責人回了話）。最新留言以 🤖 開頭的不要列（Claude 已經回過了）。

每張卡回傳 id（例如 ABC-123）與 project 名稱。沒有就回空陣列。
