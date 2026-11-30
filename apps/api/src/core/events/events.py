import asyncio
import logging
from typing import Callable
from fastapi import FastAPI
from config.config import LearnHouseConfig, get_learnhouse_config
from src.core.events.autoinstall import auto_install
from src.core.events.content import check_content_directory
from src.core.events.database import close_database, connect_to_db
from src.core.events.logs import create_logs_dir, init_logging
from src.core.ee_hooks import run_ee_startup

logger = logging.getLogger(__name__)

_cleanup_task = None


async def _periodic_migration_cleanup():
    """Run migration temp cleanup every 10 minutes."""
    from src.services.courses.migration.migration_service import cleanup_old_temp_migrations
    while True:
        await asyncio.sleep(600)  # 10 minutes
        try:
            cleanup_old_temp_migrations()
        except Exception as e:
            logger.warning("Periodic migration cleanup failed: %s", e)


async def _reconcile_packs():
    """Reconcile Redis pack credits with DB state on startup."""
    try:
        from src.core.events.database import _async_session_factory
        from src.services.packs.packs import reconcile_pack_credits
        async with _async_session_factory() as db_session:
            result = await reconcile_pack_credits(db_session)
            logger.info("Pack reconciliation on startup: %s", result)
    except Exception as e:
        logger.warning("Pack reconciliation skipped (non-fatal): %s", e)


def startup_app(app: FastAPI) -> Callable:
    async def start_app() -> None:
        # Get LearnHouse Config
        learnhouse_config: LearnHouseConfig = get_learnhouse_config()
        app.learnhouse_config = learnhouse_config  # type: ignore

        # Connect to database
        await connect_to_db(app)

        # Send application logs to stdout. Until this runs, the root logger
        # has no handler and Python's fallback drops everything below WARNING,
        # so every logger.info in the codebase is invisible in production.
        init_logging()

        # Create logs directory
        await create_logs_dir()

        # Create content directory
        await check_content_directory()

        # Check if auto-installation is needed
        await auto_install()

        # Reconcile pack credits (Redis ↔ DB)
        await _reconcile_packs()

        # Clean up stale migration temp directories (on startup + every 10 min)
        from src.services.courses.migration.migration_service import cleanup_old_temp_migrations
        cleanup_old_temp_migrations()
        global _cleanup_task
        _cleanup_task = asyncio.create_task(_periodic_migration_cleanup())

        # Lifecycle nudges run on their own daily tick so the feature needs no
        # external scheduler. No-op unless enabled; never raises.
        from src.services.nudges.scheduler import start_scheduler
        start_scheduler()

        # The shared demo organization refreshes itself on an interval, so the
        # feature needs no external scheduler. No-op unless
        # LEARNHOUSE_DEMO_ENABLED; never raises.
        from src.services.demo.scheduler import start_scheduler as start_demo_scheduler
        start_demo_scheduler()

        # Start the in-app HLS transcoding consumer (drains the Redis queue as a
        # background task; no separate worker). No-op unless LEARNHOUSE_HLS_ENABLED.
        from src.services.utils.hls_jobs import start_consumer
        start_consumer()

        # Start the in-app AI captions consumer (no-op without Redis; idle until an
        # instructor enables captions on a video).
        from src.services.utils.caption_jobs import start_consumer as start_captions_consumer
        start_captions_consumer()

        # Start the in-app RAG indexing consumer (no-op without Redis, where
        # indexing runs in-process instead).
        from src.services.ai.rag.queue import start_consumer as start_rag_consumer
        start_rag_consumer()
        # Every few hours, queue whatever the index is missing or behind on.
        from src.services.ai.rag.scheduler import start_scheduler as start_rag_backfill
        start_rag_backfill()
        # Every two days, re-run every content backfill (HLS, search index,
        # video chapters) for whatever slipped through.
        from src.services.backfill.scheduler import start_scheduler as start_backfill
        start_backfill()

        # Sanar y Criar: payment indexes that create_all cannot add to tables
        # that already exist (production runs no Alembic). Never raises.
        from src.services.payments.schema import ensure_payments_indexes
        await ensure_payments_indexes()

        # Sanar y Criar: newsletter columns create_all cannot add either; every
        # query of the subscriber model needs them. Never raises. One it could
        # not add (a busy table) is retried in the background until it is in
        # place, instead of leaving the sign-up broken until the next start.
        from src.services.newsletter.schema import ensure_newsletter_schema
        from src.services.newsletter.schema import start_retry as start_newsletter_schema_retry
        if not all((await ensure_newsletter_schema()).values()):
            start_newsletter_schema_retry()

        # Sanar y Criar: every 5 minutes, reconcile open payment orders with
        # the provider (lost webhooks, closed tabs). Never raises.
        from src.services.payments.reconcile import start_scheduler as start_payments_reconcile
        start_payments_reconcile()
        # Sanar y Criar: Skylink Pay (Pago Móvil): config notice in the log and
        # the 90-second sweep of purchases waiting for Skylink. Never raises.
        from src.services.payments.skylink_purchases import start_sweep as start_skylink_sweep
        start_skylink_sweep()
        # Sanar y Criar: consented sign-ups copied to the marketing sheet. Never raises.
        from src.services.sc_signup_export import start as start_signup_export
        start_signup_export()

        # Start Enterprise Edition Startup tasks if available
        run_ee_startup(app)

    return start_app


def shutdown_app(app: FastAPI) -> Callable:
    async def close_app() -> None:
        if _cleanup_task:
            _cleanup_task.cancel()
            try:
                await _cleanup_task
            except asyncio.CancelledError:
                pass
        # Stop the in-app HLS consumer and wait for in-flight transcodes.
        from src.services.utils.hls_jobs import stop_consumer
        await stop_consumer()
        # Stop the in-app captions consumer.
        from src.services.utils.caption_jobs import stop_consumer as stop_captions_consumer
        await stop_captions_consumer()
        # Stop the RAG backfill tick, then the indexing consumer; in-flight
        # refs are re-queued.
        from src.services.backfill.scheduler import stop_scheduler as stop_backfill
        await stop_backfill()
        from src.services.ai.rag.scheduler import stop_scheduler as stop_rag_backfill
        await stop_rag_backfill()
        from src.services.ai.rag.queue import stop_consumer as stop_rag_consumer
        await stop_rag_consumer()
        # Wait for in-flight webhook deliveries before closing the HTTP client
        from src.services.webhooks.dispatch import close_webhook_client, _background_tasks as _webhook_tasks
        if _webhook_tasks:  # pragma: no cover
            await asyncio.gather(*list(_webhook_tasks), return_exceptions=True)
        await close_webhook_client()
        # Stop the daily nudge tick.
        from src.services.nudges.scheduler import stop_scheduler
        await stop_scheduler()
        # Stop the demo refresh tick.
        from src.services.demo.scheduler import stop_scheduler as stop_demo_scheduler
        await stop_demo_scheduler()
        # Sanar y Criar: stop the payments reconciliation tick.
        from src.services.payments.reconcile import stop_scheduler as stop_payments_reconcile
        await stop_payments_reconcile()
        from src.services.payments.skylink_purchases import stop_sweep as stop_skylink_sweep
        await stop_skylink_sweep()
        from src.services.sc_signup_export import stop as stop_signup_export
        await stop_signup_export()
        # Sanar y Criar: and the newsletter column retry, if it is still running.
        from src.services.newsletter.schema import stop_retry as stop_newsletter_schema_retry
        await stop_newsletter_schema_retry()
        await close_database(app)

    return close_app
