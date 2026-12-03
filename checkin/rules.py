"""
Self check-in: members mark themselves present for a session at the club's kiosk, by PIN or by the
QR code from their member portal.

- **Who and when.** A member can check in to a session they're on the register for (enrolled or
  booked), from the club's chosen time before it starts until it ends. Anyone else is asked to see
  a coach: check-in doesn't book anyone in, so plans, quotas and payments are unaffected.
- **Blocks.** A club can stop check-in for a member with a required document unsigned, or an
  invoice overdue. The kiosk is a shared screen, so it only names the document to sign, never money.
- **What it records.** The register's Attendance row, marked present, with when and how. Registers
  show this, and a coach saving a register doesn't undo a check-in made after they opened it.
- **PINs** are 4 digits, stored hashed. Five wrong tries lock that member's PIN for 15 minutes.
- **QR codes** are signed, name the member and club, and last QR_MAX_AGE seconds; the portal shows a
  fresh one each time.
"""
from datetime import datetime, time, timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.core import signing
from django.core.cache import cache
from django.utils import timezone

OPENS_CHOICES = (15, 30, 45, 60, 90)
DEFAULT_OPENS = 30
# A session with no end time in its class's schedule is open for check-in this long after it starts.
DEFAULT_LENGTH = timedelta(minutes=90)
QR_SALT = 'dojo.checkin'
QR_PREFIX = 'DOJO-CHECKIN:'
QR_MAX_AGE = 10 * 60
PIN_TRIES = 5
PIN_LOCK_SECONDS = 15 * 60


def _now():
    return timezone.now()


class CheckInResult:
    """What happened, for the kiosk to show."""
    OK, ALREADY, NONE, BLOCKED, BAD_PIN, LOCKED, NO_PIN, BAD_CODE = (
        'ok', 'already', 'none', 'blocked', 'bad_pin', 'locked', 'no_pin', 'bad_code')

    def __init__(self, outcome, message, member=None, session=None):
        self.outcome, self.message, self.member, self.session = outcome, message, member, session

    @property
    def ok(self):
        return self.outcome in (self.OK, self.ALREADY)

    def as_json(self):
        return {'outcome': self.outcome, 'ok': self.ok, 'message': self.message,
                'name': first_name(self.member) if self.member else '',
                'class': session_label(self.session) if self.session else ''}


# ── Settings ───────────────────────────────────────────────────────────────

def opens_minutes(org):
    value = (org.settings or {}).get('check_in_opens', DEFAULT_OPENS)
    return value if value in OPENS_CHOICES else DEFAULT_OPENS


def blocks_unsigned(org):
    return bool((org.settings or {}).get('check_in_block_unsigned', False)) and org.has_feature('documents')


def blocks_overdue(org):
    return bool((org.settings or {}).get('check_in_block_overdue', False)) and org.has_feature('billing')


# ── Sessions on now ────────────────────────────────────────────────────────

def _entry(session):
    for entry in session.assigned_class.schedule or []:
        if entry.get('day') == session.date.weekday():
            return entry
    return {}


def _at(day, text):
    try:
        hours, minutes = str(text).split(':')[:2]
        return timezone.make_aware(datetime.combine(day, time(int(hours), int(minutes))))
    except (ValueError, TypeError):
        return None


def window(session):
    """(opens, closes) for checking in to `session`. A session with no time is open all its day."""
    entry = _entry(session)
    starts = _at(session.date, entry.get('time'))
    if starts is None:
        day_start = timezone.make_aware(datetime.combine(session.date, time.min))
        return day_start, day_start + timedelta(days=1)
    ends = _at(session.date, entry.get('end')) or starts + DEFAULT_LENGTH
    if ends <= starts:
        ends = starts + DEFAULT_LENGTH
    return starts - timedelta(minutes=opens_minutes(session.assigned_class.organisation)), ends


def starts_at(session):
    """When the session starts (from its class's schedule), or the start of its day if it has no time."""
    entry = _entry(session)
    return _at(session.date, entry.get('time')) or timezone.make_aware(datetime.combine(session.date, time.min))


def sessions_open(org, now=None):
    """Today's sessions open for check-in now, in start order."""
    from classes.models import Session
    now = now or _now()
    today = timezone.localtime(now).date()
    sessions = (Session.objects.filter(assigned_class__organisation=org, assigned_class__is_active=True,
                                       date=today, is_cancelled=False)
                .select_related('assigned_class__organisation'))
    result = []
    for session in sessions:
        opens, closes = window(session)
        if opens <= now < closes:
            result.append(session)
    return sorted(result, key=lambda s: (starts_at(s), s.assigned_class.name))


def expected(session):
    """Members on the session's register (enrolled, not away, or booked)."""
    from classes.register import register_enrolments
    return [cm.member for cm in register_enrolments(session.assigned_class, session) if cm.member.is_active]


def sessions_for(member, now=None):
    """The sessions open now that `member` is on the register for."""
    return [s for s in sessions_open(member.organisation, now) if member in expected(s)]


def session_label(session):
    entry = _entry(session)
    when = entry.get('time') or ''
    if when and entry.get('end'):
        when = f"{when}–{entry['end']}"
    return f"{session.assigned_class.name}{f', {when}' if when else ''}"


def first_name(member):
    return member.first_name or (member.name.split() or [member.name])[0]


def short_name(member):
    """How the kiosk lists people: first name and surname initial."""
    parts = member.name.split()
    first = member.first_name or (parts[0] if parts else member.name)
    last = member.surname or (parts[-1] if len(parts) > 1 else '')
    return f'{first} {last[:1]}.' if last else first


# ── Blocks ─────────────────────────────────────────────────────────────────

def unsigned_required(member):
    """The required documents the member hasn't signed."""
    from documents.models import SignedWaiver, WaiverTemplate
    required = WaiverTemplate.objects.filter(organisation=member.organisation, is_active=True, is_required=True)
    signed = set(SignedWaiver.objects.filter(member=member, template__in=required).values_list('template_id', flat=True))
    return [t for t in required if t.pk not in signed]


def has_overdue(member):
    from billing.models import Invoice
    return Invoice.objects.filter(member=member, status=Invoice.Status.UNPAID,
                                  due_date__lt=timezone.localdate()).exists()


def block(member):
    """Why the member can't check in (the kiosk's message), or None."""
    org = member.organisation
    if blocks_unsigned(org):
        missing = unsigned_required(member)
        if missing:
            names = ' and '.join(t.name for t in missing[:2])
            portal = ' in your member portal' if org.has_feature('member_portal') else ''
            return f'Please sign {names}{portal}, or see a coach, before training.'
    if blocks_overdue(org) and has_overdue(member):
        return 'Please see a coach before training.'
    return None


# ── Checking in ────────────────────────────────────────────────────────────

def check_in(member, method, session=None, now=None):
    """
    Check `member` in (method: Attendance.CheckInMethod) to `session`, or else to the session they're
    on the register for now. On two or more (back-to-back classes), it's the one they haven't checked
    in to that starts nearest now, so a QR code never needs a choice. Returns a CheckInResult.
    """
    from classes.models import Attendance
    now = now or _now()
    options = sessions_for(member, now)
    name = first_name(member)
    if session is not None:
        if session not in options:
            return CheckInResult(CheckInResult.NONE, f'Sorry {name}, you\'re not on the register for that class. '
                                                     f'Please see a coach.', member)
    elif not options:
        return CheckInResult(CheckInResult.NONE, f'Sorry {name}, you\'re not on the register for a class starting '
                                                 f'soon. Please see a coach.', member)
    elif len(options) > 1:
        undecided = [s for s in options if not Attendance.objects.filter(session=s, member=member, present=True).exists()]
        if not undecided:
            return CheckInResult(CheckInResult.ALREADY, f'You\'re already checked in, {name}.', member)
        session = min(undecided, key=lambda s: abs((starts_at(s) - now).total_seconds()))
    else:
        session = options[0]
    reason = block(member)
    if reason:
        return CheckInResult(CheckInResult.BLOCKED, f'Sorry {name}. {reason}', member, session)
    attendance, _ = Attendance.objects.get_or_create(session=session, member=member)
    if attendance.present:
        return CheckInResult(CheckInResult.ALREADY, f'You\'re already checked in to {session_label(session)}, {name}.',
                             member, session)
    attendance.present = True
    attendance.checked_in_at = now
    attendance.check_in_method = method
    attendance.save(update_fields=['present', 'checked_in_at', 'check_in_method'])
    return CheckInResult(CheckInResult.OK, f'Welcome, {name}! You\'re checked in to {session_label(session)}.',
                         member, session)


# ── PINs ───────────────────────────────────────────────────────────────────

def valid_pin(pin):
    return isinstance(pin, str) and len(pin) == 4 and pin.isdigit()


def set_pin(member, pin):
    member.check_in_pin = make_password(pin) if pin else ''
    member.save(update_fields=['check_in_pin'])


def _lock_key(member):
    return f'checkin-pin-tries:{member.pk}'


def pin_locked(member):
    return cache.get(_lock_key(member), 0) >= PIN_TRIES


def check_in_by_pin(member, pin, session=None, now=None):
    from classes.models import Attendance
    name = first_name(member)
    if not member.check_in_pin:
        portal = ' in your member portal' if member.organisation.has_feature('member_portal') else ''
        return CheckInResult(CheckInResult.NO_PIN, f'{name}, you haven\'t set a check-in PIN yet. Set one{portal}, '
                                                   f'or see a coach.', member)
    if pin_locked(member):
        return CheckInResult(CheckInResult.LOCKED, f'Too many wrong PINs, {name}. Try again in 15 minutes, or see '
                                                   f'a coach.', member)
    if not (valid_pin(pin) and check_password(pin, member.check_in_pin)):
        key = _lock_key(member)
        tries = cache.get(key, 0) + 1
        cache.set(key, tries, PIN_LOCK_SECONDS)
        if tries >= PIN_TRIES:
            return CheckInResult(CheckInResult.LOCKED, f'Too many wrong PINs, {name}. Try again in 15 minutes, or '
                                                       f'see a coach.', member)
        return CheckInResult(CheckInResult.BAD_PIN, 'That PIN didn\'t match. Try again.', member)
    cache.delete(_lock_key(member))
    return check_in(member, Attendance.CheckInMethod.PIN, session, now)


# ── QR codes ───────────────────────────────────────────────────────────────

def qr_code(member):
    """The text in the member's check-in QR code: signed, and good for QR_MAX_AGE seconds."""
    return QR_PREFIX + signing.dumps({'m': member.pk, 'o': member.organisation_id}, salt=QR_SALT, compress=True)


def member_from_code(org, code):
    """The member a scanned code is for, if it's a current one for this club; else None."""
    from members.models import Member
    code = (code or '').strip()
    if not code.startswith(QR_PREFIX):
        return None
    try:
        data = signing.loads(code[len(QR_PREFIX):], salt=QR_SALT, max_age=QR_MAX_AGE)
    except signing.BadSignature:
        return None
    if data.get('o') != org.pk:
        return None
    return Member.objects.filter(pk=data.get('m'), organisation=org, is_active=True).first()


def check_in_by_code(org, code, session=None, now=None):
    from classes.models import Attendance
    member = member_from_code(org, code)
    if member is None:
        return CheckInResult(CheckInResult.BAD_CODE, 'That code isn\'t current. Open Check in in your member portal '
                                                     'for a fresh one, or use your PIN.')
    return check_in(member, Attendance.CheckInMethod.QR, session, now)


def qr_svg(member):
    import segno
    return segno.make(qr_code(member), error='m').svg_inline(scale=6, border=2, dark='#0f172a', light='#ffffff')
