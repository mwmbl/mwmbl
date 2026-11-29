"""Download a full dump of the search index from B2. See mwmbl.indexer.dump."""

from pathlib import Path

from django.core.management.base import BaseCommand

from mwmbl.indexer.dump import dump_settings_from_environment, restore_index
from mwmbl.indexer.index_changes_replay import replay_changes_since_dump


class Command(BaseCommand):
    help = "Download a full dump of the search index from B2 and check it against its manifest"

    def add_arguments(self, parser):
        parser.add_argument("key", help="The dump object's key, as dump_index printed it")
        parser.add_argument("output_path", type=Path, help="Where to write the index; must not exist")
        parser.add_argument(
            "--with-changes",
            action="store_true",
            help="Then replay the index changes recorded since the dump started",
        )

    def handle(self, *args, **options):
        client, bucket = dump_settings_from_environment()
        restore_index(client, bucket, options["key"], options["output_path"])
        self.stdout.write(f"Restored {options['key']} to {options['output_path']}")
        if options["with_changes"]:
            self.stdout.write(
                f"Replaying index changes; should this fail, rerun just the replay with "
                f"replay_index_changes --dump-key {options['key']} {options['output_path']}"
            )
            num_applied = replay_changes_since_dump(client, bucket, options["key"], options["output_path"])
            self.stdout.write(f"Replayed {num_applied} index changes")
