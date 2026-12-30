"""派活自动防睡眠：跑着的时候让系统别因闲置而睡，结束自动恢复。"""
import os
import sys
import unittest
from unittest import mock

from tests import helpers

sys.path.insert(0, helpers.SCRIPTS_DIR)
import agy_run  # noqa: E402
import ask  # noqa: E402
import plan  # noqa: E402
import plat  # noqa: E402
import review  # noqa: E402


class Asked(Exception):
    pass


class KeepAwakeTest(unittest.TestCase):
    def test_tells_the_system_and_lets_go_when_the_thread_ends(self):
        with mock.patch.object(plat, "_k32") as k32:
            plat.keep_awake()
        k32.SetThreadExecutionState.assert_called_once_with(0x80000001)

    def test_every_runner_asks_before_it_starts(self):
        """派活、独立审核、出方案、提问开跑前都会防睡眠；跟着派活跑的审核和方案由外层统一管。"""
        self.addCleanup(os.chdir, os.getcwd())
        home = helpers.make_temp_dir("agy-awake-")
        self.addCleanup(helpers.rmtree_safe, home)
        base = {"root": home, "state": home, "code": "a1", "inline": False}
        run = agy_run.Run({**base, "batches": ["b"], "rules": "", "resume": "", "saved": ""})
        for job in (run, review.Review({**base, "batch": "b"}), plan.Plan({**base, "log": home + "/x.log"}), ask.Ask(base)):
            with self.subTest(type(job).__name__), mock.patch.object(plat, "keep_awake", side_effect=Asked), self.assertRaises(Asked):
                job.work()
        os.chdir(helpers.REPO_ROOT)
        for job in (review.Review({**base, "batch": "b", "inline": True}), plan.Plan({**base, "inline": True, "log": home + "/x.log"})):
            with self.subTest("inline " + type(job).__name__), mock.patch.object(plat, "keep_awake") as told, \
                 mock.patch.object(os, "chdir", side_effect=Asked), self.assertRaises(Asked):
                job.work()
            told.assert_not_called()


if __name__ == "__main__":
    unittest.main()
