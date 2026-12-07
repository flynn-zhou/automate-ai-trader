# -*- coding: utf-8 -*-
"""找出并修正 trades 里 exit_price_known 说谎的行（T162）。

## 什么叫「说谎」

这一列（0 = 价未知，1 = 真实成交价）在被加进来之前的设计是：
占位平仓（exit_price 抄一遍入场价、盈亏记 0）**应当**标成 0。
但它的默认值是 1，而 trade_close 的 UPDATE 又从来没写过这一列 ——
于是所有占位平仓都带着 1（「可信」）落库，真实亏损在统计里看起来像打平。

## 判据：只看数据本身，不看文案

真实成交价不可能是 0，也不可能是「没有任何成交依据的入场价副本」。
这里用**两条互相独立的硬证据**：

  ① exit_price 为空或 0                      → 必然不可信
  ② exit_price == entry_price 且 pnl_gross 恰好 0 → 高度可疑
     （真实成交价一字不差等于入场价、且盈亏恰好 0.0，概率极低；
      但这**只是候选**，所以本工具默认只报告，加 --apply 才改）

★ 为什么不拿 close_reason 里有没有「价未知」当判据：自由文本不能当判据。
  那正是 2026-12-04 把「这是占位价」从 note 改成独立列的原因。
  这里只在**报告**里显示 close_reason，方便人核对，不参与判断。
"""
import argparse
import os
import sqlite3
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='')
    ap.add_argument('--apply', action='store_true',
                    help='真的改库（默认只报告）')
    args = ap.parse_args(argv)

    path = args.db or ''
    if not path:
        print('必须给 --db（生产是 data/market_trade.db）')
        return 2
    if not os.path.exists(path):
        print('库不存在：%s' % path)
        return 2

    c = sqlite3.connect(path, timeout=20)
    try:
        cols = {r[1] for r in c.execute('PRAGMA table_info(trades)')}
        if 'exit_price_known' not in cols:
            print('这一列还不存在，先让程序跑一次迁移')
            return 2

        print('=' * 74)
        print('exit_price_known 说谎检查：%s' % path)
        print('=' * 74)

        # ① 硬错：价格为空/0 却标成已知 —— 这是确定无疑的谎，直接改。
        hard = c.execute(
            'select id, exit_price, entry_price, pnl_gross, close_reason'
            ' from trades where exit_price_known=1'
            '   and (exit_price is null or exit_price=0)').fetchall()
        print('① 价格为空/0 却标“已知”：%d 行（确定是谎，应当修正）' % len(hard))
        for r in hard[:20]:
            print('   id=%s exit=%s entry=%s pnl=%s  %s'
                  % (r[0], r[1], r[2], r[3], (r[4] or '')[:46]))

        # ② 可疑：exit 恰好等于 entry 且盈亏恰好 0 —— 多半是占位，但要人看。
        sus = c.execute(
            'select id, exit_price, entry_price, pnl_gross, pnl_net, close_reason'
            ' from trades where exit_price_known=1 and exit_price is not null'
            '   and exit_price=entry_price and abs(coalesce(pnl_gross,0))<1e-12'
            ' order by id').fetchall()
        print('')
        print('② exit 恰等于 entry 且盈亏恰为 0：%d 行（可疑，需人判断）' % len(sus))
        for r in sus[:20]:
            print('   id=%s exit=entry=%s pnl_net=%s  %s'
                  % (r[0], r[1], r[4], (r[5] or '')[:46]))

        if not args.apply:
            print('')
            print('（只报告，未改库。确认后用 --apply）')
            return 0

        n = 0
        for r in hard:
            c.execute('update trades set exit_price_known=0 where id=?', (r[0],))
            n += 1
        # 可疑行也一并归 0：宁可让统计少算，也不许把占位价当真价收下。
        for r in sus:
            c.execute('update trades set exit_price_known=0 where id=?', (r[0],))
            n += 1
        c.commit()
        left = c.execute('select count(*) from trades where exit_price_known=1'
                         ' and (exit_price is null or exit_price=0)').fetchone()[0]
        print('')
        print('已修正 %d 行；剩余「价格为空却标已知」%d 行' % (n, left))
        return 0 if left == 0 else 1
    finally:
        c.close()


if __name__ == '__main__':
    raise SystemExit(main())
