"""跑全部测试：按用例并行（大多在等子进程），出错的才打印完整输出。
用法：python tests/run.py [-j 同时跑几个，默认 6] [模块或用例名…]"""
import concurrent.futures
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cases(suite):
    for t in suite:
        yield from cases(t) if isinstance(t, unittest.TestSuite) else [t.id()]


def run(name):
    start = time.time()
    p = subprocess.run([sys.executable, "-X", "utf8", "-W", "ignore", "-m", "unittest", name], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return name, p.returncode, p.stdout + p.stderr, time.time() - start


def main(args):
    jobs = int(args.pop(args.index("-j") + 1)) if "-j" in args else 6
    names = [a if a.startswith("tests.") else f"tests.{a}" for a in args if a != "-j"]
    load = unittest.defaultTestLoader
    names = list(cases(load.loadTestsFromNames(names) if names else load.discover("tests", top_level_dir=ROOT)))
    bad, start = 0, time.time()
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        for name, rc, out, sec in pool.map(run, names):
            if rc:
                bad += 1
                print(f"FAILED {name} ({sec:.0f}s)\n{out}", flush=True)
    print(f"{len(names)} tests, {bad} failed, {time.time() - start:.0f}s")
    return 1 if bad else 0


if __name__ == "__main__":
    if not sys.flags.utf8_mode:
        sys.exit(subprocess.call([sys.executable, "-X", "utf8", os.path.abspath(__file__), *sys.argv[1:]]))
    os.chdir(ROOT)
    sys.path.insert(0, ROOT)
    sys.exit(main(sys.argv[1:]))
