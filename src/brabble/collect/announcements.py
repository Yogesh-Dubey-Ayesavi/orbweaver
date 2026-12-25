"""Small CPU-only, model-free extractor for event leads. Python 3.12."""
import json, re,sys
from datetime import datetime
import spacy
from spacy.matcher import PhraseMatcher

nlp=spacy.blank("en")
phrases=PhraseMatcher(nlp.vocab,attr="LOWER")
for lab,words in {
 'kind':['hackathon','hackathons','challenge','buildathon','ideathon','competition'],
 'remote':['online','virtual','remote','fully remote','remote only'],
 'physical':['in person','in-person','on-site','onsite','offline','on campus','in Mumbai'],
 'mixed':['hybrid','mixed attendance'],
 'registration':['register by','registration deadline','registration closes','applications close','apply by'],
 'submit':['submit by','submissions due','submission deadline','submit before','submission closes'],
 'idea':['idea deadline','ideas due','submit ideas by','deadline for submission of ideas'],
 'start':['kickoff','contest start','build begins','starts on','hacking starts'],
 'results':['winners announced','results on'],
 'unknown':['deadline']
}.items():phrases.add(lab,[nlp.make_doc(w) for w in words])
date=r"(?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}|[A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?),?\s+20\d\d|20\d\d-\d\d-\d\d"
def parse(rec):
    s=(rec.get('title') or '')+'\n'+rec['text'][:60000]
    s=s.replace('–','-').replace('—','-')
    doc=nlp.make_doc(s)
    hits={};dates=[]
    for lab,l,h in phrases(doc):
        key=nlp.vocab.strings[lab]
        span=doc[l:h]
        hits.setdefault(key,span.text)
        if key in ['remote','physical','mixed','kind']:continue
        tail=s[span.end_char:span.end_char+65]
        found=re.match(r'\s*[:.\-]?\s*(?:on\s+)?('+date+r')(?:[ ,@]+(?:at )?\d{1,2}:\d\d(?:\s?[AP]M)?(?:[ ](?:IST|PST|EST|UTC|CET|PT|GMT))?)?',tail,re.I)
        if found:
            d=found.group().strip(' :-')
            if key=='unknown' and any(a['value']==d for a in dates):continue
            dates.append(dict(role=key,value=d,label=span.text))
    for m in re.finditer(r"(\d{1,2} [A-Za-z]{3}'\d{2}, \d{1,2}:\d{2} [AP]M IST)\s+Registration Deadline",s,re.I):
        dates.insert(0,dict(role='registration',value=m[1],label='Registration Deadline'))
    if 'mixed' in hits or ('physical' in hits and 'remote' in hits): mode='mixed or travel risk'
    elif 'physical' in hits:mode='physical signal'
    elif 'remote' in hits:mode='online signal'
    else:mode='unknown'
    get=lambda pattern:[m.group().strip() for m in re.finditer(pattern,s,flags=re.I)]
    amounts=[s[max(0,m.start()-20):m.end()+22].strip() for m in re.finditer(r'(?:₹|\$|INR\b|USD\b)\s*\d[\d,]*(?:\.\d+)?(?:[KkMm]|\s+lakh)?',s,re.I)]
    return dict(source=rec.get('source'),title=rec.get('title'),opportunity_keyword=hits.get('kind'),mode=mode,
        format_evidence=[hits[x] for x in ('remote','physical','mixed') if x in hits],
        dates=dates,team_evidence=get(r'\b(?:solo|individual participation|teams?(?: size)?(?: of)?[: ]+(?:up to )?(?:\d+\s*(?:-|to)\s*\d+|four|\d+))\b')[:4],
        amounts_in_context=amounts[:10],
        links=list(dict.fromkeys(u.rstrip('.,;)') for u in get(r'https?://[^\s<>]+'))),
        review_required=True)
def main(argv=None):
    for line in open((argv or sys.argv[1:])[0],encoding='utf8'):
        if line.strip():print(json.dumps(parse(json.loads(line)),ensure_ascii=False))
if __name__=='__main__':
    main()
