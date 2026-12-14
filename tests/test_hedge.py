"""Offline tests: parsing, quarter diffs, consensus, order planning. No network, no broker."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ['HEDGE_DATA_DIR'] = tempfile.mkdtemp(prefix='hedge-test-')
os.environ['TOSS_CLIENT_ID'] = ''
os.environ['TOSS_CLIENT_SECRET'] = ''
os.environ['TOSS_ENABLE_LIVE'] = 'false'

from hedge import analysis, config, db, lineage, quality, research, sources, trading  # noqa: E402

config._loaded = True       # never read the real .env in tests
FIX = Path(__file__).parent / 'fixtures'
Q1, Q2 = '2026-03-31', '2026-06-30'


def put(cik, period, rows, name=None):
    """rows: (ticker, shares, value[, kind])"""
    db.run('INSERT OR IGNORE INTO funds(cik,name) VALUES(?,?)', (cik, name or f'Fund {cik}'))
    data = [{'ticker': r[0], 'cusip': 'C' + r[0], 'name': r[0] + ' INC', 'cls': 'COM', 'kind': r[3] if len(r) > 3 else '',
             'value': float(r[2]), 'shares': float(r[1])} for r in rows]
    sources.store_filing(sources.Filing(cik, period, f'{cik}{period}', '13F-HR', period, 'test', ''), sources.aggregate(data))
    analysis.invalidate()


class Base(unittest.TestCase):
    def setUp(self):
        for table in ('funds', 'filings', 'holdings', 'securities', 'research', 'orders', 'paper_positions', 'kv',
                      'history', 'history_filings', 'splits', 'split_checks', 'split_unknown', 'raw_files',
                      'filing_versions', 'holdings_versions', 'runs', 'dq_results', 'dq_events', 'dq_run_stats',
                      'stock_names'):
            db.run(f'DELETE FROM {table}')
        analysis.invalidate()


class SeedTest(Base):
    def test_new_featured_funds_arrive_once_and_removed_ones_stay_gone(self):
        from hedge import funds_seed
        original = funds_seed.FEATURED
        try:
            funds_seed.FEATURED = [('1', 'A', '', ''), ('2', 'B', '', '')]
            self.assertEqual(funds_seed.ensure_seed(), ['1', '2'])
            db.run("DELETE FROM funds WHERE cik='2'")                       # the user removes one
            funds_seed.FEATURED = [('1', 'A', '', ''), ('2', 'B', '', ''), ('3', 'C', '', '')]
            self.assertEqual(funds_seed.ensure_seed(), ['3'])
            self.assertEqual({r['cik'] for r in db.rows('SELECT cik FROM funds')}, {'1', '3'})
            self.assertEqual(funds_seed.ensure_seed(), [])
        finally:
            funds_seed.FEATURED = original

    def test_databases_seeded_before_tracking_get_only_the_new_funds(self):
        from hedge import funds_seed
        original = funds_seed.FEATURED
        try:
            db.run("INSERT INTO funds(cik,name,featured) VALUES('1','A',1)")
            db.kv_set('seeded', True)                                        # old flag, no list yet
            funds_seed.FEATURED = [('1', 'A', '', ''), ('2', 'B', '', '')]
            self.assertEqual(funds_seed.ensure_seed(), ['2'])
        finally:
            funds_seed.FEATURED = original


class SourcesTest(Base):
    def test_background_refresh_does_not_bring_back_a_removed_fund(self):
        self.assertEqual(sources.refresh_fund('1697748'), ([], False))      # no fund row: nothing fetched
        self.assertIsNone(db.one("SELECT 1 FROM funds WHERE cik='1697748'"))

    def test_quarters(self):
        self.assertEqual(sources.quarter_end('2026-05-15'), Q2)
        self.assertEqual(sources.quarter_end('2025-12-31'), '2025-12-31')
        self.assertEqual(sources.previous_period(Q2), Q1)
        self.assertEqual(sources.previous_period(Q1), '2025-12-31')
        self.assertEqual(sources.previous_period('2025-12-31'), '2025-09-30')
        self.assertEqual(sources.previous_period('2026-09-30'), Q2)
        self.assertEqual(sources.period_label(Q2), '2026 Q2')

    def test_edgar_information_table(self):
        rows = sources.parse_information_table((FIX / 'infotable.xml').read_bytes())
        merged = sources.aggregate([dict(r) for r in rows])
        ally = next(r for r in merged if r['cusip'] == '02005N100')
        self.assertEqual(ally['name'], 'ALLY FINL INC')
        self.assertGreater(len(rows), len(merged))            # several managers report the same CUSIP
        self.assertGreaterEqual(ally['shares'], 12561737 + 2803875)
        self.assertEqual(sum(r['value'] for r in rows), sum(r['value'] for r in merged))

    def test_edgar_listing_and_index(self):
        data = json.loads((FIX / 'submissions.json').read_text(encoding='utf-8'))
        filings = sources.Edgar.filings_from_submissions('1067983', data)
        self.assertEqual(filings[0].period, Q2)
        self.assertEqual(filings[0].accession, '000119312526352200')
        index = json.loads((FIX / 'index.json').read_text(encoding='utf-8'))
        self.assertEqual(sources.Edgar.table_name(index), '56757.xml')

    def test_pick_filings_skips_partial_amendment(self):
        def f(period, acc, form, filed, count):
            return sources.Filing('1', period, acc, form, filed, 't', '', count)
        chosen = sources.pick_filings([
            f(Q2, 'a', '13F-HR', '2026-08-14', 100), f(Q2, 'b', '13F-HR/A', '2026-08-20', 3),      # new-holdings add-on
            f(Q1, 'c', '13F-HR', '2026-05-15', 90), f(Q1, 'd', '13F-HR/A', '2026-05-30', 92),      # full restatement
            f('2025-12-31', 'e', '13F-HR', '2026-02-14', 80)], 2)
        self.assertEqual([c.accession for c in chosen], ['a', 'd'])

    def test_13finfo_listing_labels_amendments(self):
        def row(period, acc, form, filed, count):
            return (f'<tr class="x"><td class="px-3 py-2 text-center" data-order="{period}">\n<a href="/13f/{acc}-fund-q">Q</a></td>'
                    f'<td class="px-3 py-2 text-right">{count}</td><td class="px-3 py-2 text-right">1,234</td>'
                    f'<td class="px-3 py-2 truncate group" title="AAPL, KO">AAPL, KO</td>'
                    f'<td class="px-3 py-2 text-center truncate" title="{form}">{form}</td>'
                    f'<td class="px-3 py-2 text-right" data-order="{filed}">x</td><td>{acc}</td></tr>')
        a, b, c, d = ('%018d' % n for n in (1, 2, 3, 4))
        html = ('<h1 class="t">Fund  LLC</h1><table id="managerFilings"><thead><tr><th>Quarter</th></tr></thead><tbody>'
                + row(Q2, a, '13F-HR', '2026-08-14', '1,000') + row(Q1, b, 'RESTATEMENT', '2026-06-01', 52)
                + row(Q1, c, 'NEW HOLDINGS', '2026-06-01', 40) + row('2025-12-31', d, 'NEW HOLDINGS', '2026-03-01', 4)
                + '</tbody></table>')
        name, filings = sources.INFO.parse_manager('1', html)
        self.assertEqual(name, 'Fund LLC')
        self.assertEqual([(f.accession, f.form, f.partial, f.count) for f in filings],
                         [(a, '13F-HR', False, 1000), (b, '13F-HR/A', False, 52), (c, '13F-HR/A', True, 40), (d, '13F-HR/A', True, 4)])
        self.assertEqual(filings[0].declared_value, 1_234_000)          # Value ($000) column, in dollars
        chosen = sources.pick_filings(filings, 3)             # additions are never a period's table
        self.assertEqual([f.accession for f in chosen], [a, b])
        self.assertEqual([f.accession for f in sources.additions(filings, chosen[1])], [c])

    def test_13finfo_search_lists_managers_only(self):
        html = '''<div class="font-medium text-xl pt-2 px-3">Managers</div>
            <a href="/manager/0000921669-icahn-carl-c"><div class="px-3 py-1">
              <div class="text-xl leading-6">
                ICAHN CARL C (Carl Icahn)
              </div>
              <div class="text-base leading-4">
                Sunny Isles Beach, FL
              </div></div></a>
          <div class="font-medium text-xl pt-2 px-3">Investments</div>
            <a href="/cusip/451100101"><div><div>IEP - Icahn Enterprises</div></div></a>'''
        self.assertEqual(sources.ThirteenFInfo.parse_search(html),
                         [{'cik': '921669', 'name': 'ICAHN CARL C (Carl Icahn)', 'location': 'Sunny Isles Beach, FL'}])

    def test_canonical_ticker_is_stable_across_sources(self):
        row = {'cusip': 'X1', 'name': 'A', 'cls': '', 'kind': '', 'value': 1.0, 'shares': 1.0}
        first = sources.finalize([dict(row, ticker='ABC')], 0)
        later = sources.finalize([dict(row, ticker=None)], 0)
        self.assertEqual(first[0]['key'], later[0]['key'])


class AnalysisTest(Base):
    def test_fund_diff_actions(self):
        put('1', Q1, [('AAA', 100, 1000), ('BBB', 100, 1000), ('CCC', 100, 1000), ('DDD', 100, 1000)])
        put('1', Q2, [('AAA', 150, 1500), ('BBB', 50, 500), ('CCC', 102, 1020), ('EEE', 10, 980)])
        by = {p['key']: p for p in analysis.fund_diff('1', Q2, 5.0)['positions']}
        self.assertEqual({k: v['action'] for k, v in by.items()},
                         {'AAA': 'add', 'BBB': 'reduce', 'CCC': 'hold', 'DDD': 'exit', 'EEE': 'new'})
        self.assertAlmostEqual(by['AAA']['changePct'], 50)
        self.assertAlmostEqual(by['AAA']['tradeValue'], 500)
        self.assertAlmostEqual(by['DDD']['tradeValue'], -1000)
        self.assertAlmostEqual(sum(p['weight'] for p in by.values()), 100)

    def test_no_previous_quarter_means_no_actions(self):
        put('1', Q2, [('AAA', 150, 1500)])
        diff = analysis.fund_diff('1', Q2)
        self.assertIsNone(diff['prevFiling'])
        self.assertEqual(diff['positions'][0]['action'], 'hold')

    def test_split_is_not_a_purchase(self):
        for cik in ('1', '2', '3'):
            put(cik, Q1, [('SPL', 100, 10000), ('AAA', 10, 100)])
            put(cik, Q2, [('SPL', 200, 10400), ('AAA', 10, 100)])       # 2:1 split, price +4%
        self.assertEqual(analysis.market(Q1, Q2)[1], {'SPL': 2})
        row = next(p for p in analysis.fund_diff('1', Q2, 5.0)['positions'] if p['key'] == 'SPL')
        self.assertEqual(row['action'], 'hold')
        self.assertFalse(analysis.consensus(['1', '2', '3'], Q2)['rows'])

    def test_real_doubling_is_a_purchase(self):
        for cik in ('1', '2'):
            put(cik, Q1, [('AAA', 100, 10000)])
            put(cik, Q2, [('AAA', 200, 20000)])
        self.assertEqual(analysis.market(Q1, Q2)[1], {})          # price unchanged, so not a split

    def test_consensus_counts_and_options_excluded(self):
        put('1', Q1, [('AAA', 100, 1000), ('ZZZ', 100, 1000)])
        put('1', Q2, [('AAA', 200, 2000), ('ZZZ', 100, 1000), ('PPP', 5, 50, 'PUT')])
        put('2', Q1, [('ZZZ', 100, 1000)])
        put('2', Q2, [('AAA', 50, 500), ('ZZZ', 40, 400)])
        put('3', Q1, [('AAA', 100, 1000), ('ZZZ', 100, 1000)])
        put('3', Q2, [('ZZZ', 100, 1000)])
        put('4', Q2, [('AAA', 1, 10)])                                   # no previous quarter
        result = analysis.consensus(['1', '2', '3', '4'], Q2, 1.0)
        self.assertEqual([m['cik'] for m in result['missing']], ['4'])
        rows = {r['key']: r for r in result['rows']}
        aaa, zzz = rows['AAA'], rows['ZZZ']
        self.assertEqual((aaa['buyCount'], aaa['newCount'], aaa['sellCount'], aaa['exitCount']), (2, 1, 1, 1))
        self.assertEqual((zzz['buyCount'], zzz['sellCount'], zzz['holdCount']), (0, 1, 2))
        self.assertNotIn('PPP', rows)

    def test_consensus_filters_by_trade_weight_not_share_change(self):
        # Fund 1 doubles a 1% position (+100% shares, a 1% trade); fund 2 adds 20% to its 50% position (a 10% trade).
        put('1', Q1, [('AAA', 100, 1000), ('BIG', 100, 99000)])
        put('1', Q2, [('AAA', 200, 2000), ('BIG', 100, 99000)])
        put('2', Q1, [('AAA', 100, 1000), ('OTH', 100, 1000)])
        put('2', Q2, [('AAA', 120, 1200), ('OTH', 100, 1000)])
        put('3', Q1, [('AAA', 100, 1000), ('BIG', 100, 99000)])
        put('3', Q2, [('BIG', 100, 99000)])                              # exits a 1% position
        loose = {r['key']: r for r in analysis.consensus(['1', '2', '3'], Q2, 0.5)['rows']}
        self.assertEqual((loose['AAA']['buyCount'], loose['AAA']['sellCount']), (2, 1))
        self.assertAlmostEqual(loose['AAA']['buyTradeWeight'], 11.0)          # 1% + 10%
        self.assertAlmostEqual(loose['AAA']['sellTradeWeight'], -1.0)
        self.assertEqual((loose['AAA']['topBuyCount'], loose['AAA']['topSellCount']), (2, 1))
        strict = {r['key']: r for r in analysis.consensus(['1', '2', '3'], Q2, 3.0)['rows']}
        aaa = strict['AAA']
        self.assertEqual((aaa['buyCount'], aaa['sellCount'], aaa['holdCount']), (1, 0, 2))
        one = next(f for f in aaa['funds'] if f['cik'] == '1')
        self.assertEqual((one['action'], one['tradeAction']), ('hold', 'add'))     # too small to count, still a purchase
        two = next(f for f in aaa['funds'] if f['cik'] == '2')
        self.assertAlmostEqual(two['tradeWeight'], 10.0)
        self.assertEqual(two['rank'], 1)                                  # now its largest position

    def test_selling_into_a_rally_is_still_a_sale(self):
        # Sells 12% of the shares while the price rises 50%: the weight goes up, the trade is 9% of the book.
        put('1', Q1, [('TTT', 100, 1000), ('OTH', 100, 1000)])
        put('1', Q2, [('TTT', 88, 1320), ('OTH', 100, 1000)])
        put('2', Q1, [('OTH', 100, 1000)])
        put('2', Q2, [('OTH', 100, 1000)])
        f = analysis.consensus(['1', '2'], Q2, 3.0)
        ttt = next(r for r in f['rows'] if r['key'] == 'TTT')['funds'][0]
        self.assertGreater(ttt['weightDelta'], 0)
        self.assertAlmostEqual(ttt['tradeWeight'], -9.0)
        self.assertEqual(ttt['action'], 'reduce')

    def test_copy_return(self):
        put('1', Q1, [('AAA', 100, 1000), ('BBB', 100, 1000)])
        put('1', Q2, [('AAA', 100, 1200)])                                # BBB sold; another fund still prices it
        put('2', Q1, [('BBB', 10, 100)])
        put('2', Q2, [('BBB', 10, 90)])
        r = analysis.copy_return('1', Q2)
        self.assertAlmostEqual(r['returnPct'], 5.0)                       # (+20% and -10%) / 2
        self.assertAlmostEqual(r['coveragePct'], 100.0)

    def test_fund_history_against_benchmark(self):
        q4 = '2025-12-31'
        put('1', q4, [('AAA', 100, 1000), ('SPY', 10, 1000)])
        put('1', Q1, [('AAA', 100, 1100), ('SPY', 10, 1050)])
        put('1', Q2, [('AAA', 200, 2420)])                                # bought more AAA, sold SPY
        put('2', Q2, [('SPY', 10, 1155)])                                 # SPY still priced by another fund
        h = analysis.fund_history('1')
        q = {x['period']: x for x in h['quarters']}
        self.assertIsNone(q[q4]['returnPct'])                             # nothing to compare with
        self.assertAlmostEqual(q[Q1]['returnPct'], 7.5)                   # (+10% and +5%) / 2
        self.assertAlmostEqual(q[Q1]['benchPct'], 5.0)
        self.assertAlmostEqual(q[Q2]['returnPct'], 10.0)                  # (+10% and +10%) / 2
        self.assertAlmostEqual(q[Q2]['cumPct'], (1.075 * 1.10 - 1) * 100)
        self.assertAlmostEqual(q[Q2]['benchCumPct'], (1.05 * 1.10 - 1) * 100)
        self.assertEqual(h['chained'], 2)
        self.assertIsNone(h['annualPct'])                                 # under four quarters: not annualised
        self.assertAlmostEqual(q[Q1]['priceEffect'], 2000 * 0.075)
        self.assertAlmostEqual(q[Q1]['priceEffect'] + q[Q1]['netFlow'], 2150 - 2000)

    def test_fund_list_track_matches_history_chain(self):
        q4 = '2025-12-31'
        put('1', q4, [('AAA', 100, 1000), ('SPY', 10, 1000)])
        put('1', Q1, [('AAA', 100, 1100), ('SPY', 10, 1050)])
        put('1', Q2, [('AAA', 200, 2420), ('SPY', 10, 1155)])
        h = analysis.fund_history('1')
        q = {x['period']: x for x in h['quarters']}
        self.assertEqual((q[q4]['chained'], q[Q1]['chained'], q[Q2]['chained']), (0, 1, 2))
        self.assertEqual(h['firstLinked'], Q1)
        early, late = analysis.track_record('1', Q1), analysis.track_record('1', Q2)
        self.assertEqual((early['quarters'], late['quarters']), (1, 2))   # each view reads its own chain
        self.assertAlmostEqual(early['cumPct'], q[Q1]['cumPct'])
        self.assertAlmostEqual(late['cumPct'], h['cumPct'])
        self.assertEqual(late['from'], '2025 Q4')

    def test_cached_analysis_resets_on_invalidate(self):
        put('1', Q1, [('AAA', 100, 1000)])
        put('1', Q2, [('AAA', 100, 1000)])
        self.assertEqual(analysis.fund_summary('1', Q2)['positions'], 1)
        db.run("INSERT INTO holdings(cik,period,key,kind,ticker,cusip,name,cls,value,shares) "
               "VALUES('1',?,'BBB','','BBB','','','',10,1)", (Q2,))
        db.run("UPDATE filings SET positions=2 WHERE cik='1' AND period=?", (Q2,))
        self.assertEqual(analysis.fund_summary('1', Q2)['positions'], 1)  # cached until told otherwise
        analysis.invalidate()
        self.assertEqual(analysis.fund_summary('1', Q2)['positions'], 2)
        self.assertIsNone(analysis.fund_summary('nope', Q2))

    def test_history_only_invalidation_keeps_the_fund_list_cached(self):
        put('1', Q1, [('AAA', 100, 1000)])
        put('1', Q2, [('AAA', 100, 1000)])
        summary = analysis.fund_summary('1', Q2)
        self.assertEqual(analysis.position_history('1', Q2)['positions']['AAA']['heldQuarters'], 2)
        with db.tx() as c:                                   # the backfill finds an older quarter
            sources._write_history(c, '1', '2025-12-31', 'old', [('AAA', 1000.0, 100.0)])
        analysis.invalidate(history_only=True)
        self.assertIs(analysis.fund_summary('1', Q2), summary)                     # untouched
        self.assertEqual(analysis.position_history('1', Q2)['positions']['AAA']['heldQuarters'], 3)

    def test_change_action_threshold(self):
        self.assertEqual(analysis.change_action(100, 100.5, 1.0)[0], 'hold')    # under 1%: rebalancing
        action, change = analysis.change_action(100, 102, 1.0)
        self.assertEqual(action, 'add')
        self.assertAlmostEqual(change, 2.0)
        self.assertEqual(analysis.change_action(100, 90, 5.0)[0], 'reduce')
        self.assertEqual(analysis.change_action(100, 97, 5.0)[0], 'hold')

    def test_position_history_streak_and_price(self):
        q3, q4 = '2025-09-30', '2025-12-31'
        put('1', q3, [('AAA', 100, 1000)])
        put('1', q4, [('BBB', 10, 100)])                                  # AAA dropped for a quarter
        put('1', Q1, [('AAA', 100, 1500), ('BBB', 10, 120)])
        put('1', Q2, [('AAA', 100, 2000), ('BBB', 10, 150)])
        h = analysis.position_history('1', Q2)['positions']
        self.assertEqual(h['AAA']['heldQuarters'], 2)                     # streak restarts after the gap
        self.assertFalse(h['AAA']['heldSinceStart'])
        self.assertAlmostEqual(h['AAA']['sincePct'], 2000 / 1500 * 100 - 100)
        self.assertEqual(h['BBB']['heldQuarters'], 3)
        self.assertAlmostEqual(h['BBB']['sincePct'], 50.0)
        self.assertAlmostEqual(h['BBB']['quarterPricePct'], 25.0)
        self.assertEqual(len(h['BBB']['weights']), 4)

    def test_cost_basis_uses_full_history_with_splits(self):
        def older(cik, period, rows):           # what backfill_history stores for quarters before `holdings`
            with db.tx() as c:
                sources._write_history(c, cik, period, 'old', [(k, float(v), float(s)) for k, s, v in rows])
        q0, q3, q4 = '2025-06-30', '2025-09-30', '2025-12-31'
        older('1', q0, [('AAA', 100, 1000)])                              # bought at 10, before the recent window
        older('1', q3, [('AAA', 100, 1200)])
        older('2', q3, [('AAA', 50, 600)])
        older('1', q4, [('AAA', 200, 1400)])                              # 2:1 split, seen by both holders
        older('2', q4, [('AAA', 100, 700)])
        put('1', Q1, [('AAA', 300, 2400)])                                # +100 post-split shares at 8
        put('1', Q2, [('AAA', 300, 2700)])
        h = analysis.position_history('1', Q2)['positions']['AAA']
        self.assertAlmostEqual(h['breakeven'], (200 * 5 + 100 * 8) / 300)  # 100 @10 is 200 @5 after the split
        self.assertAlmostEqual(h['plPct'], (9 / 6 - 1) * 100)
        self.assertEqual(h['heldQuarters'], 5)
        self.assertAlmostEqual(h['sincePct'], (9 / 5 - 1) * 100)
        self.assertEqual(h['basisFrom'], q0)                              # open since the first quarter on record
        self.assertEqual(h['basisFromLabel'], '2025 Q2')
        t = analysis.position_track('1', 'AAA', Q2)
        self.assertAlmostEqual(t['breakeven'], h['breakeven'])
        self.assertEqual(t['basisFromLabel'], '2025 Q2')
        older('1', '2025-03-31', [])                                      # an earlier quarter without AAA
        analysis.invalidate()
        h = analysis.position_history('1', Q2)['positions']['AAA']
        self.assertIsNone(h['basisFrom'])                                 # the purchase itself is on record
        self.assertFalse(h['heldSinceStart'])
        self.assertAlmostEqual(h['breakeven'], 6.0)

    def test_market_data_splits_override_the_13f_rule(self):
        put('1', Q1, [('AAA', 100, 10000), ('BBB', 100, 1000)])
        put('2', Q1, [('AAA', 50, 5000)])
        put('1', Q2, [('AAA', 1000, 9000), ('BBB', 200, 2400)])        # AAA 10:1, but holders traded around it
        put('2', Q2, [('AAA', 700, 6300)])
        self.assertEqual(analysis.market(Q1, Q2)[1], {})                # ratios 10 and 14: the 13F rule cannot tell
        db.run("INSERT INTO split_checks(key, upto) VALUES('AAA', ?), ('BBB', ?)", (Q2, Q2))
        db.run("INSERT INTO splits(key, period, factor) VALUES('AAA', ?, 10)", (Q2,))
        analysis.invalidate()
        self.assertEqual(analysis.market(Q1, Q2)[1], {'AAA': 10})       # BBB checked too: doubled, no split
        diff = {p['key']: p for p in analysis.fund_diff('1', Q2)['positions']}
        self.assertEqual(diff['AAA']['action'], 'hold')                 # 100 -> 1000 is the split, not a purchase
        self.assertEqual(diff['BBB']['action'], 'add')
        self.assertAlmostEqual(analysis.position_history('1', Q2)['positions']['AAA']['breakeven'], 10.0)

    def test_split_candidates_only_flag_price_jumps(self):
        put('1', Q1, [('AAA', 100, 10000), ('BBB', 100, 1000), ('C1234567', 10, 100)])
        put('1', Q2, [('AAA', 400, 11000), ('BBB', 100, 1100), ('C1234567', 40, 110)])
        self.assertEqual(sources.split_candidates(), {'AAA': Q2})      # CUSIP keys are never looked up

    def test_history_rows_keep_canonical_keys(self):
        rows = [{'ticker': 'FB', 'cusip': '30303M102', 'kind': '', 'value': 100.0, 'shares': 2.0},
                {'ticker': 'GOOGL', 'cusip': 'OLDCUSIP1', 'kind': '', 'value': 50.0, 'shares': 1.0},
                {'ticker': 'GOOGL', 'cusip': '02079K305', 'kind': '', 'value': 50.0, 'shares': 1.0},
                {'ticker': 'META', 'cusip': '30303M102', 'kind': 'CALL', 'value': 9.0, 'shares': 9.0},
                {'ticker': 'ZZZ', 'cusip': 'ZZZCUSIP1', 'kind': '', 'value': 5.0, 'shares': 5.0}]
        known = {'30303M102': 'META', '02079K305': 'GOOGL'}
        got = sorted(sources.history_rows(rows, known, {'META', 'GOOGL'}))
        self.assertEqual(got, [('GOOGL', 100.0, 2.0), ('META', 100.0, 2.0)])   # old ticker FB lands on META

    def test_split_factor(self):
        self.assertEqual(analysis.split_factor([2.0, 2.0, 2.01], 0.52), 2)
        self.assertIsNone(analysis.split_factor([2.0], 0.5))                    # one holder is not enough
        self.assertIsNone(analysis.split_factor([2.0, 2.0], 1.0))               # value doubled: a real purchase
        self.assertIsNone(analysis.split_factor([1.3, 1.5], 0.9))
        # Real splits where holders also traded (13F share ratios across tracked funds):
        self.assertEqual(analysis.split_factor([0.794, 2.219, 3.852, 4.163], 115.81 / 364.8), 4)       # AAPL 2020
        self.assertEqual(analysis.split_factor([19.06, 20.0, 20.02, 20.131, 20.783, 29.792, 41.251, 49.548, 89.443],
                                               95.65 / 2179.26), 20)                                   # GOOGL 2022
        self.assertEqual(analysis.split_factor([1.217, 1.561, 2.069, 5.93, 6.249, 8.379, 9.305, 9.525, 9.76, 9.93,
                                                10.0, 12.752], 123.54 / 903.56), 10)                   # NVDA 2024
        self.assertIsNone(analysis.split_factor([1.5, 1.52, 1.0], 0.95))       # two funds adding half: not a split
        self.assertIsNone(analysis.split_factor([2.0, 2.05, 1.0, 1.0, 1.0], 0.7))   # a crash, most holders unchanged
        # Trading that only looks like a split (seen in the tracked funds' recent 13Fs):
        self.assertIsNone(analysis.split_factor([0.714, 1.503, 1.51], 0.971))       # KMI: price flat, so no 3:2
        self.assertIsNone(analysis.split_factor([0.516, 0.517, 1.616, 1.693, 2.851], 1.235))   # DFS: halving in a rally
        self.assertIsNone(analysis.split_factor([0.328, 0.331, 1.172], 2.114))      # RUN: two funds cut by two thirds
        self.assertEqual(analysis.split_factor([2.0, 2.0, 2.0], 0.52), 2)          # an exact 2:1 still counts

    def test_cost_basis(self):
        self.assertAlmostEqual(analysis.cost_basis([(100, 10), (200, 20)]), 15.0)     # bought 100 @10, 100 @20
        self.assertAlmostEqual(analysis.cost_basis([(100, 10), (50, 30)]), 10.0)      # a trim keeps the average
        self.assertAlmostEqual(analysis.cost_basis([(100, 10), (0, 30), (10, 40)]), 40.0)   # exit starts over
        self.assertIsNone(analysis.cost_basis([(100, None)]))
        self.assertIsNone(analysis.cost_basis([(100, 10), (0, 12)]))

    def test_position_track_marks_trades_and_breakeven(self):
        q4 = '2025-12-31'
        put('1', q4, [('AAA', 100, 1000)])
        put('1', Q1, [('AAA', 300, 6000)])                                # price 10 -> 20, bought 200
        put('1', Q2, [('AAA', 150, 3750)])                                # price 25, trimmed half
        t = analysis.position_track('1', 'AAA', Q2)
        self.assertEqual([r['action'] for r in t['rows']], ['hold', 'add', 'reduce'])
        self.assertEqual([r['price'] for r in t['rows']], [10, 20, 25])
        self.assertAlmostEqual(t['breakeven'], (100 * 10 + 200 * 20) / 300)
        h = analysis.position_history('1', Q2)['positions']['AAA']
        self.assertAlmostEqual(h['breakeven'], t['breakeven'])
        self.assertAlmostEqual(h['plPct'], (25 / t['breakeven'] - 1) * 100)

    def test_stock_view_across_funds(self):
        q4 = '2025-12-31'
        put('1', q4, [('AAA', 100, 1000), ('BBB', 10, 100)], name='Alpha Capital')
        put('2', q4, [('AAA', 50, 500)])
        put('1', Q1, [('AAA', 300, 6000), ('BBB', 10, 100)])              # price 10 -> 20, bought 200
        put('2', Q1, [('AAA', 50, 1000)])
        put('3', Q1, [('BBB', 5, 50)])
        put('1', Q2, [('AAA', 150, 3750), ('BBB', 10, 100)])              # price 25, trimmed half
        put('2', Q2, [('BBB', 1, 10)])                                    # sold out of AAA
        put('3', Q2, [('AAA', 40, 1000), ('BBB', 5, 50)])                 # opened AAA
        s = analysis.stock('AAA', Q2)
        self.assertEqual((s['holderCount'], s['prevHolderCount'], s['filers']), (2, 2, 3))
        self.assertEqual((s['buyers'], s['sellers'], s['newCount'], s['exitCount']), (1, 2, 1, 1))
        by = {h['cik']: h for h in s['holders']}
        self.assertEqual([by[c]['action'] for c in '123'], ['reduce', 'exit', 'new'])
        self.assertEqual(by['1']['rank'], 1)
        self.assertAlmostEqual(by['1']['breakeven'], (100 * 10 + 200 * 20) / 300)   # same as the fund's own view
        self.assertAlmostEqual(by['1']['plPct'], (25 / by['1']['breakeven'] - 1) * 100)
        self.assertEqual(by['1']['heldQuarters'], 3)
        self.assertEqual([(h['label'], h['holders'], h['price']) for h in s['history']],
                         [('2025 Q4', 2, 10), ('2026 Q1', 2, 20), ('2026 Q2', 2, 25)])
        self.assertIsNone(analysis.stock('ZZZ', Q2))

    def test_weights_and_aum_use_the_stock_book_not_option_notional(self):
        put('1', Q1, [('AAA', 100, 1000), ('BBB', 100, 3000)])
        put('1', Q2, [('AAA', 100, 800), ('BBB', 100, 200), ('CCC', 10, 2000, 'CALL'), ('DDD', 10, 500, 'PUT')])
        s = analysis.fund_summary('1', Q2)
        self.assertEqual((s['totalValue'], s['positions'], s['prevTotalValue']), (1000, 2, 4000))
        self.assertEqual((s['callValue'], s['putValue']), (2000, 500))
        self.assertEqual(s['reportedValue'], 3500)                                  # what the 13F itself totals
        self.assertAlmostEqual(s['top'][0]['weight'], 80.0)                         # 800 of 1000, not of 3500
        self.assertAlmostEqual(s['top20Weight'], 100.0)
        diff = {p['key']: p for p in analysis.fund_diff('1', Q2)['positions']}
        self.assertAlmostEqual(diff['AAA']['prevWeight'], 25.0)
        self.assertAlmostEqual(s['turnover'], 55.0)                                 # options leave turnover alone
        q = analysis.fund_history('1')['quarters'][-1]
        self.assertEqual((q['totalValue'], q['positions'], q['callValue'], q['putValue']), (1000, 2, 2000, 500))
        self.assertAlmostEqual(q['top10Weight'], 100.0)
        self.assertAlmostEqual(analysis.stock('AAA', Q2)['holders'][0]['weight'], 80.0)
        row = next(r for r in analysis.stock_index(Q2)['rows'] if r['key'] == 'AAA')
        self.assertAlmostEqual(row['avgWeight'], 80.0)

    def test_search_ranks_exact_ticker_first(self):
        put('1', Q2, [('AAA', 1, 10), ('AAAB', 1, 10), ('XAAA', 1, 10)], name='Alpha Capital')
        r = analysis.search('aaa', Q2)
        self.assertEqual([s['key'] for s in r['stocks']], ['AAA', 'AAAB', 'XAAA'])   # exact, prefix, name match
        self.assertEqual(analysis.search('alpha', Q2)['funds'][0]['cik'], '1')
        self.assertEqual(analysis.search('  ', Q2), {'funds': [], 'stocks': []})


class TradingTest(Base):
    def setUp(self):
        super().setUp()
        self.prices = {'BUYA': 100.0, 'OVRA': 40.0, 'SELA': 50.0, 'UNDA': 20.0, 'HLDA': 10.0, 'BIGA': 5000.0}
        self._quotes = trading.quotes
        trading.quotes = lambda symbols, allow_fallback=True: ({s: self.prices[s] for s in symbols if s in self.prices}, 'test')

    def tearDown(self):
        trading.quotes = self._quotes

    def rate(self, ticker, rating):
        db.run("INSERT INTO research(ticker,trade_date,status,rating,finished_at) VALUES(?,?,'done',?,?)",
               (ticker, '2026-10-06', rating, research.now()))

    def hold(self, symbol, quantity, avg):
        db.run('INSERT INTO paper_positions(symbol,quantity,avg_price) VALUES(?,?,?)', (symbol, quantity, avg))

    def test_plan_follows_ratings(self):
        for t, r in (('BUYA', 'Buy'), ('OVRA', 'Overweight'), ('SELA', 'Sell'), ('UNDA', 'Underweight'),
                     ('HLDA', 'Hold'), ('BIGA', 'Buy')):
            self.rate(t, r)
        self.hold('SELA', 7, 60)
        self.hold('UNDA', 10, 15)
        self.hold('XXXA', 3, 1)
        plan = trading.build_plan('paper')
        orders = {o['symbol']: o for o in plan['orders']}
        self.assertEqual((orders['SELA']['side'], orders['SELA']['quantity']), ('SELL', 7))
        self.assertEqual((orders['UNDA']['side'], orders['UNDA']['quantity']), ('SELL', 5))
        self.assertEqual((orders['BUYA']['side'], orders['BUYA']['quantity'], orders['BUYA']['price']), ('BUY', 4, 100.5))
        self.assertEqual(orders['OVRA']['quantity'], 6)                   # $250 target / $40.20
        self.assertEqual({s['symbol'] for s in plan['skipped']}, {'HLDA', 'BIGA'})
        self.assertEqual(plan['unresearched'], ['XXXA'])
        self.assertLess(orders['SELA']['price'], 50)                      # sell limit sits below last

    def test_bad_rating_without_position_does_nothing(self):
        self.rate('SELA', 'Sell')
        plan = trading.build_plan('paper')
        self.assertEqual(plan['orders'], [])
        self.assertEqual(plan['skipped'][0]['reason'], '보유하지 않은 종목')

    def test_buys_shrink_to_cash(self):
        db.kv_set('paper_cash', 250.0)
        self.rate('BUYA', 'Buy')
        plan = trading.build_plan('paper')
        self.assertEqual(plan['orders'][0]['quantity'], 2)
        self.assertGreaterEqual(plan['cashAfterBuys'], 0)

    def test_stale_research_is_ignored(self):
        db.run("INSERT INTO research(ticker,trade_date,status,rating,finished_at) "
               "VALUES('BUYA','2026-01-01','done','Buy','2026-01-01T00:00:00+00:00')")
        self.assertEqual(trading.build_plan('paper')['orders'], [])

    def test_paper_execution_round_trip(self):
        self.rate('BUYA', 'Buy')
        done = trading.execute('paper', [{'symbol': 'BUYA', 'side': 'BUY', 'quantity': 3}])
        self.assertEqual(done[0]['status'], 'filled')
        acct = trading.account('paper')
        self.assertAlmostEqual(acct['cash'], 10000 - 3 * 100.5)
        self.assertEqual(acct['positions'][0]['quantity'], 3)
        db.run("UPDATE research SET rating='Sell'")
        done = trading.execute('paper', [{'symbol': 'BUYA', 'side': 'SELL', 'quantity': 3}])
        self.assertEqual(done[0]['status'], 'filled')
        self.assertEqual(trading.account('paper')['positions'], [])
        self.assertAlmostEqual(trading.paper_cash(), 10000 - 3 * 100.5 + 3 * 99.5)

    def test_underweight_trims_only_once_per_research(self):
        self.rate('UNDA', 'Underweight')
        self.hold('UNDA', 10, 15)
        trading.execute('paper', [{'symbol': 'UNDA', 'side': 'SELL', 'quantity': 5}])
        plan = trading.build_plan('paper')
        self.assertEqual(plan['orders'], [])
        self.assertEqual(plan['account']['positions'][0]['quantity'], 5)

    def test_execution_rejects_orders_outside_the_plan(self):
        self.rate('BUYA', 'Buy')
        for bad in ({'symbol': 'BUYA', 'side': 'BUY', 'quantity': 99},      # above planned quantity
                    {'symbol': 'HLDA', 'side': 'BUY', 'quantity': 1},       # never researched
                    {'symbol': 'BUYA', 'side': 'SELL', 'quantity': 1}):     # wrong direction
            with self.assertRaises(trading.TradeError):
                trading.execute('paper', [bad])

    def test_live_is_locked_without_flag_and_phrase(self):
        self.rate('BUYA', 'Buy')
        order = [{'symbol': 'BUYA', 'side': 'BUY', 'quantity': 1}]
        with self.assertRaises(trading.TradeError):
            trading.execute('live', order, trading.LIVE_CONFIRM_PHRASE)     # flag off
        os.environ.update(TOSS_CLIENT_ID='x', TOSS_CLIENT_SECRET='y', TOSS_ENABLE_LIVE='true')
        try:
            with self.assertRaises(trading.TradeError):
                trading.execute('live', order, 'yes')                       # wrong phrase, nothing is sent
        finally:
            os.environ.update(TOSS_CLIENT_ID='', TOSS_CLIENT_SECRET='', TOSS_ENABLE_LIVE='false')


class ResearchTest(Base):
    def test_ticker_rules(self):
        self.assertTrue(research.is_us_ticker('NVDA'))
        self.assertTrue(research.is_us_ticker('BRK.B'))
        for bad in ('BN.TO', '0A2S.IL', None):
            self.assertFalse(research.is_us_ticker(bad))
        self.assertEqual(research.research_symbol('BRK.B'), 'BRK-B')


FORM4 = """<?xml version="1.0"?><ownershipDocument>
<reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer><officerTitle>EVP, CFO</officerTitle></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction>
<transactionDate><value>2026-11-19</value></transactionDate>
<transactionCoding><transactionCode>S</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>1434</value></transactionShares>
<transactionPricePerShare><value>146.03</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
<postTransactionAmounts><sharesOwnedFollowingTransaction><value>2686226</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
<ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
</nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Chipmaker delays 10-Q - Reuters</title><pubDate>Mon, 07 Dec 2026 15:00:00 GMT</pubDate><source>Reuters</source></item>
<item><title>Chipmaker delays 10-Q - Reuters</title><pubDate>Mon, 07 Dec 2026 16:00:00 GMT</pubDate><source>Reuters</source></item>
<item><title>Tomorrow's story - WSJ</title><pubDate>Tue, 08 Dec 2026 15:00:00 GMT</pubDate><source>WSJ</source></item>
<item><title>Old story - CNBC</title><pubDate>Mon, 23 Nov 2026 15:00:00 GMT</pubDate><source>CNBC</source></item>
</channel></rss>"""


class ResearchDataTest(unittest.TestCase):
    """The data ta_data adds behind TradingAgents' tools, with every network call stubbed."""

    def setUp(self):
        from unittest import mock
        from hedge import ta_data
        self.mock, self.ta = mock, ta_data

    def test_same_day_run_is_not_treated_as_historical(self):
        from tradingagents.dataflows import date_window, router
        import tradingagents.graph.trading_graph as trading_graph
        saved = (date_window.get_current_date, trading_graph.get_current_date,
                 {m: dict(v) for m, v in router.VENDOR_METHODS.items()})

        def restore():
            date_window.get_current_date, trading_graph.get_current_date = saved[0], saved[1]
            for method, vendors in saved[2].items():
                router.VENDOR_METHODS[method].clear()
                router.VENDOR_METHODS[method].update(vendors)
        self.addCleanup(restore)
        # Korea is already on the 8th while the US market date, which dates the run, is the 7th.
        with self.mock.patch.object(config, 'us_today', return_value='2026-12-07'):
            self.ta.install()
            self.assertFalse(date_window.is_historical('2026-12-07'))
            self.assertTrue(date_window.is_historical('2026-12-04'))
        self.assertIs(router.VENDOR_METHODS['get_news']['hedge'], self.ta.get_news)
        self.assertIs(router.VENDOR_METHODS['get_insider_transactions']['sec_form4'], self.ta.get_insider_transactions)

    def test_worker_config_routes_tools_without_touching_the_defaults(self):
        from tradingagents.default_config import DEFAULT_CONFIG
        from hedge.ta_worker import build_config
        cfg = build_config()
        self.assertEqual(cfg['tool_vendors']['get_news'], 'hedge')
        self.assertEqual(cfg['tool_vendors']['get_insider_transactions'], 'sec_form4,yfinance')
        self.assertNotIn('get_news', DEFAULT_CONFIG['tool_vendors'])

    def test_worker_leaves_the_social_analyst_out(self):
        from hedge import ta_worker
        self.assertEqual(ta_worker.ANALYSTS, ('market', 'news', 'fundamentals'))
        self.assertNotIn('sentiment_report', [field for field, _ in ta_worker.STAGES])

    def test_company_name_and_8k_description(self):
        self.assertEqual(self.ta.clean_name('NVIDIA CORP'), 'NVIDIA')
        self.assertEqual(self.ta.clean_name('Alphabet Inc.'), 'Alphabet')
        self.assertEqual(self.ta.clean_name('MASTERCARD INC /DE/'), 'MASTERCARD')
        filing = {'form': '8-K', 'items': ['5.02', '9.01']}
        self.assertEqual(self.ta.describe(filing), '8-K (5.02 director or officer departure / appointment)')
        self.assertIn('filed late', self.ta.describe({'form': 'NT 10-Q', 'items': [], 'reportDate': '2026-12-04'}))

    def test_excerpts_skip_cover_page_and_boilerplate(self):
        eightk = ('FORM 8-K cover checkboxes ... Item 5.02. Departure of Directors. The CEO resigned. '
                  'Item 9.01. Financial Statements and Exhibits. 99.1 Press release')
        self.assertEqual(self.ta.excerpt({'form': '8-K', 'items': ['5.02', '9.01']}, eightk),
                         'Item 5.02. Departure of Directors. The CEO resigned.')
        notice = ('PART III - NARRATIVE State below in reasonable detail why Forms 10-K could not be filed '
                  'within the prescribed time period. The board opened an investigation. PART IV - OTHER INFORMATION x')
        self.assertEqual(self.ta.excerpt({'form': 'NT 10-Q', 'items': []}, notice),
                         'The board opened an investigation.')

    def test_form4_rows_carry_the_filing_date(self):
        rows = self.ta.form4_rows(FORM4, '2026-11-23')
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['filed'], row['traded'], row['insider'], row['role']),
                         ('2026-11-23', '2026-11-19', 'Doe Jane', 'EVP, CFO'))
        self.assertEqual((row['code'], row['meaning'], row['shares'], row['price'], row['side']),
                         ('S', 'open-market sale', '1434', '146.03', 'D'))

    def test_google_news_keeps_the_window_and_drops_duplicates(self):
        response = self.mock.Mock(content=RSS.encode(), raise_for_status=lambda: None)
        with self.mock.patch.object(self.ta, 'company_name', return_value='NVIDIA'), \
                self.mock.patch.object(self.ta.requests, 'get', return_value=response) as get:
            lines = self.ta.google_news('NVDA', '2026-11-30', '2026-12-07', 20)
        self.assertEqual(lines, ['- 2026-12-07 · Reuters · Chipmaker delays 10-Q'])
        url = get.call_args[0][0]
        self.assertIn('after%3A2026-11-30', url)
        self.assertIn('before%3A2026-12-08', url)     # Google's "before" is exclusive

    def test_news_survives_a_dead_source_and_says_so(self):
        from tradingagents.dataflows.errors import VendorUnavailableError
        from tradingagents.dataflows.vendors.yahoo import news as yahoo_news
        down = VendorUnavailableError('Yahoo Finance request failed: YFDataException')
        with self.mock.patch.object(self.ta, 'sec_news', return_value='- 2026-12-04 · NT 10-Q'), \
                self.mock.patch.object(self.ta, 'google_news', return_value=['- 2026-12-07 · Reuters · x']), \
                self.mock.patch.object(yahoo_news, 'get_news_yfinance', side_effect=down):
            out = self.ta.get_news('NVDA', '2026-11-30', '2026-12-07')
        self.assertIn('NT 10-Q', out)
        self.assertIn('Reuters', out)
        self.assertIn('not an absence of news', out)
        with self.mock.patch.object(self.ta, 'sec_news', side_effect=down), \
                self.mock.patch.object(self.ta, 'google_news', side_effect=down), \
                self.mock.patch.object(yahoo_news, 'get_news_yfinance', side_effect=down):
            with self.assertRaises(VendorUnavailableError):
                self.ta.get_news('NVDA', '2026-11-30', '2026-12-07')

    def test_max_drawdown_finds_peak_trough_and_recovery(self):
        import pandas as pd
        closes = pd.Series([100, 120, 90, 110, 121, 100.0], index=pd.bdate_range('2026-01-05', periods=6))
        depth, peak, trough, recovered = self.ta.max_drawdown(closes)
        self.assertAlmostEqual(depth, -0.25)
        self.assertEqual([d.strftime('%m-%d') for d in (peak, trough, recovered)], ['01-06', '01-07', '01-09'])
        self.assertIsNone(self.ta.max_drawdown(pd.Series([1, 2, 3.0], index=pd.bdate_range('2026-01-05', periods=3))))

    def test_price_risk_measures_against_the_benchmark(self):
        import numpy as np
        import pandas as pd
        days = pd.bdate_range('2025-06-02', periods=300)
        moves = np.random.default_rng(7).normal(0, 0.01, len(days) - 1)
        bench = pd.Series(100 * np.cumprod(np.r_[1, 1 + moves]), index=days)
        asset = pd.Series(50 * np.cumprod(np.r_[1, 1 + 2 * moves]), index=days)   # twice SPY's every move
        text = self.ta.price_risk('XYZ', asset, bench, '2026-07-24')
        self.assertIn('Beta against SPY: 2.00 (correlation 1.00', text)
        self.assertIn('252 daily returns', text)
        self.assertIn('One-day loss at 95%', text)
        self.assertIn('excess', text)
        self.assertNotIn('Not computed', text)
        # A short history says what it cannot measure instead of guessing.
        short = self.ta.price_risk('XYZ', asset.iloc[:30], bench.iloc[:30])
        self.assertNotIn('Beta against', short)
        self.assertIn('VaR and expected shortfall need at least 100 daily returns; there are 29', short)
        # A split-sized fall is flagged.
        broken = asset.copy()
        broken.iloc[200:] /= 4
        self.assertIn('looks like an unadjusted split', self.ta.price_risk('XYZ', broken, bench))

    def test_fundamentals_carry_the_risk_figures_when_yahoo_is_down(self):
        from tradingagents.dataflows.errors import VendorUnavailableError
        from tradingagents.dataflows.vendors.yahoo import fundamentals as yahoo
        down = VendorUnavailableError('Yahoo Finance request failed')
        with self.mock.patch.object(yahoo, 'get_fundamentals', side_effect=down), \
                self.mock.patch.object(self.ta, 'since_last_report', return_value=None), \
                self.mock.patch.object(self.ta, 'risk_section', return_value='## Price risk (NVDA)'):
            out = self.ta.get_fundamentals('NVDA', '2026-12-07')
        self.assertIn('Yahoo profile unavailable', out)
        self.assertIn('## Price risk', out)
        with self.mock.patch.object(yahoo, 'get_fundamentals', side_effect=down), \
                self.mock.patch.object(self.ta, 'since_last_report', return_value=None), \
                self.mock.patch.object(self.ta, 'risk_section', side_effect=down):
            with self.assertRaises(VendorUnavailableError):
                self.ta.get_fundamentals('NVDA', '2026-12-07')

    def test_filings_after_the_analysis_date_are_never_served(self):
        submissions = {'filings': {'recent': {
            'form': ['8-K', 'NT 10-Q', '8-K', '10-Q'],
            'filingDate': ['2026-12-08', '2026-12-04', '2026-11-17', '2026-08-26'],
            'reportDate': ['2026-12-08', '2026-12-04', '2026-11-17', '2026-07-26'],
            'items': ['5.02,9.01', '', '2.02,9.01', ''],
            'accessionNumber': ['0001-26-000099', '0001-26-000095', '0001-26-000088', '0001-26-000070'],
            'primaryDocument': ['a.htm', 'b.htm', 'c.htm', 'd.htm'],
        }}}
        with self.mock.patch.object(self.ta, '_cik', return_value='0001045810'), \
                self.mock.patch.object(self.ta, '_sec_get', return_value=json.dumps(submissions)):
            found = self.ta.filings('NVDA', '2026-12-07')
        self.assertEqual([f['filed'] for f in found], ['2026-12-04', '2026-11-17', '2026-08-26'])
        self.assertEqual(found[1]['items'], ['2.02', '9.01'])
        self.assertTrue(found[0]['base'].endswith('/1045810/000126000095/'))


HANKYUNG_PAGE = """<table><tr><th>작성일</th></tr>
<tr class="first"><td class="first txt_number">2026-12-10</td><td>해외</td>
<td class="text_l"><a href="/analysis/downpdf?report_idx=654865" target="_blank">엔비디아, 저PER의 역설 &amp; 조건 </a>
<div class="layerPop"><div id="content_654865"><strong>x</strong></div></div></td>
<td>신승윤</td><td>한화투자증권</td><td><div class="dv_input"><a href="/analysis/downpdf?report_idx=654865"><img/></a></div></td></tr>
<tr><td>no report here</td></tr></table>"""


class AnalystsTest(Base):
    """Analyst views: names, Hankyung parsing, Yahoo rows. Network and model calls are stubbed."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from hedge import analysts
        self.mock, self.an = mock, analysts
        analysts._cache.clear()

    def test_hankyung_rows_are_parsed_with_a_link_to_the_pdf(self):
        rows = self.an.parse_reports(HANKYUNG_PAGE)
        self.assertEqual(rows, [{'id': '654865', 'date': '2026-12-10', 'kind': '해외', 'title': '엔비디아, 저PER의 역설 & 조건',
                                 'author': '신승윤', 'firm': '한화투자증권',
                                 'url': 'https://consensus.hankyung.com/analysis/downpdf?report_idx=654865'}])

    def test_reports_found_by_both_names_are_listed_once_newest_first(self):
        a = {'id': '1', 'date': '2026-12-01', 'title': '엔비디아 점검'}
        b = {'id': '2', 'date': '2026-12-05', 'title': 'NVIDIA 실적'}
        with self.mock.patch.object(self.an, 'search_reports', side_effect=[[a], [b, dict(a)]]):
            self.assertEqual([r['id'] for r in self.an.korean_reports(['엔비디아', 'NVIDIA'])], ['2', '1'])

    def test_a_name_inside_another_word_is_not_a_match(self):
        match = self.an.names_the_stock
        self.assertTrue(match('엔비디아, 저PER의 역설', '엔비디아'))
        self.assertTrue(match('[Meritz DM] 엔비디아의 2Q26 실적발표', '엔비디아'))
        self.assertTrue(match('NVIDIA의 AEMA 출범', 'NVIDIA'))
        self.assertFalse(match('탄소섬유일회성비용소멸로어느정도정상화', '로어'))
        self.assertFalse(match('Applebee rally', 'APPLE'))
        self.assertTrue(match('반도체 업종 점검', '엔비디아'))     # matched outside the title
        self.assertFalse(match('메타버스 산업 점검', '메타'))
        # A name of several words: the whole name, or a Korean first word standing alone.
        self.assertTrue(match('[메타 플랫폼스] Muse의 업사이드', '메타 플랫폼스'))
        self.assertTrue(match('AI Money Map : 메타의 Muse', '메타 플랫폼스'))
        self.assertFalse(match('메타버스 산업 점검', '메타 플랫폼스'))
        self.assertFalse(match('클라우드 플랫폼스 경쟁', '메타 플랫폼스'))
        self.assertTrue(match('Meta Platforms 3Q 리뷰', 'META PLATFORMS'))
        self.assertFalse(match('Meta Trend: EMIB이 끌고', 'META PLATFORMS'))

    def test_a_name_of_several_words_is_searched_word_by_word(self):
        # Hankyung finds nothing for a term with a space, so each word is its own query.
        pages = {'메타': [{'id': '1', 'date': '2026-10-02', 'title': '메타의 Muse'},
                         {'id': '9', 'date': '2026-10-03', 'title': '메타버스 점검'}],
                 '플랫폼스': [{'id': '2', 'date': '2026-10-23', 'title': '[메타 플랫폼스] Muse'}]}
        with self.mock.patch.object(self.an, 'search_reports', side_effect=lambda q: pages.get(q, [])) as search:
            found = self.an.korean_reports(['메타 플랫폼스'])
        self.assertEqual([c.args[0] for c in search.call_args_list], ['메타', '플랫폼스'])
        self.assertEqual([r['id'] for r in found], ['2', '1'])

    def test_korean_name_is_asked_once_and_the_users_wins(self):
        db.run("INSERT INTO holdings(cik,period,key,kind,ticker,name,value,shares) VALUES('1','2026-09-30','NVDA','','NVDA','NVIDIA CORP',1,1)")
        with self.mock.patch.object(config, 'research_config', return_value={'ready': True}), \
                self.mock.patch.object(self.an, 'propose_korean', return_value='엔비디아') as ask:
            self.assertEqual(self.an.names('NVDA'), {'en': 'NVIDIA', 'ko': '엔비디아', 'koSource': 'model'})
            self.an.names('NVDA')
            self.assertEqual(ask.call_count, 1)
            self.an.set_korean('NVDA', '엔비디아 코퍼레이션')
            self.assertEqual(self.an.names('NVDA')['ko'], '엔비디아 코퍼레이션')
            self.assertEqual(self.an.names('NVDA')['koSource'], 'user')
        with self.assertRaises(ValueError):
            self.an.set_korean('NVDA', 'NVIDIA')          # no Hangul: not a Korean name
        self.assertEqual(self.an.valid_korean('"알파벳"'), '알파벳')
        self.assertIsNone(self.an.valid_korean('NONE'))

    def test_street_rows_keep_the_last_year_newest_first(self):
        import pandas as pd
        frame = pd.DataFrame({'Firm': ['UBS', 'Citi', 'Old'], 'ToGrade': ['Buy', 'Buy', 'Hold'],
                              'FromGrade': ['Buy', 'Hold', ''], 'Action': ['main', 'up', 'init'],
                              'currentPriceTarget': [170.0, 190.0, 0.0], 'priorPriceTarget': [220.0, 0.0, 0.0]},
                             index=pd.to_datetime(['2026-12-07 18:00', '2026-12-08 12:00', '2025-01-02 09:00']))
        rows = self.an.street_rows(frame, pd.Timestamp('2025-12-14').date())
        self.assertEqual([(r['date'], r['firm'], r['action']) for r in rows],
                         [('2026-12-08', 'Citi', 'up'), ('2026-12-07', 'UBS', 'main')])
        self.assertEqual((rows[0]['target'], rows[0]['priorTarget']), (190.0, None))


def rows_of(*items):
    """items: (ticker, shares, value[, kind]) -> source rows as a provider returns them."""
    return [{'ticker': t[0], 'cusip': 'C' + t[0], 'name': t[0] + ' INC', 'cls': 'COM', 'kind': t[3] if len(t) > 3 else '',
             'value': float(t[2]), 'shares': float(t[1])} for t in items]


class FakeSource:
    """A provider with canned filings: {period: (accession, filed_at, rows, declared_rows, declared_value)}."""
    name = 'fake'

    def __init__(self, quarters):
        self.quarters, self.fetched = quarters, []

    def list_filings(self, cik):
        return 'Fake Fund', [sources.Filing(cik, period, acc, '13F-HR', filed, 'fake', '', count, False, value)
                             for period, (acc, filed, _rows, count, value) in self.quarters.items()]

    def holdings(self, filing):
        self.fetched.append(filing.accession)
        return [dict(r) for r in self.quarters[filing.period][2]]


class LineageTest(Base):
    def test_raw_archive_is_written_once(self):
        path = lineage.archive('13f.info', '000000000000000001', 'table', b'{"data": []}', 'json')
        self.assertEqual(lineage.archive('13f.info', '000000000000000001', 'table', b'changed', 'json'), path)
        self.assertEqual(lineage.read_raw(path), b'{"data": []}')
        self.assertEqual(db.one('SELECT COUNT(*) n FROM raw_files')['n'], 1)

    def test_restatement_keeps_the_old_version_and_as_of_follows_the_filing_date(self):
        put('1', Q1, [('AAA', 100, 1000)])                                  # accession '1' + Q1, filed on Q1
        old = db.one("SELECT accession FROM filings WHERE cik='1'")['accession']
        data = rows_of(('AAA', 150, 1500), ('BBB', 10, 100))
        sources.store_filing(sources.Filing('1', Q1, 'restated', '13F-HR/A', '2026-06-01', 'test', ''), sources.aggregate(data))
        versions = {v['accession']: v for v in lineage.versions('1', Q1)}
        self.assertIsNotNone(versions[old]['replaced_at'])
        self.assertIsNone(versions['restated']['replaced_at'])
        self.assertEqual(lineage.as_of('1', '2026-05-01'), {Q1: old})       # the restatement was not public yet
        self.assertEqual(lineage.as_of('1', '2026-06-02'), {Q1: 'restated'})
        self.assertEqual({r['key']: r['shares'] for r in lineage.holdings_as_of('1', Q1, '2026-05-01')}, {'AAA': 100})
        changes = {d['key']: d['change'] for d in lineage.diff('1', Q1, old, 'restated')}
        self.assertEqual(changes, {'AAA': 'changed', 'BBB': 'added'})

    def test_sync_records_databases_made_before_lineage(self):
        put('1', Q1, [('AAA', 100, 1000)])
        db.run('DELETE FROM filing_versions'); db.run('DELETE FROM holdings_versions')
        self.assertEqual(lineage.sync(), 1)
        self.assertEqual(lineage.sync(), 0)
        self.assertEqual(len(lineage.version_rows('1', Q1, f'1{Q1}')), 1)


class QualityTest(Base):
    def by_check(self, results):
        return {r['check']: r for r in results}

    def test_declared_totals_catch_lost_rows_and_unit_slips(self):
        rows = sources.aggregate(rows_of(('AAA', 100, 1000), ('BBB', 10, 500)))
        ok = self.by_check(quality.check_filing('1', Q2, rows, declared_rows=2, declared_value=1500, parsed_rows=2))
        self.assertEqual((ok['rows_declared']['status'], ok['value_declared']['status']), ('pass', 'pass'))
        bad = self.by_check(quality.check_filing('1', Q2, rows, declared_rows=3, declared_value=1.5, parsed_rows=2))
        self.assertEqual(bad['rows_declared']['status'], 'error')
        self.assertEqual(bad['value_declared']['status'], 'error')
        self.assertIn('단위', bad['value_declared']['message'])
        # 13f.info declares totals without option rows; EDGAR's cover page counts them.
        with_calls = sources.aggregate(rows_of(('AAA', 100, 1000), ('BBB', 10, 500), ('AAA', 300, 3000, 'CALL')))
        mirror = self.by_check(quality.check_filing('1', Q2, with_calls, declared_value=1500, source='13f.info'))
        edgar = self.by_check(quality.check_filing('1', Q2, with_calls, declared_value=4500, source='SEC EDGAR'))
        self.assertEqual((mirror['value_declared']['status'], edgar['value_declared']['status']), ('pass', 'pass'))
        unknown = self.by_check(quality.check_filing('1', Q2, rows))
        self.assertEqual(unknown['value_declared']['status'], 'skip')

    def test_a_thousandfold_jump_is_an_error_a_big_real_move_a_warning(self):
        put('1', Q1, [('AAA', 100, 1_000_000)])
        jump = lambda value: self.by_check(quality.check_filing('1', Q2, sources.aggregate(rows_of(('AAA', 100, value)))))['value_jump']
        self.assertEqual(jump(1_000_000_000)['status'], 'error')
        self.assertEqual(jump(20_000_000)['status'], 'warn')
        self.assertEqual(jump(1_300_000)['status'], 'pass')

    def test_prices_out_of_line_with_other_funds(self):
        for cik in ('2', '3'):
            put(cik, Q2, [('AAA', 100, 1000), ('BBB', 100, 2000)])          # AAA $10, BBB $20
        good = sources.aggregate(rows_of(('AAA', 50, 520), ('BBB', 10, 190)))
        bad = sources.aggregate(rows_of(('AAA', 50, 520_000), ('BBB', 10, 190_000)))   # values in dollars x1000
        self.assertEqual(self.by_check(quality.check_filing('1', Q2, good))['price_consistency']['status'], 'pass')
        result = self.by_check(quality.check_filing('1', Q2, bad))['price_consistency']
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['details']['offenders'][0]['key'], 'AAA')

    def test_freshness_follows_the_45_day_deadline(self):
        self.assertEqual(quality.expected_period('2026-11-14'), '2026-06-30')   # Q3 still due that day
        self.assertEqual(quality.expected_period('2026-11-15'), '2026-09-30')
        put('1', '2026-06-30', [('AAA', 1, 1)])
        put('2', '2026-09-30', [('AAA', 1, 1)])
        found = {cik: self.by_check(r) for cik, r in quality.check_funds('2026-12-14')}
        self.assertEqual(found['1']['freshness']['status'], 'warn')
        self.assertEqual(found['1']['freshness']['metric'], 30)
        self.assertEqual(found['2']['freshness']['status'], 'pass')

    def test_status_changes_open_and_close_incidents(self):
        r = lambda st: [quality.result('value_jump', st, st)]
        quality.record(r('pass'), '1', Q2, 'a')                     # first-ever pass is not news
        quality.record(r('error'), '1', Q2, 'a')
        quality.acknowledge('value_jump', '1', Q2)
        quality.record(r('error'), '1', Q2, 'a')                    # same problem: stays acknowledged
        self.assertEqual(db.one('SELECT acked FROM dq_results')['acked'], 1)
        quality.record(r('pass'), '1', Q2, 'a')
        events = [(e['old_status'], e['new_status']) for e in db.rows('SELECT * FROM dq_events ORDER BY id')]
        self.assertEqual(events, [('pass', 'error'), ('error', 'pass')])

    def test_sources_compared_by_cusip(self):
        ours = sources.aggregate(rows_of(('AAA', 100, 100_000), ('BBB', 10, 500)))
        same = [dict(r, ticker=None) for r in rows_of(('AAA', 100, 100_000), ('BBB', 10, 500))]   # EDGAR has no tickers
        self.assertEqual(quality.compare_sources(ours, same, 'x')['status'], 'pass')
        small = quality.compare_sources(ours, rows_of(('AAA', 100, 100_000), ('BBB', 11, 500)), 'x')   # one small position
        self.assertEqual((small['status'], small['details']['mismatched']), ('warn', ['CBBB']))
        self.assertEqual(quality.compare_sources(ours, rows_of(('AAA', 100, 100_000), ('BBB', 11, 50_000)), 'x')['status'], 'error')

    def test_cover_page_totals(self):
        xml = (b'<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler"><formData><summaryPage>'
               b'<tableEntryTotal>42</tableEntryTotal><tableValueTotal>1234</tableValueTotal></summaryPage></formData></edgarSubmission>')
        self.assertEqual(sources.parse_cover(xml, values_in_thousands=True), (42, 1_234_000))
        self.assertEqual(sources.parse_cover(xml), (42, 1234))

    def test_runs_count_requests_and_alert_only_when_configured(self):
        run = quality.start_run('refresh')
        quality.count_request('13f.info', 'ok'); quality.count_request('13f.info', 'blocked')
        self.assertEqual(quality.finish_run(run, funds=2, failed=1), 'partial')
        self.assertEqual(quality.runs(1)[0]['requests'], {'13f.info': {'ok': 1, 'fail': 0, 'blocked': 1}})
        self.assertFalse(quality.notify('x'))                       # no ALERT_WEBHOOK_URL in tests


class PublishGateTest(Base):
    def setUp(self):
        super().setUp()
        db.run("INSERT INTO funds(cik,name) VALUES('9','Fake')")
        self.original = sources.providers

    def tearDown(self):
        sources.providers = self.original

    def refresh(self, quarters, **kw):
        fake = FakeSource(quarters)
        sources.providers = lambda: [fake]
        result = sources.refresh_fund('9', **kw)
        return fake, result

    def test_failed_audit_quarantines_and_the_last_good_version_stays(self):
        good = rows_of(('AAA', 100, 1000), ('BBB', 10, 500))
        self.refresh({Q1: ('q1', '2026-05-01', good, 2, 1500)})
        # Q1 restated with a table that does not add up to its own declared total; Q2 is fine.
        fake, (stored, _changed) = self.refresh({Q1: ('q1b', '2026-06-01', good, 2, 1_500_000),
                                                 Q2: ('q2', '2026-08-01', good, 2, 1500)})
        self.assertEqual(stored, [Q2])
        self.assertEqual(db.one("SELECT accession FROM filings WHERE cik='9' AND period=?", (Q1,))['accession'], 'q1')
        self.assertEqual([q['accession'] for q in lineage.quarantined()], ['q1b'])
        self.assertEqual(db.one("SELECT status FROM dq_results WHERE check_name='value_declared' AND period=?", (Q1,))['status'], 'error')

        fake, _ = self.refresh({Q1: ('q1b', '2026-06-01', good, 2, 1_500_000), Q2: ('q2', '2026-08-01', good, 2, 1500)})
        self.assertEqual(fake.fetched, [])                          # quarantined and unchanged: not downloaded again

        quality.release('9', Q1, 'q1b')
        self.assertEqual(db.one("SELECT accession FROM filings WHERE cik='9' AND period=?", (Q1,))['accession'], 'q1b')
        self.assertEqual(lineage.quarantined(), [])

    def test_versions_record_what_was_declared_and_parsed(self):
        self.refresh({Q1: ('q1', '2026-05-01', rows_of(('AAA', 100, 1000)), 1, 1000)})
        v = lineage.versions('9', Q1)[0]
        self.assertEqual((v['status'], v['declared_rows'], v['parsed_rows'], v['declared_value']), ('published', 1, 1, 1000))


if __name__ == '__main__':
    unittest.main()
