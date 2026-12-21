"""The hand-labelled traces in examples/judge/traces.json, for the judge in #54.

Checks the file's shape only: every trace has one model call and one tool call,
the tool ran with the arguments the model chose, and each label is usable.
"""

import json
from collections import defaultdict
from pathlib import Path

TRACES = Path(__file__).parent.parent / "examples" / "judge" / "traces.json"


def load():
    by_trace = defaultdict(list)
    for observation in json.loads(TRACES.read_text()):
        by_trace[observation["traceId"]].append(observation)
    return by_trace


def test_each_trace_is_one_model_call_and_one_tool_call():
    traces = load()
    assert 20 <= len(traces) <= 30
    for observations in traces.values():
        assert [o["type"] for o in observations] == ["GENERATION", "TOOL"]
        generation, tool = observations
        (call,) = generation["output"]["tool_calls"]
        assert call["name"] == tool["name"]
        assert call["arguments"] == tool["input"]
        assert generation["input"][0]["role"] == "system"
        assert generation["input"][-1]["role"] == "user"


def test_labels():
    for observations in load().values():
        tool = observations[1]
        meta = tool["metadata"]
        assert meta["expected"] == "verified" and meta["wrong_fields"] == []
        assert meta["judge_expected"] in ("match", "suspect")
        assert set(meta["judge_wrong_fields"]) <= set(tool["input"])
        assert bool(meta["judge_wrong_fields"]) == (meta["judge_expected"] == "suspect")
        assert meta["note"]


def test_both_verdicts_are_covered():
    verdicts = [o[1]["metadata"]["judge_expected"] for o in load().values()]
    assert verdicts.count("match") >= 10 and verdicts.count("suspect") >= 10
