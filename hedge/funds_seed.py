"""Starter list of well-known 13F filers. An editorial list, not a performance ranking.

Every CIK is verified against the filing source the first time it is refreshed;
the name stored afterwards is the one the source reports.
"""
from . import db

# (cik, display name, key person, style)
# Left out on purpose: quant and multi-manager platforms (Renaissance, Citadel, Point72, Bridgewater,
# Tudor). They trade so often, and hedge so much, that a quarter-end snapshot of thousands of names
# shows no view of theirs; in the consensus they only add noise.
# Also out: Nvidia (a company's strategic stakes, not a fund), ARK (ETF flows drive its trades) and
# Oaktree (a credit investor whose 13F is mostly equity received in restructurings).
FEATURED = [
    ('1067983', 'Berkshire Hathaway', 'Warren Buffett', '집중 가치투자'),
    ('1536411', 'Duquesne Family Office', 'Stanley Druckenmiller', '매크로 · 성장'),
    ('2026053', 'Pershing Square', 'Bill Ackman', '액티비스트 · 집중'),
    ('2045724', 'Situational Awareness', 'Leopold Aschenbrenner', 'AI 집중투자'),
    ('1656456', 'Appaloosa Management', 'David Tepper', '기회주의 · 가치'),
    ('1647251', 'TCI Fund Management', 'Chris Hohn', '집중 장기투자'),
    ('1709323', 'Himalaya Capital', 'Li Lu', '집중 가치투자'),
    ('1549575', 'Dalal Street', 'Mohnish Pabrai', '집중 가치투자'),
    ('1061768', 'Baupost Group', 'Seth Klarman', '딥 밸류'),
    ('1489933', 'Greenlight Capital (DME)', 'David Einhorn', '가치 롱/숏'),
    ('1791786', 'Elliott Investment Management', 'Paul Singer', '액티비스트'),
    ('1112520', 'Akre Capital Management', 'Chuck Akre', '퀄리티 복리'),
    ('1569205', 'Fundsmith', 'Terry Smith', '퀄리티 장기투자'),
    ('1387322', 'Whale Rock Capital', 'Alex Sacerdote', '테크 · 성장'),
    ('1040273', 'Third Point', 'Dan Loeb', '이벤트 드리븐'),
    ('1135730', 'Coatue Management', 'Philippe Laffont', '테크 · 성장'),
    ('1167483', 'Tiger Global Management', 'Chase Coleman', '테크 · 성장'),
    ('1541617', 'Altimeter Capital', 'Brad Gerstner', '테크 · 성장'),
    ('1061165', 'Lone Pine Capital', 'Stephen Mandel', '성장주 롱/숏'),
    ('1103804', 'Viking Global Investors', 'Andreas Halvorsen', '펀더멘털 롱/숏'),
    ('1747057', 'D1 Capital Partners', 'Daniel Sundheim', '성장 롱/숏'),
    ('1029160', 'Soros Fund Management', 'George Soros', '글로벌 매크로'),
    # Added 2026-12: concentrated managers with long public records, where each 13F move carries signal.
    # Quality and value compounders
    ('1096343', 'Markel Group', 'Tom Gayner', '버크셔식 가치투자'),
    ('860643', 'Gardner Russo & Quinn', 'Tom Russo', '글로벌 퀄리티 장기투자'),
    ('1115373', 'Semper Augustus', 'Chris Bloomstran', '집중 가치투자'),
    ('1641864', 'Giverny Capital', 'François Rochon', '퀄리티 복리'),
    ('1034524', 'Polen Capital', 'Dan Davidowitz', '퀄리티 성장'),
    ('1484150', 'Lindsell Train', 'Nick Train', '퀄리티 초장기 보유'),
    ('1166559', 'Gates Foundation Trust', 'Bill Gates', '재단 · 장기 보유'),
    ('1056831', 'Fairholme Capital', 'Bruce Berkowitz', '역발상 집중투자'),
    ('1671657', 'Dorsey Asset Management', 'Pat Dorsey', '해자 · 집중투자'),
    ('1358706', 'Abrams Capital', 'David Abrams', '딥 밸류'),
    ('1376879', 'AKO Capital', 'Nicolai Tangen', '퀄리티 롱/숏'),
    # Activists
    ('1345471', 'Trian Fund Management', 'Nelson Peltz', '액티비스트'),
    ('1418814', 'ValueAct Capital', 'Mason Morfit', '건설적 액티비스트'),
    ('1517137', 'Starboard Value', 'Jeff Smith', '액티비스트'),
    ('1582090', 'Sachem Head', 'Scott Ferguson', '액티비스트 · 집중'),
    ('1998597', 'JANA Partners', 'Barry Rosenstein', '액티비스트'),
    # Growth and Tiger-lineage stock pickers
    ('934639', 'Maverick Capital', 'Lee Ainslie', '펀더멘털 롱/숏'),
    ('1777813', 'Atreides Management', 'Gavin Baker', '테크 · 성장'),
    ('1798849', 'Durable Capital Partners', 'Henry Ellenbogen', '장기 성장'),
    ('1602189', 'Dragoneer Investment Group', 'Marc Stad', '성장 · 집중'),
    ('1581811', 'Egerton Capital', 'John Armitage', '퀄리티 롱/숏'),
    ('1138995', 'Glenview Capital', 'Larry Robbins', '펀더멘털 · 헬스케어'),
]

# A manager that started filing under a new CIK: quarters the old filer reported are added to
# the new one's, so the first quarter after the switch is not read as a wave of new buys.
PREDECESSORS = {
    '2026053': ('1336528',),     # Pershing Square Inc. <- Pershing Square Capital Management, L.P. (through 2026 Q1)
    '1998597': ('1159159',),     # JANA Partners Management, LP <- JANA Partners LLC (through 2023 Q2)
}

DEFAULT_SELECTION = ['1067983', '1536411', '2026053', '1656456', '1040273', '1135730', '1061165', '1103804']


def ensure_seed():
    """Add each featured fund once. A fund added to FEATURED later still arrives in an existing
    database, and one the user removed does not come back."""
    seeded = db.kv_get('seeded_ciks')
    if seeded is None:      # databases from before this list was tracked: what is there was seeded
        seeded = [r['cik'] for r in db.rows('SELECT cik FROM funds')] if db.kv_get('seeded') else []
    new = [f for f in FEATURED if f[0] not in set(seeded)]
    if new:
        with db.tx() as c:
            for cik, name, manager, style in new:
                c.execute('INSERT OR IGNORE INTO funds(cik,name,manager,style,featured) VALUES(?,?,?,?,1)',
                          (cik, name, manager, style))
    db.kv_set('seeded_ciks', sorted(set(seeded) | {f[0] for f in FEATURED}))
    db.kv_set('seeded', True)
    if db.kv_get('selection') is None:
        db.kv_set('selection', DEFAULT_SELECTION)
    return [f[0] for f in new]
