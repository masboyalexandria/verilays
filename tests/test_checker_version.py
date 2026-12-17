"""Every verdict records the checker version that produced it (follow-up to #96).

A verdict is only re-auditable if it names the rules that made it, so
CheckResult carries the package version, the worker stores it next to the
status, and the surfaces that show a verdict (report, MCP, webhook, the
platform description) pass it along. The evidence itself is unchanged: it
stays exactly what the check found.
"""

from importlib.metadata import version

import verilays
from tests.conftest import DSN
from tests.test_worker import book_tool, only_row
from verilays.checks import CHECKER_VERSION, CheckResult
from verilays.mcp import list_actions
from verilays.platforms import describe
from verilays.report import attention_line
from verilays.webhook import payload
from verilays.worker import run_once

PACKAGE_VERSION = version("verilays")


def test_the_checker_version_is_the_package_version():
    assert CHECKER_VERSION == PACKAGE_VERSION
    assert verilays.__version__ == PACKAGE_VERSION


def test_every_check_result_carries_the_checker_version():
    for result in (CheckResult.verified(), CheckResult.mismatch(diff={}),
                   CheckResult.not_found(), CheckResult.ambiguous()):
        assert result.checker_version == PACKAGE_VERSION


def test_a_verified_verdict_stores_the_version_and_keeps_the_evidence(bookings):
    book_tool()(room=4, start_time="10:00")

    run_once()

    row = only_row(bookings)
    assert row["status"] == "verified"
    assert row["checker_version"] == PACKAGE_VERSION
    assert row["evidence"] == {"key": {"id": 1}}  # the version is not evidence


def test_a_missing_verdict_stores_the_version(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline)

    row = only_row(bookings)
    assert row["status"] == "missing"
    assert row["checker_version"] == PACKAGE_VERSION


def test_an_expired_verdict_stores_the_version_and_no_evidence(db):
    @verilays.action(tool_name="broken", system="crm", verify=lambda p, r, c: 1 / 0)
    def broken():
        return None

    broken()
    row = only_row(db)

    run_once(now=row["deadline_at"] + (row["deadline_at"] - row["created_at"]))  # the late window ends

    row = only_row(db)
    assert row["status"] == "expired"
    assert row["checker_version"] == PACKAGE_VERSION
    assert row["evidence"] is None


def test_the_stored_version_is_the_one_the_check_reported(db):
    # A check running older rules: the verdict names its version, not the worker's.
    @verilays.action(tool_name="legacy", system="crm",
                     verify=lambda p, r, c: CheckResult("verified", {}, checker_version="0.0.1"))
    def legacy():
        return None

    legacy()
    run_once()

    assert only_row(db)["checker_version"] == "0.0.1"


def test_a_row_with_no_verdict_yet_has_no_version(db):
    def flaky(params, result, row):
        raise RuntimeError("crm timed out")

    @verilays.action(tool_name="flaky", system="crm", verify=flaky)
    def create_ticket():
        return None

    create_ticket()
    run_once()  # the check raised inside its deadline: no verdict yet

    row = only_row(db)
    assert row["status"] == "pending"
    assert row["checker_version"] is None


def test_the_report_line_names_the_version(bookings):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")

    run_once()

    line = attention_line(only_row(bookings))
    assert f"checked by verilays {PACKAGE_VERSION}" in line


def test_the_mcp_action_names_the_version(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")
    # Backdate the action past its late window, so the verdict is final by the database's clock too.
    bookings.execute("UPDATE verilays_actions SET created_at = created_at - interval '3 minutes',"
                     " deadline_at = deadline_at - interval '3 minutes'")

    run_once()

    [action] = list_actions(DSN)["actions"]
    assert action["status"] == "missing"
    assert action["checker_version"] == PACKAGE_VERSION


def test_the_webhook_payload_names_the_version(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")

    run_once(now=only_row(bookings)["deadline_at"])

    body = payload(only_row(bookings))
    assert body["checker_version"] == PACKAGE_VERSION
    assert f"Checked by verilays {PACKAGE_VERSION}" in body["text"]


def test_the_platform_description_names_the_version():
    text = describe("verified", {"key": {"id": 1}, "checker_version": PACKAGE_VERSION})

    assert text.splitlines() == [
        "Verified: the record is in the system, as the tool reported",
        "Looked up id=1",
        f"Checked by verilays {PACKAGE_VERSION}",
    ]
