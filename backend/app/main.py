import logging
from contextlib import asynccontextmanager
import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.database import connect_db, close_db
from app.utils.logger import setup_logging
from app.routers import account, bots, business, chat, documents, integrations, memory, organization, settings as settings_router, webhooks
from dotenv import load_dotenv

load_dotenv()

setup_logging()
logger = logging.getLogger(__name__)
settings = get_settings()


async def _migrate_document_index() -> None:
    from app.services.document_index import migrate_legacy_collection

    try:
        await asyncio.to_thread(migrate_legacy_collection)
    except Exception:
        logger.warning("documents.migration_failed; it will be retried at the next start", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("Starting AI Business Assistant...")
    await connect_db()
    from app.services.business_profile_service import recover_interrupted_runs
    interrupted = await recover_interrupted_runs()
    if interrupted:
        logger.warning("Marked %s interrupted business research run(s) as failed", interrupted)
    # Pre-compile the agent graph on startup to avoid cold-start latency
    from app.agents.graph import close_checkpointer, get_compiled_graph, init_checkpointer
    await init_checkpointer()
    get_compiled_graph()

    # Background cleanup: sweep old chat tmp attachments
    from app.services.tmp_cleanup_service import run_tmp_sweeper
    stop_event = asyncio.Event()
    sweeper_task = asyncio.create_task(run_tmp_sweeper(stop_event))
    # Durable background jobs (bot messages). Importing bot_service registers its job handlers.
    from app.services import bot_service  # noqa: F401
    from app.services.jobs import run_worker
    worker_task = asyncio.create_task(run_worker(stop_event))
    # Move documents indexed before hybrid search into the hybrid collection (once; no-op after).
    migration_task = asyncio.create_task(_migrate_document_index())
    logger.info("Application ready ✓")
    yield
    # Shutdown
    stop_event.set()
    if not migration_task.done():
        migration_task.cancel()
    try:
        await sweeper_task
    except Exception:
        logger.exception("Error stopping tmp sweeper")
    try:
        await asyncio.wait_for(worker_task, timeout=30)
    except Exception:
        logger.exception("Error stopping the job worker")
    await close_checkpointer()
    from app.research.browser import browser_service
    browser_service.shutdown()
    await close_db()
    logger.info("Application shutdown complete")


app = FastAPI(
    title="AI Business Operations Assistant",
    description="A production-quality AI-powered business operations assistant.",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Organization-Id"],
    max_age=86400,
)

# Routers
app.include_router(account.router)
app.include_router(organization.router)
app.include_router(business.router)
app.include_router(chat.router)
app.include_router(documents.router)
app.include_router(integrations.router)
app.include_router(settings_router.router)
app.include_router(memory.router)
app.include_router(bots.router)
app.include_router(webhooks.router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "AI Business Assistant"}
