"""Quarter-over-quarter portfolio changes and cross-fund consensus.

13F tables are quarter-end snapshots, so "bought/sold this quarter" is the difference
between two snapshots. Three things keep that difference honest:

* stock splits  - a 2:1 split looks like every holder doubling. Detected across all
                  stored funds and the previous share count is adjusted.
* tiny changes  - index-like rebalancing below `min_change` percent counts as HOLD; the
                  consensus view also drops trades worth less than `min_weight`% of the book.
* options       - PUT/CALL rows are shown per fund but never count as buying or selling.
"""
import functools
import math
import statistics
import threading

from . import db
from .sources import period_label, previous_period

# Forward splits (new shares per old) and reverse splits (1-for-N).
SPLIT_FACTORS = [1.5, 2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50]
SPLIT_FACTORS += [1 / n for n in (2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 100)]

_version = 0            # holdings, filings, splits: everything
_history_version = 0    # the long 13F record in `history`, which only cost basis and holding periods read
_version_lock = threading.Lock()


def invalidate(history_only=False):
    """Call after any holdings write; `history_only` after writing only `history` rows.

    The long-history backfill writes for many minutes. Clearing only what reads `history` keeps
    the fund list, consensus and diffs cached while it runs.
    """
    global _version, _history_version
    with _version_lock:
        _history_version += 1
        if not history_only:
            _version += 1


def versioned(maxsize, history=False):
    """lru_cache that starts over whenever `invalidate()` is called.

    Pass `history=True` for functions that read the `history` table, so `invalidate(history_only=True)` reaches them.
    Results are shared between callers, so callers must not mutate what they get back.
    """
    def wrap(fn):
        cache = functools.lru_cache(maxsize)(lambda _v, *args: fn(*args))
        # One computation at a time per function: a request and the warm-up thread asking for the same
        # result wait for each other instead of both computing it. Calls only go down the call graph,
        # so the locks are always taken in the same order.
        lock = threading.RLock()

        @functools.wraps(fn)
        def cached(*args):
            with lock:
                return cache((_version, _history_version) if history else _version, *args)
        cached.uncached = fn
        return cached
    return wrap


def periods():
    return [r['period'] for r in db.rows('SELECT DISTINCT period FROM filings ORDER BY period DESC')]


def default_period():
    """Newest period that at least a third of the tracked funds have filed."""
    counts = db.rows('SELECT period, COUNT(*) n FROM filings GROUP BY period ORDER BY period DESC')
    if not counts:
        return None
    most = max(c['n'] for c in counts)
    for c in counts:
        if c['n'] >= max(1, most / 3):
            return c['period']
    return counts[0]['period']


def change_action(prev_shares, shares, min_change):
    """add / reduce / hold for a position held in both quarters, and the share change in percent.

    Changes smaller than `min_change` percent (index-like rebalancing) count as hold.
    """
    change = (shares / prev_shares - 1) * 100 if prev_shares else 0.0
    threshold = max(min_change, 0.01)
    return ('add' if change >= threshold else 'reduce' if change <= -threshold else 'hold'), change


def split_factor(ratios, price_ratio, min_hits=2):
    """The stock split behind a quarter's share changes, or None.

    ratios: each continuing holder's shares now / shares a quarter ago; price_ratio: the implied
    price now / a quarter ago. A split leaves value roughly where it was, so dividing the price
    move by the factor must leave an ordinary quarterly move, and a smaller one than without it.
    """
    if len(ratios) < min_hits:
        return None

    def explains_price(f):
        return 0.6 <= price_ratio * f <= 1.6 and abs(math.log(price_ratio * f)) < abs(math.log(price_ratio))

    # Most continuing holders show exactly the factor. Two thirds of holders on it puts the
    # median on it too, so only factors next to the median need the full count.
    mid = statistics.median(ratios)
    for f in SPLIT_FACTORS:
        if abs(mid / f - 1) >= 0.01:
            continue
        hits = sum(1 for ratio in ratios if abs(ratio / f - 1) < 0.01)
        if hits >= min_hits and hits >= len(ratios) * 2 / 3 and explains_price(f):
            return f
    # Active funds trade around a split, so often only some holders show the factor, and only
    # roughly (AAPL 4:1 in 2020: 3.85 and 4.16 next to 0.79 and 2.22). For a forward split of 3 or
    # more the price must also have fallen by more than half, which trading noise does not do, so a
    # looser match is safe there: a third of holders within 5% of the factor, and more of them
    # than holders who kept their shares. Halving or doubling is left to the exact rule above:
    # among small caps with a few holders, trims of half during a rally look just like a 1:2.
    unchanged = sum(1 for ratio in ratios if abs(ratio - 1) < 0.05)
    best, best_hits = None, 0
    for f in SPLIT_FACTORS:
        if f < 3 or not explains_price(f):
            continue
        hits = sum(1 for ratio in ratios if abs(ratio / f - 1) < 0.05)
        if hits >= min_hits and hits * 3 >= len(ratios) and hits > unchanged and hits > best_hits:
            best, best_hits = f, hits
    return best


@versioned(maxsize=1)
def known_splits():
    """Splits confirmed from market data: {key: (checked up to quarter, {quarter: factor})}."""
    out = {r['key']: (r['upto'], {}) for r in db.rows('SELECT key, upto FROM split_checks')}
    for r in db.rows('SELECT key, period, factor FROM splits'):
        out.setdefault(r['key'], ('', {}))[1][r['period']] = r['factor']
    return out


def quarter_split(key, period, ratios, price_ratio):
    """Split factor of `key` in the quarter ending `period`, or None.

    Market data decides wherever the key was looked up; the 13F rule (`split_factor`) covers
    the rest: CUSIP-only securities, tickers Yahoo does not know, and quarters after the lookup.
    """
    upto, events = known_splits().get(key, ('', {}))
    if period <= upto:
        return events.get(period)
    return split_factor(ratios, price_ratio)


@versioned(maxsize=64)
def market(prev, cur):
    """Implied quarter-end prices and split factors, pooled over every stored fund."""
    data = {}
    # Every holding of two quarters: read as plain tuples, which is several times faster than dict rows.
    for period, key, cik, value, shares in db.run(
            "SELECT period, key, cik, value, shares FROM holdings WHERE kind='' AND shares>0 AND value>0 "
            'AND period IN (?,?)', (prev, cur)):
        data.setdefault(key, {}).setdefault(period, {})[cik] = (value, shares)
    prices, splits = {}, {}
    for key, by_period in data.items():
        p = {period: statistics.median(v / s for v, s in holders.values()) for period, holders in by_period.items()}
        prices[key] = (p.get(prev), p.get(cur))
        if prev not in by_period or cur not in by_period:
            continue
        both = [by_period[cur][c][1] / by_period[prev][c][1] for c in by_period[cur] if c in by_period[prev]]
        f = quarter_split(key, cur, both, p[cur] / p[prev])
        if f:
            splits[key] = f
    return prices, splits


EMPTY_BOOK = {'stock': 0.0, 'call': 0.0, 'put': 0.0, 'positions': 0}


@versioned(maxsize=64)
def books(period):
    """{cik: {stock, call, put, positions}} for every filing of `period`.

    Weights and AUM use `stock`, the value of share positions. A 13F reports options at the value
    of the shares underneath (notional), not at what the fund paid for them, and without strike or
    expiry, so adding them to the shares would make an options-heavy fund look several times larger
    and shrink every stock's weight. Options are kept apart as `call` and `put` notional.
    """
    out = {cik: dict(EMPTY_BOOK) for (cik,) in db.run('SELECT cik FROM filings WHERE period=?', (period,))}
    for cik, kind, value, count in db.run(
            'SELECT cik, kind, SUM(value), SUM(value > 0) FROM holdings WHERE period=? GROUP BY cik, kind', (period,)):
        book = out.setdefault(cik, dict(EMPTY_BOOK))
        if kind == '':
            book['stock'], book['positions'] = value or 0.0, count or 0
        elif kind in ('CALL', 'PUT'):
            book[kind.lower()] = value or 0.0
    return out


def book(cik, period):
    return books(period).get(cik, EMPTY_BOOK)


def fund_diff(cik, period, min_change=0.0):
    """Positions of one fund at `period` compared with the previous quarter."""
    prev = previous_period(period)
    filing = db.one('SELECT * FROM filings WHERE cik=? AND period=?', (cik, period))
    if not filing:
        return None
    prev_filing = db.one('SELECT * FROM filings WHERE cik=? AND period=?', (cik, prev))
    cur_rows = {(r['key'], r['kind']): r for r in db.rows('SELECT * FROM holdings WHERE cik=? AND period=?', (cik, period))}
    prev_rows = {(r['key'], r['kind']): r for r in db.rows('SELECT * FROM holdings WHERE cik=? AND period=?', (cik, prev))}
    prices, splits = market(prev, period)
    total = book(cik, period)['stock'] or 1          # weights are shares of the stock book; options read against it too
    prev_total = (book(cik, prev)['stock'] if prev_filing else 0) or 1
    positions = []
    for ident in cur_rows.keys() | prev_rows.keys():
        now, was = cur_rows.get(ident), prev_rows.get(ident)
        key, kind = ident
        ref = now or was
        split = splits.get(key, 1) if kind == '' else 1
        shares = now['shares'] if now else 0
        value = now['value'] if now else 0
        prev_shares = was['shares'] * split if was else 0
        prev_value = was['value'] if was else 0
        change = None
        if not prev_filing:
            action = 'hold'
        elif not was:
            action = 'new'
        elif not now:
            action, change = 'exit', -100.0
        else:
            action, change = change_action(prev_shares, shares, min_change)
        if action == 'exit':
            trade_value = -prev_value
        elif action == 'new':
            trade_value = value
        elif shares and action in ('add', 'reduce'):
            trade_value = (shares - prev_shares) * (value / shares)
        else:
            trade_value = 0
        weight = value / total * 100
        prev_weight = prev_value / prev_total * 100 if prev_filing else None
        positions.append({
            'key': key, 'kind': kind, 'ticker': ref['ticker'], 'cusip': ref['cusip'], 'name': ref['name'], 'cls': ref['cls'],
            'value': value, 'shares': shares, 'weight': weight,
            'prevValue': prev_value, 'prevShares': prev_shares, 'prevWeight': prev_weight,
            'weightDelta': weight - prev_weight if prev_weight is not None else None,
            # Size of the trade itself as a share of last quarter's stock book: price moves drop out.
            'tradeWeight': trade_value / prev_total * 100 if prev_filing else None,
            'changePct': change, 'action': action, 'tradeValue': trade_value, 'split': split if split != 1 else None,
        })
    positions.sort(key=lambda p: (-p['value'], -p['prevValue']))
    return {'filing': filing, 'prevFiling': prev_filing, 'period': period, 'prevPeriod': prev, 'positions': positions}


def copy_return(cik, period):
    """Return of holding last quarter's long book unchanged through this quarter.

    Uses implied quarter-end prices (value / shares) pooled across all stored funds, so
    a position counts only when some tracked fund still reports it. Not the fund's
    actual performance: intra-quarter trades, shorts, options and cash are invisible.
    """
    prev = previous_period(period)
    prices, splits = market(prev, period)
    rows = db.rows("SELECT key, value FROM holdings WHERE cik=? AND period=? AND kind=''", (cik, prev))
    covered = gain = 0.0
    for r in rows:
        p0, p1 = prices.get(r['key'], (None, None))
        if not p0 or not p1:
            continue
        ratio = p1 / p0 * splits.get(r['key'], 1)
        if not 0.2 <= ratio <= 5:      # unexplained jump: corporate action we cannot see
            continue
        covered += r['value']
        gain += r['value'] * (ratio - 1)
    total = sum(r['value'] for r in rows)
    if not covered or covered < total * 0.5:
        return None
    return {'returnPct': gain / covered * 100, 'coveragePct': covered / total * 100}


BENCHMARKS = ('SPY', 'IVV', 'VOO')      # S&P 500 ETFs; the first one any tracked fund reports wins


def price_step(key, period):
    """Split-adjusted price ratio of `key` over the quarter ending `period`, or None."""
    prices, splits = market(previous_period(period), period)
    p0, p1 = prices.get(key, (None, None))
    if not p0 or not p1:
        return None
    ratio = p1 / p0 * splits.get(key, 1)
    return ratio if 0.2 <= ratio <= 5 else None


def benchmark_return(period):
    """S&P 500 price return over the quarter, from implied ETF prices in the stored 13F tables."""
    for key in BENCHMARKS:
        ratio = price_step(key, period)
        if ratio:
            return {'returnPct': (ratio - 1) * 100, 'ticker': key}
    return None


def annualise(cum_pct, quarters):
    """Chained return per year. Fewer than four quarters would turn one lucky quarter into a silly number."""
    return ((1 + cum_pct / 100) ** (4 / quarters) - 1) * 100 if quarters >= 4 else None


@versioned(maxsize=128)
def fund_history(cik):
    """Per-quarter AUM, position count and estimated return of one fund, oldest first.

    Cumulative return chains only quarters whose estimate exists; `chained` says how many,
    overall and up to each quarter, so a view of an earlier quarter can read its own chain.
    The AUM change is split into a price effect (last quarter's book times this quarter's
    estimated return) and the rest, which is net buying/selling plus whatever the estimate misses.
    """
    filings = db.rows('SELECT period, filed_at, total_value, positions FROM filings WHERE cik=? ORDER BY period', (cik,))
    have = {f['period'] for f in filings}
    out, cum, bench_cum, n = [], 1.0, 1.0, 0
    prev_total = first_linked = None
    for f in filings:
        period = f['period']
        prev = previous_period(period)
        ret = copy_return(cik, period) if prev in have else None
        bench = benchmark_return(period) if ret else None
        rows = db.rows("SELECT value FROM holdings WHERE cik=? AND period=? AND kind='' ORDER BY value DESC", (cik, period))
        b = book(cik, period)
        total = b['stock']
        q = {'period': period, 'label': period_label(period), 'filedAt': f['filed_at'], 'totalValue': total,
             'callValue': b['call'], 'putValue': b['put'], 'reportedValue': f['total_value'],
             'positions': b['positions'], 'returnPct': ret['returnPct'] if ret else None,
             'coveragePct': ret['coveragePct'] if ret else None, 'benchPct': bench['returnPct'] if bench else None,
             'top10Weight': sum(r['value'] for r in rows[:10]) / total * 100 if total else None,
             'top20Weight': sum(r['value'] for r in rows[:20]) / total * 100 if total else None,
             'prevTotalValue': prev_total if prev in have else None, 'priceEffect': None, 'netFlow': None}
        if q['prevTotalValue'] is not None and ret:
            q['priceEffect'] = q['prevTotalValue'] * ret['returnPct'] / 100
            q['netFlow'] = total - q['prevTotalValue'] - q['priceEffect']
        if ret and bench:
            n += 1
            cum *= 1 + ret['returnPct'] / 100
            bench_cum *= 1 + bench['returnPct'] / 100
            first_linked = first_linked or period
        q['chained'] = n
        q['cumPct'] = (cum - 1) * 100 if n else None
        q['benchCumPct'] = (bench_cum - 1) * 100 if n else None
        q['annualPct'] = annualise(q['cumPct'], n) if n else None
        q['benchAnnualPct'] = annualise(q['benchCumPct'], n) if n else None
        out.append(q)
        prev_total = total
    last = out[-1] if out else {}
    return {'quarters': out, 'chained': n, 'firstLinked': first_linked,
            **{k: last.get(k) for k in ('cumPct', 'benchCumPct', 'annualPct', 'benchAnnualPct')}}


def price_path(key, upto, quarters=None):
    """Implied quarter-end price of `key` for each stored period up to `upto`, on `upto`'s share basis.

    Earlier prices are divided by every split detected after them, so a 2:1 split does not
    look like a halving. Returns ({period: price or None}, {period: split factor to upto}).
    """
    quarters = quarters or [q for q in reversed(periods()) if q <= upto]
    raw, split = {}, {}
    for q in quarters:
        prices, splits = market(previous_period(q), q)
        raw[q] = prices.get(key, (None, None))[1]
        split[q] = splits.get(key, 1)
    adj, factor = {}, 1.0
    for q in reversed(quarters):
        adj[q] = factor
        factor *= split[q]
    return {q: raw[q] / adj[q] if raw[q] else None for q in quarters}, adj


def cost_basis(steps):
    """Average cost per share of the open position, buying at each quarter-end price.

    steps: [(shares, price)] oldest first, shares and prices on one split basis. Adds are bought
    at that quarter's price, trims keep the average, and a full exit starts over. None when an
    add has no price.
    """
    cost = held = 0.0
    unknown = False
    for shares, price in steps:
        if shares > held:
            if price is None:
                unknown = True
            else:
                cost += (shares - held) * price
        elif shares < held:
            cost *= shares / held
        if shares <= 0:
            cost, unknown = 0.0, False
        held = shares
    return None if unknown or held <= 0 else cost / held


@versioned(maxsize=64, history=True)
def long_positions(cik, period):
    """Holding period and estimated cost of each share position `cik` holds at `period`, over its whole 13F record.

    Reads `history`, which goes back to the fund's first 13F on 13f.info, so a position bought
    years before the recent quarters gets its real entry price rather than the first recent one.
    Prices are quarter-end prices implied by every tracked fund's value / shares, and splits come
    from `quarter_split` as in `market`: market data where it was looked up, else the 13F rule.

    Per key: heldQuarters, firstPeriod, heldSinceStart, sincePct, breakeven, basisFrom.
    basisFrom is set when the position was already open in the fund's first quarter on record:
    the cost then counts everything held at that point as bought at that quarter's price.
    """
    filed = [q for (q,) in db.run('SELECT period FROM history_filings WHERE cik=? AND period<=? ORDER BY period',
                                  (cik, period))]
    if not filed:
        return {}
    data = {}
    for key, q, holder, value, shares in db.run(
            'SELECT h.key, h.period, h.cik, h.value, h.shares FROM holdings c JOIN history h ON h.key = c.key '
            "WHERE c.cik=? AND c.period=? AND c.kind='' AND c.shares>0 AND h.period<=? AND h.value>0 AND h.shares>0",
            (cik, period, period)):
        data.setdefault(key, {}).setdefault(q, {})[holder] = (value, shares)
    return {key: _long_position(key, cik, period, filed, by_period) for key, by_period in data.items()
            if cik in by_period.get(period, {})}


def _key_prices(key, by_period):
    """Implied quarter-end prices of `key` from {quarter: {cik: (value, shares)}}, on the newest quarter's share basis.

    Returns (price per quarter, factor per quarter): shares of a quarter times its factor are on that basis.
    """
    quarters = sorted(by_period)
    raw = {q: statistics.median(v / s for v, s in holders.values()) for q, holders in by_period.items()}
    # Carry every quarter onto the newest share basis: divide by each split that came after it.
    adj, factor = {}, 1.0
    for q in reversed(quarters):
        adj[q] = factor
        prev = previous_period(q)
        if prev in by_period:
            both = [by_period[q][c][1] / by_period[prev][c][1] for c in by_period[q] if c in by_period[prev]]
            factor *= quarter_split(key, q, both, raw[q] / raw[prev]) or 1
    return {q: raw[q] / adj[q] for q in quarters}, adj


def _long_position(key, cik, period, filed, by_period, prices=None):
    price, adj = prices or _key_prices(key, by_period)
    mine ={q: holders[cik][1] * adj[q] for q, holders in by_period.items() if cik in holders}
    streak, q = [], period
    while mine.get(q):
        streak.append(q)
        q = previous_period(q)
    first = streak[-1]
    since_start = first == filed[0]
    return {'heldQuarters': len(streak), 'firstPeriod': first, 'heldSinceStart': since_start,
            'sincePct': (price[period] / price[first] - 1) * 100 if len(streak) > 1 else None,
            'breakeven': cost_basis([(mine.get(q, 0), price.get(q)) for q in filed]),
            'basisFrom': first if since_start else None}


@versioned(maxsize=128, history=True)
def position_history(cik, period):
    """For each share position held at `period`: how long it has been held and how its price moved.

    heldQuarters counts consecutive quarters back from `period`; `heldSinceStart` means the
    streak reaches the oldest filing on record, so the real holding period may be longer.
    sincePct is the split-adjusted price change since the first quarter of that streak.
    breakeven is the estimated average cost (quarter-end prices) and plPct the gain on it at `period`.
    Holding period, sincePct and breakeven come from the full 13F record (`long_positions`);
    the recent quarters in `holdings` are only the fallback.
    """
    fund_periods = [r['period'] for r in db.rows('SELECT period FROM filings WHERE cik=? AND period<=? ORDER BY period',
                                                 (cik, period))]
    quarters = [q for q in reversed(periods()) if q <= period]
    totals = {q: book(cik, q)['stock'] or 1 for q in fund_periods}
    long = long_positions(cik, period)
    weights, shares = {}, {}
    for r in db.rows("SELECT period, key, value, shares FROM holdings WHERE cik=? AND kind='' AND period<=?", (cik, period)):
        weights.setdefault(r['key'], {})[r['period']] = r['value'] / totals[r['period']] * 100
        shares.setdefault(r['key'], {})[r['period']] = r['shares']
    out = {}
    for key, w in weights.items():
        if period not in w:
            continue
        streak, p = [], period
        while p in w:
            streak.append(p)
            p = previous_period(p)
        first = streak[-1]
        ratio = 1.0
        for q in streak[:-1]:          # price moves of every quarter after the first one held
            step = price_step(key, q)
            if step is None:
                ratio = None
                break
            ratio *= step
        quarter = price_step(key, period)
        price, adj = price_path(key, period, quarters)
        cost = cost_basis([(shares[key].get(q, 0) * adj.get(q, 1), price.get(q)) for q in fund_periods])
        now = price.get(period)
        out[key] = {'heldQuarters': len(streak), 'firstPeriod': first, 'heldSinceStart': first == fund_periods[0],
                    'sincePct': (ratio - 1) * 100 if ratio is not None and len(streak) > 1 else None,
                    'quarterPricePct': (quarter - 1) * 100 if quarter else None,
                    'price': now, 'breakeven': cost, 'basisFrom': fund_periods[0] if first == fund_periods[0] else None,
                    'weights': [round(w.get(q, 0), 3) for q in fund_periods]}
        # The full 13F record, when there is one, replaces the recent-quarters estimate.
        out[key].update(long.get(key) or {})
        cost = out[key]['breakeven']
        out[key]['plPct'] = (now / cost - 1) * 100 if cost and now else None
        if out[key]['basisFrom']:
            out[key]['basisFromLabel'] = period_label(out[key]['basisFrom'])
    return {'periods': fund_periods, 'positions': out}


def position_track(cik, key, period):
    """One position over every stored quarter: price, the fund's shares, and what it did each quarter."""
    quarters = [q for q in reversed(periods()) if q <= period]
    price, adj = price_path(key, period, quarters)
    filed = {r['period'] for r in db.rows('SELECT period FROM filings WHERE cik=?', (cik,))}
    held = {r['period']: r['shares'] for r in db.rows("SELECT period, shares FROM holdings WHERE cik=? AND key=? AND kind=''",
                                                      (cik, key))}
    rows, steps, prev = [], [], None
    for q in quarters:
        sh = held.get(q, 0) * adj[q] if q in filed else None
        action = None
        if sh is not None and prev is not None:
            if prev == 0 and sh > 0:
                action = 'new'
            elif prev > 0 and sh == 0:
                action = 'exit'
            elif prev > 0:
                action = change_action(prev, sh, 1.0)[0]     # the same 1% the fund detail table uses
        elif sh:
            action = 'hold'
        if sh is not None:
            steps.append((sh, price[q]))
            prev = sh
        rows.append({'period': q, 'label': period_label(q), 'price': price[q], 'shares': sh,
                     'value': sh * price[q] if sh and price[q] else None, 'action': action, 'filed': q in filed})
    long = long_positions(cik, period).get(key)
    if long:
        return {'key': key, 'rows': rows, 'breakeven': long['breakeven'],
                'basisFromLabel': period_label(long['basisFrom']) if long['basisFrom'] else None}
    return {'key': key, 'rows': rows, 'breakeven': cost_basis(steps), 'basisFromLabel': None}


def track_record(cik, period):
    """Chained estimated return of `cik` up to `period`, for the fund list."""
    history = fund_history(cik)
    upto = [q for q in history['quarters'] if q['period'] <= period and q['chained']]
    if not upto:
        return None
    last = upto[-1]
    return {'quarters': last['chained'], 'cumPct': last['cumPct'], 'benchCumPct': last['benchCumPct'],
            'annualPct': last['annualPct'], 'from': period_label(previous_period(history['firstLinked']))}


@versioned(maxsize=512)
def fund_summary(cik, period):
    """Card data for the fund list; None for an unknown fund."""
    fund = db.one('SELECT * FROM funds WHERE cik=?', (cik,))
    if not fund:
        return None
    filing = db.one('SELECT * FROM filings WHERE cik=? AND period=?', (cik, period)) if period else None
    filed = db.rows('SELECT period, filed_at FROM filings WHERE cik=? ORDER BY period DESC', (cik,))
    out = {**fund, 'period': period, 'hasData': bool(filing), 'periods': [r['period'] for r in filed],
           'latestPeriod': filed[0]['period'] if filed else None,
           'latestLabel': period_label(filed[0]['period']) if filed else None,
           'latestFiledAt': filed[0]['filed_at'] if filed else None}
    if not filing:
        return out
    diff = fund_diff(cik, period, 1.0)
    longs = [p for p in diff['positions'] if p['kind'] == '' and p['value'] > 0]
    counts = {a: sum(1 for p in diff['positions'] if p['kind'] == '' and p['action'] == a)
              for a in ('new', 'add', 'reduce', 'exit')}
    turnover = None
    if diff['prevFiling']:
        turnover = sum(abs(p['weightDelta'] or 0) for p in diff['positions'] if p['kind'] == '') / 2
    b = book(cik, period)
    out.update({
        'totalValue': b['stock'], 'positions': b['positions'], 'filedAt': filing['filed_at'],
        'callValue': b['call'], 'putValue': b['put'], 'reportedValue': filing['total_value'],
        'source': filing['source'], 'sourceUrl': filing['source_url'],
        'prevTotalValue': book(cik, diff['prevPeriod'])['stock'] if diff['prevFiling'] else None,
        'top': [{'label': p['ticker'] or p['name'], 'weight': p['weight']} for p in longs[:5]],
        'top10Weight': sum(p['weight'] for p in longs[:10]),
        'top20Weight': sum(p['weight'] for p in longs[:20]),
        'track': track_record(cik, period),
        'counts': counts, 'turnover': turnover, 'copyReturn': copy_return(cik, period),
    })
    return out


CONSENSUS_SHARE_FLOOR = 1.0
TOP_N = 10                       # a fund's "best ideas": its largest stock positions


def _ranks(positions, field):
    """1-based rank of each held position by `field`, largest first."""
    held = sorted((p for p in positions if p[field] > 0), key=lambda p: -p[field])
    return {p['key']: i for i, p in enumerate(held, 1)}

      # share changes under 1% are rebalancing noise whatever the weight does


def consensus(ciks, period, min_weight=0.5):
    """Tickers the selected funds bought or sold together during `period`.

    Direction comes from the share count (a price move is not a trade); size is the trade's
    weight, the estimated trade value as a share of last quarter's stock book, so a fund that put
    `min_weight`%p or more of its book to work counts and a token trade does not. Unlike the
    change in weight, this ignores price: selling 12% of a position whose price rose is still a
    sale. Trades under the threshold count as hold.
    """
    funds = {f['cik']: f for f in db.rows(f'SELECT cik,name,manager FROM funds WHERE cik IN ({",".join("?" * len(ciks))})', ciks)} if ciks else {}
    table, included, missing = {}, [], []
    for cik in ciks:
        diff = fund_diff(cik, period, CONSENSUS_SHARE_FLOOR) if cik in funds else None
        if not diff or not diff['prevFiling']:
            missing.append({'cik': cik, 'name': funds.get(cik, {}).get('name', cik),
                            'reason': '이 분기 공시 없음' if not diff else '직전 분기 공시 없음'})
            continue
        included.append({'cik': cik, 'name': funds[cik]['name']})
        stocks = [p for p in diff['positions'] if p['kind'] == '']
        rank = _ranks(stocks, 'value')               # place in the fund's stock book after the quarter
        prev_rank = _ranks(stocks, 'prevValue')      # and before it
        for p in stocks:
            row = table.setdefault(p['key'], {'key': p['key'], 'ticker': p['ticker'], 'name': p['name'], 'cusip': p['cusip'],
                                              'funds': []})
            row['ticker'] = row['ticker'] or p['ticker']
            action, size = p['action'], abs(p['tradeWeight'] or 0.0)
            if action in ('new', 'add', 'exit', 'reduce') and size < min_weight:
                action = 'hold'
            # `action` is what the consensus counts; `tradeAction` is what the share count did, so a sale
            # too small to count still reads as a (small) sale rather than as "unchanged".
            row['funds'].append({'cik': cik, 'fund': funds[cik]['name'], 'action': action, 'tradeAction': p['action'],
                                 'changePct': p['changePct'],
                                 'tradeWeight': p['tradeWeight'], 'rank': rank.get(p['key']), 'prevRank': prev_rank.get(p['key']),
                                 'weight': p['weight'], 'prevWeight': p['prevWeight'], 'weightDelta': p['weightDelta'],
                                 'value': p['value'], 'tradeValue': p['tradeValue'], 'shares': p['shares'],
                                 'prevShares': p['prevShares']})
    out = []
    for row in table.values():
        f = row['funds']
        buyers = [x for x in f if x['action'] in ('new', 'add')]
        sellers = [x for x in f if x['action'] in ('exit', 'reduce')]
        if not buyers and not sellers:
            continue
        row.update({
            'buyCount': len(buyers), 'sellCount': len(sellers),
            'newCount': sum(1 for x in f if x['action'] == 'new'), 'exitCount': sum(1 for x in f if x['action'] == 'exit'),
            'holdCount': sum(1 for x in f if x['action'] == 'hold'),
            'ownerCount': sum(1 for x in f if x['value'] > 0),
            'netCount': len(buyers) - len(sellers),
            'buyTradeWeight': sum(x['tradeWeight'] or 0 for x in buyers),
            'sellTradeWeight': sum(x['tradeWeight'] or 0 for x in sellers),
            # Best ideas: buyers who now hold it in their top 10, sellers who cut it from their top 10.
            'topBuyCount': sum(1 for x in buyers if (x['rank'] or TOP_N + 1) <= TOP_N),
            'topSellCount': sum(1 for x in sellers if (x['prevRank'] or TOP_N + 1) <= TOP_N),
            'buyWeightDelta': sum(x['weightDelta'] or 0 for x in buyers),
            'sellWeightDelta': sum(x['weightDelta'] or 0 for x in sellers),
            'buyValue': sum(x['tradeValue'] for x in buyers), 'sellValue': -sum(x['tradeValue'] for x in sellers),
            'totalValue': sum(x['value'] for x in f),
        })
        row['funds'].sort(key=lambda x: -abs(x['tradeWeight'] or 0))
        out.append(row)
    out.sort(key=lambda r: (-r['netCount'], -r['buyCount'], -r['buyTradeWeight']))
    return {'period': period, 'periodLabel': period_label(period), 'prevPeriod': previous_period(period),
            'funds': included, 'missing': missing, 'minWeight': min_weight, 'rows': out}


@versioned(maxsize=64, history=True)
def stock(key, period):
    """One security across every tracked fund: who holds it at `period`, what they did, and its long ownership record.

    holders: each fund that filed for `period` and held `key` then or a quarter before (exits included),
    with its own cost basis and holding period from the full 13F record where one exists.
    history: per quarter since the oldest record, how many tracked funds held it, their shares and value,
    and the implied price, all on `period`'s share basis. Funds join the record when their 13F history starts,
    so early quarters count fewer possible holders; `filers` says how many tracked funds filed that quarter.
    """
    prev = previous_period(period)
    funds = {r['cik']: r for r in db.rows('SELECT cik, name, manager, style FROM funds')}
    totals = {c: b['stock'] or 1 for c, b in books(period).items()}
    prev_totals = {c: b['stock'] or 1 for c, b in books(prev).items()}
    cur = {r['cik']: r for r in db.rows("SELECT * FROM holdings WHERE key=? AND period=? AND kind=''", (key, period))}
    was = {r['cik']: r for r in db.rows("SELECT * FROM holdings WHERE key=? AND period=? AND kind=''", (key, prev))}
    ref = next(iter(cur.values()), None) or next(iter(was.values()), None)
    if not ref:
        return None
    prices, splits = market(prev, period)
    split = splits.get(key, 1)
    p0, p1 = prices.get(key, (None, None))
    step = price_step(key, period)

    # Full record: every tracked fund's quarters on file, and this key's holders in each.
    by_period = {}
    for q, holder, value, shares in db.run(
            'SELECT period, cik, value, shares FROM history WHERE key=? AND period<=? AND value>0 AND shares>0', (key, period)):
        by_period.setdefault(q, {})[holder] = (value, shares)
    for q, holder, value, shares in db.run(       # recent quarters the backfill has not reached yet
            "SELECT period, cik, value, shares FROM holdings WHERE key=? AND kind='' AND period<=? AND value>0 AND shares>0",
            (key, period)):
        by_period.setdefault(q, {}).setdefault(holder, (value, shares))
    filed = {}
    for holder, q in db.run('SELECT cik, period FROM history_filings WHERE period<=?', (period,)):
        filed.setdefault(holder, set()).add(q)
    for holder, q in db.run('SELECT cik, period FROM filings WHERE period<=?', (period,)):
        filed.setdefault(holder, set()).add(q)
    filed = {c: sorted(qs) for c, qs in filed.items()}
    keyed = _key_prices(key, by_period) if by_period else ({}, {})
    price, adj = keyed

    holders = []
    for cik in (cur.keys() | was.keys()) & totals.keys() & funds.keys():
        now, before = cur.get(cik), was.get(cik)
        shares = now['shares'] if now else 0
        value = now['value'] if now else 0
        prev_shares = before['shares'] * split if before else 0
        prev_value = before['value'] if before else 0
        has_prev = cik in prev_totals
        change = None
        if not has_prev:
            action = 'hold'
        elif not before:
            action = 'new'
        elif not now:
            action, change = 'exit', -100.0
        else:
            action, change = change_action(prev_shares, shares, 1.0)
        if action == 'exit':
            trade = -prev_value
        elif action == 'new':
            trade = value
        elif shares and action in ('add', 'reduce'):
            trade = (shares - prev_shares) * (value / shares)
        else:
            trade = 0
        weight = value / totals[cik] * 100
        prev_weight = prev_value / prev_totals[cik] * 100 if has_prev else None
        rank = db.one("SELECT COUNT(*) + 1 n FROM holdings WHERE cik=? AND period=? AND kind='' AND value>?",
                      (cik, period, value))['n'] if now else None
        row = {'cik': cik, 'fund': funds[cik]['name'], 'manager': funds[cik]['manager'], 'action': action,
               'changePct': change, 'shares': shares, 'prevShares': prev_shares, 'value': value, 'weight': weight,
               'prevWeight': prev_weight, 'weightDelta': weight - prev_weight if prev_weight is not None else None,
               'tradeValue': trade, 'rank': rank}
        if now and cik in by_period.get(period, {}) and filed.get(cik):
            long = _long_position(key, cik, period, filed[cik], by_period, keyed)
            cost = long['breakeven']
            row.update(heldQuarters=long['heldQuarters'], heldSinceStart=long['heldSinceStart'],
                       firstLabel=period_label(long['firstPeriod']), breakeven=cost,
                       basisFromLabel=period_label(long['basisFrom']) if long['basisFrom'] else None,
                       plPct=(price[period] / cost - 1) * 100 if cost and price.get(period) else None)
        holders.append(row)
    holders.sort(key=lambda h: (-h['value'], -h['prevShares'], h['fund']))

    filers = {}
    for qs in filed.values():
        for q in qs:
            filers[q] = filers.get(q, 0) + 1
    history = []
    for q in sorted(by_period):
        mine = {c: vs for c, vs in by_period[q].items() if c in funds}
        history.append({'period': q, 'label': period_label(q), 'holders': len(mine), 'filers': filers.get(q),
                        'shares': sum(s for _, s in mine.values()) * adj[q], 'value': sum(v for v, _ in mine.values()),
                        'price': price.get(q)})
    held_now = [h for h in holders if h['value'] > 0]
    return {
        'key': key, 'ticker': ref['ticker'], 'name': ref['name'], 'cusip': ref['cusip'], 'cls': ref['cls'],
        'period': period, 'periodLabel': period_label(period), 'prevLabel': period_label(prev),
        'price': p1, 'quarterPricePct': (step - 1) * 100 if step else None,
        'filers': len(totals), 'holderCount': len(held_now),
        'prevHolderCount': sum(1 for c in was if c in prev_totals and c in funds),
        'buyers': sum(1 for h in holders if h['action'] in ('new', 'add')),
        'sellers': sum(1 for h in holders if h['action'] in ('reduce', 'exit')),
        'newCount': sum(1 for h in holders if h['action'] == 'new'),
        'exitCount': sum(1 for h in holders if h['action'] == 'exit'),
        'totalValue': sum(h['value'] for h in held_now), 'totalShares': sum(h['shares'] for h in held_now),
        'netTrade': sum(h['tradeValue'] for h in holders),
        'holders': holders, 'history': history,
    }


@versioned(maxsize=16)
def stock_index(period, min_change=1.0):
    """Every share position any tracked fund holds at `period` (or held a quarter before), across all funds.

    Per key: how many funds hold it now and a quarter ago (counting only funds that filed both quarters
    for the change), how many bought and sold, total value, and the average and largest weight in a holder's book.
    """
    prev = previous_period(period)
    totals = {c: b['stock'] or 1 for c, b in books(period).items()}
    prev_totals = {c: b['stock'] or 1 for c, b in books(prev).items()}
    names = dict(db.run('SELECT cik, name FROM funds'))
    _, splits = market(prev, period)
    now, before, meta = {}, {}, {}
    for cik, key, ticker, name, cusip, value, shares in db.run(
            "SELECT cik, key, ticker, name, cusip, value, shares FROM holdings WHERE period=? AND kind=''", (period,)):
        if cik in names and shares > 0:
            now.setdefault(key, {})[cik] = (value, shares)
            meta[key] = (ticker, name, cusip)
    for cik, key, ticker, name, cusip, value, shares in db.run(
            "SELECT cik, key, ticker, name, cusip, value, shares FROM holdings WHERE period=? AND kind=''", (prev,)):
        if cik in names and cik in totals and shares > 0:
            before.setdefault(key, {})[cik] = (value, shares)
            meta.setdefault(key, (ticker, name, cusip))
    out = []
    for key in now.keys() | before.keys():
        cur, was = now.get(key, {}), before.get(key, {})
        split = splits.get(key, 1)
        acts = {}
        for cik in (cur.keys() | was.keys()):
            if cik not in prev_totals:
                continue
            if cik not in was:
                acts[cik] = 'new'
            elif cik not in cur:
                acts[cik] = 'exit'
            else:
                acts[cik] = change_action(was[cik][1] * split, cur[cik][1], min_change)[0]
        weights = {cik: v / totals[cik] * 100 for cik, (v, _) in cur.items()}
        top = max(weights, key=weights.get) if weights else None
        ticker, name, cusip = meta[key]
        out.append({
            'key': key, 'ticker': ticker, 'name': name, 'cusip': cusip,
            'holders': len(cur), 'prevHolders': sum(1 for c in was if c in prev_totals),
            'buyers': sum(1 for a in acts.values() if a in ('new', 'add')),
            'sellers': sum(1 for a in acts.values() if a in ('reduce', 'exit')),
            'newCount': sum(1 for a in acts.values() if a == 'new'),
            'exitCount': sum(1 for a in acts.values() if a == 'exit'),
            'value': sum(v for v, _ in cur.values()),
            'avgWeight': sum(weights.values()) / len(weights) if weights else None,
            'maxWeight': weights[top] if top else None, 'topHolder': names.get(top),
        })
    return {'period': period, 'periodLabel': period_label(period), 'prevLabel': period_label(prev),
            'filers': len(totals), 'rows': out}


def search(q, period, limit=10):
    """Funds and securities matching `q` (ticker, name or CUSIP), most relevant first."""
    q = q.strip()
    if not q:
        return {'funds': [], 'stocks': []}
    like = f'%{q}%'
    funds = db.rows('SELECT cik, name, manager FROM funds WHERE name LIKE ? OR manager LIKE ? OR cik=? '
                    'ORDER BY featured DESC, name LIMIT 6', (like, like, q))
    found = db.rows(
        'SELECT key, MAX(ticker) ticker, MAX(name) name, MAX(cusip) cusip, MAX(period) last, '
        'COUNT(DISTINCT CASE WHEN period=? THEN cik END) holders, SUM(CASE WHEN period=? THEN value ELSE 0 END) value '
        "FROM holdings WHERE kind='' AND (key LIKE ? OR ticker LIKE ? OR name LIKE ? OR cusip=?) GROUP BY key",
        (period, period, f'{q}%', f'{q}%', like, q.upper()))
    up = q.upper()

    def score(s):
        t = (s['ticker'] or s['key']).upper()
        return (0 if t == up else 1 if t.startswith(up) else 2, -s['holders'], -(s['value'] or 0))
    found.sort(key=score)
    return {'funds': funds, 'stocks': [{**s, 'lastLabel': period_label(s['last'])} for s in found[:limit]]}


def warm(period=None):
    """Compute the fund list for the default quarter ahead of the first request (run in a thread)."""
    period = period or default_period()
    if not period:
        return
    for (cik,) in db.run('SELECT cik FROM funds').fetchall():
        try:
            fund_summary(cik, period)
        except Exception:       # a page request will surface it
            pass
