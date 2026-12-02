"""Waiting lists for full sessions, with offers held for a time: classes/waitlist.py."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from classes import booking, waitlist
from classes.models import ClassMember, Session, SessionAbsence, SessionBooking, SessionWaitlistEntry
from classes.test_bookings import BookingTestBase
from jobs.registry import JOBS
from members.models import Member

Status = SessionWaitlistEntry.Status


class WaitlistTestBase(BookingTestBase):
    def setUp(self):
        self.juniors.max_capacity = 1
        self.juniors.save(update_fields=['max_capacity'])
        self.carol = Member.objects.create(organisation=self.org, name='Carol Cole', email='carol@example.com',
                                           billing_policy=self.standard)
        booking.book_session(self.other, self.session)   # Bob takes the only place
        mail.outbox.clear()

    def entry(self, member=None):
        return SessionWaitlistEntry.objects.get(session=self.session, member=member or self.member)


class JoiningTests(WaitlistTestBase):
    def test_a_full_session_offers_the_waiting_list(self):
        page = self.client.get(self.portal('portal_bookings')).content.decode()
        self.assertIn('Join waiting list', page)
        self.act(action='join_waitlist', session_id=self.session.pk)
        self.assertEqual(self.entry().status, Status.WAITING)
        page = self.client.get(self.portal('portal_bookings')).content.decode()
        self.assertIn('Waiting list: number 1', page)
        waitlist.join(self.carol, self.session)
        self.assertEqual(waitlist.position(self.entry(self.carol)), 2)
        self.act(action='leave_waitlist', session_id=self.session.pk)
        self.assertFalse(SessionWaitlistEntry.objects.filter(member=self.member).exists())
        self.assertEqual(waitlist.position(self.entry(self.carol)), 1)

    def test_only_when_full_and_not_already_on_the_register(self):
        with self.assertRaises(booking.BookingError):
            waitlist.join(self.other, self.session)   # booked already
        self.juniors.max_capacity = 5
        self.juniors.save(update_fields=['max_capacity'])
        with self.assertRaisesMessage(booking.BookingError, 'has space'):
            waitlist.join(self.member, self.session)
        self.juniors.max_capacity = 1
        self.juniors.save(update_fields=['max_capacity'])
        ClassMember.objects.create(member=self.member, assigned_class=self.juniors, auto_enrol=False)
        waitlist.join(self.member, self.session)   # not auto-enrolled: fine


class OfferTests(WaitlistTestBase):
    def setUp(self):
        super().setUp()
        waitlist.join(self.member, self.session)
        waitlist.join(self.carol, self.session)

    def test_a_cancelled_booking_offers_the_place_to_the_first_in_line_and_holds_it(self):
        booking.cancel_session_booking(self.other, self.session)
        alice = self.entry()
        self.assertEqual(alice.status, Status.OFFERED)
        self.assertAlmostEqual(alice.offer_expires_at, timezone.now() + timedelta(minutes=120), delta=timedelta(seconds=30))
        offer = [m for m in mail.outbox if m.to == ['alice@example.com']][-1]
        self.assertIn('A place is free: Juniors', offer.subject)
        self.assertIn(self.portal('portal_bookings'), offer.body)
        self.assertEqual(self.entry(self.carol).status, Status.WAITING)
        # Held: nobody else can take it...
        dave = Member.objects.create(organisation=self.org, name='Dave', billing_policy=self.standard)
        with self.assertRaisesMessage(booking.BookingError, 'full'):
            booking.book_session(dave, self.session)
        # ...but Alice can.
        page = self.client.get(self.portal('portal_bookings')).content.decode()
        self.assertIn('A place is free for you', page)
        self.act(action='accept_offer', session_id=self.session.pk)
        self.assertTrue(SessionBooking.objects.filter(session=self.session, member=self.member).exists())
        self.assertEqual(self.entry().status, Status.BOOKED)

    def test_declining_passes_it_on(self):
        booking.cancel_session_booking(self.other, self.session)
        self.act(action='decline_offer', session_id=self.session.pk)
        self.assertEqual((self.entry().status, self.entry(self.carol).status), (Status.DECLINED, Status.OFFERED))

    def test_an_expired_offer_passes_on_when_the_job_runs(self):
        booking.cancel_session_booking(self.other, self.session)
        later = timezone.now() + timedelta(minutes=121)
        waitlist.run(later)
        self.assertEqual((self.entry().status, self.entry(self.carol).status), (Status.EXPIRED, Status.OFFERED))
        self.assertIn('offer_waiting_list_places', [name for name, _, _ in JOBS])
        with self.assertRaisesMessage(booking.BookingError, 'expired'):
            with mock.patch('classes.waitlist.timezone.now', return_value=later):
                waitlist.accept(self.member, self.session)

    def test_offers_never_run_past_when_booking_closes(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        Session.objects.filter(pk=self.session.pk).update(date=tomorrow)
        self.juniors.schedule = [{'day': tomorrow.weekday(), 'time': '18:00'}]
        self.juniors.save(update_fields=['schedule'])
        self.session.refresh_from_db()
        self.org.settings = {**(self.org.settings or {}), 'waitlist_offer_minutes': 1440, 'booking_cutoff_hours': 2}
        self.org.save(update_fields=['settings'])
        SessionBooking.objects.filter(member=self.other).delete()
        waitlist.run()
        closes = booking.session_start(self.session) - timedelta(hours=2)
        self.assertLessEqual(self.entry().offer_expires_at, closes)

    def test_other_ways_a_place_frees_up(self):
        # An enrolled member skipping the session.
        SessionBooking.objects.all().delete()
        ClassMember.objects.create(member=self.other, assigned_class=self.juniors, auto_enrol=True)
        waitlist.run()
        self.assertEqual(self.entry().status, Status.WAITING)   # still full
        booking.skip_session(self.other, self.session)
        self.assertEqual(self.entry().status, Status.OFFERED)

    def test_the_job_catches_places_freed_by_staff(self):
        SessionBooking.objects.filter(member=self.other).delete()   # e.g. staff removed the booking
        self.assertEqual(self.entry().status, Status.WAITING)
        self.assertEqual(waitlist.run(), 1)
        self.assertEqual(self.entry().status, Status.OFFERED)

    def test_booking_or_enrolling_takes_them_off_the_list(self):
        booking.enrol(self.carol, self.juniors)
        self.assertEqual(self.entry(self.carol).status, Status.BOOKED)

    def test_the_register_shows_the_waiting_list(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('session_register', kwargs={'org_slug': self.org.slug, 'pk': self.juniors.pk,
                                                                    'session_pk': self.session.pk})).content.decode()
        self.assertIn('Waiting list', page)
        self.assertLess(page.index('Alice Able'), page.rindex('Carol Cole'))


class SettingsTests(WaitlistTestBase):
    def test_the_club_sets_how_long_a_place_is_held(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('org_settings', kwargs={'org_slug': self.org.slug}),
                         {'action': 'features', 'features': list(self.org.enabled_features), 'waitlist_offer_minutes': '30'})
        self.org.refresh_from_db()
        self.assertEqual(waitlist.offer_minutes(self.org), 30)
        waitlist.join(self.member, self.session)
        booking.cancel_session_booking(self.other, self.session)
        self.assertAlmostEqual(self.entry().offer_expires_at, timezone.now() + timedelta(minutes=30), delta=timedelta(seconds=30))
