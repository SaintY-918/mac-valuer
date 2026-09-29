# 日常操作

所有指令都要在專案根目錄執行。除了兩支 session 工具之外，一律使用虛擬環境的 Python：

```powershell
.\venv\Scripts\python.exe -m src.main
```

`export_shopee_session` 與 `restore_shopee_session` 只用標準函式庫，用哪個 Python 都行。

---

## 執行管線

```bash
python -m src.main                          # 全部來源
python -m src.main --source ptt,carousell   # 指定來源，逗號分隔
python -m src.main --skip-scrape            # 不爬蟲，只重新解析＋評分＋推播
python -m src.main --dry-run                # 只印出通過爬蟲過濾的物件
```

`--skip-scrape` 適合在修改解析邏輯後回填既有資料，不會觸發驗證碼、也不會抓到新物件。

執行完會在根目錄產生 `valuation_report.csv`。

---

## 診斷工具

| 指令 | 用途 |
|---|---|
| `python -m src.scripts.check_db` | 目前連的是哪個資料庫、各來源筆數、最後更新時間（密碼遮罩） |
| `python -m src.scripts.repair_specs` | 掃描不可能的規格值（試算，`--apply` 才寫入） |
| `python -m src.scripts.revalidate_chips` | 以現行規則重新檢驗已存的晶片（試算，`--apply` 才寫入） |
| `python -m src.scripts.revalidate_series` | 標題是 Mac mini／Studio 卻存成筆電 series 的列，清掉解析結果讓下次重解析（試算，`--apply` 才寫入） |
| `python -m src.scripts.revalidate_defects` | 以現行規則重算每一列的瑕疵判定，不用 LLM（試算，`--apply` 才寫入） |
| `python -m src.scripts.trigger_test` | 強制標記一筆物件，讓下次執行必定觸發推播 |
| `python -m src.scripts.suppress_initial_burst` | 首次部署前抑制歷史物件的爆量推播 |

### 測試 Discord 推播

```bash
python -m src.scripts.trigger_test
python -m src.main --skip-scrape
```

需要先設定 `DISCORD_WEBHOOK_URL`（Discord 頻道設定 → 整合 → Webhook）。

---

## 啟動介面

```bash
streamlit run streamlit_app.py              # Dashboard
uvicorn api.main:app --reload --port 8000   # FastAPI
```

**必須從根目錄的 `streamlit_app.py` 進入。** 直接跑 `streamlit run src/dashboard.py`
會因為 repo 根目錄不在 `sys.path` 而拋 `ModuleNotFoundError: No module named 'src'`。

Dashboard 直連 `DATABASE_URL`，不經過 FastAPI。物件以響應式卡片呈現：
視窗 ≥1800px 四欄、≥1200px 三欄、≥700px 兩欄、手機單欄。

---

## 蝦皮

### 申請聯盟行銷 Open API

免費。方向是相反的——有人透過你的連結下單，蝦皮付你佣金。

**先確認申請的是哪一個**，兩者名字很像但完全不同：

| | 蝦皮 Open Platform（賣家 API） | **蝦皮聯盟行銷 Open API** |
|---|---|---|
| 網域 | `partner.shopeemobile.com` | `open-api.affiliate.shopee.tw` |
| 對象 | 商城賣家、ERP 供應商 | 分潤計畫推廣夥伴 |
| 本專案要的 | ❌ 資格不符 | ✅ 這個 |

**流程**

1. [affiliate.shopee.tw](https://affiliate.shopee.tw/) 點「開始使用」，用既有蝦皮帳號登入
2. 填個人資料與**媒體資料**（需提供社群帳號或網站）
3. 人工審核約 **2~5 個工作天**
4. 通過後前往 `https://affiliate.shopee.tw/open_api` — **選單裡沒有這一項，要直接打網址**
5. 該頁的「聯繫我們」申請開通 Open API 權限

> ⚠️ **審核通過 ≠ 有 API 權限。** 實測後台顯示「您目前無權限申請蝦皮分潤計畫之
> Open API 金鑰。請聯繫我們以開通權限」，且「申請API金鑰」按鈕為停用狀態。
> 側邊欄的 Product Feed 同樣顯示「尚無數據」，兩條官方路徑都需對方開通。

**門檻**：任一社群平台至少 300 位好友／追蹤者，或網站具一定流量。

**拿到金鑰後先驗證覆蓋率再切換**——聯盟目錄只收錄加入計畫的賣場，
二手個人賣家是否涵蓋其中必須實測：

```bash
python -m src.scripts.probe_shopee_affiliate
python -m src.scripts.probe_shopee_affiliate --keyword "MacBook Pro 二手" --pages 2 --dump nodes.json
```

腳本會直接給出「值得切換」或「覆蓋率不足，維持瀏覽器爬蟲」的判斷。

### 收桌機（Mac mini／Mac Studio）

PTT 與旋轉拍賣已自動收桌機，不多發請求。蝦皮是關鍵字搜尋，預設只搜 `二手 MacBook`；
要收桌機在 `.env` 加關鍵字，**不需要改程式**：

```
SHOPEE_KEYWORDS=二手 MacBook,二手 Mac mini,二手 Mac Studio
```

瀏覽器路徑每個關鍵字 3 次搜尋頁載入，三個關鍵字就是 9 次——仍遠低於曾觸發驗證碼的
33 次，但 session 失效風險略增。建議桌機上線第一週先只靠 PTT 與旋轉拍賣，確認解析
沒問題再開蝦皮關鍵字。

首晚的新桌機物件可能超過 `MAX_REPAIR_CALLS_PER_RUN`（50），多出來的會自動留到隔天，
不會撞 Gemini 每日 500 次。

桌機上線後跑一次 `python -m src.scripts.revalidate_series`：蝦皮的 MacBook 搜尋以前
就會夾帶少數 Mac mini，它們被存成了 `Pro 13`。

### 蝦皮要人工滑一次驗證，大約每一到兩天

**平常不用做任何事。** `mac-valuer-shopee-verify` 這個工作排程在你登入後 3 分鐘
跑一次：先用無頭確認驗證還有效，有效就靜靜結束；失效才跳出視窗要你滑拼圖。
人在電腦前的時間才解驗證，凌晨 02:30 的抓取就能無頭跑完。

要手動跑或確認狀態：

```powershell
.\venv\Scripts\python.exe -m src.scripts.refresh_shopee_session
```

不碰資料庫、不呼叫 LLM，約 30 秒。加 `--force` 可以略過無頭探測直接開視窗。
兩個排程都由 `install_schedule.ps1` 定義，加 `-NoVerifyTask` 可以不裝登入這個。

想順便把當天資料補回來，就跑完整流程（較久，會呼叫 LLM 並推播）：

```powershell
$env:SHOPEE_HEADLESS="false"
.\venv\Scripts\python.exe -m src.main --source shopee
```

`SHOPEE_INTERACTIVE` 預設 `true`，它會停下來等你；排程設成 `false`，撞牆時直接
失敗通報，不會卡在「按 Enter」等到排程逾時。

**不必去調 headless、指紋或請求數，那些都不是原因。** 2026-09-13 實測：人滑完
驗證之後幾分鐘，無頭模式照樣讀完全部 9 個搜尋頁、每頁 60 筆
（[decisions #42](decisions.md#42-蝦皮要的是最近有人通過驗證不是-session也不是瀏覽器模式)）。
蝦皮要的是「最近有人通過驗證」，驗證的有效期大約一到兩天。

因此**蝦皮排程失敗是預期行為，不是故障**。想要連續幾天都有蝦皮資料，就得有人
每一兩天滑一次；真正的解法是等聯盟行銷 API 開通。

「session 壽命約 1-2 週」是本文件先前的錯誤記載，已更正——當初的依據是兩天
沒看到蝦皮錯誤，但那兩天其實連資料庫都沒連上，根本沒跑到爬蟲。排程日誌開頭的
「Session file is N.X days old」只代表上次成功存檔距今多久，**不是有效期限**。

### 重驗 CI 可行性

蝦皮政策若有變動，可手動觸發 `.github/workflows/shopee-ci-test.yml` 重新測試。
它不寫入資料庫、不呼叫 LLM，只回報 runner 上抓不抓得到商品。

需要 `SHOPEE_STATE_B64` secret：

```bash
python -m src.scripts.export_shopee_session --clip   # 直接複製到剪貼簿
```

**不要從終端機圈選複製**——3 KB 的字串在會折行的主控台圈選必定出錯，實測過兩次。

---

## 外部服務的額度與限制

本專案完全建構於免費方案，這是刻意的取捨。新增功能前先評估會不會撞到這些上限：

| 服務 | 限制 |
|---|---|
| Gemini | 15 RPM / 500 RPD（免費方案 Flash Lite） |
| Neon | 0.5 GB |
| Streamlit Cloud | 12 小時無人造訪即休眠；不支援自訂網域 |
| GitHub Secret | 單筆 48 KB（`SHOPEE_STATE_B64` 因此要 gzip） |

`GEMINI_RPM` 預設 13 而非 15，是刻意留餘裕——貼著上限跑，稍有抖動就會吃到 429。

### 桌機的 Discord 警報門檻

`ALERT_VFM_THRESHOLD`（預設 500）只管筆電。桌機沒有螢幕與電池，同一顆晶片的分數
天生高一截——M4 Mac mini 16GB 以全新價 19,900 計算就約 740 分——沿用 500 會每晚狂響。

桌機讀 `ALERT_VFM_THRESHOLD_DESKTOP`，**留空＝不推播**。校準步驟：

1. 桌機上線後累積約兩週資料。
2. 開 Dashboard 切到「桌機」，看圖例上的「划算 ≥ N」（即桌機 p75）。
3. 把 N 或略高的值填進 `ALERT_VFM_THRESHOLD_DESKTOP`（本機 `.env` 與 GitHub secret）。

### 更換 Gemini 模型

模型代號會被汰換，`gemini-3.5-flash-lite` 終將下架，屆時 pipeline 會直接失敗。
代號沒有寫死在程式裡，改環境變數即可，**不需要動任何程式碼**：

1. 本機改 `.env` 的 `GEMINI_MODEL`
2. GitHub Actions 改 repository secret 或 workflow 的 `env`
3. Streamlit Cloud 改 app 設定裡的 secrets

換之前先確認新模型的額度——非 Lite 的 Flash 系列免費方案只有 20 RPD，
不足以支撐每日全量解析。

---

## 提交前的個資檢查

repo 是公開的，提交出去就收不回來。檢查清單見 [`CLAUDE.md`](../CLAUDE.md)，
機械式的部分可以用 grep 掃：

```bash
# 執行前把 <> 換成要搜尋的實際值。
# 不要把真實 email 或 IP 留在這份文件裡 —— 這份文件本身也是公開的。
git ls-files | xargs grep -lniE '<你的email>|<內網IP前綴>|<你的使用者名稱>' 2>/dev/null
```

掃不到不等於乾淨——截圖、日誌貼上前要用眼睛看過。

---

## 疑難排解

| 症狀 | 原因 |
|---|---|
| `ModuleNotFoundError: No module named 'pandas'` | 用了系統 Python，要用 `.\venv\Scripts\python.exe` |
| `ModuleNotFoundError: No module named 'src'` | 不在專案根目錄，或直接跑了 `src/dashboard.py` |
| Discord 顯示 ⛔ 某來源失敗 | 訊息裡有失敗原因；蝦皮看網址：`scene=crawler_item` 是被判成爬蟲（先確認沒用 headless），`is_logged_in=false` 是 session 已作廢，重登一次 |
| Discord 顯示蝦皮 ⛔，訊息是 `BrowserType.launch: Failed to launch the browser process`（`exitCode=255`），手動開則跳出「Couldn't load XPCOM」 | Windows「智慧型應用程式控制」擋下沒有簽章的 camoufox DLL，瀏覽器根本沒開起來，跟蝦皮無關。確認：`(Get-MpComputerStatus).SmartAppControlState` 為 `On`，且「事件檢視器 → Microsoft-Windows-CodeIntegrity/Operational」有 camoufox 的 3033／3077 事件。它不能針對單一程式設例外，只能到「Windows 安全性 → 應用程式與瀏覽器控制」整個關閉（本機 2026-09-29 已關）。關掉後跑一次 `refresh_shopee_session` |
| Discord 回查那行「無法判斷」整批偏高 | 回查被擋（例如旋轉拍賣 403），不是沒有東西下架。被擋的物件不會被改動，14 天 sweep 仍會接手；見 [decisions #45](decisions.md#45-回查已存物件年齡老化降為後備蝦皮不回查) |
| 排程 `LastTaskResult` 非 0 | 看 `logs/scrape_YYYY-MM-DD.log` |
| Neon 連線 timeout | 網路可能擋 5432 埠，換行動網路測試。`DBManager` 已設定 `connect_timeout=10`，失敗會在 10 秒內浮現，不會卡住整條 pipeline |
| Dashboard 顯示舊版 | Streamlit Cloud 快取，用無痕視窗開 |

---

## Streamlit Cloud 上訪客實際看得到什麼

實測方式：用未登入的瀏覽器開 [mac-valuer.streamlit.app](https://mac-valuer.streamlit.app)，
而不是憑印象判斷。

| 元件 | 擁有者 | 訪客 |
|---|---|---|
| Share、星號、編輯鉛筆 | ✅ | ❌ |
| 右下 **Manage app** | ✅ | ❌ |
| **Deploy** 按鈕 | ✅（本機亦有） | ❌ |
| 右上 **⋮** 選單 | ✅ | ✅ → 已用 `toolbarMode = "minimal"` 關閉 |
| 右下角 Streamlit 徽章 | ✅ | ✅（無法用設定關閉） |

那個徽章是 Community Cloud 的標示，**留著**——免費代管的代價。

**側邊欄預設是展開的**（桌機）。手機寬度會自動收合，而且任何人手動收合後，
該瀏覽器會記住這個狀態。收合時只剩一個箭頭符號，所以加了「篩選條件」標籤——
Streamlit 沒有對應設定，標籤是用 CSS 掛在 `[data-testid="stExpandSidebarButton"]` 上的，
只在收合時存在，正是需要它的時候。
