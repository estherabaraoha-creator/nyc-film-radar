#!/usr/bin/env python3
"""Discover NYC special film events from public cinema pages and JSON-LD.

Install: pip install requests beautifulsoup4 python-dateutil
Run: python nyc_special_screenings.py --days 90 --max-pages 35
This is a best-effort discovery tool, not a guaranteed complete listing.
"""
import argparse
import csv
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urldefrag
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dateutil.parser import parse as parse_date

VENUES = {
    'Film Forum': 'https://filmforum.org/',
    'IFC Center': 'https://www.ifccenter.com/',
    'Metrograph': 'https://metrograph.com/',
    'Film at Lincoln Center': 'https://www.filmlinc.org/',
    'BAM': 'https://www.bam.org/',
    'MoMA': 'https://www.moma.org/',
    'Anthology Film Archives': 'https://anthologyfilmarchives.org/',
    'Nitehawk Cinema': 'https://nitehawkcinema.com/',
    'Angelika Film Center': 'https://www.angelikafilmcenter.com/',
    'Alamo Drafthouse': 'https://drafthouse.com/',
}
EVENT_TERMS = {
    'Premiere': r'\b(?:premiere|first look|advance screening|sneak preview)\b',
    'Q&A / filmmaker': r'\b(?:q\s*&\s*a|filmmaker|director in person|cast in person|conversation with|post-screening discussion)\b',
    'Film festival': r'\b(?:film festival|festival screening|festival premiere)\b',
    'Rare format': r'\b(?:35mm|70mm|16mm|print screening)\b',
    'Repertory / retrospective': r'\b(?:retrospective|repertory|restoration|anniversary screening|cult classic|one night only|special screening)\b',
    'Free / exclusive': r'\b(?:free screening|members.only|invitation.only|exclusive screening)\b',
}
DISCOVERY = re.compile(r'film|cinema|movie|screen|event|calendar|program|festival|premier|series|special|schedule|ticket|what.s.on', re.I)
EXCLUDE = re.compile(r'privacy|terms|contact|about|donate|membership|account|login|shop|cart|press|faq', re.I)
HEADERS = {'User-Agent': 'NYCSpecialScreeningsBot/1.0 (public event discovery; respectful crawl)'}
TZ = ZoneInfo('America/New_York')
FIELDS = ['title', 'venue', 'start_date', 'end_date', 'category', 'description', 'event_url', 'ticket_url', 'collected_at']


def iso_date(value):
    if not value:
        return ''
    try:
        dt = parse_date(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ).isoformat()
    except (ValueError, TypeError, OverflowError):
        return ''


def classify(text):
    return ', '.join(label for label, pattern in EVENT_TERMS.items() if re.search(pattern, text, re.I))


def clean(value):
    if isinstance(value, dict):
        return str(value.get('name') or value.get('url') or '')
    if isinstance(value, list):
        return ', '.join(clean(v) for v in value)
    return str(value or '').strip()


def json_nodes(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from json_nodes(item)
    elif isinstance(obj, dict):
        yield obj
        for key in ('@graph', 'mainEntity', 'itemListElement'):
            if key in obj:
                yield from json_nodes(obj[key])


def event_rows(soup, venue, page_url, now, cutoff):
    rows = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue
        for obj in json_nodes(payload):
            types = obj.get('@type', [])
            types = [types] if isinstance(types, str) else types
            if not any(str(t).lower().endswith('event') or str(t).lower() == 'screeningevent' for t in types):
                continue
            title = clean(obj.get('name'))
            start = iso_date(obj.get('startDate'))
            if not title or not start:
                continue
            dt = datetime.fromisoformat(start)
            if not (now <= dt <= cutoff):
                continue
            description = BeautifulSoup(clean(obj.get('description')), 'html.parser').get_text(' ', strip=True)[:600]
            categories = classify(' '.join((title, description, clean(obj.get('eventAttendanceMode')))))
            if not categories:
                continue  # Exclude ordinary showtimes without special-event evidence.
            offers = obj.get('offers') or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            ticket = offers.get('url', '') if isinstance(offers, dict) else ''
            rows.append({
                'title': title, 'venue': venue, 'start_date': start,
                'end_date': iso_date(obj.get('endDate')), 'category': categories,
                'description': description, 'event_url': urljoin(page_url, clean(obj.get('url')) or page_url),
                'ticket_url': urljoin(page_url, ticket) if ticket else '',
                'collected_at': now.isoformat(),
            })
    return rows


def crawl_venue(session, venue, root, max_pages, delay, now, cutoff):
    domain = urlparse(root).hostname or ''
    robots = RobotFileParser()
    robots.set_url(urljoin(root, '/robots.txt'))
    try:
        robots.read()
    except Exception as exc:
        print(f'  Skipping {venue}: robots.txt unavailable ({exc})')
        return []
    queue, seen, results = [root], set(), []
    while queue and len(seen) < max_pages:
        url = queue.pop(0)
        url, _ = urldefrag(url)
        if url in seen or not robots.can_fetch(HEADERS['User-Agent'], url):
            continue
        seen.add(url)
        try:
            response = session.get(url, timeout=15)
            if response.status_code in (403, 429):
                print(f'  Access limited ({response.status_code}); stopping {venue}')
                break
            response.raise_for_status()
            if 'text/html' not in response.headers.get('Content-Type', ''):
                continue
            soup = BeautifulSoup(response.text, 'html.parser')
            results.extend(event_rows(soup, venue, url, now, cutoff))
            candidates = []
            for a in soup.select('a[href]'):
                href = urljoin(url, a['href'])
                parsed = urlparse(href)
                if parsed.scheme not in ('http', 'https') or (parsed.hostname or '').removeprefix('www.') != domain.removeprefix('www.'):
                    continue
                path = parsed.path.lower()
                label = a.get_text(' ', strip=True)[:100]
                if EXCLUDE.search(path) or not DISCOVERY.search(path + ' ' + label):
                    continue
                if re.search(r'\.(?:pdf|jpg|png|zip|mp4)$', path):
                    continue
                candidates.append(urldefrag(href)[0])
            for link in candidates:
                if link not in seen and link not in queue:
                    queue.append(link)
        except requests.RequestException as exc:
            print(f'  Could not read {url}: {exc}')
        finally:
            time.sleep(delay)
    print(f'  {venue}: visited {len(seen)} pages; {len(results)} special-event records')
    return results


def main():
    p = argparse.ArgumentParser(description='Find special film screenings in NYC')
    p.add_argument('--days', type=int, default=90, help='Upcoming days (default 90)')
    p.add_argument('--max-pages', type=int, default=35, help='Maximum pages per venue (default 35)')
    p.add_argument('--delay', type=float, default=2.0, help='Seconds between requests (minimum 1)')
    p.add_argument('--output', default='nyc_special_screenings.csv')
    args = p.parse_args()
    now = datetime.now(TZ)
    cutoff = now + timedelta(days=max(1, min(args.days, 365)))
    session = requests.Session()
    session.headers.update(HEADERS)
    all_rows = []
    for venue, root in VENUES.items():
        all_rows.extend(crawl_venue(session, venue, root, max(1, min(args.max_pages, 200)), max(args.delay, 1), now, cutoff))
    unique = {}
    for row in all_rows:
        key = (row['venue'].casefold(), row['title'].casefold(), row['start_date'])
        unique.setdefault(key, row)
    rows = sorted(unique.values(), key=lambda r: (r['start_date'], r['venue']))
    with open(args.output, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f'Saved {len(rows)} candidate special screenings to {args.output}')
    print('Note: Some sites use JavaScript or block crawling. Verify dates and tickets on the venue page.')


if __name__ == '__main__':
    main()
