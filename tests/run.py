"""Run the test files in parallel, each in its own process: python tests/run.py [-j N] [test_deck ...]"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Tuple

TESTS = Path(__file__).resolve().parent
NO_TESTS = 5  # the exit code of unittest since Python 3.12 when it runs no test, for example because all are skipped


def run(name: str) -> Tuple[str, int, float, str]:
    """Return the name, the exit code, the time in seconds and the output of one test file."""
    start = time.monotonic()
    cache = tempfile.mkdtemp(prefix="kispice-test-cache-")
    try:
        env = dict(os.environ, KISPICE_CACHE=cache)
        done = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS), "-p", name + ".py"],
            cwd=str(TESTS.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        )
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    return name, done.returncode, time.monotonic() - start, done.stdout.decode("utf-8", "replace")


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-j", type=int, default=os.cpu_count() or 1, metavar="N", help="number of processes (default: one for each CPU)")
    parser.add_argument("names", nargs="*", help="test files without .py (default: all)")
    args = parser.parse_args(argv)
    names = args.names or sorted((p.stem for p in TESTS.glob("test_*.py")), key=lambda n: -(TESTS / (n + ".py")).stat().st_size)
    failed = []
    with ThreadPoolExecutor(max(1, args.j)) as pool:
        for work in as_completed([pool.submit(run, name) for name in names]):
            name, code, seconds, output = work.result()
            good = code in (0, NO_TESTS)
            last = output.strip().rsplit("\n", 1)[-1]
            print("%-32s %6.1f s  %s" % (name, seconds, last if good else "FAILED"), flush=True)
            if not good:
                failed.append(name)
                print(output, flush=True)
    print("%d files, %d failed%s" % (len(names), len(failed), ": " + ", ".join(sorted(failed)) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
