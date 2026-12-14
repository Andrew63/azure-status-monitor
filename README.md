# Azure 狀態監控（第一階段）

讀取 Azure 公開狀態頁的 RSS（`https://azure.status.microsoft/status/feed/`），在**新事件、事件更新、事件解除、長時間未解除**時，透過 **LINE 與 Email** 通知你。

## 範圍與限制

- 只涵蓋 Azure 公開狀態頁上的**大範圍事件**。只影響特定客戶或訂閱的事件不會出現在這裡（第二階段處理）。
- **RSS 事件格式尚未用真實事件驗證。** 撰寫時 feed 是空的（沒有事件）。程式同時支援兩種解除偵測：標題出現 Resolved／Mitigated，或項目從 feed 消失連續 2 次。第一次出現真實事件時，請核對通知內容與解除通知是否合理。
- 不涵蓋 M365。

## 運作方式

每 10 分鐘執行一次：讀 RSS，與 `state/state.json` 比對，有變化才通知，通知成功後才更新狀態（失敗會在下一輪重試）。

| 情況 | 行為 |
|---|---|
| 新事件 | 通知一次 |
| 內容更新 | 每次更新通知一次 |
| 解除（標題標示，或項目消失 2 次） | 通知一次 |
| 超過 2 小時未解除 | 重複提醒（每 2 小時） |
| RSS 連續 3 次讀取或解析失敗 | 警示一次；恢復後通知一次 |
| 每天 09:00（台北）後第一次執行 | 只用 Email 發心跳 |
| 第一次看到、且 24 小時前就已解除的事件 | 只記錄，不通知（避免首次執行洗版） |

## 部署（GitHub Actions）

1. 建立一個**私人**儲存庫，上傳本資料夾所有內容。
   - 建議用私人儲存庫。公開儲存庫在 60 天沒有活動時，GitHub 會停用排程（此為我的印象，請以 GitHub 官方文件為準）。
2. 儲存庫 → Settings → Secrets and variables → Actions，新增以下 Secrets（見下方設定）。
3. Actions 頁籤 → `azure-status-monitor` → Run workflow，勾選 **send_test** 後執行，確認 LINE 與 Email 都收到測試通知；再不勾選執行一次，確認正常檢查成功。
4. 到儲存庫 Settings → Actions → General → Workflow permissions，確認允許讀寫。

### LINE 設定

1. 到 LINE Developers Console 建立 Provider 與 **Messaging API** channel。
2. 在 channel 的 Messaging API 頁籤發行 **Channel access token（long-lived）** → `LINE_CHANNEL_ACCESS_TOKEN`。
3. 用手機加入該官方帳號為好友（掃 QR code）。
4. 在 channel 的 Basic settings 找到 **Your user ID**（U 開頭）→ `LINE_TO`。多人用逗號分隔，每個人都要先加好友。
5. 注意免費方案的每月訊息額度（請在 LINE Official Account Manager 確認目前方案）。本程式的每日心跳只走 Email，不消耗 LINE 額度。

### Email 設定

用 SMTP 即可。**建議使用不依賴 M365 的信箱服務**（例如 Gmail 應用程式密碼、SendGrid、Amazon SES），否則 M365 故障時通知信可能一起受影響。

| Secret | 範例 |
|---|---|
| `SMTP_HOST` | `smtp.gmail.com` |
| `SMTP_PORT` | `465`（SSL）或 `587`（STARTTLS） |
| `SMTP_USER` / `SMTP_PASSWORD` | 帳號與應用程式密碼 |
| `MAIL_FROM` | 寄件人（預設用 `SMTP_USER`） |
| `MAIL_TO` | 收件人，多人用逗號分隔 |

只設其中一個管道也能運作，兩個都設則同時發送，任一成功就算通知成功。

### 可選：外部存活監控（強烈建議）

註冊 healthchecks.io 之類的服務，把 ping 網址設為 `HEALTHCHECK_URL`。每次成功執行會 ping 一次，超過設定時間沒收到就由該服務通知你。這樣就算 GitHub 排程停了，你也會知道。

### 可調整參數（環境變數，皆有預設值）

`FEED_URL`、`TIMEZONE`(Asia/Taipei)、`RECENT_HOURS`(24)、`REMIND_HOURS`(2)、`MISSING_RUNS`(2)、`FAILURE_ALERT_RUNS`(3)、`HEARTBEAT_HOUR`(9)。要修改請在 workflow 的 `env:` 加上。

## 本機測試

```bash
python3 -m unittest discover -s tests -v        # 單元測試
python3 monitor.py --dry-run --feed-file samples/active.xml --state /tmp/s.json
```

`--dry-run` 只印出通知，不發送也不寫狀態。

## 改放到 VPS（替代方案）

```cron
*/10 * * * * cd /opt/azure-status-monitor && env LINE_CHANNEL_ACCESS_TOKEN=... python3 monitor.py >> monitor.log 2>&1
```

狀態檔存在 `state/state.json`，不需要資料庫。
