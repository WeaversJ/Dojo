"""Pausing a membership from the member portal (and by staff), and cancelling: members/pauses.py."""
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing import schedule
from billing.models import Invoice, InvoiceSchedule
from classes import booking
from classes.models import ClassMember, Session, SessionBooking
from classes.register import register_enrolments
from classes.test_bookings import BookingTestBase
from members import pauses
from members.models import Member, MemberLeavingRequest, MembershipPause

TODAY = timezone.localdate()


class PauseTestBase(BookingTestBase):
    def setUp(self):
        self.org.settings = {**(self.org.settings or {}), 'max_pause_weeks': 4}
        self.org.save(update_fields=['settings'])
        ClassMember.objects.create(member=self.member, assigned_class=self.juniors, auto_enrol=True)
        self.soon = self.session                                   # in 7 days
        self.later = Session.objects.create(assigned_class=self.juniors, date=TODAY + timedelta(days=40))

    def pause(self, starts_on=TODAY, weeks='2', **extra):
        return self.client.post(self.portal('portal_membership'),
                                {'action': 'pause', 'starts_on': starts_on.isoformat(), 'weeks': weeks, **extra})


class PausingTests(PauseTestBase):
    def test_pausing_keeps_their_place_but_takes_them_off_registers_in_the_pause(self):
        response = self.pause(reason='Knee injury')
        self.assertRedirects(response, self.portal('portal_membership'))
        pause = MembershipPause.objects.get()
        self.assertEqual((pause.starts_on, pause.ends_on, pause.reason, pause.created_by),
                         (TODAY, TODAY + timedelta(days=13), 'Knee injury', None))
        self.assertTrue(ClassMember.objects.filter(member=self.member, assigned_class=self.juniors).exists())
        self.assertNotIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.soon)])
        self.assertIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.later)])
        self.assertEqual(booking.session_headcount(self.soon), 0)
        page = self.client.get(self.portal('portal_membership')).content.decode()
        self.assertIn('Your membership is paused until', page)
        self.assertIn('Knee injury', page)
        # The dashboard and My details say so too.
        self.assertContains(self.client.get(self.portal('member_portal')), 'Paused until')
        self.assertContains(self.client.get(self.portal('portal_my_details')), 'Manage your pause')

    def test_a_planned_pause_starts_later(self):
        self.pause(starts_on=TODAY + timedelta(days=35), weeks='1')
        self.assertIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.soon)])
        self.assertNotIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.later)])
        self.assertContains(self.client.get(self.portal('portal_membership')), 'Pause planned from')

    def test_the_clubs_limits(self):
        self.assertContains(self.pause(weeks='5'), 'You can pause for up to 4 weeks.')
        self.assertContains(self.pause(starts_on=TODAY - timedelta(days=1)), 'can&#x27;t start in the past')
        self.assertContains(self.pause(starts_on=TODAY + timedelta(days=120)), 'up to 3 months ahead')
        self.assertFalse(MembershipPause.objects.exists())
        self.pause()
        self.assertContains(self.pause(starts_on=TODAY + timedelta(days=30)), 'already has a pause')
        self.assertEqual(MembershipPause.objects.count(), 1)

    def test_clubs_that_dont_offer_it(self):
        self.org.settings = {**self.org.settings, 'max_pause_weeks': 0}
        self.org.save(update_fields=['settings'])
        page = self.client.get(self.portal('portal_membership')).content.decode()
        self.assertIn('doesn\'t offer pausing online', page)
        self.assertNotIn('name="weeks"', page)
        self.pause()
        self.assertFalse(MembershipPause.objects.exists())

    def test_the_club_sets_the_longest_pause(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('org_settings', kwargs={'org_slug': self.org.slug}),
                         {'action': 'features', 'features': list(self.org.enabled_features), 'max_pause_weeks': '12'})
        self.org.refresh_from_db()
        self.assertEqual(self.org.max_pause_weeks, 12)

    def test_single_sessions_booked_in_the_pause_stay_booked_and_are_listed(self):
        Session.objects.filter(pk=self.soon.pk).update(assigned_class=self.juniors)
        ClassMember.objects.filter(member=self.member).delete()
        booking.book_session(self.member, self.soon)
        self.pause()
        self.assertTrue(SessionBooking.objects.filter(member=self.member, session=self.soon).exists())
        self.assertContains(self.client.get(self.portal('portal_membership')), 'still booked on this session')

    def test_ending_early_and_calling_off(self):
        self.pause()
        MembershipPause.objects.update(starts_on=TODAY - timedelta(days=3))
        self.client.post(self.portal('portal_membership'), {'action': 'end_pause'})
        pause = MembershipPause.objects.get()
        self.assertEqual((pause.ends_on, pause.ended_by), (TODAY - timedelta(days=1), 'member'))
        self.assertIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.soon)])
        # A planned one is just called off.
        pause.delete()
        self.pause(starts_on=TODAY + timedelta(days=10))
        self.client.post(self.portal('portal_membership'), {'action': 'end_pause'})
        self.assertFalse(MembershipPause.objects.exists())


class BookingBackOnTests(PauseTestBase):
    def setUp(self):
        super().setUp()
        self.seniors = type(self.juniors).objects.create(organisation=self.org, name='Seniors', is_active=True)
        self.seniors_session = Session.objects.create(assigned_class=self.seniors, date=TODAY + timedelta(days=8))

    def test_the_booking_page_warns_before_booking_back_on(self):
        self.pause()
        page = self.client.get(self.portal('portal_bookings')).content.decode()
        self.assertIn('Your membership is paused until', page)
        self.assertIn('Booking back on ends your pause today', page)
        self.assertIn('data-confirm-button="Enrol and end my pause"', page)
        self.assertIn('data-confirm-button="Book and end my pause"', page)
        self.assertIn('value="end_pause"', page)   # their own class's sessions: "Book back on"

    def test_enrolling_ends_the_pause(self):
        self.pause()
        MembershipPause.objects.update(starts_on=TODAY - timedelta(days=1))
        self.act(action='enrol', class_id=self.seniors.pk)
        self.assertTrue(ClassMember.objects.filter(member=self.member, assigned_class=self.seniors).exists())
        pause = MembershipPause.objects.get()
        self.assertEqual((pause.ends_on, pause.ended_by), (TODAY - timedelta(days=1), 'booking'))

    def test_booking_back_on_to_their_own_class(self):
        self.pause()
        self.act(action='end_pause')
        self.assertFalse(MembershipPause.objects.exists())   # started today: as if it never was
        self.assertIn(self.member, [cm.member for cm in register_enrolments(self.juniors, self.soon)])

    def test_booking_a_session_calls_off_a_planned_pause_only_if_its_in_it(self):
        self.pause(starts_on=TODAY + timedelta(days=30))
        self.act(action='book', session_id=self.seniors_session.pk)   # before the pause: it stays
        self.assertTrue(MembershipPause.objects.exists())
        page = self.client.get(self.portal('portal_bookings')).content.decode()
        self.assertNotIn('data-confirm-button="Enrol and end my pause"', page)
        in_it = Session.objects.create(assigned_class=self.seniors, date=TODAY + timedelta(days=32))
        self.act(action='book', session_id=in_it.pk)
        self.assertFalse(MembershipPause.objects.exists())


class PausedMembersElsewhereTests(PauseTestBase):
    def test_not_invoiced_for_a_period_dated_in_the_pause(self):
        pauses.start(self.member, TODAY, 2)
        plan = InvoiceSchedule.objects.create(policy=self.standard, enabled=True, send_mode='send',
                                              day_of_month=TODAY.day if TODAY.day <= 28 else 28)
        with self.captureOnCommitCallbacks(execute=True):
            schedule.create_run(plan, 'This month', TODAY)
        billed = set(Invoice.objects.values_list('member__name', flat=True))
        self.assertNotIn('Alice Able', billed)
        self.assertIn('Bob Best', billed)

    def test_not_seen_lately_leaves_them_out(self):
        from members import not_seen
        pauses.start(self.member, TODAY, 2)
        names = [row['member'].name for row in not_seen._rows(self.org, TODAY)]
        self.assertNotIn('Alice Able', names)

    def test_old_stripe_subscriptions_are_paused_too(self):
        Member.objects.filter(pk=self.member.pk).update(subscription_status='active', stripe_subscription_id='sub_1')
        self.member.refresh_from_db()
        with mock.patch('billing.payments.stripe_keys', return_value=mock.Mock(secret='sk')), \
                mock.patch('stripe.Subscription.modify') as modify:
            pauses.start(self.member, TODAY, 2)
            self.assertEqual(modify.call_args.kwargs['pause_collection']['behavior'], 'void')
            pauses.end(self.member, 'member')
            self.assertEqual(modify.call_args.kwargs['pause_collection'], '')


class CancellingTests(PauseTestBase):
    def test_cancelling_tells_the_club_and_suggests_pausing_first(self):
        page = self.client.get(self.portal('portal_membership')).content.decode()
        self.assertIn('Pause instead', page)
        response = self.client.post(self.portal('portal_stop_training'), {'reason': 'Moving away'})
        self.assertRedirects(response, self.portal('portal_membership'))
        self.assertEqual(MemberLeavingRequest.objects.get().reason, 'Moving away')
        page = self.client.get(self.portal('portal_membership')).content.decode()
        self.assertIn('pausing isn\'t available', page)


class StaffPauseTests(PauseTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url = reverse('member_pause', kwargs={'org_slug': self.org.slug, 'pk': self.member.pk})
        self.detail = reverse('member_detail', kwargs={'org_slug': self.org.slug, 'pk': self.member.pk})

    def test_staff_can_pause_for_any_length_and_end_it(self):
        self.client.post(self.url, {'starts_on': TODAY.isoformat(), 'ends_on': (TODAY + timedelta(days=90)).isoformat(),
                                    'reason': 'Broken wrist'})
        pause = MembershipPause.objects.get()
        self.assertEqual((pause.ends_on, pause.created_by), (TODAY + timedelta(days=90), self.admin))
        page = self.client.get(self.detail).content.decode()
        self.assertIn('Paused until', page)
        self.assertIn('Broken wrist', page)
        members = self.client.get(reverse('member_list', kwargs={'org_slug': self.org.slug}), {'show': 'paused'})
        self.assertContains(members, 'Alice Able')
        self.assertNotContains(members, 'Bob Best')
        self.assertContains(members, 'Paused until')
        MembershipPause.objects.update(starts_on=TODAY - timedelta(days=5))
        self.client.post(self.url, {'action': 'end'})
        self.assertEqual(MembershipPause.objects.get().ended_by, 'staff')
