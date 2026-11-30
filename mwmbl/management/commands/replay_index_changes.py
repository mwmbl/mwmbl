"""Replay the crawl bucket's index writes into a restored dump. See mwmbl.indexer.replay."""

from django.core.management.base import BaseCommand, CommandParser

from mwmbl.indexer.dump import dump_settings_from_environment
from mwmbl.indexer.replay import parse_since, replay_index_changes, replay_since_dump

REPLAY_HELP = (
    "Only for a freshly restored index that nothing else writes to: stop the server and any "
    "crawl or seed workers using it first."
)


class Command(BaseCommand):
    help = (
        "Index again every write the crawl bucket holds since a full dump, in time order, to bring "
        f"a restored dump up to date. {REPLAY_HELP} A failed run says which --since to resume from."
    )

    def add_arguments(self, parser: CommandParser):
        parser.add_argument("index_path", help="The restored index")
        since = parser.add_mutually_exclusive_group(required=True)
        since.add_argument("--dump-key", help="The dump the index was restored from; replays from before it started")
        since.add_argument("--since", type=parse_since, help="Replay objects uploaded from this ISO time on")

    def handle(self, *args, **options):
        if options["dump_key"] is not None:
            client, bucket = dump_settings_from_environment()
            replayed = replay_since_dump(options["index_path"], client, bucket, options["dump_key"])
        else:
            replayed = replay_index_changes(options["index_path"], options["since"])
        self.stdout.write(f"Replayed {replayed} objects into {options['index_path']}")
