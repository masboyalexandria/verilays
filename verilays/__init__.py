import dataclasses
import datetime
import functools
import inspect
import logging
import re
from collections.abc import Callable

from verilays import store
from verilays.checks import CHECKER_VERSION, by_column, check_with_finder
from verilays.systems.google_calendar import GoogleCalendarCheck
from verilays.systems.mysql import MySQLCheck
from verilays.systems.postgres import PostgresCheck
from opentelemetry import trace

__version__ = CHECKER_VERSION

log = logging.getLogger(__name__)
_dsn = None

registry = {}

_UNITS = {"s": "seconds", "m": "minutes", "h": "hours"}


def parse_duration(text: str) -> datetime.timedelta:
    """"10s", "5m", "1h" → a timedelta. Anything else raises ValueError."""
    match = re.fullmatch(r"(\d+)([smh])", text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"deadline must look like '10s', '5m' or '1h', got {text!r}")
    amount, unit = match.groups()
    return datetime.timedelta(**{_UNITS[unit]: int(amount)})


def init(dsn: str) -> None:
    global _dsn
    dsn = store.plain_postgres_url(dsn)
    store.create_table(dsn)
    _dsn = dsn

def _record(type, system, arguments, result, deadline, status="pending", error=None, check=None, run_id=None,
            span_id=None, saved_fields=None):
    if _dsn is None:
        log.warning("%s not recorded: verilays.init(dsn) was never called", type)
        return
    if arguments is None:  # _arguments already warned why
        return
    if check is not None and saved_fields is None:
        [lookup] = check["lookup_field"].values()
        saved_fields = (lookup, tuple(check["fields_to_compare"].values()))
    if saved_fields is not None:
        lookup, compared_arguments = saved_fields
        saved_names = {lookup, *compared_arguments}
        arguments = {k: v for k, v in arguments.items() if k in saved_names}
        result = {lookup: result[lookup]} if isinstance(result, dict) and lookup in result else None
    try:
        store.insert_action(_dsn, type, system, arguments, result, deadline, status=status,
                            error=error, check=check, run_id=run_id, span_id=span_id)
    except Exception as e:
        log.warning("insert record error: %s", e)

def _current_trace_ids():
    """The caller's OTel/Langfuse (trace id, span id), or (None, None) when the tool runs outside a trace.

    The span id is the current span: with Langfuse's LangChain handler, the tool call itself.
    """
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    trace_id = format(ctx.trace_id, "032x")
    span_id = format(ctx.span_id, "016x")
    return trace_id, span_id

def _arguments(name, bound, from_state):
    """The arguments the check reads: the tool's own, or with from_state the fields of its first argument.

    A LangGraph node takes one state: a dict or TypedDict, a dataclass, or a Pydantic model.
    Any other state gives None, so the call isn't recorded, with a warning.
    """
    if not from_state:
        return dict(bound.arguments)
    state = next(iter(bound.arguments.values()), None)
    if isinstance(state, dict):
        return dict(state)
    if dataclasses.is_dataclass(state) and not isinstance(state, type):
        return {field.name: getattr(state, field.name) for field in dataclasses.fields(state)}
    if hasattr(state, "model_dump"):
        return state.model_dump()
    log.warning("%s runs but is not checked: its state must be a dict, dataclass or Pydantic model, got %r",
                name, state)
    return None

def _action(tool_name: str | None = None, *, system: str, verify: Callable | None = None, check: dict | None = None,
           deadline: str = "1m", from_state: bool = False,
           saved_fields: tuple[str, tuple[str, ...]] | None = None) -> Callable:
    """With check (saved in the row), the worker needs no app code; without it, verify is required.

    tool_name: the function's name when left out; pass it when the agent knows the tool by another name.

    deadline: how long the worker keeps looking for the write before the action is missing.

    from_state: read the checked fields from the first argument (a LangGraph node's state).
    saved_fields: the lookup name and the argument names to keep for a finder-based check.
    """
    deadline = parse_duration(deadline)
    if check is None:
        if not callable(verify):
            raise TypeError(f"verify must be a function, got {verify!r}")
        inspect.signature(verify).bind(None, None, None)  # the worker calls verify(params, result, row)

    def decorate(fn):
        name = tool_name or fn.__name__
        sig = inspect.signature(fn)
        if verify is not None:
            registry[name] = {"system": system, "verify": verify}

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                try:
                    result = await fn(*args, **kwargs)  # the only real difference: await
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields)
                    raise
                _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                        span_id=span_id, saved_fields=saved_fields)
                return result
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields)
                    raise
                _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                        span_id=span_id, saved_fields=saved_fields)
                return result

        return wrapper

    return decorate


def _leave_unchecked(fn, tool_name, error):
    name = tool_name or fn.__name__
    log.warning("%s runs but is not checked: %s", name, error)
    return fn


def _postgres(tool_name: str | None = None, *, table: str, db: str | None = None, url_env: str | None = None,
              lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
              deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
              expected: dict | None = None, from_state: bool = False) -> Callable:
    """The worker reads the database's URL from VERILAYS_POSTGRES and checks the row with pg_row_matches.

    db: only when the agent writes to more than one database; db="crm" reads VERILAYS_POSTGRES_CRM instead.
    url_env: the NAME of the variable the agent already connects with, not its value:
    url_env="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = PostgresCheck(db=db, url_env=url_env, table=table, lookup_field=lookup_field,
                              fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="postgres", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _mysql(tool_name: str | None = None, *, table: str, db: str | None = None, url_env: str | None = None,
           lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
           deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
           expected: dict | None = None, from_state: bool = False) -> Callable:
    """The worker reads the database's URL from VERILAYS_MYSQL and checks the row with mysql_row_matches.

    db: only when the agent writes to more than one database; db="crm" reads VERILAYS_MYSQL_CRM instead.
    url_env: the NAME of the variable the agent already connects with, not its value:
    url_env="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = MySQLCheck(db=db, url_env=url_env, table=table, lookup_field=lookup_field,
                           fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="mysql", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _google_calendar(tool_name: str | None = None, *, calendar: str | None = None, lookup_field: str | None = None,
                     fields_to_compare: list[str] | dict, deadline: str = "1m", from_state: bool = False) -> Callable:
    """The worker reads the calendar's id from VERILAYS_GOOGLE_CALENDAR and checks the event in it.

    calendar: only when the agent books into more than one calendar; calendar="support" reads
    VERILAYS_GOOGLE_CALENDAR_SUPPORT instead.
    lookup_field: "event_id" when the tool returns (or takes) the event's id under that name.
    Without it, the event is found by its start time and attendee email.
    fields_to_compare: ["start", "attendee_email"] when the arguments share the event fields' names,
    {"start": "start_time"} (event field: argument) when they don't.
    The fields: start, end, title, attendee_email, attendee_name.
    """
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        check = GoogleCalendarCheck(calendar=calendar, lookup_field=lookup_field, fields_to_compare=fields_to_compare)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    compared_arguments = tuple(check.fields_to_compare.values())
    record = _action(tool_name, system="google_calendar", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, saved_fields=(check.lookup_field, compared_arguments))

    return _require_arguments(record, tool_name, compared_arguments, from_state)


def _require_arguments(record, tool_name, compared_arguments, from_state=False):
    def decorate(fn):
        if not from_state:
            takes = inspect.signature(fn).parameters
            missing = [argument for argument in compared_arguments if argument not in takes]
            if missing:
                error = f"fields_to_compare names {missing}, which {fn.__name__} doesn't take"
                return _leave_unchecked(fn, tool_name, error)
        return record(fn)

    return decorate


def _custom(tool_name: str | None = None, *, find: Callable | None = None,
            lookup_field: str | dict | None = None, fields_to_compare: list[str] | dict | None = None,
            verify: Callable | None = None, system: str = "custom", deadline: str = "1m") -> Callable:
    """Look up a dict by key in the app and compare fields with the tool's arguments.

    lookup_field takes its value from the result first, then the arguments. Use
    fields_to_compare={"record_field": "argument"} when the names differ.
    Load the module with --app so the worker can call find or verify.
    """
    if find is None and lookup_field is None and fields_to_compare is None:
        return _action(tool_name, system=system, verify=verify, deadline=deadline)

    try:
        if verify is not None or not callable(find):
            raise TypeError("pass a callable find or a verify function")
        parse_duration(deadline)
        if not isinstance(lookup_field, (str, dict)):
            raise TypeError("lookup_field must be a str or dict")
        if fields_to_compare is not None and not isinstance(fields_to_compare, (list, dict)):
            raise TypeError("fields_to_compare must be a list or dict")
        lookup = by_column(lookup_field)
        compare = dict(by_column(fields_to_compare or []))
        if len(lookup) != 1:
            raise ValueError("lookup_field must name one field")
        for field, argument in (*lookup.items(), *compare.items()):
            if not isinstance(field, str) or not isinstance(argument, str):
                raise TypeError("field and argument names must be str")
    except (TypeError, ValueError) as exc:
        error = exc
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    [lookup_name] = lookup.values()
    compared_arguments = tuple(compare.values())
    record = _action(tool_name, system=system, verify=check_with_finder(find, lookup_name, compare),
                     deadline=deadline, saved_fields=(lookup_name, compared_arguments))
    return _require_arguments(record, tool_name, compared_arguments)


class _Action:
    """Record actions with a built-in Postgres or MySQL check or an app-provided finder or verifier."""
    __call__ = staticmethod(_action)
    postgres = staticmethod(_postgres)
    mysql = staticmethod(_mysql)
    google_calendar = staticmethod(_google_calendar)
    custom = staticmethod(_custom)


action = _Action()


class _LangGraph:
    """verilays.langgraph(...) and verilays.langgraph.postgres(...), for a LangGraph node.

    The same as verilays.action, except the checked fields are read from the node's state, its first argument.
    A new system added to _Action gets its line here too.
    """
    __call__ = staticmethod(functools.partial(_action, from_state=True))
    postgres = staticmethod(functools.partial(_postgres, from_state=True))
    mysql = staticmethod(functools.partial(_mysql, from_state=True))
    google_calendar = staticmethod(functools.partial(_google_calendar, from_state=True))


langgraph = _LangGraph()
