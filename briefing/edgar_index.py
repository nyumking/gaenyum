"""SEC quarter-to-date index, a prior-business-day discovery feed, not live submissions."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from .documents import get_html

BASE = 'https://www.sec.gov/Archives/'
FORMS = ('8-K', '8-K/A', '10-Q', '10-K', '6-K', '20-F')


def parse_rows(lines, allowed):
    result = []
    for line in lines:
        cols = line.split('|')
        if len(cols) != 5 or cols[0] not in allowed or cols[2] not in FORMS:
            continue
        cik, issuer, form, day, path = cols
        m = re.fullmatch(r'edgar/data/'+cik+r'/(\d{10}-\d{2}-\d{6})\.txt',path.strip())
        if m and re.fullmatch(r'\d{4}-\d\d-\d\d',day):
            result.append((cik,issuer,form,day,m[1]))
    return result


def quarter(day, agent, cache, pace, allowed):
    url = BASE+f'edgar/full-index/{day.year}/QTR{(day.month-1)//3+1}/master.idx'
    if url in cache:
        return cache[url]
    cache[url] = []
    pace()
    with requests.get(url, timeout=(6,30), headers={'User-Agent':agent},
                      stream=True, allow_redirects=False) as r:
        if r.status_code != 200:
            raise ValueError('SEC master index unavailable')
        def bounded():
            size = 0
            for line in r.iter_lines(chunk_size=65536):
                size += len(line)
                if size > 128*1024*1024:
                    raise ValueError('quarterly index budget exceeded')
                yield line.decode('latin1')
        cache[url] = parse_rows(bounded(),allowed)
    return cache[url]


def primary(html, cik, accession, form, now):
    soup = BeautifulSoup(html, 'html.parser')
    label = soup.find(string=lambda x:x and x.strip()=='Accepted')
    if not label:
        raise ValueError('missing filing acceptance')
    stamp = label.parent.find_next_sibling()
    accepted = datetime.strptime(stamp.get_text(strip=True),'%Y-%m-%d %H:%M:%S').replace(
        tzinfo=ZoneInfo('America/New_York')).astimezone(timezone.utc)
    if accepted>now:
        raise ValueError('later filing')
    for row in soup.select('table.tableFile tr'):
        cells = row.select('td')
        if len(cells)<4 or cells[0].get_text(strip=True)!='1' or cells[3].get_text(strip=True)!=form:
            continue
        doc = cells[2].get_text(strip=True)
        doc = re.sub(r'\s*iXBRL$', '', doc, flags=re.I)
        if not re.fullmatch(r'[\w.-]+\.html?',doc,re.I|re.ASCII):
            continue
        expected=f"/Archives/edgar/data/{cik}/{accession.replace('-','')}/{doc}"
        if not any(a.get('href','').split('doc=')[-1]==expected for a in cells[2].select('a')):
            continue
        return doc, accepted.isoformat()
    raise ValueError('unverified primary filing URL')


def lookup(symbol, cik, now, agent, cache, pace, allowed):
    if cache.get('mapping',{}).get(symbol)!=cik:
        raise ValueError('requires verified SEC mapping')
    start=now.date()-timedelta(days=30)
    first=quarter(start, agent, cache, pace, allowed)
    last=quarter(now.date(), agent, cache, pace, allowed)
    rows=sorted({r for r in first+last if r[0]==cik and start.isoformat()<=r[3]<=now.date().isoformat()},
                key=lambda r:r[3],reverse=True)
    recent={k:[] for k in ['filingDate','acceptanceDateTime','accessionNumber','primaryDocument','form']}
    for _,issuer,form,day,accession in rows[:2]:
        url=BASE+f"edgar/data/{cik}/{accession.replace('-','')}/{accession}-index.htm"
        pace()
        html,meta=get_html(url,agent)
        if urlsplit(meta['url']).path!=urlsplit(url).path:
            raise ValueError('wrong filing index')
        doc,accepted=primary(html,cik,accession,form,now)
        for k,v in zip(recent,(day,accepted,accession,doc,form)):
            recent[k].append(v)
    if not recent['filingDate']:
        raise ValueError('no verified issuer filing in quarter index')
    return {'name':rows[0][1], 'tickers':[symbol], 'filings':{'recent':recent}}
