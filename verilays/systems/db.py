import os
from dataclasses import dataclass, fields

from verilays.checks import ConfigError, by_column


@dataclass(kw_only=True)
class DBCheck:
    """The settings every database check shares. Each database adds where the record lives
    (PostgresCheck and MySQLCheck add `table`) and its own variable prefix (VERILAYS_POSTGRES)."""
    db: str | None = None
    url_env: str | None = None
    lookup_field: str | dict
    fields_to_compare: list | dict
    duplicate_window: str = "1m"
    exists: bool = True
    expected: dict | None = None

    def __post_init__(self):
        # Type hints only warn in the editor; this makes a wrong type fail when the tool's file loads.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {getattr(f.type, '__name__', f.type)}, got {value!r}")
        if self.db is not None and self.url_env is not None:
            raise ValueError("pass db or url_env, not both")
        # A URL here would save its password in the action store.
        if self.url_env is not None and "://" in self.url_env:
            raise ValueError("url_env is the variable's name, like 'DATABASE_URL', not the URL")
        # Saved and read back as {column: argument}, whichever form was passed.
        self.lookup_field = by_column(self.lookup_field)
        if len(self.lookup_field) != 1:
            raise ValueError(f"lookup_field must name one column, got {self.lookup_field!r}")
        self.fields_to_compare = by_column(self.fields_to_compare)
        for column, argument in {**self.lookup_field, **self.fields_to_compare}.items():
            if not isinstance(column, str) or not isinstance(argument, str):
                raise TypeError(f"column and argument names must be str, got {column!r}: {argument!r}")

    @classmethod
    def from_saved(cls, saved):
        """Older rows miss newer keys (the defaults fill them); a newer Verilays's extra keys are dropped."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})

    def read_url(self, prefix):
        """The variable holding the database's URL, and the URL, for the worker.

        url_env="DATABASE_URL" → DATABASE_URL; db="crm" → <prefix>_CRM; neither → <prefix>.
        """
        env = prefix
        if self.url_env is not None:
            env = self.url_env
        elif self.db is not None:
            env = f"{prefix}_{self.db.upper()}"
        if env not in os.environ:
            raise ConfigError(f"{env} is not set; set it to the URL of the database to check")
        return env, os.environ[env]
