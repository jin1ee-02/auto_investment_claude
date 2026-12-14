"""Local web app: python -m hedge.server  ->  http://127.0.0.1:8765

Bound to localhost only. State-changing requests must be JSON sent from the app's own
origin, so another website open in the same browser cannot trigger a refresh or an order.
"""
import datetime as dt
import math
import threading
import time
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import analysis, analysts, config, db, funds_seed, lineage, quality, research, sources, toss, trading

app = FastAPI(title='Hedge Insight', docs_url=None, redoc_url=None, openapi_url=None)
AUTO_REFRESH_HOURS = 12


@app.middleware('http')
async def local_only(request: Request, call_next):
    host = (request.headers.get('host') or '').split(':')[0]
    if host not in ('127.0.0.1', 'localhost'):
        return JSONResponse({'detail': 'forbidden host'}, status_code=403)
    if request.method not in ('GET', 'HEAD'):
        origin = request.headers.get('origin')
        if origin and origin.split('://')[-1].split(':')[0] not in ('127.0.0.1', 'localhost'):
            return JSONResponse({'detail': 'forbidden origin'}, status_code=403)
        if 'application/json' not in (request.headers.get('content-type') or ''):
            return JSONResponse({'detail': 'JSON 요청만 허용됩니다'}, status_code=415)
    response = await call_next(request)
    if not request.url.path.startswith('/vendor/'):
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.exception_handler(trading.TradeError)
async def trade_error(_request, exc):
    return JSONResponse({'detail': str(exc)}, status_code=400)


@app.exception_handler(toss.BrokerError)
async def broker_error(_request, exc):
    return JSONResponse({'detail': str(exc)}, status_code=502)


# ───────────────────────────── refresh job ─────────────────────────────

_refresh = {'running': False, 'done': 0, 'total': 0, 'current': '', 'errors': [], 'finishedAt': None, 'newPeriods': []}
_refresh_lock = threading.Lock()


def start_refresh(ciks=None, force=False):
    with _refresh_lock:
        if _refresh['running']:
            return False
        funds = db.rows('SELECT cik,name FROM funds ORDER BY featured DESC, name')
        if ciks:
            funds = [f for f in funds if f['cik'] in set(ciks)]
        _refresh.update(running=True, done=0, total=len(funds), current='', errors=[], newPeriods=[])
    threading.Thread(target=_refresh_worker, args=(funds, force), daemon=True).start()
    return True


def _refresh_worker(funds, force):
    before = set(analysis.periods())
    run_id = quality.start_run('refresh')
    try:
        for fund in funds:
            _refresh['current'] = fund['name']
            try:
                # Clear cached analysis only when something was stored: a routine refresh that finds
                # nothing new must not make every page recompute from scratch while it runs.
                if sources.refresh_fund(fund['cik'], force=force, run_id=run_id)[1]:
                    analysis.invalidate()
            except sources.SourceError as exc:
                _refresh['errors'].append({'cik': fund['cik'], 'name': fund['name'], 'error': str(exc)})
            except Exception as exc:
                _refresh['errors'].append({'cik': fund['cik'], 'name': fund['name'], 'error': f'{type(exc).__name__}: {exc}'})
            _refresh['done'] += 1
    finally:
        db.kv_set('last_refresh', time.time())
        try:
            quality.audit_all(run_id)
        finally:
            quality.finish_run(run_id, funds=len(funds), failed=len(_refresh['errors']))
        warm()
        _refresh.update(running=False, current='', finishedAt=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                        newPeriods=sorted(set(analysis.periods()) - before))
        start_backfill()


# ───────────────────────────── long-history backfill ─────────────────────────────
# Cost basis needs every quarter since a position was opened, not only the recent ones. Each fund's
# older 13F tables are fetched once; later quarters arrive through the normal refresh. Then splits
# are confirmed from market data wherever an implied price jumped (new jumps only, after the first run).

_backfill = {'running': False, 'done': 0, 'total': 0, 'current': '', 'added': 0, 'splitsChecked': 0, 'errors': []}
_backfill_lock = threading.Lock()


def start_backfill():
    with _backfill_lock:
        if _backfill['running']:
            return False
        funds = [f for f in db.rows('SELECT cik,name FROM funds ORDER BY featured DESC, name')
                 if not db.kv_get(f"history_done:{f['cik']}")]
        _backfill.update(running=True, done=0, total=len(funds), current='', added=0, splitsChecked=0, errors=[])
    threading.Thread(target=_backfill_worker, args=(funds,), name='backfill', daemon=True).start()
    return True


def _backfill_worker(funds):
    splits_changed = True       # until the split lookup says it wrote nothing
    run_id = quality.start_run('backfill') if funds else None
    try:
        universe = sources.history_universe()
        known = {r['cusip']: r['ticker'] for r in db.rows('SELECT cusip, ticker FROM securities WHERE ticker IS NOT NULL')}
        for fund in funds:
            if not db.one('SELECT 1 FROM funds WHERE cik=?', (fund['cik'],)):
                _backfill['done'] += 1          # removed since this run started
                continue
            _backfill['current'] = fund['name']
            try:
                _backfill['added'] += sources.backfill_history(fund['cik'], universe, known)
                db.kv_set(f"history_done:{fund['cik']}", True)
            except Exception as exc:     # retried on the next run; the recent quarters still work meanwhile
                _backfill['errors'].append({'cik': fund['cik'], 'name': fund['name'], 'error': f'{type(exc).__name__}: {exc}'})
            _backfill['done'] += 1
            # Cost bases change with every fund's past (prices are pooled), so the cache is cleared
            # every few funds rather than after each one: pages stay fast while this runs.
            if _backfill['done'] % 5 == 0:
                analysis.invalidate(history_only=True)
        analysis.invalidate(history_only=True)
        _backfill['current'] = '주식 분할 확인 (Yahoo Finance)'
        try:
            _backfill['splitsChecked'] = sources.check_splits(
                progress=lambda i, n: _backfill.update(current=f'주식 분할 확인 (Yahoo Finance) {i}/{n}종목'))
            splits_changed = bool(_backfill['splitsChecked'])
        except Exception as exc:         # market data is a nicety: the 13F rule still covers splits
            _backfill['errors'].append({'cik': '', 'name': '주식 분할 확인', 'error': f'{type(exc).__name__}: {exc}'})
    finally:
        # New split records change prices everywhere; without any, only cost bases moved.
        analysis.invalidate(history_only=not splits_changed)
        if run_id:
            quality.finish_run(run_id, funds=len(funds), failed=sum(1 for e in _backfill['errors'] if e['cik']),
                               note=f"과거 분기 {_backfill['added']}개 · 분할 확인 {_backfill['splitsChecked']}종목")
        _backfill.update(running=False, current='')
        warm()


def _first_audit():
    """Databases made before the quality checks existed get an audit at startup, not at the next refresh."""
    run_id = quality.start_run('audit')
    try:
        quality.audit_all(run_id)
    finally:
        quality.finish_run(run_id)


def warm():
    threading.Thread(target=analysis.warm, name='warm', daemon=True).start()


def _scheduler():
    backfill_at = time.time()
    while True:
        last = db.kv_get('last_refresh') or 0
        if time.time() - last > AUTO_REFRESH_HOURS * 3600:
            start_refresh()                  # ends by starting the backfill
        elif time.time() - backfill_at > 3600:
            start_backfill()                 # finishes split lookups a rate limit cut short; quick when nothing is left
            backfill_at = time.time()
        time.sleep(600)


# ───────────────────────────── helpers ─────────────────────────────

def resolve_period(period):
    known = analysis.periods()
    if period and period in known:
        return period
    return analysis.default_period()


def fund_or_404(cik):
    fund = db.one('SELECT * FROM funds WHERE cik=?', (cik,))
    if not fund:
        raise HTTPException(404, '없는 기관입니다')
    return fund


def attach_research(items):
    """Give each item with a ticker the newest research job on it, for the badge next to it."""
    marks = research.latest_marks()
    for item in items:
        item['research'] = marks.get(item['ticker']) if item['ticker'] else None
    return items


def fresh_days():
    return int(trading.settings()['freshDays'])


def selection():
    known = {r['cik'] for r in db.rows('SELECT cik FROM funds')}
    return [c for c in (db.kv_get('selection') or []) if c in known]


# ───────────────────────────── API: status & funds ─────────────────────────────

@app.get('/api/status')
def status():
    known = analysis.periods()
    return {
        'periods': [{'period': p, 'label': sources.period_label(p)} for p in known],
        'defaultPeriod': analysis.default_period(),
        'source': sources.source_status(),
        'refresh': _refresh,
        'backfill': _backfill,
        'lastRefresh': db.kv_get('last_refresh'),
        'research': {k: v for k, v in config.research_config().items()},
        'toss': {'configured': config.toss_configured(), 'liveEnabled': config.live_enabled()},
        'selection': selection(),
    }


@app.get('/api/funds')
def list_funds(period: str | None = None):
    period = resolve_period(period)
    funds = [analysis.fund_summary(f['cik'], period) for f in db.rows('SELECT cik FROM funds ORDER BY featured DESC, name')]
    newest = max((f['latestPeriod'] for f in funds if f['latestPeriod']), default=None)
    return {'period': period, 'periodLabel': sources.period_label(period) if period else None, 'funds': funds,
            'newest': newest and {'period': newest, 'label': sources.period_label(newest),
                                  'filed': sum(1 for f in funds if f['latestPeriod'] == newest)}}


@app.get('/api/funds/search')
def search_funds(q: str):
    if len(q.strip()) < 2:
        return {'results': []}
    try:
        results = sources.INFO.search(q.strip())
    except Exception:
        raise HTTPException(502, '기관 검색에 실패했습니다')
    known = {r['cik'] for r in db.rows('SELECT cik FROM funds')}
    return {'results': [{**r, 'added': r['cik'] in known} for r in results[:12]]}


@app.post('/api/funds')
async def add_fund(request: Request):
    body = await request.json()
    cik = str(body.get('cik', '')).strip()
    if not cik.isdigit() or len(cik) > 10:
        raise HTTPException(400, 'CIK 는 숫자여야 합니다')
    cik = str(int(cik))
    if db.one('SELECT 1 FROM funds WHERE cik=?', (cik,)):
        raise HTTPException(409, '이미 추가된 기관입니다')
    try:
        periods, _changed = sources.refresh_fund(cik, create=True)     # verifies the CIK and stores its filings
    except sources.SourceError as exc:
        db.run('DELETE FROM funds WHERE cik=? AND last_refresh IS NULL', (cik,))
        raise HTTPException(404, f'13F 공시를 가져오지 못했습니다: {exc}')
    analysis.invalidate()
    start_backfill()
    return {'cik': cik, 'periods': periods}


@app.delete('/api/funds/{cik}')
def remove_fund(cik: str):
    with db.tx() as c:
        c.execute('DELETE FROM holdings WHERE cik=?', (cik,))
        c.execute('DELETE FROM filings WHERE cik=?', (cik,))
        c.execute('DELETE FROM funds WHERE cik=?', (cik,))
        c.execute('DELETE FROM history WHERE cik=?', (cik,))
        c.execute('DELETE FROM history_filings WHERE cik=?', (cik,))
        c.execute('DELETE FROM kv WHERE key=?', (f'history_done:{cik}',))
        lineage.forget_fund(c, cik)
        c.execute('DELETE FROM dq_results WHERE cik=?', (cik,))
    db.kv_set('selection', [c for c in (db.kv_get('selection') or []) if c != cik])
    analysis.invalidate()
    return {'ok': True}


@app.get('/api/funds/{cik}')
def fund_detail(cik: str, period: str | None = None, limit: int = 600):
    fund = fund_or_404(cik)
    available = [r['period'] for r in db.rows('SELECT period FROM filings WHERE cik=? ORDER BY period DESC', (cik,))]
    if not available:
        return {'fund': fund, 'periods': [], 'summary': None, 'positions': []}
    if period not in available:
        default = resolve_period(None)
        period = default if default in available else available[0]
    diff = analysis.fund_diff(cik, period, 1.0)
    positions = attach_research(diff['positions'])
    held = analysis.position_history(cik, period)
    for p in positions:
        p['hist'] = held['positions'].get(p['key']) if p['kind'] == '' else None
        if p['hist'] is None and p['kind'] == '' and p['action'] == 'exit':
            step = analysis.price_step(p['key'], period)
            p['hist'] = {'quarterPricePct': (step - 1) * 100 if step else None}
    ranked = sorted(positions, key=lambda p: -max(p['value'], p['prevValue']))
    return {'fund': fund, 'period': period, 'periodLabel': sources.period_label(period),
            'prevPeriodLabel': sources.period_label(diff['prevPeriod']), 'hasPrev': bool(diff['prevFiling']),
            'periods': [{'period': p, 'label': sources.period_label(p)} for p in available],
            'summary': analysis.fund_summary(cik, period), 'positions': ranked[:limit], 'totalPositions': len(positions),
            'history': analysis.fund_history(cik), 'histPeriods': [sources.period_label(p) for p in held['periods']]}


@app.get('/api/funds/{cik}/track/{key}')
def fund_track(cik: str, key: str, period: str | None = None):
    fund_or_404(cik)
    return analysis.position_track(cik, key, resolve_period(period))


@app.post('/api/refresh')
async def refresh(request: Request):
    body = await request.json()
    started = start_refresh(body.get('ciks'), bool(body.get('force')))
    return {'started': started, 'refresh': _refresh}


@app.put('/api/selection')
async def set_selection(request: Request):
    body = await request.json()
    ciks = [str(c) for c in body.get('ciks', []) if str(c).isdigit()]
    db.kv_set('selection', list(dict.fromkeys(ciks)))
    return {'selection': selection()}


# ───────────────────────────── API: consensus ─────────────────────────────

@app.get('/api/consensus')
def consensus(period: str | None = None, minWeight: float = 0.5, limit: int = 150):
    period = resolve_period(period)
    ciks = selection()
    min_weight = max(0.0, min(minWeight, 100.0)) if math.isfinite(minWeight) else 0.5
    if not period or not ciks:
        return {'period': period, 'funds': [], 'missing': [], 'buys': [], 'sells': [], 'minWeight': min_weight}
    result = analysis.consensus(ciks, period, min_weight)
    rows = attach_research(result.pop('rows'))
    for row in rows:
        row['researchable'] = research.is_us_ticker(row['ticker'])
    # How many funds, then how much of their books they moved: three funds each putting 8% to work beat three putting 0.6%.
    buys = sorted((r for r in rows if r['buyCount']), key=lambda r: (-r['buyCount'], -r['buyTradeWeight']))
    sells = sorted((r for r in rows if r['sellCount']), key=lambda r: (-r['sellCount'], r['sellTradeWeight']))
    return {**result, 'buys': buys[:limit], 'sells': sells[:limit], 'buyTotal': len(buys), 'sellTotal': len(sells)}


# ───────────────────────────── API: stocks ─────────────────────────────

@app.get('/api/search')
def search(q: str = ''):
    return analysis.search(q[:60], resolve_period(None))


STOCK_SORTS = {
    'holders': lambda r: (-r['holders'], -r['value']),
    'net': lambda r: (-(r['buyers'] - r['sellers']), -r['buyers'], -r['holders']),
    'new': lambda r: (-r['newCount'], -r['buyers'], -r['holders']),
    'exit': lambda r: (-r['exitCount'], -r['sellers'], -r['prevHolders']),
    'value': lambda r: -r['value'],
    'conviction': lambda r: (-(r['avgWeight'] or 0), -r['holders']),
}


@app.get('/api/stocks')
def stocks(period: str | None = None, sort: str = 'holders', minHolders: int = 1, q: str = '', limit: int = 300):
    period = resolve_period(period)
    if not period:
        return {'rows': [], 'total': 0}
    data = analysis.stock_index(period)
    q = q.strip().lower()
    rows = [r for r in data['rows'] if max(r['holders'], r['prevHolders']) >= minHolders
            and (not q or q in (r['ticker'] or '').lower() or q in (r['name'] or '').lower() or q == (r['cusip'] or '').lower())]
    rows.sort(key=STOCK_SORTS.get(sort, STOCK_SORTS['holders']))
    matched = len(rows)
    rows = attach_research([dict(r) for r in rows[:max(1, min(limit, 1000))]])
    return {**{k: v for k, v in data.items() if k != 'rows'}, 'rows': rows, 'total': len(data['rows']), 'matched': matched}


@app.get('/api/stocks/{key}')
def stock(key: str, period: str | None = None):
    period = resolve_period(period)
    found = analysis.stock(key, period) if period else None
    if not found:
        # A key held only in other quarters: show the newest quarter that has it.
        last = db.one("SELECT MAX(period) p FROM holdings WHERE key=? AND kind=''", (key,))
        if last and last['p'] and last['p'] != period:
            found = analysis.stock(key, last['p'])
    if not found:
        raise HTTPException(404, f'{key}: 추적 중인 펀드의 13F 에 없는 종목입니다')
    marks = research.latest_marks()
    return {**found, 'research': marks.get(found['ticker']) if found['ticker'] else None,
            'researchable': research.is_us_ticker(found['ticker']),
            'periods': [{'period': p, 'label': sources.period_label(p)} for p in analysis.periods()]}


def us_stock_ticker(key):
    """The ticker of a tracked US stock, or 404: analyst views exist only for US listings."""
    row = db.one("SELECT ticker FROM holdings WHERE (key=? OR ticker=?) AND ticker<>'' ORDER BY period DESC LIMIT 1",
                 (key, key))
    if not row or not research.is_us_ticker(row['ticker']):
        raise HTTPException(404, f'{key}: 미국 상장 종목만 애널리스트 의견을 볼 수 있습니다')
    return row['ticker']


@app.get('/api/stocks/{key}/analysts')
def stock_analysts(key: str):
    return analysts.overview(us_stock_ticker(key))


@app.put('/api/stocks/{key}/names')
async def stock_names(key: str, request: Request):
    body = await request.json()
    try:
        analysts.set_korean(us_stock_ticker(key), body.get('ko'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {'ok': True}


# ───────────────────────────── API: research ─────────────────────────────

@app.get('/api/research')
def research_list():
    return {'jobs': research.list_jobs(), 'config': {**config.research_config(), 'freshDays': fresh_days()}}


@app.post('/api/research')
async def research_enqueue(request: Request):
    body = await request.json()
    tickers = body.get('tickers') or []
    if not isinstance(tickers, list) or not 1 <= len(tickers) <= 20:
        raise HTTPException(400, '한 번에 1~20개 종목을 요청할 수 있습니다')
    try:
        return research.enqueue(tickers, body.get('context') or {}, bool(body.get('force')), fresh_days())
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get('/api/research/{job_id}')
def research_get(job_id: int):
    job = research.get(job_id)
    if not job:
        raise HTTPException(404, '없는 리서치입니다')
    return job


@app.post('/api/research/{job_id}/cancel')
async def research_cancel(job_id: int):
    return {'ok': research.cancel(job_id)}


@app.delete('/api/research/{job_id}')
def research_delete(job_id: int):
    research.delete(job_id)
    return {'ok': True}


# ───────────────────────────── API: trading ─────────────────────────────

@app.get('/api/plan')
def plan(mode: str = 'paper'):
    return trading.build_plan(mode)


@app.get('/api/orders')
def orders():
    return {'orders': trading.history()}


@app.post('/api/orders')
async def execute(request: Request):
    body = await request.json()
    results = trading.execute(body.get('mode'), body.get('orders') or [], body.get('confirm') or '')
    return {'results': results}


@app.put('/api/settings')
async def put_settings(request: Request):
    return {'settings': trading.update_settings(await request.json())}


@app.post('/api/paper/reset')
async def paper_reset(request: Request):
    trading.reset_paper()
    return {'ok': True}


# ───────────────────────────── API: data quality & lineage ─────────────────────────────

@app.get('/api/quality')
def quality_status():
    funds = {f['cik']: f for f in db.rows('SELECT cik, name, manager FROM funds')}
    want = quality.expected_period()
    fresh = {r['cik']: r for r in db.rows("SELECT cik, status, message, metric, since FROM dq_results WHERE check_name='freshness'")}
    latest = {r['cik']: r for r in db.rows('SELECT cik, MAX(period) period, MAX(filed_at) filed FROM filings GROUP BY cik')}
    freshness = sorted(({'cik': cik, 'fund': f['name'], 'latest': latest.get(cik, {}).get('period'),
                         'latestLabel': sources.period_label(latest[cik]['period']) if latest.get(cik, {}).get('period') else None,
                         'filed': latest.get(cik, {}).get('filed'), 'status': fresh.get(cik, {}).get('status'),
                         'message': fresh.get(cik, {}).get('message'), 'daysLate': fresh.get(cik, {}).get('metric')}
                        for cik, f in funds.items()), key=lambda r: (r['status'] != 'warn', r['fund']))
    trend = db.rows('SELECT s.run_id, r.started_at, SUM(s.pass) pass, SUM(s.warn) warn, SUM(s.error) error '
                    'FROM dq_run_stats s JOIN runs r ON r.id=s.run_id GROUP BY s.run_id ORDER BY s.run_id DESC LIMIT 30')
    for q in (quarantined := lineage.quarantined()):
        q['label'] = sources.period_label(q['period'])
    return {'expected': {'period': want, 'label': sources.period_label(want)},
            'summary': quality.summary(), 'issues': quality.issues(), 'quarantined': quarantined,
            'freshness': freshness, 'runs': quality.runs(15), 'trend': trend[::-1],
            'events': db.rows('SELECT e.*, f.name fund FROM dq_events e LEFT JOIN funds f ON f.cik=e.cik ORDER BY e.id DESC LIMIT 40'),
            'lineage': lineage.stats(), 'checks': list(quality.FILING_CHECKS + quality.FUND_CHECKS) + ['cross_source'],
            'alerts': bool(config.env('ALERT_WEBHOOK_URL'))}


@app.post('/api/quality/audit')
async def quality_audit(request: Request):
    run_id = quality.start_run('audit')
    try:
        counts = quality.audit_all(run_id)
    finally:
        quality.finish_run(run_id)
    return {'summary': counts}


@app.post('/api/quality/reconcile')
async def quality_reconcile(request: Request):
    body = await request.json()
    run_id = quality.start_run('reconcile')
    try:
        results = quality.reconcile(max(1, min(int(body.get('limit') or 3), 10)), run_id)
    finally:
        quality.finish_run(run_id, funds=0)
    return {'results': results}


@app.post('/api/quality/release')
async def quality_release(request: Request):
    body = await request.json()
    try:
        quality.release(str(body.get('cik', '')), str(body.get('period', '')), str(body.get('accession', '')))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    analysis.invalidate()
    return {'ok': True}


@app.post('/api/quality/ack')
async def quality_ack(request: Request):
    body = await request.json()
    quality.acknowledge(str(body.get('check', '')), str(body.get('cik', '')), str(body.get('period', '')))
    return {'ok': True}


@app.get('/api/lineage/{cik}/{period}')
def lineage_versions(cik: str, period: str):
    fund_or_404(cik)
    versions = lineage.versions(cik, period)
    for v in versions:
        v['raw'] = db.rows('SELECT path, part, bytes, sha256 FROM raw_files WHERE accession IN (%s)'
                           % ','.join('?' * len(v['accession'].split('+'))), v['accession'].split('+'))
    diff = lineage.diff(cik, period, versions[1]['accession'], versions[0]['accession']) if len(versions) > 1 else []
    return {'versions': versions, 'diff': diff[:200], 'label': sources.period_label(period)}


@app.get('/api/lineage/{cik}')
def lineage_as_of(cik: str, date: str, basis: str = 'filed'):
    """Point-in-time: which version of each quarter was knowable on `date` (basis=filed) or served (basis=system)."""
    fund_or_404(cik)
    found = lineage.as_of(cik, date, 'system' if basis == 'system' else 'filed')
    return {'date': date, 'basis': basis, 'periods': [{'period': p, 'label': sources.period_label(p), 'accession': a}
                                                      for p, a in sorted(found.items(), reverse=True)]}


app.mount('/', StaticFiles(directory=config.WEB, html=True), name='web')


def main():
    config.load_env()
    new_funds = funds_seed.ensure_seed()
    sources.sync_history()
    if lineage.sync() or not db.one('SELECT 1 FROM dq_results LIMIT 1'):
        threading.Thread(target=_first_audit, name='audit', daemon=True).start()
    research.start()
    warm()
    start_backfill()
    threading.Thread(target=_scheduler, name='refresh', daemon=True).start()
    if new_funds:       # funds just added to the featured list: fetch their filings now, not at the next 12-hour run
        start_refresh(new_funds)
    port = int(config.env('PORT', '8765'))
    print(f'Hedge Insight → http://127.0.0.1:{port}')
    uvicorn.run(app, host='127.0.0.1', port=port, log_level='warning')


if __name__ == '__main__':
    main()
