#!/usr/bin/env python3
"""Public employee directory crawler for Danish and English websites.

This is a best-effort extractor, not a guarantee that every site exposes staff
in a machine-readable way. It never logs in or bypasses access restrictions.

Windows:
    py -m pip install requests beautifulsoup4 pandas openpyxl
    py employee_scraper.py https://lab.dk/kontakt/ --max-pages 50

Optional JavaScript rendering:
    py -m pip install playwright
    py -m playwright install chromium
    py employee_scraper.py https://example.com --javascript
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, Tag

LOG = logging.getLogger('staff_scraper')
USER_AGENT = 'PublicStaffDirectoryResearchBot/1.1'
FIELDS = ('name', 'job_title', 'department', 'company', 'work_email',
          'work_phone', 'location', 'biography', 'education', 'profile_links', 'source_url')
EMAIL_RE = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
PHONE_RE = re.compile(r'(?:Tlf\.?|Telefon|Phone|Tel\.?|Mobile|Mobil)\s*:?\s*(\+?\d[\d ()-]{5,22}\d)', re.I)
STAFF_LINK_RE = re.compile(
    r'(kontakt|medarbejd|ansatte|personale|ledelse|team|om-os|personer|'
    r'contact|staff|employee|people|faculty|directory|leadership|about-us|'
    r'our-team|management|profile|profil|department|afdeling|chemists|kemikere)', re.I)
STAFF_CARD_SELECTORS = (
    '[itemtype*="schema.org/Person"], [itemtype*="schema.org/person"],'
    '.h-card, .staff-card, .person-card, .team-member, .staff-member,'
    '.employee-card, .faculty-member, .employee, .staff-profile,'
    '[class*="person-card"], [class*="staff-card"], [class*="team-member"]'
)
NAME_SELECTORS = '[itemprop="name"], .p-name, .person-name, .staff-name, .employee-name, .name, h2, h3, h4'
TITLE_SELECTORS = '[itemprop="jobTitle"], .job-title, .position, .role, .job, .stilling, .titel'
DEPT_SELECTORS = '[itemprop="department"], .department, .afdeling, .unit'
SOCIAL = ('linkedin.com/in/', 'orcid.org/', 'researchgate.net/profile/')
BLOCKED_EXTENSIONS = re.compile(r'\.(?:pdf|jpe?g|png|gif|webp|zip|docx?|xlsx?|mp4)(?:$|\?)', re.I)


@dataclass
class Employee:
    name: str = ''
    job_title: str = ''
    department: str = ''
    company: str = ''
    work_email: str = ''
    work_phone: str = ''
    location: str = ''
    biography: str = ''
    education: str = ''
    profile_links: str = ''
    source_url: str = ''


def tidy(value: object) -> str:
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def visible(element: Tag | None) -> str:
    return tidy(element.get_text(' ', strip=True)) if element else ''


def canonical(url: str) -> str:
    return urldefrag(url)[0].rstrip('/')


def jsonld_people(soup: BeautifulSoup) -> list[dict]:
    """Read schema.org Person entries, including nested @graph and ItemList data."""
    output = []
    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            types = node.get('@type', [])
            if isinstance(types, str):
                types = [types]
            if any(t.rsplit('/', 1)[-1] == 'Person' for t in types) and node.get('name'):
                output.append(node)
            for value in node.values():
                if isinstance(value, (list, dict)):
                    visit(value)
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            visit(json.loads(script.string or script.get_text()))
        except (ValueError, TypeError):
            continue
    return output


def schema_value(person: dict, key: str) -> str:
    value = person.get(key, '')
    if isinstance(value, dict):
        return tidy(value.get('name') or value.get('@id'))
    if isinstance(value, list):
        return '; '.join(schema_value({'v': item}, 'v') for item in value)
    return tidy(value)


def get_email(block: Tag) -> str:
    link = block.select_one('a[href^="mailto:"]')
    if link:
        value = link.get('href', '')[7:].split('?', 1)[0].strip()
        if EMAIL_RE.fullmatch(value):
            return value
    return ''


def get_phone(block: Tag) -> str:
    link = block.select_one('a[href^="tel:"]')
    if link:
        return tidy(link.get('href', '')[4:])
    match = PHONE_RE.search(visible(block))
    return tidy(match.group(1)) if match else ''


def person_links(block: Tag, url: str) -> str:
    links = [urljoin(url, a.get('href', '')) for a in block.select('a[href]')
             if any(domain in a.get('href', '').lower() for domain in SOCIAL)]
    return '; '.join(dict.fromkeys(links))


def likely_name(value: str) -> bool:
    """Conservative language-independent name heuristic, not a name database."""
    value = tidy(value)
    return (2 <= len(value.split()) <= 6 and len(value) <= 85
            and not re.search(r'\d|@|[:/]|\b(?:contact|kontakt|email|telefon|phone|staff|team)\b', value, re.I))


def from_card(card: Tag, url: str) -> Employee | None:
    name = visible(card.select_one(NAME_SELECTORS))
    if not likely_name(name):
        return None
    return Employee(name=name, job_title=visible(card.select_one(TITLE_SELECTORS)),
                    department=visible(card.select_one(DEPT_SELECTORS)),
                    work_email=get_email(card), work_phone=get_phone(card),
                    biography=visible(card.select_one('.bio, .biography, [itemprop="description"]'))[:1500],
                    profile_links=person_links(card, url), source_url=url)


def from_email_block(link: Tag, url: str) -> Employee | None:
    """Fallback for custom directory tiles, including lab.dk-style layouts.

    Find the smallest surrounding element containing the person's email plus
    other identifying text. Never associate a generic footer email with a name
    from elsewhere on the page.
    """
    email = link.get('href', '')[7:].split('?', 1)[0].strip()
    if not EMAIL_RE.fullmatch(email):
        return None
    candidates = []
    for parent in list(link.parents)[:9]:
        if parent.name in ('html', 'body', 'main', 'article'):
            break
        content = visible(parent)
        if len(content) <= 450 and len(parent.select('a[href^="mailto:"]')) == 1:
            candidates.append(parent)
    # Prefer the smallest block with a plausible name, not merely an email.
    for block in candidates:
        strings = [tidy(s) for s in block.stripped_strings]
        strings = [s for s in strings if s and not EMAIL_RE.search(s)
                   and not re.match(r'^(tlf|telefon|phone|tel|mobil|e-mail|email)\b', s, re.I)]
        name = next((s for s in strings if likely_name(s)), '')
        if not name:
            continue
        title = next((s for s in strings if s != name and len(s) < 110), '')
        return Employee(name=name, job_title=title, work_email=email,
                        work_phone=get_phone(block), profile_links=person_links(block, url),
                        source_url=url)
    return None


def extract(html: str, url: str) -> tuple[list[Employee], BeautifulSoup]:
    """Combine structured data, common staff cards, and custom email tiles."""
    soup = BeautifulSoup(html, 'html.parser')
    records = []
    # Read structured data BEFORE removing scripts.
    for person in jsonld_people(soup):
        records.append(Employee(
            name=schema_value(person, 'name'), job_title=schema_value(person, 'jobTitle'),
            department=schema_value(person, 'department'), company=schema_value(person, 'worksFor'),
            work_email=schema_value(person, 'email').removeprefix('mailto:'),
            work_phone=schema_value(person, 'telephone'),
            location=schema_value(person, 'workLocation'),
            biography=schema_value(person, 'description')[:1500],
            education=schema_value(person, 'alumniOf'),
            profile_links=schema_value(person, 'sameAs'), source_url=url))
    # Remove noise before interpreting text; preserve hyperlinks for crawling.
    for tag in soup.select('script, style, noscript'):
        tag.decompose()
    for card in soup.select(STAFF_CARD_SELECTORS):
        record = from_card(card, url)
        if record:
            records.append(record)
    for link in soup.select('a[href^="mailto:"]'):
        record = from_email_block(link, url)
        if record:
            records.append(record)
    # Profile pages without cards, but with a named heading and direct work email.
    if not records and STAFF_LINK_RE.search(url):
        main = soup.select_one('main, article')
        if main:
            heading = main.select_one('h1')
            name = visible(heading)
            if likely_name(name) and get_email(main) and len(main.select('a[href^="mailto:"]')) == 1:
                records.append(Employee(name=name, job_title=visible(main.select_one(TITLE_SELECTORS)),
                                        work_email=get_email(main), work_phone=get_phone(main),
                                        source_url=url))
    return records, soup


class Crawler:
    def __init__(self, args):
        self.args = args
        self.session = requests.Session()
        self.session.headers['User-Agent'] = USER_AGENT
        self.robots = {}
        self.last_request = {}
        self.playwright = None
        self.browser = None

    def permitted(self, url: str) -> bool:
        """Check robots.txt. If its status cannot be established, skip the host."""
        parsed = urlparse(url)
        origin = f'{parsed.scheme}://{parsed.netloc}'
        if origin not in self.robots:
            rp = RobotFileParser()
            rp.set_url(origin + '/robots.txt')
            try:
                rp.read()
                self.robots[origin] = rp
            except Exception as error:
                LOG.warning('Could not read robots.txt for %s: %s', origin, error)
                self.robots[origin] = None
        rp = self.robots[origin]
        return rp is not None and rp.can_fetch(USER_AGENT, url)

    def fetch(self, url: str) -> str | None:
        origin = f'{urlparse(url).scheme}://{urlparse(url).netloc}'
        robots = self.robots[origin]
        wait = max(self.args.delay, robots.crawl_delay(USER_AGENT) or 0)
        remaining = wait - (time.monotonic() - self.last_request.get(origin, 0))
        if remaining > 0:
            time.sleep(remaining)
        self.last_request[origin] = time.monotonic()
        try:
            response = self.session.get(url, timeout=25)
            response.raise_for_status()
            if urlparse(response.url).hostname != urlparse(url).hostname:
                return None
            if not self.permitted(response.url) or 'html' not in response.headers.get('Content-Type', 'text/html'):
                return None
            html = response.text
            if self.args.javascript and len(BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)) < 300:
                if self.browser is None:
                    from playwright.sync_api import sync_playwright
                    self.playwright = sync_playwright().start()
                    self.browser = self.playwright.chromium.launch(headless=True)
                page = self.browser.new_page()
                try:
                    page.goto(url, wait_until='domcontentloaded', timeout=25000)
                    page.wait_for_timeout(1200)
                    html = page.content()
                finally:
                    page.close()
            return html
        except Exception as error:
            LOG.warning('Skipping %s: %s', url, error)
            return None

    def run(self) -> tuple[list[Employee], int]:
        """Breadth-first crawl within each input host, with a global page cap."""
        people: dict[tuple, Employee] = {}
        visited = set()
        try:
            for site in self.args.sites:
                root = canonical(site if '://' in site else 'https://' + site)
                host = urlparse(root).hostname
                if not host:
                    continue
                queue = deque([(root, 0)])
                queued = {root}
                while queue and len(visited) < self.args.max_pages:
                    url, depth = queue.popleft()
                    if url in visited or depth > self.args.depth or BLOCKED_EXTENSIONS.search(url):
                        continue
                    if urlparse(url).hostname != host or not self.permitted(url):
                        continue
                    visited.add(url)
                    html = self.fetch(url)
                    if html is None:
                        continue
                    records, soup = extract(html, url)
                    for record in records:
                        # Deduplicate by email when possible; otherwise name + company/host.
                        key = (host, record.work_email.casefold()) if record.work_email else (
                            host, record.name.casefold(), record.job_title.casefold())
                        if key not in people:
                            people[key] = record
                        else:
                            existing = people[key]
                            for field in FIELDS:
                                if field == 'source_url':
                                    if record.source_url not in existing.source_url.split('; '):
                                        existing.source_url += '; ' + record.source_url
                                elif not getattr(existing, field) and getattr(record, field):
                                    setattr(existing, field, getattr(record, field))
                    if depth < self.args.depth:
                        for link in soup.select('a[href]'):
                            next_url = canonical(urljoin(url, link.get('href', '')))
                            if (urlparse(next_url).scheme in ('http', 'https')
                                    and urlparse(next_url).hostname == host
                                    and next_url not in queued
                                    and STAFF_LINK_RE.search(next_url + ' ' + visible(link))):
                                queue.append((next_url, depth + 1))
                                queued.add(next_url)
                    LOG.info('%d pages | %d records | %s', len(visited), len(people), url)
        finally:
            if self.browser:
                self.browser.close()
            if self.playwright:
                self.playwright.stop()
        return list(people.values()), len(visited)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('sites', nargs='+', help='Public website URLs, one or more')
    parser.add_argument('--max-pages', type=int, default=150, help='Total pages to visit (default 150)')
    parser.add_argument('--depth', type=int, default=4, help='Link depth from each starting URL (default 4)')
    parser.add_argument('--delay', type=float, default=2, help='Minimum seconds between requests (default 2)')
    parser.add_argument('--javascript', action='store_true', help='Render sparse JavaScript pages with Playwright')
    parser.add_argument('--output', default='employees', help='Output filename prefix')
    args = parser.parse_args()
    if args.max_pages < 1 or args.depth < 0 or args.delay < 1:
        parser.error('Use --max-pages >= 1, --depth >= 0 and --delay >= 1')
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    records, pages = Crawler(args).run()
    rows = [asdict(record) for record in records]
    with open(args.output + '.csv', 'w', newline='', encoding='utf-8-sig') as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with open(args.output + '.json', 'w', encoding='utf-8') as output:
        json.dump(rows, output, ensure_ascii=False, indent=2)
    try:
        import pandas as pd
        pd.DataFrame(rows, columns=FIELDS).to_excel(args.output + '.xlsx', index=False)
    except ImportError:
        LOG.warning('Install pandas and openpyxl to enable Excel export')
    print(f'Finished: {pages} pages visited, {len(records)} employee records. Output: {args.output}.*')


if __name__ == '__main__':
    main()
