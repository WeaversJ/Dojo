"""Quick sale (billing/sales.py, billing/sale_views.py): selling kit at the club and taking payment."""
import json
from decimal import Decimal
from unittest import mock

import stripe
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from billing import sales
from billing.models import AutoPay, Invoice, Payment, PaymentSettings
from billing.payment_forms import apply_post
from billing.test_payments import CARD, WEBHOOK_SECRET, form, signed
from inventory.models import Product, ProductVariant, StockMovement
from members.models import Member
from organisations.features import FEATURES_BY_KEY
from organisations.models import Organisation, OrganisationMember

ALL_ON = {key: True for key in FEATURES_BY_KEY}


def stripe_object(values):
    return stripe.StripeObject.construct_from(values, 'sk_test_abc')


@override_settings(STRIPE_PUBLIC_KEY='', STRIPE_SECRET_KEY='', STRIPE_WEBHOOK_SECRET='')
class QuickSaleTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organisation.objects.create(name='Test Club', slug='test-club', email='hello@club.example',
                                              features=dict(ALL_ON))
        cls.admin = User.objects.create_user('admin', password='pw')
        OrganisationMember.objects.create(user=cls.admin, organisation=cls.org, role='org_admin')
        cls.ann = Member.objects.create(organisation=cls.org, name='Ann Lee', email='ann@example.com',
                                        stripe_customer_id='cus_1')
        cls.gi = Product.objects.create(organisation=cls.org, name='Gi', category='gi')
        cls.gi_a2 = ProductVariant.objects.create(product=cls.gi, size='A2', price=Decimal('45.00'), quantity_in_stock=3)
        cls.belt = Product.objects.create(organisation=cls.org, name='Belt', category='belt')
        cls.belt_white = ProductVariant.objects.create(product=cls.belt, size='White', price=Decimal('8.00'),
                                                       quantity_in_stock=10)

    def setUp(self):
        self.client.force_login(self.admin)

    def url(self, name, **kwargs):
        return reverse(name, kwargs={'org_slug': self.org.slug, **kwargs})

    def stock(self, variant):
        variant.refresh_from_db()
        return variant.quantity_in_stock

    def ring_up(self, payment, lines=None, member=None, follow=True):
        lines = lines if lines is not None else [(self.gi_a2, 1), (self.belt_white, 2)]
        return self.client.post(self.url('quick_sale'), {
            'member_id': (member or self.ann).pk, 'payment': payment,
            'variant': [v.pk for v, _ in lines], 'quantity': [q for _, q in lines],
        }, follow=follow)

    def sale(self):
        return Invoice.objects.exclude(sale_payment='').get()

    def card_payments_on(self, **values):
        settings = PaymentSettings.objects.filter(organisation=self.org).first() or PaymentSettings(organisation=self.org)
        self.assertEqual(apply_post(settings, {**CARD, **form(**values)}), [])
        settings.save()


class TillTests(QuickSaleTestCase):
    def test_the_till_lists_what_can_be_sold(self):
        ProductVariant.objects.create(product=self.gi, size='A3', price=Decimal('48.00'), quantity_in_stock=0)
        page = self.client.get(self.url('quick_sale'))
        self.assertContains(page, 'data-name="Gi (A2)"')
        self.assertContains(page, '3 left')
        self.assertContains(page, 'out of stock')
        self.assertContains(page, 'Ann Lee')
        self.assertNotContains(page, 'QR code: they pay on their phone')   # no Stripe set up

    def test_cash_sale_is_paid_takes_the_stock_and_emails_a_receipt(self):
        response = self.ring_up('cash')
        self.assertContains(response, '£61.00 paid in cash by Ann Lee.')
        self.assertContains(response, 'You can hand over the kit.')
        sale = self.sale()
        self.assertEqual((sale.status, sale.sale_payment, sale.amount, sale.sold_by), ('paid', 'cash', Decimal('61.00'), self.admin))
        self.assertEqual(sale.period, 'Kit: Gi (A2), Belt (White) ×2')
        self.assertEqual(sale.payments.get().method, Payment.Method.CASH)
        self.assertEqual((self.stock(self.gi_a2), self.stock(self.belt_white)), (2, 8))
        self.assertEqual(StockMovement.objects.filter(invoice=sale, reason='sale').count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['ann@example.com'])
        self.assertIn('Your receipt from Test Club', mail.outbox[0].subject)

    def test_bank_transfer(self):
        self.ring_up('bank')
        self.assertEqual(self.sale().payments.get().method, Payment.Method.BACS)

    def test_not_enough_stock_sells_nothing(self):
        response = self.ring_up('cash', lines=[(self.gi_a2, 4)])
        self.assertContains(response, 'Only 3 Gi (A2) left in stock.', status_code=400)
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.stock(self.gi_a2), 3)

    def test_needs_a_member_a_payment_and_something_to_sell(self):
        self.assertContains(self.ring_up('cash', lines=[]), 'Add something to the sale first.', status_code=400)
        self.assertContains(self.client.post(self.url('quick_sale'), {'payment': 'cash', 'variant': [self.gi_a2.pk],
                                                                       'quantity': [1]}),
                            'Choose who the sale is for.', status_code=400)
        self.assertContains(self.ring_up('cancel'), 'Choose how they&#x27;re paying.', status_code=400)
        self.assertFalse(Invoice.objects.exists())

    def test_pay_later_leaves_it_on_their_account_and_emails_the_invoice(self):
        response = self.ring_up('later')
        self.assertContains(response, 'Left on Ann Lee&#x27;s account and emailed to them.')
        sale = self.sale()
        self.assertEqual((sale.status, sale.sale_payment), ('unpaid', 'later'))
        self.assertIn('Invoice from Test Club', mail.outbox[0].subject)
        self.assertEqual(self.stock(self.gi_a2), 2)

    def test_account_credit_pays_for_it(self):
        old = Invoice.objects.create(organisation=self.org, member=self.ann, amount=Decimal('10'), period='Old',
                                     due_date='2026-11-01', status='paid')
        Payment.objects.create(invoice=old, amount=Decimal('110'), method='cash', paid_at='2026-11-01T10:00Z')
        response = self.ring_up('later')
        self.assertContains(response, 'Paid from Ann Lee&#x27;s account credit.')
        self.assertEqual(self.sale().status, 'paid')


class SalePageTests(QuickSaleTestCase):
    def test_cancel_puts_the_stock_back(self):
        self.ring_up('later')
        sale = self.sale()
        response = self.client.post(self.url('quick_sale_detail', pk=sale.pk), {'action': 'cancel'}, follow=True)
        self.assertContains(response, 'Sale cancelled. The stock has been put back.')
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.cancelled_by), ('cancelled', self.admin))
        self.assertEqual((self.stock(self.gi_a2), self.stock(self.belt_white)), (3, 10))

    def test_paid_sales_cant_be_cancelled_or_paid_twice(self):
        self.ring_up('cash')
        sale = self.sale()
        response = self.client.post(self.url('quick_sale_detail', pk=sale.pk), {'action': 'cancel'}, follow=True)
        self.assertContains(response, 'has payments recorded against it')
        response = self.client.post(self.url('quick_sale_detail', pk=sale.pk), {'action': 'cash'}, follow=True)
        self.assertContains(response, 'This sale is already paid.')
        self.assertEqual(sale.payments.count(), 1)

    def test_pay_later_then_cash_at_the_desk(self):
        self.ring_up('later')
        sale = self.sale()
        self.client.post(self.url('quick_sale_detail', pk=sale.pk), {'action': 'cash'})
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.sale_payment), ('paid', 'cash'))

    def test_only_quick_sales_have_a_sale_page(self):
        invoice = Invoice.objects.create(organisation=self.org, member=self.ann, amount=10, period='Oct', due_date='2026-10-31')
        self.assertEqual(self.client.get(self.url('quick_sale_detail', pk=invoice.pk)).status_code, 404)


@override_settings(STRIPE_PUBLIC_KEY='', STRIPE_SECRET_KEY='', STRIPE_WEBHOOK_SECRET='')
class QrAndCardTests(QuickSaleTestCase):
    def setUp(self):
        super().setUp()
        self.card_payments_on()

    def test_qr_code_shows_the_pay_link_and_the_webhook_marks_it_paid(self):
        from billing import payments
        response = self.ring_up('qr')
        sale = self.sale()
        self.assertEqual((sale.status, sale.sale_payment), ('unpaid', 'qr'))
        self.assertContains(response, 'Scan to pay £61.00')
        self.assertContains(response, '<svg')
        self.assertContains(response, payments.pay_url(sale))
        status = self.client.get(self.url('quick_sale_status', pk=sale.pk)).json()
        self.assertEqual(status, {'status': 'unpaid', 'paid': False})

        payload = json.dumps({
            'id': 'evt_1', 'object': 'event', 'type': 'checkout.session.completed',
            'data': {'object': {'id': 'cs_1', 'object': 'checkout.session', 'mode': 'payment', 'amount_total': 6100,
                                'payment_intent': 'pi_9', 'metadata': {'invoice_pk': str(sale.pk)}}},
        })
        self.client.post(reverse('stripe_webhook_org', kwargs={'org_slug': self.org.slug}), payload,
                         content_type='application/json', HTTP_STRIPE_SIGNATURE=signed(payload, WEBHOOK_SECRET))
        self.assertEqual(self.client.get(self.url('quick_sale_status', pk=sale.pk)).json()['paid'], True)
        self.assertIn('Your receipt from Test Club', mail.outbox[-1].subject)
        self.assertContains(self.client.get(self.url('quick_sale_detail', pk=sale.pk)), 'You can hand over the kit.')

    def test_qr_sales_arent_collected_automatically_meanwhile(self):
        self.card_payments_on(auto_pay='optional')
        AutoPay.objects.create(member=self.ann, payment_method_id='pm_1', method_type='card', label='Visa ending 4242')
        self.ring_up('qr')
        self.sale().refresh_from_db()
        self.assertEqual(self.sale().autopay_status, '')

    def test_charge_the_saved_card(self):
        self.card_payments_on(auto_pay='optional')
        AutoPay.objects.create(member=self.ann, payment_method_id='pm_1', method_type='card', label='Visa ending 4242')
        self.assertContains(self.client.get(self.url('quick_sale')), 'Visa ending 4242')
        succeeded = stripe_object({'id': 'pi_5', 'object': 'payment_intent', 'status': 'succeeded', 'amount_received': 6100})
        with mock.patch('stripe.PaymentIntent.create', return_value=succeeded) as create:
            response = self.ring_up('card')
        self.assertContains(response, '£61.00 taken from Ann Lee&#x27;s saved card.')
        kwargs = create.call_args.kwargs
        self.assertEqual((kwargs['amount'], kwargs['payment_method'], kwargs['customer']), (6100, 'pm_1', 'cus_1'))
        sale = self.sale()
        self.assertEqual((sale.status, sale.sale_payment), ('paid', 'card'))
        self.assertEqual(sale.payments.get().stripe_payment_id, 'pi_5')

    def test_a_declined_card_leaves_the_sale_open(self):
        self.card_payments_on(auto_pay='optional')
        AutoPay.objects.create(member=self.ann, payment_method_id='pm_1', method_type='card', label='Visa ending 4242')
        declined = stripe.error.CardError('Your card was declined.', None, 'card_declined')
        with mock.patch('stripe.PaymentIntent.create', side_effect=declined):
            response = self.ring_up('card')
        self.assertContains(response, 'Visa ending 4242 was declined')
        self.assertContains(response, 'Show QR code')
        sale = self.sale()
        self.assertEqual((sale.status, sale.sale_payment), ('unpaid', 'till'))
        self.assertEqual(self.stock(self.gi_a2), 2)   # still reserved until it's paid or cancelled

    def test_direct_debit_isnt_offered_as_a_card(self):
        self.card_payments_on(auto_pay='optional')
        AutoPay.objects.create(member=self.ann, payment_method_id='pm_1', method_type='bacs_debit',
                               label='Direct Debit, account ending 6789')
        self.assertNotContains(self.client.get(self.url('quick_sale')), 'Direct Debit, account ending 6789')
        with mock.patch('stripe.PaymentIntent.create') as create:
            response = self.ring_up('card')
        create.assert_not_called()
        self.assertContains(response, 'Ann Lee has no saved card to charge.')


class AccessTests(QuickSaleTestCase):
    def staff(self, **capabilities):
        user = User.objects.create_user(f'coach{User.objects.count()}', password='pw')
        OrganisationMember.objects.create(user=user, organisation=self.org, role='coach', **capabilities)
        self.client.force_login(user)

    def test_coaches_need_sell_kit_or_billing(self):
        self.staff(can_view_stock=True)
        self.assertEqual(self.client.get(self.url('quick_sale')).status_code, 403)
        self.staff(can_make_sales=True)
        self.assertEqual(self.client.get(self.url('quick_sale')).status_code, 200)
        self.ring_up('cash')
        self.assertEqual(self.sale().status, 'paid')
        self.staff(can_manage_billing=True)
        self.assertEqual(self.client.get(self.url('quick_sale')).status_code, 200)

    def test_needs_stock_switched_on(self):
        self.org.features = {**ALL_ON, 'inventory': False}
        self.org.save()
        self.assertEqual(self.client.get(self.url('quick_sale')).status_code, 404)

    def test_other_clubs_cant_see_or_sell(self):
        self.ring_up('later')
        sale = self.sale()
        other = Organisation.objects.create(name='Other', slug='other', features=dict(ALL_ON))
        other_admin = User.objects.create_user('other', password='pw')
        OrganisationMember.objects.create(user=other_admin, organisation=other, role='org_admin')
        self.client.force_login(other_admin)
        self.assertEqual(self.client.get(reverse('quick_sale_detail', kwargs={'org_slug': other.slug, 'pk': sale.pk})).status_code, 404)
        response = self.client.post(reverse('quick_sale', kwargs={'org_slug': other.slug}), {
            'member_id': self.ann.pk, 'payment': 'cash', 'variant': [self.gi_a2.pk], 'quantity': [1]})
        self.assertContains(response, 'Choose who the sale is for.', status_code=400)
        self.assertEqual(self.stock(self.gi_a2), 2)


class SummaryTests(TestCase):
    def test_long_baskets_are_shortened(self):
        product = Product(name='Competition gi with a very long name')
        lines = [(ProductVariant(product=product, size=f'A{n}', price=1), 1) for n in range(5)]
        text = sales.summary(lines)
        self.assertLessEqual(len(text), 50)
        self.assertTrue(text.endswith('+ 4 more'))
