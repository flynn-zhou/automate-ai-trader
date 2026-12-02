# -*- coding: utf-8 -*-
"""反包信号的跨品种验证汇总：一次跑 4 个品种，只抽关键结论。

判据：「反包」= `range_evolution.tag == '反包'`（全名「突破失败·反包」），
`direction` = 活下来的旧区间方向 = 市场实际走向 → **顺着它做**（follow）。
"""
import io
import re
import subprocess
import sys

PY = sys.executable
CMD = [PY, "tools/bt_push_reversal.py", "--interval", "15m", "--follow",
       "--push-tags", "反包"]

# (标签, kbar 库, range 库, symbol)
SYMS = [
    ("BTC 760d", "data/_x_btc2y_kbar.db", "data/_x_btc2y_range.db", "BTCUSDT"),
    ("ETH 200d", "data/_x_eth_kbar.db", "data/_x_eth_range.db", "ETHUSDT"),
    ("SOL 760d", "data/_x_sol2y_kbar.db", "data/_x_sol2y_range.db", "SOLUSDT"),
    ("BNB 760d", "data/_x_bnb2y_kbar.db", "data/_x_bnb2y_range.db", "BNBUSDT"),
]

OUT = io.open("reports/_engulf_x.txt", "w", encoding="utf-8")
rows = []


def find(txt, label):
    m = re.search(r"^%s\s+(\d+)\s+(\d+)\s+([-+0-9.]+)\s+\[([^,]+),\s*([^\]]+)\]"
                  r"\s+(\S+)" % re.escape(label), txt, re.M)
    if not m:
        return None
    return {"n": int(m.group(1)), "cl": int(m.group(2)), "m": float(m.group(3)),
            "lo": m.group(5).strip(), "v": m.group(6)}


def bps(txt, label):
    m = re.search(r"^%s\s+(\d+)\s+([-+0-9.]+)\s+([-+0-9.]+)\s+(\S+)" % re.escape(label),
                  txt, re.M)
    return (float(m.group(3)) if m else None)


def half(txt):
    out = []
    for lbl in ("前半", "后半"):
        m = re.search(r"^%s\s+(\d+)\s+(\d+)\s+([-+0-9.]+)\s+\[([^,]+),"
                      r"\s*([^\]]+)\]\s+(\S+)" % lbl, txt, re.M)
        out.append((int(m.group(1)), float(m.group(3)), m.group(6)) if m else None)
    return out


for name, kdb, rdb, sym in SYMS:
    p = subprocess.run(CMD + ["--db", kdb, "--range-db", rdb, "--symbol", sym],
                       capture_output=True)
    txt = p.stdout.decode("utf-8", "replace")
    OUT.write("=" * 100 + "\n" + name + "\n" + "=" * 100 + "\n" + txt + "\n")
    if p.returncode != 0:
        print("%-10s 失败" % name)
        continue
    all_in = find(txt, "反包")          # tag 构成表里的那一行
    # 3推及以上：同时有「显著性」行和「簇稳健」行，取簇稳健那行（有 CI）
    three = None
    for m in re.finditer(r"^3推及以上\s+(\d+)\s+(\d+)\s+([-+0-9.]+)\s+"
                         r"\[([^,]+),\s*([^\]]+)\]\s+(\S+)\s*$", txt, re.M):
        three = {"cl": int(m.group(1)), "n": int(m.group(2)),
                 "m": float(m.group(3)), "lo": m.group(5).strip(),
                 "v": m.group(6)}
    hs = half(txt)
    rows.append((name, all_in, three, hs, bps(txt, "3推及以上")))

print()
print("反包（突破失败·反包）· 顺着做 · 15m / 存活 90 分钟 / 2R / 净 R")
print("=" * 108)
print("%-10s | %-34s | %-40s" % ("品种", "反包全部（不加推序号）", "3 推及以上（簇稳健）"))
print("-" * 108)
for name, all_in, three, hs, bb in rows:
    a = ("n=%-4d %+.3f [%s,%s] %s" % (all_in["n"], all_in["m"],
                                      all_in["lo"], all_in["v"], all_in["v"])
         if all_in else "—")
    a = ("n=%-4d %+.3f [*, %s] %s" % (all_in["n"], all_in["m"], all_in["lo"],
                                      all_in["v"])) if all_in else "—"
    b = ("%d簇/%-3d推 %+.3f [*, %s] %s"
         % (three["cl"], three["n"], three["m"], three["lo"], three["v"])
         ) if three else "—"
    print("%-10s | %-34s | %-40s" % (name, a, b))

print()
print("样本二分（时间中位切）+ 显著性滑点预算")
print("-" * 108)
print("%-10s | %-24s | %-24s | %s" % ("品种", "前半", "后半", "3推+ 显著滑点(bp)"))
print("-" * 108)
for name, all_in, three, hs, bb in rows:
    f = ("%d簇 %+.3f %s" % (hs[0][0], hs[0][1], "✅" if "可确认正" in hs[0][2]
                            else "—")) if hs[0] else "—"
    h = ("%d簇 %+.3f %s" % (hs[1][0], hs[1][1], "✅" if "可确认正" in hs[1][2]
                            else "—")) if hs[1] else "—"
    print("%-10s | %-24s | %-24s | %s"
          % (name, f, h, ("%+.1f" % bb) if bb is not None else "—"))

OUT.close()
print("\n全文 → reports/_engulf_x.txt")
