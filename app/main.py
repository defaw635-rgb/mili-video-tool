from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .auth import AuthService
from .config import ServerConfig
from .copywriting_ai import build_ai_provider
from .copywriting_job_manager import CopywritingJobManager
from .copywriting_service import CopywritingService
from .copywriting_sync_service import CopywritingSyncService
from .tts_provider import CosyVoiceProvider
from .database import Database
from .job_manager import JobManager
from .material_job_manager import MaterialJobManager
from .material_service import MaterialService
from .mixer_service import MixerService
from .path_service import PathService
from .project_service import ProjectService
from .workspace_service import WorkspaceService
from .routers import admin, auth, copywriting, jobs, materials, projects, workspace, tts


@dataclass
class Services:
    config: ServerConfig
    database: Database
    auth: AuthService
    paths: PathService
    projects: ProjectService
    mixer: MixerService
    jobs: JobManager
    material_jobs: MaterialJobManager
    workspace: WorkspaceService
    copywriting: CopywritingService
    copywriting_jobs: CopywritingJobManager


def create_app(config: ServerConfig | None = None, mixer_service: MixerService | None = None) -> FastAPI:
    cfg = config or ServerConfig.load()
    cfg.ensure_directories()
    database = Database(cfg.database_path)
    database.initialize({
        "max_concurrent_jobs": cfg.max_concurrent_jobs,
        "ffmpeg_threads_per_job": cfg.ffmpeg_threads_per_job,
    })
    stored_roots = database.server_setting("allowed_roots", list(cfg.allowed_roots))
    if not isinstance(stored_roots, list):
        stored_roots = list(cfg.allowed_roots)
    path_service = PathService(stored_roots, include_local_drives=cfg.include_local_drives)
    mixer = mixer_service or MixerService(cfg.ffmpeg_path, cfg.runtime_dir)
    material_service = MaterialService(
        database, cfg.ffmpeg_path, cfg.ffprobe_path,
        path_service,
    )
    material_jobs = MaterialJobManager(
        database=database,
        service=material_service,
        runtime_dir=cfg.base_dir / "runtime_test" / "material_jobs",
        log_dir=cfg.base_dir / "logs_test" / "material_jobs",
    )
    workspace_service = WorkspaceService(
        database=database,
        paths=material_service.paths,
        ffmpeg_path=cfg.ffmpeg_path,
        ffprobe_path=cfg.ffprobe_path,
        base_dir=cfg.base_dir,
    )
    workspace_service.initialize()
    copywriting_service = CopywritingService(
        database=database,
        output_root=cfg.base_dir / "output" / "copywriting",
    )
    copywriting_service.initialize()
    copywriting_jobs = CopywritingJobManager(
        service=copywriting_service,
        ai=build_ai_provider(),
        tts=CosyVoiceProvider(cfg.ffmpeg_path, cfg.base_dir),
        sync=CopywritingSyncService(copywriting_service, workspace_service),
        log_dir=cfg.base_dir / "logs_test" / "copywriting",
        preview_dir=cfg.base_dir / "cache_test" / "copywriting_preview",
    )
    service_state = Services(
        config=cfg,
        database=database,
        auth=AuthService(database, cfg.session_hours),
        paths=material_service.paths,
        projects=ProjectService(database),
        mixer=mixer,
        jobs=JobManager(database, mixer, cfg.log_dir),
        material_jobs=material_jobs,
        workspace=workspace_service,
        copywriting=copywriting_service,
        copywriting_jobs=copywriting_jobs,
    )
    service_state.jobs.recover_interrupted()
    service_state.material_jobs.recover_interrupted()
    service_state.copywriting_jobs.recover_interrupted()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        service_state.copywriting_jobs.shutdown()
        service_state.workspace.shutdown()
        service_state.material_jobs.shutdown_all()
        service_state.jobs.shutdown_all()

    app = FastAPI(
        title="SmartCut - 测试版", docs_url=None, redoc_url=None, lifespan=lifespan
    )
    app.state.services = service_state
    templates = Jinja2Templates(directory=str(cfg.base_dir / "app" / "templates"))
    app.mount("/static", StaticFiles(directory=str(cfg.base_dir / "app" / "static")), name="static")
    app.include_router(auth.router)
    app.include_router(projects.router)
    app.include_router(jobs.router)
    app.include_router(materials.router)
    app.include_router(workspace.router)
    app.include_router(copywriting.router)
    app.include_router(tts.router)
    app.include_router(admin.router)

    def page_context(request: Request, user: dict, page: str) -> dict:
        return {
            "request": request,
            "user": user,
            "csrf_token": user["csrf_token"],
            "page": page,
            "max_concurrent_jobs": service_state.jobs.max_concurrent(),
        }

    @app.get("/health")
    def health():
        return {
            "ok": True,
            "running_jobs": len(service_state.jobs.active_snapshot()),
            "running_material_jobs": len(service_state.material_jobs.active_snapshot()),
        }

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if service_state.auth.request_user(request):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "login.html", {"request": request})

    @app.get("/", response_class=HTMLResponse)
    def mixer_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "mixer.html", page_context(request, user, "mixer"))

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "jobs.html", page_context(request, user, "jobs"))

    @app.get("/materials", response_class=HTMLResponse)
    def materials_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(
            request, "materials.html", page_context(request, user, "materials")
        )

    @app.get("/copywriting", response_class=HTMLResponse)
    def copywriting_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(
            request, "copywriting.html", page_context(request, user, "copywriting")
        )

    @app.get("/account", response_class=HTMLResponse)
    def account_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "account.html", page_context(request, user, "account"))

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request):
        user = service_state.auth.request_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if not user["is_admin"]:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "admin.html", page_context(request, user, "admin"))

    return app


app = create_app()
