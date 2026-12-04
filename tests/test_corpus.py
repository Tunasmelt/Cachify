"""The bust-trace corpus (M6.1, ``pytest -m corpus``): a QA-style regression suite.

Each file in ``tests/corpus/`` is one agent session that busts its prompt cache the way real
agents do, or a healthy control that fixes it. Every line states the classification and
diagnosis it must get, so a change to segmenting, lineage, classification or diagnosis that
alters any outcome fails here, naming the scenario and line.
"""

from pathlib import Path

import pytest
from sqlalchemy import select

from pcg.classify import CacheClass
from pcg.diagnose import Diagnosis
from pcg.replay import replay
from pcg.store import requests
from tests.corpus.build import SCENARIOS, Scenario, main, path_for, stale

pytestmark = pytest.mark.corpus

WIRE_FORMATS = {"anthropic-messages", "openai-chat", "openai-responses", "gemini"}


def outcomes(path: Path) -> list[tuple[str | None, str | None]]:
    with replay(path) as result, result.store.engine.connect() as connection:
        assert result.mismatches == (), "\n".join(
            f"{path.name}:{m.line} {m.field}: expected {m.expected}, got {m.actual}"
            for m in result.mismatches
        )
        assert result.checked == len(result.request_ids)
        rows = {
            row.id: (row.classification, row.diagnosis)
            for row in connection.execute(
                select(requests.c.id, requests.c.classification, requests.c.diagnosis)
            )
        }
    return [rows[request_id] for request_id in result.request_ids]


def test_committed_files_match_the_scenarios() -> None:
    assert stale() == [], "run: python -m tests.corpus.build"
    assert main(["--check"]) == 0


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_scenario_replays_exactly_as_expected(scenario: Scenario) -> None:
    found = outcomes(path_for(scenario))

    classes = [classification for classification, _ in found]
    assert CacheClass.UNEXPLAINED not in classes
    assert classes[0] == CacheClass.COLD_START  # every session starts cold
    busts = {diagnosis for classification, diagnosis in found if classification == "BUST"}
    assert busts == set(scenario.diagnoses)
    if scenario.control:
        assert scenario.name.startswith("healthy_")
        assert "BUST" not in classes


def test_corpus_covers_every_diagnosis_and_wire_format() -> None:
    assert set().union(*(s.diagnoses for s in SCENARIOS)) == {d.value for d in Diagnosis}
    assert {s.wire_format for s in SCENARIOS} == WIRE_FORMATS
    busting = {s.wire_format for s in SCENARIOS if not s.control}
    controls = {s.wire_format for s in SCENARIOS if s.control}
    assert busting == controls == WIRE_FORMATS


def test_names_are_unique_and_sessions_stay_in_their_file() -> None:
    names = [s.name for s in SCENARIOS]
    assert len(names) == len(set(names))
    for scenario in SCENARIOS:
        assert {entry["wire_format"] for entry in scenario.lines} == {scenario.wire_format}
        assert len({entry.get("session") for entry in scenario.lines}) == 1
