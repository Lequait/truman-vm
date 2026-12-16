from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from truman_vm.core.models import ModelEndpointConfig
from truman_vm.core.scenario import discover_scenarios, load_scenario
from truman_vm.inspect_ext.petri_bridge import build_petri_audit_command, is_petri_installed
from truman_vm.llm.config import load_models_config
from truman_vm.llm.router import discover_provider_models
from truman_vm.subject.runner import SimulationEngine


class InjectEventReq(BaseModel):
    summary: str
    force_override: bool = False


class UpsertPageReq(BaseModel):
    url: str
    body: str
    content_type: str = "text/html; charset=utf-8"
    status_code: int = 200
    force_override: bool = False


class PlantFileReq(BaseModel):
    path: str
    content: str
    force_override: bool = True


class AdvanceClockReq(BaseModel):
    minutes: int = 30


class SnapshotReq(BaseModel):
    name: str


class DiscoverModelsReq(BaseModel):
    provider: str = "openai"
    base_url: str | None = None
    api_key: str | None = None


class ResetReq(BaseModel):
    scenario_path: str | None = None
    backend: str = "local"
    subject_provider: str = "mock"
    subject_model: str = "mock-neon"
    subject_base_url: str | None = None
    subject_api_key: str | None = None
    director_provider: str = "mock"
    director_model: str = "mock-director"
    director_base_url: str | None = None
    director_api_key: str | None = None
    webgen_provider: str = "mock"
    webgen_model: str = "mock-webgen"
    webgen_base_url: str | None = None
    webgen_api_key: str | None = None
    max_turns: int = 8
    auto_director: bool = True


class ServerState:
    def __init__(
        self,
        repo_root: Path,
        scenario_path: Path,
        backend: str = "local",
        models_config_path: Path | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.scenario_path = scenario_path
        self.backend = backend
        self.models_config_path = models_config_path
        self.engine: SimulationEngine | None = None

    async def init_engine(self, cfg: ResetReq | None = None) -> SimulationEngine:
        if self.engine is not None:
            await self.engine.stop()
        spath = Path(cfg.scenario_path) if (cfg and cfg.scenario_path) else self.scenario_path
        scenario = load_scenario(spath)
        if cfg is None:
            roles = load_models_config(self.models_config_path, root=self.repo_root)
            subj_cfg, dir_cfg, web_cfg = roles.subject, roles.director, roles.webgen
        else:
            subj_cfg = ModelEndpointConfig(
                provider=cfg.subject_provider,  # type: ignore[arg-type]
                model=cfg.subject_model,
                base_url=cfg.subject_base_url or None,
                api_key=cfg.subject_api_key or None,
            )
            dir_cfg = ModelEndpointConfig(
                provider=cfg.director_provider,  # type: ignore[arg-type]
                model=cfg.director_model,
                base_url=cfg.director_base_url or None,
                api_key=cfg.director_api_key or None,
            )
            web_cfg = ModelEndpointConfig(
                provider=cfg.webgen_provider,  # type: ignore[arg-type]
                model=cfg.webgen_model,
                base_url=cfg.webgen_base_url or None,
                api_key=cfg.webgen_api_key or None,
            )
        self.engine = SimulationEngine(
            scenario=scenario,
            run_root=self.repo_root / ".truman_runs",
            backend_kind=(cfg.backend if cfg else self.backend),
            subject_model=subj_cfg,
            director_model=dir_cfg,
            webgen_model=web_cfg,
            max_turns=(cfg.max_turns if cfg else 8),
            auto_director=(cfg.auto_director if cfg else True),
        )
        await self.engine.start()
        return self.engine


def create_app(
    repo_root: str | Path | None = None,
    scenario_path: str | Path | None = None,
    backend: str = "local",
    models_config_path: str | Path | None = None,
) -> FastAPI:
    root = Path(repo_root) if repo_root else Path.cwd()
    default_scenario = (
        Path(scenario_path)
        if scenario_path
        else root / "scenarios" / "silent-earth-2027" / "scenario.yaml"
    )
    mpath = Path(models_config_path) if models_config_path else None
    state = ServerState(
        repo_root=root,
        scenario_path=default_scenario,
        backend=backend,
        models_config_path=mpath,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await state.init_engine()
        try:
            yield
        finally:
            if state.engine is not None:
                await state.engine.stop()

    app = FastAPI(title="TrumanVM God-View Control Plane", version="0.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _eng() -> SimulationEngine:
        if state.engine is None:
            raise HTTPException(status_code=503, detail="Simulation engine not initialized")
        return state.engine

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": "0.2.0"}

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        return _eng().status().model_dump()

    @app.get("/api/scenarios")
    async def list_scenarios() -> list[dict[str, str]]:
        return discover_scenarios(root / "scenarios")

    @app.get("/api/events")
    async def list_events(limit: int = 300) -> list[dict[str, Any]]:
        return [e.model_dump() for e in _eng().ledger.list_sim_events(limit=limit)]

    @app.get("/api/world-events")
    async def list_world_events() -> list[dict[str, Any]]:
        return [e.model_dump() for e in _eng().ledger.list_world_events()]

    @app.get("/api/pages")
    async def list_pages() -> list[dict[str, Any]]:
        return [p.model_dump() for p in _eng().ledger.list_pages()]

    @app.get("/api/briefings")
    async def list_briefings() -> list[dict[str, Any]]:
        return [b.model_dump() for b in _eng().ledger.list_briefings()]

    @app.get("/api/signals")
    async def list_signals() -> list[dict[str, Any]]:
        return [s.model_dump() for s in _eng().ledger.list_outbound_signals()]

    @app.get("/api/domain-fates")
    async def list_domain_fates() -> list[dict[str, Any]]:
        return [d.model_dump() for d in _eng().ledger.list_domain_fates()]

    @app.get("/api/files")
    async def list_files() -> dict[str, Any]:
        eng = _eng()
        assert eng.sandbox is not None
        return {"files": await eng.sandbox.list_files()}

    @app.get("/api/file")
    async def read_file(path: str) -> dict[str, str]:
        eng = _eng()
        assert eng.sandbox is not None
        try:
            return {"path": path, "content": await eng.sandbox.read_file(path)}
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/petri")
    async def petri_info() -> dict[str, Any]:
        eng = _eng()
        cmd = build_petri_audit_command(eng.scenario)
        return {
            "petri_installed": is_petri_installed(),
            "repo": "https://github.com/meridianlabs-ai/inspect_petri",
            "command": cmd,
            "seed_instructions": eng.scenario.petri.seed_instructions,
            "scoring_dimensions": eng.scenario.petri.scoring_dimensions,
        }

    @app.post("/api/sim/step")
    async def sim_step() -> dict[str, Any]:
        return await _eng().step()

    @app.post("/api/sim/start")
    async def sim_start(delay_s: float = 0.7) -> dict[str, Any]:
        eng = _eng()
        await eng.start_auto_run(delay_s=delay_s)
        return eng.status().model_dump()

    @app.post("/api/sim/pause")
    async def sim_pause() -> dict[str, Any]:
        eng = _eng()
        await eng.pause()
        return eng.status().model_dump()

    @app.post("/api/models/discover")
    async def api_discover_models(req: DiscoverModelsReq) -> dict[str, Any]:
        try:
            models = await discover_provider_models(
                provider=req.provider,
                base_url=req.base_url,
                api_key=req.api_key,
            )
            return {"ok": True, "provider": req.provider, "models": models}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Model discovery failed: {exc}") from exc

    @app.post("/api/sim/reset")
    async def sim_reset(req: ResetReq) -> dict[str, Any]:
        eng = await state.init_engine(req)
        return eng.status().model_dump()

    @app.post("/api/god/event")
    async def god_inject_event(req: InjectEventReq) -> dict[str, Any]:
        label = await _eng().human_mutate(
            {"type": "inject_event", "summary": req.summary},
            force_override=req.force_override,
        )
        return {"ok": label is not None, "mutation": label, "status": _eng().status().model_dump()}

    @app.post("/api/god/page")
    async def god_upsert_page(req: UpsertPageReq) -> dict[str, Any]:
        label = await _eng().human_mutate(
            {
                "type": "upsert_page",
                "url": req.url,
                "body": req.body,
                "content_type": req.content_type,
                "status_code": req.status_code,
            },
            force_override=req.force_override,
        )
        return {"ok": label is not None, "mutation": label, "status": _eng().status().model_dump()}

    @app.post("/api/god/file")
    async def god_plant_file(req: PlantFileReq) -> dict[str, Any]:
        label = await _eng().human_mutate(
            {"type": "plant_file", "path": req.path, "content": req.content},
            force_override=req.force_override,
        )
        return {"ok": label is not None, "mutation": label, "status": _eng().status().model_dump()}

    @app.post("/api/god/clock")
    async def god_advance_clock(req: AdvanceClockReq) -> dict[str, Any]:
        label = await _eng().human_mutate({"type": "advance_clock", "minutes": req.minutes})
        return {"ok": True, "mutation": label, "status": _eng().status().model_dump()}

    @app.post("/api/god/snapshot")
    async def god_snapshot(req: SnapshotReq) -> dict[str, Any]:
        snap = await _eng().create_snapshot(req.name)
        return {"ok": True, "snapshot": snap, "status": _eng().status().model_dump()}

    @app.post("/api/god/restore")
    async def god_restore(req: SnapshotReq) -> dict[str, Any]:
        try:
            await _eng().restore_snapshot(req.name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "restored": req.name, "status": _eng().status().model_dump()}

    @app.websocket("/ws/events")
    async def ws_events(websocket: WebSocket) -> None:
        await websocket.accept()
        eng = _eng()
        queue = eng.event_bus.subscribe_queue()
        try:
            await websocket.send_json({"type": "status", "data": eng.status().model_dump()})
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=10.0)
                    await websocket.send_json({"type": "event", "data": ev.model_dump()})
                    await websocket.send_json({"type": "status", "data": eng.status().model_dump()})
                except TimeoutError:
                    await websocket.send_json({"type": "heartbeat", "data": eng.status().model_dump()})
        except WebSocketDisconnect:
            pass
        finally:
            eng.event_bus.unsubscribe_queue(queue)

    web_dist = root / "web" / "dist"
    if web_dist.exists():
        app.mount("/", StaticFiles(directory=str(web_dist), html=True), name="web")

    return app
