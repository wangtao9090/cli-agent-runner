"""cli_env 的测试：补全 PATH、查找命令。"""
import os
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  （副作用：把仓库根目录加进 sys.path）
import cli_env


class NormalizedPathTests(unittest.TestCase):
    def test_normalized_path_appends_missing_dirs_once(self):
        parts = cli_env.normalized_path("/usr/bin").split(os.pathsep)
        self.assertEqual(parts[0], "/usr/bin")
        self.assertIn(str(Path.home() / ".local/bin"), parts)
        self.assertIn("/opt/homebrew/bin", parts)
        self.assertEqual(len(parts), len(set(parts)))
        self.assertNotIn("", cli_env.normalized_path("").split(os.pathsep))


class FindBinTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("X_BIN")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("X_BIN", None)
        else:
            os.environ["X_BIN"] = self._old

    def test_find_bin_env_override_wins(self):
        fake = helpers.make_fake_cli(self.tmp, "fake")
        os.environ["X_BIN"] = str(fake)
        self.assertEqual(cli_env.find_bin("definitely-not-there", "X_BIN"), str(fake))

    def test_find_bin_env_override_missing_file_returns_none(self):
        os.environ["X_BIN"] = str(self.tmp / "nope")
        self.assertIsNone(cli_env.find_bin("sh", "X_BIN"))

    def test_find_bin_missing_returns_none(self):
        self.assertIsNone(cli_env.find_bin("definitely-not-a-command-xyz"))

    def test_find_bin_finds_sh(self):
        found = cli_env.find_bin("sh")
        self.assertIsNotNone(found)
        self.assertTrue(found.endswith("/sh"))


if __name__ == "__main__":
    unittest.main()
