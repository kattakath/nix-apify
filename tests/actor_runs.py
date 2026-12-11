"""Fake `subprocess.run` for push-check's pytest call: writes the JUnit report push-check reads its pass count
from (the `--junitxml=<path>` argument), as real pytest would."""

from types import SimpleNamespace


def write_report(argv, *, passed=1, skipped=0, failed=0):
    for arg in argv:
        if arg.startswith("--junitxml="):
            tests = passed + skipped + failed
            xml = (
                '<?xml version="1.0" encoding="utf-8"?><testsuites>'
                f'<testsuite name="pytest" errors="0" failures="{failed}" skipped="{skipped}" tests="{tests}">'
                "</testsuite></testsuites>"
            )
            with open(arg.split("=", 1)[1], "w", encoding="utf-8") as f:
                f.write(xml)


def ok_run(argv, **kw):
    write_report(argv)
    return SimpleNamespace(returncode=0)
