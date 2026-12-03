"""
People on a Dojo account: someone the account holder looks after, such as their child.

The parent adds them in My details, once, then applies for them to join clubs. Each person has
their own personal details (name, date of birth, preferred name, pronouns, medical information);
their address, phone and emergency contacts are the account holder's, unless they're given their
own (`own_contact`). Clubs they join keep their own copy, which the account keeps up to date, as it
does the account holder's own records (network/details.py): each club gets only what it records.
"""
from datetime import date

from . import details

# A person's own details, always theirs.
PERSONAL = ['preferred_name', 'pronouns', 'date_of_birth', 'medical_info']
# Contact details: the account holder's, unless the person has their own.
CONTACT = ['phone', 'address_line1', 'address_line2', 'city', 'county', 'postcode',
           'emergency_contact_name', 'emergency_contact_phone', 'emergency_contact_2_name', 'emergency_contact_2_phone']
# What a club's member record for the person is kept up to date with: as for the account holder's own
# records, each club keeps the name, date of birth and email it holds (details.MEMBER_FIELDS).
MEMBER_FIELDS = [f for f in PERSONAL + CONTACT if f in details.MEMBER_FIELDS]

GROUPS = [
    ('About them', ['preferred_name', 'pronouns', 'date_of_birth']),
    ('Medical information', ['medical_info']),
]
CONTACT_GROUPS = [
    ('Their contact details', ['email', 'phone']),
    ('Their address', ['address_line1', 'address_line2', 'city', 'county', 'postcode']),
    ('Their emergency contacts', ['emergency_contact_name', 'emergency_contact_phone',
                                  'emergency_contact_2_name', 'emergency_contact_2_phone']),
]
LABELS = {**details.LABELS, 'email': 'Their own email (optional)'}
NOTES = {
    'About them': 'Their preferred name and pronouns show on class registers.',
    'Medical information': details.NOTES['Medical information'],
    'Their contact details': 'Only if they have their own, such as an older child. Clubs still contact you as their parent or guardian.',
}


def value(person, field):
    """A person's detail as clubs see it: their contact details are the account holder's unless they have their own."""
    if field in CONTACT and not person.own_contact:
        return getattr(person.account, field)
    if field == 'email':
        return person.email if person.own_contact else ''
    return getattr(person, field)


def clean(data):
    """({field: value}, errors) for a person from a submitted form; name included."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    values, errors = details.clean(data, PERSONAL + CONTACT)
    values['first_name'] = (data.get('first_name') or '').strip()[:150]
    values['surname'] = (data.get('surname') or '').strip()[:150]
    if not values['first_name']:
        errors.insert(0, 'Enter their first name.')
    values['own_contact'] = data.get('own_contact') == '1'
    email = (data.get('email') or '').strip()
    if email:
        try:
            validate_email(email)
        except ValidationError:
            errors.append('Enter a valid email for them, or leave it blank.')
    values['email'] = email
    if not values['own_contact']:
        # Using the account holder's contact details: nothing of their own is kept.
        for field in CONTACT + ['email']:
            values[field] = ''
    return values, errors


def form_groups(person, data=None):
    """The person's details laid out for the template, like details.form_groups."""
    def field(name):
        if data is not None:
            current = data.get(name, '')
        else:
            current = getattr(person, name) if person is not None else ''
            current = current.isoformat() if isinstance(current, date) else (current or '')
        return {'name': name, 'label': LABELS[name], 'type': 'email' if name == 'email' else details.INPUT_TYPES.get(name, 'text'),
                'placeholder': {'preferred_name': 'If not their first name', 'pronouns': details.PLACEHOLDERS['pronouns']}.get(name, ''),
                'list': 'pronoun-options' if name == 'pronouns' else '', 'autocomplete': 'off', 'value': current,
                'wide': name in ('address_line1', 'address_line2', 'medical_info')}
    return {
        'personal': [{'title': t, 'note': NOTES.get(t, ''), 'fields': [field(n) for n in names]} for t, names in GROUPS],
        'contact': [{'title': t, 'note': NOTES.get(t, ''), 'fields': [field(n) for n in names]} for t, names in CONTACT_GROUPS],
    }


def application_initial(person):
    """What a club's join form starts with for this person. Their parent or guardian is the account holder."""
    account = person.account
    values = {'name': person.name, 'first_name': person.first_name, 'surname': person.surname,
              'email': value(person, 'email'),
              'guardian_name': account.name, 'guardian_email': account.email, 'guardian_phone': account.phone}
    for field in PERSONAL + CONTACT:
        current = value(person, field)
        values[field] = current.isoformat() if isinstance(current, date) else (current or '')
    return values


def save_from_application(person, org, data):
    """
    After applying to `org` for this person, keep what was entered for next time: their personal
    details, and their own contact details if they have them (otherwise those are the account
    holder's, and aren't changed from someone else's form). Blank fields don't wipe anything.
    Returns the fields changed.
    """
    fields = [f for f in PERSONAL if details.club_collects(org, f)]
    if person.own_contact:
        fields += [f for f in CONTACT if details.club_collects(org, f)]
    values, _ = details.clean(data, fields)
    for part in ('first_name', 'surname'):
        values[part] = (data.get(part) or '').strip()[:150]
    changed = []
    for field, new in values.items():
        if new not in ('', None) and getattr(person, field) != new:
            setattr(person, field, new)
            changed.append(field)
    if 'first_name' in changed or 'surname' in changed:
        changed.append('name')
    if changed:
        person.save(update_fields=changed)
    return changed


def memberships(person):
    return person.memberships.filter(is_active=True).select_related('organisation')


def sync(person, changed=()):
    """
    Bring the person's club records up to date with their details in the account. Each club gets
    only the fields it records; blanks only overwrite what a club holds when just cleared. Returns
    the clubs updated.
    """
    changed = set(changed)
    updated = set()
    for member in memberships(person):
        org = member.organisation
        fields = []
        for field in MEMBER_FIELDS:
            if not details.club_collects(org, field):
                continue
            new = value(person, field) or ''
            if (new or field in changed) and getattr(member, field) != new:
                setattr(member, field, new)
                fields.append(field)
        if fields:
            member.save(update_fields=fields)
            updated.add(org)
    return updated


def sync_shared_contact(account, changed):
    """The account holder changed their contact details: update the club records of people using them."""
    changed = [f for f in changed if f in CONTACT]
    updated = set()
    if changed:
        for person in account.people.filter(own_contact=False):
            updated |= sync(person, changed)
    return updated
