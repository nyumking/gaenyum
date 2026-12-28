"""Public network sources. Errors are deliberately concise and never include credentials."""
import csv
import re
from bs4 import BeautifulSoup
import io
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
import pandas as pd
import requests
import yfinance as yf
from icalendar import Calendar
from .core import EXPECTED, validate_bars

LIST_URLS = ['https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt',
             'https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt']
CALENDARS = {'BLS': 'https://www.bls.gov/schedule/news_release/bls.ics',
             'BEA': 'https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics'}

def fetch(url):
    response = requests.get(url, timeout=(10, 25), headers={'User-Agent': 'gaenyum-briefing/3.0 (public research)'})
    response.raise_for_status()
    return response.text

def listings(now):
    records, sources, errors = {}, [], []
    for url in LIST_URLS:
        try:
            text = fetch(url)
            # Nasdaq file timestamp is Eastern time, not a date inferred from download time.
            footer = next(line for line in text.splitlines() if line.startswith('File Creation Time:'))
            stamp = footer.split(': ', 1)[1].split('|')[0].strip()
            created = pd.Timestamp(datetime.strptime(stamp, '%m%d%Y%H:%M')).tz_localize('America/New_York')
            age = (pd.Timestamp(now)-created).total_seconds()/3600
            if age < -1 or age > 96:
                raise ValueError('directory timestamp outside 96h freshness limit')
            sources.append({'url': url, 'file_created_at': created.isoformat(), 'retrieved_at': now.isoformat()})
            for row in csv.DictReader(io.StringIO(text), delimiter='|'):
                symbol = row.get('Symbol') or row.get('ACT Symbol')
                if not symbol or symbol.startswith('File Creation'):
                    continue
                records[symbol] = {'name': row.get('Security Name'), 'exchange': row.get('Exchange', 'NASDAQ'),
                    'etf': row.get('ETF'), 'test_issue': row.get('Test Issue'),
                    'financial_status': row.get('Financial Status'), 'source': url,
                    'file_created_at': created.isoformat(), 'retrieved_at': now.isoformat()}
        except Exception as exc:
            errors.append({'url': url, 'error': type(exc).__name__})
    return records, sources, errors

def identify(symbol, records, errors):
    row = records.get(symbol)
    if row is None:
        return {'status': 'unknown' if errors else 'not_found', 'reason': '공식 디렉터리에서 확인 불가; 비상장/다른 상품 여부 추정 금지'}
    expected = EXPECTED.get(symbol)
    matches = expected and expected.casefold() in (row['name'] or '').casefold()
    # SPCX needs specific SpaceX identification, never merely the word "Space".
    if symbol == 'SPCX':
        matches = any(x in row['name'].casefold() for x in ['spacex', 'space exploration technologies'])
    return {**row, 'status': 'verified' if matches and row['test_issue'] == 'N' else 'identity_mismatch',
            'expected_name_fragment': expected,
            'caveat': '공식 디렉터리 등재 확인은 실시간 거래정지·상장 유지 보장이 아님'}

def yahoo_daily(symbol, cutoff):
    frame = yf.download(symbol, start=str(pd.Timestamp(cutoff).date()-timedelta(days=550)),
                        end=str(pd.Timestamp(cutoff).date()+timedelta(days=1)),
                        interval='1d', auto_adjust=False, actions=True, progress=False, threads=False)
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
    return frame.loc[frame.index <= pd.Timestamp(cutoff)]

def failure(name, exc):
    return {'provider': name, 'error': type(exc).__name__,
            'http_status': getattr(getattr(exc, 'response', None), 'status_code', None)}


def validated_history(symbol, cutoff):
    """Retry the entire feed; do not fill, interpolate or splice candles."""
    attempts = []
    for method in ('download', 'history'):
        frame = None
        try:
            if method == 'download':
                frame = yahoo_daily(symbol, cutoff)
            else:
                end = pd.Timestamp(cutoff)
                frame = yf.Ticker(symbol).history(start=str((end-timedelta(days=550)).date()),
                    end=str((end+timedelta(days=1)).date()), interval='1d', auto_adjust=False,
                    actions=True, raise_errors=True, timeout=15)
                frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
                frame = frame.loc[frame.index <= end]
            validate_bars(frame, cutoff)
            attempts.append({'provider': 'yahoo.'+method, 'status': 'validated'})
            return frame, attempts
        except Exception as exc:
            info = failure('yahoo.'+method, exc)
            if frame is not None and not frame.empty:
                cols = [c for c in ('Open','High','Low','Close','Volume') if c in frame]
                info['missing_dates'] = [str(d)[:10] for d in frame.index[frame[cols].isna().any(axis=1)][:8]]
            attempts.append(info)
    exc = ValueError('no complete, valid daily history')
    exc.attempts = attempts
    raise exc


def stooq_daily(symbol, cutoff):
    url = f'https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d&d1={(pd.Timestamp(cutoff)-timedelta(days=15)):%Y%m%d}&d2={pd.Timestamp(cutoff):%Y%m%d}'
    frame = pd.read_csv(io.StringIO(fetch(url)), parse_dates=['Date']).set_index('Date').sort_index()
    if frame.empty or not {'Close', 'Volume'}.issubset(frame):
        raise ValueError('secondary data missing')
    return frame, url

def quote(symbol, now, mode, clock=None):
    """Separate actual extended-hours observations from completed daily candles."""
    frame = yf.Ticker(symbol).history(period='1d', interval='1m', prepost=True, auto_adjust=False)
    if frame.empty:
        raise ValueError('no intraday quote')
    now = clock() if clock else now
    row = frame.iloc[-1]
    stamp = pd.Timestamp(frame.index[-1])
    age = (pd.Timestamp(now)-stamp).total_seconds()/60
    et = stamp.tz_convert('America/New_York')
    session = 'premarket' if et.hour < 9 or (et.hour == 9 and et.minute < 30) else ('afterhours' if et.hour >= 16 else 'regular')
    expected = 'premarket' if mode == 'premarket' else 'afterhours'
    fresh = 0 <= age <= 30 and session == expected and et.date() == pd.Timestamp(now).tz_convert('America/New_York').date()
    return {'price': float(row.Close), 'observed_at': stamp.isoformat(), 'age_minutes': round(age, 2),
            'checked_at': pd.Timestamp(now).isoformat(),
            'session': session, 'status': 'indicative_unverified' if fresh else 'stale_or_wrong_session',
            'source': 'Yahoo Finance 1m; indicative, not a consolidated real-time feed',
            'premarket_volume': None, 'premarket_same_time_rvol': None,
            'missing': ['동일 시각 독립 시세 검증', '전체 프리마켓 거래량 및 전일 동일 시간대 비교']}

def economic_calendar(now, state='state'):
    from .calendar_data import collect
    return collect(now, fetch, fomc_events, state)


def news(symbol, now):
    url = f'https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US'
    root = ET.fromstring(fetch(url))
    items = []
    for item in root.findall('.//item'):
        stamp = parsedate_to_datetime(item.findtext('pubDate'))
        if now-timedelta(days=7) <= stamp <= now:
            items.append({'title': item.findtext('title'), 'url': item.findtext('link'), 'published_at': stamp.isoformat(),
                          'verification': 'headline_only_unverified',
                          'fundamental_impact': None, 'causal_claim': None})
    return {'source': url, 'retrieved_at': now.isoformat(), 'items': items[:8],
            'missing': ['원문·기업 공시 교차검증과 매출/이익 영향 수치 확인 전까지 투자 촉매로 확정하지 않음']}

def official_filings(symbol, now):
    from .sec import collect
    return collect(symbol, now)


def nasdaq_daily(symbol, cutoff):
    asset = 'etf' if symbol in ['SOXL', 'SPY', 'QQQ', 'SMH'] else 'stocks'
    url = f'https://api.nasdaq.com/api/quote/{symbol}/historical'
    response = requests.get(url, params={'assetclass': asset, 'limit': 20,
        'fromdate': str(pd.Timestamp(cutoff).date()-timedelta(days=15)), 'todate': str(cutoff)},
        headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json', 'Origin': 'https://www.nasdaq.com'},
        timeout=(5, 10))
    response.raise_for_status()
    data = response.json().get('data')
    if not data or data.get('symbol') != symbol:
        raise ValueError('Nasdaq missing data or symbol mismatch')
    rows = data['tradesTable']['rows']
    def number(value):
        return float(value.replace('$', '').replace(',', '').strip())
    frame = pd.DataFrame([{'Date': pd.to_datetime(r['date'], format='%m/%d/%Y'),
        **{col: number(r[col.lower()]) for col in ['Open', 'High', 'Low', 'Close', 'Volume']}} for r in rows]).set_index('Date').sort_index()
    return frame, response.url


def stockanalysis_daily(symbol, cutoff):
    kind = 'etf' if symbol in ('SPY','QQQ','SMH','SOXL') else 'stocks'
    url = f'https://stockanalysis.com/{kind}/{symbol.lower()}/history/'
    soup = BeautifulSoup(fetch(url), 'html.parser')
    title = soup.title.get_text(strip=True) if soup.title else ''
    if not (f'({symbol})' in title or title.startswith(symbol+' ')):
        raise ValueError('history title does not match ticker')
    table = soup.select_one('table')
    if table is None:
        raise ValueError('no history')
    labels = [h.get_text(strip=True) for h in table.select('thead th')]
    if labels[:5] != ['Date','Open','High','Low','Close'] or labels[-1:] != ['Volume']:
        raise ValueError('history columns changed')
    for tr in table.select('tbody tr'):
        cells = [c.get_text(strip=True) for c in tr.select('td')]
        if len(cells) != len(labels):
            continue
        day = datetime.strptime(cells[0], '%b %d, %Y').date()
        if str(day) == str(cutoff):
            vals = [float(cells[i].replace(',', '')) for i in [1,2,3,4,-1]]
            return pd.DataFrame([vals], columns=['Open','High','Low','Close','Volume'],
                                index=pd.DatetimeIndex([day])), url
    raise ValueError('expected trading day not found')


def secondary_daily(symbol, cutoff):
    attempts = []
    for fetcher in (nasdaq_daily, stockanalysis_daily, stooq_daily):
        try:
            frame, url = fetcher(symbol, cutoff)
            if (frame.empty or frame.index.has_duplicates or not frame.index.is_monotonic_increasing
                    or str(frame.index[-1].date()) != str(cutoff)):
                raise ValueError('incomplete secondary session')
            import math
            if not all(math.isfinite(v) and v > 0 for v in (frame.Close.iloc[-1], frame.Volume.iloc[-1])):
                raise ValueError('invalid secondary quote')
            # An available quote must face crosscheck, never shop for a matching number.
            frame.attrs['attempts'] = attempts + [{'provider': fetcher.__name__, 'status':'available'}]
            return frame, url
        except Exception as exc:
            attempts.append(failure(fetcher.__name__, exc))
    exc = ValueError('secondary prices unavailable')
    exc.attempts = attempts
    raise exc


def fomc_events(html, now, source):
    soup = BeautifulSoup(html, 'html.parser')
    result = []
    found = False
    for panel in soup.select('.panel'):
        heading = panel.select_one('.panel-heading')
        year_match = re.search(r'(20[0-9]{2}) FOMC Meetings', heading.get_text(' ', strip=True) if heading else '')
        if not year_match:
            continue
        found = True
        year = int(year_match[1])
        for meeting in panel.select('.fomc-meeting'):
            month = meeting.select_one('.fomc-meeting__month').get_text(strip=True).split('/')[-1]
            days = re.findall(r'\d+', meeting.select_one('.fomc-meeting__date').get_text(strip=True))
            try:
                day = datetime.strptime(f'{year} {month} {days[-1]}', '%Y %B %d').date()
            except ValueError:
                day = datetime.strptime(f'{year} {month} {days[-1]}', '%Y %b %d').date()
            if now.date()-timedelta(days=1) <= day <= now.date()+timedelta(days=30):
                result.append({'title': 'FOMC 회의 마지막 날 (결정 발표 시각 미확인)',
                    'date_et': day.isoformat(), 'at_utc': None,
                    'at_kst': f'{day.isoformat()} 미국 동부 날짜, KST 시각 미확인',
                    'source': source, 'actual': None, 'consensus': None, 'previous': None})
    if not found:
        raise ValueError('FOMC calendar structure unavailable')
    return result
