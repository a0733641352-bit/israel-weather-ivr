# -*- coding: utf-8 -*-
"""שרת FastAPI לשלוחת API של ימות המשיח - מזג אוויר בכל ישראל."""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.datastructures import UploadFile

from israel_meteo_ivr import HebrewTTSFormatter, WeatherIvrApp

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")


@asynccontextmanager
async def lifespan(app: FastAPI):
    ivr = WeatherIvrApp()
    app.state.ivr = ivr
    if os.getenv("WARMUP_WHISPER", "0") == "1":
        asyncio.get_running_loop().run_in_executor(None, ivr.recognizer.warmup)
    log.info("israel-meteo-ivr started (voice_mode=%s, whisper=%s)",
             ivr.voice_mode, ivr.recognizer.model_size)
    yield
    await ivr.aclose()


app = FastAPI(title="Israel Weather IVR", version="1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> Dict[str, str]:
    """ל-Render ול-UptimeRobot - קל, לא טוען מודלים."""
    return {"status": "ok"}


@app.get("/")
async def root() -> Dict[str, str]:
    return {"service": "israel-meteo-ivr", "yemot_endpoint": "/yemot/weather", "health": "/health"}


async def _collect(request: Request):
    """מאחד Query + Form (urlencoded / multipart) + קובץ שמע שהועלה."""
    params: Dict[str, Any] = dict(request.query_params)
    upload: Optional[bytes] = None
    if request.method == "POST":
        try:
            form = await request.form()
            for k, v in form.multi_items():
                if isinstance(v, UploadFile):
                    data = await v.read()
                    if data:
                        upload = data
                else:
                    params[k] = v
        except Exception:
            log.exception("form parse failed")
    return params, upload


@app.api_route("/yemot/weather", methods=["GET", "POST"])
async def yemot_weather(request: Request) -> PlainTextResponse:
    params, upload = await _collect(request)
    log.info("yemot call=%s phone=%s keys=%s", params.get("ApiCallId"),
             params.get("ApiPhone"), sorted(k for k in params if k.startswith("v")))
    text = await request.app.state.ivr.handle(params, upload)
    log.debug("response: %s", text)
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


# ── נקודות עזר לבדיקה ידנית (אינן נדרשות לימות) ──
@app.get("/api/weather")
async def api_weather(request: Request, city: str = Query(..., min_length=1)) -> JSONResponse:
    ivr = request.app.state.ivr
    place, score = await ivr.engine.find_place(city)
    if not place:
        return JSONResponse({"found": False}, status_code=404)
    w = await ivr.engine.get_weather(place)
    return JSONResponse({"found": True, "place": place.name, "confidence": round(score),
                         "speech": HebrewTTSFormatter.current(w)})


@app.get("/api/t9")
async def api_t9(request: Request, digits: str = Query(..., min_length=1)) -> JSONResponse:
    found = request.app.state.ivr.engine.t9.search(digits, limit=10)
    return JSONResponse({"digits": digits, "matches": [p.name for p in found]})
