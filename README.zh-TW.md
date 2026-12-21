# Lanternkeep

Lanternkeep 是一個**自架的個人 AI 助理網頁應用程式**，以 Python（FastAPI）撰寫，專為 Pterodactyl 類型的遊戲／應用程式面板（例如 X Systems Hosting、Nodaroo）設計：不需要 Docker、不需要建置步驟，面板只要執行 `pip install -r requirements.txt` 與 `python app.py` 就能運作。

English: [README.md](README.md)

## 功能

- **單一使用者登入**：以 `APP_PASSWORD` 登入，具登入次數限制、HttpOnly + SameSite=Lax 簽章 Cookie，以及針對所有寫入請求的 Origin 檢查（CSRF 防護）。
- **模型供應商**：支援任何相容 OpenAI 的 API（自訂 Base URL、API 金鑰、從 `/models` 取得或手動輸入模型清單）。可在設定頁面管理（金鑰以 AES-256-GCM 加密儲存，瀏覽器只會看到遮罩後的金鑰），也可用環境變數設定唯讀供應商。每個模型可標記用途：**對話／嵌入／重新排序（Rerank）**，未標記時依模型名稱推測（介面以虛線框顯示）。預設對話模型、嵌入模型與重新排序模型分開設定，後兩者為選填。
- **對話**：對話存在伺服器端（列表、重新命名、刪除前確認、標題搜尋）。回覆以 SSE 串流；產生工作在伺服器背景執行並寫入資料庫，因此關閉或重新整理頁面都不會遺失回覆，重新開啟後會自動接回進行中的串流。支援停止、全域與個別對話的系統提示詞、溫度與最大輸出 Token 數。可以**編輯**任何一則自己的訊息並重新送出（在空白輸入框按 ↑ 會編輯最後一則）、**重新產生**最後一則回覆、從任何訊息**建立分支**成新對話（原對話保持不變），以及把對話**匯出**成 Markdown 或 JSON。程式碼區塊與回覆都有複製按鈕。工具呼叫以精簡的卡片呈現（狀態、檔案路徑或網址、參數、結果；檔案編輯以差異比對顯示），模型還在寫工具參數時，卡片會顯示進度。標題列會顯示對話大約的 token 數，並在最早的訊息已超出傳給模型的上下文時提醒。供應商回傳的流量限制（429）與伺服器錯誤（5xx）會在尚未開始串流前自動退避重試（遵守 `Retry-After`），並在對話中顯示提示；仍然失敗時會說明原因（金鑰錯誤、找不到模型、流量限制、對話太長）。很長的對話也能快速開啟：只先繪製最新的 120 則訊息，往上捲動時再載入更早的訊息。快捷鍵：Enter 送出、Shift+Enter 換行、Esc 停止回覆、Ctrl/⌘+K 搜尋對話、Ctrl/⌘+Shift+O 開新對話。長回覆也很流暢：用戶端來不及讀取時，伺服器會把累積的片段合併成一個事件，瀏覽器每個動畫影格最多渲染一次，而且只重新渲染 Markdown 尚未完成的結尾部分。
- **Agent 工具迴圈**（OpenAI tools 格式，回合數上限可設定，預設 6）。每個內建工具都有權限模式（見「工具與權限」），方括號內為預設值：
  - 檔案：`knowledge_search`［允許］：混合搜尋（Postgres 全文檢索 + 子字串／pg_trgm 關鍵字比對 + 選用的向量餘弦相似度）。向量以 `real[]` 儲存並在 SQL 中計算，**不需要 pgvector**。中文（CJK）查詢也能命中。設定了重新排序模型時，會先以混合搜尋取得候選片段，再呼叫 `/rerank` 重新排序；重新排序失敗時自動改用混合搜尋的順序。檔案放在**資料夾**中，所有檔案工具都接受像 `notes/2026/plan.md` 這樣的路徑。`file_list`（文字樹狀圖；可指定資料夾與是否包含子資料夾）、`file_read`（分頁讀取）、`file_search`（類似 grep，附路徑與行號，可限定在某個資料夾內）［允許］；`folder_create`［允許］；`file_write`［安全時允許，有風險時詢問：建立新檔案（以及需要的資料夾）直接執行，覆寫或在結尾加上內容會先詢問］；`file_edit`（精確字串取代）、`file_delete`（刪除檔案，或整個資料夾：路徑以 `/` 結尾）、`file_move`（在資料夾之間移動或重新命名檔案與資料夾；檔案也能在專案與全域檔案之間移動）［詢問］。工具說明會要求模型先查看現有結構，再把產出放進合適的資料夾，而不是全部堆在最上層。模型寫入的檔案會像上傳檔案一樣儲存並建立索引，範圍與對話相同。
  - 網路：`web_search`［允許］（Jina、Tavily、Serper、LangSearch、自架 SearXNG 或免金鑰的 DuckDuckGo，見下方「網頁搜尋服務」）；`web_fetch`［允許］（直接抓取並轉成純文字，或透過 Jina Reader；有大小上限，並有 SSRF 防護）；`http_request`［安全時允許，有風險時詢問：GET 與 HEAD 直接執行，POST／PUT／PATCH／DELETE 會先詢問］可對公開網址送出上述方法，並可附加標頭與 JSON 或文字內容（請求上限 1 MB，回應內容上限 100 KB，逾時最多 60 秒，有 SSRF 防護）。
  - 程式與計算：`run_python`［詢問］在獨立程序中執行 Python 3（見「run_python 限制」）；`calculator`［允許］精確計算算術運算式（不使用 `eval`）。
  - 實用工具：`current_time`［允許］（UTC，以及任何 IANA 時區）、`conversation_search`［允許］（在對話範圍內搜尋過去的對話）、`todo_write`／`todo_read`［允許］（每段對話各自的待辦清單，你會即時看到更新）。
  - 記憶：`memory_save`／`memory_list`／`memory_delete`［允許］：模型只能**提出**新增或刪除記憶，不論模式為何，都必須由你在介面上確認才會生效。已確認的記憶會注入系統提示詞（有字數上限）。
  - 技能：`load_skill`［允許］載入技能的完整內容（見「技能」）。
  - **MCP**：可新增遠端 MCP 伺服器（Streamable HTTP，另支援舊版 SSE；可選用 Bearer Token，加密儲存）。工具會以 `mcp__<伺服器名稱>__<工具名稱>` 提供給模型。MCP 工具預設以伺服器為單位設為**詢問**；可在全域或個別專案中，把整個伺服器或單一工具設為允許、詢問或關閉。需要詢問時會顯示參數，由你核准或拒絕；拒絕會作為工具結果回傳給模型。等待核准的狀態存在資料庫，重新整理頁面或伺服器重啟後仍會保留。
  - 設為「關閉」的工具完全不會提供給模型，模型硬要呼叫也會被拒絕。無法運作的工具（例如沒有設定搜尋服務時的 `web_search`，或沒有 S3 時的檔案工具）會標示為無法使用。
- **排程任務**：依排程（每 N 分鐘、每天固定時間，或 5 欄位的 cron 表示式，可指定任何 IANA 時區）把提示送到專屬對話，可放在專案中。見「排程任務」。
- **佈景主題**：跟隨系統、淺色或深色，可在「設定 > 一般」或側邊欄的 ☀／☾ 按鈕切換。主題在畫面第一次繪製前就套用，不會閃爍。
- **技能（Skills）**：與 Claude／Agent Skills 相同的概念：每個技能有名稱、簡短說明與 Markdown 內容（SKILL.md 格式，可含前置資料）。系統提示詞只放入已啟用技能的**索引**（名稱＋說明），模型需要時才用 `load_skill` 讀取全文。可在「設定 > 技能」新增、編輯、啟用／停用、刪除，以及匯入／匯出 SKILL.md。內建 3 個技能（`web-research`、`knowledge-base-qa`、`summarize`），內建技能為唯讀、可停用或複製後修改。**內建技能、工具名稱，以及模型看到的工具與參數說明一律為英文，不受介面語言影響**；介面（包括權限設定中的工具簡短說明）會翻譯。
- **專案（Projects）**：把對話分組到專案中。每個專案可設定名稱、專案指示（加入該專案所有對話的系統提示詞）、預設模型、自己的檔案範圍（專案的對話會搜尋專案檔案，是否同時搜尋全域檔案可設定）、選用的技能子集、自己的工具權限覆寫、自己的無人值守核准方式，以及所屬的排程任務。側邊欄會列出專案與其對話，對話可移入或移出專案（「對話設定」），不屬於任何專案的對話照常使用（只搜尋全域檔案）。刪除專案前會顯示確認視窗，說明其中有多少對話與檔案，並讓你選擇：對話移到「不屬於任何專案」或一併刪除；檔案保留為全域檔案或一併刪除（包含 S3）。
- **檔案／知識庫**：透過伺服器上傳（multipart，上限 `MAX_UPLOAD_MB`）並串流存到 S3。伺服器會擷取文字（PDF 用 pypdf、DOCX 用 python-docx、純文字與程式碼以 UTF-8 讀取）；沒有文字層的掃描 PDF 會標示為「沒有文字層」並保留檔案。文字切成片段存在 Postgres，若已設定嵌入模型會在背景批次產生向量（含回補）。檔案以**資料夾**整理（見「檔案與資料夾」）：資料夾樹狀圖與路徑列、新增資料夾、重新命名、移動（也可拖放）、刪除（確認後連同內容一起刪除）、從電腦上傳檔案或整個資料夾（保留原本結構）、下載單一檔案，或把整個專案、全域檔案或任何資料夾下載成 **ZIP**。檔案可以附加到對話作為上下文（選擇視窗會顯示路徑，也能篩選）。
- **備份**：將所有資料（對話、專案、技能、模型標籤、設定〔不含機密〕、記憶、檔案中繼資料與片段）匯出為 JSON（格式第 4 版：第 3 版新增了專案工具權限與無人值守設定、對話待辦清單與排程任務；第 4 版新增資料夾（檔案路徑與空資料夾）以及每個任務的核准方式。仍可匯入第 1～3 版備份，其中的檔案會放在最上層；路徑已被使用的檔案會加上「 (2)」；內建技能不會被匯入成重複項目；匯入的排程任務保留原本的啟用狀態，下次執行時間從匯入當下起算）；匯入時以合併方式進行，不會覆蓋或刪除現有資料。
- **健康檢查**：`/healthz`（不需登入）回傳 `ok` 與資料庫狀態。
- **多語系介面**：內建 English 與正體中文。語言由語系檔決定（見下方「語系」），可在介面上切換，選擇會記在瀏覽器與伺服器設定中；預設依瀏覽器的 `Accept-Language` 自動選擇。

## 系統需求

- Python 3.11 以上（已在 3.12 測試）
- `requirements.txt` 會安裝 `tzdata`，讓排程任務的時區在沒有系統時區資料的精簡容器中也能運作。
- 外部 PostgreSQL（例如 Neon），建議 14 版以上
- 選用：S3 相容物件儲存（例如 Cloudflare R2、Backblaze B2、AWS S3、MinIO）。**沒有設定 S3 時聊天功能照常運作**，只有檔案功能會停用並顯示明確提示。
- 記憶體：閒置約 65 MB；實測 40 則對話（含 5 個專案）、30 個技能、21 個上傳檔（含 2 MB 純文字）、重新排序搜尋、網頁搜尋與匯出後，高峰約 165 MB，512 MB 方案綽綽有餘。第三版只新增了 `tzdata` 這個相依套件。

## 面板部署步驟

1. **取得程式碼**：任選一種方式
   - 上傳 `lanternkeep-dist.zip` 到面板的檔案管理員並解壓縮到伺服器根目錄；或
   - 若面板支援 Git，直接 `git clone` 你的程式碼庫。
2. **設定啟動指令**：

   ```
   python app.py
   ```

   多數 Python 面板（egg）會在啟動前自動執行 `pip install -r requirements.txt`；若你的面板沒有，請在啟動指令前加上這一步，或在面板的「Python Packages／requirements file」欄位填入 `requirements.txt`。
3. **設定環境變數**：在面板的 Startup／Variables 頁面填入，或在伺服器根目錄上傳一個 `.env` 檔（可參考 `.env.example`）。真正的環境變數優先於 `.env` 的值。
4. **連接埠**：程式會自動讀取面板提供的 `SERVER_PORT`（沒有時用 `PORT`，再沒有則用 8080），並監聽 `0.0.0.0`，通常不需要另外設定。
5. **啟動**後開啟面板分配的網址（例如 `http://你的IP:連接埠/`），以 `APP_PASSWORD` 登入。
6. 到「設定 → 模型供應商」新增一個相容 OpenAI 的供應商，按「取得模型清單」，再到「設定 → 一般」選擇預設對話模型，就能開始對話。

### Buildpack／PaaS 平台（Paketo、Heroku 類）

已附 `Procfile`（`web: python app.py`），buildpack 會直接啟動程式，而不是進入互動式 Python。程式監聽 `$PORT`（或 `SERVER_PORT`），預設 8080，平台的容器連接埠請與 `PORT` 一致，或兩者都用 8080。若平台要求填啟動指令，填 `python app.py`。

資料庫結構會在每次啟動時自動套用（編號 SQL 檔，記錄在 `schema_migrations` 表，可重複執行，只做向下相容的變更，絕不刪除使用者資料）。

### 建立 Neon 資料庫

1. 在 [Neon](https://neon.tech) 建立專案與資料庫。
2. 複製連線字串（Connection string），格式類似：

   ```
   postgresql://使用者:密碼@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```

3. 填入 `DATABASE_URL`。`sslmode` 等參數會原樣交給 libpq，因此 `sslmode=require` 會生效。Neon 的連線池（`-pooler` 主機）也可以使用，程式已停用伺服器端預備語句以相容交易模式的連線池。
4. 程式會嘗試啟用 `pg_trgm` 擴充套件（Neon 支援）；若權限不足會自動略過，搜尋仍可運作。

### 設定 S3 相容物件儲存

以 **Cloudflare R2** 為例：

1. 建立 R2 bucket（例如 `lanternkeep-files`）。
2. 建立 R2 API Token（權限：Object Read & Write，限定該 bucket），取得 Access Key ID 與 Secret Access Key。
3. 設定：

   ```
   S3_ENDPOINT=https://<帳號ID>.r2.cloudflarestorage.com
   S3_REGION=auto
   S3_BUCKET=lanternkeep-files
   S3_ACCESS_KEY_ID=...
   S3_SECRET_ACCESS_KEY=...
   ```

其他服務（AWS S3、Backblaze B2、MinIO、Wasabi 等）同理，填入各自的端點、區域與金鑰即可；自架 MinIO 通常需要 `S3_FORCE_PATH_STYLE=true`。下載使用預簽章網址直接由瀏覽器開啟，不需要設定 CORS。Bucket 請保持**私有**。

## 環境變數

每個變數皆可設在面板環境變數或 `.env` 檔中。

### SERVER_PORT

內容：HTTP 監聽的連接埠。Pterodactyl 類面板會自動提供。沒有設定時依序改用 `PORT`，最後預設 `8080`。

格式：整數

範例：

```
SERVER_PORT=25565
```

### PORT

內容：`SERVER_PORT` 不存在時使用的連接埠（相容其他平台）。

格式：整數

範例：

```
PORT=8080
```

### HOST

內容：監聽位址。預設 `0.0.0.0`（所有網路介面），面板環境請保持預設。

格式：IP 位址

範例：

```
HOST=0.0.0.0
```

### DATABASE_URL（必填）

內容：PostgreSQL 連線字串。網址中的參數（如 `sslmode`）會被採用。

格式：`postgresql://使用者:密碼@主機:連接埠/資料庫?參數`

範例：

```
DATABASE_URL=postgresql://alex:s3cret@ep-cool-name-123456.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
```

### APP_PASSWORD（必填）

內容：登入密碼。未設定時無法登入。請使用夠長的隨機字串。

格式：任意字串

範例：

```
APP_PASSWORD=correct-horse-battery-staple-2027
```

### ENCRYPTION_KEY（強烈建議）

內容：加密 API 金鑰、MCP Token 等機密資料用的 AES-256 金鑰。未設定時無法儲存任何金鑰。**設定後請勿更改或遺失**，否則已儲存的金鑰將無法解密（需重新輸入）。

格式：32 位元組隨機資料的 Base64 編碼（標準或 URL-safe 皆可）。產生方式：

```
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

範例：

```
ENCRYPTION_KEY=q3Jb1m0nW7xQ2oYp8sL5vT9cR4eA6dF1gH3jK5lZ7xU=
```

### SESSION_SECRET

內容：登入 Cookie 的簽章金鑰。未設定時會由 `ENCRYPTION_KEY` 與 `APP_PASSWORD` 推導，因此**更改密碼會讓所有登入失效**。若想獨立控制，可另外設定。

格式：任意長字串

範例：

```
SESSION_SECRET=7f1c0e9b2a4d4c8e9a6b3f2d1e0c9b8a
```

### SESSION_TTL_HOURS

內容：登入有效時數，預設 336（14 天）。

格式：整數（小時）

範例：

```
SESSION_TTL_HOURS=72
```

### COOKIE_SECURE

內容：登入 Cookie 是否加上 `Secure` 屬性。`auto`（預設）：以 HTTPS 連線時才加上；`true`：一律加上（只能透過 HTTPS 登入）；`false`：一律不加。面板若只提供 `http://IP:連接埠`，請保持 `auto`；放在 HTTPS 反向代理後面時建議設為 `true`。

格式：`auto` | `true` | `false`

範例：

```
COOKIE_SECURE=true
```

### TRUST_PROXY

內容：是否信任反向代理傳來的 `X-Forwarded-For`、`X-Forwarded-Proto`、`X-Forwarded-Host` 標頭（用於登入次數限制的來源 IP、HTTPS 判斷與 Origin 檢查）。只有在前面確實有你掌控的反向代理（如 Cloudflare Tunnel、Nginx）時才開啟。

格式：`true` | `false`（預設 `false`）

範例：

```
TRUST_PROXY=true
```

### ALLOWED_ORIGINS

內容：額外允許的請求來源（Origin）。預設只允許與目前 Host 相同的來源；若透過其他網域存取（例如代理改寫了 Host），在這裡列出。

格式：以逗號分隔的完整來源（含協定，不含結尾斜線）

範例：

```
ALLOWED_ORIGINS=https://agent.example.com,https://agent.example.net
```

### S3_ENDPOINT

內容：S3 相容服務的端點。使用 AWS S3 時可留空。

格式：URL

範例：

```
S3_ENDPOINT=https://0123456789abcdef.r2.cloudflarestorage.com
```

### S3_REGION

內容：區域。R2 請用 `auto`（預設值）。

格式：字串

範例：

```
S3_REGION=ap-northeast-1
```

### S3_BUCKET

內容：存放上傳檔案的 bucket 名稱。與兩把金鑰都設定後才會啟用檔案功能。

格式：字串

範例：

```
S3_BUCKET=lanternkeep-files
```

### S3_ACCESS_KEY_ID

內容：S3 存取金鑰 ID。

格式：字串

範例：

```
S3_ACCESS_KEY_ID=AKIAEXAMPLE123456
```

### S3_SECRET_ACCESS_KEY

內容：S3 存取金鑰密碼。

格式：字串

範例：

```
S3_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
```

### S3_FORCE_PATH_STYLE

內容：是否使用路徑式網址（`端點/bucket/物件`）而非子網域式。MinIO 等自架服務通常需要開啟。

格式：`true` | `false`（預設 `false`）

範例：

```
S3_FORCE_PATH_STYLE=true
```

### S3_PREFIX

內容：選填。物件鍵的前綴，方便與其他資料共用同一個 bucket。

格式：字串（不含開頭與結尾斜線）

範例：

```
S3_PREFIX=lanternkeep
```

### MAX_UPLOAD_MB

內容：單一上傳檔案的大小上限，預設 25。上傳時會暫存到磁碟，請考量面板的磁碟空間。

格式：整數（MB）

範例：

```
MAX_UPLOAD_MB=25
```

### DEFAULT_LOCALE

內容：備援語系代碼：瀏覽器語言無法對應任何語系檔時使用，也是語系檔缺少字串時的備援來源。未設定時使用語系檔中標記 `"fallback": true` 的語系（隨附的英文檔）。

格式：語系檔 `meta.code` 的值（不分大小寫）

範例：

```
DEFAULT_LOCALE=zh-TW
```

### LOCALES_DIR

內容：選填。語系檔所在的資料夾，預設為 `agent/locales`。

格式：路徑

範例：

```
LOCALES_DIR=/home/container/my-locales
```

### DB_POOL_MAX

內容：資料庫連線池的最大連線數，預設 5。Neon 免費方案建議保持預設。

格式：整數（至少 2）

範例：

```
DB_POOL_MAX=5
```

### LOG_LEVEL

內容：日誌等級，預設 `info`。日誌不會輸出任何密碼或金鑰。

格式：`debug` | `info` | `warning` | `error`

範例：

```
LOG_LEVEL=warning
```

### PROVIDER_N_NAME / PROVIDER_N_BASE_URL / PROVIDER_N_API_KEY / PROVIDER_N_MODELS

內容：以環境變數設定的唯讀模型供應商，`N` 為 1 到 20。只有設定了 `PROVIDER_N_BASE_URL` 的編號才會生效。這些供應商會出現在設定頁面但不能修改或刪除，金鑰也只會以遮罩顯示。程式**沒有內建任何供應商**。

格式：
- `PROVIDER_N_NAME`：顯示名稱
- `PROVIDER_N_BASE_URL`：相容 OpenAI 的 API 根網址（通常以 `/v1` 結尾）
- `PROVIDER_N_API_KEY`：API 金鑰（選填）
- `PROVIDER_N_MODELS`：以逗號分隔的模型清單（也可在介面按「取得模型清單」，但環境變數供應商不會儲存結果，建議直接列出）

範例：

```
PROVIDER_1_NAME=OpenRouter
PROVIDER_1_BASE_URL=https://openrouter.ai/api/v1
PROVIDER_1_API_KEY=sk-or-v1-xxxxxxxxxxxxxxxx
PROVIDER_1_MODELS=openai/gpt-4o-mini,anthropic/claude-3.5-haiku
PROVIDER_2_NAME=Ollama
PROVIDER_2_BASE_URL=http://192.168.1.20:11434/v1
PROVIDER_2_MODELS=llama3.1:8b,nomic-embed-text
```

## 設定頁面

以下都在介面的「設定」中調整，存在資料庫，不需要任何環境變數。

### 工具與權限

「設定 > 工具與權限」可為每個內建工具、每個 MCP 伺服器與 MCP 工具設定模式：

| 模式 | 行為 |
|---|---|
| 允許 | 直接執行，不詢問。 |
| 安全時允許，有風險時詢問 | 只適用於 `file_write` 與 `http_request`：安全的用法直接執行（建立新檔案；GET／HEAD），有風險的用法先詢問（覆寫／在結尾加上內容；POST／PUT／PATCH／DELETE）。 |
| 詢問 | 對話暫停，顯示這次呼叫與參數，等你核准或拒絕。檔案變更會清楚顯示會改到什麼：覆寫、附加或編輯都會顯示與目前檔案的差異比對。 |
| 關閉 | 不提供給模型；呼叫會被拒絕。 |

- 預設值：`file_edit`、`file_delete`（含刪除資料夾）、`file_move` 與 `run_python` 為「詢問」；`folder_create` 為「允許」；`file_write` 與 `http_request` 為「安全時允許，有風險時詢問」；MCP 伺服器為「詢問」；其餘皆為「允許」。不論模式為何，記憶提案一律要等你確認。
- **專案覆寫**：專案設定中有相同的清單，每一項預設為「使用預設（…）」。專案可以覆寫任何內建工具、任何 MCP 伺服器或單一 MCP 工具。判定順序：內建工具：專案 → 全域 → 工具預設值。MCP 工具：專案的工具 → 專案的伺服器 → 全域的工具 → 全域的伺服器 → 詢問。
- **run_python 限制**：執行時間上限（預設 30 秒，可設 5–300）與記憶體上限（預設 256 MB，可設 64–4096），在同一頁設定。程式碼在子程序中執行，使用全新的暫存工作目錄（結束後刪除）、從零建立的環境變數（不含 `DATABASE_URL`、API 金鑰等伺服器機密）、CPU／檔案大小／開啟檔案數限制，輸出也有上限；每個伺服器同時只執行一個。可把知識庫檔案複製進來（`input_files`），也可把產生的檔案存回知識庫（`output_files`）。**這是資源隔離，不是安全沙箱**：程式碼以伺服器的作業系統使用者身分執行，也能連網，所以預設為「詢問」。

### 排程任務

- 在「設定 > 排程任務」（或專案設定中的「管理排程任務」）設定：名稱、提示、所屬專案（選填）、排程（每 N 分鐘、每天 HH:MM，或 5 欄位 cron 表示式 `分 時 日 月 星期`）、IANA 時區、模型（選填）、是否啟用。每張任務卡片上有「立即執行」、執行紀錄與開啟任務對話的連結。
- 每個任務有自己的對話（有所屬專案時就放在該專案中），並使用專案的指示、檔案、技能與工具權限。
- 排程器在伺服器程序內執行。`next_run_at` 存在資料庫，到期的任務以 `FOR UPDATE SKIP LOCKED` 認領，因此重新啟動後排程仍在，同一個時段也不會執行兩次。伺服器停機期間錯過的時段，會在恢復後執行一次。
- **無人值守的核准**：排程執行時沒有人在旁邊，因此原本需要詢問的呼叫會依下列方式處理：**自動允許（完整權限）**（新舊專案與不屬於專案的任務的預設值）：直接執行，不詢問；任務對話中的工具卡片會標示「已自動核准（無人看管）」並留下紀錄，方便你檢視執行過的所有動作；**暫停，等我核准**：請求會留在任務對話中，等你決定；**自動拒絕並告知模型**：這次呼叫會記錄為已自動拒絕，執行繼續但不使用該工具。
- 設定來源：每個任務都有自己的設定：**沿用專案設定**（預設）、允許、等待或拒絕；選「沿用」時依專案設定（不屬於專案的任務則依「設定 > 工具與權限」中的全域設定）。升級時，仍是舊預設值（拒絕）的專案與全域設定會改為「允許」。
- **設為「關閉」的工具依然關閉**，即使是完整權限也一樣。要限制背景工作能做的事，就把它不該使用的工具關閉（全域，或在它所屬的專案中）。

### 檔案與資料夾

- 「設定 > 檔案」（可選全域檔案或某個專案）與專案設定中的「檔案」區塊使用同一個檔案瀏覽器：左邊是資料夾樹狀圖，右邊是目前資料夾的內容與路徑列。
- **新增資料夾**（可用 `/` 建立多層，例如 `reports/2026`）、**重新命名**（✎）、**移動**（⇄ 開啟資料夾選擇視窗；檔案也可在這裡改變範圍）、**刪除**（✕；資料夾會在確認後連同其中所有內容一起刪除，確認訊息會列出檔案與子資料夾的數量）。把檔案或資料夾拖到資料夾、樹狀圖項目或路徑列上，即可移動。空資料夾會保留。
- **上傳**：「上傳檔案…」或「上傳資料夾…」會上傳到目前的資料夾；也可以從電腦把檔案與資料夾拖到清單上（或拖到某個資料夾列上）。拖入的資料夾會保留原本結構，包含空的子資料夾。名稱已被使用時會保留兩份，新的加上「 (2)」。
- **下載**：檔案上的 ⬇ 會下載原始內容（經由伺服器串流，檔名完整保留 UTF-8）。「下載 ▾」可把目前資料夾或整個範圍下載成 ZIP；資料夾列上的 ⬇ 則下載該資料夾。ZIP 是邊下載邊產生的（記憶體中一次只放一個檔案的一小段，因此 512 MB 的面板也能使用），保留資料夾結構與空資料夾，檔名使用 UTF-8。
- 路徑會正規化（Unicode NFC、以 `/` 分隔、不可含 `..`、空白名稱或 `<>:"|?*`），最多 8 層；同一個資料夾中，檔案與資料夾不能同名。升級後，既有檔案都放在最上層（同一範圍中同名的兩個檔案會保留為「名稱 (2)」）。

### 模型用途標籤與重新排序

- 「設定 > 模型供應商」中，每個模型旁有「對話／嵌入／重新排序」三個標籤按鈕，可複選。虛線框表示依名稱推測（例如名稱含 `embed` 視為嵌入、含 `rerank` 視為重新排序），按下任何標籤後就固定下來，按 ↺ 可改回推測值。環境變數設定的唯讀供應商也可以標記。
- 標籤決定模型出現在哪個選單：對話模型選單、「嵌入模型」、「重新排序模型」。
- 「設定 > 一般」：**重新排序模型**（選填）與**送去重新排序的候選數**（5–100，預設 20）。
- 重新排序使用常見的 `/rerank` 格式：`POST {Base URL}/rerank`，內容 `{"model", "query", "documents", "top_n"}`，回應 `results[{index, relevance_score}]`（Jina、Cohere、SiliconFlow）或 `data[...]`（Voyage，請求會改用 `top_k`）皆可，也接受 TEI 的 `[{index, score}]`。例如 Base URL `https://api.jina.ai/v1` 搭配 `jina-reranker-v2-base-multilingual`，或 `https://api.siliconflow.cn/v1` 搭配 `BAAI/bge-reranker-v2-m3`。

### 網頁搜尋服務

| 服務 | 需要 | 備註 |
|---|---|---|
| Jina | API 金鑰 | `s.jina.ai` |
| Tavily | API 金鑰 | |
| Serper | API 金鑰 | Google 搜尋結果；註冊送 2,500 次查詢，不需信用卡 |
| LangSearch | API 金鑰 | 免費方案，每日額度，不需信用卡 |
| SearXNG | 網址 | 自架；需在 `settings.yml` 的 `search.formats` 加入 `json`。網址由你設定，可使用內網位址（不套用 SSRF 封鎖） |
| DuckDuckGo | 無 | 使用非官方的 HTML 頁面，免註冊；在共用主機上可能被限流 |

刻意不提供 Brave 及註冊或免費方案需要信用卡的服務。設定頁面有「測試搜尋」可用已儲存的設定試搜一次。

### 技能

- 名稱只能使用小寫英文字母、數字與連字號（最多 64 字元），說明最多 1024 字元。
- 匯入的 SKILL.md 格式：

```markdown
---
name: release-notes
description: Write release notes from a changelog. Use when the user asks for release notes.
license: MIT
---
# Release notes

1. Group changes into Added, Changed, Fixed.
```

- `name`、`description` 以外的前置資料欄位（例如 `license`、`metadata`）會保留，匯出時一併寫回。

### 專案

- 側邊欄「專案」旁的 ＋ 新增專案；專案列上的 ＋ 在該專案中新增對話，⚙ 開啟專案設定。
- 「設定 > 檔案」上方可選擇範圍（全域或某個專案）；檔案可用 ⇄ 移動到其他範圍。專案設定中會顯示該專案的檔案。
- 模型優先順序：對話選擇的模型 → 專案預設模型 → 全域預設對話模型。
- 技能：「所有已啟用的技能」或「只使用勾選的技能」（只會套用全域已啟用的技能）。

## 語系

介面文字全部放在 `agent/locales/<代碼>.json`，程式碼中沒有任何寫死的語言。每個檔案包含自己的中繼資料與字串：

```json
{
  "meta": {"code": "ja", "name": "日本語", "match": ["ja"], "dir": "ltr"},
  "strings": {"chat.send": "送信", "...": "..."}
}
```

- `code`：語系代碼；`name`：在語言選單顯示的名稱（請用該語言本身的寫法）；`match`：對應瀏覽器 `Accept-Language` 的 BCP-47 前綴；`dir`：`ltr` 或 `rtl`。
- **新增語言只要放入一個檔案並重新啟動**，不需改任何程式碼。缺少的字串會自動改用備援語系。
- 伺服器的錯誤訊息也以錯誤代碼 `err.<代碼>` 查表翻譯。

## 安全性說明

- **請務必設定強密碼與 `ENCRYPTION_KEY`**，並盡量透過 HTTPS 使用（例如前面加 Cloudflare Tunnel 或反向代理，並設定 `COOKIE_SECURE=true`、`TRUST_PROXY=true`）。面板直接提供的 `http://IP:連接埠` 是明文傳輸，密碼與對話可能被竊聽。
- API 金鑰、搜尋金鑰與 MCP Token 以 AES-256-GCM 加密存在資料庫，**永遠不會回傳給瀏覽器**（只顯示遮罩），也不會出現在備份檔或日誌中。匯入備份到新環境後需重新輸入金鑰。
- 登入失敗：同一 IP 15 分鐘內 5 次、全體 30 次後暫時鎖定。
- 所有寫入請求都會檢查 `Origin`／`Referer` 是否與網站相同（CSRF 防護）；Cookie 為 HttpOnly、SameSite=Lax。
- 前端完全自帶（不載入任何 CDN），並套用嚴格的 Content-Security-Policy（只允許同源）；Markdown 由內建的安全渲染器處理，所有內容先跳脫 HTML，連結只允許 http(s)/mailto。
- SearXNG 網址與供應商網址一樣由你設定，因此可連到內網；模型能控制的 `web_fetch` 則一律套用下列封鎖。
- `web_fetch` 與 `http_request` 會封鎖私有、迴路、鏈路本地、保留等位址（IPv4 與 IPv6），並在每次重新導向時重新檢查；回應大小有上限。`http_request` 會移除模型設定的 `Host`、`Content-Length`、`Transfer-Encoding` 與 `Connection` 請求標頭，絕不回傳 `Set-Cookie`，並比照瀏覽器把 303（以及非 GET 的 301／302）改成不帶內容的 GET。（限制：DNS 解析與實際連線之間仍有理論上的 DNS rebinding 空窗。）
- 模型供應商與 MCP 伺服器的網址由你自己設定，因此**不**套用私有 IP 封鎖（方便連線到內網的 Ollama 或 MCP）。
- 工具權限在伺服器端強制執行，不只是在介面上隱藏：設為「關閉」的工具即使模型呼叫也會被拒絕，「詢問」的呼叫在你核准前不會執行。MCP 工具預設為「詢問」。記憶只能由你確認後寫入。
- `run_python` 不是安全沙箱（見「run_python 限制」）；除非你信任模型可能讀到的每個提示與檔案，否則在對話中請維持「詢問」。
- **排程任務預設擁有完整權限**：無人值守執行時，原本需要詢問的呼叫會自動執行（並在任務對話中標示為已自動核准）。如果某個任務不能執行程式、送出請求或修改檔案，請在它所屬的專案中把這些工具設為「關閉」（「關閉」永遠優先），或把任務的核准方式設為「等待」或「拒絕」。
- 本程式只支援**單一使用者**，請勿與他人共用登入密碼。

## 本機開發與測試

```
pip install -r requirements-dev.txt
# 需要一個可建立資料庫的 PostgreSQL；預設連 postgresql://postgres@127.0.0.1:54329/postgres
TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/postgres pytest
```

測試會使用真實的 PostgreSQL、moto 模擬的 S3、自製的模擬 LLM 伺服器（串流與工具呼叫）與模擬 MCP 伺服器。沒有 root 權限？可以把 PostgreSQL 安裝到自己的家目錄，例如 `micromamba create -p ~/pgenv -c conda-forge postgresql`，再執行 `initdb -D /tmp/pg17 -A trust -U postgres` 與 `pg_ctl -D /tmp/pg17 -o "-p 54329" start`。

`devtools/`（僅供開發使用，不需部署）內有示範環境、截圖腳本、記憶體量測，以及：

- `e2e_acceptance.py --scenario a|b|c|d|e|f|g|mobile|long`：用 Playwright 實際操作介面，對示範環境（模擬模型會真的發出工具呼叫）進行驗收：上傳資料夾，並讓 Agent 把產出整理進資料夾，包含編輯、移動與核准（a）；下載與 ZIP，解壓縮後逐位元組比對（b）；完整權限、關閉的工具、拒絕與等待的排程執行（c）；切換佈景主題與語言（d）；備份後還原到全新資料庫（e）；重新啟動伺服器（f）；記憶體（g）；手機尺寸畫面；600 則訊息的對話。
- `perf_v4.py --root <程式碼目錄>`：量測頁面載入、傳輸量、從送出到第一個 token 的時間與長對話，方便比較改版前後；`db_plans.py`：在大量種子資料上量測常用查詢。

## 專案結構

```
app.py                 進入點（python app.py）
requirements.txt       執行時相依套件
agent/
  config.py            環境變數／.env
  db.py                連線池與資料庫遷移
  migrations/*.sql     編號遷移檔（004：工具權限、待辦清單、排程任務；005：資料夾；
                       006：無人值守預設為完整權限、每個任務的核准方式）
  paths.py             資料夾路徑與檔名規則
  ziputil.py           串流產生的 ZIP 壓縮檔
  i18n.py, locales/    可插拔語系
  auth.py              登入、Cookie、次數限制、CSRF
  crypto.py            AES-GCM
  settings_store.py    設定（含加密機密）
  providers.py, llm.py 相容 OpenAI 的供應商與用戶端
  chat.py              對話與背景產生引擎（工具迴圈、核准、串流）
  permissions.py       允許／詢問／關閉的判定（全域、專案、MCP 伺服器、MCP 工具）
  scheduler.py         排程任務（間隔／每天／cron、時區、無人值守執行）
  tools/               內建工具：__init__（登錄與模式）、kb.py（檔案）、web.py（搜尋、抓取、
                       http_request）、pyexec.py（run_python）、calc.py（計算機）
  skills.py            技能（SKILL.md 解析、內建技能同步）
  skills_builtin/      內建技能（英文）
  projects.py          專案
  mcp.py               MCP 用戶端（Streamable HTTP／SSE）
  files.py, extract.py 知識庫：上傳、擷取、切片、向量、搜尋
  storage.py           S3
  netguard.py          SSRF 防護
  backup.py            匯出／匯入
  web/                 FastAPI 應用與路由；static.py（預先壓縮的靜態檔案、ETag）、
                       compress.py（JSON 回應的 gzip 壓縮）
static/                前端（HTML／CSS／原生 JS；theme.js 在第一次繪製前套用佈景主題）
tests/                 pytest 測試
devtools/              開發用工具（不需部署）
```
