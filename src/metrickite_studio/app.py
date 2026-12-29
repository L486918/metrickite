"""Local-only FastAPI application factory for MetricKite Studio."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from metrickite_studio.agent import configure_studio_observability, shutdown_studio_observability
from metrickite_studio.api.routes import catalog, lineage, sources, threads, workspace
from metrickite_studio.dal import StudioDB
from metrickite_studio.services.sources import SourceError, Sources


def create_app(
    *,
    model: str | Path | None = None,
    db: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    agent_model: Any = None,
) -> FastAPI:
    database = StudioDB(Path.cwd() / ".metrickite" / "studio.db")
    source_manager = Sources(database, model, db, sessions_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await database.initialize()
        await source_manager.reload(startup=True)
        otel_provider = configure_studio_observability()
        _app.state.otel_provider = otel_provider
        try:
            yield
        finally:
            await database.close()
            await asyncio.to_thread(shutdown_studio_observability, otel_provider)

    app = FastAPI(title="MetricKite Studio", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    app.state.db = database
    app.state.sources = source_manager
    app.state.active = set()
    app.state.model = agent_model

    app.include_router(workspace.router)
    app.include_router(threads.router)
    app.include_router(lineage.router)
    app.include_router(catalog.router)
    app.include_router(sources.router)

    @app.exception_handler(SourceError)
    def source_error(_request, exc: SourceError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    static = Path(__file__).with_name("static")
    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True), name="studio")

    return app


def serve(args: Any) -> None:
    import uvicorn

    app = create_app(model=args.model, db=args.db, sessions_dir=args.sessions_dir)
    uvicorn.run(app, host="127.0.0.1", port=args.port)
