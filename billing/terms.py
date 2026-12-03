"""
Plans' joining fees and minimum terms.

- **Joining fee** (BillingPolicy.joining_fee): charged once, as its own invoice emailed to the member,
  the first time a new member goes on a plan that has one, however they get there (choosing it in
  the portal, a bundle, a promo code, staff, or approving their application). Members from before
  joining fees existed, and members imported from another system, are marked as already joined
  (Member.joining_fee_settled) and never charged. Staff can cancel the invoice to waive it.
- **Minimum term** (BillingPolicy.minimum_term_months): from when the member went on the plan
  (Member.plan_started_on). Until it ends they can't switch plan online, and a request to cancel
  shows the club it's within the term. Staff can still change their plan.
- **Public plans** (BillingPolicy.show_publicly) are listed with their price on the club's page in
  Find clubs; the rest are members-only.
"""
from django.utils import timezone

from .promos import _add_months


def plan_changed(member):
    """Called when a member's plan changes (Member.save): starts any minimum term, and charges any joining fee."""
    from members.models import Member
    policy = member.billing_policy
    today = timezone.localdate()
    started = today if policy is not None else None
    Member.objects.filter(pk=member.pk).update(plan_started_on=started)
    member.plan_started_on = started
    if policy is not None:
        charge_joining_fee(member, policy)


def charge_joining_fee(member, policy):
    """Invoice a new member the plan's joining fee, once ever. Returns the invoice, or None."""
    from members.models import Member
    from .models import Invoice
    if not policy.joining_fee or member.joining_fee_settled or not member.is_active:
        return None
    if not member.organisation.has_feature('billing'):
        return None
    invoice = Invoice.objects.create(
        organisation=member.organisation, member=member, billing_policy=policy, amount=policy.joining_fee,
        period=f'Joining fee: {policy.name}', due_date=timezone.localdate(),
        notes=f'One-off joining fee for the {policy.name} plan.',
    )
    Member.objects.filter(pk=member.pk).update(joining_fee_settled=True)
    member.joining_fee_settled = True
    from django.db import transaction

    from .emails import send_invoice_email
    transaction.on_commit(lambda: _send(invoice, send_invoice_email))
    return invoice


def _send(invoice, send):
    try:
        send(invoice)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Could not email the joining fee invoice %s', invoice.pk)


def term_ends_on(member):
    """The last day of the member's minimum term on their plan, or None if it has none."""
    policy = member.billing_policy
    if policy is None or not policy.minimum_term_months or member.plan_started_on is None:
        return None
    return _add_months(member.plan_started_on, policy.minimum_term_months)


def in_minimum_term(member, today=None):
    ends = term_ends_on(member)
    return ends is not None and (today or timezone.localdate()) < ends


def switch_problem(member, policy):
    """Why the member can't move onto `policy` online (their minimum term), or ''."""
    if policy is None or member.billing_policy_id in (None, policy.pk) or not in_minimum_term(member):
        return ''
    ends = term_ends_on(member)
    return (f'You\'re on {member.billing_policy.name} until {ends.day} {ends:%B %Y}, its minimum term. '
            f'Ask {member.organisation.name} if you need to change it sooner.')


def term_text(policy):
    months = policy.minimum_term_months
    if not months:
        return ''
    return '12-month minimum term' if months == 12 else f'{months}-month minimum term'


def public_plans(org):
    """The plans a club lists on its public page: active, and set to show publicly."""
    from .models import BillingPolicy
    if not org.has_feature('billing'):
        return []
    return list(BillingPolicy.objects.filter(organisation=org, is_active=True, show_publicly=True)
                .order_by('amount', 'name'))
