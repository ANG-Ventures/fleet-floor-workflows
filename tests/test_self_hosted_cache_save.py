"""No shared floor job may save a setup-python / setup-node cache from a self-hosted runner (t_ce7d31a1).

The post-step save is an upload over the house uplink. At 0.0-0.1 MB/s (2026-11-30, ha-command-router runs
46419127948 and 46424523501) it outlasted the 20-minute job timeout and cancelled `sast` and `type_check` jobs
whose real steps had all passed. selftest.yml runs on GitHub-hosted runners only and is exempt.

The check compares the whole expression, not a substring: `... && 'pip' || 'pip' }}` and
`${{ runner.environment == 'github-hosted' || true }}` both contain the gate text and both cache on self-hosted.
"""

import unittest
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows"
HOSTED_ONLY = {"selftest.yml"}
CACHE_OK = {
    "actions/setup-python": {"", "${{ runner.environment == 'github-hosted' && 'pip' || '' }}"},
    "actions/setup-node": {"", "${{ runner.environment == 'github-hosted' && 'npm' || '' }}"},
}
PM_CACHE_OK = "${{ runner.environment == 'github-hosted' }}"


def setup_steps():
    for path in sorted(WF.glob("*.yml")):
        if path.name in HOSTED_ONLY:
            continue
        doc = yaml.safe_load(path.read_text())
        for job_id, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                uses = step.get("uses", "")
                if uses.startswith(("actions/setup-python@", "actions/setup-node@")):
                    yield f"{path.name}:{job_id}:{uses.split('@')[0]}", uses.split("@")[0], step.get("with") or {}


def violations(action, with_):
    """Return the reasons this setup step can save a cache from a self-hosted runner (empty = gated)."""
    out = []
    cache = " ".join(str(with_.get("cache", "")).split())
    if cache not in CACHE_OK[action]:
        out.append(f"cache={cache!r} is not one of {sorted(CACHE_OK[action])}")
    if action == "actions/setup-node":
        # setup-node v5 caches automatically when package.json names a packageManager, with no `cache:`.
        pm = " ".join(str(with_.get("package-manager-cache", "")).split())
        if pm != PM_CACHE_OK:
            out.append(f"package-manager-cache={pm!r} is not {PM_CACHE_OK!r}")
    return out


class SelfHostedCacheSave(unittest.TestCase):
    def test_steps_found(self):
        self.assertGreaterEqual(len(list(setup_steps())), 8)

    def test_cache_save_is_hosted_only(self):
        for where, action, with_ in setup_steps():
            with self.subTest(where):
                self.assertEqual(violations(action, with_), [], where)

    def test_checker_rejects_near_misses(self):
        gated_py = "${{ runner.environment == 'github-hosted' && 'pip' || '' }}"
        gated_pm = PM_CACHE_OK
        bad = [
            ("actions/setup-python", {"cache": "pip"}),
            ("actions/setup-python", {"cache": "${{ runner.environment == 'github-hosted' && 'pip' || 'pip' }}"}),
            ("actions/setup-python", {"cache": gated_py.replace(" }}", " || true }}")}),
            ("actions/setup-python", {"cache": "${{ runner.environment != 'github-hosted' && 'pip' || '' }}"}),
            ("actions/setup-node", {"cache": "${{ runner.environment == 'github-hosted' && 'npm' || 'npm' }}",
                                    "package-manager-cache": gated_pm}),
            ("actions/setup-node", {"package-manager-cache": "${{ runner.environment == 'github-hosted' || true }}"}),
            ("actions/setup-node", {}),
        ]
        for action, with_ in bad:
            with self.subTest(f"{action} {with_}"):
                self.assertNotEqual(violations(action, with_), [])
        self.assertEqual(violations("actions/setup-python", {"cache": gated_py}), [])
        self.assertEqual(violations("actions/setup-node", {"package-manager-cache": gated_pm}), [])


if __name__ == "__main__":
    unittest.main()
