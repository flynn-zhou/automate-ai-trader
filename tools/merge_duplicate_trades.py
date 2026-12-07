# -*- coding: utf-8 -*-
"""合并 trades 里的重复记账行（T164，2026-12-07 用户裁决「该合就合」）。

## 背景

12-05 那笔空仓（交易所真实 0.026）在 trades 里被记了两行：

    id=93  entry_ts 13:50:15  qty=0.026
    id=94  entry_ts 14:00:15  qty=0.026

两行的 exit_ts / stop / target / pnl / mfe / mae 逐字相同。引擎把两行相加，
本地仓量就成了 0.052 —— 用户看到的「0.052 止盈单」、-2022 拒单、
guard_state 报「交易所比本地少 0.026」全是这一个错的下游。

T161 已经加了 fill_key 唯一索引，**将来**不会再重复；但这个库里的历史行
还在，而它会继续污染：
  · 任何按 trades 求和的仓量都多一倍
  · 任何按 trades 统计的盈亏都重复计入（这笔 -0.578635 被算了两次）

## 合并规则

同一组重复行（判定见下）保留**一条**，其余删除。保留谁：
  · 有 fill_key 的优先（那是交易所成交身份）
  · 其次 entry_ts 更早的 —— 更早的那个才是真实成交时刻，
    晚的那个是「重挂单/重启后被重新接管」留下的影子

## 重复的判定（两条独立证据，任一成立即为重复）

  ① fill_key 相同且非空        —— T161 之后的标准身份，确定无疑
  ② exit_ts 相同 且 qty 相同 且 entry_price 相同
     （且至少有一个 exit_ts 不为空）
     —— 这是 93/94 那种形态：同一笔真实成交被重复落账，
        出场时刻和出场价必然一模一样，因为它们是同一份成交回报。
     这条**只用于历史修复**，将来靠 ① 就够了。

★ 为什么 ② 不会误伤真两笔：同一毫秒、同价位、同数量平掉两笔独立的仓，
  在单策略单持的这套系统里不存在；而两组数据逐字相同（含 mfe/mae）
  在统计上只可能是同一份成交回报被记了两次。仍然：默认只报告。
"""
import argparse
import os
import sqlite3


def _groups(c):
    """返回 [(说明, [行 dict, ...]), ...]，每组是需要合并的重复。"""
    out = []
    seen = set()

    # ① fill_key 相同（T161 之后的身份）
    rows = c.execute(
        'select id, fill_key from trades'
        " where fill_key is not null and fill_key <> ''"
        ' group by fill_key having count(*) > 1').fetchall()
    for fk, in [(r[0],) for r in rows]:
        ids = [r[0] for r in c.execute(
            'select id from trades where fill_key=? order by id', (fk,))]
        out.append(('fill_key=%s' % fk, _load(c, ids)))
        seen.update(ids)

    # ② 历史形态：同 exit_ts + 同 qty + 同 entry_price
    rows = c.execute("""
        select exit_ts, qty, entry_price, group_concat(id)
        from trades
        where exit_ts is not null and exit_ts > 0
        group by exit_ts, qty, entry_price
        having count(*) > 1
    """).fetchall()
    for ets, qty, epx, ids_s in rows:
        ids = [int(x) for x in str(ids_s).split(',')]
        if set(ids) <= seen:
            continue          # 已经被 ① 收过
        out.append(('exit_ts=%s qty=%s entry=%.2f' % (ets, qty, epx),
                    _load(c, ids)))
    return out


def _load(c, ids):
    rows = []
    for i in ids:
        r = c.execute(
            'select id, side, qty, entry_ts, entry_price, exit_ts, exit_price,'
            ' pnl_net, mfe, mae, fill_key, close_reason from trades where id=?',
            (i,)).fetchone()
        if r:
            rows.append(dict(zip(
                ('id', 'side', 'qty', 'entry_ts', 'entry_price', 'exit_ts',
                 'exit_price', 'pnl_net', 'mfe', 'mae', 'fill_key',
                 'close_reason'), r)))
    return rows


def _keep(rows):
    """保留谁：有 fill_key 优先，其次 entry_ts 最早。"""
    with_key = [r for r in rows if r.get('fill_key')]
    pool = with_key or rows
    return min(pool, key=lambda r: (int(r.get('entry_ts') or 0), int(r['id'])))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='')
    ap.add_argument('--apply', action='store_true')
    args = ap.parse_args(argv)
    if not args.db or not os.path.exists(args.db):
        print('必须给 --db，且文件要存在')
        return 2

    c = sqlite3.connect(args.db, timeout=20)
    try:
        groups = _groups(c)
        print('=' * 76)
        print('trades 重复记账：%s' % args.db)
        print('=' * 76)
        if not groups:
            print('没有发现重复行。')
            return 0
        total_del = 0
        for why, rows in groups:
            keep = _keep(rows)
            drop = [r for r in rows if r['id'] != keep['id']]
            print('')
            print('组 %s' % why)
            print('  保留 id=%s  entry_ts=%s  pnl_net=%s  qty=%s'
                  % (keep['id'], keep['entry_ts'], keep['pnl_net'], keep['qty']))
            for r in drop:
                print('  删除 id=%s  entry_ts=%s  pnl_net=%s  qty=%s'
                      % (r['id'], r['entry_ts'], r['pnl_net'], r['qty']))
            total_del += len(drop)
        print('')
        print('合计要删 %d 行' % total_del)

        if not args.apply:
            print('（只报告，未改库。确认后用 --apply）')
            return 0

        n = 0
        for why, rows in groups:
            keep = _keep(rows)
            for r in rows:
                if r['id'] == keep['id']:
                    continue
                c.execute('delete from trades where id=?', (r['id'],))
                n += 1
        c.commit()
        left = len(_groups(c))
        print('已删除 %d 行；剩余重复组 %d' % (n, left))
        return 0 if left == 0 else 1
    finally:
        c.close()


if __name__ == '__main__':
    raise SystemExit(main())
