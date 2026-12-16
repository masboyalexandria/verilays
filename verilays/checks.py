from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version

try:
    CHECKER_VERSION = version("verilays")
except PackageNotFoundError:  # a source tree that was never installed
    CHECKER_VERSION = "unknown"


@dataclass(frozen=True)
class CheckResult:
    status: str
    evidence: dict = field(default_factory=dict)
    # The verilays version that produced this verdict, so it can be re-audited
    # against the exact rules that made it.
    checker_version: str = CHECKER_VERSION

    @classmethod
    def verified(cls, **evidence):
        return cls("verified", evidence)

    @classmethod
    def mismatch(cls, **evidence):
        return cls("mismatch", evidence)

    @classmethod
    def not_found(cls, **evidence):
        return cls("not_found", evidence)

    @classmethod
    def ambiguous(cls, **evidence):
        return cls("ambiguous", evidence)


class ConfigError(Exception):
    """The worker is set up wrong (a missing env var, an unknown system); retrying won't help."""


class DatabaseDown(Exception):
    """A checked database already failed to answer in this pass; its rows wait for the next pass."""


def by_column(names):
    """"id" or ["room"] → {"id": "id"} or {"room": "room"}: the column and the argument share a name.
    A dict {column: argument} is already in this shape.
    """
    if isinstance(names, dict):
        return names
    if isinstance(names, str):
        return {names: names}
    return {name: name for name in names}


def validate_optional_fields(optional_fields, fields_to_compare):
    """The optional_fields a check may keep: record field names from fields_to_compare.

    A name that isn't compared (a typo, or the argument's name where the record's
    differs) is an error here, at setup: silently ignoring it would leave a field
    the user believes is watched never watched at all.
    """
    if optional_fields is None:
        return []
    if not isinstance(optional_fields, list):
        raise TypeError(f"optional_fields must be a list of field names, got {optional_fields!r}")
    for name in optional_fields:
        if not isinstance(name, str):
            raise TypeError(f"optional_fields names must be str, got {name!r}")
        if name not in fields_to_compare:
            compared = ", ".join(fields_to_compare) or "none"
            raise ValueError(f"optional_fields names {name!r}, which is not in fields_to_compare ({compared})")
    if len(set(optional_fields)) != len(optional_fields):
        raise ValueError(f"optional_fields names a field twice: {optional_fields!r}")
    return list(optional_fields)


def result_for_diff(diff, optional_fields=(), **evidence):
    """The verdict for a compared record: mismatch when a required field differs.

    A difference in an optional field alone still verifies, with the difference
    recorded as optional_differences ({"expected", "got"}, like diff, plus
    "absent": True where the record has no such field at all) instead of in diff,
    so diff — and everything counting it — keeps meaning "a required field is wrong".
    """
    optional = {field: diff[field] for field in optional_fields if field in diff}
    required = {field: value for field, value in diff.items() if field not in optional}
    if required:
        evidence["diff"] = required
    if optional:
        evidence["optional_differences"] = optional
    if required:
        return CheckResult.mismatch(**evidence)
    return CheckResult.verified(**evidence)


def lookup_value(params, result, name):
    if isinstance(result, dict) and name in result:
        return result[name]
    if name in params:
        return params[name]
    raise LookupError(f"neither result nor params has field {name!r} (result was {result!r})")


def check_with_finder(find, lookup_name, compare, optional_fields=()):
    def verify(params, result, row):
        record = find(lookup_value(params, result, lookup_name))
        if record is None:
            return CheckResult.not_found()
        if not isinstance(record, dict):
            raise TypeError(f"find must return a dict or None, got {type(record).__name__}")

        diff = {}
        for field, argument in compare.items():
            expected = params[argument]
            if field in record and record[field] == expected:
                continue
            diff[field] = {"expected": expected, "got": record.get(field)}
            if field not in record:
                diff[field]["absent"] = True
        # An absent optional field verifies like a different one, recorded the same way.
        res = result_for_diff(diff, optional_fields)
        if res.status == "verified":
            evidence = {field: record.get(field) for field in compare}
            return CheckResult.verified(**{**evidence, **res.evidence})
        return res

    return verify
