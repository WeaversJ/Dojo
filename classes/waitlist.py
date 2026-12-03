"""
Waiting lists for single sessions: when a session is full, members join its waiting list, and when a
place frees up it's offered to the first in line, held for them for the club's chosen time.

- **Joining.** Anyone who could book the session but for it being full: not enrolled in the class
  (they're on its registers already), not booked, and before booking closes for it.
- **Offers.** Made whenever a place frees up on a session with people waiting: someone cancels or
  skips, a payment hold lapses, someone leaves the class, or the club raises its capacity. The place
  is held (it counts as taken) until the offer expires: the club's offer time after it's made, but
  never past when booking closes. Overnight (9pm to 8am, the club's local time) the clock doesn't
  start until 8am, so nobody misses a place while asleep. The member is emailed straight away, with
  a link to their bookings.
- **Answering.** Accepting books them under the usual rules (their plan, bundle or paying for the
  session); declining, or letting it expire, passes the place to the next in line.
- **The job** (every few minutes) expires offers and makes any that frees places call for, which
  also catches places freed by staff. Member actions offer straight away too.
"""
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from . import booking
from .booking import BookingError
from .models import ClassMember, Session, SessionBooking, SessionWaitlistEntry

OFFER_MINUTES_CHOICES = (30, 60, 120, 240, 720, 1440)
DEFAULT_OFFER_MINUTES = 120
# Offers made overnight are held from 8am, not from when they're made.
QUIET_FROM, QUIET_UNTIL = time(21, 0), time(8, 0)
Status = SessionWaitlistEntry.Status


def offer_minutes(org):
    value = (org.settings or {}).get('waitlist_offer_minutes', DEFAULT_OFFER_MINUTES)
    return value if value in OFFER_MINUTES_CHOICES else DEFAULT_OFFER_MINUTES


def offer_text(minutes):
    if minutes < 60:
        return f'{minutes} minutes'
    hours = minutes // 60
    return f'{hours} hour{"s" if hours != 1 else ""}'


def offer_starts(now):
    """When an offer made at `now` starts counting down: now, or 8am if it's made overnight."""
    local = timezone.localtime(now)
    if local.time() >= QUIET_FROM:
        day = local.date() + timedelta(days=1)
    elif local.time() < QUIET_UNTIL:
        day = local.date()
    else:
        return now
    return timezone.make_aware(datetime.combine(day, QUIET_UNTIL))


def offer_expiry(org, session, now):
    """The club's hold time from when the offer starts counting, but never past when booking closes."""
    closes = booking.session_start(session) - timedelta(hours=org.booking_cutoff_hours)
    return min(offer_starts(now) + timedelta(minutes=offer_minutes(org)), closes)


def held_offers(session, excluding=None, now=None):
    """Places held for members offered them and still able to accept."""
    now = now or timezone.now()
    held = SessionWaitlistEntry.objects.filter(session=session, status=Status.OFFERED, offer_expires_at__gt=now)
    if excluding is not None:
        held = held.exclude(member=excluding)
    return held.count()


def free_places(session, now=None):
    cls = session.assigned_class
    if not cls.has_capacity_limit:
        return 0
    return max(0, cls.max_capacity - booking.session_headcount(session) - held_offers(session, now=now))


def entry_for(member, session):
    return SessionWaitlistEntry.objects.filter(session=session, member=member).first()


def position(entry):
    """Their place in the queue: 1 for next in line."""
    return SessionWaitlistEntry.objects.filter(session=entry.session, status=Status.WAITING,
                                               joined_at__lte=entry.joined_at).exclude(
        joined_at=entry.joined_at, pk__gt=entry.pk).count()


def live_offer(member, session, now=None):
    now = now or timezone.now()
    return SessionWaitlistEntry.objects.filter(session=session, member=member, status=Status.OFFERED,
                                               offer_expires_at__gt=now).first()


# ── Members ────────────────────────────────────────────────────────────────

def join(member, session):
    """Put the member on a full session's waiting list. Returns their entry."""
    cls = session.assigned_class
    booking._require_active(cls, member)
    if not cls.organisation.has_feature('waiting_lists'):
        raise BookingError(f'{cls.organisation.name} doesn\'t run waiting lists.')
    if session.is_cancelled:
        raise BookingError('That session has been cancelled.')
    if booking.changes_closed(session):
        raise BookingError('Booking for that session has closed.')
    if ClassMember.objects.filter(assigned_class=cls, member=member, auto_enrol=True).exists():
        raise BookingError(f'You\'re enrolled in {cls.name}, so you\'re already on its registers.')
    if SessionBooking.objects.filter(session=session, member=member).exists():
        raise BookingError('You\'re already booked onto that session.')
    if not booking.session_is_full(session):
        raise BookingError('That session has space: you can book it now.')
    entry, created = SessionWaitlistEntry.objects.get_or_create(session=session, member=member)
    if not created:
        if entry.status in (Status.WAITING, Status.OFFERED):
            raise BookingError('You\'re already on the waiting list for that session.')
        # Back on after declining or missing an offer: at the end of the queue.
        entry.status, entry.joined_at, entry.offered_at, entry.offer_expires_at = Status.WAITING, timezone.now(), None, None
        entry.save(update_fields=['status', 'joined_at', 'offered_at', 'offer_expires_at'])
    return entry


def leave(member, session):
    entry = entry_for(member, session)
    if entry is None or entry.status not in (Status.WAITING, Status.OFFERED):
        raise BookingError('You\'re not on the waiting list for that session.')
    was_offered = entry.status == Status.OFFERED
    entry.delete()
    if was_offered:
        offer_next(session)


def accept(member, session):
    """Take up an offered place: books them (the place is held, so it isn't 'full' to them)."""
    entry = live_offer(member, session)
    if entry is None:
        raise BookingError('That offer has expired, or the place has gone. You can join the waiting list again.')
    made = booking.book_session(member, session, held_for=member)
    entry.status = Status.BOOKED
    entry.save(update_fields=['status'])
    return made


def decline(member, session):
    entry = live_offer(member, session)
    if entry is None:
        raise BookingError('You don\'t have an offer for that session.')
    entry.status = Status.DECLINED
    entry.save(update_fields=['status'])
    offer_next(session)


def booked(member, session):
    """They booked the session another way (or were enrolled): they're done waiting."""
    SessionWaitlistEntry.objects.filter(session=session, member=member,
                                        status__in=[Status.WAITING, Status.OFFERED]).update(status=Status.BOOKED)


# ── Offers ─────────────────────────────────────────────────────────────────

def offer_next(session, now=None):
    """Offer any free places on `session` to the people waiting, in order. Returns those offered."""
    now = now or timezone.now()
    session = Session.objects.select_related('assigned_class__organisation').get(pk=session.pk)
    org = session.assigned_class.organisation
    if session.is_cancelled or booking.changes_closed(session, now) or not org.has_feature('waiting_lists'):
        return []
    expires = offer_expiry(org, session, now)
    offered = []
    with transaction.atomic():
        places = free_places(session, now)
        for entry in (SessionWaitlistEntry.objects.select_for_update().filter(session=session, status=Status.WAITING)
                      .select_related('member')[:places]):
            if not entry.member.is_active:
                continue
            entry.status, entry.offered_at, entry.offer_expires_at = Status.OFFERED, now, expires
            entry.save(update_fields=['status', 'offered_at', 'offer_expires_at'])
            offered.append(entry)
    for entry in offered:
        _email_offer(entry)
    return [e.member for e in offered]


def _email_offer(entry):
    from django.conf import settings
    from django.urls import reverse
    from mailer import blocks
    session, member = entry.session, entry.member
    org = session.assigned_class.organisation
    link = settings.SITE_URL.rstrip('/') + reverse('portal_bookings', kwargs={'token': member.token})
    expires = timezone.localtime(entry.offer_expires_at)
    values, box = booking.session_email(session)
    booking._notify(member, 'session_place_offered',
                    {**values, 'offer_expires': f'{expires:%H:%M} on {expires:%A} {expires.day} {expires:%B}'},
                    box, extra_blocks={'portal_button': blocks.link_button(org, 'Accept or decline the place', link)})


def run(now=None):
    """The scheduled job: expire lapsed offers, then offer places wherever people are waiting."""
    now = now or timezone.now()
    expired = SessionWaitlistEntry.objects.filter(status=Status.OFFERED, offer_expires_at__lte=now)
    sessions = set(expired.values_list('session_id', flat=True))
    expired.update(status=Status.EXPIRED)
    sessions |= set(SessionWaitlistEntry.objects.filter(status=Status.WAITING, session__date__gte=timezone.localdate(now))
                    .values_list('session_id', flat=True))
    offered = 0
    for session in Session.objects.filter(pk__in=sessions, date__gte=timezone.localdate(now)):
        offered += len(offer_next(session, now))
    return offered


def place_freed(session):
    """Call when someone gives up a place on `session` (or a class's sessions), so it's offered straight away."""
    if SessionWaitlistEntry.objects.filter(session=session, status=Status.WAITING).exists():
        offer_next(session)


def class_place_freed(cls):
    """Someone left a whole class: every upcoming session with people waiting has a place."""
    today = timezone.localdate()
    for session in Session.objects.filter(assigned_class=cls, date__gte=today, waitlist__status=Status.WAITING).distinct():
        offer_next(session)
