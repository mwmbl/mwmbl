"""Replay the change files onto an index restored from a full dump. See mwmbl.indexer.index_changes_replay."""

from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from mwmbl.indexer.dump import dump_settings_from_environment
from mwmbl.indexer.index_changes_replay import replay_changes_since_dump, replay_index_changes


class Command(BaseCommand):
    help = "Apply the index changes recorded since a full dump to the index restored from it"

    def add_arguments(self, parser):
        parser.add_argument("index_path", type=Path, help="The restored index, which nothing else may be writing to")
        since = parser.add_mutually_exclusive_group(required=True)
        since.add_argument("--dump-key", help="The full dump the index was restored from, as dump_index printed it")
        since.add_argument("--since", type=datetime.fromisoformat, help="Replay changes from this ISO time on")
        parser.add_argument(
            "--index-name", help="With --since, whose changes to replay; the index file's name by default"
        )

    def handle(self, *args, **options):
        client, bucket = dump_settings_from_environment()
        index_path = options["index_path"]
        if options["dump_key"]:
            num_applied = replay_changes_since_dump(client, bucket, options["dump_key"], index_path)
        else:
            since = options["since"]
            if since.tzinfo is None:
                raise CommandError("--since needs a time zone, such as 2026-11-01T00:00:00+00:00")
            index_name = options["index_name"] or index_path.name
            num_applied = replay_index_changes(client, bucket, index_name, index_path, since)
        self.stdout.write(f"Replayed {num_applied} index changes onto {index_path}")
