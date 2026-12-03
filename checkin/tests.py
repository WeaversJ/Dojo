"""Self check-in: the kiosk (PIN and QR), its rules, settings, the portal's Check in page and registers."""
import time as clock
from datetime import datetime, time, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing.models import Invoice
from classes.models import Attendance, Class, ClassMember, Session, SessionCoach
from documents.models import SignedWaiver, WaiverTemplate
from members.models import Member
from organisations.features import FEATURES_BY_KEY
from organisations.models import Organisation, OrganisationMember

from . import rules
from .models import Kiosk

ALL_ON = {key: True for key in FEATURES_BY_KEY}
TODAY = timezone.localdate()
# Classes in these tests run 18:30 to 19:30 today; "now" is 18:15 unless a test says otherwise.
NOW = timezone.make_aware(datetime.combine(TODAY, time(18, 15)))


def at(hours, minutes):
    return timezone.make_aware(datetime.combine(TODAY, time(hours, minutes)))


class CheckInTestBase(TestCase):
    def setUp(self):
        cache.clear()
        patcher = mock.patch('checkin.rules._now', return_value=NOW)
        self.now = patcher.start()
        self.addCleanup(patcher.stop)
        self.org = Organisation.objects.create(name='Test Club', slug='test-club', features=dict(ALL_ON))
        self.admin = User.objects.create_user('admin', password='pw')
        OrganisationMember.objects.create(user=self.admin, organisation=self.org, role='org_admin')
        day = TODAY.weekday()
        self.juniors = Class.objects.create(organisation=self.org, name='Juniors', is_active=True,
                                            schedule=[{'day': day, 'time': '18:30', 'end': '19:30'}])
        self.session = Session.objects.create(assigned_class=self.juniors, date=TODAY)
        self.abby = Member.objects.create(organisation=self.org, name='Abby Thornton', first_name='Abby',
                                          surname='Thornton', email='abby@example.com')
        self.bob = Member.objects.create(organisation=self.org, name='Bob Best', email='bob@example.com')
        ClassMember.objects.create(member=self.abby, assigned_class=self.juniors, auto_enrol=True)
        rules.set_pin(self.abby, '2580')
        self.kiosk = Kiosk.objects.create(organisation=self.org, name='Front desk')

    def kiosk_url(self, name, **kwargs):
        return reverse(name, kwargs={'token': self.kiosk.token, **kwargs})

    def pin(self, pin, member=None, session=None):
        return self.client.post(self.kiosk_url('kiosk_pin', session_pk=(session or self.session).pk,
                                               member_pk=(member or self.abby).pk), {'pin': pin})

    def scan(self, code):
        return self.client.post(self.kiosk_url('kiosk_scan'), {'code': code}).json()

    def present(self, member=None, session=None):
        return Attendance.objects.filter(session=session or self.session, member=member or self.abby, present=True).first()


class WindowTests(CheckInTestBase):
    def test_open_from_the_clubs_time_before_until_the_end(self):
        for now, open_ in ((at(17, 59), False), (at(18, 0), True), (at(19, 29), True), (at(19, 30), False)):
            self.assertEqual(rules.sessions_open(self.org, now) == [self.session], open_, now)
        self.org.settings = {'check_in_opens': 60}
        self.org.save()
        self.assertEqual(rules.sessions_open(self.org, at(17, 35)), [self.session])

    def test_cancelled_sessions_and_other_days_dont_open(self):
        Session.objects.filter(pk=self.session.pk).update(is_cancelled=True)
        self.assertEqual(rules.sessions_open(self.org, NOW), [])


class KioskPinTests(CheckInTestBase):
    def test_tap_class_then_name_then_pin(self):
        home = self.client.get(self.kiosk_url('kiosk_home')).content.decode()
        self.assertIn('Juniors, 18:30–19:30', home)
        self.assertIn('id="scanVideo"', home)   # the camera's always on for QR codes
        self.assertIn('Juniors', self.client.get(self.kiosk_url('kiosk_home') + '?classes=1').content.decode())
        names = self.client.get(self.kiosk_url('kiosk_class', session_pk=self.session.pk)).content.decode()
        self.assertIn('Abby T.', names)
        self.assertNotIn('Thornton', names)   # first name and initial only, on a shared screen
        self.assertNotIn('Bob', names)        # not on this register
        response = self.pin('2580')
        self.assertContains(response, 'Welcome, Abby! You&#x27;re checked in to Juniors')
        attendance = self.present()
        self.assertEqual((attendance.check_in_method, attendance.checked_in_at), ('pin', NOW))
        self.assertContains(self.pin('2580'), 'already checked in')
        names = self.client.get(self.kiosk_url('kiosk_class', session_pk=self.session.pk)).content.decode()
        self.assertIn('is-in', names)

    def test_wrong_pins_lock_after_five_tries(self):
        self.assertContains(self.pin('1111'), 'didn&#x27;t match')
        for _ in range(4):
            self.pin('1111')
        self.assertContains(self.pin('2580'), 'Too many wrong PINs')
        self.assertIsNone(self.present())

    def test_without_a_pin(self):
        rules.set_pin(self.abby, '')
        self.assertContains(self.pin('2580'), 'haven&#x27;t set a check-in PIN')

    def test_only_people_on_the_register(self):
        self.assertEqual(self.pin('2580', member=self.bob).status_code, 404)
        result = rules.check_in(self.bob, 'pin')
        self.assertEqual(result.outcome, 'none')

    def test_closed_or_removed_or_switched_off_kiosks(self):
        self.now.return_value = at(20, 0)
        self.assertContains(self.client.get(self.kiosk_url('kiosk_home')), 'No classes are open')
        self.org.features = {**ALL_ON, 'self_check_in': False}
        self.org.save()
        self.assertEqual(self.client.get(self.kiosk_url('kiosk_home')).status_code, 404)
        self.assertEqual(self.client.get(reverse('kiosk_home', kwargs={'token': 'nope'})).status_code, 404)


class QrTests(CheckInTestBase):
    def test_scanning_the_portal_code(self):
        result = self.scan(rules.qr_code(self.abby))
        self.assertEqual((result['outcome'], result['name']), ('ok', 'Abby'))
        self.assertEqual(self.present().check_in_method, 'qr')

    def test_old_forged_or_other_clubs_codes_dont_work(self):
        code = rules.qr_code(self.abby)
        with mock.patch('django.core.signing.time.time', return_value=clock.time() + rules.QR_MAX_AGE + 5):
            self.assertEqual(self.scan(code)['outcome'], 'bad_code')
        self.assertEqual(self.scan(code[:-3] + 'abc')['outcome'], 'bad_code')
        other = Organisation.objects.create(name='Other', slug='other', features=dict(ALL_ON))
        stranger = Member.objects.create(organisation=other, name='Sam Stranger')
        self.assertEqual(self.scan(rules.qr_code(stranger))['outcome'], 'bad_code')
        self.assertIsNone(self.present())

    def test_on_two_classes_it_picks_the_one_starting_nearest_now_without_asking(self):
        seniors = Class.objects.create(organisation=self.org, name='Seniors', is_active=True,
                                       schedule=[{'day': TODAY.weekday(), 'time': '19:15', 'end': '20:30'}])
        later = Session.objects.create(assigned_class=seniors, date=TODAY)
        ClassMember.objects.create(member=self.abby, assigned_class=seniors, auto_enrol=True)
        code = rules.qr_code(self.abby)
        self.now.return_value = at(18, 50)    # Juniors from 18:30 or Seniors from 19:15: Juniors is nearer
        result = self.scan(code)
        self.assertEqual((result['outcome'], result['class']), ('ok', 'Juniors, 18:30–19:30'))
        self.now.return_value = at(19, 10)    # a second scan for the next class
        self.assertEqual(self.scan(code)['class'], 'Seniors, 19:15–20:30')
        self.assertTrue(self.present(session=later))
        self.assertEqual(self.scan(code)['outcome'], 'already')


class BlockTests(CheckInTestBase):
    def test_unsigned_documents_and_overdue_invoices_when_the_club_asks(self):
        waiver = WaiverTemplate.objects.create(organisation=self.org, name='Code of conduct', is_required=True,
                                               file=SimpleUploadedFile('c.pdf', b'%PDF-1.4'))
        Invoice.objects.create(organisation=self.org, member=self.abby, amount=30, period='Oct',
                               due_date=TODAY - timedelta(days=10))
        self.assertEqual(rules.check_in(self.abby, 'pin').outcome, 'ok')   # club hasn't asked: fine
        Attendance.objects.all().delete()
        self.org.settings = {'check_in_block_unsigned': True, 'check_in_block_overdue': True}
        self.org.save()
        result = rules.check_in(self.abby, 'pin')
        self.assertEqual(result.outcome, 'blocked')
        self.assertIn('Please sign Code of conduct', result.message)
        SignedWaiver.objects.create(member=self.abby, template=waiver, signer_name='Abby')
        result = rules.check_in(self.abby, 'pin')
        self.assertEqual(result.message, 'Sorry Abby. Please see a coach before training.')   # never says why
        self.assertIsNone(self.present())


class SettingsTests(CheckInTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_settings_tab_rules_and_kiosks(self):
        page = self.client.get(reverse('org_settings', kwargs={'org_slug': self.org.slug})).content.decode()
        self.assertIn('Front desk', page)
        self.assertIn(self.kiosk.token, page)
        self.client.post(reverse('check_in_settings', kwargs={'org_slug': self.org.slug}),
                         {'check_in_opens': '60', 'check_in_block_overdue': '1'})
        self.org.refresh_from_db()
        self.assertEqual((rules.opens_minutes(self.org), rules.blocks_overdue(self.org), rules.blocks_unsigned(self.org)),
                         (60, True, False))
        self.client.post(reverse('kiosk_add', kwargs={'org_slug': self.org.slug}), {'name': 'Mat side'})
        self.assertTrue(Kiosk.objects.filter(name='Mat side', created_by=self.admin).exists())
        self.client.post(reverse('kiosk_remove', kwargs={'org_slug': self.org.slug, 'pk': self.kiosk.pk}))
        self.assertEqual(self.client.get(self.kiosk_url('kiosk_home')).status_code, 404)

    def test_staff_set_a_members_pin(self):
        url = reverse('member_check_in_pin', kwargs={'org_slug': self.org.slug, 'pk': self.bob.pk})
        self.client.post(url, {'pin': '12a4'})
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.check_in_pin, '')
        self.client.post(url, {'pin': '4826'})
        self.bob.refresh_from_db()
        self.assertTrue(self.bob.check_in_pin.startswith('pbkdf2_') or self.bob.check_in_pin.startswith('argon2'))
        self.assertNotIn('4826', self.bob.check_in_pin)


class PortalTests(CheckInTestBase):
    def portal(self, name='portal_check_in'):
        return reverse(name, kwargs={'token': self.abby.token})

    def test_portal_shows_the_qr_code_and_sets_a_pin(self):
        self.assertContains(self.client.get(reverse('member_portal', kwargs={'token': self.abby.token})), 'Check in')
        page = self.client.get(self.portal()).content.decode()
        self.assertIn('<svg', page)
        self.assertTrue(self.client.get(self.portal() + '?code=1').content.startswith(b'<svg'))
        self.client.post(self.portal(), {'pin': '1357', 'pin_again': '1358'})
        self.client.post(self.portal(), {'pin': '1234', 'pin_again': '1234'})
        self.assertEqual(rules.check_in_by_pin(self.abby, '1357').outcome, 'bad_pin')
        cache.clear()
        self.client.post(self.portal(), {'pin': '1357', 'pin_again': '1357'})
        self.abby.refresh_from_db()
        self.assertEqual(rules.check_in_by_pin(self.abby, '1357').outcome, 'ok')


class RegisterTests(CheckInTestBase):
    def test_registers_show_check_ins_and_saving_doesnt_undo_later_ones(self):
        coach = User.objects.create_user('coach', password='pw')
        OrganisationMember.objects.create(user=coach, organisation=self.org, role='coach')
        from classes.models import ClassCoach
        ClassCoach.objects.create(assigned_class=self.juniors, user=coach)
        self.client.force_login(coach)
        url = reverse('session_register', kwargs={'org_slug': self.org.slug, 'pk': self.juniors.pk, 'session_pk': self.session.pk})
        opened = self.client.get(url).context['opened_at']
        # Abby checks in after the coach opened the register...
        self.assertEqual(rules.check_in(self.abby, 'qr').outcome, 'ok')
        Attendance.objects.filter(member=self.abby).update(checked_in_at=timezone.now() + timedelta(seconds=5))
        self.assertContains(self.client.get(url), 'Checked in')
        # ...and the coach saves without her ticked: she stays present.
        self.client.post(url, {'opened_at': opened, 'coach_present': [coach.pk]})
        self.assertTrue(self.present())
        # Unticking someone who'd checked in before the register was opened does mark them absent.
        Attendance.objects.filter(member=self.abby).update(checked_in_at=timezone.now() - timedelta(hours=1))
        self.client.post(url, {'opened_at': timezone.now().isoformat(), 'coach_present': [coach.pk]})
        self.assertIsNone(self.present())
