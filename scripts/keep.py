"""说明、汇报、审核意见和清单另存一份：干活的目录常在 /tmp 里，被删了也找得回。
状态目录最上层的 *.md（含插话的 .md.read、.md.seen）复制到 AGY_HOME/keep/<项目>-<状态目录的短哈希>/，from.txt 里写着原路径。
只补新的、只盖旧的，原件没了也不跟着删；截图、日志、json 和子目录不存。
用法：keep.py <状态目录> <仓库目录>    存不了就打印一行原因；退出码总是 0，不耽误那一批"""
import hashlib
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lessons  # noqa: E402
import plat  # noqa: E402


def dir_of(state, root):
    home = os.environ.get("AGY_HOME") or os.path.expanduser("~/.local/state/agy")
    return plat.join(home, "keep", f"{lessons.repo_of(root)[1]}-{hashlib.sha1(os.path.realpath(state).encode()).hexdigest()[:6]}")


def save(state, root):
    to, bad = dir_of(state, root), None
    os.makedirs(to, mode=0o700, exist_ok=True)
    with open(plat.join(to, "from.txt"), "w", encoding="utf-8") as f:
        f.write(os.path.realpath(state) + "\n")
    for f in os.scandir(state):
        if not f.name.endswith((".md", ".md.read", ".md.seen")):
            continue
        dst = plat.join(to, f.name)
        tmp = f"{dst}.{os.getpid()}"  # 分身和负责人会同时存
        try:
            st = f.stat()
            if not f.is_file() or (os.path.exists(dst) and os.stat(dst).st_mtime_ns >= st.st_mtime_ns):
                continue
            shutil.copyfile(f.path, tmp)
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))  # 用复制前的时间：复制时又改了的，下次还会再存
            plat.replace(tmp, dst)
        except FileNotFoundError:
            continue  # 刚好被改名或删掉
        except OSError as e:
            bad = bad or e
            plat.remove(tmp)
    if bad:
        raise bad


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if os.path.isdir(args[0]):
            save(*args)
    except Exception as e:
        print(f"说明和汇报没能另存一份（不影响这一批）：{' '.join(str(e).split())}")
    return 0


if __name__ == "__main__":
    plat.setup()
    sys.exit(main())
