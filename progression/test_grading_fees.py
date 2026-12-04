"""Grading fees (progression/fees.py): an invoice for each person entered in a grading with a fee."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase

from billing.models import Invoice, Payment
from members.models import Member
from organisations.models import OrganisationMember
from progression import fees
from progression.models import Grading, GradingCandidate, GradingSession

from .test_gradings import GradingTestBase

FEE = Decimal('15.00')


class FeeTestBase(GradingTestBase):
    def setUp(self):
        super().setUp()
        self.alice.email = 'alice@example.com'
        self.alice.save()
        self.grading.fee = FEE
        self.grading.save()

    def enter(self, *members, session=None):
        return self.client.post(self.session_url('grading_candidates_add', session=session),
                                {'member_ids': [m.pk for m in members]}, follow=True)

    def fee_invoice(self, member):
        return GradingCandidate.objects.get(session__grading=self.grading, member=member).fee_invoice


class EnteringTests(FeeTestBase):
    def test_entering_someone_invoices_the_fee_and_emails_it(self):
        response = self.enter(self.alice, self.bob)
        self.assertContains(response, '2 people added. Each has a £15.00 grading fee invoice, emailed to them.')
        invoice = self.fee_invoice(self.alice)
        self.assertEqual((invoice.amount, invoice.member, invoice.status, invoice.due_date, invoice.period),
                         (FEE, self.alice, 'unpaid', date(2026, 12, 12), 'Grading: Winter grading'))
        self.assertIn('Winter grading', invoice.notes)
        self.assertEqual(self.fee_invoice(self.bob).amount, FEE)
        self.assertEqual([m.to for m in mail.outbox], [['alice@example.com']])   # Bob has no email address
        self.assertContains(response, '£15.00 due')

    def test_no_email_when_switched_off(self):
        self.grading.email_fee_invoices = False
        self.grading.save()
        self.enter(self.alice)
        self.assertIsNotNone(self.fee_invoice(self.alice))
        self.assertEqual(mail.outbox, [])

    def test_free_gradings_and_billing_off_raise_nothing(self):
        self.grading.fee = None
        self.grading.save()
        self.enter(self.alice)
        self.assertIsNone(self.fee_invoice(self.alice))
        self.grading.fee = FEE
        self.grading.save()
        self.org.features = {**self.org.features, 'billing': False}
        self.org.save()
        self.enter(self.bob)
        self.assertIsNone(self.fee_invoice(self.bob))
        self.assertFalse(Invoice.objects.exists())

    def test_entering_again_doesnt_invoice_twice(self):
        self.enter(self.alice)
        self.enter(self.alice)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_account_credit_pays_it(self):
        old = Invoice.objects.create(organisation=self.org, member=self.alice, amount=10, period='Old',
                                     due_date=date(2026, 11, 1), status='paid')
        Payment.objects.create(invoice=old, amount=Decimal('40'), method='cash', paid_at='2026-11-01T10:00Z')
        self.enter(self.alice)
        invoice = self.fee_invoice(self.alice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'paid')
        self.assertEqual(mail.outbox, [])   # nothing to pay: no invoice email


class TakingOffTests(FeeTestBase):
    def remove(self, member):
        candidate = GradingCandidate.objects.get(session__grading=self.grading, member=member)
        return self.client.post(self.session_url('grading_candidate_remove', candidate_pk=candidate.pk), follow=True)

    def test_taking_someone_off_cancels_their_unpaid_fee(self):
        self.enter(self.alice)
        invoice = self.fee_invoice(self.alice)
        response = self.remove(self.alice)
        self.assertContains(response, 'Alice A removed. 1 unpaid grading fee invoice cancelled.')
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.cancelled_by), ('cancelled', self.admin))
        self.assertIn('Taken off Winter grading', invoice.cancel_reason)

    def test_a_paid_fee_is_kept(self):
        self.enter(self.alice)
        invoice = self.fee_invoice(self.alice)
        Payment.objects.create(invoice=invoice, amount=FEE, method='cash', paid_at='2026-12-01T10:00Z')
        invoice.status = 'paid'
        invoice.save()
        response = self.remove(self.alice)
        self.assertContains(response, 'already paid (or being collected) was kept')
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'paid')

    def test_deleting_a_session_or_grading_cancels_unpaid_fees(self):
        second = GradingSession.objects.create(grading=self.grading, date=date(2026, 12, 13), name='Juniors')
        self.enter(self.alice, session=second)
        self.enter(self.bob)
        response = self.client.post(self.session_url('grading_session_delete', session=second), follow=True)
        self.assertContains(response, '1 unpaid grading fee invoice cancelled.')
        self.assertEqual(Invoice.objects.get(member=self.alice).status, 'cancelled')
        response = self.client.post(self.url('grading_delete', pk=self.grading.pk), follow=True)
        self.assertContains(response, 'Winter grading deleted. 1 unpaid grading fee invoice cancelled.')
        self.assertEqual(Invoice.objects.get(member=self.bob).status, 'cancelled')


class SettingTheFeeTests(FeeTestBase):
    def edit(self, **data):
        return self.client.post(self.url('grading_edit', pk=self.grading.pk),
                                {'name': 'Winter grading', 'notes': '', **data}, follow=True)

    def test_set_change_and_clear_the_fee(self):
        self.edit(fee='20.5', email_fee_invoices='1')
        self.grading.refresh_from_db()
        self.assertEqual((self.grading.fee, self.grading.email_fee_invoices), (Decimal('20.50'), True))
        self.edit(fee='')
        self.grading.refresh_from_db()
        self.assertEqual((self.grading.fee, self.grading.email_fee_invoices), (None, False))
        response = self.edit(fee='lots')
        self.assertContains(response, 'needs to be an amount')

    def test_changing_the_fee_leaves_raised_invoices_alone(self):
        self.enter(self.alice)
        response = self.edit(fee='25', email_fee_invoices='1')
        self.assertContains(response, 'Fee invoices already raised keep their amount.')
        self.assertEqual(self.fee_invoice(self.alice).amount, FEE)
        self.enter(self.bob)
        self.assertEqual(self.fee_invoice(self.bob).amount, Decimal('25.00'))

    def test_invoice_people_entered_before_the_fee(self):
        self.grading.fee = None
        self.grading.save()
        self.enter(self.alice, self.bob)
        self.edit(fee='15', email_fee_invoices='1')
        page = self.client.get(self.url('grading_event_detail', pk=self.grading.pk))
        self.assertContains(page, 'Invoice 2 people entered without a fee')
        response = self.client.post(self.url('grading_fees_invoice', pk=self.grading.pk), follow=True)
        self.assertContains(response, '2 grading fee invoices raised.')
        self.assertEqual(Invoice.objects.filter(amount=FEE).count(), 2)
        self.assertNotContains(response, 'entered without a fee')
        self.assertContains(response, '0 paid')
        self.assertContains(response, '2 to pay')

    def test_create_a_grading_with_a_fee(self):
        self.client.post(self.url('grading_event_list'), {'name': 'Summer grading', 'date': '2027-06-05',
                                                          'system_id': self.kyu.pk, 'fee': '12'})
        self.assertEqual(Grading.objects.get(name='Summer grading').fee, Decimal('12.00'))

    def test_no_fee_box_when_billing_is_off(self):
        self.org.features = {**self.org.features, 'billing': False}
        self.org.save()
        page = self.client.get(self.url('grading_event_detail', pk=self.grading.pk))
        self.assertNotContains(page, 'Grading fee per person')


class SummaryTests(FeeTestBase):
    def test_counts(self):
        self.enter(self.alice, self.bob)
        invoice = self.fee_invoice(self.alice)
        invoice.status = 'paid'
        invoice.save()
        self.assertEqual(fees.summary(self.grading),
                         {'raised': 2, 'paid': 1, 'unpaid': 1, 'missing': 0, 'total_paid': FEE})
