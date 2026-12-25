"""Read one MLH directory page and write in-person candidates for review."""
from ..config import agent_name, product_token
import argparse
import csv
from datetime import date, datetime
from pathlib import Path
import extruct
from lxml import html
import requests
import mapsee_ingest_jsonld as mc
import robots_txt

def parse(page,url):
    titles={}
    for card in html.fromstring(page).xpath('//*[@itemtype="https://schema.org/Event"]'):
        key=card.xpath('.//meta[@itemprop="url"]/@content')
        name=card.xpath('.//h4//text()')
        if key and name:
            titles[key[0]]=' '.join(' '.join(name).split())
    seen=set()
    for e in extruct.extract(page,base_url=url,syntaxes=['microdata'],uniform=True)['microdata']:
        if not mc._is_event(e) or not str(e.get('eventAttendanceMode','')).endswith('/OfflineEventAttendanceMode'):
            continue
        name=e.get('name') or titles.get(e.get('url'))
        place=e.get('location') or {}
        address=place.get('address',{}) if isinstance(place,dict) else {}
        if not isinstance(address,dict):
            continue
        start=e.get('startDate','')
        end=e.get('endDate','')
        key=(e.get('url'),start)
        if key in seen or not name or not start or not key[0] or mc.dead_status(e):
            continue
        try:
            if date.fromisoformat(start[:10]) < date.today():
                continue
        except ValueError:
            continue
        seen.add(key)
        yield dict(title=name,city=address.get('addressLocality'),region=address.get('addressRegion'),
                   country=address.get('addressCountry'),start_as_published=start,end_as_published=end,
                   organizer_page=key[0],directory=url,review='Directory only. Verify format, local times and registration.')

def main(argv=None):
    ap=argparse.ArgumentParser(prog='brabble mlh',description=__doc__)
    ap.add_argument('--season',type=int,default=2027)
    ap.add_argument('--output',default='mlh_candidates.csv')
    ap.add_argument('--html',type=Path,help='Optional local copy of the directory HTML')
    opt=ap.parse_args(argv)
    url=f'https://www.mlh.com/seasons/{opt.season}/events'
    if opt.html:
        page=opt.html.read_text(encoding='utf-8')
    else:
        with requests.Session() as session:
            session.headers.update({'User-Agent':agent_name()+'/1.0 (personal event reader)'})
            robots=robots_txt.Robots(session,token=product_token(agent_name()))
            response=mc._ask(session,robots,url,2,None,None,mc.BudgetExpired(0),{})
            if response is None:
                raise SystemExit('Request skipped by site or crawl policy.')
            response.raise_for_status()
            page=response.text
    rows=list(parse(page,url))
    if not rows:
        raise SystemExit('No upcoming in-person cards found. Check the season and current markup.')
    with open(opt.output,'w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({k:("'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v)
                             for k,v in row.items()})
    print(f'{len(rows)} candidates, including {sum(row["country"]=="IN" for row in rows)} in India. Saved {opt.output}.')

if __name__=='__main__':
    main()
