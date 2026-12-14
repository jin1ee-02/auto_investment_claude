"""Lineage: raw archive, versioned filings, and as-of reads.

Collection follows write-audit-publish:

  fetch  -> archive() keeps the response bytes as they arrived (data/raw/, gzip, never rewritten)
  write  -> stage() appends the parsed fund-quarter to filing_versions / holdings_versions
  audit  -> quality.audit_filing() checks the staged rows
  publish-> sources.store_filing() makes it the version `holdings`/`filings` serve (publish() below),
            or the version stays `quarantined` and the screens keep the last good one

`holdings` and `filings` are therefore just the published layer; the versions tables are the
history behind it. Two clocks are kept per version:

  filed_at     when the public could know it (SEC acceptance date): `as_of(..., basis='filed')`
  published_at when this system started serving it, replaced_at when it stopped: basis='system'
"""
import datetime as dt
import gzip
import hashlib

from . import config, db

RAW_DIR = config.DATA / 'raw'


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


# ───────────────────────────── raw archive ─────────────────────────────

def archive(source, accession, part, content, ext):
    """Keep one fetched response. Same (source, accession, part) is written once; returns its path."""
    if isinstance(content, str):
        content = content.encode('utf-8')
    slug = 'edgar' if 'EDGAR' in source else '13finfo' if '13f' in source else source.lower().replace(' ', '')
    rel = f'{slug}/{accession[:10]}/{accession}.{part}.{ext}.gz'
    if db.one('SELECT 1 FROM raw_files WHERE path=?', (rel,)):
        return rel
    path = RAW_DIR / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with gzip.open(tmp, 'wb') as f:
        f.write(content)
    tmp.replace(path)
    db.run('INSERT OR IGNORE INTO raw_files(path,source,accession,part,sha256,bytes,fetched_at) VALUES(?,?,?,?,?,?,?)',
           (rel, source, accession, part, hashlib.sha256(content).hexdigest(), len(content), now()))
    return rel


def read_raw(rel):
    with gzip.open(RAW_DIR / rel, 'rb') as f:
        return f.read()


# ───────────────────────────── versions ─────────────────────────────

def _rows_params(cik, period, accession, rows):
    return [(cik, period, accession, r['key'], r['kind'], r.get('ticker'), r.get('cusip'), r.get('name'), r.get('cls'),
             r['value'], r['shares']) for r in rows]


def _write_rows(c, cik, period, accession, rows):
    c.execute('DELETE FROM holdings_versions WHERE cik=? AND period=? AND accession=?', (cik, period, accession))
    c.executemany('INSERT INTO holdings_versions(cik,period,accession,key,kind,ticker,cusip,name,cls,value,shares) '
                  'VALUES(?,?,?,?,?,?,?,?,?,?,?)', _rows_params(cik, period, accession, rows))


def _totals(rows):
    return sum(r['value'] for r in rows), sum(1 for r in rows if r['kind'] != 'PRN')


def stage(filing, rows, meta=None):
    """Write a fetched fund-quarter as a version that nothing serves yet."""
    meta = meta or {}
    total, positions = _totals(rows)
    with db.tx() as c:
        c.execute('INSERT INTO filing_versions(cik,period,accession,form,filed_at,source,source_url,declared_rows,declared_value,'
                  'parsed_rows,total_value,positions,status,run_id,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                  'ON CONFLICT(cik,period,accession) DO UPDATE SET form=excluded.form,filed_at=excluded.filed_at,'
                  'source=excluded.source,source_url=excluded.source_url,declared_rows=excluded.declared_rows,'
                  'declared_value=excluded.declared_value,parsed_rows=excluded.parsed_rows,total_value=excluded.total_value,'
                  "positions=excluded.positions,run_id=excluded.run_id,fetched_at=excluded.fetched_at,"
                  "status=CASE WHEN filing_versions.status='published' THEN 'published' ELSE 'staged' END",
                  (filing.cik, filing.period, filing.accession, filing.form, filing.filed_at, filing.source, filing.url,
                   meta.get('declared_rows'), meta.get('declared_value'), meta.get('parsed_rows'), total, positions,
                   'staged', meta.get('run_id'), now()))
        _write_rows(c, filing.cik, filing.period, filing.accession, rows)


def publish(c, filing, rows, meta=None):
    """Inside store_filing's transaction: this version becomes the served one, the previous one is replaced."""
    meta = meta or {}
    at = now()
    total, positions = _totals(rows)
    c.execute("UPDATE filing_versions SET replaced_at=? WHERE cik=? AND period=? AND status='published' "
              'AND replaced_at IS NULL AND accession<>?', (at, filing.cik, filing.period, filing.accession))
    c.execute('INSERT INTO filing_versions(cik,period,accession,form,filed_at,source,source_url,declared_rows,declared_value,'
              'parsed_rows,total_value,positions,status,note,run_id,fetched_at,published_at) '
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'published',?,?,?,?) ON CONFLICT(cik,period,accession) DO UPDATE SET "
              "status='published',published_at=excluded.published_at,replaced_at=NULL,total_value=excluded.total_value,"
              'positions=excluded.positions,note=COALESCE(excluded.note,filing_versions.note),'
              'declared_rows=COALESCE(excluded.declared_rows,filing_versions.declared_rows),'
              'declared_value=COALESCE(excluded.declared_value,filing_versions.declared_value),'
              'parsed_rows=COALESCE(excluded.parsed_rows,filing_versions.parsed_rows)',
              (filing.cik, filing.period, filing.accession, filing.form, filing.filed_at, filing.source, filing.url,
               meta.get('declared_rows'), meta.get('declared_value'), meta.get('parsed_rows'), total, positions,
               meta.get('note'), meta.get('run_id'), at, at))
    _write_rows(c, filing.cik, filing.period, filing.accession, rows)


def set_status(cik, period, accession, status, note=None):
    db.run('UPDATE filing_versions SET status=?, note=COALESCE(?, note) WHERE cik=? AND period=? AND accession=?',
           (status, note, cik, period, accession))


def status_of(cik, period, accession):
    r = db.one('SELECT status FROM filing_versions WHERE cik=? AND period=? AND accession=?', (cik, period, accession))
    return r and r['status']


def forget_fund(c, cik):
    c.execute('DELETE FROM filing_versions WHERE cik=?', (cik,))
    c.execute('DELETE FROM holdings_versions WHERE cik=?', (cik,))


def version_rows(cik, period, accession):
    return db.rows('SELECT key, kind, ticker, cusip, name, cls, value, shares FROM holdings_versions '
                   'WHERE cik=? AND period=? AND accession=?', (cik, period, accession))


def versions(cik, period=None):
    sql = 'SELECT * FROM filing_versions WHERE cik=?' + (' AND period=?' if period else '') + ' ORDER BY period DESC, fetched_at DESC'
    return db.rows(sql, (cik, period) if period else (cik,))


def quarantined():
    """Versions held back by an audit and not superseded by a later published one."""
    return db.rows("SELECT v.*, f.name fund FROM filing_versions v JOIN funds f ON f.cik = v.cik WHERE v.status='quarantined' "
                   "AND NOT EXISTS (SELECT 1 FROM filing_versions p WHERE p.cik=v.cik AND p.period=v.period "
                   "AND p.status='published' AND p.published_at > v.fetched_at) ORDER BY v.period DESC, f.name")


def diff(cik, period, old, new):
    """What changed between two versions of one fund-quarter, by (key, kind)."""
    a = {(r['key'], r['kind']): r for r in version_rows(cik, period, old)}
    b = {(r['key'], r['kind']): r for r in version_rows(cik, period, new)}
    out = []
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        if x and y and abs(x['shares'] - y['shares']) < 1e-9 and abs(x['value'] - y['value']) < 0.5:
            continue
        out.append({'key': k[0], 'kind': k[1], 'change': 'added' if not x else 'removed' if not y else 'changed',
                    'oldShares': x and x['shares'], 'newShares': y and y['shares'],
                    'oldValue': x and x['value'], 'newValue': y and y['value']})
    return out


def as_of(cik, when, basis='filed'):
    """{period: accession} that was knowable at `when` (YYYY-MM-DD or ISO time).

    basis='filed'  - point-in-time for research: the latest published version filed on or before `when`
                     (a restatement filed later is not visible yet).
    basis='system' - audit: what this system served at that moment.
    """
    if basis == 'system':
        rows = db.rows("SELECT period, accession FROM filing_versions WHERE cik=? AND status='published' "
                       'AND published_at<=? AND (replaced_at IS NULL OR replaced_at>?)', (cik, when, when))
        return {r['period']: r['accession'] for r in rows}
    out = {}
    for r in db.rows("SELECT period, accession, filed_at FROM filing_versions WHERE cik=? AND status='published' "
                     'AND filed_at<=? ORDER BY period, filed_at, published_at', (cik, when[:10])):
        out[r['period']] = r['accession']          # later filings of the same period win
    return out


def holdings_as_of(cik, period, when, basis='filed'):
    accession = as_of(cik, when, basis).get(period)
    return version_rows(cik, period, accession) if accession else []


def sync():
    """Record the published layer as versions where it has none yet (databases made before lineage existed)."""
    missing = db.rows('SELECT f.* FROM filings f WHERE NOT EXISTS (SELECT 1 FROM filing_versions v '
                      'WHERE v.cik=f.cik AND v.period=f.period AND v.accession=f.accession)')
    if not missing:
        return 0
    with db.tx() as c:
        for f in missing:
            at = (f['fetched_at'] or now()).replace(' ', 'T')
            c.execute("UPDATE filing_versions SET replaced_at=? WHERE cik=? AND period=? AND status='published' AND replaced_at IS NULL",
                      (at, f['cik'], f['period']))
            c.execute('INSERT INTO filing_versions(cik,period,accession,form,filed_at,source,source_url,total_value,positions,'
                      "status,note,fetched_at,published_at) VALUES(?,?,?,?,?,?,?,?,?,'published','이력 기록 이전에 저장된 공시',?,?)",
                      (f['cik'], f['period'], f['accession'], f['form'], f['filed_at'], f['source'], f['source_url'],
                       f['total_value'], f['positions'], at, at))
            c.execute('INSERT OR IGNORE INTO holdings_versions(cik,period,accession,key,kind,ticker,cusip,name,cls,value,shares) '
                      'SELECT cik, period, ?, key, kind, ticker, cusip, name, cls, value, shares FROM holdings WHERE cik=? AND period=?',
                      (f['accession'], f['cik'], f['period']))
    return len(missing)


def stats():
    raw = db.one('SELECT COUNT(*) files, COALESCE(SUM(bytes),0) bytes FROM raw_files')
    v = db.one("SELECT COUNT(*) versions, SUM(status='published' AND replaced_at IS NOT NULL) replaced, "
               "SUM(status='quarantined') quarantined FROM filing_versions")
    return {'rawFiles': raw['files'], 'rawBytes': raw['bytes'], 'versions': v['versions'] or 0,
            'replaced': v['replaced'] or 0, 'quarantined': v['quarantined'] or 0}
