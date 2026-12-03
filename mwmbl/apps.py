from pathlib import Path
from typing import Optional

from django.apps import AppConfig
from django.conf import settings


def create_index(index_name, num_pages, rebuild_on_mismatch=False):
    """Create the index file if it is missing, and check an existing one is the right shape.

    rebuild_on_mismatch is for indexes whose contents are disposable. The search index is
    not one of them - a size that disagrees with settings there means somebody changed
    NUM_PAGES against a 400 GB file holding the only copy of the crawl, and refusing to
    start is the right answer. The external results cache is the opposite case: resizing it
    should be a config change, not a startup crash, and the cost of rebuilding is
    re-fetching.
    """
    # Imports here to avoid AppRegistryNotReady exception
    from mwmbl.tinysearchengine.indexer import Document, TinyIndex

    index_path = Path(settings.DATA_PATH) / index_name
    index_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        existing_index = TinyIndex(item_factory=Document, index_path=index_path)
    except FileNotFoundError:
        print("======================================")
        print("Index not found - creating a new index")
        print("======================================")
        _create_index_file(index_path, num_pages)
        return
    except ValueError as e:
        # A file that is there but does not parse as an index: TinyIndexMetadata.from_bytes
        # rejects it before there is a page size to compare, so the size check below never
        # sees it. For a disposable index that is the same situation as a size mismatch -
        # unusable contents, cheap to rebuild - and crashing the boot on it would be the
        # thing rebuild_on_mismatch exists to avoid.
        if not rebuild_on_mismatch:
            raise
        print(f"{index_path} is not a readable index ({e}) - rebuilding")
        _replace_index_file(index_path, num_pages)
        return

    print("======================================")
    print(f"Found existing index at {index_path}")
    print("======================================")
    message = index_shape_mismatch(existing_index, num_pages)
    if message is None:
        return

    if not rebuild_on_mismatch:
        raise ValueError(message)
    print(f"{message} - rebuilding {index_path}")
    _replace_index_file(index_path, num_pages)


def index_shape_mismatch(index, num_pages) -> Optional[str]:
    from mwmbl.tinysearchengine.indexer import PAGE_SIZE

    if index.page_size == PAGE_SIZE and index.num_pages == num_pages:
        return None
    return f"Existing index page sizes ({index.page_size}) or number of pages ({index.num_pages}) do not match"


def _create_index_file(index_path, num_pages):
    from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, TinyIndex

    TinyIndex.create(item_factory=Document, index_path=index_path, num_pages=num_pages, page_size=PAGE_SIZE)


def _replace_index_file(index_path, num_pages):
    """Build the replacement alongside the old file and rename it into place.

    unlink() and then create() is not one step. It leaves a window with no file there at
    all, and on a deploy where the outgoing and incoming containers share /data the
    outgoing one's open handles go on writing to the unlinked inode while the new file is
    written beside it - two live indexes under one name, one of which nobody will ever read
    again. A rename is atomic: every reader has either the whole old file or the whole new
    one. Same directory, so it is a rename and not a copy.
    """
    temp_path = index_path.parent / f"{index_path.name}.rebuild"
    temp_path.unlink(missing_ok=True)
    _create_index_file(temp_path, num_pages)
    temp_path.replace(index_path)


class MwmblConfig(AppConfig):
    name = "mwmbl"
    verbose_name = "Mwmbl Application"

    def ready(self):
        # The search index is not created here but by `manage.py create_index`. Creating it
        # on startup turned a data volume that failed to mount into a server running happily
        # on an empty index, and made every process that set Django up - tests, management
        # commands - write one. The external cache is disposable, so it is still created and resized here.
        #
        # Note this writes num_pages * 4 KB page by page rather than sparsely, so the first
        # boot after a size change pays for the whole file up front - ~17s for the 15 GB
        # production cache at the ~0.9 GB/s measured locally, which is what the healthcheck
        # grace in app.json has to cover.
        create_index(settings.EXTERNAL_CACHE_INDEX_NAME, settings.EXTERNAL_CACHE_NUM_PAGES, rebuild_on_mismatch=True)
        if settings.HAS_DATABASE:
            import mwmbl.signals  # noqa: F401 - connects the post_save receivers

            self._schedule_background_tasks()

    # Cache key guarding the scheduling critical section below. Held just long
    # enough to cover a single deploy's worker-startup burst.
    _SCHEDULE_LOCK_KEY = "mwmbl:schedule_background_tasks_lock"
    _SCHEDULE_LOCK_TIMEOUT = 60

    @staticmethod
    def _schedule_background_tasks():
        """
        Schedule periodic background tasks if they are not already queued.
        Uses django-background-tasks; requires `manage.py process_tasks` to be running.
        """
        import asyncio
        import logging

        log = logging.getLogger(__name__)

        # Under bare `uvicorn` (as opposed to gunicorn+uvicorn-workers), apps.ready()
        # runs with an active event loop, so the sync ORM call below raises
        # SynchronousOnlyOperation. The scheduling is idempotent and the production
        # `process_tasks` worker creates the entry too, so skip with a quiet note.
        try:
            asyncio.get_running_loop()
            log.info("Skipping background task scheduling: running in async context.")
            return
        except RuntimeError:
            pass

        # The gunicorn server runs multiple worker processes, each of which calls
        # this method independently on startup. The "does a Task row already
        # exist?" checks below are plain reads with no transaction or unique
        # constraint backing them, so without this lock, workers starting at the
        # same time (every deploy/restart) can race past the check before any of
        # them commits its Task row, each creating its own duplicate periodic
        # task. cache.add() is atomic (same pattern as the rate limiter in
        # mwmbl.quota), so only the first worker to reach this point proceeds;
        # the rest skip immediately, and the lock's TTL simply bounds how long
        # a crashed winner blocks a retry by a later-starting worker.
        from django.core.cache import cache

        if not cache.add(MwmblConfig._SCHEDULE_LOCK_KEY, "1", timeout=MwmblConfig._SCHEDULE_LOCK_TIMEOUT):
            log.info("Skipping background task scheduling: another worker is already handling it.")
            return

        try:
            from background_task.models import Task

            from mwmbl.background import (
                classify_pages_from_queue,
                count_index_urls,
                flush_expired_tokens,
                prune_crawler_agreements,
                purge_blacklisted_from_queue,
                refresh_blacklist_snapshot,
                report_usage_to_polar,
                retrain_domain_moderation_model,
                summarise_search_callers,
                sync_search_counts,
            )

            SYNC_TASK = "mwmbl.background.sync_search_counts"
            POLAR_REPORT_TASK = "mwmbl.background.report_usage_to_polar"
            BLACKLIST_SNAPSHOT_TASK = "mwmbl.background.refresh_blacklist_snapshot"
            BLACKLIST_PURGE_TASK = "mwmbl.background.purge_blacklisted_from_queue"
            PAGE_CLASSIFICATION_TASK = "mwmbl.background.classify_pages_from_queue"
            MODERATION_RETRAIN_TASK = "mwmbl.background.retrain_domain_moderation_model"
            INDEX_COUNT_TASK = "mwmbl.background.count_index_urls"
            FLUSH_TOKENS_TASK = "mwmbl.background.flush_expired_tokens"
            PRUNE_AGREEMENTS_TASK = "mwmbl.background.prune_crawler_agreements"
            SUMMARISE_CALLERS_TASK = "mwmbl.background.summarise_search_callers"

            # Sync search counts once per hour (3600 seconds)
            if not Task.objects.filter(task_name=SYNC_TASK).exists():
                sync_search_counts(repeat=3600, repeat_until=None)

            # Report billable usage overage to Polar once per hour (3600 seconds)
            if not Task.objects.filter(task_name=POLAR_REPORT_TASK).exists():
                report_usage_to_polar(repeat=3600, repeat_until=None)

            # Rebuild the blacklist snapshot the search path filters against. schedule=0
            # on the task means the first run happens immediately rather than one full
            # refresh interval after deploy, which matters because until it lands the
            # search workers have only the built-in rules to go on.
            #
            # Only the *repeating* row counts here: approving a domain submission schedules
            # a one-off rebuild under the same task name (mwmbl.signals), and one of those
            # sitting in the queue at deploy time must not suppress the periodic task.
            if not Task.objects.filter(task_name=BLACKLIST_SNAPSHOT_TASK, repeat__gt=0).exists():
                refresh_blacklist_snapshot(repeat=settings.BLACKLIST_SNAPSHOT_REFRESH_SECONDS, repeat_until=None)

            # Drain the queue of blacklisted documents that retrieval has filtered out
            if not Task.objects.filter(task_name=BLACKLIST_PURGE_TASK).exists():
                purge_blacklisted_from_queue(repeat=settings.BLACKLIST_PURGE_INTERVAL_SECONDS, repeat_until=None)

            if not Task.objects.filter(task_name=PAGE_CLASSIFICATION_TASK).exists():
                classify_pages_from_queue(repeat=settings.PAGE_CLASSIFICATION_INTERVAL_SECONDS, repeat_until=None)

            # Retrain the moderation suggester monthly. Scheduled a month out rather than
            # schedule=0: unlike the blacklist snapshot there is nothing useful about
            # retraining at deploy time, and the shipped artifact is already current.
            if not Task.objects.filter(task_name=MODERATION_RETRAIN_TASK).exists():
                retrain_domain_moderation_model(
                    schedule=settings.MODERATION_RETRAIN_INTERVAL_SECONDS,
                    repeat=settings.MODERATION_RETRAIN_INTERVAL_SECONDS,
                    repeat_until=None,
                )

            # Count the unique URLs in the index. The task runs every few minutes but only
            # starts a new scan once a week; most runs either carry on with a scan or do
            # nothing - see mwmbl.count_urls.
            if not Task.objects.filter(task_name=INDEX_COUNT_TASK).exists():
                count_index_urls(repeat=settings.INDEX_COUNT_RUN_INTERVAL_SECONDS, repeat_until=None)

            # Clear expired refresh tokens out of the JWT blacklist tables once a day
            if not Task.objects.filter(task_name=FLUSH_TOKENS_TASK).exists():
                flush_expired_tokens(repeat=Task.DAILY, repeat_until=None)

            if not Task.objects.filter(task_name=PRUNE_AGREEMENTS_TASK).exists():
                prune_crawler_agreements(repeat=Task.DAILY, repeat_until=None)

            # Hourly, so a finished week's per-caller counts are replaced by its totals well
            # inside the grace day before they expire - see mwmbl.search_callers.
            if not Task.objects.filter(task_name=SUMMARISE_CALLERS_TASK).exists():
                summarise_search_callers(repeat=Task.HOURLY, repeat_until=None)

        except Exception:
            # Don't prevent startup if background task scheduling fails
            log.exception("Failed to schedule background tasks")
        finally:
            # Release promptly rather than holding it for the full TTL: by the
            # time we get here the Task rows (if created) are already committed,
            # so a worker that acquires the lock next will see them via the
            # exists() checks above and correctly skip creating duplicates. The
            # TTL above is only a safety net for a process that dies before
            # reaching this point.
            cache.delete(MwmblConfig._SCHEDULE_LOCK_KEY)
