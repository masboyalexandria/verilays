import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, fields

from verilays.checks import CheckResult, ConfigError, DatabaseDown, by_column, validate_optional_fields


@dataclass(kw_only=True)
class SystemCheck:
    """The settings every system's check shares: which argument finds the record, which to compare,
    and which variable holds the system's URL. Each system adds where the record lives (PostgresCheck adds `table`)."""
    lookup_field: str | dict
    fields_to_compare: list | dict
    instance: str | None = None
    env_var: str | None = None
    # Compared fields whose difference alone still verifies (see checks.result_for_diff).
    # Record field names, as fields_to_compare names them, not argument names.
    optional_fields: list = field(default_factory=list)

    def __post_init__(self):
        # Type hints only warn in the editor; this makes a wrong type fail when the tool's file loads.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {getattr(f.type, '__name__', f.type)}, got {value!r}")
        # Saved and read back as {column: argument}, whichever form was passed.
        # None only where a system's check allows it (GoogleCalendarCheck); the type check above rejects it elsewhere.
        lookup = {}
        if self.lookup_field is not None:
            self.lookup_field = lookup = by_column(self.lookup_field)
            if len(lookup) != 1:
                raise ValueError(f"lookup_field must name one column, got {lookup!r}")
        self.fields_to_compare = by_column(self.fields_to_compare)
        for column, argument in {**lookup, **self.fields_to_compare}.items():
            if not isinstance(column, str) or not isinstance(argument, str):
                raise TypeError(f"column and argument names must be str, got {column!r}: {argument!r}")
        self.optional_fields = validate_optional_fields(self.optional_fields, self.fields_to_compare)
        if self.instance is not None and self.env_var is not None:
            raise ValueError("pass instance or env_var, not both")
        # A URL here would save its password in the action store.
        if self.env_var is not None and "://" in self.env_var:
            raise ValueError("env_var is the variable's name, like 'DATABASE_URL', not the URL")

    def read_env(self, prefix):
        """The variable holding the system's URL, and the URL, for the worker.

        env_var="DATABASE_URL" → DATABASE_URL; instance="crm" → <prefix>_CRM; neither → <prefix>.
        """
        env = prefix
        if self.env_var is not None:
            env = self.env_var
        elif self.instance is not None:
            env = f"{prefix}_{self.instance.upper()}"
        if env not in os.environ:
            raise ConfigError(f"{env} is not set; set it to the URL of the system to check")
        return env, os.environ[env]

    @classmethod
    def from_saved(cls, saved):
        """Older rows miss newer keys (the defaults fill them); a newer Verilays's extra keys are dropped."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})


class System(ABC):
    """The worker side of a system. A system fills in `connect` and `check`, and `is_down`/`close`
    when it holds a connection; `verify_from_saved` does the rest, the same way for every system."""
    env_prefix: str      # "VERILAYS_POSTGRES"
    check_class: type    # PostgresCheck

    @abstractmethod
    def connect(self, value, env):
        """Open the system read-only from the variable's value. Called once per pass per value."""

    @abstractmethod
    def check(self, client, check, params, result, row) -> CheckResult:
        """Read the record back through `client` and compare it with what the tool claimed."""

    def is_down(self, error) -> bool:
        """True for an error that means the system stopped answering (a timeout, a lost connection),
        so its other rows wait for the next pass instead of each waiting the full timeout."""
        return False

    def close(self, client):
        pass

    def verify_from_saved(self, saved_check, connections):
        """The worker's entry: the saved check → a verify function on this pass's connection.

        `connections` maps a variable's value to its client, or to None once it failed to answer in this pass.
        """
        check = self.check_class.from_saved(saved_check)
        env, value = check.read_env(self.env_prefix)
        if value in connections and connections[value] is None:
            raise DatabaseDown(f"the system in {env} didn't answer earlier in this pass")
        if value not in connections:
            try:
                connections[value] = self.connect(value, env)
            except Exception as e:
                if self.is_down(e):
                    connections[value] = None
                raise
        client = connections[value]

        def verify(params, result, row):
            try:
                return self.check(client, check, params, result, row)
            except Exception as e:
                if self.is_down(e):
                    self.close(client)
                    connections[value] = None
                raise

        return verify
