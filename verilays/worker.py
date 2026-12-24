import collections
import datetime
import logging
import os
import uuid

from psycopg.rows import dict_row

import verilays
from verilays import cloud, otel, webhook
from verilays.checks import CHECKER_VERSION, CheckResult, ConfigError, DatabaseDown
from verilays.lookback.normalize import same
from verilays.platforms import PLATFORMS
from verilays.systems import SYSTEMS
from verilays.systems.calcom import CalcomCheck
from verilays.systems.google_calendar import GoogleCalendarCheck
from verilays.systems.mews import MewsCheck
from verilays.systems.mongodb import MongoCheck
from verilays.systems.mysql import MySQLCheck
from verilays.systems.postgres import PostgresCheck
from verilays.systems.stripe import StripeCheck
from verilays.store import _jsonb, connect as store_connect

log = logging.getLogger("verilays")

# Checks whose saved check carries fields_to_compare + duplicate_window, so duplicates are looked for.
_ROW_CHECKS = {"postgres": PostgresCheck, "mysql": MySQLCheck, "mongodb": MongoCheck, "mews": MewsCheck,
               "stripe": StripeCheck, "google_calendar": GoogleCalendarCheck, "calcom": CalcomCheck}


def _verify_from_check(row, connections):
    if row["system"] not in SYSTEMS:
        raise ConfigError(f"unknown system {row['system']!r}; known: {', '.join(SYSTEMS)}")

    fn = SYSTEMS[row["system"]]

    return fn(row["check"], connections[row["system"]])


# Verdicts on the agent. pending and check_error aren't; failed is written by the SDK and never checked.
SCORED_STATUSES = {"verified", "verified_late", "mismatch", "missing", "ambiguous", "expired"}


def _late_deadline(row):
    """When checking stops for a missing or mismatch action: as long again after the deadline
    as the action had before it (twice the deadline, from creation). A correct write found
    by then is verified_late instead of missing, so a slow queue doesn't read as a lost write.
    """
    return row["deadline_at"] + (row["deadline_at"] - row["created_at"])


def _open_platforms():
    platforms = []
    for platform in PLATFORMS:
        if platform.env not in os.environ:
            continue
        try:
            platforms.append(platform())
        except Exception as e:
            log.warning("%s is set but %s didn't start, so no verdicts go there: %r", platform.env, platform.name, e)
    return platforms


def _send_verdict(platform, row, status, evidence):
    # A platform being down must not stop the check; Postgres still has the verdict.
    try:
        platform.send(row, status, evidence)
    except Exception as e:
        log.warning("action %s → %s not sent to %s: %r", row["action_id"], status, platform.name, e)
        return
    log.info("action %s → %s sent to %s", row["action_id"], status, platform.name)


def _flush(platform):
    try:
        platform.flush()
    except Exception as e:
        log.warning("%s flush failed, this pass's verdicts may not have reached it: %r", platform.name, e)


BATCH_SIZE = 100


def run_once(now=None):
    """Check every pending action, every verified before its deadline_at, and every missing or
    mismatch before its late deadline (see _late_deadline), once per pass,
    in batches of BATCH_SIZE, one transaction per batch.

    Found → verified or mismatch. Not found → stays pending until deadline_at, then missing.
    A mismatch is checked again until its late deadline, so a later correct check makes it
    verified, or verified_late when the correct write only shows up after deadline_at.
    A missing action is also checked again until its late deadline: a write that lands late
    but correct becomes verified_late (with the seconds it was first seen after the deadline),
    and only a write still absent then stays missing for good.
    A verified before deadline_at is checked again; if it no longer checks out, someone else
    changed it after the agent's write, so it becomes ambiguous (final), never a failure.
    A check that raises keeps the row's status until its late deadline, then expired.
    With VERILAYS_WEBHOOK_URL set, every final failure is then sent there once (see _deliver).
    With VERILAYS_CLOUD_URL set, every final verdict is then sent there once (see _deliver).
    With an OTLP exporter set, every final verdict in a trace is then sent as a span once (see _export_spans).
    """
    # A row that stays pending must not come back in this pass, so each batch starts after the last one.
    after = (datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), uuid.UUID(int=0))
    # The system's name → its connections (URL → connection), so each is closed by the system that opened it.
    connections = collections.defaultdict(dict)
    platforms = _open_platforms()
    exporter = otel.open_exporter()
    try:
        with store_connect(verilays._dsn, row_factory=dict_row) as conn:
            if now is None:
                # deadline_at was set by the database's clock, so compare with that clock too:
                # a worker whose clock runs ahead would otherwise mark rows missing too early.
                # Its own transaction, or every batch below would nest inside it and keep its locks.
                with conn.transaction():
                    now = conn.execute("SELECT now()").fetchone()["now"]
            while True:
                # The row locks are held until the batch commits, so a second worker skips these rows.
                with conn.transaction():
                    rows = conn.execute(
                        "SELECT * FROM verilays_actions"
                        " WHERE (status = 'pending'"
                        " OR (status = 'verified' AND deadline_at > %s)"
                        " OR (status IN ('missing', 'mismatch')"
                        "     AND deadline_at + (deadline_at - created_at) > %s))"
                        " AND (created_at, action_id) > (%s, %s)"
                        " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                        (now, now, *after, BATCH_SIZE),
                    ).fetchall()
                    # shortcut: one query per row; batch per table (WHERE id = ANY(...))
                    # when pending rows reach the thousands.
                    for row in rows:
                        _check_row(conn, row, now, connections, platforms)
                if len(rows) < BATCH_SIZE:
                    break
                last = rows[-1]
                after = (last["created_at"], last["action_id"])
            webhook_url = os.environ.get(webhook.ENV)
            if webhook_url:
                _deliver(conn, now, webhook_url, "webhook")
            cloud_url = os.environ.get(cloud.ENV)
            if cloud_url:
                _deliver(conn, now, cloud_url, "cloud")
            if exporter:
                _export_spans(conn, now, exporter)
    finally:
        for system_name, opened in connections.items():
            system = SYSTEMS[system_name].__self__
            for client in opened.values():
                if client is not None:
                    system.close(client)
        for platform in platforms:
            _flush(platform)
        if exporter:
            exporter.shutdown()


def _check_row(conn, row, now, connections, platforms=()):
    entry = verilays._registry_entry(row["action_type"], row["params"])
    attempt = row["attempts"] + 1
    past_deadline = now >= row["deadline_at"]
    # Each branch sets what it learned; columns it doesn't touch keep the row's old value.
    error = row["error"]
    evidence = row["evidence"]
    duplicate_of = row["duplicate_of"]
    checker_version = row["checker_version"]
    try:
        if row["attempts"] == 0:
            duplicate_of = _find_earlier_duplicate(conn, row)
        if row["check"] is None and entry is None:
            if len(verilays._registry_candidates(row["action_type"])) > 1:
                raise ConfigError(f"{row['action_type']} is registered more than once with different "
                                  "arguments, and this row's params don't say which one it was")
            raise ConfigError(f"{row['action_type']} isn't registered: start the worker with --app <module>")
        verify = _verify_from_check(row, connections) if row["check"] else entry["verify"]
        res = verify(row["params"], row["result"], row)
        if not isinstance(res, CheckResult):
            raise TypeError(f"check returned {res!r}, not a CheckResult")
    except DatabaseDown as e:
        log.info("action %s/%s skipped until the next pass: %s",
                 row["action_id"], row["action_type"], e)
        return
    except ConfigError as e:
        # A verified stays verified: check_error rows go back to pending when the worker restarts.
        status = "verified" if row["status"] == "verified" else "check_error"
        error = str(e)
        log.warning("action %s/%s → %s: %s (fix the worker's config and restart it)",
                    row["action_id"], row["action_type"], status, e)
    except Exception as e:
        # We never found out, so this is expired, not missing: don't blame the agent.
        # Inside the late window the row keeps its status, so a check that recovers
        # can still find the late write; only past the late deadline is it expired.
        past_late_deadline = now >= _late_deadline(row)
        status = "expired" if past_late_deadline else row["status"]
        if past_late_deadline:
            checker_version = CHECKER_VERSION  # this worker produced the expired verdict
        error = repr(e)
        log.warning("action %s/%s check raised → %s (attempt %d)",
                    row["action_id"], row["action_type"], status, attempt, exc_info=True)
    else:
        evidence = res.evidence
        checker_version = res.checker_version
        status = _next_status(row["status"], res.status, past_deadline)
        # exists=False: a row the tool should have deleted and that outlived the deadline is wrong, not missing.
        if status == "missing" and res.evidence.get("still_exists"):
            status = "mismatch"

        if status == "ambiguous":
            evidence = {**res.evidence, "changed_after_verify": True}

        if status == "verified_late":
            # When the write was first seen, as seconds after the deadline: the row's
            # updated_at is the same moment, but the gap is what a reader asks for.
            evidence = {**res.evidence,
                        "late_by_seconds": int((now - row["deadline_at"]).total_seconds())}

        log.info("action %s/%s → %s (check %s, attempt %d) evidence=%s",
                 row["action_id"], row["action_type"], status, res.status, attempt,
                 res.evidence)

    # A verified verdict goes to the cloud as soon as it is set, so turning
    # ambiguous afterwards is a second event: clear cloud_sent to send it too.
    cloud_sent = False if row["status"] == "verified" and status == "ambiguous" else row["cloud_sent"]
    conn.execute(
        "UPDATE verilays_actions SET status = %s, error = %s, evidence = %s, checker_version = %s, duplicate_of = %s,"
        " attempts = %s, updated_at = %s, cloud_sent = %s WHERE action_id = %s",
        (status, error, _jsonb(evidence) if evidence is not None else None, checker_version, duplicate_of, attempt,
         now, cloud_sent, row["action_id"]),
    )

    # Only on a change: a verified row is rechecked every pass until its deadline.
    # No run_id: the tool ran outside a trace, so there's nothing to attach the verdict to.
    if status != row["status"] and status in SCORED_STATUSES and row["run_id"]:
        # Platforms get the version with the evidence; the stored evidence stays what the check found.
        sent_evidence = {**(evidence or {}), "checker_version": checker_version}
        for platform in platforms:
            _send_verdict(platform, row, status, sent_evidence)


def _deliver(conn, now, url, to):
    """Send every final verdict not sent yet to the `to` destination, and mark it sent.

    The statuses in destinations are final when set. missing and mismatch are final once
    the late deadline passes, because before that a later check can still make them verified_late.
    A cloud verified verdict that later turns ambiguous is sent again: _check_row clears cloud_sent.
    Stops at the first failed send: the rest stay unsent and are tried next pass,
    so a down destination costs one timeout per pass, not one per verdict.
    """
    # Where final verdicts are sent: the flag marking a row sent, the statuses that are
    # final as soon as they are set, and the module whose send(url, row) posts it.
    # The webhook gets only failures, and check_error so someone fixes the worker's config;
    # the cloud gets every verdict, verified included.
    destinations = {
        "webhook": ("notified", ("ambiguous", "expired", "check_error"), webhook),
        "cloud": ("cloud_sent", ("verified", "verified_late", "ambiguous", "expired"), cloud),
    }

    flag, final_now, module = destinations[to]
    while True:
        with conn.transaction():
            rows = conn.execute(
                f"SELECT * FROM verilays_actions WHERE NOT {flag}"
                " AND (status = ANY(%s)"
                " OR (status IN ('missing', 'mismatch')"
                "     AND deadline_at + (deadline_at - created_at) <= %s))"
                " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (list(final_now), now, BATCH_SIZE),
            ).fetchall()
            for row in rows:
                if not _send(module, url, row, to):
                    return
                conn.execute(f"UPDATE verilays_actions SET {flag} = true WHERE action_id = %s",
                             (row["action_id"],))
        if len(rows) < BATCH_SIZE:
            return


def _send(module, url, row, to):
    # A destination being down must not stop the worker; the row is sent again next pass.
    try:
        module.send(url, row)
    except Exception as e:
        log.warning("action %s → %s not sent to the %s, retrying next pass: %r",
                    row["action_id"], row["status"], to, e)
        return False
    log.info("action %s → %s sent to the %s", row["action_id"], row["status"], to)
    return True


def _export_spans(conn, now, exporter):
    """Send every final verdict in a trace not exported yet as a span, and mark it exported.

    verified_late, ambiguous, expired and failed are final when set. verified is final at its
    deadline, since until then a recheck can make it ambiguous. missing and mismatch are final
    at the late deadline, since until then a recheck can make them verified_late.
    pending and check_error are never final.
    Each batch is one export request and one UPDATE. A failed export leaves the whole batch
    unmarked for the next pass and stops this one, so a down backend costs one timeout per pass.
    """
    while True:
        with conn.transaction():
            rows = conn.execute(
                "SELECT * FROM verilays_actions"
                " WHERE NOT otel_exported AND run_id IS NOT NULL"
                " AND (status IN ('verified_late', 'ambiguous', 'expired', 'failed')"
                " OR (status = 'verified' AND deadline_at <= %s)"
                " OR (status IN ('missing', 'mismatch')"
                "     AND deadline_at + (deadline_at - created_at) <= %s))"
                " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (now, now, BATCH_SIZE),
            ).fetchall()
            if not rows:
                return
            if not _send_spans(exporter, rows):
                return
            action_ids = [row["action_id"] for row in rows]
            conn.execute("UPDATE verilays_actions SET otel_exported = true WHERE action_id = ANY(%s)",
                         (action_ids,))
        if len(rows) < BATCH_SIZE:
            return


def _send_spans(exporter, rows):
    # Sent synchronously so rows are marked only once the backend took them; the next pass retries otherwise.
    from opentelemetry.sdk.trace.export import SpanExportResult

    try:
        spans = [otel.verdict_span(row) for row in rows]
        result = exporter.export(spans)
    except Exception as e:
        log.warning("%d verdict(s) not exported as spans, retrying next pass: %r", len(rows), e)
        return False
    if result != SpanExportResult.SUCCESS:
        log.warning("%d verdict(s) not exported as spans (%s), retrying next pass", len(rows), result.name)
        return False
    log.info("%d verdict(s) exported as spans", len(rows))
    return True


def _next_status(old_status, checked_status, past_deadline):
    status = "pending"

    if old_status == "verified" and checked_status != "verified":
        status = "ambiguous"
    elif checked_status == "verified":
        # The write is there with the right values; after the deadline it is late, not lost.
        # A verified row is only rechecked before its deadline, so it never lands here late.
        status = "verified_late" if past_deadline else "verified"
    elif checked_status == "mismatch":
        status = "mismatch"
    elif checked_status == "not_found" and past_deadline:
        # missing for now; the row is checked again until its late deadline.
        status = "missing"

    return status


def _find_earlier_duplicate(conn, row):
    """The id of an earlier, not failed, call of the same tool with the same fields_to_compare values
    within its duplicate_window, or None. Only the checks in _ROW_CHECKS (action.postgres, action.mysql,
    action.mongodb, action.mews, action.stripe, action.google_calendar,
    action.calcom) have a duplicate_window.
    """
    if row["system"] not in _ROW_CHECKS or not row["check"]:
        return None
    check = _ROW_CHECKS[row["system"]].from_saved(row["check"])
    if not check.fields_to_compare:
        return None
    # shortcut: every field in fields_to_compare counts, so a different `notes` hides a duplicate;
    # add a separate list of identity fields if that bites.
    arguments = check.fields_to_compare.values()
    window = verilays.parse_duration(check.duplicate_window)
    earlier = conn.execute(
        "SELECT action_id, params FROM verilays_actions"
        " WHERE action_type = %s AND status <> 'failed'"
        " AND (created_at, action_id) < (%s, %s) AND created_at >= %s"
        " ORDER BY created_at, action_id",
        (row["action_type"], row["created_at"], row["action_id"], row["created_at"] - window),
    ).fetchall()
    # Compared like the look-back does, so a retry that rewords a value ("10:00" vs "10:00:00") still counts.
    for candidate in earlier:
        if all(same(row["params"].get(a), candidate["params"].get(a))[0] for a in arguments):
            return candidate["action_id"]
    return None


def retry_check_errors():
    """Move check_error rows back to pending. Called when the worker starts: its config may be fixed now.
    notified is cleared so the verdict the new check reaches is sent too, not only the check_error.
    """
    with store_connect(verilays._dsn) as conn:
        count = conn.execute(
            "UPDATE verilays_actions SET status = 'pending', error = NULL, notified = false, updated_at = now()"
            " WHERE status = 'check_error'"
        ).rowcount
    if count:
        log.info("%d check_error action(s) back to pending for a new try", count)


def run_every(seconds, stop):
    """Run a check pass every `seconds` until `stop` (a threading.Event) is set.

    A failed pass (e.g. the store is down) is logged and tried again next time.
    """
    while not stop.is_set():
        try:
            run_once()
        except Exception:
            log.warning("check pass failed, retrying in %ss", seconds, exc_info=True)
        stop.wait(seconds)

