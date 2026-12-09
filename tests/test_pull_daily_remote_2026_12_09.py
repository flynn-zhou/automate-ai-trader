# -*- coding: utf-8 -*-
"""T204 远端路径与清单的回归（本地路径已有 test_pull_daily_2026_12_09.py）。

为什么单独一个文件：远端路径的真实现（ssh 抽取 + scp 回传）无法在 CI 里跑，
但它有两条最容易坏的接缝，可以用替身钉住：
  ① 快照片里的表必须原样并入镜像（合并逻辑与本地源是同一份）；
  ② 临时快照片必须删干净 —— 它可能几十 MB，留在 data/prod_mirror 里越攒越多。

另外钉住清单：--verify 的意义是「离线也能自查这批数据完不完整」，
所以清单写下去之后必须能被 verify_offline 原样读回来。
"""
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import pull_daily as PD                                  # noqa: E402

LO, HI = PD.day_bounds("2026-12-08")


class _Res(object):
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class _FakeRemote(object):
    """替身：down() 时"造出"服务器本该回传的快照片。"""

    def __init__(self, tables=("kbar_evolution",), rows=None):
        self.calls = []
        self.tables = tables
        self.rows = rows if rows is not None else [(LO, "BTC"), (HI - 1, "BTC")]

    def up(self, local, remote):
        self.calls.append(("up", os.path.basename(local), remote))
        assert os.path.exists(local), "上传的东西必须先存在：%s" % local

    def ssh(self, cmd, check=True):
        self.calls.append(("ssh", cmd.split(".py")[0][-30:]))
        return _Res()

    def down(self, remote, local):
        self.calls.append(("down", remote, os.path.basename(local)))
        con = sqlite3.connect(local)
        for t in self.tables:
            con.execute('CREATE TABLE "%s" (ts INTEGER, symbol TEXT)' % t)
            con.executemany('INSERT INTO "%s" VALUES (?,?)' % t, self.rows)
        con.commit()
        con.close()


def test_远端快照片能并进镜像且用完就删(tmp_path):
    rm = _FakeRemote()
    tmp = str(tmp_path / "tmp")
    os.makedirs(tmp)
    res = PD.pull_day_remote(rm, "2026-12-08", str(tmp_path / "mirror"), tmp)

    got = [r for r in res if r["table"] == "kbar_evolution"][0]
    assert got["rows"] == 2, "快照片里的两行必须原样进来：%r" % (got,)
    assert got["min_ts"] == LO and got["max_ts"] == HI - 1
    # 镜像文件确实落到按天的目录里
    assert os.path.exists(os.path.join(str(tmp_path / "mirror"), "2026-12-08",
                                      "kbar_evolution.db"))
    # 接缝：必须真的调过远端抽取与回传
    kinds = [c[0] for c in rm.calls]
    assert "up" in kinds and "down" in kinds
    assert any("ssh" == k for k in kinds)
    # 临时快照片不许留在临时目录里
    leftovers = [f for f in os.listdir(tmp) if f.endswith(".db")]
    assert leftovers == [], "快照片没删：%r" % (leftovers,)


def test_远端抽取有缺表告警时不整片失败(tmp_path):
    """生产上真遇到过：某段时间 kbar_evolution 不在库里。

    那时抽取器 rc!=0（它会把缺表报出来），但快照片里有别的表 ——
    这种情况不许整片丢弃，否则一次缺表就让当天的数据全拉不到。
    """
    class _Rm(_FakeRemote):
        def ssh(self, cmd, check=True):
            self.calls.append(("ssh", "warn"))
            # 快照片照写（模拟"其它表抽到了"），但 rc=1 且有输出
            return _Res(1, '{"done": true, "errors": ["kbar.db.x: table missing"]}')

    rm = _Rm(tables=("kbar_shape",), rows=[(LO + 1, "BTC")])
    tmp = str(tmp_path / "tmp")
    os.makedirs(tmp)
    res = PD.pull_day_remote(rm, "2026-12-08", str(tmp_path / "mirror"), tmp)
    ok = [r for r in res if "rows" in r]
    assert ok and ok[0]["table"] == "kbar_shape", "有 rc=1 但快照片有效时必须继续"


def test_清单写下去之后离线自校验能读回来(tmp_path, monkeypatch):
    monkeypatch.setattr(PD, "MIRROR", str(tmp_path / "mirror"))
    monkeypatch.setattr(PD, "MANIFEST", str(tmp_path / "mirror" / "_m.json"))
    os.makedirs(str(tmp_path / "mirror"))
    # 先造一天的真实镜像
    src = str(tmp_path / "k.db")
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE kbar_evolution (ts INTEGER, symbol TEXT, close REAL)")
    con.executemany("INSERT INTO kbar_evolution VALUES (?,?,?)",
                    [(LO + 1, "BTC", 1.0)])
    con.commit()
    con.close()
    res = PD.pull_day({"data/kbar.db": src}, str(tmp_path / "mirror"), "2026-12-08")
    ok = [r for r in res if "rows" in r]
    PD.save_manifest({"days": {"2026-12-08": {"tables": ok, "skipped": []}}})
    assert PD.verify_offline(PD.load_manifest()) == 0, "清单与文件应一致"


def test_清单里行数被改坏时离线自校验必须报红(tmp_path, monkeypatch):
    monkeypatch.setattr(PD, "MIRROR", str(tmp_path / "mirror"))
    monkeypatch.setattr(PD, "MANIFEST", str(tmp_path / "mirror" / "_m.json"))
    os.makedirs(str(tmp_path / "mirror"))
    src = str(tmp_path / "k.db")
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE kbar_evolution (ts INTEGER, symbol TEXT, close REAL)")
    con.execute("INSERT INTO kbar_evolution VALUES (?,?,?)", (LO + 1, "BTC", 1.0))
    con.commit()
    con.close()
    res = PD.pull_day({"data/kbar.db": src}, str(tmp_path / "mirror"), "2026-12-08")
    ok = [r for r in res if "rows" in r]
    bad = [dict(r) for r in ok]
    bad[0]["rows"] += 5                       # 篡改清单
    PD.save_manifest({"days": {"2026-12-08": {"tables": bad, "skipped": []}}})
    assert PD.verify_offline(PD.load_manifest()) == 1, "对不上必须报红，不许静默"


def test_日期区间是纯日期算术不受时区影响():
    assert PD.day_list("2026-12-07", "2026-12-09") == [
        "2026-12-07", "2026-12-08", "2026-12-09"]
    assert PD.day_list("2026-02-28", "2026-03-01") == [
        "2026-02-28", "2026-03-01"], "跨月/闰年边界不能丢天"
