"""install.cmd 与 scripts/install.py 全路径测试（隔离家目录与 AGY_HOME）。"""
import _winapi
import os
import subprocess
import sys
import time
import unittest

from tests import helpers
from tests.conpty import Pty

REPO_DIR = os.path.dirname(helpers.SCRIPTS_DIR)
INSTALL = [sys.executable, "-X", "utf8", os.path.join(helpers.SCRIPTS_DIR, "install.py")]
sys.path.insert(0, helpers.SCRIPTS_DIR)
import install  # noqa: E402
import i18n  # noqa: E402
import settings  # noqa: E402


def _make_stub_cmd(bin_dir, name):
    path = os.path.join(bin_dir, name + ".cmd")
    with open(path, "w", encoding="utf-8") as f:
        f.write("@exit 0\n")
    return path


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.user_home = helpers.make_temp_dir("agy-inst-user-")
        self.agy_home = helpers.make_temp_dir("agy-inst-state-")
        self.fake_bin = helpers.make_temp_dir("agy-inst-bin-")
        self.py_bin = helpers.make_temp_dir("agy-inst-pybin-")

    def tearDown(self):
        helpers.rmtree_safe(self.user_home)
        helpers.rmtree_safe(self.agy_home)
        helpers.rmtree_safe(self.fake_bin)
        helpers.rmtree_safe(self.py_bin)

    def _env(self, path=None, extra=None):
        env = {
            "SYSTEMROOT": os.environ["SYSTEMROOT"],
            "USERPROFILE": self.user_home,
            "AGY_HOME": self.agy_home,
            "PATH": path if path is not None else self.py_bin,
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
        }
        if extra:
            env.update(extra)
        return env

    def _mk_hosts(self, names=(".claude", ".codex", ".gemini")):
        for h in names:
            os.makedirs(os.path.join(self.user_home, h), exist_ok=True)

    def _run_install(self, args=(), env=None, input_text=""):
        return subprocess.run(
            [*INSTALL, *args],
            cwd=self.user_home,
            env=env or self._env(),
            input=input_text,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_fresh_and_repeat_install_zh_and_en(self):
        self._mk_hosts()
        for cmd in ("agy", "codex", "claude"):
            _make_stub_cmd(self.fake_bin, cmd)
        local_bin = os.path.join(self.user_home, ".local", "bin")
        full_path = os.pathsep.join([local_bin, self.fake_bin, self.py_bin])

        # 全新安装（中文）
        r = self._run_install(["--lang", "zh"], env=self._env(path=full_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "zh")
        exe = os.path.join(local_bin, "agyctl.exe")
        v = subprocess.run([exe, "help"], env=self._env(path=full_path), capture_output=True, text=True, timeout=120)
        self.assertEqual((v.returncode, "agyctl —" in v.stdout), (0, True), v.stdout + v.stderr)
        for h in (".claude", ".codex", ".gemini"):
            link = os.path.join(self.user_home, h, "skills", "agy")
            self.assertTrue(os.path.isfile(os.path.join(link, "scripts", "agy-run.exe")))
            self.assertEqual(os.path.realpath(link), os.path.realpath(REPO_DIR))
        self.assertNotIn(helpers.plat.slash(self.user_home), helpers.plat.slash(r.stdout))
        self.assertIn("~/.local/bin/agyctl.exe", r.stdout)
        self.assertIn("✓ 已找到 agy", r.stdout)
        self.assertIn("✓ 已找到 codex", r.stdout)
        self.assertIn("✓ 已找到 claude", r.stdout)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[-2], i18n.t("inst.done_open", "zh"))
        self.assertEqual(lines[-1], i18n.t("inst.done_start", "zh"))
        for ln in lines[:-3]:
            self.assertTrue(ln.startswith(("✓ ", "– ")), f"bad prefix: {ln!r}")

        # 重复安装（幂等）
        r2 = self._run_install(["--lang=zh"], env=self._env(path=full_path))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("已就位", r2.stdout)

        # 切英文重跑（幂等）
        r3 = self._run_install(["--lang", "en"], env=self._env(path=full_path))
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "en")
        self.assertIn("already ready", r3.stdout)
        self.assertEqual(r3.stdout.splitlines()[-2], i18n.t("inst.done_open", "en"))
        self.assertEqual(r3.stdout.splitlines()[-1], i18n.t("inst.done_start", "en"))

    def test_existing_files_not_overwritten(self):
        self._mk_hosts()
        local_bin = os.path.join(self.user_home, ".local", "bin")
        os.makedirs(local_bin, exist_ok=True)
        existing_bin = os.path.join(local_bin, "agyctl.exe")
        with open(existing_bin, "w", encoding="utf-8") as f:
            f.write("keep-me")

        # .claude 是普通目录
        claude_skill = os.path.join(self.user_home, ".claude", "skills", "agy")
        os.makedirs(claude_skill, exist_ok=True)
        marker = os.path.join(claude_skill, "marker.txt")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("dir-marker")

        # .codex 联接到别处
        other_dir = helpers.make_temp_dir("agy-inst-other-")
        self.addCleanup(helpers.rmtree_safe, other_dir)
        codex_skills = os.path.join(self.user_home, ".codex", "skills")
        os.makedirs(codex_skills, exist_ok=True)
        codex_skill = os.path.join(codex_skills, "agy")
        _winapi.CreateJunction(other_dir, codex_skill)

        # .gemini 联接的目标已经没了
        gemini_skills = os.path.join(self.user_home, ".gemini", "skills")
        os.makedirs(gemini_skills, exist_ok=True)
        gemini_skill = os.path.join(gemini_skills, "agy")
        gone = helpers.make_temp_dir("agy-inst-gone-")
        _winapi.CreateJunction(gone, gemini_skill)
        os.rmdir(gone)

        r = self._run_install(["--lang", "zh"])
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(existing_bin, encoding="utf-8") as f:
            self.assertEqual(f.read(), "keep-me")
        self.assertTrue(os.path.isfile(marker))
        self.assertEqual(os.path.realpath(codex_skill), os.path.realpath(other_dir))
        self.assertTrue(os.path.lexists(gemini_skill))
        self.assertFalse(os.path.exists(gemini_skill))
        self.assertEqual(r.stdout.count("已有别的文件，未覆盖"), 4, r.stdout)

    def test_source_dir_inside_host_counts_as_ready(self):
        self._mk_hosts()
        repo = os.path.join(self.user_home, ".claude", "skills", "agy")
        os.makedirs(repo)
        lines = []
        install._link_skills(repo, self.user_home, "zh", lines)
        self.assertEqual(lines[0], "✓ " + i18n.t("inst.skill_ok", "zh", dest="~/.claude/skills/agy"))
        self.assertEqual(os.path.realpath(os.path.join(self.user_home, ".codex", "skills", "agy")), os.path.realpath(repo))

    def test_missing_hosts_skipped(self):
        # 只装了 .claude
        self._mk_hosts((".claude",))
        r = self._run_install(["--lang", "zh"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.realpath(os.path.join(self.user_home, ".claude", "skills", "agy")), os.path.realpath(REPO_DIR))
        self.assertFalse(os.path.exists(os.path.join(self.user_home, ".codex")))
        self.assertFalse(os.path.exists(os.path.join(self.user_home, ".gemini")))
        self.assertEqual(r.stdout.count("没装这个宿主"), 2, r.stdout)

    def test_missing_path_and_missing_deps(self):
        self._mk_hosts()
        r = self._run_install(["--lang", "zh"], env=self._env(path=self.py_bin))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('[Environment]::SetEnvironmentVariable("Path", "$HOME\\.local\\bin;"', r.stdout)
        self.assertIn("– 没找到 agy：", r.stdout)
        self.assertIn("– 没找到 codex：", r.stdout)
        self.assertIn("– 没找到 claude：", r.stdout)

        # 英文缺 PATH 和缺依赖
        r_en = self._run_install(["--lang", "en"], env=self._env(path=self.py_bin))
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        self.assertIn('[Environment]::SetEnvironmentVariable("Path", "$HOME\\.local\\bin;"', r_en.stdout)
        self.assertIn("– Missing agy:", r_en.stdout)
        self.assertIn("– Missing codex:", r_en.stdout)
        self.assertIn("– Missing claude:", r_en.stdout)

    def test_invalid_args_exit_2(self):
        for args in (["--lang"], ["--lang", "fr"], ["--lang", "auto"], ["--lang=中文"], ["--unknown"], ["extra"]):
            with self.subTest(args=args):
                r = self._run_install(args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertTrue(r.stderr.strip())

    def test_non_tty_uses_system_lang(self):
        self._mk_hosts()
        r_zh = self._run_install([], env=self._env(extra={"LANG": "zh_CN.UTF-8"}))
        self.assertEqual(r_zh.returncode, 0, r_zh.stderr)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "zh")
        self.assertIn("界面语言已设为中文。", r_zh.stdout)

        r_en = self._run_install([], env=self._env(extra={"LANG": "en_US.UTF-8"}))
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "en")
        self.assertIn("Language set to English.", r_en.stdout)

    def test_render_lang_picker_pure_function(self):
        zh_screen = install.render_lang_picker(0)
        en_screen = install.render_lang_picker(1)
        for txt in (zh_screen, en_screen):
            self.assertIn("选择语言 / Choose language", txt)
            self.assertIn("中文", txt)
            self.assertIn("English", txt)
            self.assertIn("↑↓ 选择   回车 确定   Esc 取消", txt)
            self.assertIn("↑↓ Move   Enter Confirm   Esc Cancel", txt)
        self.assertIn("> 中文", zh_screen)
        self.assertNotIn("> English", zh_screen)
        self.assertIn("> English", en_screen)
        self.assertNotIn("> 中文", en_screen)

    def _run_pty_keys(self, key_seq, locale="zh_CN.UTF-8"):
        p = Pty(INSTALL, cwd=self.user_home, env=self._env(extra={"LANG": locale}))
        self.addCleanup(p.close)
        p.until("Choose language")
        for item in key_seq:
            time.sleep(0.3)
            p.write(item)
        return p.wait(120), p.text

    def test_pty_arrow_keys_and_cancel(self):
        self._mk_hosts()
        # 1. 中文环境默认中文，按 \x1b[B 下移选 English
        rc, out = self._run_pty_keys([b"\x1b[B", b"\r"], locale="zh_CN.UTF-8")
        self.assertEqual(rc, 0, out)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "en")
        self.assertIn("Language set to English.", out)

        # 2. 英文环境默认 English，按 \x1b[A 上移选 中文
        rc, out = self._run_pty_keys([b"\x1b[A", b"\r"], locale="en_US.UTF-8")
        self.assertEqual(rc, 0, out)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "zh")
        self.assertIn("界面语言已设为中文。", out)

        # 3. 下移到 English 再上移回中文（当前全机已是 zh）
        rc, out = self._run_pty_keys([b"\x1b[B", b"\x1b[A", b"\r"], locale="en_US.UTF-8")
        self.assertEqual(rc, 0, out)
        self.assertEqual(settings.load_file(self.agy_home).get("AGY_LANG"), "zh")

        # 4. Esc 取消不改设置不装东西（清空 AGY_HOME/settings 先）
        settings.save_file({}, home=self.agy_home)
        clean_home = helpers.make_temp_dir("agy-inst-cancel-")
        self.addCleanup(helpers.rmtree_safe, clean_home)
        orig_home = self.user_home
        self.user_home = clean_home
        try:
            rc_esc, out_esc = self._run_pty_keys([b"\x1b"], locale="zh_CN.UTF-8")
            self.assertEqual(rc_esc, 130, out_esc)
            self.assertEqual(settings.load_file(self.agy_home), {})
            self.assertFalse(os.path.exists(os.path.join(clean_home, ".local")))

            rc_cc, out_cc = self._run_pty_keys([b"\x03"], locale="en_US.UTF-8")
            self.assertEqual(rc_cc, 130, out_cc)
            self.assertEqual(settings.load_file(self.agy_home), {})
        finally:
            self.user_home = orig_home


if __name__ == "__main__":
    unittest.main()
