"""Dashboards only: / (also /admin) and /admin/inbox."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import ad_sync, admin, admin_ads, analytics, db, product, segments


@asynccontextmanager
async def lifespan(_: FastAPI):
    await db.connect()
    await analytics.set_first()
    # In production only one pod runs these (Postgres advisory lock), see docs.
    jobs = [asyncio.create_task(j()) for j in (analytics.loop, ad_sync.scheduler, segments.scheduler)]
    yield
    for j in jobs:
        j.cancel()
    await db.close()


app = FastAPI(title=f"{product.NAME} dashboard", lifespan=lifespan)
app.include_router(admin.router)
app.include_router(admin_ads.router)
app.include_router(analytics.router)
