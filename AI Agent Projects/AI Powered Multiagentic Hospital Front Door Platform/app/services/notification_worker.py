"""Background notification worker, started with the API (``NOTIFICATION_WORKER_ENABLED``).

Every ``NOTIFICATION_WORKER_INTERVAL_SECONDS`` it:
1. puts messages interrupted mid-send (e.g. by a restart) back in the queue,
2. queues due automatic reminders (``REMINDER_OFFSETS_HOURS``, default 24 h and 2 h),
3. sends due queued/retrying messages, retrying temporary failures with increasing waits.

All state is in the database, so nothing is lost when the app restarts. The blocking SMTP/Twilio
calls run in a worker thread, so the API stays responsive.
"""
import asyncio

from app.core.logging import get_logger
from app.database.session import session_scope

log = get_logger(__name__)
status: dict = {"running": False, "cycles": 0, "last_cycle": None, "last_error": None}


def run_cycle() -> dict:
    """One worker cycle (synchronous; also used by tests and the test script)."""
    from app.core.clock import now
    from app.services.notification_service import NotificationService

    with session_scope() as db:
        svc = NotificationService(db)
        recovered = svc.recover_interrupted()
        reminders = svc.schedule_due_reminders()
        sent = svc.process_due()
    result = {"recovered": recovered, "reminders_queued": reminders, **sent}
    status.update(cycles=status["cycles"] + 1, last_cycle=now().isoformat(), last_error=None)
    if recovered or reminders or any(sent.values()):
        log.info("Notification worker: %s", result)
    return result


async def run_forever(interval_seconds: int) -> None:
    status["running"] = True
    try:
        while True:
            try:
                await asyncio.to_thread(run_cycle)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep running: the next cycle retries
                status["last_error"] = type(exc).__name__
                log.exception("Notification worker cycle failed")
            await asyncio.sleep(max(1, interval_seconds))
    finally:
        status["running"] = False
