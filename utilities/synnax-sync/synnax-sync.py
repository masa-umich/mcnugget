#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "filelock>=3,<4",
#     "numpy>=2,<3",
#     "python-dotenv>=1,<2",
#     "synnax>=0.49,<0.50",
#     "tqdm>=4.67,<5",
# ]
# ///

from synnax_sync import main

if __name__ == "__main__":
    raise SystemExit(main())
