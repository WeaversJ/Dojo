"""
Pausing a membership: a break from training for a set time, keeping the member's place.

While paused (MembershipPause.starts_on to ends_on, inclusive) a member stays enrolled in their
classes, but isn't on those sessions' registers, isn't reminded about them, and isn't invoiced by a
plan's automatic invoices dated in the pause. Single sessions they'd already booked stay booked (some
are paid for); they're told, and can cancel them as usual. A member still on an old Stripe subscription has its
collection paused at Stripe for the same time.

Members pause from their portal, up to the club's maximum (Organisation.max_pause_weeks); staff can
pause anyone, for any length. A pause ends early when the member (or staff) ends it, or when the
member books back on: enrolling on a class, booking a session, or rejoining one they'd skipped.
"""
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

# How far ahead a member can plan a pause to start.
MAX_DAYS_AHEAD = 90


class PauseError(Exception):
    pass


def _today():
    return timezone.localdate()


def live(member):
    """The member's pause that's on now or still to come, if any (there's only ever one)."""
    from .models import MembershipPause
    return (MembershipPause.objects.filter(member=member, ends_on__gte=_today())
            .order_by('starts_on').first())


def current(member, day=None):
    """The pause covering `day` (default today), if any."""
    from .models import MembershipPause
    day = day or _today()
    return MembershipPause.objects.filter(member=member, starts_on__lte=day, ends_on__gte=day).first()


def paused_on(day):
    """The ids of members paused on `day`, as a subquery: .exclude(member_id__in=paused_on(day))."""
    from .models import MembershipPause
    return MembershipPause.objects.filter(starts_on__lte=day, ends_on__gte=day).values('member_id')


def can_pause_online(member):
    org = member.organisation
    return bool(org.max_pause_weeks) and member.is_active


def problem(member, starts_on, weeks, by_staff=False):
    """Why this pause can't be made (None: it can)."""
    org = member.organisation
    today = _today()
    if not member.is_active:
        return f'{member.name} isn\'t an active member.'
    if live(member):
        return f'{member.name} already has a pause. End or change that one first.'
    if starts_on < today:
        return 'A pause can\'t start in the past.'
    if not by_staff:
        if not org.max_pause_weeks:
            return f'{org.name} doesn\'t offer pausing online. Contact them to arrange a break.'
        if starts_on > today + timedelta(days=MAX_DAYS_AHEAD):
            return f'A pause can start up to {MAX_DAYS_AHEAD // 30} months ahead.'
        if not 1 <= weeks <= org.max_pause_weeks:
            return f'You can pause for up to {org.max_pause_weeks} week{"s" if org.max_pause_weeks != 1 else ""}.'
    elif weeks < 1:
        return 'A pause is at least a week.'
    return None


def start(member, starts_on, weeks=None, reason='', by=None, ends_on=None):
    """
    Pause `member` from `starts_on` for `weeks` (or to `ends_on`, for staff). `by` is the staff User
    pausing them (None: the member themselves). Returns the MembershipPause; raises PauseError if it
    can't be made.
    """
    from .models import MembershipPause
    if ends_on is not None:
        weeks = max(1, ((ends_on - starts_on).days + 1) // 7) if ends_on >= starts_on else 0
    else:
        ends_on = starts_on + timedelta(days=7 * weeks - 1)
    error = problem(member, starts_on, weeks, by_staff=by is not None)
    if error is None and ends_on < starts_on:
        error = 'The pause has to end on or after the day it starts.'
    if error:
        raise PauseError(error)
    with transaction.atomic():
        pause = MembershipPause.objects.create(member=member, starts_on=starts_on, ends_on=ends_on,
                                               planned_ends_on=ends_on, reason=reason.strip()[:1000], created_by=by)
        _pause_subscription(member, pause)
    return pause


def bookings_during(pause):
    """Single sessions the member is still booked on during the pause (they stay booked)."""
    from classes.models import SessionBooking
    return list(SessionBooking.objects.filter(member=pause.member, session__date__gte=max(pause.starts_on, _today()),
                                              session__date__lte=pause.ends_on, session__is_cancelled=False)
                .select_related('session__assigned_class').order_by('session__date'))


def end(member, by, when=None):
    """
    End the member's pause now (`by`: MembershipPause.EndedBy). One that hasn't started is called off.
    From today they're back on registers and invoices. Returns the pause, or None if they weren't paused.
    """
    from .models import MembershipPause
    pause = live(member)
    if pause is None:
        return None
    today = _today()
    with transaction.atomic():
        if pause.starts_on >= today:
            pause.delete()
            pause.pk = None
        else:
            pause.ends_on = today - timedelta(days=1)
            pause.ended_early_at = when or timezone.now()
            pause.ended_by = by
            pause.save(update_fields=['ends_on', 'ended_early_at', 'ended_by'])
        _resume_subscription(member)
    return pause


def end_for_booking(member, session_date=None):
    """
    Booking back on ends the pause: always one that's on now; one still to come only if the session
    booked falls in it. Returns the pause ended (or called off), or None.
    """
    from .models import MembershipPause
    pause = live(member)
    if pause is None:
        return None
    on_now = pause.starts_on <= _today()
    in_it = session_date is not None and pause.starts_on <= session_date <= pause.ends_on
    if on_now or in_it:
        return end(member, MembershipPause.EndedBy.BOOKING)
    return None


def affected_by_booking(member, session_date=None):
    """The pause a booking would end (for the warning before booking), or None."""
    pause = live(member)
    if pause is None:
        return None
    if pause.starts_on <= _today():
        return pause
    if session_date is not None and pause.starts_on <= session_date <= pause.ends_on:
        return pause
    return None


# ── Old Stripe subscriptions ────────────────────────────────────────────────

def _pause_subscription(member, pause):
    """Members still on an old Stripe subscription: pause its collection for the same dates."""
    if not member.has_active_subscription or not member.stripe_subscription_id:
        return
    from billing.payments import stripe_keys
    keys = stripe_keys(member.organisation)
    if keys is None:
        return
    import stripe
    resumes = datetime.combine(pause.ends_on + timedelta(days=1), time.min, tzinfo=timezone.get_current_timezone())
    try:
        stripe.Subscription.modify(member.stripe_subscription_id, api_key=keys.secret,
                                   pause_collection={'behavior': 'void', 'resumes_at': int(resumes.timestamp())})
    except stripe.error.StripeError as e:
        raise PauseError(f'Your payments couldn\'t be paused just now ({e.user_message or "Stripe error"}). '
                         f'Please try again, or contact the club.')


def _resume_subscription(member):
    if not member.has_active_subscription or not member.stripe_subscription_id:
        return
    from billing.payments import stripe_keys
    keys = stripe_keys(member.organisation)
    if keys is None:
        return
    import stripe
    try:
        stripe.Subscription.modify(member.stripe_subscription_id, api_key=keys.secret, pause_collection='')
    except stripe.error.StripeError:
        import logging
        logging.getLogger(__name__).exception('Could not resume the Stripe subscription for member %s', member.pk)
