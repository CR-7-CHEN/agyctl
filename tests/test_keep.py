"""另存：说明、汇报、审核意见和清单在 AGY_HOME/keep 留一份，工作目录被删也找得回。"""
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests import helpers

sys.path.insert(0, helpers.SCRIPTS_DIR)
import keep  # noqa: E402

KEEP_PY = os.path.join(helpers.SCRIPTS_DIR, "keep.py")


class KeepTest(unittest.TestCase):
    def setUp(self):
        self.home, self.repo = helpers.make_temp_dir("agy-keep-"), helpers.make_temp_dir("agy-keep-repo-")
        self.addCleanup(helpers.rmtree_safe, self.home)
        self.addCleanup(helpers.rmtree_safe, self.repo)
        self.state = helpers.init_repo(self.repo)
        env = mock.patch.dict(os.environ, {"AGY_HOME": self.home})
        env.start()
        self.addCleanup(env.stop)

    def _put(self, state, **files):
        for name, text in files.items():
            with open(os.path.join(state, name.replace("__", ".")), "w", encoding="utf-8") as f:
                f.write(text)

    def _kept(self, state, root):
        to = keep.dir_of(state, root)
        out = {}
        for name in os.listdir(to):
            with open(os.path.join(to, name), encoding="utf-8") as f:
                out[name] = f.read()
        return out

    def test_only_top_level_notes_and_only_newer_ones(self):
        self._put(self.state, b1__md="说明", b1__inbox__md__read="插话", b1__inbox__md__seen="更早的", b1__log="日志", b1__json="{}", b1__png="图")
        os.makedirs(os.path.join(self.state, "ask.md"))
        os.makedirs(os.path.join(self.state, "ask"))
        self._put(os.path.join(self.state, "ask"), q1__md="问题")
        keep.save(self.state, self.repo)
        want = {"b1.md": "说明", "b1.inbox.md.read": "插话", "b1.inbox.md.seen": "更早的", "from.txt": os.path.realpath(self.state) + "\n"}
        self.assertEqual(self._kept(self.state, self.repo), want)
        self.assertEqual(os.stat(keep.dir_of(self.state, self.repo)).st_mode & 0o077, 0, "只有自己能看")
        # 原件没了不跟着删；改过的盖上去；比另存的旧的不盖
        os.remove(os.path.join(self.state, "b1.inbox.md.read"))
        at = os.stat(os.path.join(self.state, "b1.md")).st_mtime
        self._put(self.state, b1__md="改过的说明", b1__inbox__md__seen="旧的")
        os.utime(os.path.join(self.state, "b1.md"), (at + 5, at + 5))
        os.utime(os.path.join(self.state, "b1.inbox.md.seen"), (at - 50, at - 50))
        keep.save(self.state, self.repo)
        self.assertEqual(self._kept(self.state, self.repo), {**want, "b1.md": "改过的说明"})

    def test_same_batch_name_in_two_work_dirs(self):
        other = os.path.join(helpers.make_temp_dir("agy-keep-wt-"), "wt")
        self.addCleanup(helpers.rmtree_safe, os.path.dirname(other))
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", other], check=True, capture_output=True)
        state2 = os.path.join(other, ".agy")
        os.makedirs(state2)
        self._put(self.state, b1__md="甲")
        self._put(state2, b1__md="乙")
        keep.save(self.state, self.repo)
        keep.save(state2, other)
        self.assertEqual((self._kept(self.state, self.repo)["b1.md"], self._kept(state2, other)["b1.md"]), ("甲", "乙"))
        names = [os.path.basename(keep.dir_of(*x)).rsplit("-", 1) for x in ((self.state, self.repo), (state2, other))]
        self.assertEqual(names[0][0], names[1][0], "同一个项目的，名字开头一样")
        self.assertEqual(names[0][0], os.path.basename(self.repo))

    def test_one_bad_file_does_not_stop_the_rest(self):
        self._put(self.state, a__md="甲", b__md="乙", c__md="丙")
        os.chmod(os.path.join(self.state, "b.md"), 0)
        r = subprocess.run([sys.executable, "-I", KEEP_PY, self.state, self.repo], capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, r.stderr, len(r.stdout.splitlines())), (0, "", 1), r.stdout)
        self.assertIn("没能另存", r.stdout)
        self.assertEqual(sorted(self._kept(self.state, self.repo)), ["a.md", "c.md", "from.txt"])
        r = subprocess.run([sys.executable, "-I", KEEP_PY, self.state + "-没了", self.repo], capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), "目录已经没了，没有可存的")


if __name__ == "__main__":
    unittest.main()
