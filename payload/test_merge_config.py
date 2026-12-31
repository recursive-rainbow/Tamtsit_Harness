"""Tests of merge_config.py in a temporary home. Run: python3 payload/test_merge_config.py"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("merge_config.py")
RULE = "mcp__tamtsit__*"


class Permission(unittest.TestCase):
    def merge(self, *options, answers="", settings=None):
        home = Path(tempfile.mkdtemp(prefix="merge-test-"))
        path = home / ".claude/settings.json"
        path.parent.mkdir()
        if settings is not None:
            path.write_text(json.dumps(settings))
        r = subprocess.run([sys.executable, str(SCRIPT), str(home), *options], input=answers, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        if settings is not None:  # whatever the number of writes, the backup is the user's own file
            self.assertEqual([json.loads(b.read_text()) for b in path.parent.glob("settings.json.bak-*")], [settings])
        return json.loads(path.read_text()) if path.exists() else {}, r.stdout

    def check(self, st, hook_and_budget, permission):
        self.assertEqual("prefer_py_run.py" in json.dumps(st.get("hooks", {})), hook_and_budget)
        self.assertEqual(st.get("env", {}).get("CTX_REPLACE_TRIGGER_BYTES") == "12000", hook_and_budget)
        self.assertEqual(RULE in st.get("permissions", {}).get("allow", []), permission)

    # questions: MCP server, hook and budget, permission, CLAUDE.md, Desktop
    def test_each_can_be_refused_alone(self):
        self.check(self.merge(answers="o\no\nn\no\no\n")[0], True, False)
        self.check(self.merge(answers="o\nn\no\no\no\n")[0], False, True)
        self.check(self.merge(answers="o\no\n\no\no\n")[0], True, False)  # Enter: no

    def test_yes_alone_does_not_give_the_permission(self):
        st, out = self.merge("--yes")
        self.check(st, True, False)
        self.assertIn("--allow-py-run", out)
        self.check(self.merge("--yes", "--allow-py-run")[0], True, True)

    def test_what_exists_is_kept(self):
        st, _ = self.merge("--yes", settings={"permissions": {"allow": [RULE, "Read"]}, "model": "opus"})
        self.check(st, True, True)
        self.assertEqual((st["model"], st["permissions"]["allow"]), ("opus", [RULE, "Read"]))
        self.check(self.merge("--yes", "--allow-py-run", settings={"model": "opus"})[0], True, True)


class Writing(unittest.TestCase):
    def test_a_failed_write_leaves_the_file_whole_and_links_and_modes_stay(self):
        home = Path(tempfile.mkdtemp(prefix="merge-test-"))
        (home / "dots").mkdir()
        (home / ".claude").mkdir()
        real = home / "dots/claude.json"
        real.write_text('{"numStartups": 7}')
        real.chmod(0o600)
        (home / ".claude.json").symlink_to(real)
        (home / "dots/claude.json.part").mkdir()  # the write cannot even start
        r = subprocess.run([sys.executable, str(SCRIPT), str(home), "--yes"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(real.read_text(), '{"numStartups": 7}')
        (home / "dots/claude.json.part").rmdir()
        r = subprocess.run([sys.executable, str(SCRIPT), str(home), "--yes"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tamtsit", json.loads(real.read_text())["mcpServers"])
        self.assertTrue((home / ".claude.json").is_symlink())
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in home.rglob("*.part")], [])


if __name__ == "__main__":
    unittest.main()
