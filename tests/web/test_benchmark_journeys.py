"""A missing page or a different record cannot count as a fast result."""

import re
from pathlib import Path

from tools.ci.benchmark_journeys import journey_table


def test_router_and_journeys_cover_the_same_paths():
    source = (Path(__file__).resolve().parents[2] / "frontend/src/router/router.tsx").read_text()
    paths = set(re.findall(r"path: '(/[^']*)'", source))
    paths.update("/settings/" + name for name in re.findall(r"createSettingsSectionRoute\('([^']+)'\)", source))
    journeys = journey_table("run-1")
    assert {j.path for j in journeys if j.name != "fallback"} == paths
    assert len({j.name for j in journeys}) == len(journeys)
    assert {j.url for j in journeys if j.path.endswith("/$episodeId")} == {"#/series/900001/episodes/1003"}
    assert all(j.selector and j.budget in {50, 100, 300} for j in journeys)
