from dataclasses import dataclass

from verilays.systems.base import SystemCheck


@dataclass(kw_only=True)
class DBCheck(SystemCheck):
    """The settings every database check shares. Each database adds where the record lives
    (PostgresCheck and MySQLCheck add `table`) and its own variable prefix (VERILAYS_POSTGRES).

    db and url_env are the old names of instance and env_var. Both names are saved with the same value,
    so a worker from before instance/env_var still reads the row.
    """
    db: str | None = None
    url_env: str | None = None
    duplicate_window: str = "1m"
    exists: bool = True
    expected: dict | None = None

    def __post_init__(self):
        if self.db is not None and self.url_env is not None:
            raise ValueError("pass db or url_env, not both")
        # A URL here would save its password in the action store.
        if self.url_env is not None and "://" in self.url_env:
            raise ValueError("url_env is the variable's name, like 'DATABASE_URL', not the URL")
        if self.db is not None and self.instance is not None:
            raise ValueError("pass db or instance, not both; db is the old name of instance")
        if self.url_env is not None and self.env_var is not None:
            raise ValueError("pass url_env or env_var, not both; url_env is the old name of env_var")
        if self.db is not None:
            self.instance = self.db
        if self.url_env is not None:
            self.env_var = self.url_env
        super().__post_init__()
        self.db, self.url_env = self.instance, self.env_var
        if not self.exists and self.optional_fields:
            # A delete check compares no fields; naming optional ones is a setting
            # mistake, and ignoring it would hide that.
            raise ValueError("optional_fields needs exists=True; an exists=False delete check compares no fields")

    @classmethod
    def from_saved(cls, saved):
        """A row saved with both names reads the new one; a row from before instance/env_var has only the old."""
        saved = dict(saved)
        if "instance" in saved:
            saved.pop("db", None)
        if "env_var" in saved:
            saved.pop("url_env", None)
        return super().from_saved(saved)
