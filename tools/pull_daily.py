# -*- coding: utf-8 -*-
"""按天把生产数据拉回本地（T204，2026-12-09 用户要求）。

用户原话：「下次数据按天拉回本地，保证无网络也可以使用！」

动机是真的挨过打：2026-12-09 网络断了一整天，本地 `data/kbar.db` 停在 11-08，
于是 T195（查 12-08 区间演化无标签）、T192 的生产数据部分、T181 的出单量观察
**全部做不了**。

## 设计取舍

1. **一天一个目录**：`data/prod_mirror/<YYYY-MM-DD>/<table>.db`。
   重跑一天只会覆盖那一天，断线最多丢当前那片，不会污染已经拉好的日子。
2. **整片替换而不是逐行去重**：每片先写 `.tmp` 再原子 rename。
   这样「幂等」不依赖每张表的主键定义（各表主键不统一，靠主键去重迟早漏一次），
   重跑结果与第一次逐字节等价，也不存在「写了一半」的中间状态。
3. **拉完必须自校验**：每张表比对「源端行数 / 本地行数 / MIN-MAX(ts)」；
   对不上就**明确失败**，不静默少数据（这个仓库的老规矩：静默比报错危险）。
4. **生产侧只读**：远端只用 SELECT（源库 mode=ro），唯一写入是 /tmp 的临时快照片。
5. 本地既有 `data/*.db` **绝不参与**：镜像单独存放，不把生产快照和本机实验
   数据混进同一张表（那正是「一个事实两个来源」的温床）。

## 两种用法

    # 远端（推荐）：自动起隧道 → ssh 抽取 → scp 回传 → 入库自校验
    python tools/pull_daily.py --from 2026-12-07 --to 2026-12-09 --remote --tunnel

    # 本地源（已有本地同步副本时，纯离线）
    python tools/pull_daily.py --day 2026-12-08 --kbar-db D:/m/kbar.db ...

    # 离线自校验：核对清单与文件是否一致
    python tools/pull_daily.py --verify
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIRROR = os.path.join(ROOT, "data", "prod_mirror")
MANIFEST = os.path.join(MIRROR, "_manifest.json")

#: table -> (时间列, 源库在生产/本地的相对路径)
#: 只收「按天可切」的表；没有时间列的（如 app_settings）不按天拉。
#: ★ 库名必须与生产实际一致：range_evolution 在 market_range.db，不是 market.db
#:   （2026-12-09 核对过生产 15 个库的表清单）。
TABLES: Dict[str, Tuple[str, str]] = {
    "kbar_evolution": ("ts", "data/kbar.db"),
    "kbar_shape": ("ts", "data/kbar.db"),
    "kbar_dims": ("ts", "data/kbar.db"),
    "kbar_forward": ("ts", "data/kbar.db"),
    "kbar_reaction": ("ts", "data/kbar.db"),
    "kbar_event": ("ts", "data/kbar.db"),
    "range_evolution": ("ts", "data/market_range.db"),
    "range_evolution_events": ("ts", "data/market_range.db"),
    "bars_1h": ("ts", "data/market_range.db"),
    "pending_theses": ("bar_ts", "data/market_pending.db"),
    "pending_thesis_actions": ("bar_ts", "data/market_pending.db"),
    "trades": ("entry_ts", "data/market_trade.db"),
    "risk_events": ("ts", "data/market_trade.db"),
    "journal": ("ts", "data/market_trade.db"),
    "working_orders": ("updated_ts", "data/market_trade.db"),
    "orders": ("ts", "data/market_trade.db"),
    "decisions": ("ts", "data/market_trade.db"),
    "account_events": ("ts", "data/account.db"),
    "order_ledger": ("updated_ts", "data/account.db"),
    "order_ops": ("ts", "data/account.db"),
}

DAY_MS = 86400 * 1000
TUNNEL_HOST = "47.76.238.212"
DEFAULT_KEY = r"D:\workspace\automate-k-trader.pem"


def day_bounds(day: str) -> Tuple[int, int]:
    """`YYYY-MM-DD` -> [lo, hi) 毫秒（**UTC**，与库里的 ts 同源）。"""
    # 用 calendar.timegm 而不是 mktime：库里的 ts 是 UTC 毫秒，
    # mktime 按本地时区解释，再减 time.timezone 在跨 DST/非整点时区会错。
    lo = calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 1000
    return lo, lo + DAY_MS


def day_list(start: str, end: str) -> List[str]:
    """闭区间日期列表（纯日期算术，不走本地时区）。"""
    import datetime
    a = datetime.date(*[int(x) for x in start.split("-")])
    b = datetime.date(*[int(x) for x in end.split("-")])
    out = []
    while a <= b:
        out.append(a.isoformat())
        a += datetime.timedelta(days=1)
    return out


def dump_rows(con: sqlite3.Connection, table: str, time_col: str,
              lo: int, hi: int) -> Tuple[List[str], List[tuple]]:
    """取出 [lo, hi) 的行。返回 (列名, 行)。表不存在返回 ([], [])。"""
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return [], []
    if not cols or time_col not in cols:
        return [], []
    sql = "SELECT %s FROM %s WHERE %s >= ? AND %s < ?" % (
        ",".join('"%s"' % c for c in cols), table, time_col, time_col)
    return cols, con.execute(sql, (lo, hi)).fetchall()


def write_day(dest_dir: str, table: str, cols: List[str],
              rows: List[tuple]) -> str:
    """把一片写成 `<dest>/<table>.db`。先写 .tmp 再原子 rename。"""
    os.makedirs(dest_dir, exist_ok=True)
    final = os.path.join(dest_dir, table + ".db")
    tmp = final + ".tmp"
    for p in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    con = sqlite3.connect(tmp)
    try:
        if cols:
            con.execute("CREATE TABLE %s (%s)" % (
                table, ",".join('"%s"' % c for c in cols)))
            ph = ",".join("?" * len(cols))
            con.executemany("INSERT INTO %s VALUES (%s)" % (table, ph), rows)
        con.commit()
    finally:
        con.close()
    for suf in ("-wal", "-shm"):                # 合并 wal，避免 rename 后丢数据
        p = tmp + suf
        if os.path.exists(p):
            os.remove(p)
    os.replace(tmp, final)                       # 原子
    return final


def verify(table: str, time_col: str, src_rows: List[tuple], cols: List[str],
           path: str, lo: int, hi: int) -> dict:
    """自校验：行数与 MIN/MAX 必须与源端一致。不一致抛异常（不静默）。"""
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    try:
        n = con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        if cols and time_col in cols:
            i = cols.index(time_col)
            vals = [r[i] for r in src_rows]
            mn, mx = (min(vals), max(vals)) if vals else (None, None)
            lmn, lmx = con.execute(
                'SELECT MIN("%s"), MAX("%s") FROM %s'
                % (time_col, time_col, table)).fetchone()
        else:
            mn = mx = lmn = lmx = None
    finally:
        con.close()
    if int(n) != len(src_rows):
        raise RuntimeError("%s 行数不符：源 %d / 本地 %d（%s）"
                           % (table, len(src_rows), n, path))
    if (mn, mx) != (lmn, lmx):
        raise RuntimeError("%s 时间区间不符：源 %s..%s / 本地 %s..%s（%s）"
                           % (table, mn, mx, lmn, lmx, path))
    return {"table": table, "rows": int(n), "min_ts": mn, "max_ts": mx,
            "lo": lo, "hi": hi, "path": os.path.basename(path)}


def pull_day(src_dbs: Dict[str, str], dest_root: str, day: str,
             strict: bool = False) -> List[dict]:
    """把某一天从**本地可读的源库**镜像到 dest_root/<day>/。

    `src_dbs` 是 {生产相对路径: 本地可读路径}。远端模式下所有相对路径都
    指向同一张「当天快照片」，于是这段逻辑不需要为远端再写一遍。
    """
    lo, hi = day_bounds(day)
    dest = os.path.join(dest_root, day)
    out: List[dict] = []
    cache: Dict[str, sqlite3.Connection] = {}
    try:
        for table, (tcol, dbrel) in TABLES.items():
            path = src_dbs.get(dbrel)
            if not path or not os.path.exists(path):
                out.append({"table": table, "skipped": "源库不可用：%s" % dbrel})
                continue
            con = cache.get(path)
            if con is None:
                con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"),
                                      uri=True)
                cache[path] = con
            cols, rows = dump_rows(con, table, tcol, lo, hi)
            if not cols:
                msg = "表或时间列不存在（源库有 %s 但没有 %s.%s）" % (dbrel, table, tcol)
                if strict:
                    # ★ 静默少一张表是最危险的失败形态：生产库表结构变了、
                    #   或者这里的时间列写错了，都会让这一片「看起来成功」。
                    raise RuntimeError(msg)
                out.append({"table": table, "skipped": msg})
                continue
            p = write_day(dest, table, cols, rows)
            out.append(verify(table, tcol, rows, cols, p, lo, hi))
    finally:
        for c in cache.values():
            c.close()
    return out


# ---------------------------------------------------------------- 远端（T204 主体）

class Remote(object):
    def __init__(self, key: str, port: int, host: str = "root@127.0.0.1"):
        self.key, self.port, self.host = key, port, host
        self.base = ["-p", str(port), "-o", "StrictHostKeyChecking=no",
                     "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
                     "-o", "ServerAliveInterval=15", "-o", "ConnectTimeout=15"]

    def ssh(self, cmd: str, check: bool = True):
        r = subprocess.run(["ssh"] + self.base + ["-i", self.key, self.host, cmd],
                           capture_output=True, text=True, timeout=900)
        if check and r.returncode != 0:
            raise RuntimeError("ssh 失败(%d)：%s" % (r.returncode,
                                                    (r.stderr or "")[:400]))
        return r

    def _scp(self, a: str, b: str, timeout: int):
        r = subprocess.run(["scp", "-P", str(self.port),
                            "-o", "StrictHostKeyChecking=no",
                            "-o", "UserKnownHostsFile=/dev/null",
                            "-o", "LogLevel=ERROR", "-i", self.key, a, b],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError("scp 失败：%s" % (r.stderr or "")[:300])

    def up(self, local: str, remote: str):
        self._scp(local, "%s:%s" % (self.host, remote), 600)

    def down(self, remote: str, local: str):
        self._scp("%s:%s" % (self.host, remote), local, 3600)


def start_tunnel(port: int):
    """起 tools/tcp_tunnel.py，等端口真的可连再返回进程句柄。"""
    tun = os.path.join(ROOT, "tools", "tcp_tunnel.py")
    logf = open(os.path.join(MIRROR, "_tunnel.log"), "wb")
    p = subprocess.Popen([sys.executable, tun, str(port), TUNNEL_HOST, "22"],
                         stdout=logf, stderr=logf)
    for _ in range(120):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=1)
            s.close()
            print("tunnel up on 127.0.0.1:%d (pid %d)" % (port, p.pid))
            return p
        except OSError:
            if p.poll() is not None:
                raise RuntimeError("隧道进程已退出，看 %s/_tunnel.log" % MIRROR)
            time.sleep(0.5)
    p.kill()
    raise RuntimeError("隧道 60s 内没起来（clash 是否在 127.0.0.1:4780？）")


def pull_day_remote(rm: Remote, day: str, dest_root: str, tmp_dir: str,
                    strict: bool = False) -> List[dict]:
    """远端拉一天：抽取 → scp 回传 → 复用本地入库+自校验。"""
    lo, hi = day_bounds(day)
    spec = [[dbrel.split("/")[-1], t, c] for t, (c, dbrel) in TABLES.items()]
    spec_local = os.path.join(tmp_dir, "spec_%s.json" % day)
    with open(spec_local, "w") as f:
        json.dump(spec, f)
    slice_remote = "/tmp/_slice_%s.db" % day
    slice_local = os.path.join(tmp_dir, "slice_%s.db" % day)
    print("[%s] 远端抽取 %d..%d (%s UTC)" % (day, lo, hi, day))
    rm.up(spec_local, "/tmp/_pull_spec_%s.json" % day)
    r = rm.ssh("cd /home/cryptobot/ai-trader && .venv/bin/python /tmp/_pull_extract.py"
               " %d %d %s /tmp/_pull_spec_%s.json" % (lo, hi, slice_remote, day),
               check=False)
    # ★ 部分表缺失（生产上确实遇到过：kbar_evolution 某段时间不在库里）
    #   不算整片失败 —— 但如果连快照片都没出来，那就是真失败，必须炸。
    #   缺失的表由后面的 pull_day 逐表 skip 并 [warn] 出来（不静默）。
    if r.returncode != 0:
        tail = (r.stdout or "")[-800:]
        if not tail.strip():
            raise RuntimeError("远端抽取失败（无输出）：%s" % (r.stderr or "")[:400])
        print("[warn] %s 远端抽取有告警：%s" % (day, tail.strip().splitlines()[-1][:300]))
    rm.down(slice_remote, slice_local)
    try:
        # 所有源库都指向同一张快照片：入库逻辑与「本地源」完全同一份。
        src_dbs = {dbrel: slice_local for dbrel in set(v[1] for v in TABLES.values())}
        return pull_day(src_dbs, dest_root, day, strict=strict)
    finally:
        for p in (slice_local, slice_local + "-wal", slice_local + "-shm"):
            try:
                os.remove(p)
            except OSError:
                pass
        rm.ssh("rm -f %s /tmp/_pull_spec_%s.json" % (slice_remote, day), check=False)


# ---------------------------------------------------------------- 清单

def load_manifest() -> dict:
    if not os.path.exists(MANIFEST):
        return {}
    try:
        with open(MANIFEST, "r") as f:
            return json.load(f)
    except Exception:                            # noqa: BLE001
        return {}


def save_manifest(m: dict) -> None:
    os.makedirs(MIRROR, exist_ok=True)
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, MANIFEST)


def verify_offline(manifest: dict) -> int:
    """离线自校验：清单里记的每张表必须真的在文件里，行数一致。"""
    bad = 0
    days = manifest.get("days", {})
    if not days:
        print("清单是空的：先拉几天再 --verify")
        return 1
    for day in sorted(days):
        info = days[day]
        for tinfo in info.get("tables", []):
            path = os.path.join(MIRROR, day, tinfo["path"])
            if not os.path.exists(path):
                print("[FAIL] %s/%s 文件缺失" % (day, tinfo["path"]))
                bad += 1
                continue
            con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"),
                                  uri=True)
            try:
                n = con.execute("SELECT COUNT(*) FROM %s"
                                % tinfo["table"]).fetchone()[0]
            finally:
                con.close()
            if n != tinfo["rows"]:
                print("[FAIL] %s/%s 行数 %d != 清单 %d"
                      % (day, tinfo["table"], n, tinfo["rows"]))
                bad += 1
        print("[ok] %s %d 张表" % (day, len(info.get("tables", []))))
    print("verify: %s" % ("PASS" if not bad else "%d 个问题" % bad))
    return 0 if not bad else 1


# ---------------------------------------------------------------- main

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="按天把生产数据拉回本地（离线可用）")
    ap.add_argument("--day", action="append", default=[],
                    help="YYYY-MM-DD，可重复；也接受 A..B 区间")
    ap.add_argument("--from", dest="frm", default="")
    ap.add_argument("--to", dest="to", default="")
    ap.add_argument("--dest", default=MIRROR)
    ap.add_argument("--kbar-db", default="", help="本地已同步的 kbar.db")
    ap.add_argument("--market-db", default="", help="本地已同步的 market_range.db")
    ap.add_argument("--pending-db", default="")
    ap.add_argument("--trade-db", default="")
    ap.add_argument("--account-db", default="")
    ap.add_argument("--remote", action="store_true", help="经 ssh 从生产拉取")
    ap.add_argument("--tunnel", action="store_true", help="自动起 tools/tcp_tunnel.py")
    ap.add_argument("--key", default=DEFAULT_KEY)
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--force", action="store_true", help="已有的日子也重拉")
    ap.add_argument("--strict", action="store_true",
                    help="缺表/缺时间列直接失败（默认逐表跳过并告警）")
    ap.add_argument("--verify", action="store_true", help="离线核对清单与文件")
    a = ap.parse_args(argv)

    os.makedirs(a.dest, exist_ok=True)
    manifest = load_manifest()

    if a.verify:
        return verify_offline(manifest)

    days: List[str] = []
    if a.frm and a.to:
        days = day_list(a.frm, a.to)
    for d in a.day:
        if ".." in d:
            s, e = d.split("..")
            days.extend(day_list(s, e))
        else:
            days.append(d)
    if not days:
        print("需要 --from/--to 或 --day（或 --verify）")
        return 2

    src: Dict[str, str] = {}
    for rel, val in (("data/kbar.db", a.kbar_db),
                     ("data/market_range.db", a.market_db),
                     ("data/market_pending.db", a.pending_db),
                     ("data/market_trade.db", a.trade_db),
                     ("data/account.db", a.account_db)):
        if val:
            src[rel] = val
    if not a.remote and not src:
        print("本地源模式需要至少一个 --*-db；要么用 --remote")
        return 2

    tmp_dir = os.path.join(a.dest, "_tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    tun = None
    bad = 0
    try:
        rm = None
        if a.remote:
            if a.tunnel:
                tun = start_tunnel(a.port)
            rm = Remote(a.key, a.port)
            rm.up(os.path.join(ROOT, "tools", "pull_extract.py"),
                  "/tmp/_pull_extract.py")
            print("extractor 已上传，开始按天拉取")
        for day in days:
            dest_dir = os.path.join(a.dest, day)
            already = os.path.isdir(dest_dir) and os.listdir(dest_dir)
            if already and not a.force and day in manifest.get("days", {}):
                print("[skip] %s 已拉过（--force 重拉）" % day)
                continue
            try:
                if rm is not None:
                    res = pull_day_remote(rm, day, a.dest, tmp_dir,
                                          strict=a.strict)
                else:
                    res = pull_day(src, a.dest, day, strict=a.strict)
            except Exception as e:               # noqa: BLE001
                print("[FAIL] %s: %s" % (day, e))
                bad += 1
                continue
            ok = [r for r in res if "rows" in r]
            sk = [r for r in res if "skipped" in r]
            for r in ok:
                print("[ok]   %-24s %6d 行  ts %s..%s"
                      % (r["table"], r["rows"], r["min_ts"], r["max_ts"]))
            for r in sk:
                # ★ 缺表要**喊出来**：静默少一张表现场看不出来，等到离线做
                #   分析才发现「那天数据不全」，代价大得多。
                print("[warn] %-24s 缺表未拉：%s" % (r["table"], r["skipped"]))
            if not ok:
                print("[FAIL] %s: 一张表都没接到" % day)
                bad += 1
                continue
            manifest.setdefault("days", {})[day] = {
                "tables": ok,
                # 记下这天缺了哪些表：以后补拉时要能看出「是空的还是没拉」。
                "skipped": [r["table"] for r in sk],
                "pulled_at": int(time.time()),
                "lo": day_bounds(day)[0], "hi": day_bounds(day)[1],
            }
            save_manifest(manifest)
            print("[%s] 完成 %d 张表 / %d 行"
                  % (day, len(ok), sum(r["rows"] for r in ok)))
        if rm is not None:
            rm.ssh("rm -f /tmp/_pull_extract.py /tmp/_pull_spec_*.json", check=False)
    finally:
        if tun is not None:
            tun.kill()
            print("隧道已关闭")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
