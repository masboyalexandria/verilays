import difflib
import importlib
import logging
import os
import shutil
import signal
import sys
import threading
from pathlib import Path

import click

import verilays
from verilays.mcp import serve
from verilays.store import plain_postgres_url
from verilays.report import report as build_report
from verilays.systems.postgres import Postgres
from verilays.worker import retry_check_errors, run_every, run_once


@click.group()
def main():
    pass


def load_dotenv(path):
    """KEY=value lines → os.environ. A variable already set keeps its value. Blank and # lines are skipped."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _load_env_file(ctx, param, path):
    # The default ./.env may be absent; a path the user passes must exist.
    if ctx.get_parameter_source(param.name) is not click.core.ParameterSource.DEFAULT and not path.is_file():
        raise click.BadParameter(f"{path} not found")
    load_dotenv(path)


env_file_option = click.option(
    "--env-file", type=click.Path(dir_okay=False, path_type=Path), default=".env", show_default=True,
    expose_value=False, is_eager=True, callback=_load_env_file,
    help="Settings file. A variable already set in the environment wins over it.")


def _import_apps(apps):
    sys.path.insert(0, os.getcwd())
    for app in apps:
        try:
            importlib.import_module(app)
        except ImportError as e:
            raise click.ClickException(f"can't import --app {app}: {e}")


@main.command()
@env_file_option
@click.option("--app", "apps", multiple=True,
              help="Module with custom find= or verify= tools, e.g. myapp.tools. Repeat it for more modules."
                   " Not needed for action.postgres.")
@click.option("--once", is_flag=True, help="Check every pending action once, then exit.")
@click.option("--every", type=float, help="Check every N seconds until stopped (Ctrl-C or SIGTERM).")
def worker(apps, once, every):
    """Check pending actions. The action store's DSN comes from VERILAYS_DSN or the app's init."""
    if once and every is not None:
        raise click.UsageError("pass --once or --every N, not both")
    if not once and every is None:
        raise click.UsageError("pass --once or --every N")
    verilays._worker_running = True  # this command is the worker; an init(worker_every=...) in --app starts none
    if apps:
        _import_apps(apps)
    if verilays._dsn is None:
        if "VERILAYS_DSN" not in os.environ:
            raise click.ClickException("no DSN: set VERILAYS_DSN, or have --app call verilays.init(dsn)")
        verilays.init(os.environ["VERILAYS_DSN"])
    logging.basicConfig(format="%(levelname)s %(message)s")
    logging.getLogger("verilays").setLevel(logging.INFO)
    retry_check_errors()
    if once:
        run_once()
        return

    # SIGTERM (docker stop) finishes the current pass, then exits, instead of killing it mid-way.
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    run_every(every, stop)


@main.command("check-config")
@env_file_option
@click.option("--app", "apps", required=True, multiple=True,
              help="Module with the decorated tools, e.g. myapp.tools. Repeat it for more modules.")
def check_config(apps):
    """Confirm that every table and column the decorators name exists. Run it in CI after the migrations.

    It reads the same variables as the worker (VERILAYS_POSTGRES, ..._<INSTANCE>, env_var=), pointed at the CI
    database. Exits 1 when a tool can't be checked.
    """
    verilays._worker_running = True  # an init(worker_every=...) in --app must not start a worker here
    _import_apps(apps)
    systems = {"postgres": Postgres()}
    connections = {}  # one per database URL, shared by every tool that points at it
    failed = False
    for tool in verilays.tools:
        name, system_name = tool["name"], tool["system"]
        system = systems.get(system_name)
        if tool["check"] is None:
            mark, detail = "-", "skipped: custom verify= check"
        elif system is None:
            mark, detail = "-", "skipped: check-config checks Postgres tools"
        else:
            try:
                mark, detail = _check_columns(system, tool["check"], connections)
            except Exception as e:  # a variable not set, a refused login, a missing table
                first_line = str(e).splitlines()[0]
                mark, detail = "✗", first_line
        failed = failed or mark == "✗"
        click.echo(f"{mark} {name}  {system_name}  {detail}")
    for client in connections.values():
        client.close()
    if failed:
        sys.exit(1)


def _check_columns(system, saved, connections):
    """("✓", "table(columns)") when the table has every column the check reads, else ("✗", what's missing)."""
    check = system.check_class.from_saved(saved)
    env, url = check.read_env(system.env_prefix)
    if url not in connections:
        connections[url] = system.connect(url, env)
    have = system.columns(connections[url], check.table)
    want = list(dict.fromkeys([*check.lookup_field, *check.fields_to_compare, *(check.expected or {})]))
    problems = []
    for column in want:
        if column in have:
            continue
        closest = difflib.get_close_matches(column, have, n=1)
        hint = f' (did you mean "{closest[0]}"?)' if closest else ""
        problems.append(f'{check.table} has no column "{column}"{hint}')
    if problems:
        return "✗", "; ".join(problems)
    return "✓", f"{check.table}({', '.join(want)})"


@main.command()
@env_file_option
def report():
    """Print action counts per tool and status, then every action that needs attention."""
    if "VERILAYS_DSN" not in os.environ:
        raise click.ClickException("no DSN: set VERILAYS_DSN to the action store's URL")
    dsn = plain_postgres_url(os.environ["VERILAYS_DSN"])
    click.echo(build_report(dsn))


@main.command("mcp")
@env_file_option
def mcp_server():
    """Run a read-only MCP server over stdio, so an agent can ask which actions failed."""
    if "VERILAYS_DSN" not in os.environ:
        raise click.ClickException("no DSN: set VERILAYS_DSN to the action store's URL")
    try:
        import mcp  # noqa: F401
    except ImportError:
        raise click.ClickException("the MCP server needs the mcp extra: pip install \"verilays[mcp]\"")
    dsn = plain_postgres_url(os.environ["VERILAYS_DSN"])
    serve(dsn)


@main.command()
@click.option("--claude", is_flag=True, help="Install into .claude/skills, for Claude Code, instead of .agents/skills.")
def skill(claude):
    """Install the Verilays skill, so a coding agent can add Verilays to your agent."""
    source = Path(verilays.__file__).parent / "skill"  # in the wheel
    if not source.is_dir():
        source = Path(verilays.__file__).parent.parent / "skills" / "verilays"  # in a source checkout
    target = Path(".claude/skills" if claude else ".agents/skills") / "verilays"
    shutil.copytree(source, target, dirs_exist_ok=True)
    click.echo(f"installed the Verilays skill in {target}")


@main.command()
@env_file_option
@click.option("--actions", "actions_path", type=click.Path(exists=True, dir_okay=False),
              help="Past calls: CSV/Excel, or a Retell / Vapi / Langfuse JSON export.")
@click.option("--from", "platform", type=click.Choice(["retell", "vapi", "langfuse"]),
              help="Pull the last 7 days of calls from the platform instead, with the key in RETELL_API_KEY,"
                   " VAPI_API_KEY or LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY.")
@click.option("--since", help="With --from: start later than 7 days ago, e.g. 2d or 2026-12-10.")
@click.option("--until", help="With --from: end before now, e.g. 1d or 2026-12-12.")
@click.option("--records", "records_path", type=click.Path(exists=True, dir_okay=False),
              help="Records as they are now: CSV/Excel, JSON, or a Google Calendar .ics export."
                   " Not needed when every tool's setup names a system to read live.")
@click.option("--setup", "setup_path", type=click.Path(exists=True, dir_okay=False),
              help="YAML: how each tool's calls are checked. Without it, prints the tools found and a draft setup.")
def lookback(actions_path, platform, since, until, records_path, setup_path):
    """Check past calls against the records as they are now. Only reads; never calls the agent's tools."""
    import datetime

    from verilays import lookback as core
    from verilays.lookback.live import read_live
    from verilays.lookback.pull import PullError, pull

    if (actions_path is None) == (platform is None):
        raise click.UsageError("give --actions FILE or --from retell|vapi|langfuse, one of them")
    if platform is None and (since or until):
        raise click.UsageError("--since and --until go with --from")
    setup_text = None
    if setup_path is not None:
        setup_text = Path(setup_path).read_text(encoding="utf-8")
    pulled = None
    try:
        columns = core.read_columns(setup_text) if setup_text is not None else {}
        if platform is not None:
            pulled = pull(platform, since, until)
            actions = pulled.actions
        else:
            actions = core.load_actions(actions_path, columns=columns)
        if setup_text is None:
            if records_path is None:
                raise click.UsageError("give --records FILE, or a --setup that reads the records live")
            records = core.load_records(records_path)
            click.echo(core.render_draft(actions, records))
            return
        setups = core.read_setup(setup_text)
        from_file = sorted(name for name, setup in setups.items() if setup.system is None)
        if from_file and records_path is None:
            raise click.UsageError(f"give --records FILE for {', '.join(from_file)}, or a system to read live")
        records = core.load_records(records_path) if records_path is not None else []
    except (core.FileError, PullError) as e:
        raise click.ClickException(str(e))

    live_records, skipped = read_live(actions, setups)
    for tool, reason in skipped.items():
        click.echo(f"warning: {tool} not checked: {reason}", err=True)
    verdicts = core.run_lookback(actions, records, setups, live_records, skipped)
    checked_at = datetime.datetime.now(datetime.timezone.utc)
    # The full report, with values, goes to a file; standard output, which an AI assistant may read, gets none.
    report_path = Path.cwd() / f"verilays-report-{checked_at:%Y-%m-%d}.html"
    try:
        report_path.write_text(core.render_html(verdicts, checked_at, pulled=pulled), encoding="utf-8")
    except OSError as e:
        raise click.ClickException(f"couldn't write the report to {report_path}: {e.strerror}")
    click.echo(core.render_brief(verdicts, report_path))
