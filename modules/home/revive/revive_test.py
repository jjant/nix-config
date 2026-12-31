"""End-to-end test: a real tmux server, killed and revived, and a fake claude.

Usage: revive_test.py PATH_TO_REVIVE
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REVIVE = os.path.abspath(sys.argv.pop())

# Registers itself like Claude Code does, logs its arguments and waits.
FAKE_CLAUDE = """#!{python}
import json, os, sys, time
from pathlib import Path
home = Path.home()
args = sys.argv[1:]
sid = args[args.index("--resume") + 1]
with open(home / "log", "a") as log:
    log.write(json.dumps([os.getcwd(), args]) + "\\n")
start = Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19]
now = time.time() * 1000
status = "busy" if sid.startswith("busy") else "idle"
entry = dict(pid=os.getpid(), sessionId=sid, cwd=os.getcwd(), procStart=start,
             tmux="x:@0." + os.environ["TMUX_PANE"], name="name of " + sid,
             status=status, statusUpdatedAt=now - 3600_000)
(home / ".claude/sessions" / f"{{os.getpid()}}.json").write_text(
    json.dumps(entry))
time.sleep(120)
"""


class ReviveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        for name in (".claude/sessions", ".claude/projects/p", "bin", "work"):
            (self.home / name).mkdir(parents=True)
        self.claude = self.home / "bin/claude"
        self.claude.write_text(FAKE_CLAUDE.format(python=sys.executable))
        os.symlink(REVIVE, self.home / "bin/revive")
        self.claude.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "TMUX_TMPDIR": str(self.home),
            "PATH": f"{self.home}/bin:{os.environ['PATH']}",
            "SHELL": "/bin/sh",
            "TERM": "screen",
            "LANG": "C.UTF-8",
        }

    def tearDown(self):
        subprocess.run(
            ["tmux", "kill-server"],
            env=self.env,
            capture_output=True,
            check=False,
        )
        self.tmp.cleanup()

    def run_ok(self, *args):
        done = subprocess.run(
            args,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def wait(self, count):
        """Wait for `count` fake claudes in total to have started."""
        registry = self.home / ".claude/sessions"
        for _ in range(150):
            if len(list(registry.glob("*.json"))) >= count:
                time.sleep(0.2)
                return
            time.sleep(0.1)
        self.fail(f"never saw {count} sessions")

    def start(self, session, window, sid, *extra):
        (self.home / f".claude/projects/p/{sid}.jsonl").touch()
        command = [str(self.claude), "--resume", sid, *extra]
        where = ["-d", "-c", str(self.home / "work"), "-n", window]
        self.run_ok("tmux", "new-session", *where, "-s", session, *command)

    def windows(self):
        form = "#{session_name}:#{window_name}"
        return sorted(
            self.run_ok("tmux", "list-windows", "-a", "-F", form).split()
        )

    def log(self):
        lines = (self.home / "log").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def crash(self):
        self.run_ok("tmux", "kill-server")
        time.sleep(1.1)  # a new server must not share the start time

    def test_round_trip(self):
        skip = "--dangerously-skip-permissions"
        self.start("app", "lead", "busy-1", "--model", "m[1m]", skip, "old")
        self.start("site", "page", "idle-1")
        self.wait(2)
        self.run_ok("revive", "save")
        self.crash()

        # No tmux: saving must not overwrite what we want back.
        self.run_ok("revive", "save")
        self.assertIn("app:lead", self.run_ok("revive", "--dry-run"))

        self.run_ok("revive")
        self.wait(4)
        self.assertEqual(self.windows(), ["app:lead", "site:page"])

        runs = {args[args.index("--resume") + 1]: (cwd, args)
                for cwd, args in self.log()[2:]}
        cwd, args = runs["busy-1"]
        self.assertEqual(os.path.realpath(cwd),
                         os.path.realpath(self.home / "work"))
        self.assertEqual(args[:5],
                         ["--model", "m[1m]", skip, "--resume", "busy-1"])
        self.assertEqual(len(args), 6)
        self.assertIn("revive", args[5])
        self.assertNotIn("old", args)
        # An idle session comes back without being prompted, and nobody
        # gains permissions it didn't have.
        self.assertEqual(runs["idle-1"][1], ["--resume", "idle-1"])

        # Running it again opens nothing twice.
        self.assertEqual(self.run_ok("revive").count("already open"), 2)
        self.assertEqual(self.windows(), ["app:lead", "site:page"])

    def test_closed_session_stays_closed(self):
        self.start("app", "one", "idle-1")
        self.start("site", "two", "idle-2")
        self.wait(2)
        self.run_ok("revive", "save")
        self.run_ok("tmux", "kill-session", "-t", "site")
        time.sleep(0.3)
        self.run_ok("revive", "save")
        self.crash()
        plan = self.run_ok("revive", "--dry-run")
        self.assertIn("app:one", plan)
        self.assertNotIn("site:two", plan)

    def test_truncated_snapshot_falls_back(self):
        self.start("app", "one", "idle-1")
        self.wait(1)
        self.run_ok("revive", "save")
        self.run_ok("revive", "save")
        self.crash()
        state = self.home / ".local/state/revive"
        (path,) = state.glob("*.json")
        path.write_text("")
        self.assertIn("app:one", self.run_ok("revive", "--dry-run"))
        self.assertEqual(path.with_suffix(".prev").stat().st_mode & 0o77, 0)


if __name__ == "__main__":
    unittest.main()
