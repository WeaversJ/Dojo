"""
Grading fees: a grading event can charge each person entered (Grading.fee). Entering someone raises
an invoice for it, linked to their candidacy (GradingCandidate.fee_invoice), due on the session's
date; it's an ordinary invoice, so reminders, automatic payment, the portal and finance all treat it
like any other. Taking someone off (or deleting the session or grading) cancels the invoice if it's
still unpaid; a paid one is kept, for the club to refund if it chooses.
"""
import logging
from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

log = logging.getLogger(__name__)


def charging(grading):
    """Whether entering someone in this grading raises a fee invoice."""
    return bool(grading.fee) and grading.fee > 0 and grading.organisation.has_feature('billing')


def _period(grading):
    text = f'Grading: {grading.name}'
    return text if len(text) <= 50 else text[:49] + '…'


def invoice(candidate, email=None):
    """
    Raise the grading fee invoice for a candidate, if the grading charges one and they don't have it
    yet. Returns the invoice, or None.
    """
    from billing.credit import apply_member_credit
    from billing.models import Invoice

    session = candidate.session
    grading = session.grading
    if candidate.fee_invoice_id or not charging(grading):
        return None
    with transaction.atomic():
        fee_invoice = Invoice.objects.create(
            organisation=grading.organisation, member=candidate.member, amount=grading.fee,
            period=_period(grading), due_date=max(session.date, timezone.localdate()),
            notes=f'Grading fee for {grading.name} ({session.display_name}).',
        )
        candidate.fee_invoice = fee_invoice
        candidate.save(update_fields=['fee_invoice'])
        apply_member_credit(fee_invoice)
    if grading.email_fee_invoices if email is None else email:
        fee_invoice.refresh_from_db()
        if fee_invoice.status != Invoice.Status.PAID:
            from billing.emails import send_invoice_email
            try:
                send_invoice_email(fee_invoice)
            except Exception:   # the invoice stands either way; the club can resend it
                log.exception('Could not email grading fee invoice %s', fee_invoice.pk)
    return fee_invoice


def invoice_all(grading):
    """Raise fee invoices for everyone entered who hasn't got one (e.g. entered before a fee was set)."""
    from .models import GradingCandidate
    raised = 0
    for candidate in GradingCandidate.objects.filter(session__grading=grading, fee_invoice__isnull=True).select_related(
            'member', 'session__grading__organisation'):
        raised += invoice(candidate) is not None
    return raised


def withdraw(candidate, user=None, reason='No longer being graded'):
    """
    Called when someone is taken off a grading: cancel their unpaid fee invoice. Returns 'cancelled',
    'kept' (it has payments, or one's being collected, so it stays for the club to deal with) or None.
    """
    from billing.credit import give_back_credit
    from billing.models import Invoice

    fee_invoice = candidate.fee_invoice
    if fee_invoice is None or fee_invoice.status == Invoice.Status.CANCELLED:
        return None
    if fee_invoice.payments.exists() or fee_invoice.autopay_status in ('collecting', 'processing'):
        return 'kept'
    with transaction.atomic():
        fee_invoice.status = Invoice.Status.CANCELLED
        fee_invoice.cancelled_at = datetime.now(tz=dt_timezone.utc)
        fee_invoice.cancelled_by = user
        fee_invoice.cancel_reason = reason
        fee_invoice.autopay_status = ''
        fee_invoice.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancel_reason', 'autopay_status'])
        give_back_credit(fee_invoice)
    return 'cancelled'


def withdraw_all(candidates, user=None, reason='Grading cancelled'):
    """withdraw() for many; returns (cancelled, kept) counts."""
    cancelled = kept = 0
    for candidate in candidates:
        outcome = withdraw(candidate, user, reason)
        cancelled += outcome == 'cancelled'
        kept += outcome == 'kept'
    return cancelled, kept


def summary(grading):
    """Counts for the grading page: how many fees are raised, paid, unpaid, and people without one."""
    from billing.models import Invoice

    from .models import GradingCandidate
    candidates = GradingCandidate.objects.filter(session__grading=grading).select_related('fee_invoice')
    counts = {'raised': 0, 'paid': 0, 'unpaid': 0, 'missing': 0, 'total_paid': 0}
    for candidate in candidates:
        fee_invoice = candidate.fee_invoice
        if fee_invoice is None or fee_invoice.status == Invoice.Status.CANCELLED:
            counts['missing'] += 1
            continue
        counts['raised'] += 1
        if fee_invoice.status == Invoice.Status.PAID:
            counts['paid'] += 1
            counts['total_paid'] += fee_invoice.amount
        else:
            counts['unpaid'] += 1
    return counts
