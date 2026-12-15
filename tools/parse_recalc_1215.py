# -*- coding: utf-8 -*-
"""从 reports/full_recalc_1215.txt 的逐笔表里按出场原因分档汇总（只读该文件）。"""
import io
import re
import sys

TS = r"\d{4}-\d\d-\d\d \d\d:\d\d"
ROW = re.compile(
    r"^\s+(\d+)\s+(%s)\s+([+-]\d)\s+(%s)\s+" % (TS, TS)
    + r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(\S+)\s+"
      r"(\d+)\s+([+-][\d.]+)\s+([\d.]+x)\s+([\d.]+)\s+([+-][\d.]+)\s*$")


def parse(path):
    out, cal = {}, None
    txt = io.open(path, encoding="utf-8-sig").read()
    for line in txt.splitlines():
        if line.startswith("#### "):
            parts = line.split()
            cal = parts[2] if len(parts) > 2 else None
            out[cal] = []
            continue
        if cal is None:
            continue
        m = ROW.match(line)
        if m:
            out[cal].append({"idx": int(m.group(1)), "at": m.group(2),
                             "off": m.group(3), "fill_ts": m.group(4),
                             "entry": float(m.group(5)), "stop": float(m.group(6)),
                             "stop_pct": m.group(7), "exit": float(m.group(8)),
                             "reason": m.group(9), "held": int(m.group(10)),
                             "r": float(m.group(11)), "lev": m.group(12),
                             "notional": m.group(13), "net": float(m.group(14))})
    return out


def show(cal, rows, label):
    n = len(rows)
    nets = [r["net"] for r in rows]
    rs = [r["r"] for r in rows]
    total = sum(nets)
    wins = sum(1 for v in nets if v > 0)
    print("")
    print("=" * 72)
    print("口径 %s ｜ %s" % (cal, label))
    print("=" * 72)
    print("成交 %d 笔 ｜ 合计 %+.2f U ｜ 均值 %+.2f U ｜ 胜率 %d/%d = %.1f%%"
          % (n, total, total / n, wins, n, 100.0 * wins / n))
    print("R 口径：合计 %+.3f ｜ 均值 %+.3f" % (sum(rs), sum(rs) / n))
    i_max = max(range(n), key=lambda k: nets[k])
    rest = [nets[k] for k in range(n) if k != i_max]
    print("去掉最大一笔（#%d %s %+.2f U）：%d 笔 ｜ 合计 %+.2f U ｜ 均值 %+.2f U"
          % (rows[i_max]["idx"], rows[i_max]["at"], nets[i_max], len(rest),
             sum(rest), sum(rest) / len(rest)))
    i_min = min(range(n), key=lambda k: nets[k])
    print("最大一笔亏损：#%d %s %+.2f U"
          % (rows[i_min]["idx"], rows[i_min]["at"], nets[i_min]))
    print("")
    print("按出场原因：")
    for reason in ("stop", "chan_break_low_stop", "chan_effective_break",
                   "chan_time_horizon"):
        sub = [r for r in rows if r["reason"] == reason]
        if not sub:
            print("  %-22s  0 笔" % reason)
            continue
        sn = [r["net"] for r in sub]
        sr = [r["r"] for r in sub]
        print("  %-22s %2d 笔 ｜ 合计 %+9.2f U ｜ 均值 %+7.2f U ｜ 胜 %d/%d"
              " ｜ 均值 %+0.3f R"
              % (reason, len(sub), sum(sn), sum(sn) / len(sub),
                 sum(1 for v in sn if v > 0), len(sub), sum(sr) / len(sr)))
    rest_r = [r for r in rows if r["reason"] not in
              ("stop", "chan_break_low_stop", "chan_effective_break",
               "chan_time_horizon")]
    if rest_r:
        print("  其他：%s" % [(r["reason"], r["net"]) for r in rest_r])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    data = parse(sys.argv[1] if len(sys.argv) > 1
                 else "reports/full_recalc_1215.txt")
    for cal, label in (("old", "修复前（扫描起点 ci）"),
                       ("new", "修复后（扫描起点 ci+1）")):
        if data.get(cal):
            show(cal, data[cal], label)
        else:
            print("口径 %s：没有逐笔行" % cal)
