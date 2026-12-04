"""
Quick sale: selling kit to a member at the club and taking payment there and then.

A sale is an ordinary invoice with product lines (so stock, finance, reminders and the member's
portal all treat it like any other) marked with how it's being paid (Invoice.sale_payment):

- cash or bank transfer: recorded as paid straight away;
- card on file: the member's saved card is charged now;
- QR code: the till shows the invoice's pay link as a QR code for the buyer to pay on their phone,
  and Stripe's webhook marks it paid (billing.stripe_views);
- pay later: left on the member's account like any other invoice, emailed, and collected
  automatically if they pay that way.

Cancelling an unpaid sale cancels the invoice and puts the stock back. Paid sales email a receipt.
"""
import logging
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from inventory.models import ProductVariant, StockMovement

from .models import Invoice, InvoiceItem, Payment

log = logging.getLogger(__name__)

PERIOD_LENGTH = Invoice._meta.get_field('period').max_length


class SaleError(ValueError):
    """Why a sale or its payment couldn't go through, in words to show the person at the till."""


def summary(lines):
    """What was sold, short enough for the invoice's "period": "Gi (A2), White belt ×2"."""
    parts = [f"{variant.product.name}{f' ({variant.size})' if variant.size else ''}{f' ×{quantity}' if quantity > 1 else ''}"
             for variant, quantity in lines]
    text = 'Kit: ' + ', '.join(parts)
    if len(text) <= PERIOD_LENGTH:
        return text
    first = 'Kit: ' + parts[0]
    more = f' + {len(parts) - 1} more' if len(parts) > 1 else ''
    return (first[:PERIOD_LENGTH - len(more) - 1] + '…' + more) if len(first) + len(more) > PERIOD_LENGTH else first + more


def create(org, member, lines, user):
    """
    Record a sale of `lines` [(ProductVariant, quantity)] to `member` as an unpaid invoice, taking
    the stock off. Raises SaleError (selling nothing) if anything isn't in stock.
    """
    from .credit import apply_member_credit
    if not lines:
        raise SaleError('Add something to the sale first.')
    with transaction.atomic():
        locked = {v.pk: v for v in ProductVariant.objects.select_for_update().select_related('product')
                  .filter(pk__in=sorted({variant.pk for variant, _ in lines}), product__organisation=org)}
        problems = []
        for variant, quantity in lines:
            have = locked.get(variant.pk)
            if have is None or not have.is_active or not have.product.is_active:
                problems.append(f'{variant.product.name} ({variant.size}) isn\'t for sale any more.')
            elif quantity > have.quantity_in_stock:
                problems.append(f'Only {have.quantity_in_stock} {have.product.name} ({have.size}) left in stock.')
        if problems:
            raise SaleError(' '.join(problems))
        lines = [(locked[variant.pk], quantity) for variant, quantity in lines]
        invoice = Invoice(
            organisation=org, member=member,
            amount=sum((variant.price * quantity for variant, quantity in lines), Decimal('0')),
            period=summary(lines), due_date=timezone.localdate(), notes='Quick sale at the club.',
            sale_payment=Invoice.SalePayment.TILL, sold_by=user,
        )
        invoice.skip_autopay = True  # not collected unless it's left on their account (pay_later)
        invoice.save()
        for variant, quantity in lines:
            InvoiceItem.objects.create(invoice=invoice, variant=variant, quantity=quantity, unit_price=variant.price)
            variant.adjust_stock(-quantity, reason=StockMovement.Reason.SALE, invoice=invoice,
                                 notes=f'Quick sale, invoice #{invoice.pk}', user=user)
        apply_member_credit(invoice)
        invoice.refresh_from_db()
    return invoice


def _check_payable(invoice):
    if invoice.status == Invoice.Status.CANCELLED:
        raise SaleError('This sale was cancelled.')
    if invoice.status == Invoice.Status.PAID:
        raise SaleError('This sale is already paid.')


def record_paid(invoice, how):
    """Paid at the desk in cash or by bank transfer: record it and send a receipt."""
    method = {Invoice.SalePayment.CASH: Payment.Method.CASH, Invoice.SalePayment.BANK: Payment.Method.BACS}[how]
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        _check_payable(invoice)
        Payment.objects.create(invoice=invoice, amount=invoice.balance_due, method=method,
                               notes='Quick sale at the club', paid_at=datetime.now(tz=dt_timezone.utc))
        invoice.status = Invoice.Status.PAID
        invoice.sale_payment = how
        invoice.save(update_fields=['status', 'sale_payment'])
    send_receipt(invoice)
    return invoice


def saved_card(member):
    """The member's saved card that Quick sale can charge ("Visa ending 4242"), or None."""
    from . import autopay
    if not autopay.enabled(member.organisation):
        return None
    saved = autopay.active_autopay(member)
    return saved if saved is not None and saved.method_type == 'card' else None


def charge_card(invoice):
    """
    Charge the member's saved card now, with them there. Raises SaleError if they have no saved card
    or it's declined; the sale stays unpaid, so another way to pay can be chosen.
    """
    import stripe

    from . import payments
    from .payments import field
    _check_payable(invoice)
    card = saved_card(invoice.member)
    keys = payments.stripe_keys(invoice.organisation)
    if card is None or keys is None:
        raise SaleError(f'{invoice.member.name} has no saved card to charge.')
    org = invoice.organisation
    try:
        intent = stripe.PaymentIntent.create(
            api_key=keys.secret,
            amount=int((invoice.balance_due * 100).quantize(Decimal(1))),
            currency='gbp',
            customer=invoice.member.stripe_customer_id,
            payment_method=card.payment_method_id,
            automatic_payment_methods={'enabled': True, 'allow_redirects': 'never'},
            off_session=True, confirm=True,
            description=f'{org.name}: {invoice.period} ({invoice.payment_reference})',
            metadata={'invoice_pk': str(invoice.pk), 'organisation': org.slug, 'purpose': 'quick_sale'},
            idempotency_key=f'dojo-{org.slug}-sale-{invoice.pk}-{invoice.amount_paid}',
        )
    except stripe.error.CardError as error:
        raise SaleError(f'{card.label} was declined: {error.user_message or "the bank said no"}. '
                        f'Choose another way to pay.')
    except stripe.error.StripeError as error:
        raise SaleError(f'Stripe couldn\'t take the payment ({error.user_message or error}). Choose another way to pay.')
    if field(intent, 'status') != 'succeeded':
        raise SaleError(f'{card.label} needs the bank to confirm the payment, so it can\'t be charged here. '
                        f'Use the QR code instead.')
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if not invoice.payments.filter(stripe_payment_id=field(intent, 'id')).exists():
            Payment.objects.create(invoice=invoice, amount=Decimal(field(intent, 'amount_received', 0)) / 100,
                                   method=Payment.Method.STRIPE, stripe_payment_id=field(intent, 'id'),
                                   notes=f'Quick sale: {card.label}', paid_at=timezone.now())
        invoice.status = Invoice.Status.PAID
        invoice.sale_payment = Invoice.SalePayment.CARD
        invoice.save(update_fields=['status', 'sale_payment'])
    send_receipt(invoice)
    return invoice


def show_qr(invoice):
    """The buyer will pay on their phone from the QR code: hold off collecting it any other way."""
    _check_payable(invoice)
    Invoice.objects.filter(pk=invoice.pk).update(sale_payment=Invoice.SalePayment.QR, autopay_status='')
    invoice.refresh_from_db()
    return invoice


def pay_later(invoice):
    """Leave it on the member's account like any other invoice: email it, and collect it if they pay automatically."""
    from . import autopay
    from .emails import send_invoice_email
    _check_payable(invoice)
    Invoice.objects.filter(pk=invoice.pk).update(sale_payment=Invoice.SalePayment.LATER)
    invoice.refresh_from_db()
    autopay.mark_due(invoice)
    try:
        send_invoice_email(invoice)
    except Exception:  # the sale is on their account either way; a mail problem mustn't lose it
        log.exception('Could not email quick sale invoice %s', invoice.pk)
    invoice.refresh_from_db()
    return invoice


def cancel(invoice, user, reason=''):
    """
    Cancel an unpaid invoice: kept on record as cancelled (who, when, why), its stock put back and
    any credit it used given back. Raises SaleError if it has payments or one is being collected.
    """
    from .credit import give_back_credit
    if invoice.is_cancelled:
        raise SaleError('This is already cancelled.')
    if invoice.payments.exists():
        raise SaleError('This has payments recorded against it, so it can\'t be cancelled.')
    if invoice.autopay_status in ('collecting', 'processing'):
        raise SaleError('A payment for this is being collected, so it can\'t be cancelled yet.')
    with transaction.atomic():
        invoice.status = Invoice.Status.CANCELLED
        invoice.cancelled_at = datetime.now(tz=dt_timezone.utc)
        invoice.cancelled_by = user
        invoice.cancel_reason = reason
        invoice.autopay_status = ''  # nothing is to be collected for it any more
        invoice.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancel_reason', 'autopay_status'])
        give_back_credit(invoice)
        for item in invoice.items.select_related('variant'):
            item.variant.adjust_stock(item.quantity, reason=StockMovement.Reason.RETURN, invoice=invoice,
                                      notes=f'Invoice #{invoice.pk} cancelled', user=user)
    return invoice


def send_receipt(invoice):
    """Email a paid sale's receipt to the member (or their guardian). Returns (sent, recipient_or_error)."""
    if not invoice.sale_payment:
        return False, 'Not a quick sale.'
    from .emails import send_sale_receipt
    try:
        return send_sale_receipt(invoice)
    except Exception:  # the payment is recorded either way
        log.exception('Could not email the receipt for quick sale %s', invoice.pk)
        return False, 'The receipt couldn\'t be sent.'
