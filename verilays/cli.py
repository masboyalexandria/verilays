import importlib
import logging
import os
import re
import signal
import sys
import threading

import click

import verilays
from verilays.report import report as build_report
from verilays.tester.run import CalendarDown, StoreDown
from verilays.tester.settings import SettingsError, load
from verilays.worker import retry_check_errors, run_every, run_once


@click.group()
def main():
    pass


@main.command()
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


@main.group()
def tester():
    """Call a booking agent and check that what it said actually arrived."""


@tester.command()
@click.option("--number", required=True, help="The line to call, in international form, e.g. +97230000000.")
@click.option("--language", type=click.Choice(["he", "en"]), default="he", show_default=True)
def run(number, language):
    """Book one visit on a call, cancel it, and check both against the test calendar."""
    if not re.fullmatch(r"\+\d{8,15}", number):
        raise click.BadParameter("use the international form with no spaces, e.g. +97230000000", param_hint="--number")
    try:
        settings = load(os.environ)
    except SettingsError as e:
        raise click.ClickException(str(e))
    try:
        from verilays.tester.run_command import run_tester
    except ModuleNotFoundError as e:
        raise click.ClickException(f"the tester needs its extra: pip install \"verilays[tester]\" ({e.name} is missing)")
    logging.basicConfig(format="%(levelname)s %(message)s")
    logging.getLogger("verilays").setLevel(logging.INFO)
    try:
        click.echo(run_tester(settings, number, language))
    except (StoreDown, CalendarDown) as e:
        raise click.ClickException(str(e))


@main.command()
def report():
    """Print action counts per tool and status, then every action that needs attention."""
    if "VERILAYS_DSN" not in os.environ:
        raise click.ClickException("no DSN: set VERILAYS_DSN to the action store's URL")
    click.echo(build_report(os.environ["VERILAYS_DSN"]))
