import asyncio
import os
import random
import sys
import traceback
from contextlib import asynccontextmanager

import psutil
from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from recommendation.api.translation.translation import router as translation_api_router
from recommendation.utils.cache_updater import (
    initialize_interwiki_map_cache,
    initialize_sitematrix_cache,
    update_page_collection_cache,
)
from recommendation.utils.configuration import configuration
from recommendation.utils.logger import log


def has_lowest_pid():
    parent_pid = os.getppid()
    parent_process = psutil.Process(parent_pid)
    child_processes = parent_process.children()
    worker_pids = [child.pid for child in child_processes]
    worker_id = os.getpid()
    return worker_id == min(worker_pids)


async def periodic_cache_update():
    interwiki_map_initialized = False
    sitematrix_initialized = False

    while True:
        try:
            if has_lowest_pid():
                if not interwiki_map_initialized:
                    await initialize_interwiki_map_cache()
                    interwiki_map_initialized = True
                    log.info("Interwiki map initialized successfully.")

                if not sitematrix_initialized:
                    await initialize_sitematrix_cache()
                    sitematrix_initialized = True
                    log.info("Sitematrix initialized successfully.")

                await update_page_collection_cache()
                log.info("Page collection cache updated successfully.")

            await asyncio.sleep(60 * 60)  # Sleep for 1 hour
        except Exception as e:
            sleep_time = random.randint(120, 360)  # 2-6 minutes
            log.error(f"Periodic cache update failed: {repr(e)}. Sleeping for {sleep_time} seconds.")
            # sleep for some time to minimize retry concurrency during deployment
            await asyncio.sleep(sleep_time)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        log.info(f"Starting up the {configuration.PROJECT_NAME}")
        cache_updater = asyncio.create_task(periodic_cache_update())
        yield
        cache_updater.cancel()
        log.info("Shutting down the service")

    except Exception as e:
        log.exception(f"An unexpected error occurred in the lifespan context: {repr(e)}")
        yield  # Ensure the app doesn't crash due to unhandled exceptions


class RootPathMiddleware:
    """
    Set the ASGI root_path to the API prefix.

    Requests reach the app with the prefix still in the path. Starlette strips
    root_path from the path before routing when present, so routes answer both
    with and without the prefix, and the docs page finds openapi.json under it.
    This replaces FastAPI's deprecated root_path parameter. The server-level
    root path it recommends instead assumes a proxy has already stripped the
    prefix, which is not the case here.
    """

    def __init__(self, app: ASGIApp, root_path: str) -> None:
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["root_path"] = self.root_path
        await self.app(scope, receive, send)


app = FastAPI(
    title=configuration.PROJECT_NAME,
    lifespan=lifespan,
    debug=configuration.DEBUG,
    version=configuration.PROJECT_VERSION,
    servers=[
        {"url": "https://recommend.wmcloud.org/", "description": "Staging environment"},
        {"url": "https://api.wikimedia.org", "description": "Production environment"},
    ],
)
app.include_router(
    translation_api_router,
    prefix=f"/{configuration.API_VERSION}",
    tags=["translation"],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)
app.add_middleware(RootPathMiddleware, root_path=configuration.API_PREFIX)


@app.get("/")
async def homepage_redirect():
    response = RedirectResponse(url="/docs")
    return response


# Custom error handlers
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request, exc):
    return await http_exception_handler(request, exc)


@app.exception_handler(ValueError)
async def value_error_exception_handler(request: Request, exc: ValueError):
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> PlainTextResponse:
    """
    This middleware will log all unhandled exceptions.
    Unhandled exceptions are all exceptions that are not HTTPExceptions or RequestValidationErrors.
    """

    url = f"{request.url.path}?{request.query_params}" if request.query_params else request.url.path
    exception_type, exc_value, exception_traceback = sys.exc_info()
    exc_name = getattr(exception_type, "__name__", None)
    trace = "".join(traceback.format_tb(exception_traceback))
    exc_details = f'{url}" 500 Internal Server Error <{exc_name}: {exc_value}>'
    log.error(f"{exc_details} Trace: {trace}")
    return PlainTextResponse(exc_details, status_code=500)


def start():
    import uvicorn

    """Development server with auto-reload.
    Equivalent to `uv run uvicorn recommendation.main:app --host 0.0.0.0 --port 8000 --reload`"""
    uvicorn.run("recommendation.main:app", host="0.0.0.0", port=8000, reload=True)
