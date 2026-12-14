"""What human analysts say about a US stock, shown apart from the app's own AI research.

- Wall Street: rating and price-target changes by firm (Yahoo Finance, via yfinance). The reports
  themselves are sold to the banks' clients; the record of who changed what is public.
- Korean brokers: research reports on the stock listed by Hankyung Consensus, each a free PDF on
  its server. The site forbids copying, so only the list and a link to its PDF are served here.

Hankyung finds a stock by the name in a report's title, which Korean brokers write in Korean
("엔비디아", not "NVDA"). The Korean name is kept per ticker in `stock_names`: the research quick
model proposes it the first time it is needed, and the user can correct it. The search also runs
with the English name, so a missing or wrong Korean name still finds the reports titled in English.
"""
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests

from . import config, db
from .ta_data import clean_name

CACHE_SECONDS = 6 * 3600
STREET_DAYS = 365
STREET_ROWS = 40
REPORT_DAYS = 365
HANKYUNG = 'https://consensus.hankyung.com'
HANGUL = re.compile(r'[가-힣]')

_cache, _lock = {}, threading.Lock()


def _cached(key, fetch):
    with _lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = fetch()
    with _lock:
        _cache[key] = (time.time(), value)
    return value


def forget(ticker):
    with _lock:
        for key in [k for k in _cache if k[1] == ticker]:
            del _cache[key]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


# ───────────────────────────── names ─────────────────────────────

def english_name(ticker):
    row = db.one("SELECT name FROM holdings WHERE ticker=? AND name<>'' ORDER BY period DESC LIMIT 1", (ticker,))
    return clean_name(row['name']) if row else ''


def valid_korean(name):
    name = (name or '').strip().strip('"\'')
    return name if name and len(name) <= 30 and HANGUL.search(name) and '\n' not in name else None


def propose_korean(ticker, english):
    """The research quick model's guess at the name Korean financial media use, or None."""
    rc = config.research_config()
    from tradingagents.llm_clients.factory import create_llm_client
    llm = create_llm_client(rc['provider'], rc['quickModel']).get_llm()
    reply = llm.invoke(
        f'What name do Korean securities firms and Korean financial news use for the US-listed company '
        f'{english or ticker} (ticker {ticker})? Examples: NVDA -> 엔비디아, MSFT -> 마이크로소프트, '
        f'GOOGL -> 알파벳, META -> 메타, BRK.B -> 버크셔 해서웨이. Give the short name used in Korean report '
        f'titles, without a share class or a legal suffix. Answer with the Korean name only, or NONE if you do '
        f'not know it.')
    text = reply.content if isinstance(reply.content, str) else ''.join(
        part.get('text', '') for part in reply.content if isinstance(part, dict))
    return valid_korean(text)


def names(ticker):
    english = english_name(ticker)
    row = db.one('SELECT ko_name, source FROM stock_names WHERE ticker=?', (ticker,))
    if row is None and config.research_config()['ready']:
        try:
            korean = propose_korean(ticker, english)
        except Exception:
            korean = None          # asked again next time rather than stored as unknown
        else:
            db.run('INSERT OR REPLACE INTO stock_names(ticker, ko_name, source, updated_at) VALUES (?,?,?,?)',
                   (ticker, korean, 'model', _now()))
        row = {'ko_name': korean, 'source': 'model'}
    row = row or {'ko_name': None, 'source': ''}
    return {'en': english, 'ko': row['ko_name'], 'koSource': row['source']}


def set_korean(ticker, name):
    """The user's own Korean name for `ticker`; an empty one clears it (and stops the model asking)."""
    name = (name or '').strip()
    korean = valid_korean(name)
    if name and not korean:
        raise ValueError('한글이 들어간 30자 이내의 이름을 입력하세요')
    db.run('INSERT OR REPLACE INTO stock_names(ticker, ko_name, source, updated_at) VALUES (?,?,?,?)',
           (ticker, korean, 'user', _now()))
    forget(ticker)


# ───────────────────────────── Wall Street ─────────────────────────────

def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def street_rows(frame, since):
    """yfinance's upgrades_downgrades frame as dicts, newest first, graded on or after `since`."""
    rows = []
    for graded, r in frame.sort_index(ascending=False).iterrows():
        day = graded.date() if hasattr(graded, 'date') else None
        if day is None or day < since:
            continue
        rows.append({
            'date': day.isoformat(), 'firm': r.get('Firm') or '', 'action': r.get('Action') or '',
            'from': r.get('FromGrade') or '', 'to': r.get('ToGrade') or '',
            'target': _number(r.get('currentPriceTarget')), 'priorTarget': _number(r.get('priorPriceTarget')),
        })
        if len(rows) >= STREET_ROWS:
            break
    return rows


def street(symbol):
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    out = {'targets': None, 'counts': None, 'changes': []}
    targets = ticker.analyst_price_targets or {}
    if targets.get('mean'):
        out['targets'] = {k: _number(targets.get(k)) for k in ('current', 'low', 'mean', 'median', 'high')}
    recs = ticker.recommendations
    if recs is not None and len(recs):
        now = recs[recs['period'] == '0m']
        if len(now):
            r = now.iloc[0]
            out['counts'] = {k: int(r[k]) for k in ('strongBuy', 'buy', 'hold', 'sell', 'strongSell')}
    frame = ticker.upgrades_downgrades
    if frame is not None and len(frame):
        out['changes'] = street_rows(frame, date.today() - timedelta(days=STREET_DAYS))
    return out


# ───────────────────────────── Korean brokers ─────────────────────────────

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<td[^>]*>(.*?)</td>', re.S)
LINK = re.compile(r'href="/analysis/downpdf\?report_idx=(\d+)"[^>]*>(.*?)</a>', re.S)


def _text(fragment):
    import html
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment))).strip()


def parse_reports(page):
    """Report rows of a Hankyung Consensus list page."""
    found = []
    for row in ROW.findall(page):
        link = LINK.search(row)
        cells = CELL.findall(row)
        if not link or len(cells) < 5:
            continue
        found.append({
            'id': link.group(1), 'date': _text(cells[0]), 'kind': _text(cells[1]), 'title': _text(link.group(2)),
            'author': _text(cells[3]), 'firm': _text(cells[4]),
            'url': f'{HANKYUNG}/analysis/downpdf?report_idx={link.group(1)}',
        })
    return found


def search_reports(term):
    today = date.today()
    response = requests.get(f'{HANKYUNG}/analysis/list', params={
        'sdate': (today - timedelta(days=REPORT_DAYS)).isoformat(), 'edate': today.isoformat(),
        'search_text': term, 'pagenum': 80,
    }, headers={'User-Agent': 'Mozilla/5.0 (hedge-insight)'}, timeout=20)
    response.raise_for_status()
    return parse_reports(response.text)


PARTICLES = set('의가이는은를을와과도에로만')


def is_word(title, term):
    """Whether `term` stands as a word in `title`, not inside a longer one.

    Titles are often written without spaces, so a short name turns up inside other words ("로어" in
    "소멸로어느정도", "메타" in "메타버스"). Nothing Hangul or Latin may come right before it. After
    it, a Latin name takes no letter, and a Korean name takes no Hangul but a particle ("엔비디아의").
    """
    for m in re.finditer(re.escape(term), title, re.I):
        before = title[m.start() - 1] if m.start() else ''
        after = title[m.end():m.end() + 1]
        if re.match(r'[가-힣A-Za-z]', before):
            continue
        if re.match(r'[A-Za-z]', after) or (re.match(r'[가-힣]', after) and after not in PARTICLES):
            continue
        return True
    return False


def _compact(text):
    return re.sub(r'\s+', '', text).lower()


def names_the_stock(title, name):
    """Whether a report titled `title` is about the company called `name`.

    A one-word name must stand as a word; a title without it at all is kept, since the search
    matched it elsewhere in the listing. A name of several words is searched word by word (see
    `korean_reports`), so its title must hold the whole name (spaces aside), or, for a Korean name,
    its first word standing alone ("메타의 Muse" for 메타 플랫폼스). A first English word alone is too
    common to count ("Meta Trend" is not META PLATFORMS).
    """
    words = name.split()
    if len(words) == 1:
        return is_word(title, name) or not re.search(re.escape(name), title, re.I)
    if _compact(name) in _compact(title):
        return True
    first = words[0]
    return bool(re.fullmatch(r'[가-힣]{2,}', first)) and is_word(title, first)


def korean_reports(names):
    """Reports naming any of `names`, newest first, each once.

    Hankyung finds nothing for a search term with a space in it, even when a title holds that exact
    phrase ("메타 플랫폼스" finds 0, "메타" finds "[메타 플랫폼스] Muse의 업사이드"), so a name of
    several words is searched one word at a time and the titles are checked against the whole name.
    """
    merged, errors, queries = {}, [], 0
    for name in names:
        for query in dict.fromkeys(name.split()):
            if len(query) < 2:
                continue
            queries += 1
            try:
                found = search_reports(query)
            except requests.RequestException as exc:
                errors.append(f'{query}: {type(exc).__name__}')
                continue
            for report in found:
                if names_the_stock(report['title'], name):
                    merged.setdefault(report['id'], report)
    if errors and not merged and len(errors) == queries:
        raise RuntimeError('한경 컨센서스에 연결하지 못했습니다 (' + ', '.join(errors) + ')')
    return sorted(merged.values(), key=lambda r: (r['date'], r['id']), reverse=True)


# ───────────────────────────── page ─────────────────────────────

def overview(ticker):
    from .research import research_symbol
    named = names(ticker)
    terms = [t for t in dict.fromkeys([named['ko'], named['en']]) if t]
    out = {'ticker': ticker, 'names': named, 'searched': terms}
    try:
        out['street'] = _cached(('street', ticker), lambda: street(research_symbol(ticker)))
    except Exception as exc:
        out['street'], out['streetError'] = None, f'{type(exc).__name__}: {exc}'[:300]
    try:
        out['reports'] = _cached(('reports', ticker, tuple(terms)), lambda: korean_reports(terms)) if terms else []
    except Exception as exc:
        out['reports'], out['reportsError'] = [], str(exc)[:300]
    return out
