"""What the suites share: a skip that works with or without pytest, and the
standalone runner behind `python3 tests/test_<name>.py`.

One copy, because there were four and they had drifted: three of them counted a
skipped test as a passed one, so a run with none of the real photos present
reported every test passing.
"""
import argparse
import importlib
import multiprocessing
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor


class Skip(Exception):
    pass


def skip(msg):
    """Skip that works both standalone (caught by run_tests below) and under
    pytest (where it should register as a real skip, not a failure)."""
    if "pytest" in sys.modules:
        import pytest
        pytest.skip(msg)
    raise Skip(msg)


def _run_one(name, fn):
    """(outcome, the line to print) for one test."""
    start = time.perf_counter()
    try:
        fn()
    except Skip as e:
        return "skipped", f"SKIP  {name}: {e}"
    except AssertionError as e:
        return "failed", f"FAIL  {name}: {e}"
    except Exception as e:                # a crash is a failure, not a pass
        return "failed", f"ERROR {name}: {type(e).__name__}: {e}"
    return "passed", f"PASS  {name}  ({time.perf_counter() - start:.1f}s)"


def _start_worker(cv_threads):
    import cv2
    cv2.setNumThreads(cv_threads)


def _run_group(module, names):
    space = vars(importlib.import_module(module))
    return [_run_one(n, space[n]) for n in names]


def _groups(tests, shared):
    """The tests as lists that must share a process. `shared` names the helpers whose
    result is worked out once and kept; tests using the same one stay together, or
    every process would work it out again."""
    together, alone = {}, []
    for name, fn in tests:
        key = next((i for i, helpers in enumerate(shared)
                    if set(helpers) & set(fn.__code__.co_names)), None)
        if key is None:
            alone.append([name])
        else:
            together.setdefault(key, []).append(name)
    return list(together.values()) + alone


def run_tests(namespace, shared=(), jobs=6) -> int:
    """Run every test_* callable in `namespace` (a module's globals()), print a
    line each and a tally, and return the exit code.

    Several at once, in separate processes: tests here swap out module globals and
    sys.argv, so threads would trip over each other. `-j 1` runs them one by one in
    this process, and names given on the command line run only those. A suite whose
    tests hold many full-size photos asks for fewer `jobs`: past what memory holds,
    more at once is slower.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*", help="run only tests whose name contains one of these")
    ap.add_argument("-j", "--jobs", type=int, default=min(jobs, os.cpu_count() or 1),
                    help="tests to run at once (default %(default)s)")
    args = ap.parse_args()
    tests = [(n, f) for n, f in sorted(namespace.items())
             if n.startswith("test_") and callable(f)
             and (not args.names or any(want in n for want in args.names))]
    if not tests:
        print("no test matches", " ".join(args.names))
        return 1
    tally = dict(passed=0, failed=0, skipped=0)

    def show(results):
        for outcome, line in results:
            tally[outcome] += 1
            print(line, flush=True)

    if args.jobs < 2 or len(tests) < 2:
        for name, fn in tests:
            show([_run_one(name, fn)])
    else:
        module = os.path.splitext(os.path.basename(namespace["__file__"]))[0]
        threads = max(1, (os.cpu_count() or 1) // args.jobs)
        with ProcessPoolExecutor(args.jobs, multiprocessing.get_context("spawn"),
                                 _start_worker, (threads,)) as pool:
            waiting = [(g, pool.submit(_run_group, module, g)) for g in _groups(tests, shared)]
            for names, done in waiting:
                try:
                    show(done.result())
                except Exception as e:    # the process itself died; its tests did not pass
                    show([("failed", f"ERROR {n}: {type(e).__name__}: {e}") for n in names])
    print(f"\n{tally['passed']} passed, {tally['failed']} failed, {tally['skipped']} skipped")
    return 1 if tally["failed"] else 0
