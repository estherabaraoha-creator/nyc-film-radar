#!/usr/bin/env python3
"""NYC Film Radar v2: discover event candidates from venue pages, sitemaps and feeds.
Uses only public, robots-allowed pages. Dates must be explicit; no invented showtimes.
"""
import csv, json, re, time, argparse, xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse, urldefrag
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from dateutil.parser import parse as dateparse

TZ=ZoneInfo('America/New_York')
VENUES={
'Film Forum':'https://filmforum.org/', 'IFC Center':'https://www.ifccenter.com/',
'Metrograph':'https://metrograph.com/', 'Film at Lincoln Center':'https://www.filmlinc.org/',
'BAM':'https://www.bam.org/', 'MoMA':'https://www.moma.org/',
'Anthology Film Archives':'https://anthologyfilmarchives.org/',
'Nitehawk Cinema':'https://nitehawkcinema.com/',
'Angelika Film Center':'https://www.angelikafilmcenter.com/',
'Alamo Drafthouse':'https://drafthouse.com/'}
PATTERNS={
'Premiere':r'\b(?:premiere|first look|advance screening|sneak preview)\b',
'Q&A / filmmaker':r'\b(?:q\s*&\s*a|filmmaker|director in person|cast in person|conversation with|post.screening discussion|special guest)\b',
'Film festival':r'\b(?:film festival|festival screening|festival premiere)\b',
'Rare format':r'\b(?:35\s?mm|70\s?mm|16\s?mm|on film|film print)\b',
'Repertory / retrospective':r'\b(?:retrospective|repertory|restoration|anniversary screening|cult classic|one.night.only|special screening|double feature)\b',
'Free / exclusive':r'\b(?:free screening|members.only|invitation.only|exclusive screening)\b'}
PATH=re.compile(r'film|movie|cinema|screen|event|calendar|program|festival|premier|series|special|schedule|what.s.on|showtime',re.I)
BAD=re.compile(r'privacy|terms|contact|about|donate|account|login|shop|cart|press|faq|jobs|accessibility',re.I)
DATE=re.compile(r'\b(?:20\d\d-\d{1,2}-\d{1,2}|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2}(?:,?\s+20\d\d)?)(?:\s+(?:at\s+)?\d{1,2}(?::\d\d)?\s*(?:am|pm))?\b',re.I)
FIELDS=['title','venue','start_date','end_date','category','description','event_url','ticket_url','collected_at']
AGENT='NYCFilmRadar/2.0 (respectful public event discovery)'

def dt(value,now):
 try:
  v=dateparse(str(value),default=now.replace(month=1,day=1,hour=0,minute=0,second=0,microsecond=0))
  if v.tzinfo is None:v=v.replace(tzinfo=TZ)
  return v.astimezone(TZ)
 except (ValueError,TypeError,OverflowError):return None

def labels(s):return ', '.join(k for k,p in PATTERNS.items() if re.search(p,s,re.I))
def valid(d,now,end):return d is not None and now.date()<=d.date()<=end.date()
def text(v):
 if isinstance(v,dict):return str(v.get('name') or v.get('url') or '')
 if isinstance(v,list):return ', '.join(map(text,v))
 return str(v or '')
def nodes(v):
 if isinstance(v,list):
  for x in v:yield from nodes(x)
 if isinstance(v,dict):
  yield v
  for k in ('@graph','mainEntity','itemListElement'):
   if k in v:yield from nodes(v[k])

def extract(soup,venue,url,now,end):
 out=[];seen=set()
 def add(title,date,category,description,link,ticket='',end_date=''):
  if not title or not category or not valid(date,now,end):return
  key=(title.casefold(),date.isoformat())
  if key in seen:return
  seen.add(key)
  out.append(dict(title=title[:180],venue=venue,start_date=date.isoformat(),end_date=end_date,category=category,description=description[:600],event_url=urljoin(url,link or url),ticket_url=urljoin(url,ticket) if ticket else '',collected_at=now.isoformat()))
 for script in soup.select('script[type="application/ld+json"]'):
  try:data=json.loads(script.string or script.get_text())
  except (ValueError,TypeError):continue
  for o in nodes(data):
   typ=o.get('@type',[]);typ=[typ] if isinstance(typ,str) else typ
   if not any('event' in str(x).lower() for x in typ):continue
   title=text(o.get('name'));description=BeautifulSoup(text(o.get('description')),'html.parser').get_text(' ',strip=True)
   cat=labels(title+' '+description)
   offer=o.get('offers') or {};offer=offer[0] if isinstance(offer,list) and offer else offer
   ticket=offer.get('url','') if isinstance(offer,dict) else ''
   add(title,dt(o.get('startDate'),now),cat,description,text(o.get('url')) or url,ticket)
 # Fallback: only extract from localized event-like blocks containing an explicit date AND special-event terms.
 for block in soup.select('article, li, [class*="event"], [class*="screening"], [class*="showtime"]')[:600]:
  raw=block.get_text(' ',strip=True)
  if not (30<=len(raw)<=1100):continue
  cat=labels(raw)
  if not cat:continue
  match=DATE.search(raw)
  if not match:continue
  heading=block.find(['h1','h2','h3','h4'])
  anchor=block.find('a',href=True)
  title=heading.get_text(' ',strip=True) if heading else (anchor.get_text(' ',strip=True) if anchor else '')
  if not 3<=len(title)<=180:continue
  date=dt(match.group(),now)
  # Avoid treating undated yearless past dates as next year's events.
  if date and not re.search(r'20\d\d',match.group()) and date.date()<now.date():continue
  add(title,date,cat,raw,anchor.get('href') if anchor else url)
 return out

def main():
 p=argparse.ArgumentParser();p.add_argument('--days',type=int,default=90);p.add_argument('--max-pages',type=int,default=50);p.add_argument('--delay',type=float,default=1.5);p.add_argument('--output',default='nyc_special_screenings.csv');a=p.parse_args()
 now=datetime.now(TZ);end=now+timedelta(days=max(1,min(365,a.days)));s=requests.Session();s.headers.update({'User-Agent':AGENT})
 rows=[]
 for venue,root in VENUES.items():
  host=(urlparse(root).hostname or '').removeprefix('www.');robots=RobotFileParser();robots.set_url(urljoin(root,'/robots.txt'))
  try:robots.read()
  except Exception as ex:print(f'{venue}: robots unavailable ({ex}); skipped');continue
  queue=[root];seen=set();max_pages=max(1,min(200,a.max_pages))
  # Sitemaps can reveal event pages that ordinary navigation hides.
  sitemap_urls=robots.site_maps() or [urljoin(root,'/sitemap.xml')]
  for sm in sitemap_urls[:3]:
   if not robots.can_fetch(AGENT,sm):continue
   try:
    r=s.get(sm,timeout=12);r.raise_for_status()
    if len(r.content)>3_000_000:continue
    xml=ET.fromstring(r.content)
    locs=[e.text for e in xml.iter() if e.tag.endswith('loc') and e.text]
    for link in locs[:1000]:
     if urlparse(link).hostname and urlparse(link).hostname.removeprefix('www.')==host and PATH.search(urlparse(link).path) and not BAD.search(link) and link not in queue:queue.append(link)
   except (requests.RequestException,ET.ParseError):pass
  while queue and len(seen)<max_pages:
   url=urldefrag(queue.pop(0))[0]
   if url in seen or not robots.can_fetch(AGENT,url):continue
   seen.add(url)
   try:
    r=s.get(url,timeout=15)
    if r.status_code in (403,429):print(f'{venue}: access restricted ({r.status_code})');break
    r.raise_for_status()
    if 'text/html' not in r.headers.get('Content-Type',''):continue
    soup=BeautifulSoup(r.text,'html.parser');rows.extend(extract(soup,venue,url,now,end))
    for tag in soup.select('a[href]')[:1200]:
     link=urldefrag(urljoin(url,tag['href']))[0];u=urlparse(link)
     if u.scheme not in ('http','https') or (u.hostname or '').removeprefix('www.')!=host:continue
     if BAD.search(u.path) or not PATH.search(u.path+' '+tag.get_text(' ',strip=True)[:80]):continue
     if re.search(r'\.(?:pdf|jpg|png|zip|mp4)$',u.path,re.I):continue
     if link not in seen and link not in queue:queue.append(link)
   except requests.RequestException as ex:print(f'{venue}: request error: {ex}')
   finally:time.sleep(max(1,a.delay))
  print(f'{venue}: visited {len(seen)} pages; {sum(x["venue"]==venue for x in rows)} candidates')
 unique={}
 for row in rows:unique.setdefault((row['venue'].casefold(),row['title'].casefold(),row['start_date']),row)
 result=sorted(unique.values(),key=lambda x:(x['start_date'],x['venue']))
 with open(a.output,'w',encoding='utf-8-sig',newline='') as f:
  w=csv.DictWriter(f,fieldnames=FIELDS);w.writeheader();w.writerows(result)
 print(f'Saved {len(result)} candidates. Verify each listing on the cinema website; missing events are possible.')
if __name__=='__main__':main()
