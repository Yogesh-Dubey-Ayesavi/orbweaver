"""Optional, small source adapters. Pipe stdout to a .jsonl file for extract.py."""
from ..config import agent_name, product_token
import argparse, os, json, time, re
from urllib.parse import urljoin
import requests
from lxml import html,etree
import robots_txt

def emit(url,title,text):
    print(json.dumps(dict(source=url,title=title,text=text),ensure_ascii=False))
def dev():
    root='https://dev.to/challenges'
    session=requests.Session()
    session.headers['User-Agent']=agent_name()+'/1.0 (personal event reader)'
    robots=robots_txt.Robots(session,token=product_token(agent_name()))
    def read(url):
        policy=robots.check(url)
        if not policy['allowed']: raise ValueError('Site policy or robots unavailable')
        time.sleep(max(1.5,float(policy.get('crawl_delay') or 0)))
        page=session.get(url,allow_redirects=False,timeout=20)
        if page.status_code!=200: raise ValueError(str(page.status_code))
        return html.fromstring(page.content,parser=html.HTMLParser(encoding='utf-8'))
    listing=read(root)
    seen=set()
    for a in listing.xpath('//a[contains(@href,"/challenges/")]'):
        section=a.xpath('preceding::h2[1]')
        if not section or 'Active Challenges' not in section[0].text_content():continue
        link=urljoin(root,a.get('href'))
        if not re.fullmatch(r'https://dev\.to/challenges/[a-z0-9-]+',link) or link in seen:continue
        seen.add(link)
        if len(seen)>8:break
        page=read(link)
        title=page.xpath('string(//title)').split(' - DEV Challenge')[0].strip()
        lines=[' '.join(x.text_content().split()) for x in page.xpath('//p|//li') if not x.xpath('.//li')]
        emit(link,title,'Online challenge\n'+'\n'.join(lines))
def feed(path):
    root=etree.parse(path,etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False))
    for e in root.xpath('//*[local-name()="item" or local-name()="entry"]'):
        read=lambda q:e.xpath('string(./*[local-name()="'+q+'"])')
        link=read('link') or e.xpath('string(./*[local-name()="link"]/@href)')
        desc=read('description') or read('summary') or read('content')
        if desc:emit(link,read('title'),html.fragment_fromstring(desc,create_parent=True).text_content())
def xsearch(query):
    # Only on explicit invocation. The X developer account can incur usage charges.
    r=requests.get('https://api.x.com/2/tweets/search/recent',headers={'Authorization':'Bearer '+os.environ['X_BEARER_TOKEN']},params={'query':query,'max_results':10,'tweet.fields':'created_at,entities'},timeout=25)
    r.raise_for_status()
    for p in r.json().get('data',[]):
        text=p['text']
        for u in p.get('entities',{}).get('urls',[]):
            text=text.replace(u['url'],u.get('expanded_url') or u['url'])
        emit('https://x.com/i/web/status/'+p['id'],None,text)
def main(argv=None):
    cli=argparse.ArgumentParser(prog='brabble dev-feed',description=__doc__)
    opt=cli.add_mutually_exclusive_group(required=True)
    opt.add_argument('--dev',action='store_true')
    opt.add_argument('--feed',help='Local RSS or Atom file')
    opt.add_argument('--x-query',help='One billed search request. Requires X_BEARER_TOKEN')
    a=cli.parse_args(argv)
    if a.dev:dev()
    elif a.feed:feed(a.feed)
    else:xsearch(a.x_query)
if __name__=='__main__':
    main()
