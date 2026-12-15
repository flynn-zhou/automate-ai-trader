# -*- coding: utf-8 -*-
"""变异验证：两条改动各自被推翻时，哪条用例会红；还原后 sha256 必须逐字节一致。

★ 只在本机跑一次，不产出任何仓库文件（备份放临时目录，跑完删掉）。
"""
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MP = os.path.join(ROOT, "ai_trader", "trading", "multipin_plan.py")
PS = os.path.join(ROOT, "ai_trader", "trading", "plan_source.py")
TEST = os.path.join(ROOT, "tests", "test_fill_anchor_pair_1215.py")

MUT_A_FROM = b"for j in range(ci + 1, min(ci + params.ttl, n)):"
MUT_A_TO = b"for j in range(ci, min(ci + params.ttl, n)):"
MUT_B_ANCHOR = b"            plan = P.Plan("
MUT_B_ADD = (b"            if int(getattr(s, \"fill_i\", -1)) != ci:\n"
             b"                _k = \"%s:fill_not_confirm\" % CH.KIND\n"
             b"                stats[_k] = stats.get(_k, 0) + 1\n"
             b"                logger.warning(\"fill_not_confirm\")\n"
             b"                continue\n")


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def run_tests():
    p = subprocess.run([sys.executable, "-m", "pytest", TEST, "-q", "--tb=no"],
                       cwd=ROOT, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    out = p.stdout.decode("utf-8", "replace")
    tail = [l for l in out.splitlines() if l.strip()][-1]
    failed = [l.split("::")[-1].split(" ")[0]
              for l in out.splitlines() if l.startswith("FAILED ")]
    return tail, failed


def mutate(path, pairs):
    with open(path, "rb") as f:
        raw = f.read()
    for a, b in pairs:
        assert a in raw, "变异锚点找不到：%r" % a[:40]
        raw = raw.replace(a, b, 1)
    with open(path, "wb") as f:
        f.write(raw)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    base_mp, base_ps = sha(MP), sha(PS)
    print("基线 sha256")
    print("  multipin_plan.py  %s" % base_mp)
    print("  plan_source.py    %s" % base_ps)
    tmp = tempfile.mkdtemp(prefix="mut_bak_")
    bak_mp = os.path.join(tmp, "mp.bak")
    bak_ps = os.path.join(tmp, "ps.bak")
    shutil.copy2(MP, bak_mp)
    shutil.copy2(PS, bak_ps)
    try:
        tail, failed = run_tests()
        print("")
        print("【基线】%s" % tail)
        print("  红了：%r" % (failed,))

        # ---- 变异 A：range(ci + 1 -> range(ci
        mutate(MP, [(MUT_A_FROM, MUT_A_TO)])
        print("")
        print("【变异 A】_fill_scan 起点退回 range(ci, ...)")
        print("  变异后 sha256 %s" % sha(MP))
        tail, failed = run_tests()
        print("  %s" % tail)
        print("  红了：%s" % ("\n        ".join(failed) or "（无）"))
        shutil.copy2(bak_mp, MP)
        print("  还原后 sha256 %s  ｜ 与基线一致：%s"
              % (sha(MP), sha(MP) == base_mp))

        # ---- 变异 B：把删除的 if 加回去
        mutate(PS, [(MUT_B_ANCHOR, MUT_B_ADD + MUT_B_ANCHOR)])
        print("")
        print("【变异 B】plan_source 把「成交根 != 确认根 就丢弃」加回去")
        print("  变异后 sha256 %s" % sha(PS))
        tail, failed = run_tests()
        print("  %s" % tail)
        print("  红了：%s" % ("\n        ".join(failed) or "（无）"))
        shutil.copy2(bak_ps, PS)
        print("  还原后 sha256 %s  ｜ 与基线一致：%s"
              % (sha(PS), sha(PS) == base_ps))

        # ---- 双变异：两处一起退回（应当同时红 A 组与 B 组）
        mutate(MP, [(MUT_A_FROM, MUT_A_TO)])
        mutate(PS, [(MUT_B_ANCHOR, MUT_B_ADD + MUT_B_ANCHOR)])
        print("")
        print("【变异 A+B】两处一起退回旧口径")
        tail, failed = run_tests()
        print("  %s" % tail)
        print("  红了：%s" % ("\n        ".join(failed) or "（无）"))
        shutil.copy2(bak_mp, MP)
        shutil.copy2(bak_ps, PS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("")
    print("最终 sha256")
    print("  multipin_plan.py  %s  ｜ 一致：%s" % (sha(MP), sha(MP) == base_mp))
    print("  plan_source.py    %s  ｜ 一致：%s" % (sha(PS), sha(PS) == base_ps))
    return 0


if __name__ == "__main__":
    sys.exit(main())
