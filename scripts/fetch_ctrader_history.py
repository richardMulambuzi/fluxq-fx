import os, sys, pathlib
from datetime import datetime, timezone, timedelta
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for line in (ROOT / '.env').read_text().splitlines():
    line = line.strip()
    if not line or line.startswith('#') or '=' not in line:
        continue
    k, v = line.split('=', 1)
    os.environ.setdefault(k, v.strip().strip('"').strip("'"))

os.environ.setdefault('CLICKHOUSE_HOST', '127.0.0.1')
os.environ.setdefault('CLICKHOUSE_PORT', '18123')

from twisted.internet import reactor
from ctrader_open_api import Client, TcpProtocol, EndPoints, Protobuf
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAApplicationAuthReq, ProtoOAAccountAuthReq, ProtoOASymbolsListReq,
    ProtoOASymbolByIdReq, ProtoOAGetTrendbarsReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATrendbarPeriod

from forex.ctrader.client import limited_send, price_scale
from forex.clickhouse.connection import get_clickhouse_client

raw = os.environ.get('HISTORY_SYMBOLS') or os.environ.get('TRADING_SYMBOLS') or 'EURUSD,GBPUSD,XAUUSD,USDJPY,NAS100,US500,US30,WTOIL-PERP'
SYMBOLS = [s.strip().upper() for s in raw.split(',') if s.strip()]
FROM = datetime(2025, 12, 20, tzinfo=timezone.utc)
TO = datetime.now(timezone.utc)
HOST = EndPoints.PROTOBUF_LIVE_HOST if os.environ.get('CTRADER_ENVIRONMENT', 'live').strip().lower() == 'live' else EndPoints.PROTOBUF_DEMO_HOST
ACCOUNT_ID = int(os.environ['CTRADER_ACCOUNT_ID'])
PERIODS = [(ProtoOATrendbarPeriod.M1, 60, 'M1'), (ProtoOATrendbarPeriod.M5, 300, 'M5'), (ProtoOATrendbarPeriod.H1, 3600, 'H1')]

client = Client(HOST, EndPoints.PROTOBUF_PORT, TcpProtocol)
ch = get_clickhouse_client()
if ch is None:
    raise SystemExit('ClickHouse not connected (check tunnel/env)')

state = {'done': False, 'name_by_id': {}, 'symbol_info': {}, 'pending': 0, 'bars': 0}


def table_for(symbol: str) -> str:
    safe = ''.join(ch if ch.isalnum() or ch == '_' else '_' for ch in symbol.lower())
    return f"historical_{safe}"


def ensure_tables():
    for sym in SYMBOLS:
        t = table_for(sym)
        ch.command(f"""
        CREATE TABLE IF NOT EXISTS {t} (
            symbol String,
            source String,
            timeframe String,
            open_time DateTime('UTC'),
            close_time DateTime('UTC'),
            open Float64,
            high Float64,
            low Float64,
            close Float64,
            volume UInt64,
            tick_count UInt32,
            provider String DEFAULT 'ctrader',
            inserted_at DateTime64(3,'UTC') DEFAULT now64(3)
        ) ENGINE = ReplacingMergeTree(inserted_at)
        PARTITION BY toYYYYMM(open_time)
        ORDER BY (symbol, timeframe, open_time, source)
        """)


ensure_tables()


def finish(msg, ok=True):
    if state['done']:
        return
    state['done'] = True
    print(('OK' if ok else 'ERR') + ':', msg, 'bars=' + str(state['bars']))
    try:
        client.stopService()
    except Exception:
        pass
    try:
        if reactor.running:
            reactor.stop()
    except Exception:
        pass


def on_error(f):
    finish(str(getattr(f, 'value', f)), False)


def send(req):
    return limited_send(client, req)


def store_bars(symbol, timeframe_name, period_secs, bars, digits, source='trendbar'):
    rows = []
    for b in bars:
        low_raw = int(b.low)
        scale = price_scale(symbol, digits, low_raw)
        o = (low_raw + int(getattr(b, 'deltaOpen', 0))) / scale
        h = (low_raw + int(getattr(b, 'deltaHigh', 0))) / scale
        l = low_raw / scale
        c = (low_raw + int(getattr(b, 'deltaClose', 0))) / scale
        ot = datetime.fromtimestamp(int(b.utcTimestampInMinutes) * 60, tz=timezone.utc)
        ct = ot + timedelta(seconds=period_secs)
        rows.append([symbol, source, timeframe_name, ot.replace(tzinfo=None), ct.replace(tzinfo=None), float(o), float(h), float(l), float(c), int(getattr(b, 'volume', 0)), 1, 'ctrader'])
    if rows:
        ch.insert(table_for(symbol), rows, column_names=['symbol', 'source', 'timeframe', 'open_time', 'close_time', 'open', 'high', 'low', 'close', 'volume', 'tick_count', 'provider'])
        state['bars'] += len(rows)
        print('stored', symbol, timeframe_name, len(rows))


def request_next():
    if not state['jobs']:
        finish(f"done symbols={len(state['symbol_info'])}")
        return
    job = state['jobs'].pop(0)
    symbol, sid, digits, period, period_secs, tf_name = job
    req = ProtoOAGetTrendbarsReq()
    req.ctidTraderAccountId = ACCOUNT_ID
    req.symbolId = sid
    req.period = period
    req.fromTimestamp = int(FROM.timestamp() * 1000)
    req.toTimestamp = int(TO.timestamp() * 1000)
    d = send(req)
    def _ok(res, symbol=symbol, digits=digits, tf_name=tf_name, period_secs=period_secs):
        msg = Protobuf.extract(res)
        bars = list(getattr(msg, 'trendbar', []))
        store_bars(symbol, tf_name, period_secs, bars, digits)
        request_next()
    def _err(f, symbol=symbol, tf_name=tf_name):
        print('job error', symbol, tf_name, str(getattr(f,'value',f)))
        request_next()
    d.addCallbacks(_ok, _err)


def on_symbol_details(res):
    msg = Protobuf.extract(res)
    for s in msg.symbol:
        name = state['name_by_id'].get(s.symbolId)
        if name:
            state['symbol_info'][name] = (s.symbolId, int(s.digits))
    jobs = []
    for name in SYMBOLS:
        info = state['symbol_info'].get(name)
        if not info:
            print('skip missing', name)
            continue
        sid, digits = info
        for period, period_secs, tf_name in PERIODS:
            jobs.append((name, sid, digits, period, period_secs, tf_name))
    state['jobs'] = jobs
    print('jobs', len(jobs), 'from', FROM.date(), 'to', TO.date())
    request_next()


def on_symbols_list(res):
    msg = Protobuf.extract(res)
    wanted = set(SYMBOLS)
    state['name_by_id'] = {s.symbolId: s.symbolName for s in msg.symbol if getattr(s, 'symbolName', None)}
    ids = [sid for sid, name in state['name_by_id'].items() if name.upper() in wanted]
    missing = wanted - {name.upper() for name in state['name_by_id'].values()}
    if missing:
        print('missing symbols:', sorted(missing))
    if not ids:
        finish('no symbols resolved', False)
        return
    req = ProtoOASymbolByIdReq()
    req.ctidTraderAccountId = ACCOUNT_ID
    req.symbolId.extend(ids)
    d = send(req)
    d.addCallbacks(on_symbol_details, on_error)


def on_account_auth(res):
    print('account_auth ok')
    req = ProtoOASymbolsListReq()
    req.ctidTraderAccountId = ACCOUNT_ID
    d = send(req)
    d.addCallbacks(on_symbols_list, on_error)


def on_app_auth(res):
    print('app_auth ok')
    req = ProtoOAAccountAuthReq()
    req.ctidTraderAccountId = ACCOUNT_ID
    req.accessToken = os.environ['CTRADER_ACCESS_TOKEN']
    d = send(req)
    d.addCallbacks(on_account_auth, on_error)


def connected(c):
    print('connected to', HOST)
    req = ProtoOAApplicationAuthReq()
    req.clientId = os.environ['CTRADER_CLIENT_ID']
    req.clientSecret = os.environ['CTRADER_CLIENT_SECRET']
    d = send(req)
    d.addCallbacks(on_app_auth, on_error)


def disconnected(c, reason):
    if not state['done']:
        finish('disconnected: ' + str(reason), False)


client.setConnectedCallback(connected)
client.setDisconnectedCallback(disconnected)
client.startService()
reactor.callLater(120, lambda: finish('timeout', False))
reactor.run()
