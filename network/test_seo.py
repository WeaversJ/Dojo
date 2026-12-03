"""Search-friendly club pages: titles, descriptions, structured data, robots.txt and the sitemap (network/seo.py)."""
import json
import re

from django.test import override_settings
from django.urls import reverse

from members.models import Member
from network import seo
from network.models import ClubReview

from .tests import NetworkTestBase

SITE = 'https://dojo.example.org'


def structured_data(html):
    match = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return json.loads(match.group(1))


@override_settings(SITE_URL=SITE)
class ClubPageTests(NetworkTestBase):
    def setUp(self):
        self.cardiff.about = ('Cardiff Judo has taught judo in the city centre since 1998. Juniors from age 5, '
                              'adults of every level, and a competition squad.')
        self.cardiff.phone, self.cardiff.email, self.cardiff.website = '029 2000 0000', 'hello@cardiffjudo.example', 'https://cardiffjudo.example'
        self.cardiff.city = 'Cardiff'
        self.cardiff.save()
        self.url = reverse('network_club', kwargs={'slug': self.cardiff.slug})

    def page(self):
        return self.client.get(self.url).content.decode()

    def test_title_description_canonical_and_social_tags(self):
        html = self.page()
        self.assertIn('<title>Cardiff Judo: Judo classes in Cardiff | Dojo</title>', html)
        self.assertIn('<meta name="description" content="Cardiff Judo has taught judo in the city centre since 1998.', html)
        self.assertIn(f'<link rel="canonical" href="{SITE}/clubs/{self.cardiff.slug}/">', html)
        self.assertIn('<meta property="og:title" content="Cardiff Judo">', html)
        self.assertIn('<meta name="robots" content="index, follow, max-image-preview:large">', html)

    def test_structured_data_matches_the_page(self):
        reviewer = self._account()
        ClubReview.objects.create(organisation=self.cardiff, account=reviewer, rating=4, text='Great club')
        graph = structured_data(self.page())['@graph']
        club = next(item for item in graph if item['@type'] == 'SportsClub')
        self.assertEqual(club['name'], 'Cardiff Judo')
        self.assertEqual(club['url'], f'{SITE}/clubs/{self.cardiff.slug}/')
        self.assertEqual(club['sport'], ['Judo'])
        self.assertEqual((club['address']['addressLocality'], club['address']['postalCode'], club['address']['addressCountry']),
                         ('Cardiff', 'AB1 2CD', 'GB'))
        self.assertAlmostEqual(club['geo']['latitude'], 51.4816)
        self.assertEqual((club['telephone'], club['email'], club['sameAs']),
                         ('029 2000 0000', 'hello@cardiffjudo.example', ['https://cardiffjudo.example']))
        self.assertEqual((club['aggregateRating']['ratingValue'], club['aggregateRating']['reviewCount']), (4.0, 1))
        crumbs = next(item for item in graph if item['@type'] == 'BreadcrumbList')
        self.assertEqual([i['name'] for i in crumbs['itemListElement']], ['Find clubs', 'Cardiff Judo'])

    def test_no_rating_without_reviews_and_nothing_can_break_out_of_the_script(self):
        self.cardiff.about = 'Fun judo </script><script>alert(1)</script> for everyone, with lots more to say about it.'
        self.cardiff.save()
        html = self.page()
        self.assertNotIn('<script>alert(1)', html)
        club = structured_data(html)['@graph'][0]
        self.assertNotIn('aggregateRating', club)

    def test_a_description_without_an_about(self):
        self.cardiff.about = ''
        self.cardiff.save()
        self.assertEqual(seo.club_description(self.cardiff),
                         'Cardiff Judo teaches Judo in Cardiff. See where it trains, its reviews, and apply to join online.')

    def test_long_names_get_shorter_titles(self):
        self.cardiff.name = 'The Very Long Named Cardiff and District Judo and Jiu-Jitsu Club'
        self.assertLessEqual(len(seo.club_title(self.cardiff)), 66)

    def test_unlisted_clubs_arent_indexed(self):
        self.cardiff.listed_in_finder = False
        self.cardiff.save()
        account = self._account()
        Member.objects.create(organisation=self.cardiff, name='Sam Smith', account=account)
        self.client.force_login(account.user)
        self.assertIn('<meta name="robots" content="noindex">', self.page())

    def _account(self):
        email = f'r{ClubReview.objects.count()}@example.com'
        self.sign_up(email=email)
        return self.account(email)


@override_settings(SITE_URL=SITE)
class SiteWideTests(NetworkTestBase):
    def test_robots_txt_lets_crawlers_into_club_pages_and_out_of_private_areas(self):
        response = self.client.get('/robots.txt')
        self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
        text = response.content.decode()
        self.assertIn('User-agent: *\nAllow: /clubs/', text)
        for private in ('/org/', '/p/', '/account/', '/pay/', '/kiosk/', '/clubs/*/join/'):
            self.assertIn(f'Disallow: {private}\n', text)
        self.assertIn(f'Sitemap: {SITE}/sitemap.xml', text)
        self.assertNotIn('GPTBot', text)   # no AI crawler is shut out

    def test_sitemap_lists_find_clubs_and_listed_clubs_only(self):
        self.london.listed_in_finder = False
        self.london.save()
        xml = self.client.get('/sitemap.xml').content.decode()
        self.assertIn(f'<loc>{SITE}/clubs/</loc>', xml)
        self.assertIn(f'<loc>{SITE}/clubs/{self.cardiff.slug}/</loc>', xml)
        self.assertNotIn(self.london.slug, xml)

    def test_find_clubs_lists_every_club_as_plain_links(self):
        html = self.client.get(reverse('network_finder')).content.decode()
        self.assertIn('<meta name="robots" content="index, follow">', html)
        self.assertIn(f'<link rel="canonical" href="{SITE}/clubs/">', html)
        self.assertIn('All clubs on Dojo', html)
        for club in (self.cardiff, self.newport, self.london):
            self.assertIn(f'href="/clubs/{club.slug}/"', html)

    def test_private_pages_are_noindex(self):
        self.assertIn('<meta name="robots" content="noindex">', self.client.get(reverse('network_login')).content.decode())
        member = Member.objects.create(organisation=self.cardiff, name='Pat')
        portal = self.client.get(reverse('member_portal', kwargs={'token': member.token})).content.decode()
        self.assertIn('<meta name="robots" content="noindex, nofollow">', portal)
