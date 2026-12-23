"""What the four suites share: a skip that works with or without pytest, and the
standalone runner behind `python3 tests/test_<name>.py`.

One copy, because there were four and they had drifted: three of them counted a
skipped test as a passed one, so a run with none of the real photos present
reported every test passing.
"""
import sys


class Skip(Exception):
    pass


def skip(msg):
    """Skip that works both standalone (caught by run_tests below) and under
    pytest (where it should register as a real skip, not a failure)."""
    if "pytest" in sys.modules:
        import pytest
        pytest.skip(msg)
    raise Skip(msg)


def run_tests(namespace) -> int:
    """Run every test_* callable in `namespace` (a module's globals()), print a
    line each and a tally, and return the exit code."""
    tests = [(n, f) for n, f in sorted(namespace.items())
             if n.startswith("test_") and callable(f)]
    passed = failed = skipped = 0
    for name, fn in tests:
        try:
            fn()
        except Skip as e:
            skipped += 1
            print(f"SKIP  {name}: {e}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {name}: {e}")
        except Exception as e:            # a crash is a failure, not a pass
            failed += 1
            print(f"ERROR {name}: {type(e).__name__}: {e}")
        else:
            passed += 1
            print(f"PASS  {name}")
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0
