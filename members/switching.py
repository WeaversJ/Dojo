"""
"Switch to Dojo": bring members over from an old platform's member export (Mindbody, Gymdesk, Mat
Track, 1Club, BMABA or any spreadsheet) in one go.

Exports differ between systems and change over time, so nothing here depends on one exact layout.
Each column is matched to a Dojo field by its heading (match_columns), the club checks or corrects
that, and rows are read with that mapping (read_rows): names whole or in parts, UK or US dates,
leads and former members told apart by a status column, belts matched to the club's grades, and
people already in Dojo left alone. import_rows then creates the members, with their guardian and
grade.
"""
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from django.db import transaction
from django.utils import timezone


MAX_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    headings: tuple            # normalised column headings that mean this field
    optional_field: str = ''   # organisations/optional_fields.py key that must be switched on
    example: str = ''


# In order of how they're shown. Headings are compared after normalise(): lower case, words only.
FIELDS = (
    Field('full_name', 'Full name', ('name', 'full name', 'member name', 'student name', 'client name', 'contact name',
                                     'client', 'member', 'student', 'athlete', 'athlete name', 'customer name'),
          example='Sam Smith'),
    Field('first_name', 'First name', ('first name', 'firstname', 'first', 'given name', 'forename', 'forenames',
                                       'student first name', 'member first name', 'client first name')),
    Field('surname', 'Surname', ('last name', 'lastname', 'surname', 'family name', 'last',
                                 'student last name', 'member last name', 'client last name')),
    Field('preferred_name', 'Preferred name', ('preferred name', 'nickname', 'nick name', 'known as', 'goes by')),
    Field('email', 'Email', ('email', 'email address', 'e mail', 'e mail address', 'client email', 'member email',
                             'student email', 'primary email', 'contact email', 'emails')),
    Field('phone', 'Phone', ('mobile', 'mobile phone', 'mobile number', 'cell', 'cell phone', 'cellphone', 'phone',
                             'phone number', 'telephone', 'tel', 'primary phone', 'contact number', 'home phone',
                             'contact phone'), 'phone'),
    Field('date_of_birth', 'Date of birth', ('date of birth', 'dob', 'birth date', 'birthdate', 'birthday',
                                             'd o b', 'born'), 'date_of_birth'),
    Field('joined_date', 'Joined', ('join date', 'joined', 'date joined', 'joined date', 'member since', 'start date',
                                    'membership start', 'membership start date', 'first visit', 'first visit date',
                                    'creation date', 'created', 'created at', 'date created', 'signup date',
                                    'sign up date', 'enrolled', 'enrollment date', 'enrolment date'), 'joined_date'),
    Field('address_line1', 'Address', ('address', 'address 1', 'address line 1', 'address1', 'street',
                                       'street address', 'home address', 'address line one'), 'address'),
    Field('address_line2', 'Address line 2', ('address 2', 'address line 2', 'address2', 'address line two'), 'address'),
    Field('city', 'Town or city', ('city', 'town', 'town city', 'town or city', 'locality', 'suburb'), 'address'),
    Field('county', 'County', ('county', 'state', 'region', 'province', 'state province'), 'address'),
    Field('postcode', 'Postcode', ('postcode', 'post code', 'zip', 'zip code', 'zipcode', 'postal code',
                                   'postalcode', 'zip postal code'), 'address'),
    Field('emergency_contact_name', 'Emergency contact', ('emergency contact', 'emergency contact name',
                                                          'emergency name', 'ice name', 'ice contact',
                                                          'emergency contact 1', 'emergency contact 1 name')),
    Field('emergency_contact_phone', 'Emergency contact phone', ('emergency phone', 'emergency contact phone',
                                                                  'emergency contact number', 'emergency number',
                                                                  'ice phone', 'ice number',
                                                                  'emergency contact 1 phone',
                                                                  'emergency contact 1 number',
                                                                  'emergency contact mobile', 'emergency mobile')),
    Field('emergency_contact_2_name', 'Second emergency contact',
          ('emergency contact 2', 'emergency contact 2 name', 'emergency contact name 2', 'emergency name 2',
           'second emergency contact', 'second emergency contact name', 'secondary emergency contact',
           'secondary emergency contact name', 'alternative emergency contact', 'alternate emergency contact',
           'other emergency contact', 'emergency contact two', 'ice 2', 'ice 2 name', 'ice name 2'),
          'emergency_contact_2'),
    Field('emergency_contact_2_phone', 'Second emergency contact phone',
          ('emergency contact 2 phone', 'emergency contact 2 number', 'emergency contact phone 2',
           'emergency contact number 2', 'emergency phone 2', 'emergency number 2', 'second emergency contact phone',
           'second emergency contact number', 'second emergency phone', 'second emergency number',
           'secondary emergency contact phone', 'secondary emergency contact number', 'secondary emergency phone',
           'alternative emergency phone', 'alternative emergency number', 'alternate emergency phone',
           'emergency contact 2 mobile', 'ice 2 phone', 'ice 2 number', 'ice phone 2', 'ice number 2'),
          'emergency_contact_2'),
    Field('guardian_name', 'Parent or guardian', ('parent', 'parent name', 'guardian', 'guardian name',
                                                  'parent guardian', 'parent guardian name', 'parent or guardian',
                                                  'responsible party', 'parent 1', 'parent 1 name', 'mother',
                                                  'father', 'account holder', 'billing contact'), 'guardians'),
    Field('guardian_email', 'Parent or guardian email', ('parent email', 'guardian email', 'parent guardian email',
                                                         'parent 1 email', 'account holder email', 'billing email'),
          'guardians'),
    Field('guardian_phone', 'Parent or guardian phone', ('parent phone', 'guardian phone', 'parent mobile',
                                                         'guardian mobile', 'parent guardian phone',
                                                         'parent 1 phone', 'account holder phone'), 'guardians'),
    Field('medical_info', 'Medical information', ('medical', 'medical info', 'medical information',
                                                  'medical conditions', 'medical notes', 'allergies', 'health',
                                                  'health notes', 'health conditions', 'injuries',
                                                  'medical allergies', 'conditions'), 'medical_info'),
    Field('licence_number', 'Licence number', ('licence', 'licence number', 'licence no', 'license',
                                               'license number', 'license no', 'insurance number',
                                               'membership number', 'association number', 'bja number',
                                               'bmaba number', 'licence id'), 'licence'),
    Field('licence_expiry', 'Licence expiry', ('licence expiry', 'licence expiry date', 'licence expires',
                                               'license expiry', 'license expiration', 'license expiration date',
                                               'insurance expiry', 'insurance expiry date', 'membership expiry'),
          'licence'),
    Field('rank', 'Current grade or belt', ('rank', 'belt', 'grade', 'current rank', 'current belt', 'current grade',
                                            'belt rank', 'rank name', 'belt colour', 'belt color', 'level',
                                            'current level', 'kyu', 'ranks')),
    Field('status', 'Status', ('status', 'member status', 'membership status', 'client status', 'student status',
                               'active', 'is active', 'contact type', 'type', 'member type')),
    Field('notes', 'Notes', ('notes', 'note', 'comments', 'comment', 'remarks', 'staff notes')),
)
FIELDS_BY_KEY = {f.key: f for f in FIELDS}
DATE_FIELDS = ('date_of_birth', 'joined_date', 'licence_expiry')

LEAD_WORDS = ('lead', 'prospect', 'visitor', 'enquiry', 'inquiry', 'trial', 'guest', 'drop in', 'dropin')
FORMER_WORDS = ('inactive', 'cancelled', 'canceled', 'expired', 'lapsed', 'former', 'terminated', 'ended',
                'archived', 'deleted', 'no', 'false', '0', 'quit', 'left')


# Custom fields: columns Dojo has no standard field for (photo consent, kit size...).
CUSTOM_TYPES = (('boolean', 'Yes or no'), ('text', 'Text'), ('date', 'Date'), ('select', 'Pick from a list'))
CUSTOM_TYPE_KEYS = dict(CUSTOM_TYPES)
YES_WORDS = ('yes', 'y', 'true', '1', 'x', 'ok', 'agreed', 'given', 'consent', 'consented', 'granted', 'signed', 'done')
NO_WORDS = ('no', 'n', 'false', '0', 'declined', 'refused', 'withheld', 'not given', 'no consent', 'not signed')
SELECT_MAX_OPTIONS = 12


def normalise(text):
    """'E-mail Address ' -> 'e mail address': lower case, words only."""
    return ' '.join(re.sub(r'[^0-9a-z]+', ' ', (text or '').lower()).split())


# ── Reading the file ──────────────────────────────────────────────────────

class FileError(ValueError):
    """Why a file couldn't be read, in words to show the club."""


def decode(data):
    """Text from an uploaded export: UTF-8 (with or without a byte order mark), else Windows' Latin-1."""
    if len(data) > MAX_BYTES:
        raise FileError('That file is over 5 MB. Export members only (not attendance or payments), or split it.')
    if data[:2] in (b'PK', b'\xd0\xcf'):
        raise FileError('That looks like an Excel file. Open it in Excel or Google Sheets and save it as CSV first.')
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FileError('That file isn\'t text. Save it as CSV first.')


def parse(text):
    """(headings, rows as lists) from CSV text, working out whether it uses commas, semicolons or tabs."""
    text = text.strip('﻿\n\r ')
    if not text:
        raise FileError('That file is empty.')
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = [row for row in csv.reader(io.StringIO(text), dialect) if any(cell.strip() for cell in row)]
    if len(rows) < 2:
        raise FileError('That file has a heading row but nobody in it.')
    headings = [h.strip() for h in rows[0]]
    if len([h for h in headings if h]) < 2:
        raise FileError('That doesn\'t look like a member export: it needs a row of column headings.')
    width = len(headings)
    return headings, [(row + [''] * width)[:width] for row in rows[1:]]


# ── Matching columns to fields ────────────────────────────────────────────

def available_fields(org):
    """The fields this club records (switched-off optional fields are left out)."""
    return [f for f in FIELDS if not f.optional_field or org.has_field(f.optional_field)]


def match_columns(headings, fields):
    """
    {field key: column index} for the columns whose headings say what they are. Exact headings win
    over looser ones ("Emergency Contact Phone" is the phone, not the contact's name), and each
    column is used once.
    """
    names = [normalise(h) for h in headings]
    mapping, used = {}, set()
    for f in fields:   # exact headings, in the field's order of preference ("Cell Phone" before "Home Phone")
        for heading in f.headings:
            i = next((i for i, name in enumerate(names) if name == heading and i not in used), None)
            if i is not None:
                mapping[f.key] = i
                used.add(i)
                break
    for f in fields:   # then looser ones, e.g. "Client Mobile Number"
        if f.key in mapping:
            continue
        i = next((i for i, name in enumerate(names) if name and i not in used and _loosely(name, f)), None)
        if i is not None:
            mapping[f.key] = i
            used.add(i)
    # Both a whole name and its parts: the parts are more reliable to split.
    if 'first_name' in mapping and 'surname' in mapping:
        mapping.pop('full_name', None)
    return mapping


SECOND_WORDS = {'2', 'two', 'second', 'secondary', 'alternative', 'alternate', 'other', 'backup'}
PHONE_WORDS = {'phone', 'number', 'mobile', 'tel', 'telephone', 'cell', 'no'}
NOT_A_NAME = {'relationship', 'relation', 'email', 'address', 'postcode'}


def _loosely(name, f):
    """A heading that contains one of the field's headings as whole words, e.g. 'Client Mobile Number'."""
    words = f' {name} '
    if f.key in ('full_name', 'status') or f.key.startswith('guardian') and 'parent' not in name and 'guardian' not in name:
        return False   # too easily confused ("Emergency Contact Name", "Payment Status")
    if f.key.startswith('emergency') != ('emergency' in name or 'ice' in name.split()):
        return False
    if f.key.startswith('emergency') and (f.key.startswith('emergency_contact_2')
                                          != bool(SECOND_WORDS & set(name.split()))):
        return False   # "Emergency Contact 2 Phone" is the second contact's, never the first's (and the reverse)
    if f.key.startswith('emergency'):
        words_in = set(name.split())
        if f.key.endswith('_phone'):   # any phone word makes it the number: "Emergency Contact Mobile"
            return bool(PHONE_WORDS & words_in)
        if PHONE_WORDS & words_in or NOT_A_NAME & words_in:
            return False   # "Emergency Contact Relationship" isn't their name
    return any(len(h) > 3 and f' {h} ' in words for h in f.headings)


# ── Custom fields ──────────────────────────────────────────────────────────

@dataclass
class Custom:
    """A column brought into a custom field: one the club already has (`existing`), or a new one to make."""
    key: str                 # 'cf<pk>' for an existing field, 'new<column>' for a new one
    name: str
    type: str
    column: int
    existing: object = None  # the CustomField
    options: list = field(default_factory=list)

    @property
    def label(self):
        return self.name if self.existing is not None else f'{self.name} (new field)'


def yes_no(text):
    """True, False, or None when the text isn't a yes or a no."""
    words = normalise(text)
    if words in YES_WORDS or text.strip() in ('✓', '✔'):
        return True
    if words in NO_WORDS or text.strip() in ('✗', '✘'):
        return False
    return None


def column_values(rows, column):
    return [r[column].strip() for r in rows if column < len(r) and r[column].strip()]


def guess_type(values, date_order):
    """What kind of custom field a column's values look like."""
    if not values:
        return 'text'
    if all(yes_no(v) is not None for v in values):
        return 'boolean'
    if all(parse_date(v, date_order) for v in values):
        return 'date'
    distinct = {v.lower() for v in values}
    if (len(distinct) <= SELECT_MAX_OPTIONS and len(values) >= 2 * len(distinct)
            and not all(re.fullmatch(r'[\d.,£$€ -]+', v) for v in values)):
        return 'select'
    return 'text'


def options_from(values):
    """The choices for a new pick-from-a-list field: each different value, in the order they first appear."""
    seen, options = set(), []
    for v in values:
        if v.lower() not in seen:
            seen.add(v.lower())
            options.append(v[:100])
    return options


def custom_plan(org, headings, rows, mapping, post, matching, date_order):
    """
    (chosen, offers): the Custom columns to bring over, and every column with no standard field, for the
    "make a custom field" choices. `matching` is the first look at the file: existing custom fields are
    matched to columns with the same heading, and no new fields are chosen yet.
    """
    from .models import CustomField
    existing = list(CustomField.objects.filter(organisation=org))
    by_name = {normalise(cf.name): cf for cf in existing}
    names = [normalise(h) for h in headings]
    used = set(mapping.values())
    chosen = []
    for cf in existing:
        if matching:
            column = next((i for i, n in enumerate(names) if n and n == normalise(cf.name) and i not in used), None)
        else:
            value = post.get(f'map_cf_{cf.pk}', '')
            column = int(value) if value.isdigit() and int(value) < len(headings) and int(value) not in used else None
        if column is not None:
            used.add(column)
            chosen.append(Custom(f'cf{cf.pk}', cf.name, cf.field_type, column, cf, list(cf.options or [])))
    taken = {c.existing.pk for c in chosen}
    offers = []
    for i, heading in enumerate(headings):
        if i in used:
            continue
        values = column_values(rows, i)
        guessed = guess_type(values, date_order)
        name = (post.get(f'new_cf_name_{i}', '') if not matching else '').strip()[:255] or heading.strip()[:255]
        kind = post.get(f'new_cf_type_{i}') if not matching else ''
        kind = kind if kind in CUSTOM_TYPE_KEYS else guessed
        picked = not matching and post.get(f'new_cf_{i}') == '1' and bool(name)
        offers.append({'column': i, 'heading': heading, 'name': name, 'type': kind, 'picked': picked,
                       'samples': values[:3], 'empty': not values})
        if not picked:
            continue
        same = by_name.get(normalise(name))
        if same is not None and same.pk not in taken:   # already a field with this name: use it, don't make a second
            taken.add(same.pk)
            chosen.append(Custom(f'cf{same.pk}', same.name, same.field_type, i, same, list(same.options or [])))
        elif same is None:
            chosen.append(Custom(f'new{i}', name, kind, i, None, options_from(values) if kind == 'select' else []))
    return chosen, offers


def custom_value(custom, text, date_order):
    """(value, problem) for one cell going into a custom field. A value of None means it's left out."""
    text = text.strip()
    if not text:
        return None, ''
    if custom.type == 'boolean':
        value = yes_no(text)
        return value, '' if value is not None else f'{custom.name} "{text}" isn\'t a yes or a no, so it was left out.'
    if custom.type == 'date':
        value = parse_date(text, date_order)
        return value, '' if value else f'{custom.name} "{text}" isn\'t a date I can read, so it was left out.'
    if custom.type == 'select':
        value = next((o for o in custom.options if o.lower() == text.lower()), None)
        return value, '' if value else (f'{custom.name} "{text}" isn\'t one of its choices '
                                        f'({", ".join(custom.options)}), so it was left out.')
    return text[:1000], ''


# ── Reading rows ──────────────────────────────────────────────────────────

DATE_FORMATS = {
    'dmy': ('%d/%m/%Y', '%d/%m/%y', '%d-%m-%Y', '%d.%m.%Y', '%d %b %Y', '%d %B %Y', '%d-%b-%Y', '%d-%b-%y'),
    'mdy': ('%m/%d/%Y', '%m/%d/%y', '%m-%d-%Y', '%b %d %Y', '%B %d %Y', '%b %d, %Y', '%B %d, %Y'),
}
ANY_ORDER = ('%Y-%m-%d', '%Y/%m/%d', '%Y%m%d', '%d %b %Y', '%d %B %Y', '%b %d, %Y', '%B %d, %Y', '%b %d %Y')


def parse_date(text, order):
    """A date from an export, read day-first ('dmy') or month-first ('mdy'). None if it isn't one."""
    text = (text or '').strip()
    if not text:
        return None
    text = re.split(r'[T ](?=\d{1,2}:\d{2})', text)[0].strip()   # drop a time: "2024-01-05 10:00", "...T10:00Z"
    for fmt in ANY_ORDER + DATE_FORMATS[order]:
        try:
            value = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if value.year < 100:
            continue
        if fmt.endswith('%y') and value > timezone.localdate():
            value = value.replace(year=value.year - 100)   # a birthday in "15" is 1915... or 2015: take the past
        return value
    return None


def guess_date_order(rows, columns):
    """'dmy' or 'mdy' from the date columns' values (a first number over 12 means day-first), and how sure."""
    day_first = month_first = either_way = 0
    for row in rows:
        for i in columns:
            match = re.match(r'\s*(\d{1,2})[/.-](\d{1,2})[/.-]\d{2,4}', row[i])
            if match:
                first, second = int(match.group(1)), int(match.group(2))
                day_first += first > 12
                month_first += second > 12
                either_way += first <= 12 and second <= 12
    if day_first and not month_first:
        return 'dmy', True
    if month_first and not day_first:
        return 'mdy', True
    return 'dmy', not either_way   # only 2024-12-31-style dates (or none): nothing to tell apart


def kind_of(status):
    """'member', 'former' or 'lead' from a status column's value (blank: a member)."""
    value = normalise(status)
    if not value:
        return 'member'
    if any(word in value for word in LEAD_WORDS) and 'member' not in value:
        return 'lead'
    if value in FORMER_WORDS or any(f' {word} ' in f' {value} ' for word in FORMER_WORDS if len(word) > 3):
        return 'former'
    return 'member'


def split_name(full):
    parts = full.split()
    if len(parts) == 1:
        return parts[0], ''
    if ',' in full:   # "Smith, Sam"
        surname, _, first = full.partition(',')
        return first.strip(), surname.strip()
    return ' '.join(parts[:-1]), parts[-1]


@dataclass
class Row:
    line: int
    values: dict
    kind: str = 'member'          # member, former or lead
    stage: object = None          # the ProgressionStage their rank matched
    problems: list = field(default_factory=list)
    duplicate_of: object = None   # a Member already in Dojo

    @property
    def name(self):
        return self.values.get('name', '')

    @property
    def importable(self):
        return self.kind != 'lead' and self.duplicate_of is None and bool(self.name)


def read_rows(org, rows, mapping, date_order, custom=()):
    """[Row] for every row of the file, with what will happen to each."""
    from progression.models import ProgressionStage

    from .models import Member
    stages = list(ProgressionStage.objects.filter(system__organisation=org).select_related('system'))
    existing = list(Member.objects.filter(organisation=org).only('pk', 'name', 'email', 'date_of_birth'))
    by_email = {m.email.lower(): m for m in existing if m.email}
    name_dob = {(m.name.lower(), m.date_of_birth): m for m in existing}
    seen_emails, seen_names = set(), set()

    result = []
    for number, cells in enumerate(rows, start=2):
        raw = {key: cells[i].strip() for key, i in mapping.items() if i is not None and i < len(cells)}
        row = Row(number, {})
        first, surname = raw.get('first_name', ''), raw.get('surname', '')
        if not (first or surname) and raw.get('full_name'):
            first, surname = split_name(raw['full_name'])
        row.values.update(first_name=first[:100], surname=surname[:100],
                          name=' '.join(p for p in (first, surname) if p)[:200])
        for key in ('preferred_name', 'phone', 'address_line1', 'address_line2', 'city', 'county', 'postcode',
                    'emergency_contact_name', 'emergency_contact_phone',
                    'emergency_contact_2_name', 'emergency_contact_2_phone', 'guardian_name', 'guardian_phone',
                    'medical_info', 'licence_number', 'notes'):
            if raw.get(key):
                row.values[key] = raw[key]
        for key in ('email', 'guardian_email'):
            value = raw.get(key, '').split(';')[0].split(',')[0].strip()
            if value and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', value):
                row.values[key] = value.lower()
            elif value:
                row.problems.append(f'"{value}" isn\'t an email address, so it was left out.')
        for key in DATE_FIELDS:
            if raw.get(key):
                value = parse_date(raw[key], date_order)
                if value is None:
                    row.problems.append(f'{FIELDS_BY_KEY[key].label} "{raw[key]}" isn\'t a date I can read, so it was left out.')
                elif key == 'date_of_birth' and value > timezone.localdate():
                    row.problems.append(f'Date of birth {value:%d %b %Y} is in the future, so it was left out.')
                else:
                    row.values[key] = value
        for c in custom:
            value, problem = custom_value(c, cells[c.column] if c.column < len(cells) else '', date_order)
            if value is not None:
                row.values[c.key] = value
            if problem:
                row.problems.append(problem)
        row.kind = kind_of(raw.get('status', '')) if 'status' in mapping else 'member'
        if raw.get('rank'):
            row.stage, problem = match_rank(raw['rank'], stages)
            if problem:
                row.problems.append(problem)
        row.values['rank'] = raw.get('rank', '')

        if not row.name:
            row.problems.append('No name, so this row is skipped.')
        else:
            email = row.values.get('email')
            key = (row.name.lower(), row.values.get('date_of_birth'))
            row.duplicate_of = (by_email.get(email) if email else None) or name_dob.get(key)
            if row.duplicate_of is None and ((email and email in seen_emails) or key in seen_names) and row.kind != 'lead':
                row.problems.append('Appears earlier in the file too, so this row is skipped.')
                row.duplicate_of = 'file'
            if email:
                seen_emails.add(email)
            seen_names.add(key)
        result.append(row)
    return result


def match_rank(text, stages):
    """(ProgressionStage, problem): the club's grade a rank from the export means, matched by name."""
    wanted = normalise(re.sub(r'\b\d+\s*(stripes?|tags?|tips?|degrees?)\b', '', text, flags=re.I))
    if not stages:
        return None, f'Grade "{text}" wasn\'t brought over: set up your grades first (Settings → Progression).'
    exact = [s for s in stages if normalise(s.name) == wanted]
    loose = exact or [s for s in stages if wanted and (f' {wanted} ' in f' {normalise(s.name)} '
                                                       or f' {normalise(s.name)} ' in f' {wanted} ')]
    belt = loose or [s for s in stages if wanted and normalise(s.name) in (f'{wanted} belt', f'{wanted} sash')]
    if len(belt) == 1:
        return belt[0], ''
    if len(belt) > 1:
        systems = {s.system_id for s in belt}
        if len(systems) == 1:   # "Blue" matched "Blue Belt" and "Blue Belt - 1 Stripe": take the shortest
            return min(belt, key=lambda s: len(s.name)), ''
        return None, (f'Grade "{text}" matches grades in more than one system ('
                      + ', '.join(sorted({s.system.name for s in belt})) + '), so add it on their page.')
    return None, f'Grade "{text}" doesn\'t match any of your grades, so add it on their page.'


# ── Importing ─────────────────────────────────────────────────────────────

def import_rows(org, rows, include_former, user=None, custom=()):
    """Create the members (with guardian and grade). Returns a summary dict."""
    from progression.models import MemberProgression, ProgressionSystem

    from .models import CustomField, Guardian, Member, MemberNote
    today = timezone.localdate()
    label = 'your old platform'
    created = former = graded = 0
    defaults = []
    if org.has_feature('grades'):
        for system in ProgressionSystem.objects.filter(organisation=org, assign_to_new_members=True):
            stage = system.stages.filter(is_default=True).first()
            if stage:
                defaults.append(stage)
    with transaction.atomic():
        field_ids, made = {}, 0
        order = CustomField.objects.filter(organisation=org).count()
        for c in custom:
            if c.existing is None:
                c.existing = CustomField.objects.create(organisation=org, name=c.name, field_type=c.type,
                                                        options=c.options, order=order)
                order += 1
                made += 1
            field_ids[c.key] = str(c.existing.pk)
        for row in rows:
            if not row.importable or (row.kind == 'former' and not include_former):
                continue
            v = row.values
            member = Member(
                organisation=org, name=v['name'], first_name=v['first_name'], surname=v['surname'],
                preferred_name=v.get('preferred_name', '')[:100], email=v.get('email', ''),
                phone=v.get('phone', '')[:30], date_of_birth=v.get('date_of_birth'),
                joined_date=v.get('joined_date'),
                address_line1=v.get('address_line1', '')[:200], address_line2=v.get('address_line2', '')[:200],
                city=v.get('city', '')[:100], county=v.get('county', '')[:100], postcode=v.get('postcode', '')[:20],
                emergency_contact_name=v.get('emergency_contact_name', '')[:200],
                emergency_contact_phone=v.get('emergency_contact_phone', '')[:30],
                emergency_contact_2_name=v.get('emergency_contact_2_name', '')[:255],
                emergency_contact_2_phone=v.get('emergency_contact_2_phone', '')[:30],
                medical_info=v.get('medical_info', ''),
                licence_number=v.get('licence_number', '')[:100], licence_expiry=v.get('licence_expiry'),
                is_active=row.kind != 'former',
                joining_fee_settled=True,   # existing members of the club, brought over: never charged one
                custom_field_values={field_ids[c.key]: (v[c.key].isoformat() if isinstance(v[c.key], date) else v[c.key])
                                     for c in custom if c.key in v},
            )
            _fit(member)
            member.save()
            notes = [f'Brought over from {label} on {today:%d %b %Y}.']
            if v.get('notes'):
                notes.append(v['notes'])
            MemberNote.objects.create(member=member, author=user, body='\n'.join(notes))
            if v.get('guardian_name') or v.get('guardian_email') or v.get('guardian_phone'):
                Guardian.objects.create(member=member, name=(v.get('guardian_name') or 'Parent or guardian')[:200],
                                        email=v.get('guardian_email', ''), phone=v.get('guardian_phone', '')[:30])
            graded_systems = set()
            if row.stage is not None:
                MemberProgression.objects.create(
                    member=member, stage=row.stage, achieved_date=today,
                    notes=f'Grade brought over from {label} ("{v["rank"]}"). The date they reached it wasn\'t in the export.')
                graded_systems.add(row.stage.system_id)
                graded += 1
            for stage in defaults:
                if stage.system_id not in graded_systems:
                    MemberProgression.objects.create(member=member, stage=stage, achieved_date=today,
                                                     notes='Auto-assigned on registration.')
            created += 1
            former += row.kind == 'former'
    return {'created': created, 'former': former, 'graded': graded, 'custom_fields_made': made}


def _fit(member):
    """Trim each text value to its column's length, so one long cell can't stop the import."""
    for f in member._meta.concrete_fields:
        max_length = getattr(f, 'max_length', None)
        value = getattr(member, f.attname, None)
        if max_length and isinstance(value, str) and len(value) > max_length:
            setattr(member, f.attname, value[:max_length])


def cell(row, key):
    """How a row's value for `key` shows in the preview: {'text', 'muted'}."""
    if key == 'rank':
        if row.stage is not None:
            return {'text': row.stage.name, 'muted': False}
        return {'text': row.values.get('rank') or '—', 'muted': True}
    value = row.values.get(key)
    if isinstance(value, bool):
        return {'text': 'Yes' if value else 'No', 'muted': False}
    if isinstance(value, date):
        return {'text': f'{value:%d %b %Y}', 'muted': False}
    return {'text': value or '—', 'muted': not value}


def summary(rows, include_former):
    """Counts for the preview."""
    counts = {'new': 0, 'former': 0, 'leads': 0, 'already': 0, 'skipped': 0, 'graded': 0, 'problems': 0}
    for row in rows:
        if row.kind == 'lead':
            counts['leads'] += 1
        elif row.duplicate_of is not None and row.duplicate_of != 'file':
            counts['already'] += 1
        elif not row.importable:
            counts['skipped'] += 1
        elif row.kind == 'former' and not include_former:
            counts['skipped'] += 1
        else:
            counts['former' if row.kind == 'former' else 'new'] += 1
            counts['graded'] += row.stage is not None
        counts['problems'] += bool(row.problems)
    counts['importing'] = counts['new'] + (counts['former'] if include_former else 0)
    return counts
