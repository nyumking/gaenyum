"""Read just the issuer's record from the SEC nightly submissions archive."""
from datetime import timedelta
from email.utils import parsedate_to_datetime
import io
import json
import re
from zipfile import ZipFile
import requests

BULK = 'https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip'


class Archive(io.RawIOBase):
    """Seekable, bounded HTTPS range reader. Reject stale or changing archives."""
    def __init__(self, agent, now, pace):
        self.pos = 0
        self.calls = 0
        self.agent, self.pace = agent, pace
        self.length = None
        self.tail = self._get(-65536, 65536)
        age = now - parsedate_to_datetime(self.modified)
        if not timedelta() <= age <= timedelta(hours=48):
            raise ValueError('expired archive')
        self.head = b''
        self.start = 0

    def _get(self, start, size):
        self.calls += 1
        if self.calls > 48 or not 0 < size <= 256*1024*1024:
            raise ValueError('archive budget exceeded')
        span = f'{start}-{start+size-1}' if start >= 0 else str(start)
        headers = {'User-Agent': self.agent, 'Range': 'bytes='+span, 'Accept-Encoding': 'identity'}
        if self.length is not None:
            headers['If-Range'] = self.modified
        self.pace()
        with requests.get(BULK, headers=headers, stream=True, timeout=(7, 35), allow_redirects=False) as resp:
            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', resp.headers.get('Content-Range', ''))
            if resp.status_code != 206 or not match:
                raise ValueError('official bulk range unavailable')
            lo, hi, total = map(int, match.groups())
            modified = resp.headers['Last-Modified']
            if self.length is not None and (total != self.length or modified != self.modified):
                raise ValueError('archive changed')
            if lo != (total+start if start < 0 else start) or hi-lo+1 != size:
                raise ValueError('invalid archive range')
            self.modified, self.length = modified, total
            data = resp.raw.read(size+1)
            if len(data) != size:
                raise ValueError('incomplete archive')
            return data

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = [0, self.pos, self.length][whence] + offset
        if self.pos < 0:
            raise ValueError('invalid seek')
        return self.pos

    def read(self, n=-1):
        start = self.pos
        n = self.length-start if n < 0 else min(n, self.length-start)
        if n <= 0:
            return b''
        if start >= self.length-len(self.tail):
            data = self.tail[start-self.length:][:n]
        elif self.start <= start and start+n <= self.start+len(self.head):
            data = self.head[start-self.start:start-self.start+n]
        else:
            self.start = start
            self.head = self._get(start, min(max(n, 8192), self.length-start))
            data = self.head[:n]
        self.pos += len(data)
        return data


def lookup(cik, now, agent, cache, pace):
    if cache.get('bulk_failed'):
        raise ValueError('bulk service unavailable for this run')
    if 'bulk' not in cache:
        try:
            cache['bulk'] = ZipFile(Archive(agent, now, pace))
        except Exception:
            cache['bulk_failed'] = True
            raise
    z = cache['bulk']
    info = z.getinfo(f'CIK{int(cik):010d}.json')
    if info.file_size > 16*1024*1024 or info.compress_size > 16*1024*1024:
        raise ValueError('unexpected filing index size')
    data = json.loads(z.read(info))
    if int(data['cik']) != int(cik):
        raise ValueError('SEC CIK mismatch')
    return data, z.fp.modified
