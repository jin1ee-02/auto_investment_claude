"""Data quality: checks, the gate before publishing, runs, incidents and alerts.

Filing checks run on every fetched fund-quarter before it is published (see lineage.py). An
`error` keeps the version quarantined: the screens go on serving the last good one, and the
data page says why. The same checks run again over everything after each refresh
(`audit_all`), so a problem found after publishing still surfaces - it is reported, not
unpublished, because only a person can tell a real 1000x jump from a unit slip.

| check             | catches                                               | error when                              |
| ----------------- | ----------------------------------------------------- | --------------------------------------- |
| not_empty         | a table that parsed to nothing                        | no positions                            |
| rows_declared     | rows lost or doubled in parsing / by the source       | off by more than 10% of the declared    |
| value_declared    | units (thousands vs dollars), truncated tables        | sum off by more than 5% of the declared |
| value_jump        | a unit slip against the fund's previous quarter       | total moved by ~1000x                   |
| price_consistency | value or share columns wrong for some positions       | half the stock book priced off its peers|
| ticker_coverage   | CUSIPs left without a ticker (keys that will not join)| never (warn only)                       |
| freshness         | a fund that has not filed after the 45-day deadline   | never (warn only)                       |
| fetch             | the last collection of a fund failed                  | always                                  |
| cross_source      | EDGAR and 13f.info disagree on the same accession     | totals off by more than 2%              |
"""
import datetime as dt
import json
import statistics
import threading

from . import config, db, lineage

FILING_CHECKS = ('not_empty', 'rows_declared', 'value_declared', 'value_jump', 'price_consistency', 'ticker_coverage')
FUND_CHECKS = ('freshness', 'fetch')

ROWS_ERROR = 0.10
VALUE_PASS, VALUE_ERROR = 0.005, 0.05
JUMP_WARN = 10
UNIT_BAND = (300, 3000)                 # a ~1000x move is a thousands/dollars mix-up, not a fund
PRICE_BAND = (0.4, 2.5)                 # implied price vs the median of the other funds holding it
PRICE_WARN, PRICE_ERROR = 2.0, 50.0     # % of the stock book priced outside the band
COVERAGE_WARN = 95.0
FILING_DEADLINE_DAYS = 45


def result(check, status, message, metric=None, details=None):
    return {'check': check, 'status': status, 'message': message, 'metric': metric, 'details': details}


# ───────────────────────────── filing checks ─────────────────────────────

def _peer_prices(period, cik):
    """{key: median implied price} among the other funds that hold it (two or more)."""
    prices = {}
    for key, value, shares in db.run("SELECT key, value, shares FROM holdings WHERE period=? AND kind='' AND cik<>? "
                                     'AND value>0 AND shares>0', (period, cik)):
        prices.setdefault(key, []).append(value / shares)
    return {k: statistics.median(v) for k, v in prices.items() if len(v) >= 2}


def _previous_total(cik, period):
    from .sources import previous_period
    r = db.one('SELECT total_value FROM filings WHERE cik=? AND period=?', (cik, previous_period(period)))
    return r and r['total_value']


def declared_counts_options(source):
    """Whether a source's declared total includes option rows.

    EDGAR's cover page (tableValueTotal) sums every row of the information table. 13f.info's
    filing list sums them without PUT/CALL rows: on the first full run every one of 366
    versions matched that way within 0.004%, while 60 of them looked 1-3x off when compared
    with options included (the funds that hold calls and puts). The EDGAR side follows the
    form's definition (total of the information table) and is not yet checked against live
    EDGAR data: SEC refused this machine's network when this was written.
    """
    return '13f' not in (source or '').lower()


def check_filing(cik, period, rows, declared_rows=None, declared_value=None, parsed_rows=None, peers=None, source=None):
    """All filing checks for one fund-quarter's aggregated rows. Returns a list of results."""
    out = []
    stock = [r for r in rows if r['kind'] == '' and r['value'] > 0]
    total = sum(r['value'] for r in rows)
    book = sum(r['value'] for r in stock)

    held = sum(1 for r in rows if r['kind'] != 'PRN' and (r['value'] > 0 or r['shares'] > 0))
    out.append(result('not_empty', 'pass' if held else 'error',
                      f'{held}개 포지션' if held else '보유 내역이 비어 있습니다', held))

    if declared_rows and parsed_rows is not None:
        off = abs(parsed_rows - declared_rows) / declared_rows
        status = 'pass' if parsed_rows == declared_rows else 'warn' if off <= ROWS_ERROR else 'error'
        out.append(result('rows_declared', status, f'신고 {declared_rows}행 · 파싱 {parsed_rows}행', off * 100))
    else:
        out.append(result('rows_declared', 'skip', '출처가 신고 행 수를 주지 않았습니다'))

    if declared_value:
        basis = total if declared_counts_options(source) else sum(r['value'] for r in rows if r['kind'] not in ('PUT', 'CALL'))
        ratio = basis / declared_value
        off = abs(ratio - 1)
        unit = UNIT_BAND[0] <= ratio <= UNIT_BAND[1] or UNIT_BAND[0] <= (1 / ratio if ratio else 0) <= UNIT_BAND[1]
        status = 'pass' if off <= VALUE_PASS else 'warn' if off <= VALUE_ERROR else 'error'
        msg = (f'신고 합계 ${declared_value:,.0f} · 파싱 합계 ${basis:,.0f}' + ('' if declared_counts_options(source) else ' (옵션 제외)')
               + (' · 단위(천 달러/달러) 오류 의심' if unit else ''))
        out.append(result('value_declared', status, msg, off * 100))
    else:
        out.append(result('value_declared', 'skip', '출처가 신고 합계를 주지 않았습니다'))

    prev = _previous_total(cik, period)
    if prev and total:
        ratio = total / prev
        big = max(ratio, 1 / ratio)
        if UNIT_BAND[0] <= big <= UNIT_BAND[1]:
            out.append(result('value_jump', 'error', f'직전 분기 대비 {ratio:,.4g}배 · 단위 오류 의심', ratio))
        else:
            out.append(result('value_jump', 'warn' if big >= JUMP_WARN else 'pass', f'직전 분기 대비 {ratio:.2f}배', ratio))
    else:
        out.append(result('value_jump', 'skip', '비교할 직전 분기가 없습니다'))

    peers = _peer_prices(period, cik) if peers is None else peers
    compared, off_value, offenders = 0.0, 0.0, []
    for r in stock:
        median = peers.get(r['key'])
        if not median or r['shares'] <= 0:
            continue
        compared += r['value']
        ratio = r['value'] / r['shares'] / median
        if not PRICE_BAND[0] <= ratio <= PRICE_BAND[1]:
            off_value += r['value']
            offenders.append({'key': r['key'], 'price': r['value'] / r['shares'], 'peer': median, 'ratio': ratio, 'value': r['value']})
    if compared:
        pct = off_value / compared * 100
        status = 'pass' if pct < PRICE_WARN else 'warn' if pct < PRICE_ERROR else 'error'
        offenders.sort(key=lambda o: -o['value'])
        msg = f'다른 펀드와 비교한 {compared / book * 100:.0f}% 중 {pct:.1f}% 가 가격이 어긋남' if book else ''
        if offenders:
            msg += ' · ' + ', '.join(f"{o['key']} ×{o['ratio']:.3g}" for o in offenders[:3])
        out.append(result('price_consistency', status, msg, pct, {'offenders': offenders[:10]}))
    else:
        out.append(result('price_consistency', 'skip', '같은 종목을 보유한 다른 펀드가 부족합니다'))

    if book:
        mapped = sum(r['value'] for r in stock if r.get('ticker'))
        pct = mapped / book * 100
        missing = sorted((r for r in stock if not r.get('ticker')), key=lambda r: -r['value'])[:10]
        out.append(result('ticker_coverage', 'pass' if pct >= COVERAGE_WARN else 'warn',
                          f'평가액의 {pct:.1f}% 에 티커가 있습니다' + (f" · 없음: {', '.join(r['name'] or r['key'] for r in missing[:3])}" if missing else ''),
                          pct, {'missing': [{'key': r['key'], 'name': r['name'], 'value': r['value']} for r in missing]}))
    return out


def blocking(results):
    return [r for r in results if r['status'] == 'error']


def audit_filing(filing, rows, meta, run_id=None):
    """The gate: check a staged version and record the results. Returns the blocking ones."""
    results = check_filing(filing.cik, filing.period, rows, meta.get('declared_rows'), meta.get('declared_value'),
                           meta.get('parsed_rows'), source=filing.source)
    record(results, filing.cik, filing.period, filing.accession, run_id)
    return blocking(results)


# ───────────────────────────── fund checks ─────────────────────────────

def expected_period(today=None):
    """The newest quarter whose 13F deadline (quarter end + 45 days) has passed."""
    from .sources import previous_period, quarter_end
    today = dt.date.fromisoformat(today or config.us_today())
    q = quarter_end(today.isoformat())
    while dt.date.fromisoformat(q) + dt.timedelta(days=FILING_DEADLINE_DAYS) >= today:
        q = previous_period(q)
    return q


def check_funds(today=None):
    """[(cik, results)] for freshness and the last fetch of every tracked fund."""
    from .sources import period_label
    today = today or config.us_today()
    want = expected_period(today)
    due = dt.date.fromisoformat(want) + dt.timedelta(days=FILING_DEADLINE_DAYS)
    out = []
    for f in db.rows('SELECT f.cik, f.last_error, MAX(g.period) latest FROM funds f LEFT JOIN filings g ON g.cik=f.cik GROUP BY f.cik'):
        results = []
        if f['latest'] and f['latest'] >= want:
            results.append(result('freshness', 'pass', f'{period_label(f["latest"])} 까지 공시', 0))
        else:
            late = (dt.date.fromisoformat(today) - due).days
            have = period_label(f['latest']) if f['latest'] else '공시 없음'
            results.append(result('freshness', 'warn', f'{period_label(want)} 공시가 마감({due.isoformat()}) 후 {late}일째 없음 · 최신 {have}', late))
        results.append(result('fetch', 'error' if f['last_error'] else 'pass', f['last_error'] or '최근 수집 성공'))
        out.append((f['cik'], results))
    return out


# ───────────────────────────── recording ─────────────────────────────

def record(results, cik='', period='', accession=None, run_id=None):
    """Upsert the current state of each check; a status change is logged as an incident event."""
    at = lineage.now()
    with db.tx() as c:
        for r in results:
            old = c.execute('SELECT status, accession, acked, since FROM dq_results WHERE check_name=? AND cik=? AND period=?',
                            (r['check'], cik, period)).fetchone()
            changed = old is None or old['status'] != r['status']
            acked = 0 if changed or (old and old['accession'] != accession) else old['acked']
            c.execute('INSERT INTO dq_results(check_name,cik,period,accession,status,metric,message,details,run_id,checked_at,since,acked) '
                      'VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(check_name,cik,period) DO UPDATE SET accession=excluded.accession,'
                      'status=excluded.status,metric=excluded.metric,message=excluded.message,details=excluded.details,'
                      'run_id=excluded.run_id,checked_at=excluded.checked_at,since=excluded.since,acked=excluded.acked',
                      (r['check'], cik, period, accession, r['status'], r['metric'], r['message'],
                       json.dumps(r['details'], ensure_ascii=False) if r['details'] else None, run_id, at,
                       at if changed else old['since'], acked))
            # Opening (to warn/error) and closing (from warn/error) incidents; skip <-> pass is not news.
            bad = ('warn', 'error')
            if changed and (r['status'] in bad or (old and old['status'] in bad)):
                c.execute('INSERT INTO dq_events(at,check_name,cik,period,old_status,new_status,message,run_id) VALUES(?,?,?,?,?,?,?,?)',
                          (at, r['check'], cik, period, old['status'] if old else None, r['status'], r['message'], run_id))


def audit_all(run_id=None, today=None):
    """Re-check the newest version of every fund-quarter and every fund. Returns {check: {status: n}}."""
    latest = db.rows('SELECT v.* FROM filing_versions v JOIN funds f ON f.cik=v.cik WHERE v.fetched_at = '
                     '(SELECT MAX(fetched_at) FROM filing_versions w WHERE w.cik=v.cik AND w.period=v.period)')
    for v in latest:
        rows = lineage.version_rows(v['cik'], v['period'], v['accession'])
        results = check_filing(v['cik'], v['period'], rows, v['declared_rows'], v['declared_value'], v['parsed_rows'],
                               source=v['source'])
        record(results, v['cik'], v['period'], v['accession'], run_id)
    for cik, results in check_funds(today):
        record(results, cik, '', None, run_id)
    with db.tx() as c:          # funds no longer tracked leave no open issues behind
        c.execute("DELETE FROM dq_results WHERE cik<>'' AND cik NOT IN (SELECT cik FROM funds)")
    counts = summary()
    if run_id:
        with db.tx() as c:
            c.executemany('INSERT OR REPLACE INTO dq_run_stats(run_id,check_name,pass,warn,error) VALUES(?,?,?,?,?)',
                          [(run_id, k, v.get('pass', 0), v.get('warn', 0), v.get('error', 0)) for k, v in counts.items()])
    return counts


def summary():
    out = {}
    for r in db.rows('SELECT check_name, status, COUNT(*) n FROM dq_results GROUP BY check_name, status'):
        out.setdefault(r['check_name'], {})[r['status']] = r['n']
    return out


def issues():
    rows = db.rows("SELECT d.*, f.name fund FROM dq_results d LEFT JOIN funds f ON f.cik=d.cik WHERE d.status IN ('warn','error') "
                   "ORDER BY d.status='error' DESC, d.acked, d.since DESC")
    for r in rows:
        r['details'] = json.loads(r['details']) if r['details'] else None
    return rows


def acknowledge(check, cik, period):
    db.run('UPDATE dq_results SET acked=1 WHERE check_name=? AND cik=? AND period=?', (check, cik, period))


# ───────────────────────────── runs & alerts ─────────────────────────────

_requests = {}
_requests_lock = threading.Lock()


def count_request(host, outcome):
    """Called by every outbound request: outcome = ok | fail | blocked."""
    with _requests_lock:
        h = _requests.setdefault(host, {'ok': 0, 'fail': 0, 'blocked': 0})
        h[outcome] = h.get(outcome, 0) + 1


def _snapshot():
    with _requests_lock:
        return {h: dict(v) for h, v in _requests.items()}


_run_start = {}


def start_run(kind):
    cur = db.run('INSERT INTO runs(kind, started_at, status) VALUES(?,?,?)', (kind, lineage.now(), 'running'))
    _run_start[cur.lastrowid] = _snapshot()
    return cur.lastrowid


def finish_run(run_id, funds=0, failed=0, note=None):
    before = _run_start.pop(run_id, {})
    after = _snapshot()
    requests = {h: {k: n - before.get(h, {}).get(k, 0) for k, n in v.items()} for h, v in after.items()}
    requests = {h: v for h, v in requests.items() if any(v.values())}
    made = db.one("SELECT SUM(status='published') published, SUM(status='quarantined') quarantined FROM filing_versions WHERE run_id=?",
                  (run_id,))
    published, quarantined = made['published'] or 0, made['quarantined'] or 0
    status = 'failed' if funds and failed == funds else 'partial' if failed or quarantined else 'ok'
    db.run('UPDATE runs SET finished_at=?, status=?, funds=?, failed=?, published=?, quarantined=?, requests=?, note=? WHERE id=?',
           (lineage.now(), status, funds, failed, published, quarantined, json.dumps(requests), note, run_id))
    opened = db.rows("SELECT e.*, f.name fund FROM dq_events e LEFT JOIN funds f ON f.cik=e.cik "
                     "WHERE e.run_id=? AND e.new_status='error'", (run_id,))
    if status != 'ok' or opened:
        lines = [f'[Hedge Insight] 수집 #{run_id} {status}: 펀드 {funds}곳 중 실패 {failed} · 공개 {published} · 격리 {quarantined}']
        lines += [f"- {e['fund'] or e['cik'] or '전체'} {e['period']} {e['check_name']}: {e['message']}" for e in opened[:10]]
        notify('\n'.join(lines))
    return status


def runs(limit=20):
    rows = db.rows('SELECT * FROM runs ORDER BY id DESC LIMIT ?', (limit,))
    for r in rows:
        r['requests'] = json.loads(r['requests']) if r['requests'] else {}
    return rows


def notify(text):
    """Post to ALERT_WEBHOOK_URL (Discord `content` / Slack `text`) when one is set. Never raises."""
    url = config.env('ALERT_WEBHOOK_URL')
    if not url:
        return False
    try:
        import httpx
        return httpx.post(url, json={'content': text[:1900], 'text': text}, timeout=10).status_code < 300
    except Exception:
        return False


# ───────────────────────────── operator actions ─────────────────────────────

def release(cik, period, accession):
    """Publish a quarantined version after a person has looked at it."""
    from . import sources
    v = db.one('SELECT * FROM filing_versions WHERE cik=? AND period=? AND accession=?', (cik, period, accession))
    if not v or v['status'] != 'quarantined':
        raise ValueError('격리된 버전이 아닙니다')
    rows = lineage.version_rows(cik, period, accession)
    filing = sources.Filing(cik, period, accession, v['form'], v['filed_at'], v['source'], v['source_url'])
    sources.store_filing(filing, rows, {'note': '운영자가 확인 후 공개', 'declared_rows': v['declared_rows'],
                                        'declared_value': v['declared_value'], 'parsed_rows': v['parsed_rows']})
    db.run('UPDATE dq_results SET acked=1 WHERE cik=? AND period=?', (cik, period))
    db.run("INSERT INTO dq_events(at,check_name,cik,period,old_status,new_status,message) VALUES(?,?,?,?,?,?,?)",
           (lineage.now(), 'release', cik, period, 'quarantined', 'published', '운영자가 격리를 해제하고 공개'))


def reconcile(limit=5, run_id=None):
    """Fetch the same accession from the other source and compare. Returns the results recorded.

    Compared by CUSIP, so ticker mapping differences between the sources do not count.
    Multi-filing quarters ('+'-joined accessions) are skipped: the sources split them differently.
    """
    from . import sources
    done = []
    candidates = db.rows("SELECT f.* FROM filings f JOIN funds u ON u.cik=f.cik WHERE f.accession NOT LIKE '%+%' "
                         "ORDER BY (SELECT checked_at FROM dq_results d WHERE d.check_name='cross_source' "
                         "AND d.cik=f.cik AND d.period=f.period) IS NOT NULL, f.period DESC LIMIT ?", (limit,))
    for f in candidates:
        other = sources.INFO if 'EDGAR' in (f['source'] or '') else sources.EDGAR
        probe = sources.Filing(f['cik'], f['period'], f['accession'], f['form'], f['filed_at'], other.name,
                               f"https://www.sec.gov/Archives/edgar/data/{int(f['cik'])}/{f['accession']}/")
        try:
            theirs = other.holdings(probe)
        except sources.SourceError as exc:
            r = result('cross_source', 'skip', f'{other.name} 에서 받지 못함: {exc}')
        else:
            r = compare_sources(lineage.version_rows(f['cik'], f['period'], f['accession']), theirs, other.name)
        record([r], f['cik'], f['period'], f['accession'], run_id)
        done.append({**r, 'cik': f['cik'], 'period': f['period']})
    return done


def compare_sources(ours, theirs, other_name):
    def by_cusip(rows):
        out = {}
        for r in rows:
            k = ((r.get('cusip') or r['key']).upper(), r['kind'])
            v, s = out.get(k, (0.0, 0.0))
            out[k] = (v + r['value'], s + r['shares'])
        return out
    a, b = by_cusip(ours), by_cusip(theirs)
    total_a, total_b = sum(v for v, _ in a.values()), sum(v for v, _ in b.values())
    off = abs(total_a - total_b) / max(total_a, total_b, 1)
    mismatched = [k for k in set(a) | set(b) if k not in a or k not in b or abs(a[k][1] - b[k][1]) > 0.5]       # share counts are whole numbers
    mis_value = sum(max(a.get(k, (0, 0))[0], b.get(k, (0, 0))[0]) for k in mismatched)
    mis_pct = mis_value / max(total_a, total_b, 1) * 100
    status = 'error' if off > 0.02 or mis_pct > 5 else 'warn' if mismatched or off > VALUE_PASS else 'pass'
    return result('cross_source', status,
                  f'{other_name} 와 비교 · 합계 차이 {off * 100:.2f}% · 주식 수가 다른 종목 {len(mismatched)}개 ({mis_pct:.1f}%)',
                  off * 100, {'mismatched': [f'{k[0]} {k[1]}'.strip() for k in mismatched[:20]]})
