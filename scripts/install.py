#!/usr/bin/env python3
"""agy 技能安装脚本：选语言、装好命令和技能目录、检查依赖命令。

可反复运行，绝不覆盖已有的别的文件、目录或指向别处的链接。
"""
import _winapi
import os
import shutil
import subprocess
import sys

if __name__ == "__main__":
    try:
        import psutil  # noqa: F401
    except ImportError:  # 查进程、内存和端口都靠它
        if subprocess.call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "psutil"]):
            sys.exit("psutil 没装上：请先运行 python -m pip install psutil")

SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
REPO_DIR = os.path.dirname(SCRIPTS_DIR)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import i18n  # noqa: E402
import plat  # noqa: E402
import settings  # noqa: E402
import term  # noqa: E402

LANG_OPTIONS = (("zh", "中文"), ("en", "English"))
HOST_DIRS = (".claude", ".codex", ".gemini")
DEP_CMDS = ("agy", "codex", "claude")


def _home_dir(env=None):
    cur = os.environ if env is None else env
    return os.path.abspath(cur.get("USERPROFILE") or os.path.expanduser("~"))


def _display_path(path, home):
    h, p = plat.slash(home).rstrip("/"), plat.slash(path)
    if h and (p + "/").lower().startswith(h.lower() + "/"):
        return "~" + p[len(h):]
    return p


def render_lang_picker(selected_idx):
    """纯函数：渲染语言选择画面，供交互终端、单测和字符截图复用。"""
    idx = int(selected_idx) % len(LANG_OPTIONS)
    lines = [i18n.t("inst.title", "zh"), ""]
    for i, (_, label) in enumerate(LANG_OPTIONS):
        prefix = "  > " if i == idx else "    "
        lines.append(f"{prefix}{label}")
    lines.extend([
        "",
        i18n.t("inst.lang_hint", "zh"),
        i18n.t("inst.lang_hint", "en"),
    ])
    return "\n".join(lines)


def pick_lang(initial_lang=None):
    """在交互终端中用上下方向键选择语言，退出时保证恢复终端状态；取消返回 None。"""
    idx = 0 if i18n.resolve_lang(initial_lang) == "zh" else 1
    with term.Terminal(mouse=False) as terminal:
        while True:
            terminal.write("\x1b[H\x1b[2J" + render_lang_picker(idx).replace("\n", "\r\n"))
            ev = None
            while ev is None or ev[0] != "key":
                ev = terminal.read(1.0)
            if ev[1] in ("UP", "DOWN"):
                idx = 1 - idx
            elif ev[1] == "ENTER":
                return LANG_OPTIONS[idx][0]
            elif ev[1] in ("ESC", "CTRL_C"):
                return None


def parse_args(argv):
    """解析命令行参数，仅接受 --lang zh|en（或 --lang=zh|en）。"""
    lang_arg = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--lang":
            if i + 1 >= len(argv):
                cur = i18n.resolve_lang()
                return None, i18n.t("inst.lang_bad", cur, val="")
            val = argv[i + 1]
            i += 2
        elif arg.startswith("--lang="):
            val = arg[len("--lang="):]
            i += 1
        else:
            cur = i18n.resolve_lang()
            return None, (
                i18n.t("cli.err.unknown_opt", cur, opt=arg)
                + "\n"
                + i18n.t("cli.err.usage", cur, usage="install.cmd [--lang zh|en]")
            )
        if val not in ("zh", "en"):
            cur = i18n.resolve_lang()
            return None, i18n.t("inst.lang_bad", cur, val=val)
        lang_arg = val
    return lang_arg, ""


def _path_contains(target_dir, env):
    norm_target = os.path.normcase(os.path.normpath(target_dir))
    raw = env.get("PATH") or ""
    for entry in raw.split(os.pathsep):
        if not entry:
            continue
        if os.path.normcase(os.path.normpath(entry)) == norm_target:
            return True
    return False


def _install_bin(repo_dir, home, lang, env, lines):
    """放一个 agyctl.exe，它去跑项目里的脚本；换了 Python 或项目挪了地方，重装一次就更新。"""
    bin_dir = os.path.join(home, ".local", "bin")
    dest = os.path.join(bin_dir, "agyctl.exe")
    disp_dest = _display_path(dest, home)
    if os.path.lexists(dest) and not plat.is_launcher(dest):
        lines.append("– " + i18n.t("inst.bin_skip", lang, dest=disp_dest))
    elif plat.write_launcher(dest, "agyctl", scripts=os.path.join(os.path.abspath(repo_dir), "scripts")):
        lines.append("✓ " + i18n.t("inst.bin_linked", lang, dest=disp_dest))
    else:
        lines.append("✓ " + i18n.t("inst.bin_ok", lang, dest=disp_dest))
    if not _path_contains(bin_dir, env):
        line = '[Environment]::SetEnvironmentVariable("Path", "$HOME\\.local\\bin;" + [Environment]::GetEnvironmentVariable("Path", "User"), "User")'
        lines.append("– " + i18n.t("inst.path_hint", lang, dir=_display_path(bin_dir, home), line=line))


def _link_skills(repo_dir, home, lang, lines):
    real_repo = os.path.realpath(repo_dir)
    for host in HOST_DIRS:
        host_dir = os.path.join(home, host)
        dest = os.path.join(host_dir, "skills", "agy")
        disp_dest = _display_path(dest, home)
        if not os.path.isdir(host_dir):
            lines.append("– " + i18n.t("inst.skill_skip_host", lang, dest=disp_dest))
            continue
        if os.path.realpath(dest) == real_repo:  # 链接指过来的，或者源目录本来就放在这里
            lines.append("✓ " + i18n.t("inst.skill_ok", lang, dest=disp_dest))
            continue
        if os.path.lexists(dest):
            lines.append("– " + i18n.t("inst.skill_skip_other", lang, dest=disp_dest))
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _winapi.CreateJunction(os.path.abspath(repo_dir), dest)  # 目录联接不用管理员权限，软链接要
        lines.append("✓ " + i18n.t("inst.skill_linked", lang, dest=disp_dest))


def _check_deps(lang, env, lines):
    search_path = env.get("PATH")
    for cmd in DEP_CMDS:
        if shutil.which(cmd, path=search_path):
            lines.append("✓ " + i18n.t("inst.cmd_ok", lang, cmd=cmd))
        else:
            lines.append("– " + i18n.t(f"inst.cmd_missing_{cmd}", lang))


def run_install(chosen_lang, repo_dir=REPO_DIR, env=None):
    """执行语言保存、装命令、链接技能目录、检查依赖，返回输出行列表。"""
    cur_env = os.environ if env is None else env
    home = _home_dir(cur_env)
    agy_home = cur_env.get("AGY_HOME") or os.path.join(home, ".local", "state", "agy")
    res = settings.set_value("lang", chosen_lang, home=agy_home, env=cur_env)
    if not res["ok"]:
        raise RuntimeError(i18n.translate_setting_error(res, chosen_lang))
    lines = ["✓ " + i18n.t("inst.lang_saved", chosen_lang)]
    plat.ensure_launchers(os.path.join(repo_dir, "scripts"))
    _install_bin(repo_dir, home, chosen_lang, cur_env, lines)
    _link_skills(repo_dir, home, chosen_lang, lines)
    _check_deps(chosen_lang, cur_env, lines)
    lines.append("")
    lines.append(i18n.t("inst.done_open", chosen_lang))
    lines.append(i18n.t("inst.done_start", chosen_lang))
    return lines


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    lang_arg, err = parse_args(args)
    if err:
        print(err, file=sys.stderr)
        return 2
    if lang_arg is not None:
        chosen = lang_arg
    elif sys.stdin.isatty() and sys.stdout.isatty():
        chosen = pick_lang()
        if chosen is None:
            print(i18n.t("inst.canceled", i18n.resolve_lang()))
            return 130
    else:
        chosen = i18n.detect_system_lang()
    for line in run_install(chosen):
        print(line)
    return 0


if __name__ == "__main__":
    plat.setup()
    sys.exit(main())
