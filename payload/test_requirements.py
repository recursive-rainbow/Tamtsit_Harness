"""Tests of the install profiles, without installing anything. Run: python3 payload/test_requirements.py"""
import re
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).parent
PROFILES = ("core", "documents", "data")


def pins(path):
    return dict(re.findall(r"^([\w.-]+)==([\w.]+)", path.read_text(), re.M))


class Profiles(unittest.TestCase):
    def test_each_lock_has_what_its_profile_asks_for(self):
        for p in PROFILES:
            asked, locked = pins(HERE / f"requirements-{p}.in"), pins(HERE / f"requirements-{p}.txt")
            self.assertTrue(asked)
            self.assertEqual(asked, {n: locked.get(n) for n in asked})

    def test_the_profiles_agree_on_shared_packages(self):  # else the last one installed would change the others
        seen = {}
        for p in PROFILES:
            for name, version in pins(HERE / f"requirements-{p}.txt").items():
                self.assertEqual(seen.setdefault(name, version), version, name)

    def test_unknown_profile_is_refused_before_any_change(self):
        for options in (["--with", "documents,oops"], ["--with"], ["--with="]):
            r = subprocess.run(["bash", str(HERE.parent / "install.sh"), *options], capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertNotIn("Prérequis", r.stdout)


if __name__ == "__main__":
    unittest.main()
