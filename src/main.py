import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Imported for its side effect of configuring logging; must stay before the other src imports
import src.logging_setup  # noqa: F401
from src import backend
from src.config import TRANSPILER_WORKERS
from src.lumi_session import manager as lumi_manager
from src.routes import admin, device, leaderboard, lumi, submit, vlq, ws
from src.workers import batcher, cleanup, idle, transpiler


@asynccontextmanager
async def lifespan(app: FastAPI):
    # initialize backend (lazy init also available)
    backend.init_backend()
    # start transpiler workers, batch worker, the inactivity watcher and the cleanup worker
    tasks = [
        asyncio.create_task(transpiler.transpile_worker())
        for _ in range(TRANSPILER_WORKERS)
    ]
    tasks.append(asyncio.create_task(batcher.batch_worker()))
    tasks.append(asyncio.create_task(idle.idle_worker()))
    tasks.append(asyncio.create_task(cleanup.cleanup_worker()))
    yield
    for task in tasks:
        task.cancel()
    await lumi_manager.close()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# include routers
app.include_router(admin.router)
app.include_router(submit.router)
app.include_router(ws.router)
app.include_router(device.router)
app.include_router(leaderboard.router)
app.include_router(vlq.router)
app.include_router(lumi.router)
