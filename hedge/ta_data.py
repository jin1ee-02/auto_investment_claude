"""Data the stock TradingAgents vendors miss, plugged into its vendor router by the research worker.

The upstream graph is left as it is; only what three tools return changes:

- get_news: SEC filings (8-K items with their text, a late-filing notice's reason), Google News
  headlines, and Yahoo news when Yahoo answers. Yahoo alone left a run blind whenever it was down.
- get_fundamentals: Yahoo's profile (market cap, multiples) plus what the company filed after its
  latest 10-Q/10-K: an earnings release, a late-filing notice. The statements tool stops at the
  last periodic report, so results announced since then were invisible. Then price-risk figures
  computed by code from daily closes (returns against SPY, volatility, beta, VaR, drawdowns), so
  the reports quote measured numbers: the risk debaters have no tools and only read the reports,
  and before this every risk figure in them was the model's own estimate.
- get_insider_transactions: SEC Form 4 rows dated by when they were filed, then Yahoo.

Everything is point-in-time: nothing filed or published after the analysis date is served.

TradingAgents also decides whether a run is historical by the machine's local date. Here that is
Korea, a day ahead of the US market date the analysis is dated with, so every same-day run was
treated as a past one and live-only data (valuation, insider trades, prediction markets) was
withheld. `install` makes its "today" the US market date.
"""
import html
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import quote

import requests

from . import config

TOOL_VENDORS = {
    'get_news': 'hedge',
    'get_fundamentals': 'hedge',
    'get_insider_transactions': 'sec_form4,yfinance',
}

SEC_ARCHIVES = 'https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/'
SUBMISSIONS = 'https://data.sec.gov/submissions/CIK{cik}.json'
GOOGLE_NEWS = 'https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en'

NEWS_FILING_DAYS = 45       # SEC filings shown with the news, back from the window's end
INSIDER_DAYS = 180
MAX_FORM4 = 20
EXCERPT_CHARS = 1500
RELEASE_CHARS = 8000

# Forms worth a trader's attention. Form 4/144 go to the insider tool.
NEWS_FORMS = ('8-K', '8-K/A', '6-K', 'NT 10-Q', 'NT 10-K', 'NT 20-F', '10-Q', '10-K', '20-F',
              'SC 13D', 'SC 13D/A', 'S-1', 'S-3')
PERIODIC = ('10-Q', '10-K', '20-F', '10-Q/A', '10-K/A')
LATE_NOTICE = ('NT 10-Q', 'NT 10-K', 'NT 20-F')

ITEMS_8K = {
    '1.01': 'material agreement', '1.02': 'material agreement terminated', '1.03': 'bankruptcy',
    '1.05': 'cybersecurity incident', '2.01': 'acquisition or disposition completed',
    '2.02': 'results of operations (earnings)', '2.03': 'new debt obligation',
    '2.04': 'debt acceleration', '2.05': 'exit or restructuring costs', '2.06': 'material impairment',
    '3.01': 'delisting or listing-rule notice', '3.02': 'unregistered equity sale',
    '3.03': 'change to holders\' rights', '4.01': 'auditor change',
    '4.02': 'prior financial statements no longer reliable', '5.01': 'change in control',
    '5.02': 'director or officer departure / appointment', '5.03': 'charter or bylaw amendment',
    '5.07': 'shareholder vote results', '7.01': 'Regulation FD disclosure', '8.01': 'other events',
    '9.01': 'exhibits',
}
TX_CODES = {
    'P': 'open-market purchase', 'S': 'open-market sale', 'A': 'grant/award', 'M': 'option exercise',
    'F': 'shares withheld for tax', 'G': 'gift', 'D': 'disposed to issuer', 'C': 'conversion',
    'X': 'option exercise', 'J': 'other',
}


# ───────────────────────────── installation ─────────────────────────────

def install():
    """Register the vendors and line TradingAgents' "today" up with the US market date."""
    from tradingagents.dataflows import date_window, router
    import tradingagents.graph.trading_graph as trading_graph

    date_window.get_current_date = config.us_today   # read by is_historical at call time
    trading_graph.get_current_date = config.us_today
    router.VENDOR_METHODS['get_news']['hedge'] = get_news
    router.VENDOR_METHODS['get_fundamentals']['hedge'] = get_fundamentals
    router.VENDOR_METHODS['get_insider_transactions']['sec_form4'] = get_insider_transactions


# ───────────────────────────── SEC access ─────────────────────────────

def _sec_headers():
    # EDGAR refuses some User-Agents outright; TradingAgents' own one is accepted, and its
    # SEC_EDGAR_USER_AGENT setting applies here too.
    from tradingagents.dataflows.vendors.sec_edgar import _user_agent
    return {'User-Agent': _user_agent()}


@lru_cache(maxsize=256)
def _sec_get(url):
    """One SEC document's text. SEC allows ten requests a second; this stays well under."""
    from tradingagents.dataflows.errors import VendorUnavailableError
    time.sleep(0.12)
    try:
        response = requests.get(url, headers=_sec_headers(), timeout=20)
        response.raise_for_status()
    except requests.RequestException as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        raise VendorUnavailableError(f'SEC request failed ({status or type(exc).__name__})') from exc
    return response.text


def _cik(ticker):
    from tradingagents.dataflows.vendors.sec_edgar import cik_for
    try:
        return cik_for(ticker)
    except Exception:
        return None


def company_name(ticker):
    """The SEC filer name in plain words ("NVIDIA CORP" -> "NVIDIA"), or None for a non-US filer."""
    from tradingagents.dataflows.vendors.sec_edgar import _TICKERS_URL, _cached_json
    try:
        table = _cached_json(_TICKERS_URL, 'company_tickers.json')
    except Exception:
        return None
    wanted = ticker.strip().upper()
    title = next((e.get('title', '') for e in table.values() if e.get('ticker', '').upper() == wanted), '')
    return clean_name(title) or None


def clean_name(title):
    words = re.sub(r'/[A-Z]{2}/?$', '', title.strip()).replace(',', ' ').split()
    suffixes = {'INC', 'INC.', 'CORP', 'CORP.', 'CORPORATION', 'CO', 'CO.', 'LTD', 'LTD.', 'PLC', 'LLC',
                'HOLDINGS', 'HOLDING', 'GROUP', 'SA', 'NV', 'AG', 'THE', 'COMPANY', 'LP', 'L.P.'}
    while words and words[-1].upper() in suffixes:
        words.pop()
    return ' '.join(words)


def filings(ticker, as_of, since=None, forms=None):
    """The filer's recent filings filed on or before `as_of` (and on or after `since`), newest first."""
    import json
    cik = _cik(ticker)
    if cik is None:
        return None
    recent = json.loads(_sec_get(SUBMISSIONS.format(cik=cik)))['filings']['recent']
    out = []
    for i, form in enumerate(recent['form']):
        filed = recent['filingDate'][i]
        if filed > as_of or (since and filed < since) or (forms and form not in forms):
            continue
        accession = recent['accessionNumber'][i]
        out.append({
            'form': form, 'filed': filed, 'reportDate': recent['reportDate'][i],
            'items': [code for code in (recent['items'][i] or '').split(',') if code],
            'accession': accession, 'doc': recent['primaryDocument'][i],
            'base': SEC_ARCHIVES.format(cik=int(cik), folder=accession.replace('-', '')),
        })
    return out


def html_text(raw):
    raw = re.sub(r'(?is)^.*?<body[^>]*>', '', raw, count=1) if '<body' in raw[:5000].lower() else raw
    raw = re.sub(r'(?is)<(script|style)\b.*?</\1>', ' ', raw)
    raw = re.sub(r'(?is)<ix:header>.*?</ix:header>', ' ', raw)   # inline XBRL facts, not prose
    raw = re.sub(r'<[^>]+>', ' ', raw)
    return re.sub(r'\s+', ' ', html.unescape(raw)).strip()


def excerpt(filing, text):
    """The part of a filing that says what happened, without the cover page."""
    if filing['form'].startswith('NT '):
        at = text.upper().find('NARRATIVE')
        body = text[at + len('NARRATIVE'):] if at >= 0 else text
        body = re.sub(r'^\s*State below in reasonable detail.*?time period\.\s*', '', body)   # the form's own prompt
        cut = body.upper().find('PART IV')
        return (body[:cut] if cut > 0 else body).strip()[:EXCERPT_CHARS * 2]
    codes = [c for c in filing['items'] if c != '9.01']
    if codes:
        at = text.find(f'Item {codes[0]}')
        if at < 0:
            at = text.upper().find(f'ITEM {codes[0]}')
        if at >= 0:
            body = text[at:]
            end = body.find('Item 9.01')
            return (body[:end] if end > 0 else body)[:EXCERPT_CHARS].strip()
    return ''


def exhibit(filing, kind='EX-99.1'):
    """URL of a filing's exhibit of type `kind`, from the filing index."""
    index = _sec_get(f"{filing['base']}{filing['accession']}-index.html")
    for href, doc_type in re.findall(r'href="([^"]+)">[^<]*</a></td>\s*<td[^>]*>([^<]*)</td>', index):
        if doc_type.strip() == kind:
            return 'https://www.sec.gov' + href if href.startswith('/') else href
    return None


def describe(filing):
    if filing['form'].startswith('8-K'):
        items = ', '.join(f"{c} {ITEMS_8K.get(c, '')}".strip() for c in filing['items'] if c != '9.01')
        return f"{filing['form']} ({items or 'no item listed'})"
    if filing['form'] in LATE_NOTICE:
        # reportDate on a late notice is its filing date, not the period the report covers
        return f"{filing['form']} — notice that the {filing['form'][3:]} will be filed late"
    return filing['form']


# ───────────────────────────── news ─────────────────────────────

def sec_news(ticker, start_date, end_date):
    """Material filings in the NEWS_FILING_DAYS before `end_date`, with what each says."""
    since = (datetime.strptime(end_date, '%Y-%m-%d') - timedelta(days=NEWS_FILING_DAYS)).strftime('%Y-%m-%d')
    found = filings(ticker, end_date, since=min(since, start_date), forms=NEWS_FORMS)
    if found is None:
        return None
    if not found:
        return f'No 8-K, late-filing notice or periodic report filed {since}..{end_date}.'
    lines = []
    for i, filing in enumerate(found):
        lines.append(f"- {filing['filed']} · {describe(filing)}")
        wants_text = filing['form'].startswith(('8-K', 'NT ', '6-K')) and i < 8
        if wants_text:
            try:
                if '2.02' in filing['items']:
                    # The 8-K body only says a release is attached; the release has the numbers.
                    url = exhibit(filing) or filing['base'] + filing['doc']
                    text = html_text(_sec_get(url))[:EXCERPT_CHARS]
                else:
                    text = excerpt(filing, html_text(_sec_get(filing['base'] + filing['doc'])))
            except Exception:
                text = ''
            if text:
                lines.append(f'  > {text}')
    return '\n'.join(lines)


def google_news(ticker, start_date, end_date, limit):
    """Headlines Google News dates inside the window, newest first."""
    from tradingagents.dataflows.date_window import in_window
    from tradingagents.dataflows.errors import VendorUnavailableError
    name = company_name(ticker)
    base = ticker.split('.')[0]
    query = f'"{name}" OR {base}' if name and name.upper() != base.upper() else base
    before = (datetime.strptime(end_date, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
    url = GOOGLE_NEWS.format(q=quote(f'{query} after:{start_date} before:{before}'))
    try:
        response = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=20)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.RequestException, ET.ParseError) as exc:
        raise VendorUnavailableError(f'Google News request failed ({type(exc).__name__})') from exc
    start_dt, end_dt = datetime.strptime(start_date, '%Y-%m-%d'), datetime.strptime(end_date, '%Y-%m-%d')
    items = []
    for item in root.iter('item'):
        try:
            published = parsedate_to_datetime(item.findtext('pubDate') or '')
        except (TypeError, ValueError):
            continue
        if not in_window(published, start_dt, end_dt):
            continue
        title = html.unescape(item.findtext('title') or '').strip()
        source = (item.findtext('source') or '').strip()
        if source and title.endswith(f' - {source}'):
            title = title[: -len(source) - 3]
        items.append((published, title, source))
    items.sort(key=lambda row: row[0], reverse=True)
    seen, lines = set(), []
    for published, title, source in items:
        if title.lower() in seen:
            continue
        seen.add(title.lower())
        lines.append(f"- {published:%Y-%m-%d} · {source or 'unknown source'} · {title}")
        if len(lines) >= limit:
            break
    return lines


def get_news(ticker, start_date, end_date):
    from tradingagents.dataflows.config import get_config
    from tradingagents.dataflows.errors import VendorUnavailableError
    from tradingagents.dataflows.vendors.yahoo.news import get_news_yfinance
    limit = get_config().get('news_article_limit', 20)
    sections, failures = [], []

    try:
        sec = sec_news(ticker, start_date, end_date)
        if sec:
            sections.append(f'### SEC filings (filed up to {end_date}; the company\'s own disclosures)\n{sec}')
    except Exception as exc:
        failures.append(f'SEC filings: {exc}')

    try:
        headlines = google_news(ticker, start_date, end_date, limit)
        sections.append(f'### Google News headlines, {start_date}..{end_date} (titles only)\n'
                        + ('\n'.join(headlines) if headlines else 'No headline found in this window.'))
    except Exception as exc:
        failures.append(f'Google News: {exc}')

    try:
        sections.append(f'### Yahoo Finance\n{get_news_yfinance(ticker, start_date, end_date)}')
    except Exception as exc:
        failures.append(f'Yahoo Finance: {exc}')

    if not sections:
        raise VendorUnavailableError('; '.join(failures))
    note = f"\n\n(Unavailable this run, which is not an absence of news: {'; '.join(failures)})" if failures else ''
    return f'## News for {ticker}, {start_date} to {end_date}\n\n' + '\n\n'.join(sections) + note


# ───────────────────────────── fundamentals ─────────────────────────────

def since_last_report(ticker, as_of):
    """What the company filed after its latest 10-Q/10-K: the results release and any late notice."""
    found = filings(ticker, as_of)
    if not found:
        return None
    last = next((f for f in found if f['form'] in PERIODIC), None)
    newer = [f for f in found if last is None or f['filed'] > last['filed']]
    parts = []
    if last:
        parts.append(f"Latest periodic report: {last['form']} for the period ended {last['reportDate']}, "
                     f"filed {last['filed']}. Statement tools stop there.")
    for filing in newer:
        if filing['form'] in LATE_NOTICE:
            text = excerpt(filing, html_text(_sec_get(filing['base'] + filing['doc'])))
            parts.append(f"{filing['filed']} · {describe(filing)}\n> {text}")
    release = next((f for f in newer if f['form'].startswith('8-K') and '2.02' in f['items']), None)
    if release:
        url = exhibit(release) or release['base'] + release['doc']
        text = html_text(_sec_get(url))[:RELEASE_CHARS]
        parts.append(f"{release['filed']} · earnings release (8-K Item 2.02, Exhibit 99.1), unaudited and "
                     f"newer than the statements above:\n{text}")
    if not newer:
        return None
    return '## Filed since the latest 10-Q/10-K (SEC)\n\n' + '\n\n'.join(parts)


def get_fundamentals(ticker, as_of_date=None):
    from tradingagents.dataflows.vendors.yahoo.fundamentals import get_fundamentals as yahoo
    as_of = as_of_date or config.us_today()
    parts, error = [], None
    try:
        parts.append(yahoo(ticker, as_of_date))
    except Exception as exc:
        error = exc
        parts.append(f'(Yahoo profile unavailable this run: {exc}. This is not an absence of data.)')
    added = []
    for section in (since_last_report, risk_section):
        try:
            text = section(ticker, as_of)
        except Exception:
            text = None
        if text:
            added.append(text)
    if not added and error is not None:
        raise error
    return '\n\n'.join(parts + added)


# ───────────────────────────── price risk ─────────────────────────────
# Conventions follow TradingAgents 1.0's compute/risk.ts (Apache-2.0): simple daily returns of
# adjusted closes; volatility is their sample standard deviation times sqrt(252); VaR and expected
# shortfall are historical, one day, at 95%, stated as losses; a figure needs enough returns to mean
# something and is left out with the reason otherwise.

BENCHMARK = 'SPY'
YEAR = 252                  # sessions in the window the figures are measured over
LEAST = {'volatility': 20, 'var': 100, 'beta': 60}
SPLIT_LIKE = -0.45          # a daily fall this deep in adjusted closes is more likely bad data
WINDOWS = (('1 month', 1), ('3 months', 3), ('6 months', 6), ('year to date', None), ('1 year', 12))


def _pct(value, sign=True):
    return f'{value * 100:+.1f}%' if sign else f'{value * 100:.1f}%'


def _day(ts):
    return ts.strftime('%Y-%m-%d')


def window_start(end, months):
    """The calendar day a window ending on `end` starts on (None months: the year to date)."""
    import pandas as pd
    if months is None:
        return pd.Timestamp(end.year - 1, 12, 31)
    return end - pd.DateOffset(months=months)


def period_return(closes, start):
    """The return from the last close on or before `start` to the last close; None without one."""
    base = closes[closes.index <= start]
    return None if base.empty else closes.iloc[-1] / base.iloc[-1] - 1


def max_drawdown(closes):
    """(depth, peak date, trough date, recovery date or None) of the deepest fall from a running high."""
    falls = closes / closes.cummax() - 1
    trough = falls.idxmin()
    depth = falls.loc[trough]
    if depth >= 0:
        return None
    peak = closes.loc[:trough].idxmax()
    back = closes.loc[trough:]
    back = back[back >= closes.loc[peak]]
    return depth, peak, trough, back.index[0] if len(back) else None


def _drawdown_line(label, closes):
    found = max_drawdown(closes)
    if not found:
        return f'- Max drawdown, {label}: none (every close was a new high)'
    depth, peak, trough, recovered = found
    status = (f'recovered {_day(recovered)}' if recovered is not None
              else f'not recovered; the last close is {_pct(closes.iloc[-1] / closes.loc[peak] - 1)} from that peak')
    return f'- Max drawdown, {label}: {_pct(depth)} (peak {_day(peak)}, trough {_day(trough)}; {status})'


def price_risk(symbol, closes, benchmark=None, as_of=None):
    """Price-risk figures of `closes` (a date-indexed Series of adjusted closes, oldest first) as text.

    `benchmark` is SPY's closes over the same history; returns, volatility and beta are set against it.
    The figures are measured over the last YEAR sessions; one drawdown also over all of `closes`.
    """
    closes = closes.dropna()
    closes = closes[closes > 0]
    if len(closes) < 2:
        return None
    year = closes.iloc[-(YEAR + 1):]
    daily = year.pct_change().dropna()
    n = len(daily)
    end = year.index[-1]
    lines = [
        f'## Price risk, computed from daily closes ({symbol})',
        '',
        f'Computed by code from Yahoo daily closes adjusted for splits and dividends, {_day(year.index[0])}..{_day(end)} '
        f'({n} daily returns{f"; analysis date {as_of}" if as_of else ""}). Quote these figures rather than '
        'estimating your own. They measure the past window and are not a forecast.',
        '',
        f'- Last close: {year.iloc[-1]:.2f} on {_day(end)}; 1-year range {year.min():.2f} to {year.max():.2f} '
        f'({_pct(year.iloc[-1] / year.max() - 1)} from the high)',
    ]
    notes = []

    bench = None
    if benchmark is not None:
        bench = benchmark.dropna()
        bench = bench[(bench > 0) & (bench.index <= end)]
        if bench.empty:
            bench = None
    returns = []
    for label, months in WINDOWS:
        start = window_start(end, months)
        if start < closes.index[0]:
            continue
        mine = period_return(closes, start)
        if mine is None:
            continue
        theirs = period_return(bench, start) if bench is not None else None
        returns.append(f'{label} {_pct(mine)}' + (
            f' ({BENCHMARK} {_pct(theirs)}, excess {(mine - theirs) * 100:+.1f}pp)' if theirs is not None else ''))
    if returns:
        lines.append('- Returns: ' + '; '.join(returns))

    if n >= LEAST['volatility']:
        vol = daily.std() * YEAR ** 0.5
        recent = daily.iloc[-20:].std() * YEAR ** 0.5
        text = f'- Volatility, annualized: {_pct(vol, False)} over the window; {_pct(recent, False)} over the last 20 sessions'
        if bench is not None:
            bench_daily = bench.loc[bench.index >= year.index[0]].pct_change().dropna()
            if len(bench_daily) >= LEAST['volatility']:
                text += f'; {BENCHMARK} {_pct(bench_daily.std() * YEAR ** 0.5, False)} over the same window'
        lines.append(text)
    else:
        notes.append(f'volatility needs at least {LEAST["volatility"]} daily returns; there are {n}')

    if bench is not None:
        both = (year.to_frame('asset').join(bench.rename('bench'), how='inner').pct_change().dropna())
        if len(both) >= LEAST['beta']:
            cov = both.cov()
            beta = cov.loc['asset', 'bench'] / cov.loc['bench', 'bench']
            corr = both['asset'].corr(both['bench'])
            lines.append(f'- Beta against {BENCHMARK}: {beta:.2f} (correlation {corr:.2f}, R² {corr * corr:.2f}; '
                         f'{len(both)} shared daily returns)')
        else:
            notes.append(f'beta needs at least {LEAST["beta"]} daily returns shared with {BENCHMARK}; there are {len(both)}')

    if n >= LEAST['var']:
        worst = daily.sort_values()
        k = -(-n * 5 // 100)                  # ceil(5% of n)
        lines.append(f'- One-day loss at 95% (historical): VaR {_pct(-worst.iloc[k - 1], False)}, '
                     f'expected shortfall {_pct(-worst.iloc[:k].mean(), False)} (mean of the {k} worst days)')
    else:
        notes.append(f'VaR and expected shortfall need at least {LEAST["var"]} daily returns; there are {n}')

    lines.append(_drawdown_line('1 year', year))
    if closes.index[0] < year.index[0] and max_drawdown(closes) != max_drawdown(year):
        lines.append(_drawdown_line(f'since {_day(closes.index[0])}', closes))
    if n:
        lines.append(f'- Worst day: {_pct(daily.min())} on {_day(daily.idxmin())}; '
                     f'best day: {_pct(daily.max())} on {_day(daily.idxmax())}')
    for day, move in daily[daily <= SPLIT_LIKE].items():
        notes.append(f'the {_pct(move)} move on {_day(day)} looks like an unadjusted split or a data error')
    if notes:
        lines.append('- Not computed or to check: ' + '; '.join(notes))
    return '\n'.join(lines)


def _closes(symbol, as_of):
    import pandas as pd
    from tradingagents.dataflows.vendors.yahoo.ohlcv import load_ohlcv
    data = load_ohlcv(symbol, as_of, fill_gaps=False)    # rows after as_of are already cut
    return pd.Series(data['Close'].to_numpy(dtype=float), index=pd.DatetimeIndex(data['Date']))


def next_earnings(symbol, as_of):
    """Yahoo's next scheduled earnings date, for a run dated today only: the calendar is live."""
    from tradingagents.dataflows.date_window import is_historical
    if is_historical(as_of):
        return None
    import yfinance as yf
    dates = (yf.Ticker(symbol).calendar or {}).get('Earnings Date') or []
    ahead = sorted(d.isoformat() for d in dates if d.isoformat() >= as_of)
    return ahead[0] if ahead else None


def risk_section(ticker, as_of):
    closes = _closes(ticker, as_of)
    try:
        benchmark = None if ticker.upper() == BENCHMARK else _closes(BENCHMARK, as_of)
    except Exception:
        benchmark = None
    text = price_risk(ticker, closes, benchmark, as_of)
    if not text:
        return None
    try:
        earnings = next_earnings(ticker, as_of)
    except Exception:
        earnings = None
    if earnings:
        text += f'\n- Next scheduled earnings date (Yahoo calendar): {earnings}'
    return text


# ───────────────────────────── insider trades ─────────────────────────────

def _value(node, path):
    found = node.find(path)
    if found is None:
        return ''
    inner = found.find('value')
    return ((inner if inner is not None else found).text or '').strip()


def form4_rows(xml_text, filed):
    root = ET.fromstring(xml_text)
    owners = root.findall('reportingOwner')
    name = ' / '.join(_value(o, 'reportingOwnerId/rptOwnerName') for o in owners) or 'unknown'
    roles = []
    for owner in owners[:1]:
        rel = owner.find('reportingOwnerRelationship')
        if rel is None:
            continue
        if _value(rel, 'officerTitle'):
            roles.append(_value(rel, 'officerTitle'))
        if _value(rel, 'isDirector') in ('1', 'true'):
            roles.append('Director')
        if _value(rel, 'isTenPercentOwner') in ('1', 'true'):
            roles.append('10% owner')
    rows = []
    for tx in root.findall('nonDerivativeTable/nonDerivativeTransaction'):
        code = _value(tx, 'transactionCoding/transactionCode')
        rows.append({
            'filed': filed, 'traded': _value(tx, 'transactionDate'), 'insider': name,
            'role': ', '.join(roles) or 'insider', 'code': code, 'meaning': TX_CODES.get(code, code),
            'shares': _value(tx, 'transactionAmounts/transactionShares'),
            'price': _value(tx, 'transactionAmounts/transactionPricePerShare'),
            'side': _value(tx, 'transactionAmounts/transactionAcquiredDisposedCode'),
            'after': _value(tx, 'postTransactionAmounts/sharesOwnedFollowingTransaction'),
            'ownership': _value(tx, 'ownershipNature/directOrIndirectOwnership'),
        })
    return rows


def get_insider_transactions(symbol, as_of_date=None):
    from tradingagents.dataflows.errors import NoMarketDataError
    as_of = as_of_date or config.us_today()
    since = (datetime.strptime(as_of, '%Y-%m-%d') - timedelta(days=INSIDER_DAYS)).strftime('%Y-%m-%d')
    found = filings(symbol, as_of, since=since, forms=('4', '4/A', '144'))
    if found is None:
        raise NoMarketDataError(symbol, symbol, 'not a US SEC filer')
    form4 = [f for f in found if f['form'] in ('4', '4/A')][:MAX_FORM4]
    rows = []
    for filing in form4:
        xml_doc = filing['doc'].split('/')[-1]   # primaryDocument points at the XSL rendering
        try:
            rows += form4_rows(_sec_get(filing['base'] + xml_doc), filing['filed'])
        except Exception:
            continue
    planned = [f['filed'] for f in found if f['form'] == '144']
    lines = [f'# Insider transactions for {symbol}, Form 4 filed {since}..{as_of} (SEC, dated by filing)',
             'Filed,Traded,Insider,Role,Code,Meaning,Shares,Price,Acquired(A)/Disposed(D),Owned after,Direct(D)/Indirect(I)']
    lines += [','.join(str(r[k]).replace(',', ' ') for k in
                       ('filed', 'traded', 'insider', 'role', 'code', 'meaning', 'shares', 'price', 'side', 'after', 'ownership'))
              for r in rows]
    if not rows:
        lines.append('No Form 4 transaction filed in this period.')
    if planned:
        lines.append(f"\nForm 144 (notice of a planned sale) filed on: {', '.join(planned)}")
    return '\n'.join(lines)
