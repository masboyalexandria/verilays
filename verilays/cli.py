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


@main.command()
@env_file_option
@click.option("--app", help="Module with custom find= or verify= tools, e.g. myapp.tools. Not needed for"
                            " action.postgres.")
@click.option("--once", is_flag=True, help="Check every pending action once, then exit.")
@click.option("--every", type=float, help="Check every N seconds until stopped (Ctrl-C or SIGTERM).")
def worker(app, once, every):
    """Check pending actions. The action store's DSN comes from VERILAYS_DSN or the app's init."""
    if once and every is not None:
        raise click.UsageError("pass --once or --every N, not both")
    if not once and every is None:
        raise click.UsageError("pass --once or --every N")
    verilays._worker_running = True  # this command is the worker; an init(worker_every=...) in --app starts none
    if app:
        sys.path.insert(0, os.getcwd())
        try:
            importlib.import_module(app)
        except ImportError as e:
            raise click.ClickException(f"can't import --app {app}: {e}")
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
