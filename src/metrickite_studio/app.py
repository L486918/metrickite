"""Local-only FastAPI application entrypoint."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .db import StudioDB
from .deps import get_sources, get_workspace
from .routes import catalog, lineage, sources, threads
from .sources import SourceError, Sources
from .workspace import Workspace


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
        try:
            yield
        finally:
            await database.close()

    app = FastAPI(title="MetricKite Studio", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    app.state.db = database
    app.state.sources = source_manager
    app.state.active = set()
    app.state.model = agent_model

    app.include_router(threads.router)
    app.include_router(lineage.router)
    app.include_router(catalog.router)
    app.include_router(sources.router)

    @app.exception_handler(SourceError)
    async def source_error(_request, exc: SourceError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/api/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/workspace")
    async def workspace(ws: Annotated[Workspace, Depends(get_workspace)]) -> dict[str, Any]:
        return ws.status()

    @app.post("/api/workspace/reload")
    async def reload_status(
        manager: Annotated[Sources, Depends(get_sources)],
    ) -> dict[str, Any]:
        return (await manager.reload()).status()

    static = Path(__file__).with_name("static")
    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True), name="studio")

    return app


def serve(args: Any) -> None:
    import uvicorn

    app = create_app(model=args.model, db=args.db, sessions_dir=args.sessions_dir)
    uvicorn.run(app, host="127.0.0.1", port=args.port)
