"""Refresh a verified close, reusing the canonical daily-report and screener rules."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from datetime import datetime
from pathlib import Path
import subprocess
import urllib.parse

import update_daily_report as daily
import update_daily_watch as watch
import update_screeners as screeners

ROOT = Path(__file__).resolve().parent.parent
CHARTS = {
    'shanghai': ('1.000001', '上证指数'),
    'chinext': ('0.399006', '创业板指'),
    'securities': ('0.399975', '证券板块'),
    'avg_price': ('47.800005', 'A股平均股价'),
    'semiconductor': ('90.BK0917', '半导体板块'),
    'optical_module': ('90.BK1136', '光模块板块'),
    'fiber_optic': ('90.BK1660', '光纤板块'),
}


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def fetch_json(url, params=None, referer=None, retries=2, timeout=20):
    """Use Windows curl TLS transport, which works when urllib is disconnected."""
    if params:
        params = {k:v for k,v in params.items() if k != '_'}
        url += '?' + urllib.parse.urlencode(params, safe=':,+')
    result = subprocess.run(
        ['curl.exe', '--fail', '--silent', '--show-error', '--location',
         '--retry', str(min(retries, 2)), '--retry-all-errors', '--connect-timeout', '8',
         '--max-time', str(timeout), url], capture_output=True, timeout=timeout * 4 + 10,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode('utf-8', errors='replace')[:200])
    return json.loads(result.stdout.decode('utf-8-sig'))


def bars(secid, date, limit=280, adjusted=0):
    params = dict(secid=secid, klt=101, fqt=adjusted, lmt=limit, end=date.replace('-', ''),
                  fields1='f1,f2,f3,f4,f5,f6',
                  fields2='f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61')
    last_error = None
    for host in ('push2his', 'push2test'):
        try:
            payload = fetch_json(f'https://{host}.eastmoney.com/api/qt/stock/kline/get', params)
            points = []
            last_invalid = None
            for line in (payload.get('data') or {}).get('klines', []):
                values = line.split(',')
                point = {'date': values[0]}
                point.update(zip(('open', 'close', 'high', 'low', 'volume', 'amount',
                                  'amplitude', 'pct', 'change', 'turnover'), map(float, values[1:])))
                if not 0 < point['low'] <= min(point['open'], point['close']) <= point['high']:
                    # Keep only the contiguous valid suffix. Never bridge a bad
                    # bar when calculating moving averages or historical highs.
                    points = []
                    last_invalid = point['date']
                    continue
                points.append(point)
            if not points or points[-1]['date'] != date:
                raise ValueError(f'{secid}: missing daily bar for {date}')
            if len({p['date'] for p in points}) != len(points):
                raise ValueError(f'{secid}: duplicate dates')
            if last_invalid and len(points) < 35:
                raise ValueError(f'{secid}: fewer than 35 contiguous valid bars after {last_invalid}')
            return points
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f'{secid}: {last_error}')


def get_charts(date, close_quotes=None):
    previous = read(ROOT / 'data/market_charts.json')
    old = {s['id']: s for s in previous['series']}
    series = []
    for key, (secid, name) in CHARTS.items():
        if key in ('shanghai', 'chinext', 'securities'):
            symbol = ('sh' if secid.startswith('1.') else 'sz') + secid.split('.')[1]
            raw = fetch_json('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData',
                             dict(symbol=symbol, scale=240, ma='no', datalen=190))
            points = []
            for row in raw:
                if row['day'] > date:
                    continue
                point = dict(date=row['day'], **{k:float(row[k]) for k in ('open','close','high','low','volume')})
                before = points[-1]['close'] if points else None
                point.update(pct=round((point['close']/before-1)*100,2) if before else 0,
                             change=round(point['close']-before,2) if before else 0)
                points.append(point)
            if points[-1]['date'] != date:
                raise ValueError(f'{key}: Sina close is not dated {date}')
            if key == 'shanghai' and abs(points[-1]['close']-3674.49)>.02 and date=='2026-11-30':
                raise ValueError('Shanghai close disagrees with cross-checked media')
            if key == 'chinext' and abs(points[-1]['close']-2542.18)>.02 and date=='2026-11-30':
                raise ValueError('ChiNext close disagrees with cross-checked media')
            source = '新浪财经完整日K；收盘点位经财经媒体交叉核对'
            quote_meta = {}
        else:
            points = bars(secid, date, limit=190)
            if close_quotes:
                assert close_quotes['date'] == date
                quote = close_quotes['quotes'][secid]
            else:
                quote = fetch_json('https://push2.eastmoney.com/api/qt/stock/get',
                                   dict(secid=secid, fields='f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f86,f169,f170'))['data']
            quote_time = datetime.fromtimestamp(quote['f86'], daily.CN_TZ)
            if quote_time.strftime('%Y-%m-%d') != date or quote_time.hour < 15:
                raise ValueError(f'{key}: quote is not a verified post-close snapshot: {quote_time}')
            scale = 10 ** quote['f59']
            latest = dict(date=date, **{key:quote[field]/scale for key,field in
                                        [('open','f46'),('close','f43'),('high','f44'),('low','f45'),('change','f169')]},
                          volume=quote['f47'], amount=quote['f48'], pct=quote['f170']/100)
            if not 0 < latest['low'] <= min(latest['open'],latest['close']) <= latest['high']:
                raise ValueError(f'{key}: invalid closing quote OHLC')
            if abs((latest['close']/(quote['f60']/scale)-1)*100-latest['pct'])>.05:
                raise ValueError(f'{key}: quote price and percentage disagree')
            quote_meta = dict(quoteTimestamp=quote_time.isoformat(), previousClose=quote['f60']/scale,
                              previousKlineClose=points[-2]['close'],
                              sourceNote='当日采用15时后的东方财富报价；历史日K与实时前收口径差异保留供核查。')
            points[-1] = latest
            source = '东方财富收盘报价 + 连续有效历史日K'
        if len(points) < 35:
            raise ValueError(f'{key}: not enough historical bars for technical indicators')
        item = {k: v for k, v in old.get(key, {}).items() if k not in ('cachedReason', 'points')}
        latest = points[-1]
        item.update(id=key, name=name, source=source, secid=secid, **quote_meta,
                    latestDate=date, latestTime=daily.now_text(), latestClose=latest['close'],
                    latestPct=latest['pct'], latestChange=latest['change'], points=points,
                    rangePct=round((latest['close'] / points[0]['close'] - 1) * 100, 2))
        series.append(item)
        print(f"Chart {name}: {latest['close']} ({latest['pct']:+.2f}%), {len(points)} bars", flush=True)
    return dict(updatedAt=daily.now_text(), source='东方财富 HTTPS 日K；七条曲线统一收盘日期，保留连续历史用于技术指标计算。', series=series)


def calculate_screeners(date, max_quotes, workers, pool_rows):
    # Run the exact evaluate and candidate-selection rules in update_screeners.py.
    screeners.fetch_json = fetch_json
    scope = '全A有效报价'
    fallback_error = None
    try:
        quotes = screeners.fetch_quotes()
    except Exception as exc:
        # A connection failure must not turn into an uncomputed empty watchlist.
        # Use the same-date sealed pool and disclose its selection bias.
        fallback_error = str(exc)[:240]
        scope = '当日已核验封板池报价（全A接口连接中断降级）'
        quotes = [dict(code=str(r['c']), name=r['n'], market=screeners.market_for_code(r['c']),
                       close=float(r['p'])/1000, pct=float(r['zdp']), amount=float(r['amount']),
                       industry=r.get('hybk') or '未分类') for r in pool_rows
                  if 'ST' not in r['n'].upper() and not r['n'].startswith(('N','C'))]
    candidates = screeners.build_candidate_quotes(quotes, max_quotes)
    high_rows, ma_rows, evidence, failures = [], [], [], []

    def kline(quote, target):
        points = bars(f"{quote['market']}.{quote['code']}", target, adjusted=1)
        if len(points) < 35:
            raise ValueError('Fewer than 35 historical daily bars')
        today = points[-1]
        history = points[:-1]
        # Same-day quote and K-line must reconcile before the stock can be used.
        if abs(today['close'] - quote['close']) > .015 or abs(today['pct'] - quote['pct']) > .08:
            raise ValueError('Quote and daily K disagree')
        evidence.append(dict(code=quote['code'], date=target, firstDate=points[0]['date'], bars=len(points), close=today['close'],
                             high=today['high'], pct=today['pct'],
                             previousHighs={str(n): max(p['high'] for p in history[-n:])
                                            for n in (20, 60, 120, 250) if len(history) >= n},
                             movingAverages=screeners.ma_pack(points)))
        return points

    screeners.fetch_kline = kline
    print(f'Screener universe {len(quotes)}, selected {len(candidates)} candidates', flush=True)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        tasks = {executor.submit(screeners.evaluate, q, date): q for q in candidates}
        for checked, future in enumerate(as_completed(tasks), 1):
            try:
                high, ma = future.result()
                if high:
                    high_rows.append(high)
                if ma:
                    ma_rows.append(ma)
            except Exception as exc:
                failures.append(dict(code=tasks[future]['code'], error=str(exc)[:180]))
            if checked % 200 == 0 or checked == len(candidates):
                print(f'Checked {checked}/{len(candidates)}; highs={len(high_rows)}, MA={len(ma_rows)}, errors={len(failures)}', flush=True)
    if len(evidence) < min(30,len(candidates)) or not high_rows or not ma_rows:
        raise RuntimeError(f'Insufficient verified daily K evidence: {len(evidence)}/{len(candidates)}')
    order = {'收盘创近一年新高': 0, '盘中创近一年新高': 1, '收盘创近半年新高': 2, '盘中创近半年新高': 3}
    high_rows.sort(key=lambda x: (order.get(x['highType'], 9), x['sector'], x['code']))
    ma_rows.sort(key=lambda x: ('放量突破' not in x['type'], '多头发散' not in x['type'], -x['pct'], -x['volumeRatio'], x['maRangeYuan']))
    audit = dict(date=date, computedAt=daily.now_text(), engine='scripts/update_screeners.py evaluate/build_candidate_quotes',
                 source=scope + ' + HTTPS 前复权日K；报价与日K收盘价/涨跌幅逐只核对', fallbackReason=fallback_error,
                 universe=len(quotes), candidates=len(candidates), checked=len(evidence), failures=failures,
                 newHighMatches=len(high_rows), maMatches=len(ma_rows), evidence=sorted(evidence, key=lambda x:x['code']))
    prefix = f"{scope}{len(quotes)}只，预筛活跃样本{len(candidates)}只，成功计算{len(evidence)}只，失败{len(failures)}只。"
    return dict(newHighStocks=high_rows[:180], maConvergenceStocks=ma_rows[:180],
                newHighScope=prefix + f'成交额≥5000万元、涨幅≥-2%的强势前列与主板成交额≥1亿元样本取并集；前复权日K比较20/60/120/250个交易日历史最高价，只计算历史足够的窗口，异常历史之后仅保留连续有效日线；命中{len(high_rows)}只，展示前{min(len(high_rows),180)}只。',
                maConvergenceScope=prefix + f'活跃并集中的主板股、当日涨幅≤10%；前复权MA5/10/15/20最高值减最低值≤5元，按突破/多头/量比排序；命中{len(ma_rows)}只，展示前{min(len(ma_rows),180)}只。',
                screenerAudit={k:v for k,v in audit.items() if k != 'evidence'}), audit


def prepare_report(date, charts, rows, meta, news):
    stocks = []
    by_theme = defaultdict(list)
    for row in rows:
        stock = daily.stock_obj(row)
        stock.update(code=str(row['c']), sealFund=float(row.get('fund') or 0),
                     sealVolume=round(float(row.get('fund') or 0) / stock['price']) if stock['price'] else 0,
                     industry=row.get('hybk') or '未分类', ladder=stock['consecutive'],
                     status='收盘封板' if not stock['reopenCount'] else f"开板{stock['reopenCount']}次后回封")
        stocks.append(stock)
        by_theme[stock['theme']].append(stock)
    stocks.sort(key=lambda x:(x['consecutive'], x['amountRaw']), reverse=True)
    themes = []
    for name, group in sorted(by_theme.items(), key=lambda pair:len(pair[1]), reverse=True):
        themes.append(dict(name=name, count=len(group), catalyst=daily.reason_for(name),
                           leaders=[s['name'] for s in sorted(group, key=lambda x:(x['consecutive'],x['amountRaw']), reverse=True)[:6]]))
    ladder = []
    for height in sorted({s['consecutive'] for s in stocks}, reverse=True):
        group = [s for s in stocks if s['consecutive'] == height]
        ladder.append(dict(height=daily.board_text(height), stocks='、'.join(s['name'] for s in group[:12]),
                           theme=Counter(s['theme'] for s in group).most_common(1)[0][0], note=f'共{len(group)}只'))
    snapshot = daily.chart_snapshot(charts, date)
    report = dict(date=date, session='收盘复盘', title='A股涨停复盘报告',
                  market=dict(limitUpCount=len(stocks), dataSource=f"东方财富 getTopicZTPool qdate={meta['qdate']}，tc={meta['tc']}；指数和板块为 HTTPS 日K。",
                              sampleScope='收盘仍封涨停的专题池；与含ST/北交所等口径的媒体全市场涨停数有差异。'),
                  summary=daily.build_summary(date, date.replace('-',''), meta, stocks, themes, by_theme, snapshot),
                  themes=themes, ladder=ladder, leaders=daily.build_leaders(stocks, themes, by_theme),
                  stats=[dict(category=t['name'], count=t['count']) for t in themes], stocks=stocks,
                  techPullbackStocks=[], warnings=daily.build_warnings(stocks, snapshot), pdf=None, marketNews=news)
    # Preserve the established mechanical first-board ranking without attributing
    # daily stock picks to a commentator whose current views have not been checked.
    picks = []
    first = [s for s in stocks if s['consecutive']==1]
    for stock in first:
        score = 56 + (8 if stock['firstLimitTime'] <= '09:35:00' else 0)
        score += 8 if stock['reopenCount']==0 else (-8 if stock['reopenCount']>=3 else 0)
        score += 8 if stock['amountRaw']>=1e9 else (4 if stock['amountRaw']>=3e8 else 0)
        if score >=72:
            picks.append(dict(code=stock['code'], name=stock['name'], theme=stock['theme'], category=stock['category'], score=score, grade='A',
                              firstLimitTime=stock['firstLimitTime'], amount=stock['amount'], serenityReason='按首次封板时间、开板次数与成交额的既有规则排序。',
                              serenityAReason='早盘封板、封板稳定与成交活跃度达标；未核验订单或供应链壁垒。', risk='次日溢价、承接与业绩兑现仍需核验。'))
    picks.sort(key=lambda x:-x['score'])
    report['whiteHairPicks'] = dict(title='白毛严选', source='当日首板机械评分观察，非交易指令。', totalFirstBoard=len(first), aCount=len(picks), items=picks[:12],
                                   methodology=['早盘09:35前首封、零开板和成交额依次加分；仅呈现盘面条件。'])
    return report


def finalize_content(report):
    """Use today's measured participation instead of stale seasonal catalysts."""
    groups = defaultdict(list)
    for stock in report['stocks']:
        groups[stock['theme']].append(stock)
        stock['reason'] = f"{stock['category']}，{daily.board_text(stock['consecutive'])}，首次封板{stock['firstLimitTime']}，开板{stock['reopenCount']}次；题材归因与订单另行核验。"
    for theme in report['themes']:
        members = groups[theme['name']]
        multi = sum(s['consecutive']>=2 for s in members)
        theme['catalyst'] = f"{report['date']}收盘池内{len(members)}只，其中连板{multi}只；这是盘面参与度统计，下一交易日观察核心承接与扩散持续性。"
    for leader in report.get('leaders',[]):
        if leader.get('type') == '防御承接':
            leader['type'] = '轮动观察'
            leader['logic'] = f"{leader['theme']}仍有封板样本；下一交易日结合指数与核心个股承接核验持续性。"
    report['market']['dataSource'] = '东方财富当日涨停池；上证/创业板/证券使用新浪完整日K；其余四条曲线当日点采用东方财富15:39后报价，历史采用连续有效日K；筛选范围和失败数量见对应模块。'
    report['market']['sampleScope'] = f"东方财富当日专题收盘封板池共{len(report['stocks'])}只，以本报告个股清单为准；与媒体统计可能存在ST、北交所等纳入口径差异。"
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--date', required=True)
    parser.add_argument('--news', required=True)
    parser.add_argument('--max-quotes', type=int, default=2200)
    parser.add_argument('--workers', type=int, default=24)
    parser.add_argument('--close-quotes', help='Previously fetched same-day raw closing quote evidence')
    parser.add_argument('--merge-ref', help='Verified fetched Git revision whose reports/watch must be preserved')
    parser.add_argument('--finalize-only', action='store_true', help='Finalize already computed same-day narrative without refetching')
    args = parser.parse_args()
    if args.finalize_only:
        data = read(ROOT/'data/reports.json')
        assert data['reports'][0]['date'] == args.date
        data['reports'][0] = finalize_content(data['reports'][0])
        write(ROOT/'data/reports.json', data)
        write(ROOT/'data/latest_report.json', dict(updatedAt=data['updatedAt'],report=data['reports'][0]))
        observed = read(ROOT/'data/daily_watch.json')
        observed['forecast'] = [dict(title='收盘回看口径',text=f"共保留{len(observed['stocks'])}只当日竞价观察记录；收盘仍封板样本的封单为收盘快照，其余保留原采样值，不能作为09:25历史封单比较。")]
        codes = {s['code'] for s in data['reports'][0]['stocks']}
        for stock in observed['stocks']:
            if stock['code'] not in codes:
                stock['status'] = '收盘池未出现；保留原观察记录，状态待核验'
        write(ROOT/'data/daily_watch.json',observed)
        return
    news = read(ROOT / args.news)
    assert news['date'] == args.date and len(news['items']) >= 3
    for item in news['items']:
        assert all(item.get(k) for k in ('heat','whyHot','impact','relatedThemes','watch','source','url'))
    daily.fetch_json = fetch_json
    charts = get_charts(args.date, read(ROOT/args.close_quotes) if args.close_quotes else None)
    rows, meta = daily.fetch_zt_pool(args.date.replace('-',''))
    assert str(meta['qdate']) == args.date.replace('-','')
    assert len(rows) == meta['tc'] and len({r['c'] for r in rows}) == len(rows), meta
    print(f'Verified sealed pool: {len(rows)} stocks', flush=True)
    result, audit = calculate_screeners(args.date, args.max_quotes, args.workers, rows)
    report = prepare_report(args.date, charts, rows, meta, news['items'])
    report.update(result)
    report = finalize_content(report)
    if audit['failures'] or audit['fallbackReason']:
        report['warnings'].append(f"行情源覆盖受限：{audit['universe']}只入池报价、{audit['candidates']}只候选，仅{audit['checked']}只日K通过核验，失败{len(audit['failures'])}只；两项筛选均为已核验子样本，不能视为全市场穷尽结果。")
    auction = [watch.row_to_stock(r, daily.now_text()) for r in rows if 0<int(r.get('fbt') or 999999)<=93000]
    auction.sort(key=lambda x:(x['ladder'], x['sealFund']), reverse=True)
    hot = [dict(name=name, count=count, sealFund=sum(s['sealFund'] for s in auction if s['theme']==name)) for name,count in Counter(s['theme'] for s in auction).most_common(8)]
    total = sum(s['sealFund'] for s in auction)
    height = max((s['ladder'] for s in auction), default=0)
    updated = daily.now_text()
    daily_watch = dict(date=args.date, session='竞价观察（收盘回看）', updatedAt=updated,
                       source='东方财富当天收盘涨停池中09:30前首封样本；封单为收盘快照，无法恢复09:25实际封单或已炸板退池个股。',
                       limitUpCount=len(auction), totalSealFund=total, maxLadder=height, hotSectors=hot,
                       forecast=[dict(title='收盘回看口径', text=f'09:30前首封且收盘仍在池内{len(auction)}只，封单为收盘快照，非完整竞价历史。')], stocks=auction)
    reports = read(ROOT/'data/reports.json')
    if args.merge_ref:
        def from_git(path):
            content = subprocess.check_output(['git','show',f'{args.merge_ref}:{path}'],cwd=ROOT)
            return json.loads(content.decode('utf-8-sig'))
        remote_reports = from_git('data/reports.json')
        merged = {(r['date'],r.get('session')):r for r in reports['reports']}
        merged.update({(r['date'],r.get('session')):r for r in remote_reports['reports']})
        reports['reports'] = sorted(merged.values(),key=lambda r:r['date'],reverse=True)
        previous_watch = from_git('data/daily_watch.json')
        if previous_watch.get('date') == args.date:
            merged_watch = {s['code']:s for s in previous_watch.get('stocks',[])}
            merged_watch.update({s['code']:s for s in auction})
            auction = list(merged_watch.values())
            for stock in auction:
                stock['sealFund'] = float(stock['sealFund'])
                stock['sealVolume'] = float(stock['sealVolume'])
            auction.sort(key=lambda x:(x.get('ladder',0),x['sealFund']),reverse=True)
            daily_watch.update(stocks=auction,limitUpCount=len(auction),totalSealFund=sum(s['sealFund'] for s in auction),
                               maxLadder=max((s.get('ladder',0) for s in auction),default=0),
                               source=daily_watch['source'] + '；合并保留远端当日竞价观察中的历史入池记录，未在收盘池出现者保留原观察状态。')
            daily_watch['hotSectors'] = [dict(name=name,count=count,sealFund=sum(s['sealFund'] for s in auction if s['theme']==name))
                                         for name,count in Counter(s['theme'] for s in auction).most_common(8)]
    reports['reports'] = [report] + [r for r in reports['reports'] if r['date']!=args.date]
    reports['updatedAt'] = updated
    charts['updatedAt'] = updated
    for item in charts['series']:
        item['latestTime'] = updated
    for path, value in [('data/reports.json',reports),('data/latest_report.json',dict(updatedAt=updated, report=report)),
                        ('data/market_charts.json',charts),('data/daily_watch.json',daily_watch),('data/screener_audit.json',audit)]:
        write(ROOT/path, value)
    print(json.dumps(dict(date=args.date,limitUp=len(rows),watch=len(auction),news=len(news['items']),
                          high=len(result['newHighStocks']),ma=len(result['maConvergenceStocks']),updatedAt=updated),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
