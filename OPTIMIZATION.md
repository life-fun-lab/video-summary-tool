# 影片轉重點摘要工具 — 優化備忘錄

## 專案概覽

本機 Flask Web App，將音訊/影片轉成 AI 重點摘要，並自動上傳到 Google Drive。

| 項目 | 內容 |
|------|------|
| 入口 | `app.py` |
| 前端 | `templates/index.html`（單頁，無框架） |
| 靜態 | `static/favicon.svg` |
| 資料 | `history.json`、`prompts.json` |
| 模型 | `models/ggml-large-v3-turbo.bin` |
| 設定 | `.env`（GEMINI_API_KEY、GEMINI_CLI_PATH） |

---

## 技術架構

```
使用者瀏覽器
    │
    ▼
Flask (port 5001)
    ├── 下載音訊     yt_dlp
    ├── 語音轉文字   whisper-cli（本機，ggml 模型）
    ├── AI 摘要      Gemini CLI（免費）或 Gemini API（付費）
    ├── 繁體轉換     opencc
    ├── 上傳雲端     Google Drive API
    └── 輸出         .docx（python-docx）、.pdf（reportlab）、.srt
```

---

## 目前功能清單

### 輸入
- [x] YouTube 單一影片網址
- [x] YouTube 播放清單（自動展開）
- [x] 本機音訊/影片上傳（mp3/mp4/wav/m4a/mov/avi/webm/ogg/flac）
- [x] Podcast RSS Feed（自動抓集數）
- [x] 批次排隊處理（Queue Worker）

### 處理
- [x] Whisper 語音轉文字（本機，large-v3-turbo）
- [x] 簡體自動轉繁體（opencc s2tw）
- [x] 支援語言：中文/英文/日文/韓文/自動偵測
- [x] Gemini 2.5 Pro AI 摘要（CLI 免費 / API 付費）
- [x] 自訂摘要提示詞（可儲存常用模板）
- [x] 摘要輸出語言選擇（繁中/英/日/韓/簡中）
- [x] 超長逐字稿自動分段 fallback

### 輸出
- [x] 網頁即時顯示摘要（主題/摘要/關鍵資訊/行動建議/逐字稿）
- [x] 帶時間戳逐字稿（可切換）
- [x] 下載 .docx
- [x] 下載 .pdf（reportlab，支援中文）
- [x] 下載 .srt 字幕檔
- [x] 複製 Markdown 格式
- [x] 自動上傳 Google Drive（資料夾：影片轉重點摘要）

### 管理
- [x] 歷史紀錄（儲存於 history.json，上限 100 筆）
- [x] 歷史搜尋（標題/主題/標籤）
- [x] 歷史標籤分類
- [x] 處理完成瀏覽器推播通知
- [x] 模型資訊顯示（header badge）

---

## 已知限制與潛在問題

### 效能
- Whisper large-v3-turbo 在長影片（> 1 小時）耗時明顯，無進度百分比
- 批次任務共用單一 Queue Worker，無法平行處理
- `history.json` 全量讀寫，筆數多時稍慢（考慮改 SQLite）

### 穩定性
- Gemini CLI 免費方案每天 1000 次，高頻使用可能達到上限
- `gemini -p` subprocess 呼叫 timeout 設 180 秒，超長逐字稿可能逾時
- Google Drive token 過期時需手動重新授權（`token.json` 失效）
- `tasks` dict 存在記憶體，重啟後進行中任務狀態遺失

### 資料安全
- `history.json` 包含完整逐字稿，檔案可能偏大
- `credentials.json` / `token.json` 不能進 git

---

## 優化方向（優先順序）

### 高優先
- [ ] **逐字稿進度百分比**：解析 whisper-cli stderr 輸出進度
- [ ] **SQLite 取代 JSON**：history / prompts 改用 sqlite3，支援更快搜尋
- [ ] **Gemini API 錯誤重試**：加入指數退避（exponential backoff）
- [ ] **Google Drive token 自動刷新提示**：偵測到 401 時前端顯示提示

### 中優先
- [ ] **多語言摘要 prompt 優化**：英文/日文輸出時使用對應語系的 prompt 範本
- [ ] **歷史紀錄分頁**：超過 20 筆時分頁顯示
- [ ] **標籤篩選器**：歷史面板加標籤 filter buttons
- [ ] **SRT 時間精準度**：目前只存 start time，改存 start+end 以提升 SRT 準確度
- [ ] **批次完成整體通知**：所有任務跑完才送一次通知

### 低優先 / 未來功能
- [ ] **Notion 匯出**：呼叫 Notion API 建立頁面
- [ ] **自動寄 Email**：處理完寄摘要到指定信箱
- [ ] **影片縮圖**：YouTube 影片顯示縮圖
- [ ] **摘要品質評分**：讓 AI 自評摘要完整度
- [ ] **多使用者支援**：Google OAuth per-user + 各自的免費額度

---

## 設定參考

### .env
```
GEMINI_API_KEY=          # 空白 = 使用 Gemini CLI 免費方案
GEMINI_CLI_PATH=gemini   # 若 gemini 不在 PATH 則填完整路徑
```

### 免費額度（Gemini CLI）
- 每分鐘：60 次請求
- 每天：1,000 次請求
- 單次上限：1M tokens（約 75 萬中文字）

### Whisper 模型選擇
| 模型 | 速度 | 準確度 | 適用 |
|------|------|--------|------|
| tiny | 極快 | 低 | 測試用 |
| base | 快 | 普通 | 英文短片 |
| small | 中 | 不錯 | 一般使用 |
| medium | 慢 | 好 | 重要內容 |
| large-v3 | 很慢 | 最好 | 高精度需求 |
| large-v3-turbo | 中 | 好 | **預設，推薦** |

---

## 啟動指令

```bash
# 前台（開發）
cd ~/video-summary-tool && python3 app.py

# 背景（日常使用）
nohup python3 app.py > app.log 2>&1 &

# 停止
pkill -f "python3 app.py"

# 查看 log
tail -f ~/video-summary-tool/app.log
```

---

## API 端點速查

| 方法 | 路徑 | 說明 |
|------|------|------|
| POST | `/transcribe` | 單一任務（表單） |
| POST | `/batch` | 批次任務（JSON） |
| GET | `/status/<id>` | 查詢任務進度 |
| GET | `/history` | 歷史清單（支援 `?q=關鍵字`） |
| GET | `/history/<id>` | 取得單筆完整資料 |
| PATCH | `/history/<id>` | 更新標籤 |
| DELETE | `/history/<id>` | 刪除紀錄 |
| GET | `/prompts` | 提示詞清單 |
| POST | `/prompts` | 新增提示詞 |
| DELETE | `/prompts/<id>` | 刪除提示詞 |
| POST | `/expand-playlist` | 展開 YouTube 播放清單 |
| POST | `/expand-rss` | 展開 Podcast RSS |
| POST | `/download-doc` | 下載 .docx |
| POST | `/download-pdf` | 下載 .pdf |
| POST | `/download-srt` | 下載 .srt |
| GET | `/config` | 目前模型設定 |
