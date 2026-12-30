"""Windows 平台层：命令入口、外部命令、进程组、脱离运行、文件，以及 PowerShell 命令和项目设置的读法。"""
import json
import os
import subprocess
import sys
import time
import unittest

from tests import helpers

sys.path.insert(0, helpers.SCRIPTS_DIR)
import cmdparse  # noqa: E402
import plat  # noqa: E402
import settings  # noqa: E402

SLEEP = "import time; time.sleep(900)"


class PlatTest(unittest.TestCase):
    def setUp(self):
        self.dir = helpers.make_temp_dir("agy-plat-")
        self.addCleanup(helpers.rmtree_safe, self.dir)

    def _put(self, name, text):
        path = os.path.join(self.dir, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def _pids(self, name, n):
        """等子进程把自己的进程号写进文件。"""
        path, end = os.path.join(self.dir, name), time.time() + 60
        while time.time() < end:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    got = f.read().split()
                if len(got) >= n:
                    return [int(x) for x in got]
            time.sleep(0.05)
        self.fail("子进程没起来")

    def test_launcher_passes_every_argument_unchanged(self):
        """问题、命令里什么字符都可能有：经过 .exe 一个都不能变，退出码也要带出来。"""
        self._put("echo.py", "import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(5)\n")
        exe = os.path.join(self.dir, "带空格 的目录", "echo.exe")
        self.assertTrue(plat.write_launcher(exe, "echo.py", ["--again"], scripts=self.dir))
        self.assertFalse(plat.write_launcher(exe, "echo.py", ["--again"], scripts=self.dir), "没变就不重写")
        self.assertTrue(plat.is_launcher(exe))
        args = ['"引号"', "%PATH%", "a|b & c > d ^ e", "两行\n第二行", "", "反斜杠\\", 'x\\"y', "$HOME `whoami` $(ls)", "!bang!", "表情😀"]
        r = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual((r.returncode, json.loads(r.stdout), r.stderr), (5, ["--again", *args], ""))

    def test_tools_installed_by_npm_are_started_without_cmd(self):
        js, exe = self._put("node_modules/x/cli.js", ""), self._put("node_modules/y/bin/y.exe", "")
        node = self._put("bin/node.exe", "")
        self._put("x.cmd", '@ECHO off\nIF EXIST "%dp0%\\node.exe" (\n  SET "_prog=%dp0%\\node.exe"\n)\n"%_prog%"  "%dp0%\\node_modules\\x\\cli.js" %*\n')
        self._put("y.cmd", '@ECHO off\n"%dp0%\\node_modules\\y\\bin\\y.exe"   %*\n')
        odd = self._put("z.cmd", "@echo hi\n")
        path = os.pathsep.join([self.dir, os.path.dirname(node)])
        same = lambda got, want: self.assertEqual([os.path.normcase(x) for x in got], [os.path.normcase(x) for x in want])
        same(plat.tool("x", path=path), [node, js])
        same(plat.tool("y", path=path), [exe])
        same(plat.tool("z", path=path), [odd])
        self.assertIsNone(plat.tool("没有这个命令", path=path))

    def test_killing_a_group_takes_orphans_but_not_detached_runs(self):
        """agy 放到后台的服务，父进程早退了也要一起停；明确脱离出去的分身不能跟着停。"""
        log = os.path.join(self.dir, "pids")
        mark = f"import os; open({log!r}, 'a').write(str(os.getpid()) + ' '); "
        code = (f"import subprocess, sys, time; sys.path.insert(0, {helpers.SCRIPTS_DIR!r}); import plat\n"
                f"subprocess.run([sys.executable, '-c', 'import subprocess, sys; subprocess.Popen([sys.executable, \"-c\", sys.argv[1]])', {mark + SLEEP!r}])\n"
                f"plat.spawn_detached([sys.executable, '-c', {mark.replace('pids', 'free') + SLEEP!r}])\n" + SLEEP)
        p = plat.spawn_group([sys.executable, "-c", code])
        self.addCleanup(helpers.kill_proc, p)
        orphan, free = self._pids("pids", 1)[0], self._pids("free", 1)[0]
        self.addCleanup(helpers.kill_pid, free)
        self.assertIn(orphan, plat.tree(p.pid))
        self.assertNotIn(free, plat.tree(p.pid))
        self.assertGreater(plat.group_usage(p)["mem"], 1 << 20)
        plat.kill_group(p.pid)
        p.wait(timeout=30)
        time.sleep(0.3)
        self.assertEqual((plat.alive(orphan), plat.alive(free)), (False, True))

    def test_host_that_kills_the_whole_tree_does_not_reach_detached_runs(self):
        mark = f"import os; open({os.path.join(self.dir, 'free')!r}, 'a').write(str(os.getpid())); "
        code = f"import sys, time; sys.path.insert(0, {helpers.SCRIPTS_DIR!r}); import plat; plat.spawn_detached([sys.executable, '-c', {mark + SLEEP!r}]); " + SLEEP
        p = subprocess.Popen([sys.executable, "-c", code])
        free = self._pids("free", 1)[0]
        self.addCleanup(helpers.kill_pid, free)
        time.sleep(0.5)
        helpers.kill_tree_like_host(p)
        time.sleep(0.3)
        self.assertTrue(plat.alive(free))

    def test_writers_do_not_overwrite_each_other_and_replace_waits_for_readers(self):
        path = os.path.join(self.dir, "a.rec")
        code = f"import sys; sys.path.insert(0, {helpers.SCRIPTS_DIR!r}); import plat\nfor i in range(300): plat.append({path!r}, f'{{sys.argv[1]}}-{{i}}=值\\n')"
        ps = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", code, str(k)]) for k in range(5)]
        self.assertEqual([p.wait(60) for p in ps], [0] * 5)
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual((len(lines), len(set(lines))), (1500, 1500))
        reader = subprocess.Popen([sys.executable, "-c", f"import time; f = open({path!r}); print('open', flush=True); time.sleep(0.6)"], stdout=subprocess.PIPE)
        self.addCleanup(reader.stdout.close)
        reader.stdout.readline()
        plat.write_text(path, "新\n")  # 别人正开着：等它读完，不报错
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "新\n")
        reader.wait(30)


class PowerShellTest(unittest.TestCase):
    def test_commands_are_read_like_their_unix_twins(self):
        for cmd, want, reads in (
            ("cd D:\\x; agy-heavy python -m unittest tests.test_a", "python -m unittest tests.test_a", False),
            ("$env:TOKEN = \"abc123\"; npm.cmd test", "npm test", False),
            ("Get-Content -LiteralPath \"C:\\a b\\foo.md\" -Encoding UTF8", "cat foo.md", True),
            (".\\node_modules\\.bin\\vitest run src\\a.test.ts", "vitest a.test.ts", False),
            ("powershell -NoProfile -Command \"npm test; git status\"", "npm test (+1)", False),
            ("& \"C:\\Program Files\\Git\\bin\\git.exe\" status", "git status", True),
            ("git diff HEAD~1 | Select-Object -First 20", "git diff", True),
            ("Remove-Item -Recurse -Force dist", "rm dist", False),
            ("rg \"foo\\.bar\" src 2>$null", None, True),
            ("Set-Content a.txt \"x\"", None, False),
        ):
            with self.subTest(cmd):
                if want:
                    self.assertEqual(cmdparse.clean_command(cmd), want)
                self.assertEqual(cmdparse.reads_only(cmd), reads)
        self.assertEqual(cmdparse.plain("rg \"foo\\.bar\\d\" 'src\\lib'"), "rg \"foo\\.bar\\d\" 'src/lib'", "正则不动，路径才换")

    def test_the_way_the_rules_tell_the_worker_to_read_notes(self):
        with open(os.path.join(helpers.REPO_ROOT, "references", "agy-rules.md"), encoding="utf-8") as f:
            line = next(x for x in f if "@INBOX_FILE@.read" in x)
        cmd = line.split("照做：`", 1)[1].split("`", 1)[0]
        self.assertEqual(cmdparse.clean_command(cmd.replace("@INBOX_FILE@", "D:/x y/.agy/b-1.inbox.md")), "read-inbox")
        d = helpers.make_temp_dir("agy-inbox-")
        self.addCleanup(helpers.rmtree_safe, d)
        box = plat.join(d, "b 1.inbox.md")
        with open(box, "w", encoding="utf-8") as f:
            f.write("先提交，再停\n")
        shell = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + cmd.replace("@INBOX_FILE@", box)
        r = subprocess.run(["powershell", "-NoProfile", "-Command", shell], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual((r.stdout.strip(), r.stderr), ("先提交，再停", ""), "照规则里写的真跑一遍")
        self.assertEqual(os.listdir(d), ["b 1.inbox.md.read"])


class ProjectConfigTest(unittest.TestCase):
    def _read(self, text):
        d = helpers.make_temp_dir("agy-config-")
        self.addCleanup(helpers.rmtree_safe, d)
        with open(os.path.join(d, "config.zsh"), "w", encoding="utf-8") as f:
            f.write(text)
        return settings.read_config(d, "D:/repo")

    def test_assignments_and_lists(self):
        vals, err = self._read("# 说明\n\nexport AGY_REVIEWER=codex  # 审核\nAGY_TIMEOUT='30m'\nAGY_ADD_DIRS=(\"D:\\a b\" $ROOT/docs\n  D:\\c)\nAGY_LANG=\n")
        self.assertEqual(err, "")
        self.assertEqual(vals, {"AGY_REVIEWER": "codex", "AGY_TIMEOUT": "30m", "AGY_ADD_DIRS": ["D:\\a b", "D:/repo/docs", "D:\\c"], "AGY_LANG": ""})

    def test_anything_else_is_reported_not_skipped(self):
        for text in ("if true; then AGY_MODE=x; fi\n", "AGY_ADD_DIRS=(a b\n", "AGY_X='没关上\n"):
            with self.subTest(text):
                self.assertTrue(self._read(text)[1])


if __name__ == "__main__":
    unittest.main()
