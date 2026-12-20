import itertools

import pytest
from click.testing import CliRunner

from tests.conftest import DSN
from tests.test_cli import app_dir  # noqa: F401 (a fixture)
from verilays.cli import main

module_names = (f"check_config_app_{n}" for n in itertools.count())


@pytest.fixture
def inventory(db, monkeypatch):
    """The table as the migrations left it: stock was renamed to stock_qty."""
    db.execute("DROP TABLE IF EXISTS inventory")
    db.execute("CREATE TABLE inventory (id serial PRIMARY KEY, stock_qty int, state text)")
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    monkeypatch.setenv("DATABASE_URL", DSN)
    yield db
    db.execute("DROP TABLE inventory")


def check_config(app_dir, decorator):
    """Write an app with one set_stock tool under `decorator`, run check-config on it."""
    module = next(module_names)
    (app_dir / f"{module}.py").write_text(f"""
import verilays
from verilays.checks import CheckResult

{decorator}
def set_stock(id, new_stock):
    return {{"id": id}}
""")
    return CliRunner().invoke(main, ["check-config", "--app", module])


def mark(result):
    return result.output.split()[0]


@pytest.mark.parametrize("settings", [
    'lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}',
    'lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}, expected={"state": "active"}',
    'lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}, env_var="DATABASE_URL"',
    'lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}, url_env="DATABASE_URL"',
])
def test_a_tool_whose_columns_exist_passes(inventory, app_dir, settings):
    result = check_config(app_dir, f'@verilays.action.postgres(table="inventory", {settings})')

    assert result.exit_code == 0, result.output
    assert mark(result) == "✓"


def test_a_renamed_compared_column_fails_and_names_the_new_one(inventory, app_dir):
    result = check_config(app_dir, '@verilays.action.postgres(table="inventory", lookup_field="id", '
                                   'fields_to_compare={"stock": "new_stock"})')

    assert result.exit_code == 1
    assert mark(result) == "✗"
    assert '"stock_qty"' in result.output  # the did-you-mean points at the renamed column


@pytest.mark.parametrize("settings", [
    'lookup_field={"item_id": "id"}, fields_to_compare={"stock_qty": "new_stock"}',
    'lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}, expected={"status": "active"}',
    'table="stock_levels", lookup_field="id", fields_to_compare={"stock_qty": "new_stock"}',
])
def test_a_missing_lookup_or_expected_column_or_table_fails(inventory, app_dir, settings):
    if "table=" not in settings:
        settings = f'table="inventory", {settings}'

    result = check_config(app_dir, f"@verilays.action.postgres({settings})")

    assert result.exit_code == 1
    assert mark(result) == "✗"


def test_a_variable_not_set_fails(inventory, app_dir, monkeypatch):
    monkeypatch.delenv("VERILAYS_POSTGRES")

    result = check_config(app_dir, '@verilays.action.postgres(table="inventory", lookup_field="id", '
                                   'fields_to_compare={"stock_qty": "new_stock"})')

    assert result.exit_code == 1
    assert mark(result) == "✗"


def test_a_custom_verify_tool_is_skipped_and_passes(inventory, app_dir):
    result = check_config(app_dir, '@verilays.action(system="crm", '
                                   'verify=lambda params, result, row: CheckResult.verified())')

    assert result.exit_code == 0, result.output
    assert mark(result) == "-"


def test_every_app_given_is_checked(inventory, app_dir):
    (app_dir / "check_config_orders.py").write_text("""
import verilays

@verilays.action.postgres(table="inventory", lookup_field="id", fields_to_compare={"stock_qty": "new_stock"})
def set_stock(id, new_stock): ...
""")
    (app_dir / "check_config_notes.py").write_text("""
import verilays

@verilays.action.postgres(table="inventory", lookup_field="id", fields_to_compare={"stock": "new_stock"})
def restock(id, new_stock): ...
""")

    result = CliRunner().invoke(main, ["check-config", "--app", "check_config_orders", "--app", "check_config_notes"])

    assert result.exit_code == 1
    marks = {line.split()[1]: line.split()[0] for line in result.output.splitlines()}
    assert marks == {"set_stock": "✓", "restock": "✗"}
