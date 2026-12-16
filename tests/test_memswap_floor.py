"""memswap-floor: a memory-capped container must set --memory-swap equal to --memory (t_8e93cc50).

Runs the EXACT scanner embedded in memswap-floor.yml (extracted from the YAML) against the clean sample and
the red-team fixtures, and pins the embedded copy byte-identical to scripts/memswap_floor.py.
"""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github/workflows/memswap-floor.yml"
SRC = ROOT / "scripts/memswap_floor.py"
sys.path.insert(0, str(ROOT / "scripts"))
import memswap_floor as msf  # noqa: E402


def embedded():
    wf = yaml.load(WF.read_text(), Loader=yaml.BaseLoader)
    steps = [s for s in wf["jobs"]["memswap_floor"]["steps"] if s.get("name") == "memswap floor"]
    assert len(steps) == 1
    m = re.search(r"<<'PY'\n(.*?)\nPY\n", steps[0]["run"], re.S)
    assert m, "heredoc not found"
    return m.group(1) + "\n"


def run_embedded(path, *extra):
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(embedded())
    return subprocess.run([sys.executable, f.name, str(path), *extra], capture_output=True, text=True)


def checks(src, ext=".sh"):
    return sorted(c for _, c, _ in msf.scan_text(src, 30, ext))


class Contract(unittest.TestCase):
    def test_embedded_copy_is_the_script(self):
        self.assertEqual(embedded(), SRC.read_text())

    def test_frozen_job_name(self):
        wf = yaml.load(WF.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(list(wf["jobs"]), ["memswap_floor"])


class RedGreen(unittest.TestCase):
    def test_clean_sample_green(self):
        r = run_embedded(ROOT / "memswap-sample/good")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("0 FAIL", r.stdout)

    def test_redteam_red_every_shape(self):
        r = run_embedded(ROOT / "memswap-sample-redteam", "--github")
        self.assertEqual(r.returncode, 1, r.stdout)
        for want in ("missing.sh:2 memswap_missing", "sandbox.py:7 memswap_missing", "sandbox.py:13 memswap_missing",
                     "spawn.js:2 memswap_missing", "compose.yaml:4 memswap_missing",
                     "compose.yaml:7 memswap_unequal", "unequal.sh:3 memswap_unequal",
                     "unequal.sh:5 memswap_unequal", "unlimited swap", "allowlist_bad"):
            self.assertIn(want, r.stdout)
        self.assertIn("::error file=missing.sh,line=2", r.stdout)
        self.assertIn("set --memory-swap equal to --memory", r.stdout)  # the fix is in the message


class Shapes(unittest.TestCase):
    def test_cybergym_before_fix_is_red(self):
        # cybergym-eval f108d90 cybergym_eval/runner.py: the t_98d73625 sandbox launch
        src = ('subprocess.run([\n    "docker", "run", "-d", "--name", self.name,\n'
               '    "--network", "none", "--cpus", "4", "--memory", "16g", "--pids-limit", "2048",\n'
               '    "--security-opt", "no-new-privileges", self.image,\n], check=True)\n')
        self.assertEqual(checks(src, ".py"), ["memswap_missing"])

    def test_cybergym_after_fix_is_green(self):
        # cybergym-eval df1f17e (#5): one constant feeds both flags
        src = ('subprocess.run(["docker", "run", "-d", "--name", n,\n'
               '    "--memory", SANDBOX_MEMORY, "--memory-swap", SANDBOX_MEMORY, "--pids-limit", "2048", img])\n')
        self.assertEqual(checks(src, ".py"), [])

    def test_sizes_compare_by_value(self):
        self.assertEqual(checks("docker run -m 1g --memory-swap 1024m img\n"), [])
        self.assertEqual(checks("docker run --memory=2G --memory-swap=2g img\n"), [])

    def test_variables_compare_by_name(self):
        self.assertEqual(checks('docker run --memory "$MEM" --memory-swap "${MEM}" img\n'), [])
        self.assertEqual(checks('docker run --memory "$MEM" --memory-swap "$SWAP" img\n'), ["memswap_unequal"])

    def test_unlimited_swap_is_red(self):
        out = msf.scan_text("docker run --memory 1g --memory-swap -1 img\n", 30, ".sh")
        self.assertEqual([c for _, c, _ in out], ["memswap_unequal"])
        self.assertIn("unlimited swap", out[0][2])

    def test_continuation_lines(self):
        self.assertEqual(checks("docker run -d \\\n  --memory 4g \\\n  --memory-swap 4g \\\n  img\n"), [])
        self.assertEqual(checks("docker run -d \\\n  --memory 4g \\\n  img\n"), ["memswap_missing"])

    def test_not_a_memory_cap(self):
        for src in ("docker run img python -m http.server\n", "curl -m 8 https://x\ndocker run img\n",
                    "install -m 0750 -d /x\ndocker run img\n", "docker run --memory-reservation 1g img\n",
                    "docker update --memory 1g c\n", "mytool --memory 1g\n"):
            self.assertEqual(checks(src), [], src)

    def test_prose_is_not_code(self):
        self.assertEqual(checks("# docker run --memory 16g img\n"), [])
        self.assertEqual(checks('def f():\n    """docker run --memory 16g"""\n', ".py"), [])
        self.assertEqual(checks('mem_limit = 5\nprint(f"without mem_limit = memswap_limit")\n', ".py"), [])

    def test_neighbour_does_not_lend_its_swap(self):
        # tests/browsers_live_ac.py shape in hermes-home: the gateway has no swap cap, the browser below has one
        src = ('gw = ["docker", "run", "--memory=256m", "img"]\n' + "x = 1\n" * 5 +
               'br = ["docker", "run", "--memory=%s" % m, "--memory-swap=%s" % m, "img"]\n')
        out = msf.scan_text(src, 30, ".py")
        self.assertEqual([(ln, c) for ln, c, _ in out], [(1, "memswap_missing")])

    def test_compose(self):
        self.assertEqual(checks("services:\n  a:\n    mem_limit: 1g\n    memswap_limit: 1g\n", ".yaml"), [])
        self.assertEqual(checks("services:\n  a:\n    mem_limit: 1g\n", ".yaml"), ["memswap_missing"])
        self.assertEqual(checks("services:\n  a:\n    mem_limit: 1g\n  b:\n    mem_limit: 2g\n    memswap_limit: 2g\n",
                                ".yaml"), ["memswap_missing"])

    def test_docker_sdk_kwarg(self):
        self.assertEqual(checks('c.containers.run(img, mem_limit="4g", memswap_limit="4g")\n', ".py"), [])
        self.assertEqual(checks('c.containers.run(img, mem_limit="4g")\n', ".py"), ["memswap_missing"])

    def test_js_argv(self):
        self.assertEqual(checks('spawn("docker", ["run", "--memory", "768m", "img"]);\n', ".js"),
                         ["memswap_missing"])
        self.assertEqual(checks('spawn("docker", ["run", "-m", mem, "--memory-swap", mem, "img"]);\n', ".js"), [])


class PrismRound1(unittest.TestCase):
    """fleet-floor-workflows#50 Prism round 1 repros (each was a false GREEN)."""

    def test_defaults_and_case_are_kept(self):  # 91cf0c4b5cf1 / 63ef699f1db3
        self.assertEqual(checks('docker run --memory "${MEM:-1g}" --memory-swap "${MEM:-2g}" img\n'),
                         ["memswap_unequal"])
        self.assertEqual(checks('docker run --memory "$MEM" --memory-swap "$mem" img\n'), ["memswap_unequal"])
        self.assertEqual(checks('docker run --memory "${MEM:-1g}" --memory-swap "${MEM:-1g}" img\n'), [])

    def test_whole_values_compared(self):  # 34521e7c174f / b2028ba2a406
        self.assertEqual(checks('c.containers.run(img, mem_limit=cfg["ram"], memswap_limit=cfg["swap"])\n', ".py"),
                         ["memswap_unequal"])
        self.assertEqual(checks('subprocess.run(["docker", "run", f"--memory={n}m", f"--memory-swap={n}g", "i"])\n',
                                ".py"), ["memswap_unequal"])
        self.assertEqual(checks('subprocess.run(["docker", "run", f"--memory={n}m", f"--memory-swap={n}m", "i"])\n',
                                ".py"), [])

    def test_two_launches_on_one_line(self):  # 111f6d8842ba
        self.assertEqual(checks("docker run --memory 1g --memory-swap 1g app && "
                                "docker run --memory 2g --memory-swap 2g worker\n"), [])
        self.assertEqual(checks("docker run --memory 1g --memory-swap 1g app && docker run --memory 2g worker\n"),
                         ["memswap_missing"])

    def test_last_flag_wins(self):  # 74897aed4d73 / ba6fe95ad126
        self.assertEqual(checks("docker run --memory 1g --memory-swap 1g --memory-swap 2g app\n"),
                         ["memswap_unequal"])
        self.assertEqual(checks("docker run --memory 1g --memory-swap 1g --memory-swap=-1 alpine\n"),
                         ["memswap_unequal"])

    def test_update_does_not_lend_its_swap(self):  # 146d4358ceca
        self.assertEqual(checks("docker run --memory 1g img\ndocker update --memory-swap 1g other\n"),
                         ["memswap_missing"])

    def test_symlinked_allowlist_is_refused_unread(self):  # b9671379a5d4 / 699d34fb4a9d
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as out:
            secret = Path(out, "note")
            secret.write_text("private runner note\n")
            Path(d, msf.ALLOW_FILE).symlink_to(secret)
            r = run_embedded(d)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("is a symlink", r.stdout)
            self.assertNotIn("private runner note", r.stdout)


class PrismRound2(unittest.TestCase):
    def test_command_substitutions_compared_whole(self):  # b2028ba2a406 (round 2)
        self.assertEqual(checks("docker run --memory=$(ram_limit) --memory-swap=$(swap_limit) app\n"),
                         ["memswap_unequal"])
        self.assertEqual(checks("docker run --memory=$(ram_limit) --memory-swap=$(ram_limit) app\n"), [])

    def test_compose_pairs_within_one_service(self):  # 43fac774fb4e
        src = ('services:\n  a:\n    mem_limit: 1g\n    image: alpine\n    command: ["true"]\n    memswap_limit: 1g\n'
               '  b:\n    mem_limit: 2g\n    memswap_limit: 2g\n    image: alpine\n')
        self.assertEqual(checks(src, ".yaml"), [])
        src = 'services:\n  a:\n    mem_limit: 1g\n  b:\n    image: x\n    memswap_limit: 1g\n'
        self.assertEqual(checks(src, ".yaml"), ["memswap_missing"])


class PrismRound3(unittest.TestCase):
    def test_called_prefixed_and_formatted_values(self):  # 4ad2f48676e5
        for mem, swap in (('f"{ram}g"', 'f"{swap}g"'), ("str(ram)", "str(swap)")):
            self.assertEqual(checks('run(["docker", "run", "--memory", %s, "--memory-swap", %s, "i"])\n' % (mem, swap),
                                    ".py"), ["memswap_unequal"], mem)
            self.assertEqual(checks('run(["docker", "run", "--memory", %s, "--memory-swap", %s, "i"])\n' % (mem, mem),
                                    ".py"), [], mem)
        self.assertEqual(checks('run(["docker", "run", "--memory=%s" % ram, "--memory-swap=%s" % swap, "i"])\n', ".py"),
                         ["memswap_unequal"])
        self.assertEqual(checks('run(["docker", "run", "--memory=%s" % ram, "--memory-swap=%s" % ram, "i"])\n', ".py"), [])
        self.assertEqual(checks('run(["docker", "run", "-m", f"{mem}g", "i"])\n', ".py"), ["memswap_missing"])
        self.assertEqual(checks('c.containers.run(i, mem_limit=str(a), memswap_limit=str(b))\n', ".py"),
                         ["memswap_unequal"])


class Allowlist(unittest.TestCase):
    def test_allowlist_needs_a_reason_and_reports_stale(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.sh").write_text("docker run --memory 1g img\n")
            Path(d, msf.ALLOW_FILE).write_text("a.sh memswap_missing load-test container: swap is the subject\n"
                                               "b.sh * nothing matches this entry at all\n")
            r = run_embedded(d)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("1 allowlisted", r.stdout)
            self.assertIn("allowlist_stale", r.stdout)
            Path(d, msf.ALLOW_FILE).write_text("a.sh memswap_missing\n")
            r = run_embedded(d)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("allowlist_bad", r.stdout)


if __name__ == "__main__":
    unittest.main()
