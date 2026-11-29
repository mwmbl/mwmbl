"""Flush the search index's change stream to B2. See mwmbl.indexer.index_changes_dump."""

import redis
from django.conf import settings
from django.core.management.base import BaseCommand
from sentry_sdk.crons import monitor

from mwmbl.indexer.dump import dump_settings_from_environment
from mwmbl.indexer.index_changes_dump import flush_index_changes

# The check-ins catch a flush that never reports back, which leaves the stream growing
# towards its cap. The schedule must match the cron entry in app.json.
MONITOR_SLUG = "dump-index-changes"
MONITOR_CONFIG = {
    "schedule": {"type": "crontab", "value": "41 * * * *"},
    "timezone": "UTC",
    "checkin_margin": 15,
    # An hour's changes upload in a minute or two; one still running at the next hour is stuck.
    "max_runtime": 60,
}


class Command(BaseCommand):
    help = "Upload the changes recorded since the last flush of the search index to B2"

    def add_arguments(self, parser):
        parser.add_argument("--index-name", default=settings.INDEX_NAME)

    def handle(self, *args, **options):
        client, bucket = dump_settings_from_environment()
        # Its own client: the recorder's has timeouts short enough for the write path, too
        # short for reading back thousands of entries at a time.
        redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
        with monitor(monitor_slug=MONITOR_SLUG, monitor_config=MONITOR_CONFIG):
            key = flush_index_changes(redis_client, client, bucket, options["index_name"])
        self.stdout.write(f"Flushed index changes to {key}" if key else "No index changes to flush")
