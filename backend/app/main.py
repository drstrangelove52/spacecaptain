from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import asyncio

from app.config import get_settings, APP_VERSION, BUILD_NR
from app.database import engine, Base
from app.services.migrate import run_migrations
from app.routers import auth, users, guests, machines, permissions, qr, dashboard, guest_auth, backup, maintenance, nfc, plugs as plugs_router
from app.routers import settings as settings_router
from app.routers import queue as queue_router
from app.routers import announcements as announcements_router
from app.routers import ntfy_topics as ntfy_topics_router
from app.routers import emergency as emergency_router
from app.routers import categories as categories_router
from app.routers import locations as locations_router
from app.routers import owners as owners_router
from app.routers import machine_groups as machine_groups_router
from app.routers import batteries as batteries_router
from app.routers import automations as automations_router
from app.routers import update as update_router
from app.routers import mcp_api as mcp_router
from app.routers import tailscale as tailscale_router
from app.routers import data_management as data_management_router
from app.routers import inventory as inventory_router
from app.routers import inventory_public as inventory_public_router
from app.routers import inventory_plan as inventory_plan_router
import app.models_inventory  # noqa: F401  (Tabellen fuer create_all registrieren)
from app.services.session import idle_watcher, queue_watcher
from app.services.plug_monitor import plug_watcher
from app.services.backup_service import backup_watcher
from app.services.rule_watcher import rule_watcher

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    for attempt in range(1, 11):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            break
        except Exception as e:
            if attempt == 10:
                raise
            import logging
            logging.getLogger("uvicorn").warning(f"DB not ready (attempt {attempt}/10), retrying in 3s… ({e})")
            await asyncio.sleep(3)
    await run_migrations(engine)
    from app.database import AsyncSessionLocal
    from app.services.inventory import ensure_structure
    async with AsyncSessionLocal() as _db:
        await ensure_structure(_db)
    task1 = asyncio.create_task(idle_watcher(app))
    task2 = asyncio.create_task(plug_watcher(app))
    task3 = asyncio.create_task(queue_watcher(app))
    task4 = asyncio.create_task(backup_watcher(app))
    task5 = asyncio.create_task(rule_watcher(app))
    yield
    task1.cancel(); task2.cancel(); task3.cancel(); task4.cancel(); task5.cancel()
    for t in (task1, task2, task3, task4, task5):
        try:
            await t
        except asyncio.CancelledError:
            pass


from fastapi.security import OAuth2PasswordBearer
from fastapi.openapi.utils import get_openapi

app = FastAPI(title="SpaceCaptain API", version=APP_VERSION, lifespan=lifespan)

def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title="SpaceCaptain API",
        version=APP_VERSION,
        description="SpaceCaptain Management API — Authorize mit E-Mail als Username",
        routes=app.routes,
    )
    # OAuth2 Password Flow auf /api/auth/token zeigen
    schema["components"]["securitySchemes"] = {
        "OAuth2PasswordBearer": {
            "type": "oauth2",
            "flows": {
                "password": {
                    "tokenUrl": "/api/auth/token",
                    "scopes": {}
                }
            }
        }
    }
    app.openapi_schema = schema
    return schema

app.openapi = custom_openapi

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/version")
async def get_version():
    return {"version": APP_VERSION, "build": BUILD_NR}

app.include_router(auth.router,         prefix="/api")
app.include_router(users.router,        prefix="/api")
app.include_router(guests.router,       prefix="/api")
app.include_router(machines.router,     prefix="/api")
app.include_router(permissions.router,  prefix="/api")
app.include_router(qr.router,           prefix="/api")
app.include_router(dashboard.router,    prefix="/api")
app.include_router(guest_auth.router,   prefix="/api")
app.include_router(backup.router,       prefix="/api")
app.include_router(maintenance.router,  prefix="/api")
app.include_router(nfc.router,          prefix="/api")
app.include_router(settings_router.router, prefix="/api")
app.include_router(queue_router.router,    prefix="/api")
app.include_router(announcements_router.router, prefix="/api")
app.include_router(ntfy_topics_router.router,   prefix="/api")
app.include_router(emergency_router.router,     prefix="/api")
app.include_router(categories_router.router,    prefix="/api")
app.include_router(locations_router.router,     prefix="/api")
app.include_router(owners_router.router,        prefix="/api")
app.include_router(machine_groups_router.router, prefix="/api")
app.include_router(batteries_router.router,     prefix="/api")
app.include_router(plugs_router.router,         prefix="/api")
app.include_router(automations_router.router,   prefix="/api")
app.include_router(update_router.router,        prefix="/api")
app.include_router(mcp_router.router,           prefix="/api")
app.include_router(tailscale_router.router,     prefix="/api")
app.include_router(data_management_router.router, prefix="/api")
app.include_router(inventory_router.router,       prefix="/api")
app.include_router(inventory_plan_router.router,   prefix="/api")
app.include_router(inventory_public_router.router, prefix="/api")
