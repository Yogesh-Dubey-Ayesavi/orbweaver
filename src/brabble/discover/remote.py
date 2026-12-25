"""Extract candidate facts from public Unstop pages and Eventbrite JSON-LD."""
from ..config import agent_name, product_token
from pathlib import Path
from datetime import datetime,timezone,timedelta
from lxml import html
import requests,re,json,time
import robots_txt
import mapsee_ingest_jsonld as mapsee
IST=timezone(timedelta(hours=5,minutes=30))
def clean(s):return ' '.join(s.split())
def get(rx,s):
    found=re.search(rx,s,re.I)
    return found.group(1) if found else None

def parse(page,url):
    doc=html.fromstring(page)
    if 'api.unstop.com/' in url:
        body=clean(' '.join(doc.xpath('//body//text()[not(ancestor::style or ancestor::script)]')))
        text=re.split('Contact the organisers|Featured Opportunities|Similar Opportunities',body)[0]
        reg=get(r"(\d{1,2} \w{3}'\d{2}, \d+:\d+ [AP]M) IST Registration Deadline",text)
        dt=datetime.strptime(reg,"%d %b'%y, %I:%M %p").replace(tzinfo=IST) if reg else None
        neg=get(r'(.{0,28}\b(?:offline|hybrid|in.person|on.campus)\b.{0,40})',text)
        pos=get(r"(.{0,12}(?:(?:completely|fully|global) online|mode:\s*online)\b.{0,25})",text)
        return dict(title=clean(doc.xpath('string(//h1)')),organizer=clean(doc.xpath('string(//h2)')),
            apply=doc.xpath('string(//link[@rel="canonical"]/@href)'),source=url,
            format='review' if neg or not pos else 'remote_candidate',evidence=neg or pos,
            registration_ist=dt.isoformat() if dt else None,team=get(r'Team Size (.*?) Eligibility',text),
            eligibility=get(r'Eligibility (.*?) Refer & Win',text),fee='Free' if 'Free Register' in text else None,
            reward_evidence=get(r'((?:₹|INR )\s*[\d,]+.{0,32})',text),
            stages=[clean(x.text_content()) for x in doc.xpath('//h3') if clean(x.text_content()) in text][:6])
    for event in mapsee._page_events(page):
        if mapsee.dead_status(event):continue
        mode=event.get('eventAttendanceMode','')
        return dict(title=event.get('name'),format='remote_candidate' if str(mode).endswith('/OnlineEventAttendanceMode') else 'review',
                    evidence=mode,source=url,start=event.get('startDate'),end=event.get('endDate'),
                    registration_ist=None,offers=event.get('offers'))
    return dict(source=url,format='review',reason='No recognized event markup')

def run(local=None):
    urls=json.load(open('unstop.json'))+['https://www.eventbrite.com/e/callinio-hackathon-1-online-48-ore-tickets-2005970749511']
    session=requests.Session()
    session.headers.update({'User-Agent':agent_name()+'/1.0 (personal event reader)'})
    robots=robots_txt.Robots(session,token=product_token(agent_name()))
    rows=[]
    for i,url in enumerate(urls):
        try:
            if local:
                page=(Path(local)/(f'unstop{i}.html' if i<len(urls)-1 else '17.html')).read_text()
            else:
                response=mapsee._ask(session,robots,url,1.2,None,None,mapsee.BudgetExpired(0),{})
                if response is None:raise ValueError('Request skipped by crawl policy')
                response.raise_for_status()
                page=response.text
            rows.append(parse(page,url))
        except Exception as exc:
            rows.append(dict(source=url,format='review',error=str(exc)))
    Path('raw_candidates.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    print(len(rows),'pages,',sum(x['format']=='remote_candidate' for x in rows),'remote candidates. Check format, dates and eligibility before publishing.')
if __name__=='__main__':main()
