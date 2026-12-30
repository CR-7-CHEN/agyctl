"""脱离运行和锁：说明原样交给后一半；进程号被别的程序用上的不当成还在跑。"""
import json
import os
import subprocess
import sys
import unittest

from tests import helpers

sys.path.insert(0, helpers.SCRIPTS_DIR)
import gate  # noqa: E402
import lib  # noqa: E402
import plat  # noqa: E402
import session  # noqa: E402

DRIVER = """import json, os, sys
sys.path.insert(0, {scripts!r})
import lib, plat
if __name__ == "__main__":
    plat.setup()
    d = lib.adopted()
    if d is None:
        with open({src!r}, encoding="utf-8") as f:
            lib.hand_off(os.path.abspath(sys.argv[0]), lib.new_code("a"), json.load(f))
    lib.rec_me("a1")
    print("后一半在跑")
    with open({dst!r}, "w", encoding="utf-8") as f:
        json.dump(d, f)
    lib.rec("a1", end=1, rc=7)
"""


class HandoffTest(unittest.TestCase):
    def test_long_text_and_exit_code_come_through(self):
        home, work = helpers.make_temp_dir("agy-handoff-home-"), helpers.make_temp_dir("agy-handoff-中文 目录-")
        self.addCleanup(helpers.rmtree_safe, home)
        self.addCleanup(helpers.rmtree_safe, work)
        data = {
            "prompt": "\n".join(["长说明：'单引号'、\"双引号\"、`反引号`、反斜杠 \\\\ 和换行。", "字面量：$HOME、%PATH%、${FOO:-bar}、^&|<>。"] * 2000) + "\n结尾：一字不差。\n",
            "list": ["--add-dir", "D:/中文 目录", "带'单引号'和\"双引号\"", "换\n行", "表情😀"],
        }
        src, dst, driver = (os.path.join(work, n) for n in ("in.json", "out.json", "driver.py"))
        with open(src, "w", encoding="utf-8") as f:
            json.dump(data, f)
        with open(driver, "w", encoding="utf-8") as f:
            f.write(DRIVER.format(scripts=helpers.SCRIPTS_DIR, src=src, dst=dst))
        r = subprocess.run(plat.py(driver), cwd=work, env=helpers.clean_env(home, extra={"AGY_POLL": "0.1"}), capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (7, "后一半在跑\n", ""))
        with open(dst, encoding="utf-8") as f:
            self.assertEqual(json.load(f), data)
        self.assertEqual(sorted(os.listdir(os.path.join(home, "runs"))), ["a1.out", "a1.rec"], "中转文件用完就删")


class SameProcessTest(unittest.TestCase):
    def setUp(self):
        self.home = helpers.make_temp_dir("agy-lock-home-")
        self.addCleanup(helpers.rmtree_safe, self.home)
        self.other = helpers.spawn_sleeper()
        self.addCleanup(helpers.kill_proc, self.other)

    def test_lock_whose_pid_now_belongs_to_another_program_is_taken_over(self):
        lock = os.path.join(self.home, "locks", "root-x")
        os.makedirs(lock)

        def write(name, text):
            with open(os.path.join(lock, name), "w", encoding="utf-8") as f:
                f.write(text)

        write("pid", f"{self.other.pid}\n")
        # 主人还在：没记启动时间的旧锁、启动时间对得上的，都不能抢
        self.assertFalse(lib.try_lock(lock, "me"))
        write("born", plat.born(self.other.pid))
        self.assertFalse(lib.try_lock(lock, "me"))
        # 启动时间对不上：进程号被别的程序占了，直接接手，不等
        write("born", "1767225600.000\n")
        self.assertTrue(lib.try_lock(lock, "me"))
        self.assertEqual((lib.read(lock + "/who"), lib.read(lock + "/pid")), ("me\n", f"{os.getpid()}\n"))
        lib.drop_lock(lock)
        self.assertFalse(os.path.exists(lock))

    def test_run_that_died_is_not_mistaken_for_the_program_that_got_its_pid(self):
        """没收尾就没了的任务，进程号给了别的程序：不显示成在跑，停它也不会停到别人。"""
        import stop
        rec = {"kind": "agy", "batch": "b", "pid": self.other.pid, "agy_pid": self.other.pid, "start": 1}
        path = helpers.write_rec(self.home, "a1", {**rec, "born": plat.born(self.other.pid)})
        self.assertEqual(session.load(path)["pid"], str(self.other.pid), "就是当初那个，照常")
        path = helpers.write_rec(self.home, "a1", {**rec, "born": "1767225600.000", "agy_born": "1767225600.000"})
        self.assertEqual((session.load(path)["pid"], session.load(path)["agy_pid"]), ("0", "0"))
        self.assertTrue(stop.stop_run("a1", home=self.home, timeout=0.1)["already_stopped"])
        self.assertIsNone(self.other.poll())
        # 重活队列里留下的票也一样，不能一直占着名额
        folder = gate.heavy_dir(self.home)
        os.makedirs(folder)
        ticket = os.path.join(folder, f"r.00000000000000000001.{self.other.pid}")
        for birth, want in ((plat.born(self.other.pid), 1), ("1767225600.000", 0)):
            with open(ticket, "w", encoding="utf-8") as f:
                json.dump({"born": birth}, f)
            self.assertEqual(len(gate._scan_tickets(folder, cleanup=True)[1]), want)
        self.assertFalse(os.path.exists(ticket))


if __name__ == "__main__":
    unittest.main()
