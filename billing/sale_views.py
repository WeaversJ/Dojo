"""Quick sale screens (billing/sales.py): the till, a sale and how it's being paid, and its status for the QR wait."""
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from dojo.mixins import CapabilityMixin
from inventory.models import Product, ProductVariant
from members.models import Member

from . import payments, sales
from .models import Invoice

ACTIONS = {
    'cash': lambda invoice, user: sales.record_paid(invoice, Invoice.SalePayment.CASH),
    'bank': lambda invoice, user: sales.record_paid(invoice, Invoice.SalePayment.BANK),
    'card': lambda invoice, user: sales.charge_card(invoice),
    'qr': lambda invoice, user: sales.show_qr(invoice),
    'later': lambda invoice, user: sales.pay_later(invoice),
    'cancel': lambda invoice, user: sales.cancel(invoice, user, 'Quick sale cancelled at the till'),
}


class QuickSaleMixin(CapabilityMixin):
    """Admins, staff who manage billing, and staff allowed to sell kit; needs Billing and Stock switched on."""
    required_feature = 'billing'
    required_capabilities = ('manage_billing', 'make_sales')

    def check_stock_feature(self):
        if not self.org.has_feature('inventory'):
            raise Http404('Quick sale needs Stock switched on.')

    def sale(self, pk):
        return get_object_or_404(
            Invoice.objects.select_related('member', 'sold_by').exclude(sale_payment=''),
            pk=pk, organisation=self.org)


class TillView(QuickSaleMixin, View):
    def get(self, request, org_slug):
        self.check_stock_feature()
        return self.render(request)

    def render(self, request, status=200):
        products = (Product.objects.filter(organisation=self.org, is_active=True)
                    .prefetch_related('variants').order_by('category', 'name'))
        catalogue = []
        for product in products:
            variants = [v for v in product.variants.all() if v.is_active]
            if variants:
                catalogue.append({'product': product, 'variants': variants})
        members = list(Member.objects.filter(organisation=self.org, is_active=True).order_by('name'))
        cards = {}
        if payments.stripe_keys(self.org) is not None:
            for member in members:
                card = sales.saved_card(member)
                if card is not None:
                    cards[str(member.pk)] = card.label
        today = (Invoice.objects.filter(organisation=self.org, created_at__date=timezone.localdate())
                 .exclude(sale_payment='').select_related('member').order_by('-created_at')[:8])
        return render(request, 'billing/quick_sale.html', {
            'org': self.org, 'org_membership': self.org_membership,
            'catalogue': catalogue, 'members': members, 'cards': cards,
            'card_payments': payments.stripe_keys(self.org) is not None,
            'todays_sales': today,
        }, status=status)

    def post(self, request, org_slug):
        self.check_stock_feature()
        member = Member.objects.filter(organisation=self.org, is_active=True,
                                       pk=request.POST.get('member_id') or 0).first()
        lines = self.lines(request)
        how = request.POST.get('payment', '')
        if member is None:
            messages.error(request, 'Choose who the sale is for.')
            return self.render(request, status=400)
        if how not in ACTIONS or how == 'cancel':
            messages.error(request, 'Choose how they\'re paying.')
            return self.render(request, status=400)
        try:
            invoice = sales.create(self.org, member, lines, request.user)
        except sales.SaleError as error:
            messages.error(request, str(error))
            return self.render(request, status=400)
        if invoice.status == Invoice.Status.PAID:   # their account credit covered it
            sales.send_receipt(invoice)
            messages.success(request, f'Paid from {member.name}\'s account credit.')
        else:
            take_payment(request, invoice, how)
        return redirect('quick_sale_detail', org_slug=self.org.slug, pk=invoice.pk)

    def lines(self, request):
        """[(ProductVariant, quantity)] from the basket, merging repeats; unknown or zero lines ignored."""
        wanted = {}
        for variant_id, quantity in zip(request.POST.getlist('variant'), request.POST.getlist('quantity')):
            if variant_id.isdigit() and quantity.isdigit() and int(quantity) > 0:
                wanted[int(variant_id)] = wanted.get(int(variant_id), 0) + int(quantity)
        variants = ProductVariant.objects.select_related('product').in_bulk(
            [pk for pk in wanted], field_name='pk')
        return [(variants[pk], quantity) for pk, quantity in wanted.items()
                if pk in variants and variants[pk].product.organisation_id == self.org.pk]


def take_payment(request, invoice, how):
    """Do `how` (a key of ACTIONS) for the sale, with a message saying what happened."""
    try:
        invoice = ACTIONS[how](invoice, request.user)
    except sales.SaleError as error:
        messages.error(request, str(error))
        return
    name = invoice.member.name
    done = {
        'cash': f'£{invoice.amount:.2f} paid in cash by {name}.',
        'bank': f'£{invoice.amount:.2f} paid by bank transfer by {name}.',
        'card': f'£{invoice.amount:.2f} taken from {name}\'s saved card.',
        'qr': f'Ask {name} to scan the code to pay £{invoice.balance_due:.2f} on their phone.',
        'later': f'Left on {name}\'s account and emailed to them.',
        'cancel': 'Sale cancelled. The stock has been put back.',
    }[how]
    (messages.info if how == 'qr' else messages.success)(request, done)


class SaleView(QuickSaleMixin, View):
    def get(self, request, org_slug, pk):
        invoice = self.sale(pk)
        context = {
            'org': self.org, 'org_membership': self.org_membership,
            'sale': invoice, 'items': invoice.items.select_related('variant__product'),
            'open': invoice.status not in (Invoice.Status.PAID, Invoice.Status.CANCELLED),
            'card_payments': payments.stripe_keys(self.org) is not None,
            'card': sales.saved_card(invoice.member),
            'payments': invoice.payments.order_by('paid_at'),
        }
        if context['open'] and context['card_payments']:
            import segno
            context['pay_url'] = payments.pay_url(invoice)
            context['qr_svg'] = segno.make(context['pay_url'], error='m').svg_inline(
                scale=7, border=2, dark='#0f172a', light='#ffffff')
        return render(request, 'billing/quick_sale_detail.html', context)

    def post(self, request, org_slug, pk):
        invoice = self.sale(pk)
        how = request.POST.get('action', '')
        if how in ACTIONS:
            take_payment(request, invoice, how)
        return redirect('quick_sale_detail', org_slug=self.org.slug, pk=invoice.pk)


class SaleStatusView(QuickSaleMixin, View):
    """Polled by the sale page while the buyer pays from the QR code."""
    def get(self, request, org_slug, pk):
        invoice = self.sale(pk)
        return JsonResponse({'status': invoice.status, 'paid': invoice.status == Invoice.Status.PAID})
