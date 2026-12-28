from datetime import datetime, timezone
from io import BytesIO
import json
from zipfile import ZipFile
import pytest
import requests
from briefing import audit, bulk, sec, providers as p, core
from test_core import bars


@pytest.mark.parametrize('stamp,ok,delay', [('2026-12-19T00:45:00+00:00',True,165),
    ('2026-12-19T01:01:31+00:00',False,181.52),('2026-12-20T00:00:00+00:00',False,1560)])
def test_late_friday(monkeypatch,stamp,ok,delay):
    monkeypatch.setenv('GITHUB_EVENT_NAME','schedule')
    monkeypatch.setenv('BRIEFING_SCHEDULE',audit.CRONS['close'])
    record=audit.receipt_header({'mode':'close','generated_at_utc':stamp,'generated_at_kst':'unused',
           'context':{'market_date':'2026-12-18','scheduled_session_valid':True},'status':'partial'})
    assert record['nominal_slot_utc']=='2026-12-18T22:00:00+00:00'
    assert record['delay_minutes']==delay and record['scheduled_slot_valid'] is ok


def test_broken_yahoo_refetched_or_blocked(monkeypatch):
    good=bars(121)
    bad=good.copy()
    bad.iloc[1,0]=float('nan')
    day=str(good.index[-1].date())
    monkeypatch.setattr(p,'yahoo_daily',lambda *a:bad)
    class T:
        def history(self,**kwargs):
            assert kwargs['auto_adjust'] is False and kwargs['actions']
            return good.copy()
    monkeypatch.setattr(p.yf,'Ticker',lambda *a:T())
    found,attempts=p.validated_history('TSLA',day)
    assert found.equals(good) and attempts[0]['missing_dates']==[str(good.index[1].date())]
    monkeypatch.setattr(T,'history',lambda *a,**kw:bad)
    with pytest.raises(ValueError,match='complete'):
        p.validated_history('TSLA',day)


def test_secondary_no_matching_provider_shopping(monkeypatch):
    frame=bars()
    day=str(frame.index[-1].date())
    monkeypatch.setattr(p,'nasdaq_daily',lambda *a:(frame.iloc[:-1],'old'))
    wrong=frame.copy()
    wrong['Close']=1
    monkeypatch.setattr(p,'stockanalysis_daily',lambda *a:(wrong,'mismatch'))
    monkeypatch.setattr(p,'stooq_daily',lambda *a:pytest.fail('must stop on valid mismatch'))
    found,source=p.secondary_daily('TSLA',day)
    assert source=='mismatch' and core.crosscheck(frame,found)['status']=='mismatch'


def test_html_correct_ticker_and_date(monkeypatch):
    html='<title>Tesla (TSLA) Stock Price History</title><table><thead><tr>'+''.join(
        '<th>'+s+'</th>' for s in ['Date','Open','High','Low','Close','Adj. Close','Change','Volume'])+'</tr></thead><tbody><tr>'+''.join(
        '<td>'+s+'</td>' for s in ['Dec 24, 2026','100','105','98','103','81','+2%','1,234'])+'</tr></tbody></table>'
    monkeypatch.setattr(p,'fetch',lambda *a:html)
    frame,_=p.stockanalysis_daily('TSLA','2026-12-24')
    assert frame.iloc[-1].Close==103 and frame.iloc[-1].Volume==1234
    with pytest.raises(ValueError): p.stockanalysis_daily('TSLA','2026-12-23')
    with pytest.raises(ValueError): p.stockanalysis_daily('HIMS','2026-12-24')


def test_archive_index_real_zip_ranges_and_age(monkeypatch):
    buf=BytesIO()
    with ZipFile(buf,'w') as z:
        z.writestr('CIK0001318605.json',json.dumps({'cik':'1318605','tickers':['TSLA']}))
        z.writestr('padding',b'x'*90000)
    payload=buf.getvalue()
    class Reply:
        status_code=206
        def __init__(self,span):
            left,right=span[6:].split('-')
            a,b=(int(left),int(right)+1) if left else (len(payload)-int(right),len(payload))
            self.headers={'Content-Range':f'bytes {a}-{b-1}/{len(payload)}','Last-Modified':'Fri, 18 Dec 2026 00:00:00 GMT'}
            self.raw=BytesIO(payload[a:b])
        def __enter__(self): return self
        def __exit__(self,*args): pass
    monkeypatch.setattr(bulk.requests,'get',lambda u,**kw:Reply(kw['headers']['Range']))
    def read(day):
        return bulk.lookup(1318605,datetime(2026,12,day,tzinfo=timezone.utc),'test',{},lambda:None)
    assert read(19)[0]['tickers']==['TSLA']
    with pytest.raises(ValueError,match='expired'): read(21)
    Reply.status_code=200
    with pytest.raises(ValueError,match='range'): read(19)


def test_archive_is_not_live_and_ticker_still_required(monkeypatch):
    monkeypatch.setenv('SEC_USER_AGENT','test example@example.test')
    monkeypatch.setattr(sec,'issuer_cik',lambda *a:'1318605')
    def refused(*a):
        response=requests.Response()
        response.status_code=403
        raise requests.HTTPError(response=response)
    monkeypatch.setattr(sec,'sec_json',refused)
    data={'tickers':['TSLA'],'name':'Tesla','filings':{'recent':{'filingDate':[]}}}
    monkeypatch.setattr(bulk,'lookup',lambda *a:(data,'date'))
    now=datetime.now(timezone.utc)
    result=sec.collect('TSLA',now)
    assert result['status']=='metadata_only' and result['primary_http_status']==403
    data['tickers']=['OTHER']
    with pytest.raises(ValueError,match='ticker'): sec.collect('TSLA',now)


def test_watchlist_and_indicators():
    assert 'SOXL' not in core.SYMBOLS
    f=bars()
    ind=core.indicators(f,f)
    assert ind['sma_60']==pytest.approx(f.Close.tail(60).mean())
    assert ind['return_5']==round(f.Close.iloc[-1]/f.Close.iloc[-6]-1,6)


def test_filing_index_rejects_different_issuer_and_future_time():
    from briefing.edgar_index import parse_rows, primary
    accession='0001628280-26-077532'
    prefix='1318605|Tesla|8-K|2026-12-07|edgar/data/'
    rows=parse_rows([prefix+'1318605/'+accession+'.txt',prefix+'123/'+accession+'.txt'],{'1318605'})
    assert len(rows)==1
    doc='/Archives/edgar/data/1318605/000162828026077532/t.htm'
    html=('<div>Accepted</div><div>2026-12-07 12:00:00</div><table class="tableFile">'
          f'<tr><td>1</td><td></td><td><a href="/ix?doc={doc}">t.htm</a> iXBRL</td><td>8-K</td></tr></table>')
    now=datetime(2026,12,7,17,tzinfo=timezone.utc)
    assert primary(html,'1318605',accession,'8-K',now)==('t.htm',now.isoformat())
    with pytest.raises(ValueError): primary(html,'723125',accession,'8-K',now)
    with pytest.raises(ValueError): primary(html,'1318605',accession,'8-K',now.replace(hour=16))
