"""
Applying to join a club for several people on a Dojo account at once: the account holder and/or the
people they look after (network/people.py). The parent picks who's joining on the club's page,
reviews each person's details as that club asks for them, then signs the club's documents once.
One application is made per person, all or none.
"""
from datetime import date

from django.db import transaction

from members.signup import (application_custom_fields, collected_fields, create_application,
                            TEXT_FIELDS)
from . import details, people

ME = 'me'

# Each person's card on the review page: (title, fields), shown when the club collects them.
SECTIONS = [
    ('Name', ['first_name', 'surname', 'preferred_name', 'pronouns', 'date_of_birth']),
    ('Contact', ['email', 'phone']),
    ('Address', ['address_line1', 'address_line2', 'city', 'county', 'postcode']),
    ('Emergency contacts', ['emergency_contact_name', 'emergency_contact_phone',
                            'emergency_contact_2_name', 'emergency_contact_2_phone']),
    ('Medical information', ['medical_info']),
]
PERSON_FIELDS = [f for _, names in SECTIONS for f in names]
LABELS = {**details.LABELS, 'first_name': 'First name', 'surname': 'Surname', 'email': 'Email'}
WIDE = {'address_line1', 'address_line2', 'medical_info'}
GUARDIAN = ('guardian_name', 'guardian_email', 'guardian_phone')


def who(account, org):
    """
    Everyone on the account, in order (the account holder first), and where each stands with `org`:
    [{'key': 'me' | str(person pk), 'name', 'person': AccountPerson | None, 'status': 'member' | 'applied' | ''}].
    """
    from members.models import Member
    members = Member.objects.filter(organisation=org, account=account, is_active=True)
    pending = account.applications.filter(organisation=org, status='pending')
    holder = ('member' if members.filter(account_role=Member.AccountRole.HOLDER).exists()
              else 'applied' if pending.filter(for_account_holder=True).exists() else '')
    everyone = [{'key': ME, 'name': account.name or account.email, 'person': None, 'status': holder}]
    member_people = set(members.exclude(account_person=None).values_list('account_person_id', flat=True))
    pending_people = set(pending.exclude(account_person=None).values_list('account_person_id', flat=True))
    for person in account.people.all():
        everyone.append({'key': str(person.pk), 'name': person.name, 'person': person,
                         'status': 'member' if person.pk in member_people else 'applied' if person.pk in pending_people else ''})
    return everyone


def chosen(account, org, keys):
    """The people picked to apply (in account order), leaving out anyone already a member or applied."""
    keys = set(keys)
    return [p for p in who(account, org) if p['key'] in keys and not p['status']]


def _initial(account, applicant):
    return people.application_initial(applicant['person']) if applicant['person'] else details.application_initial(account)


def _prefix(applicant):
    return f"a{applicant['key']}-"


def cards(org, account, applicants, data=None):
    """
    Each applicant's details as `org` asks for them, for the review page: prefilled from the account
    (or what was just submitted), every field editable, with the club's own questions for each person.
    """
    from members.forms import build_custom_field_widgets
    collected = collected_fields(org)
    custom = list(application_custom_fields(org))
    result = []
    for applicant in applicants:
        prefix = _prefix(applicant)
        initial = _initial(account, applicant)
        sections = []
        for title, names in SECTIONS:
            fields = []
            for name in names:
                if not collected.get(name, True):
                    continue
                current = data.get(prefix + name, '') if data is not None else initial.get(name, '')
                fields.append({'name': prefix + name, 'id': prefix + name, 'label': LABELS.get(name, name),
                               'type': 'email' if name == 'email' else details.INPUT_TYPES.get(name, 'text'),
                               'value': current.isoformat() if isinstance(current, date) else (current or ''),
                               'wide': name in WIDE, 'textarea': name == 'medical_info',
                               'required': name == 'first_name',
                               'list': 'pronoun-options' if name == 'pronouns' else ''})
            if fields:
                sections.append({'title': title, 'fields': fields})
        answers = {}
        if data is not None:
            from members.forms import extract_custom_field_values
            answers = extract_custom_field_values(org, _unprefixed(data, prefix), custom)
        questions = build_custom_field_widgets(org, initial_values=answers, fields=custom)
        for q in questions:   # each person answers the club's questions for themselves
            q['key'] = prefix + q['key']
            q['html'] = (q['html'].replace(f'name="cf_{q["field"].pk}"', f'name="{q["key"]}"')
                         .replace('id="id_cf_', f'id="id_{prefix}cf_'))
        result.append({
            'applicant': applicant, 'prefix': prefix, 'sections': sections, 'questions': questions,
            'guardian': (initial if applicant['person'] and collected.get('guardian_name') else None),
            'notes': data.get(prefix + 'notes', '') if data is not None else '',
        })
    return result


def _unprefixed(data, prefix):
    return {key[len(prefix):]: value for key, value in data.items() if key.startswith(prefix)}


SHARED = ('signer_name', 'signature_data', 'promo_code', 'trial_class', 'source')


def apply(org, account, applicants, data, ip=None):
    """
    Make an application to `org` for each applicant, from the review page's submission: their own
    (prefixed) details, and the shared signature. All or none: returns (applications, errors), one of
    them empty. Details entered are kept in the account, and at the clubs people have already joined.
    """
    applications, errors = [], []
    with transaction.atomic():
        for applicant in applicants:
            own = _unprefixed(data, _prefix(applicant))
            own.update({key: data.get(key, '') for key in SHARED})
            own.update({key: value for key, value in data.items() if key.startswith('agree_')})
            if applicant['person']:
                # Their parent or guardian is the account holder.
                own.update(guardian_name=account.name, guardian_email=account.email, guardian_phone=account.phone)
            else:
                for key in GUARDIAN:
                    own.pop(key, None)
            application, problems = create_application(org, own, require_agreement=True)
            if problems:
                name = (own.get('first_name') or '').strip() or (applicant['name'].split() or [''])[0]
                errors += [f'{name}: {p}' if not _shared_problem(p) else p for p in problems]
                continue
            application.account = account
            application.for_account_holder = applicant['person'] is None
            application.account_person = applicant['person']
            if application.agreed_waivers:
                application.signer_ip = ip or None
            application.save(update_fields=['account', 'for_account_holder', 'account_person', 'signer_ip'])
            applications.append((applicant, application, own))
        if errors:
            transaction.set_rollback(True)
            return [], _unique(errors)
    # Keep what was entered for next time, and bring their other clubs up to date.
    for applicant, _application, own in applications:
        if applicant['person']:
            people.sync(applicant['person'], people.save_from_application(applicant['person'], org, own))
        else:
            details.sync(account, details.save_from_application(account, org, own))
    return [application for _, application, _ in applications], []


def _shared_problem(message):
    """Problems with the signature or promo code: the same for everyone, so said once."""
    return message.startswith(('Tick to agree', 'Type your full name to sign', 'Please sign', 'Signature is too large',
                               "We don't recognise the promo code")) or 'promo' in message.lower()


def _unique(errors):
    seen, result = set(), []
    for e in errors:
        if e not in seen:
            seen.add(e)
            result.append(e)
    return result


assert set(PERSON_FIELDS) <= set(TEXT_FIELDS) | {'date_of_birth'}
