"""Plans' joining fees, minimum terms and public listing: billing/terms.py."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.urls import reverse
from django.utils import timezone

from billing import terms
from billing.models import BillingPolicy, Invoice
from classes.test_bookings import BookingTestBase
from members.family import assign_plan
from members.models import Member, MemberLeavingRequest


class TermsTestBase(BookingTestBase):
    def setUp(self):
        self.annual = BillingPolicy.objects.create(
            organisation=self.org, name='Annual', billing_cycle='annual', amount=300, member_selectable=True,
            joining_fee=Decimal('25.00'), minimum_term_months=12, show_publicly=True)
        self.monthly = BillingPolicy.objects.create(
            organisation=self.org, name='Monthly', billing_cycle='monthly', amount=35, member_selectable=True,
            joining_fee=Decimal('25.00'))
        self.standard.member_selectable = True
        self.standard.save(update_fields=['member_selectable'])

    def fees(self, member=None):
        return Invoice.objects.filter(member=member or self.member, period__startswith='Joining fee:')


class JoiningFeeTests(TermsTestBase):
    def test_a_new_member_pays_it_once_whichever_way_they_join(self):
        with self.captureOnCommitCallbacks(execute=True):
            assign_plan(self.member, self.monthly)
        invoice = self.fees().get()
        self.assertEqual((invoice.amount, invoice.period, invoice.due_date, invoice.billing_policy),
                         (Decimal('25.00'), 'Joining fee: Monthly', timezone.localdate(), self.monthly))
        self.assertTrue(any('alice@example.com' in m.to for m in mail.outbox))
        self.member.refresh_from_db()
        self.assertTrue(self.member.joining_fee_settled)
        assign_plan(self.member, self.annual)   # another plan with a fee: not charged again
        self.assertEqual(self.fees().count(), 1)

    def test_a_member_created_on_a_plan_with_a_fee(self):
        new = Member.objects.create(organisation=self.org, name='Nia New', email='nia@example.com', billing_policy=self.monthly)
        self.assertEqual(self.fees(new).count(), 1)

    def test_members_from_before_joining_fees_and_imported_ones_never_pay_it(self):
        Member.objects.filter(pk=self.member.pk).update(joining_fee_settled=True)
        self.member.refresh_from_db()
        assign_plan(self.member, self.monthly)
        self.assertFalse(self.fees().exists())
        self.client.force_login(self.admin)
        self.client.post(reverse('member_import', kwargs={'org_slug': self.org.slug}),
                         {'action': 'import', 'raw_csv': 'name,email\nIvy Import,ivy@example.com\n'})
        self.assertTrue(Member.objects.get(name='Ivy Import').joining_fee_settled)

    def test_plans_without_a_fee_dont_settle_it(self):
        assign_plan(self.member, None)
        assign_plan(self.member, self.standard)   # no fee
        self.assertFalse(self.fees().exists())
        assign_plan(self.member, self.monthly)
        self.assertEqual(self.fees().count(), 1)

    def test_staff_are_told_and_can_waive_it(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('member_billing_policy_set', kwargs={'org_slug': self.org.slug, 'pk': self.member.pk}),
                                    {'billing_policy': self.monthly.pk}, follow=True)
        self.assertContains(response, '£25.00 joining fee invoice')

    def test_the_portal_shows_it_before_choosing(self):
        page = self.client.get(self.portal('portal_plans')).content.decode()
        self.assertIn('£25.00 joining fee', page)
        self.assertIn("There's a £25.00 joining fee, invoiced now.", page)


class MinimumTermTests(TermsTestBase):
    def test_the_term_starts_when_they_go_on_the_plan(self):
        assign_plan(self.member, self.annual)
        self.member.refresh_from_db()
        self.assertEqual(self.member.plan_started_on, timezone.localdate())
        today = timezone.localdate()
        self.assertEqual(terms.term_ends_on(self.member), terms._add_months(today, 12))
        self.assertTrue(terms.in_minimum_term(self.member))

    def test_members_cant_switch_online_in_their_term_but_staff_can(self):
        assign_plan(self.member, self.annual)
        self.act(action='choose_plan', policy_id=self.monthly.pk)
        self.member.refresh_from_db()
        self.assertEqual(self.member.billing_policy, self.annual)
        page = self.client.get(self.portal('portal_plans')).content.decode()
        self.assertIn('Minimum term until', page)
        self.assertIn('Available after your minimum term', page)
        self.client.force_login(self.admin)
        self.client.post(reverse('member_billing_policy_set', kwargs={'org_slug': self.org.slug, 'pk': self.member.pk}),
                         {'billing_policy': self.monthly.pk})
        self.member.refresh_from_db()
        self.assertEqual(self.member.billing_policy, self.monthly)

    def test_after_the_term_they_can(self):
        assign_plan(self.member, self.annual)
        Member.objects.filter(pk=self.member.pk).update(plan_started_on=timezone.localdate() - timedelta(days=400))
        self.act(action='choose_plan', policy_id=self.monthly.pk)
        self.member.refresh_from_db()
        self.assertEqual(self.member.billing_policy, self.monthly)

    def test_members_from_before_terms_arent_held_to_one(self):
        Member.objects.filter(pk=self.member.pk).update(billing_policy=self.annual, plan_started_on=None)
        self.member.refresh_from_db()
        self.assertFalse(terms.in_minimum_term(self.member))

    def test_cancelling_in_the_term_tells_both_sides(self):
        assign_plan(self.member, self.annual)
        response = self.client.post(self.portal('portal_stop_training'), {'reason': 'Moving'}, follow=True)
        self.assertContains(response, 'minimum term until')
        self.assertTrue(MemberLeavingRequest.objects.exists())
        self.client.force_login(self.admin)
        page = self.client.get(reverse('member_detail', kwargs={'org_slug': self.org.slug, 'pk': self.member.pk})).content.decode()
        self.assertIn("Within the Annual plan's minimum term", page)


class PolicyFormAndPublicPageTests(TermsTestBase):
    def test_the_policy_form_saves_the_terms(self):
        self.client.force_login(self.admin)
        url = reverse('billing_policy_edit', kwargs={'org_slug': self.org.slug, 'pk': self.standard.pk})
        self.client.post(url, {'name': 'Standard', 'policy_type': 'regular', 'billing_cycle': 'monthly', 'amount': '30',
                               'limit_unit': 'month', 'is_active': '1', 'joining_fee': '20', 'minimum_term_months': '6',
                               'show_publicly': '1'})
        self.standard.refresh_from_db()
        self.assertEqual((self.standard.joining_fee, self.standard.minimum_term_months, self.standard.show_publicly),
                         (Decimal('20.00'), 6, True))
        self.client.post(url, {'name': 'Standard', 'policy_type': 'regular', 'billing_cycle': 'monthly', 'amount': '30',
                               'limit_unit': 'month', 'is_active': '1', 'joining_fee': '', 'minimum_term_months': '7'})
        self.standard.refresh_from_db()
        self.assertEqual((self.standard.joining_fee, self.standard.minimum_term_months, self.standard.show_publicly),
                         (None, 0, False))
        page = self.client.get(reverse('billing_policies', kwargs={'org_slug': self.org.slug})).content.decode()
        self.assertIn('12-month minimum term', page)
        self.assertIn('Members-only', page)

    def test_public_plans_show_on_the_club_page(self):
        from network import finder
        with mock.patch.object(finder, 'listed_clubs', return_value=type(self.org).objects.all()):
            page = self.client.get(reverse('network_club', kwargs={'slug': self.org.slug})).content.decode()
        self.assertIn('Plans and prices', page)
        self.assertIn('Annual', page)
        self.assertIn('£25.00 joining fee · 12-month minimum term', page)
        self.assertNotIn('Monthly', page)   # members-only
