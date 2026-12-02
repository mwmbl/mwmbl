"""Runs the Rust index server until SIGTERM. mwmbl.main starts it as a child process:

python -m mwmbl.indexer.index_server SOCKET_PATH INDEX_PATH NUM_THREADS
"""

import sys

from mwmbl_rank import serve_index

if __name__ == "__main__":
    socket_path, index_path, num_threads = sys.argv[1:]
    serve_index(socket_path, index_path, int(num_threads))
