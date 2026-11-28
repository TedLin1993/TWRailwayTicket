import asyncio
import os
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from functools import partial

from fastapi import APIRouter, FastAPI, HTTPException, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from contextlib import asynccontextmanager

from .browser_manager import browser_manager
from .jobs import JobInfo, job_manager, cancellable_sleep
from .models import (
    BookingRequest,
    OrderType,
    STATION_CODES,
    THSRBookingRequest,
    THSR_STATIONS,
)
from .browser import tra_browser
from .thsr_browser import thsr_browser

API_KEY_ENV = "BOOKING_API_KEY"
TAIPEI_TZ = timezone(timedelta(hours=8))
bearer_auth = HTTPBearer(auto_error=False)
api_key_header_auth = APIKeyHeader(name="X-API-Key", auto_error=False)
# 保留背景訂票 task 的參照，避免執行中被垃圾回收。
background_tasks: set[asyncio.Task] = set()


def _api_key_matches(provided: str | None, expected: str) -> bool:
    """使用常數時間比較 API key。"""
    if not provided or not expected:
        return False
    return secrets.compare_digest(
        provided.encode("utf-8"),
        expected.encode("utf-8"),
    )


async def require_api_key(
    bearer: HTTPAuthorizationCredentials | None = Security(bearer_auth),
    api_key_header: str | None = Security(api_key_header_auth),
) -> None:
    """驗證 Bearer token 或 X-API-Key Header；兩者都有時以 Bearer token 為準。"""
    expected = os.getenv(API_KEY_ENV, "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail=f"伺服器尚未設定 {API_KEY_ENV}")

    provided = bearer.credentials if bearer else (api_key_header or "").strip()
    if not _api_key_matches(provided, expected):
        raise HTTPException(
            status_code=401,
            detail="API key 無效或未提供",
            headers={"WWW-Authenticate": "Bearer"},
        )


# 除健康檢查與 API 文件外，所有端點都掛在此 router 並要求 API key。
protected_router = APIRouter(dependencies=[Security(require_api_key)])


def _extract_job_id(request: Request) -> str:
    """從 Request Header 提取 X-Job-ID，或自動產生 12 碼 UUID。"""
    try:
        headers = getattr(request, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            header_val = headers.get("X-Job-ID")
            if isinstance(header_val, str) and header_val.strip():
                return header_val.strip()
    except Exception:
        pass
    return uuid.uuid4().hex[:12]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """應用程式生命週期管理"""
    try:
        thsr_headless = os.getenv("THSR_HEADLESS", "true").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        await browser_manager.start(headless=thsr_headless)
        await tra_browser.start(headless=thsr_headless)
        await thsr_browser.start(headless=thsr_headless)
        yield
    finally:
        await browser_manager.stop()


app = FastAPI(
    title="台鐵與高鐵訂票系統",
    description="""
## 🚂 台灣鐵路與高鐵訂票 API

使用 Playwright 瀏覽器自動化連接台鐵與高鐵官方訂票系統。

### 使用方式
使用 `/booking` 提交台鐵訂票資料，或使用 `/thsr/booking` 提交高鐵訂票資料。
API 會立即回傳工作資訊，訂票在背景進行，可用 `/booking/jobs/{job_id}` 查詢結果。

### 注意事項
- 系統使用真實瀏覽器模擬訂票流程
- 訂票工作只存在記憶體中，服務重新啟動後會消失
    """,
    version="2.1.0",
    lifespan=lifespan
)


@protected_router.get("/", tags=["首頁"])
def root():
    """API 首頁"""
    return {
        "message": "歡迎使用台鐵與高鐵訂票系統 (Playwright 版)",
        "docs": "/docs",
        "version": "2.1.0",
        "tra_stations": list(STATION_CODES.keys()),
        "thsr_stations": THSR_STATIONS,
    }


async def _run_booking_job(
    job_id: str,
    service: str,
    cancel_event: asyncio.Event,
    ride_date: date,
    book_ticket: Callable[[], Awaitable[dict]],
) -> None:
    """在背景每 10 秒重試訂票，直到成功、被取消或乘車日期（台灣時間）已過。"""
    label = service.upper()
    async with job_manager.semaphore:
        retry_count = 0
        while not cancel_event.is_set():
            if datetime.now(TAIPEI_TZ).date() > ride_date:
                print(f"[{label} Job {job_id}] 乘車日期已過，停止訂票")
                await job_manager.update_job(job_id, status="failed", message="乘車日期已過，停止訂票")
                return

            retry_count += 1
            print(f"\n--- [{label} Job {job_id}] 開始第 {retry_count} 次訂票嘗試 ---")
            await job_manager.update_job(
                job_id,
                retry_count=retry_count,
                message=f"執行第 {retry_count} 次訂票嘗試",
            )

            try:
                result = await book_ticket()
            except Exception as e:
                result = {"success": False, "message": f"發生未預期錯誤: {e}"}

            if result["success"]:
                print(f"[{label} Job {job_id}] 訂票成功！(嘗試次數: {retry_count})")
                await job_manager.update_job(
                    job_id,
                    status="completed",
                    message=result["message"],
                    booking_result=result,
                )
                return

            print(f"[{label} Job {job_id}] 訂票失敗 (第 {retry_count} 次): {result['message']}")
            await job_manager.update_job(
                job_id,
                message=f"第 {retry_count} 次失敗: {result['message']}",
            )

            if not await cancellable_sleep(10.0, cancel_event):
                break

    await job_manager.update_job(job_id, status="cancelled", message="工作已取消")


async def _start_booking_job(
    request: Request,
    service: str,
    ride_date: date,
    book_ticket: Callable[[], Awaitable[dict]],
) -> JobInfo:
    """登錄訂票工作並交給背景執行，立即回傳工作資訊。"""
    job_id = _extract_job_id(request)
    cancel_event = await job_manager.register_job(job_id, service=service)
    if cancel_event is None:
        raise HTTPException(status_code=409, detail=f"訂票工作 {job_id} 仍在執行中")

    task = asyncio.create_task(
        _run_booking_job(job_id, service, cancel_event, ride_date, book_ticket)
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return await job_manager.get_job(job_id)


@protected_router.post(
    "/booking",
    response_model=JobInfo,
    status_code=202,
    tags=["訂票"],
    summary="送出訂票",
)
async def create_booking(booking: BookingRequest, request: Request):
    """
    建立台鐵訂票工作並立即回傳工作資訊 (使用瀏覽器自動化)

    **注意：** 訂票在背景每 10 秒重試一次，直到成功、取消或乘車日期已過，結果請以 `/booking/jobs/{job_id}` 查詢。
    """
    # 驗證車站
    if booking.start_station not in STATION_CODES:
        raise HTTPException(status_code=400, detail=f"找不到車站: {booking.start_station}")
    if booking.end_station not in STATION_CODES:
        raise HTTPException(status_code=400, detail=f"找不到車站: {booking.end_station}")
    
    # 驗證依車次訂票必須有車次
    if booking.order_type == OrderType.BY_TRAIN and not booking.train_no:
        raise HTTPException(status_code=400, detail="依車次訂票時必須提供 train_no")

    return await _start_booking_job(
        request,
        service="tra",
        ride_date=booking.ride_date,
        book_ticket=partial(
            tra_browser.book_ticket,
            pid=booking.pid,
            start_station=booking.start_station,
            end_station=booking.end_station,
            ride_date=booking.ride_date.strftime("%Y/%m/%d"),
            order_type=booking.order_type,
            train_no=booking.train_no,
            start_time=booking.start_time,
            end_time=booking.end_time,
            qty=booking.qty,
        ),
    )


@protected_router.get("/stations", tags=["車站"])
def get_stations():
    """取得所有車站代碼"""
    return STATION_CODES


@protected_router.post(
    "/thsr/booking",
    response_model=JobInfo,
    status_code=202,
    tags=["高鐵訂票"],
    summary="送出高鐵訂票",
)
async def create_thsr_booking(booking: THSRBookingRequest, request: Request):
    """建立高鐵單程訂位工作並立即回傳工作資訊，訂位在背景重試直到成功、取消或乘車日期已過。"""
    return await _start_booking_job(
        request,
        service="thsr",
        ride_date=booking.ride_date,
        book_ticket=partial(thsr_browser.book_ticket, booking),
    )


@protected_router.get("/booking/jobs", tags=["工作管理"], summary="查詢訂票工作清單")
async def list_booking_jobs(limit: int = 50):
    return await job_manager.list_jobs(limit=limit)


@protected_router.get("/booking/jobs/{job_id}", tags=["工作管理"], summary="查詢單一訂票工作狀態")
async def get_booking_job(job_id: str):
    job = await job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"找不到訂票工作: {job_id}")
    return job


@protected_router.post("/booking/jobs/{job_id}/cancel", tags=["工作管理"], summary="取消訂票工作")
@protected_router.delete("/booking/jobs/{job_id}", tags=["工作管理"], summary="取消訂票工作")
async def cancel_booking_job(job_id: str):
    cancelled = await job_manager.cancel_job(job_id)
    if not cancelled:
        job = await job_manager.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"找不到訂票工作: {job_id}")
        return {"success": False, "job_id": job_id, "message": f"工作目前狀態為 {job.status}，無法取消"}
    return {"success": True, "job_id": job_id, "message": f"工作 {job_id} 已成功發送取消請求"}


app.include_router(protected_router)


@app.get("/health", tags=["健康檢查"])
async def health_check():
    """健康檢查"""
    browser_ok = bool(browser_manager.browser and browser_manager.browser.is_connected())
    return {
        "status": "ok" if browser_ok else "degraded",
        "browser": "playwright",
        "browser_connected": browser_ok,
        "services": ["tra", "thsr"],
        "active_jobs": job_manager.get_active_count(),
        "max_concurrency": job_manager.max_concurrency,
    }
