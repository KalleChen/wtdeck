# WTDeck

用終端機檢視 Git worktree、切換工作目錄，或清理已合併的工作。可在一般終端機使用，無需 Rex、Worktrunk 或背景服務。

## Dependencies

| 工具 | 用途 |
|---|---|
| Python 3.9+、Git | 基本盤點，僅用 Python 標準函式庫。Git 需支援 `worktree list --porcelain -z`。 |
| du | 用 `du -sk` 估算各 worktree 的磁碟用量。無法讀取時顯示 `?`。 |
| fzf | 互動介面需要支援 `--listen` 的 Unix socket 及 `--id-nth`，本機驗證版本 0.73.1。純文字與 JSON 不需要 fzf。 |
| zsh | 載入 `wtdeck.zsh` 後 Enter 可切換目前 shell 的目錄。 |
| GitHub CLI（gh） | 查詢 github.com 的 PR，需有對應的 repo 讀取權限。 |
| Docker Desktop、Docker CLI | 顯示和檢查本機 Compose 資源。清理目前使用 macOS 的 desktop-linux、`~/.docker/run/docker.sock` 和 `/usr/local/bin/docker`。 |
| lsof | 清理前檢查目前使用者的程序是否占用工作目錄或檔案。 |
| Rex（選用） | 若 PATH 有 rex，會額外檢查 pane、工作目錄與恢復紀錄。不會啟動 Rex。只有手動強制清理經確認後會關閉預覽列出的 pane。 |
| launchd（選用） | macOS 使用者層級的每日排程。未安裝排程仍可使用 CLI。 |

單純瀏覽和切目錄不需要 GitHub、Docker 或 lsof。一般清理會檢查 PR，手動強制清理可略過 PR。兩者都必須確認 Docker 和使用狀態。缺少必要證據、已安裝的 Rex 無法查詢或清理過程發生錯誤時，會保留 checkout。完整清理功能目前以 macOS 為主。

## 安裝

先安裝 Python、Git 與 fzf。請保留整個專案，讓符號連結和 shell 整合持續有效。

```zsh
git clone https://github.com/KalleChen/wtdeck.git
cd wtdeck
mkdir -p ~/.local/bin
export PATH="$HOME/.local/bin:$PATH"
ln -s "$PWD/wtdeck.py" ~/.local/bin/wtdeck
source "$PWD/wtdeck.zsh"
wtdeck
```

若 `~/.local/bin` 尚未加入 PATH，請將上面的 `export` 一併寫入 `~/.zshrc`。要讓新的 zsh 自動載入，可在 `~/.zshrc` 加入 `source /path/to/wtdeck/wtdeck.zsh`，改成你的實際路徑。函式呼叫 `wtdeck --print-dir` 接收選取的絕對路徑，再由原本的 shell 執行 cd。若底部顯示 `Enter Print cd`，按 Enter 只會印出可複製的指令，工作目錄會保持不變。已開啟的 zsh 需先執行畫面提示的 `source` 指令，再重新執行 `wtdeck`。用 `whence -v wtdeck` 可確認是否已載入 shell function。

## 操作

| 按鍵 | 功能 |
|---|---|
| j / k、方向鍵 | 上下選取 |
| Enter | 關閉 WTDeck，切到選取的 worktree |
| Tab | 展開或縮小詳情，Shift + 方向鍵上下捲動 |
| / | 搜尋畫面上的分支或 PR。可輸入 j、k、d、q、s、/，Ctrl-U 清空。 |
| s | 按磁碟用量由大到小排序並選取第一筆，再按一次恢復原排序。掃描期間也能先切換。 |
| q | 離開並回到原目錄。原目錄已移除時留在家目錄 |
| Esc | 搜尋時回列表並保留篩選，再按一次離開 |
| d | 在列表中背景檢查選取的 worktree。搜尋時請先按 Esc。 |
| Shift+D | 在列表中預覽單筆強制清理。先核對將停止的容器、關閉的 Rex pane 和清理範圍。 |
| y / n | 看到 CONFIRM 後在原列按 y 確認移除，或按 n 取消。不必按 Enter。 |
| Ctrl-R | 略過快取，重新盤點並量測全部目錄 |

```sh
wtdeck list                  # 全部 linked worktree
wtdeck list --sort size      # 磁碟用量由大到小，未知排最後
wtdeck list --refresh        # 強制重新量測容量
wtdeck list --active         # 有執行中的容器或 Rex pane
wtdeck list --merged         # 分支或 detached 提交有關聯的已合併 PR
wtdeck list --cleanup        # 僅列 AUTO 範圍與保留原因
wtdeck list --merged --json  # 篩選可組合
wtdeck doctor                # 排程、失效登記、未配對容器與資料來源
wtdeck cleanup               # 唯讀預覽整個 AUTO 範圍
```

### 快取與更新

重新開啟時先顯示最近 24 小時內的畫面快照，標示 `Cached` 和時間，略過已消失的目錄。每次都會在背景重新查 Git、GitHub、Docker、Rex 和清理資格。PR 與各列結果會分批顯示，不必等所有目錄都量完。首次開啟或沒有可用快照時從本機盤點開始。互動更新使用暫存目錄內的私人 Unix socket，離開時關閉，不需要常駐服務。

容量按路徑快取 30 分鐘。repo、分支、HEAD、目錄識別或根目錄修改時間變更會觸發重算。深層檔案變動可能延後反映，可按 `Ctrl-R` 或執行 `wtdeck list --refresh`。快取存放在 `$XDG_CACHE_HOME/wtdeck`，預設為 `~/.cache/wtdeck`。檔案僅供目前使用者讀寫，可能包含本機路徑、PR、容器和 pane 名稱。快取只用於顯示，不會授權刪除。

SIZE 是各 checkout 目錄用量的估計值，K、M、G 採 1024 進位，JSON 的 `size_bytes` 使用 byte，無法量測時為 `null`。共用檔案、硬連結和檔案系統快照會影響實際釋出的容量，Docker 資源另計。

DOCKER 是執行中／全部容器，REX 是匹配的 pane 數。PR 的 ≠ 表示 HEAD 或來源不同，或無法驗證 detached 提交。exact 僅計入唯一、同來源、分支與 HEAD 相符的已合併 PR。

## 清理

每列各自確認。按 `d` 或 `Shift+D` 後可以繼續用 j/k、搜尋和排序。按 Tab 核對原列的路徑、檔案與資源，等到 `CONFIRM` 出現後在同一列按 `y` 確認或 `n` 取消，不必按 Enter。切到其他列無法代替原列確認。

同一個 WTDeck 畫面最多同時移除 3 筆。上方的 `3 removing · 2 queued` 表示 3 筆正在處理，另有 2 筆已確認並排隊。

- `PENDING` 等待預覽，`CHECKING` 正在檢查。預覽最多同時執行 3 筆，等待確認的列不占移除名額。
- `QUEUED` 已確認，依按 `y` 的順序開始。輪到時會用原本的預覽重新驗證，檔案或占用狀態改變就停止。
- `REMOVING` 正在重新檢查或移除。同一個 Git repo 的 worktree 共用 Git 管理目錄，最後的 Git 移除指令會逐筆執行。
- 成功後該列消失。`BLOCKED` 或 `FAILED` 會在原列顯示原因，其他工作繼續執行。

**按 y 後無法撤回。** 離開或重新整理會取消未確認的預覽，並等所有已確認的工作完成，包含排隊中的項目。並行限制只適用於同一個 WTDeck 程序，不涵蓋其他視窗或獨立排程。

MODE 和 CLEANUP 分開判讀。只有 `~/.worktrees/<repo>/<目錄>` 下的合法 linked worktree 屬於 AUTO，其他位置為 MANUAL。兩者均能在列表按 d 檢查選取的單筆。排程永遠只處理 AUTO。

- READY 表示通過預覽。確認前請核對完整路徑、分支、HEAD、檔案與 Docker 資源。看到 CONFIRM 後按 y 即可，無須按 Enter。
- REVIEW 表示需要檢查。按 d 先檢查單筆，核對 log、Celery 資料等 ignored 檔案後再按 y。一般分支的 PR 不唯一、來源或 HEAD 不符時會保留。
- OPEN 尚未合併，WAIT 合併未滿 72 小時。ACTIVE 表示偵測到 pane、程序或容器正在使用。請先保存工作、切離該目錄或停止相關服務，Ctrl-R 重新檢查。
- BLOCKED 表示這次清理被擋下。詳情會說明原因與處理方式。例如 `no PR · clean` 表示檔案乾淨，但一般分支沒有符合條件的 PR。按 `d` 檢查，若因檔案受保護或查無 PR 而停下，可按 Tab 查看本機變更的檔名。UNKNOWN 表示檢查不完整，可用 doctor 查看。
- 已追蹤的變更、一般 untracked 檔案、.env、local_settings.py 和自訂 settings.py 會阻擋清理。僅允許 Git 忽略的 __pycache__、.pyc、.ruff_cache、.pytest_cache、node_modules 與逐位元符合目前 HEAD 同目錄 settings.py.default 的 settings.py 自動通過。專案設定檔保護優先於快取目錄。

### 手動強制清理

在列表選取目標，按 `Shift+D`。按 Tab 核對路徑、分支、HEAD、檔案和 Docker 資源。等到 `CONFIRM` 出現後在原列按 `y`，不必按 Enter。確認前可按 `n` 取消。移除在背景執行，保留本機分支。排程和 `wtdeck cleanup --apply` 都不會使用強制清理。

強制清理略過 PR、合併等待期及 upstream 比對。若一般清理顯示 `different PR tip`，可在原列按 `Shift+D`，核對後按 `y` 移除 checkout，本機分支和提交會保留。主 checkout、`main`、`master`、detached HEAD、巢狀 repo、特殊 index、sparse checkout、鎖定或進行中的 Git 操作仍受保護。若有無法安全關閉的程序、Docker 資源歸屬不明、預覽後檔案改變或備份失敗，也會停止。

**Docker**　只有強制清理會停止執行中的容器。預覽用 `STOP + REMOVE` 列出要停止的容器名稱與 ID，已停止或尚未啟動的容器標為 `REMOVE`。按 `y` 後會用完整容器 ID 執行 `docker container stop`，確認狀態符合預期再移除。一般 `d` 與排程仍會略過執行中的服務。

- Compose 的工作目錄必須與 worktree 相符，主設定必須在該目錄內。強制清理允許額外的設定檔位於 `/private/tmp` 或系統暫存目錄，這些外部檔案不會被執行或刪除。
- 跨 checkout 共用專案、其他容器掛載目標路徑、容器設定自動移除、處於暫停或重啟等狀態時會保留 checkout。Docker Desktop 自身持有的掛載控制代碼只有在強制清理且能核對程序、掛載範圍時才會略過。
- 停機可能寫入 worktree 內的 bind mount。若檔案或容器狀態改變，清理會中止，已停止的容器不會自動重啟。檢查新檔案後再重新預覽。

**目前的 pane**　載入新版 `wtdeck.zsh` 後，從 linked worktree 啟動介面時，zsh 會暫時切到家目錄，盤點仍會包含原來的 repo。按 `q` 會回到原目錄，若已刪除則留在家目錄。按 Enter 仍會切到選取的目錄。舊的 shell 請先重新 source `wtdeck.zsh`，沒有 shell 整合時請從 worktree 外啟動。

**其他 Rex pane**　只有 `Shift+D` 會預覽要關閉的本機 pane，列出 session、window、pane ID 和前景程序。按 `y` 會關閉列出的 pane，最後一個 pane 關閉時該 window 也會關閉。請先儲存工作，**備份不包含編輯器記憶體中尚未寫入的內容**。只有歷史恢復紀錄、工作目錄無法核對、另有子程序或外部程序占用時會保留 worktree。一般 `d` 和排程都不會關閉任何 pane。

確認後先備份，按需停止專屬容器，再逐一核對並關閉 pane，最後重新檢查檔案和占用狀態。若其間有變動或關閉失敗，清理會停止，已關閉的 pane 不會自動還原。

有本機變更或要保留的 ignored 檔案時，確認後會先備份到 `~/.local/share/wtdeck/backups/` 的獨立目錄，成功時顯示路徑。備份可能含 **明文 .env 和其他機密**，請妥善保管。可重建的快取、預設設定副本及一般依賴套件不備份。

要還原時，依 `checkout.json` 記錄的 HEAD 建立乾淨的 worktree。在該目錄依序執行 `git apply --index /path/to/backup/staged.patch` 和 `git apply /path/to/backup/unstaged.patch`，略過不存在的 patch。再從備份的 `files/` 依原相對路徑取回需要的 untracked 和 ignored 檔案。

### 只允許手動確認的情況

- **套件設定**　安裝在 `.venv/lib/python*/site-packages/`、`.venv/Lib/site-packages/` 或 `node_modules/<套件>/` 的設定檔會標為 `Dependency settings`。套件設定會逐一列出，其他虛擬環境套件檔案彙總顯示。按 y 確認清理，確認後會重新核對檔案。專案本身的設定檔仍受保護。
- **Detached HEAD**　用完整 SHA 查詢 GitHub。只接受唯一、同 repo 且合併已滿 72 小時的 PR，並確認 SHA 等於 PR 的 HEAD 或出現在 PR 的提交清單中。僅有關聯、找不到提交、查詢失敗或多個 PR 都會保留。
- **Scratch**　對 GitHub 查無 PR 的 `scratch-*` 分支，檢查其 HEAD 是否已包含在本機的 `origin/main`、`origin/master` 或 `origin/develop`。詳情會列出符合的分支。WTDeck 不自動 fetch，結果取決於本機的遠端追蹤分支。單憑目錄名不會放寬一般分支的 PR 條件。

以上情況即使在 AUTO 目錄也不會因為這些新條件被排程移除。一般手動清理仍會檢查 Git、使用中的程序、Docker 和受保護的檔案。

**批次刪除**　`wtdeck cleanup --apply` 會重新掃描全部 AUTO 項目，不會詢問確認，也不受畫面篩選影響。未滿條件時略過；沒有 PR 且滿七天的 scratch 目錄只提醒。單筆和批次都會在移除前再次確認檔案、登記、使用狀態與 Docker 資源。檢查與移除不是原子操作。容器移除後若檢查失敗，可能保留 checkout 而容器已移除。

只移除符合條件的 checkout、歸屬明確且已停止或尚未啟動的容器，以及未共用的空白 Compose 預設網路。保留 branch、images 和 volumes。掛載對應記在 `~/Library/Logs/wtdeck-volumes.jsonl`。

## 盤點範圍

從目前 Git checkout、`~/Develop` 最多五層，以及 `~/.worktrees`、`~/.codex/worktrees` 最多兩層尋找 repo。到達 repo 即停止向下尋找，依 Git common directory 去重，從 Git 登記取得其他位置的 worktree。主目錄和失效登記另計。Docker 依 Compose 工作目錄、設定檔和 bind mount 配對。跨多個 checkout 的容器另列。

JSON 的 worktrees 套用篩選，summary、primary、stale、unmatched_containers 和 schedule 為整體盤點。先檢查 health 和 warnings。輸出包含本機路徑與 pane 名稱。

若有設定 `local.wtdeck-cleanup`，可用 doctor 查看最近執行結果。PENDING 表示已載入、等待首次執行，STALE 表示超過 25 小時沒有新的成功紀錄。每日排程的 log 位於 `~/Library/Logs/wtdeck-cleanup.log`。安裝 CLI 不會自動註冊排程。

測試可執行 `python3 -B -m unittest -v`。移除測試使用拋棄式 Git worktree 和模擬的外部服務。
