# -*- coding: utf-8 -*-
"""不变量门禁的变异验证：把每条不变量打残，确认复现测试会变红。

## 为什么需要这个工具

「测试全绿」不能证明门禁有效 —— 一个永远返回 `[]` 的 `check()` 也能让
所有常规测试变绿。要证明它有牙，唯一的办法是**故意破坏它**
（变异测试），看门禁是否真的失败。

这个脚本对 5 条不变量各做一次变异：
    I1..I5 逐个替换成「永远返回空列表」
然后在子进程里跑 `tests/test_invariant_incident_replay.py`。
期望：**每一次都必须失败**。任何一次仍然是绿的，就说明那条不变量
其实没有测试在守它 —— 它随时可能被删掉而无人察觉。

用法：
    python tools/diag_invariant_mutation.py
"""
import os
import subprocess
import sys

#: 变异体 → 应该被哪条测试抓住（只用于展示，判定标准是"必须变红"）
MUTANTS = [
    ("_check_i1_adopted_stop_zero", "事故 A/B/C：系统侧止损被写回"),
    ("_check_i2_adopted_user_stop", "事故 D：看不见用户的止损"),
    ("_check_i3_risk_basis", "事故 E：名义金额当 1R"),
    ("_check_i4_no_own_stop_order", "事故 F：交易所还挂着我们的单"),
    ("_check_i5_reachability", "事故 G：P0 短路让止盈不可达"),
]

_PLUGIN = '''\
import os
from ai_trader.trading import invariants as INV

_target = os.environ.get("MUT_INV")
if _target:
    # 变异体：把这条不变量变成"永远说没问题"
    setattr(INV, _target, lambda *a, **k: [])
    # I5 走的是私有函数，check() 里直接调用它，替换后即失效
'''


def main() -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    plugin = os.path.join(root, "tools", "_mut_invariant_plugin.py")
    with open(plugin, "w", encoding="utf-8") as f:
        f.write(_PLUGIN)

    failed_to_bite = []
    print("=" * 72)
    print("不变量门禁变异验证：每个变异体都必须让复现测试变红")
    print("=" * 72)
    try:
        for name, why in MUTANTS:
            env = dict(os.environ)
            env["MUT_INV"] = name
            env["PYTHONPATH"] = os.pathsep.join(
                [root, os.path.join(root, "tools"), env.get("PYTHONPATH", "")])
            p = subprocess.run(
                [sys.executable, "-m", "pytest",
                 "tests/test_invariant_incident_replay.py",
                 "-q", "-p", "no:cacheprovider", "-p", "_mut_invariant_plugin"],
                cwd=root, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace")
            out = (p.stdout or "") + (p.stderr or "")
            # ★ 判定标准必须是「测试失败」，不能只看非零退出码：
            #   插件导入失败、语法错误、环境坏掉也都是非零 ——
            #   那会让这个工具在什么都没验证的情况下报告"咬住了"。
            bit = p.returncode != 0 and ("failed" in out or "FAILED" in out)
            tail = [ln for ln in out.strip().splitlines() if ln.strip()]
            # 摘要是最后一行形如 "3 failed, 7 passed in 0.2s" 的那句；
            # 直接取最后一行会拿到 warning（pytest 的告警写在汇总之后）。
            stat = "(无输出)"
            for ln in reversed(tail):
                low = ln.lower()
                if ("failed" in low or "passed" in low) and " in " in low:
                    stat = ln.strip()
                    break
            print("%-34s %s  %s" % (name, "✅ 咬住" if bit else "❌ 没咬住", stat))
            print("%-34s    %s" % ("", why))
            if not bit:
                failed_to_bite.append(name)
    finally:
        try:
            os.remove(plugin)
        except OSError:
            pass

    print("=" * 72)
    if failed_to_bite:
        print("❌ 有 %d 条不变量没有测试在守：%s"
              % (len(failed_to_bite), ", ".join(failed_to_bite)))
        return 1
    print("✅ 5 条不变量全部被测试咬住：删掉任一条，门禁立刻变红")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
