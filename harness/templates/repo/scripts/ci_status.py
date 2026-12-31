#!/usr/bin/env python3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # this repo first: never the CWD's harness/
from harness.ci_status import main

if __name__ == "__main__":
    sys.exit(main())
