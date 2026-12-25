import os, sys
from pathlib import Path
os.environ.setdefault('AGENT_NAME', 'TestBot')
from brabble.listing import pilot as b
from scrapy.http import HtmlResponse, TextResponse
seen=[]
class Fixture:
    def process_request(self,request):
        u=request.url
        seen.append(u)
        common=dict(url=u,encoding="utf-8",request=request)
        if u.endswith("robots.txt"):
            return TextResponse(**common,body=b"User-agent: *\nDisallow: /hack/forbidden\n")
        if u.endswith("index"):
            return HtmlResponse(**common,body=b'<a href="/hack/forbidden">Hackathon</a><a href="/events/1">Campus</a><a href="/events/1">Duplicate</a><a href="https://outside.example/hack">Hack</a><a href="/blog">About</a>')
        return HtmlResponse(**common,body=b'<script type="application/ld+json">{"@type":"Hackathon","name":"Build Club","startDate":"2030-11-10"}</script>')
def cp(settings):
    settings.update(DOWNLOADER_MIDDLEWARES={Fixture: 900},DOWNLOAD_DELAY=0,LOG_LEVEL='WARNING')
    return Orig(settings)
Orig=b.CrawlerProcess
b.CrawlerProcess=cp
sys.argv=['pilot','https://school.example/index']
b.main()
print(seen)
assert seen == ['https://school.example/robots.txt','https://school.example/index','https://school.example/events/1']
