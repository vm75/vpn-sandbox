import importlib
import os
import unittest
from unittest.mock import patch

import core


class TestVersion(unittest.TestCase):
    def tearDown(self):
        importlib.reload(core)

    def test_defaults_to_dev_when_unset(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VERSION", None)
            importlib.reload(core)
            self.assertEqual(core.Version, "dev")

    def test_defaults_to_dev_when_empty(self):
        with patch.dict(os.environ, {"VERSION": ""}):
            importlib.reload(core)
            self.assertEqual(core.Version, "dev")

    def test_reads_version_from_env(self):
        with patch.dict(os.environ, {"VERSION": "0.6.2"}):
            importlib.reload(core)
            self.assertEqual(core.Version, "0.6.2")


if __name__ == "__main__":
    unittest.main()
