"""Upload the buffered copies of Staan results to the crawl bucket. See mwmbl.indexer.staan_copies."""

from datetime import datetime, timezone

from django.core.management.base import BaseCommand
from sentry_sdk.crons import monitor

from mwmbl.indexer.staan_copies import upload_staan_copies

# The schedule must match the cron entry in app.json.
MONITOR_SLUG = "upload-staan-copies"
MONITOR_CONFIG = {
    "schedule": {"type": "crontab", "value": "23 * * * *"},
    "timezone": "UTC",
    "checkin_margin": 10,
    "max_runtime": 30,
}


class Command(BaseCommand):
    help = "Upload the buffered copies of Staan results to the crawl bucket, shuffled, as one object"

    def handle(self, *args, **options):
        with monitor(monitor_slug=MONITOR_SLUG, monitor_config=MONITOR_CONFIG):
            name = upload_staan_copies(datetime.now(timezone.utc))
        self.stdout.write(f"Uploaded to {name}" if name else "Too few writes buffered; waiting for the next hour")
