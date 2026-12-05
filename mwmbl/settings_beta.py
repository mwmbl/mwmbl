from mwmbl.settings_prod import *

# Beta shares production's database, Redis and data volume, but not its index. The Rust
# index server (#717) takes an exclusive lock on the file it writes, so a beta server on
# production's index would wait for production's lock forever, and every write beta made
# would wait with it. Beta serves the development index from the repository instead, which
# the image holds at /app/devdata. It is in the container rather than on the volume, so
# each deploy starts beta again from the repository's copy.
#
# Relative to DATA_PATH because the index's path is built as DATA_PATH/INDEX_NAME.
INDEX_NAME = "../devdata/index-v2.tinysearch"
NUM_PAGES = 2560
