# TWRailwayTicket

以 FastAPI 提供台鐵與台灣高鐵訂票 API，透過 Playwright 操作官方訂票網站，並使用 `ddddocr` 辨識圖形驗證碼。

> [!WARNING]
> 本專案僅供個人研究與技術學習之用，不得用於任何未經授權之商業、營利或其他用途。

## 功能

- 台鐵依車次或時段訂票
- 台灣高鐵依車次或時段訂票
- 自動處理訂票流程與圖形驗證碼
- 送出訂票後立即回傳工作資訊，訂票在背景每 10 秒重試，直到成功、取消或乘車日期已過
- 以 API key 保護訂票與工作管理端點
- OpenAPI 文件與健康檢查端點
- 相容高鐵舊版 PascalCase 與新版 snake_case 請求欄位

## 環境需求

- Python 3.10 以上
- Playwright Chromium

## 安裝

```bash
git clone https://github.com/TedLin1993/TWRailwayTicket.git
cd TWRailwayTicket

python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
```

Linux 環境若缺少 Chromium 系統套件，可改用：

```bash
playwright install --with-deps chromium
```

## 啟動

```bash
BOOKING_API_KEY='請替換為長隨機字串' \
  uvicorn app.main:app --host 0.0.0.0 --port 8000
```

啟動後可開啟：

- Swagger UI：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康檢查：<http://localhost:8000/health>

除 `/health` 與 API 文件（`/docs`、`/redoc`、`/openapi.json`）外，所有端點都必須提供下列其中一種 Header；在 Swagger UI 可按「Authorize」填入 key 後直接測試：

```text
Authorization: Bearer <BOOKING_API_KEY>
X-API-Key: <BOOKING_API_KEY>
```

例如：

```bash
curl http://localhost:8000/stations \
  -H "Authorization: Bearer ${BOOKING_API_KEY}"
```

高鐵瀏覽器預設以 headless 模式執行。若要顯示瀏覽器視窗以便除錯：

```bash
THSR_HEADLESS=false uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

### 基本資訊

```bash
curl http://localhost:8000/
```

回應包含版本、台鐵車站名稱及高鐵車站編號。

### 台鐵車站

```bash
curl http://localhost:8000/stations
```

### 台鐵訂票

端點：`POST /booking`

依車次訂票：

```bash
curl -X POST http://localhost:8000/booking \
  -H 'Content-Type: application/json' \
  -d '{
    "pid": "A123456789",
    "start_station": "臺中",
    "end_station": "臺北",
    "ride_date": "2026-08-01",
    "order_type": "BY_TRAIN",
    "train_no": "122",
    "qty": 1
  }'
```

依時段訂票：

```bash
curl -X POST http://localhost:8000/booking \
  -H 'Content-Type: application/json' \
  -d '{
    "pid": "A123456789",
    "start_station": "臺中",
    "end_station": "臺北",
    "ride_date": "2026-08-01",
    "order_type": "BY_TIME",
    "start_time": "08:00",
    "end_time": "10:00",
    "qty": 1
  }'
```

`qty` 可設定為 1 至 6。`order_type` 為 `BY_TRAIN` 時必須提供 `train_no`。

### 高鐵訂票

端點：`POST /thsr/booking`

高鐵車站編號：

| 編號 | 車站 | 編號 | 車站 |
| ---: | --- | ---: | --- |
| 1 | 南港 | 7 | 台中 |
| 2 | 台北 | 8 | 彰化 |
| 3 | 板橋 | 9 | 雲林 |
| 4 | 桃園 | 10 | 嘉義 |
| 5 | 新竹 | 11 | 台南 |
| 6 | 苗栗 | 12 | 左營 |

依車次訂票：

```bash
curl -X POST http://localhost:8000/thsr/booking \
  -H 'Content-Type: application/json' \
  -d '{
    "Id": "A123456789",
    "Email": "user@example.com",
    "Phone": "0912345678",
    "StartStation": 2,
    "DestStation": 7,
    "Date": "2026/08/01",
    "TrainNo": "821",
    "HeadCount": 1
  }'
```

依時段訂票：

```bash
curl -X POST http://localhost:8000/thsr/booking \
  -H 'Content-Type: application/json' \
  -d '{
    "Id": "A123456789",
    "Phone": "0912345678",
    "StartStation": 2,
    "DestStation": 12,
    "Date": "2026/08/01",
    "Time": "700P",
    "HeadCount": 1
  }'
```

`TrainNo` 與 `Time` 至少需要提供一個。`Time` 使用高鐵網站的半小時時段代碼，例如 `900A`、`1200N`、`700P`；完整可用值可由 Swagger UI 的 schema 查看。請求也接受 `id`、`phone`、`start_station`、`dest_station`、`ride_date`、`departure_time`、`train_no`、`head_count` 等 snake_case 欄位。

若提供 `PassengerIds` 以使用早鳥票流程，其數量必須與 `HeadCount` 相同；未提供時使用原價全票流程。`HeadCount` 可設定為 1 至 10。

### 查詢與取消訂票工作

台鐵與高鐵訂票端點會立即回傳 `202 Accepted` 與工作資訊，訂票在背景每 10 秒重試一次，直到訂位成功、工作被取消或乘車日期（台灣時間）已過。送出後即可關閉連線。

```json
{
  "job_id": "3f9c2a7b1d4e",
  "service": "thsr",
  "status": "running",
  "retry_count": 0,
  "message": "工作已建立，排隊等待進入瀏覽器",
  "booking_code": null,
  "train_no": null,
  "seat_info": null,
  "price": null,
  "created_at": "2026-08-01T00:00:00+00:00",
  "updated_at": "2026-08-01T00:00:00+00:00"
}
```

可用 `X-Job-ID` Header 自訂工作 ID，同一 ID 的工作仍在執行時再次送出會回傳 `409`。

| 端點 | 用途 |
| --- | --- |
| `GET /booking/jobs/{job_id}` | 查詢工作狀態與訂位結果 |
| `GET /booking/jobs` | 列出最近的工作 |
| `POST /booking/jobs/{job_id}/cancel` 或 `DELETE /booking/jobs/{job_id}` | 取消工作 |

`status` 可能為 `running`（排隊或重試中）、`completed`（訂位成功，結果寫入 `booking_code`、`train_no`、`seat_info`、`price`）、`cancelled` 或 `failed`（乘車日期已過）。

## 測試

```bash
python -m unittest test_thsr.py
python test_ocr.py
```

`test_ocr.py` 只驗證 `ddddocr` 能否初始化；高鐵測試則涵蓋資料驗證、回應解析與 API 重試行為。

## 注意事項

- 台鐵與高鐵官方網站改版後，Playwright selector 或訂票流程可能需要同步調整。
- 訂票工作只存在記憶體中，服務重新啟動或重新部署後，執行中的工作與結果都會消失，需要重新送出。
- 訂位成功不會主動通知，請以工作查詢端點確認結果。
- OCR 無法保證每次辨識成功，短時間大量請求也可能觸發官方網站的限制。
- API key 只提供單一共享密鑰驗證；公開部署仍應使用 HTTPS，並視需求加上來源限制或反向代理限流。
- 訂位成功不代表已付款或完成取票，請依官方流程在期限內完成後續作業。

## 免責聲明

本專案為非官方工具，與國營臺灣鐵路股份有限公司及台灣高速鐵路股份有限公司無關。使用者須自行承擔自動化訂票、個人資料處理與訂位結果相關責任。
