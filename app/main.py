"""Dashboards only: /admin (main) and /admin/ads (WhatsApp ads)."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from app import ad_sync, admin, admin_ads, db, segments


@asynccontextmanager
async def lifespan(_: FastAPI):
    await db.connect()
    # In production only one pod runs these (Postgres advisory lock), see docs.
    jobs = [asyncio.create_task(j()) for j in (admin.warm_loop, ad_sync.scheduler, segments.scheduler)]
    yield
    for j in jobs:
        j.cancel()
    await db.close()


app = FastAPI(title="Riya dashboards", lifespan=lifespan)
app.include_router(admin.router)
app.include_router(admin_ads.router)


@app.get("/")
async def root():
    return RedirectResponse("/admin")
