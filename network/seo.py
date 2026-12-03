"""
Making club pages easy for search engines and AI answer engines to find, understand and quote.

- **Club pages** (/clubs/<slug>/) get a descriptive title, a meta description (the club's own About
  text, or one made from what it teaches and where), a canonical link, social preview tags, and
  JSON-LD structured data: the club as a schema.org SportsClub (a kind of LocalBusiness) with its
  address, map location, contact details, sports and review rating, plus breadcrumbs. Everything in
  it is also shown on the page.
- **robots.txt** lets every search and AI crawler into Find clubs and club pages, and keeps them out
  of private areas (staff pages, member portals, accounts, payments, kiosks).
- **sitemap.xml** lists Find clubs and every club listed in it.
- Pages that aren't public (accounts, unlisted clubs) carry noindex.
"""
import json
import re

from django.conf import settings
from django.urls import reverse
from django.utils.html import strip_tags

TITLE_LIMIT = 60
DESCRIPTION_LIMIT = 155


def absolute(path):
    return settings.SITE_URL.rstrip('/') + path


def _join(items):
    items = list(items)
    if len(items) <= 1:
        return ''.join(items)
    return ', '.join(items[:-1]) + ' and ' + items[-1]


def _clip(text, limit):
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit - 1].rsplit(' ', 1)[0].rstrip(',;:–- ')
    return cut + '…'


def club_title(org):
    """e.g. "Cardiff Judo: judo classes in Cardiff | Dojo", shortened to fit search results."""
    sports = _join(org.discipline_labels) if org.disciplines else 'martial arts'
    place = f' in {org.city}' if org.city else ''
    for title in (f'{org.name}: {sports} classes{place}', f'{org.name}: martial arts{place}', f'{org.name}{place}', org.name):
        if len(title) + len(' | Dojo') <= TITLE_LIMIT:
            return f'{title} | Dojo'
    return org.name


def club_description(org):
    """The club's own words if it has an About, otherwise what it teaches and where, and what's on the page."""
    if org.about and len(org.about.strip()) >= 50:
        return _clip(strip_tags(org.about), DESCRIPTION_LIMIT)
    sports = _join(org.discipline_labels) if org.disciplines else 'martial arts'
    place = f' in {org.city}' if org.city else ''
    extras = ['timetable' if org.public_timetable else '', 'reviews']
    shown = _join([e for e in extras if e])
    return _clip(f'{org.name} teaches {sports}{place}. See where it trains, its {shown}, and apply to join online.',
                 DESCRIPTION_LIMIT)


def club_url(org):
    return absolute(reverse('network_club', kwargs={'slug': org.slug}))


def logo_url(org):
    return absolute(org.logo.url) if org.logo else ''


def club_structured_data(org, review_summary):
    """JSON-LD for a club page (as text for a <script type="application/ld+json">), matching what it shows."""
    url = club_url(org)
    club = {
        '@type': 'SportsClub', '@id': f'{url}#club', 'name': org.name, 'url': url,
        'description': club_description(org),
    }
    if org.disciplines:
        club['sport'] = org.discipline_labels
    if org.logo:
        club['logo'] = club['image'] = logo_url(org)
    address = {'@type': 'PostalAddress'}
    street = ', '.join(part for part in (org.address_line1, org.address_line2) if part)
    for key, value in (('streetAddress', street), ('addressLocality', org.city), ('postalCode', org.postcode),
                       ('addressCountry', 'GB' if (org.country or '').lower() in ('united kingdom', 'uk', 'gb', '') else org.country)):
        if value:
            address[key] = value
    if len(address) > 1:
        club['address'] = address
    if org.latitude is not None and org.longitude is not None:
        club['geo'] = {'@type': 'GeoCoordinates', 'latitude': float(org.latitude), 'longitude': float(org.longitude)}
    if org.phone:
        club['telephone'] = org.phone
    if org.email:
        club['email'] = org.email
    if org.website:
        club['sameAs'] = [org.website]
    if review_summary and review_summary.get('count'):
        club['aggregateRating'] = {'@type': 'AggregateRating', 'ratingValue': review_summary['average'],
                                   'reviewCount': review_summary['count'], 'bestRating': 5, 'worstRating': 1}
    breadcrumbs = {
        '@type': 'BreadcrumbList',
        'itemListElement': [
            {'@type': 'ListItem', 'position': 1, 'name': 'Find clubs', 'item': absolute(reverse('network_finder'))},
            {'@type': 'ListItem', 'position': 2, 'name': org.name, 'item': url},
        ],
    }
    data = {'@context': 'https://schema.org', '@graph': [club, breadcrumbs]}
    # Safe inside a <script>: no "</script>" (or any "<") can end it early.
    return json.dumps(data, ensure_ascii=False).replace('<', '\\u003c')


def directory():
    """[(town, [club, ...])] for Find clubs' plain list of every listed club, by town then name."""
    from .finder import listed_clubs
    places = {}
    for org in listed_clubs().order_by('name'):
        places.setdefault((org.city or 'Other').strip() or 'Other', []).append(org)
    return sorted(places.items(), key=lambda item: (item[0] == 'Other', item[0].lower()))


def is_listed(org):
    from .finder import listed_clubs
    return listed_clubs().filter(pk=org.pk).exists()


# ── robots.txt and sitemap.xml ─────────────────────────────────────────────

# Private areas: staff pages, member portals and accounts, payments, kiosks, and actions on club pages.
PRIVATE = ('/org/', '/p/', '/account/', '/pay/', '/stripe/', '/kiosk/', '/portal-login/', '/admin/', '/2fa/',
           '/setup/', '/api/', '/login/', '/logout/', '/password-reset/', '/clubs/search.json',
           '/clubs/*/join/', '/clubs/*/favourite/', '/clubs/*/review/')


def robots_txt():
    """Every crawler (search engines and AI assistants alike) may read Find clubs and club pages."""
    lines = ['User-agent: *', 'Allow: /clubs/']
    lines += [f'Disallow: {path}' for path in PRIVATE]
    lines += ['', f'Sitemap: {absolute("/sitemap.xml")}', '']
    return '\n'.join(lines)


def sitemap_urls():
    """(url, lastmod or None): Find clubs, then each listed club (dated by its newest review, if any)."""
    from django.db.models import Max

    from .finder import listed_clubs
    urls = [(absolute(reverse('network_finder')), None)]
    for org in listed_clubs().annotate(reviewed=Max('reviews__created_at')).order_by('name'):
        urls.append((club_url(org), org.reviewed.date() if org.reviewed else None))
    return urls
