"""The scheduler: polls each platform, and drains the approved queue.

Two kinds of job:

  poll:<platform>   every `collect.poll_interval_minutes`  - find and draft
  dispatch          every 60 seconds                       - send one approved
                                                             reply per platform

The dispatcher runs often and does little. Nothing in this process ever sleeps
to honour the reply spacing; it simply declines to send and tries again on the
next pass.
"""

from __future__ import annotations

import logging
import signal
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler

from .config import Config, load_config
from .db import Database
from .pipeline import Dispatcher, Pipeline

log = logging.getLogger(__name__)

DISPATCH_INTERVAL_SECONDS = 60


class Agent:
    def __init__(self, config: Optional[Config] = None,
                 db: Optional[Database] = None):
        self.config = config or load_config()
        self.db = db or Database(self.config.db_path)
        self.pipeline = Pipeline(self.config, self.db)
        self.dispatcher = Dispatcher(self.config, self.db, self.pipeline)

    # ---------------------------------------------------------------- jobs
    def poll(self, platform: str) -> None:
        log.info("--- polling %s ---", platform)
        try:
            report = self.pipeline.run_cycle(platform)
        except Exception:
            log.exception("poll job for %s crashed", platform)
            return
        log.info(report.summary())
        for error in report.errors[:5]:
            log.warning("%s: %s", platform, error)

    def dispatch(self) -> None:
        try:
            for line in self.dispatcher.dispatch_all():
                log.info(line)
        except Exception:
            log.exception("dispatch job crashed")

    def run_once(self, platform: Optional[str] = None) -> None:
        """One poll of each enabled platform, then one dispatch pass."""
        platforms = [platform] if platform else self.config.enabled_platforms
        if not platforms:
            log.warning(
                "no platforms are enabled - set platforms.<name>.enabled: true "
                "in config/settings.yaml"
            )
        for name in platforms:
            self.poll(name)
        self.dispatch()

    # --------------------------------------------------------------- loops
    def _add_jobs(self, scheduler) -> None:
        interval = int(self.config.section("collect", "poll_interval_minutes", default=15))
        for name in self.config.enabled_platforms:
            scheduler.add_job(
                self.poll,
                "interval",
                minutes=interval,
                args=[name],
                id="poll:%s" % name,
                next_run_time=None,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            log.info("scheduled %s polling every %d minutes", name, interval)

        scheduler.add_job(
            self.dispatch,
            "interval",
            seconds=DISPATCH_INTERVAL_SECONDS,
            id="dispatch",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )

    def serve(self, run_immediately: bool = True) -> None:
        """Block, running the schedule until interrupted."""
        scheduler = BlockingScheduler(timezone="UTC")
        self._add_jobs(scheduler)

        if run_immediately:
            # Fire a first poll now rather than waiting out the first interval.
            from datetime import datetime, timedelta, timezone as tz

            start = datetime.now(tz.utc) + timedelta(seconds=2)
            for index, name in enumerate(self.config.enabled_platforms):
                scheduler.modify_job(
                    "poll:%s" % name,
                    next_run_time=start + timedelta(seconds=index * 5),
                )

        def shutdown(signum, _frame):
            log.info("signal %s received - finishing current job and stopping", signum)
            scheduler.shutdown(wait=True)

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, shutdown)
            except (ValueError, AttributeError):
                # Not on the main thread, or not supported on this platform.
                pass

        log.info(
            "GbileWatch running%s. Review drafts at http://%s:%s",
            " in DRY-RUN mode" if self.config.dry_run else "",
            __import__("os").environ.get("DASHBOARD_HOST", "127.0.0.1"),
            __import__("os").environ.get("DASHBOARD_PORT", "8713"),
        )
        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            log.info("stopped")

    def background(self) -> BackgroundScheduler:
        """Same schedule, but non-blocking - used when the dashboard and the
        agent run in one process."""
        scheduler = BackgroundScheduler(timezone="UTC")
        self._add_jobs(scheduler)
        from datetime import datetime, timedelta, timezone as tz

        start = datetime.now(tz.utc) + timedelta(seconds=5)
        for index, name in enumerate(self.config.enabled_platforms):
            scheduler.modify_job(
                "poll:%s" % name,
                next_run_time=start + timedelta(seconds=index * 5),
            )
        scheduler.start()
        return scheduler
