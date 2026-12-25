"""Local announcement inbox with optional, explicitly seeded public HTML fetching."""
from .. import ROOT
from ..config import agent_name, product_token
from pathlib import Path
from email import policy
from email.parser import BytesParser
from urllib.parse import urlsplit,urljoin,parse_qs,urldefrag
from collections import OrderedDict
import argparse,json,re,time
import requests
from lxml import etree,html
import robots_txt

def clean(value):
    return ' '.join(value.split())
def unpack(href):
    u=urlsplit(href)
    if u.hostname in ('google.com','www.google.com') and u.path=='/url':
        href=(parse_qs(u.query).get('url') or parse_qs(u.query).get('q') or [href])[0]
    return urldefrag(href)[0] if urlsplit(href).scheme in ('http','https') else ''
def page(body,base,title='',digest=False):
    doc=html.fromstring(body)
    for el in doc.xpath('//script|//style|//noscript|//form|//nav|//footer'):el.drop_tree()
    if digest:
        found=False
        for link in doc.xpath('//a[@href]'):
            url=unpack(link.get('href',''))
            caption=clean(link.text_content())
            if not url or len(caption)<4 or re.search('unsubscribe|manage alert|edit alert|flag as irrelevant',caption,re.I):continue
            text=caption
            for el in link.iterancestors():
                val=clean(' '.join(el.itertext()))
                if len(val)>1600:break
                if len(val)>len(caption)+20:
                    text=val
                    break
            if not re.search(r'hackathon|buildathon|challenge|competition|ideathon',text,re.I):continue
            yield dict(title=caption,source=url,text=text)
            found=True
        if found:return
    root=(doc.xpath('//main|//article') or [doc])[0]
    title=title or clean(doc.xpath('string(//h1)')) or clean(doc.xpath('string(//title)'))
    links=[unpack(urljoin(base,x)) for x in root.xpath('.//a/@href')][:200]
    links=[x for x in links if x and re.search(r'hack|register|apply|challenge|devfolio|unstop|luma\.com|eventbrite',x,re.I)]
    yield dict(title=title,source=base,text=clean(' '.join(root.itertext()))+'\n'+'\n'.join(links))
def load(path):
    ext=path.suffix.lower()
    if ext=='.eml':
        msg=BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        part=msg.get_body(preferencelist=('html','plain'))
        if part is None:return
        title=str(msg.get('Subject',''))
        if part.get_content_type()=='text/html':
            yield from page(part.get_content(),path.name,title,True)
        else:yield dict(title=title,source=path.name,text=part.get_content())
    elif ext=='.jsonl':
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            if line.strip():yield json.loads(line)
    elif ext in ('.xml','.atom','.rss'):
        doc=etree.parse(str(path),etree.XMLParser(resolve_entities=False,load_dtd=False,no_network=True))
        for e in doc.xpath('//*[local-name()="item" or local-name()="entry"]'):
            get=lambda k:e.xpath('string(./*[local-name()="'+k+'"])')
            link=get('link') or e.xpath('string(./*[local-name()="link"]/@href)')
            text=get('description') or get('summary') or get('content')
            yield dict(title=get('title'),source=link,text=html.fragment_fromstring(text,create_parent=True).text_content() if text else '')
    elif ext in ('.html','.htm'):
        yield from page(path.read_text(encoding='utf-8'),path.name)
    elif ext=='.txt':
        txt=path.read_text(encoding='utf-8-sig').strip()
        first,_,rest=txt.partition('\n')
        url=first.strip() if re.fullmatch(r'https?://\S+',first.strip()) else ''
        yield dict(title=None,source=url or path.name,text=rest if url else txt)
def fetch(urls):
    session=requests.Session()
    session.headers['User-Agent']=agent_name()+'/1.0 (personal event reader)'
    rules=robots_txt.Robots(session,token=product_token(agent_name()))
    for url in urls:
        try:
            u=urlsplit(url)
            if u.scheme!='https' or not u.hostname or u.username or u.port not in (443,None):raise ValueError('Use a public HTTPS page')
            if any(u.hostname==d or u.hostname.endswith('.'+d) for d in ('linkedin.com','x.com','twitter.com','t.co','lnkd.in','google.com','bing.com')):
                raise ValueError('Use a saved notice or alert for this site')
            decision=rules.check(url)
            if not decision.get('allowed'):raise ValueError('robots policy or unreachable robots file')
            time.sleep(max(2,float(decision.get('crawl_delay') or 0)))
            with session.get(url,timeout=20,allow_redirects=False,stream=True) as r:
                if r.status_code!=200 or 'html' not in r.headers.get('Content-Type',''):raise ValueError('Expected HTML, received HTTP '+str(r.status_code))
                data=r.raw.read(4000001,decode_content=True)
                if len(data)>4000000:raise ValueError('HTML too large')
                yield from page(data.decode('utf8','replace'),url)
        except Exception as exc:print('Skipped',url,exc)
def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('paths',nargs='*',type=Path)
    p.add_argument('--page',action='append',default=[],help='Public HTTPS organizer page you have checked')
    p.add_argument('--out',default=str(ROOT/'output'/'candidates.json'))
    args=p.parse_args(argv)
    rows=OrderedDict()
    from .announcements import parse   # imported late: spaCy is an optional extra
    def add(rec):
        data=parse(rec)
        key=json.dumps(data,sort_keys=True,ensure_ascii=False)
        rows[key]=data
    for path in (args.paths or [ROOT/'data'/'inbox']):
        for file in sorted(path.iterdir()) if path.is_dir() else [path]:
            try:
                if file.is_file() and file.stat().st_size<10000000:
                    for rec in load(file):add(rec)
            except Exception as e:print('Skipped',file.name,e)
    for rec in fetch(args.page):add(rec)
    Path(args.out).write_text(json.dumps(list(rows.values()),indent=2,ensure_ascii=False),encoding='utf8')
    print(len(rows),'records for review in',args.out)
if __name__=='__main__':main()
