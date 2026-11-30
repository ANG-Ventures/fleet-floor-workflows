"""No shared floor job may save a setup-python / setup-node cache from a self-hosted runner (t_ce7d31a1).

The post-step save is an upload over the house uplink. At 0.0-0.1 MB/s (2026-11-30, ha-command-router runs
46419127948 and 46424523501) it outlasted the 20-minute job timeout and cancelled `sast` and `type_check` jobs
whose real steps had all passed. selftest.yml runs on GitHub-hosted runners only and is exempt.
"""

from pathlib import Path

import pytest
import yaml

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows"
HOSTED_ONLY = {"selftest.yml"}
GATE = "runner.environment == 'github-hosted'"


def _setup_steps():
    for path in sorted(WF.glob("*.yml")):
        if path.name in HOSTED_ONLY:
            continue
        doc = yaml.safe_load(path.read_text())
        for job_id, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                uses = step.get("uses", "")
                if uses.startswith(("actions/setup-python@", "actions/setup-node@")):
                    yield pytest.param(path.name, uses, step.get("with") or {}, id=f"{path.name}:{job_id}:{uses.split('@')[0]}")


@pytest.mark.parametrize("name,uses,with_", list(_setup_steps()))
def test_cache_save_is_hosted_only(name, uses, with_):
    cache = str(with_.get("cache", ""))
    assert cache == "" or GATE in cache, f"{name}: {uses} cache={cache!r} saves from self-hosted runners"
    if uses.startswith("actions/setup-node@"):
        # setup-node v5 caches automatically when package.json names a packageManager, even with no `cache:`.
        assert GATE in str(with_.get("package-manager-cache", "")), f"{name}: setup-node automatic cache not gated"


def test_steps_found():
    assert len(list(_setup_steps())) >= 8
