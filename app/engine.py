"""Per-account storage: news, market ticks, portfolio categories, FX and dividend settings."""
from app.storage import Database
import json
from datetime import datetime, timezone
import threading

WATCHLIST = [
    ('005930', '삼성전자', 'AI 반도체'),
    ('053800', '안랩', '사이버보안'), ('263860', '지니언스', '사이버보안'),
    ('417310', '샌즈랩', '사이버보안'), ('010120', 'LS ELECTRIC', 'AI 전력'),
    ('267260', 'HD현대일렉트릭', 'AI 전력'),
]
DEFAULT_RULES = dict(take_profit=15, stop_loss=7, trailing_stop=5,
                     trailing_activation=10, max_order=100000, daily_buy_limit=200000,
                     surge_limit=15, paused=False)

class Engine:
    def __init__(self, path, tenant=None):
        self.path = str(path)
        self.storage = Database(path, "paper", tenant=tenant)
        self.trade_lock = threading.RLock()
        with self.db() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE IF NOT EXISTS quotes(symbol TEXT PRIMARY KEY,price INTEGER,change REAL,at TEXT);
            CREATE TABLE IF NOT EXISTS positions(symbol TEXT PRIMARY KEY,qty INTEGER,cost INTEGER,peak INTEGER);
            CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,symbol TEXT,side TEXT,qty INTEGER,price INTEGER,reason TEXT,at TEXT);
            CREATE TABLE IF NOT EXISTS news(id TEXT PRIMARY KEY,title TEXT,url TEXT,symbol TEXT,analysis TEXT,at TEXT);
            ''')
            c.executescript('''
            CREATE TABLE IF NOT EXISTS price_history(id INTEGER PRIMARY KEY, symbol TEXT,price INTEGER,at TEXT);
            CREATE INDEX IF NOT EXISTS history_symbol ON price_history(symbol,id);
            CREATE TABLE IF NOT EXISTS market_quotes(symbol TEXT PRIMARY KEY,price INTEGER,at TEXT);
            CREATE TABLE IF NOT EXISTS market_history(id INTEGER PRIMARY KEY,symbol TEXT,price INTEGER,at TEXT);
            CREATE TABLE IF NOT EXISTS news_metadata(id TEXT PRIMARY KEY,source TEXT,published_at TEXT);
            CREATE TABLE IF NOT EXISTS news_briefs(id TEXT PRIMARY KEY,summary TEXT NOT NULL);
            ''')
            for key, value in [('cash', 1000000), ('rules', DEFAULT_RULES), ('price_source','manual'), ('categories',{})]:
                c.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO NOTHING', (key, json.dumps(value)))

    def db(self):
        return self.storage.db()

    def setting(self, c, key):
        return json.loads(c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()[0])

    def snapshot(self):
        with self.db() as c:
            return dict(news=[dict(x) for x in c.execute('SELECT n.*,m.source,m.published_at,b.summary AS feed_summary FROM news n LEFT JOIN news_metadata m USING(id) LEFT JOIN news_briefs b USING(id) ORDER BY COALESCE(m.published_at,n.at) DESC,n.id LIMIT 50')])

    def news(self, news_id, title, url, symbol):
        matched = [n for s,n,t in WATCHLIST if n.lower() in title.lower()]
        terms = [x for x in ['해킹','침해','보안','수주','실적','전력','데이터센터','규제'] if x in title]
        analysis = json.dumps(dict(method='keyword', matched=matched, keywords=terms,
            important=bool(terms), judgment='검토 필요', note='키워드 분류이며 AI 투자 판단 또는 매매 신호가 아닙니다'),ensure_ascii=False)
        with self.db() as c:
            c.execute('INSERT INTO news VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING',
                (news_id,title,url,symbol,analysis,datetime.now(timezone.utc).isoformat()))
        return json.loads(analysis)

    def ingest_news(self, item):
        with self.db() as c:
            exists=c.execute('SELECT 1 FROM news WHERE id=?',(item['id'],)).fetchone()
        if not exists:
            self.news(item['id'],item['title'],item['url'],'')
        with self.db() as c:
            c.execute('INSERT INTO news_metadata VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',(item['id'],item['source'],item['published_at']))
            if item.get('summary'):
                c.execute(
                    'INSERT INTO news_briefs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET summary=excluded.summary',
                    (item['id'], item['summary']),
                )
        return not exists

    def get_news(self, news_id):
        with self.db() as c:
            row=c.execute('SELECT n.*,b.summary AS feed_summary FROM news n LEFT JOIN news_briefs b USING(id) WHERE n.id=?',(news_id,)).fetchone()
            return dict(row) if row else None

    def save_analysis(self, news_id, analysis):
        with self.db() as c:
            c.execute('UPDATE news SET analysis=? WHERE id=?',(json.dumps(analysis,ensure_ascii=False),news_id))

    def market_tick(self,symbol,price,at):
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT at FROM market_quotes WHERE symbol=?',(symbol,)).fetchone()
            if old and old['at']>=at:return
            c.execute('INSERT INTO market_quotes VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET price=excluded.price,at=excluded.at',(symbol,price,at))
            c.execute('INSERT INTO market_history(symbol,price,at) VALUES (?,?,?)',(symbol,price,at))
            c.execute('DELETE FROM market_history WHERE symbol=? AND id NOT IN (SELECT id FROM market_history WHERE symbol=? ORDER BY id DESC LIMIT 2000)',(symbol,symbol))

    def market_state(self):
        with self.db() as c:return [dict(x) for x in c.execute('SELECT * FROM market_quotes')]

    def market_history(self,symbol):
        with self.db() as c:return [dict(x) for x in c.execute('SELECT price,at FROM (SELECT id,price,at FROM market_history WHERE symbol=? ORDER BY id DESC LIMIT 300) ORDER BY id',(symbol,))]

    def categories(self,values=None):
        with self.db() as c:
            if values is not None:
                c.execute("UPDATE settings SET value=? WHERE key='categories'",(json.dumps(values,ensure_ascii=False),))
            return self.setting(c,'categories')


    def assign_categories(self, symbols, category):
        # Read-modify-write in one DB transaction, including concurrent app instances.
        with self.trade_lock, self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            values = self.setting(c, 'categories')
            for symbol in symbols:
                values[symbol] = category
            if len(values) > 200:
                raise ValueError('최대 200종목 분류를 지원합니다')
            c.execute("UPDATE settings SET value=? WHERE key='categories'", (json.dumps(values,ensure_ascii=False),))
            return values

    def dividend_scenario(self, value=None):
        with self.db() as c:
            if value is not None:
                c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          ('dividend_scenario', json.dumps(value, ensure_ascii=False)))
            row = c.execute("SELECT value FROM settings WHERE key='dividend_scenario'").fetchone()
            return json.loads(row['value']) if row else None

    def portfolio_fx(self, value=None):
        with self.trade_lock, self.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS portfolio_fx_history (observed_at TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            if value is not None:
                c.execute('BEGIN IMMEDIATE')
                observed_at = datetime.now(timezone.utc).isoformat()
                c.execute('INSERT INTO portfolio_fx_history VALUES(?,?)', (observed_at,json.dumps(value)))
                c.execute('DELETE FROM portfolio_fx_history WHERE observed_at NOT IN (SELECT observed_at FROM portfolio_fx_history ORDER BY observed_at DESC LIMIT 300)')
            rows = c.execute('SELECT observed_at,payload FROM portfolio_fx_history ORDER BY observed_at').fetchall()
            return [dict(observed_at=row['observed_at'], **json.loads(row['payload'])) for row in rows]
