"""Switch to Dojo (members/switching.py): other systems' member exports, matched, previewed and imported."""
from datetime import date

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from members import switching
from members.models import CustomField, Guardian, Member
from organisations.features import FEATURES_BY_KEY
from organisations.models import Organisation, OrganisationMember
from progression.models import MemberProgression, ProgressionStage, ProgressionSystem

ALL_ON = {key: True for key in FEATURES_BY_KEY}

# Laid out the way member exports from these kinds of systems usually are (made-up people).
MINDBODY_STYLE = """Client ID,Last Name,First Name,Email,Home Phone,Cell Phone,Address,City,State,Postal Code,Birth Date,First Visit,Status
1001,Jones,Ava,ava@example.com,,07700 900001,1 High St,Cardiff,,CF10 1AA,03/14/2012,09/01/2023,Active
1002,Khan,Zain,zain@example.com,,07700 900002,,,,,11/30/1990,01/15/2024,Inactive
1003,Lee,Mia,,,07700 900003,,,,,,,Prospect
"""
GYMDESK_STYLE = """First Name,Last Name,Email,Phone,Birthday,Member Since,Status,Rank,Emergency Contact Name,Emergency Contact Phone,Parent/Guardian Name,Parent Email,Medical Notes
Ola,Nowak,ola@example.com,07700 900010,2014-05-02,2022-09-10,Active,Blue,Piotr Nowak,07700 900011,Piotr Nowak,piotr@example.com,Asthma: inhaler in bag
Ben,Hall,ben@example.com,07700 900012,1988-01-20,2021-01-05,Active,Purple Belt - 2 Stripes,,,,,
Cy,Day,cy@example.com,,,,Lead,,,,,,
"""
CUSTOM_STYLE = """First Name,Last Name,Photo Consent,Kit Size,Insurance Renewed,Club ID
Ava,Jones,Yes,M,05/01/2026,A1
Ben,Hall,No,L,,A2
Cy,Day,maybe,M,12/01/2026,A3
Dee,Ash,y,L,,A4
"""
BMABA_STYLE = """Student Name;DOB;Licence No;Licence Expiry;Address 1;Town;Postcode;Medical Conditions;Notes
Ella Rhys;21/06/2015;BM-12345;31/03/2027;4 Mill Lane;Newport;NP20 1AB;None;Prefers Thursday class
Rhys Evans;02/02/2016;BM-12346;31/03/2027;;;;;
"""


class SwitchTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organisation.objects.create(name='Test Club', slug='test-club', features=dict(ALL_ON))
        cls.org.set_optional_fields({'licence': True})
        cls.org.save()
        cls.admin = User.objects.create_user('admin', password='pw')
        OrganisationMember.objects.create(user=cls.admin, organisation=cls.org, role='org_admin')
        bjj = ProgressionSystem.objects.create(organisation=cls.org, name='BJJ belts', assign_to_new_members=True)
        for order, name in enumerate(('White Belt', 'Blue Belt', 'Purple Belt', 'Brown Belt', 'Black Belt')):
            ProgressionStage.objects.create(system=bjj, name=name, order=order, is_default=order == 0)

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('member_switch', kwargs={'org_slug': self.org.slug})

    def upload(self, text, encoding='utf-8'):
        return self.client.post(self.url, {'action': 'upload',
                                           'file': SimpleUploadedFile('export.csv', text.encode(encoding))})

    def mapping_from(self, response):
        """The column choices the match step pre-filled, as the form would post them."""
        data = {f'map_{item["field"].key}': '' if item['column'] is None else str(item['column'])
                for item in response.context['fields']}
        data.update({f'map_cf_{item["field"].pk}': '' if item['column'] is None else str(item['column'])
                     for item in response.context['custom_fields']})
        return data

    def submit(self, text, action, include_former='0', date_order=None, **mapping):
        first = self.upload(text)
        data = {'action': action, 'raw_csv': text, 'include_former': include_former,
                'date_order': date_order or first.context['date_order'], **self.mapping_from(first), **mapping}
        return self.client.post(self.url, data, follow=action == 'import')


class MatchingTests(SwitchTestBase):
    def fields(self):
        return switching.available_fields(self.org)

    def named(self, headings):
        return {key: headings[i] for key, i in switching.match_columns(headings, self.fields()).items()}

    def test_second_emergency_contact(self):
        for first_name, first_phone, second_name, second_phone in (
            ('Emergency Contact Name', 'Emergency Contact Phone', 'Emergency Contact 2 Name', 'Emergency Contact 2 Phone'),
            ('Emergency Contact 1', 'Emergency Contact 1 Number', 'Emergency Contact 2', 'Emergency Contact 2 Number'),
            ('Emergency Contact', 'Emergency Phone', 'Second Emergency Contact', 'Second Emergency Phone'),
            ('ICE Name', 'ICE Phone', 'ICE 2 Name', 'ICE 2 Phone'),
            ('Emergency Contact Name', 'Emergency Contact Mobile', 'Secondary Emergency Contact Name',
             'Secondary Emergency Contact Mobile'),   # no exact heading for these: matched loosely
        ):
            with self.subTest(second_name):
                named = self.named(['Name', second_phone, second_name, first_phone, first_name])
                self.assertEqual((named.get('emergency_contact_name'), named.get('emergency_contact_phone'),
                                  named.get('emergency_contact_2_name'), named.get('emergency_contact_2_phone')),
                                 (first_name, first_phone, second_name, second_phone))

    def test_emergency_contact_relationship_isnt_their_name(self):
        named = self.named(['Name', 'Emergency Contact Relationship', 'Emergency Contact Name'])
        self.assertEqual(named['emergency_contact_name'], 'Emergency Contact Name')
        named = self.named(['Name', 'Emergency Contact Relationship', 'Second Emergency Contact Email'])
        self.assertNotIn('emergency_contact_name', named)
        self.assertNotIn('emergency_contact_2_name', named)

    def test_a_second_contact_alone_isnt_taken_as_the_first(self):
        named = self.named(['Name', 'Emergency Contact 2 Name', 'Emergency Contact 2 Mobile'])
        self.assertNotIn('emergency_contact_name', named)
        self.assertNotIn('emergency_contact_phone', named)
        self.assertEqual(named['emergency_contact_2_phone'], 'Emergency Contact 2 Mobile')

    def test_second_contact_left_out_when_the_club_has_it_switched_off(self):
        self.org.set_optional_fields({'emergency_contact_2': False})
        self.assertNotIn('emergency_contact_2_name', [f.key for f in self.fields()])

    def test_mindbody_style_columns(self):
        headings, _ = switching.parse(MINDBODY_STYLE)
        mapping = switching.match_columns(headings, self.fields())
        named = {key: headings[i] for key, i in mapping.items()}
        self.assertEqual(named['first_name'], 'First Name')
        self.assertEqual(named['surname'], 'Last Name')
        self.assertEqual(named['phone'], 'Cell Phone')          # mobile preferred over home phone
        self.assertEqual(named['postcode'], 'Postal Code')
        self.assertEqual(named['date_of_birth'], 'Birth Date')
        self.assertEqual(named['joined_date'], 'First Visit')
        self.assertEqual(named['status'], 'Status')
        self.assertNotIn('full_name', named)

    def test_gymdesk_style_columns(self):
        headings, _ = switching.parse(GYMDESK_STYLE)
        named = {k: headings[i] for k, i in switching.match_columns(headings, self.fields()).items()}
        self.assertEqual(named['emergency_contact_name'], 'Emergency Contact Name')
        self.assertEqual(named['emergency_contact_phone'], 'Emergency Contact Phone')
        self.assertEqual(named['guardian_name'], 'Parent/Guardian Name')
        self.assertEqual(named['guardian_email'], 'Parent Email')
        self.assertEqual(named['medical_info'], 'Medical Notes')
        self.assertEqual(named['rank'], 'Rank')
        self.assertEqual(named['joined_date'], 'Member Since')
        self.assertEqual(named['phone'], 'Phone')

    def test_semicolons_and_a_whole_name(self):
        headings, rows = switching.parse(BMABA_STYLE)
        named = {k: headings[i] for k, i in switching.match_columns(headings, self.fields()).items()}
        self.assertEqual((named['full_name'], named['licence_number'], named['licence_expiry'], named['city']),
                         ('Student Name', 'Licence No', 'Licence Expiry', 'Town'))
        self.assertEqual(len(rows), 2)

    def test_switched_off_fields_arent_offered(self):
        self.org.set_optional_fields({'licence': False, 'medical_info': False})
        keys = {f.key for f in switching.available_fields(self.org)}
        self.assertNotIn('licence_number', keys)
        self.assertNotIn('medical_info', keys)

    def test_dates(self):
        self.assertEqual(switching.parse_date('03/04/2012', 'dmy'), date(2012, 4, 3))
        self.assertEqual(switching.parse_date('03/04/2012', 'mdy'), date(2012, 3, 4))
        self.assertEqual(switching.parse_date('2012-04-03 10:15:00', 'mdy'), date(2012, 4, 3))
        self.assertEqual(switching.parse_date('2012-04-03T10:15:00Z', 'dmy'), date(2012, 4, 3))
        self.assertEqual(switching.parse_date('3 Apr 2012', 'mdy'), date(2012, 4, 3))
        self.assertEqual(switching.parse_date('Apr 3, 2012', 'dmy'), date(2012, 4, 3))
        self.assertIsNone(switching.parse_date('soon', 'dmy'))
        _, rows = switching.parse(MINDBODY_STYLE)
        self.assertEqual(switching.guess_date_order(rows, [10, 11]), ('mdy', True))
        _, rows = switching.parse(BMABA_STYLE)
        self.assertEqual(switching.guess_date_order(rows, [1, 3]), ('dmy', True))
        _, rows = switching.parse(GYMDESK_STYLE)
        self.assertEqual(switching.guess_date_order(rows, [4, 5]), ('dmy', True))     # 2014-05-02: no doubt
        self.assertEqual(switching.guess_date_order([['01/02/2020']], [0]), ('dmy', False))

    def test_status_words(self):
        for value, kind in (('Active', 'member'), ('', 'member'), ('Frozen', 'member'), ('Inactive', 'former'),
                            ('Cancelled', 'former'), ('Expired', 'former'), ('Prospect', 'lead'), ('Lead', 'lead'),
                            ('Visitor', 'lead'), ('Trial member', 'member')):
            self.assertEqual(switching.kind_of(value), kind, value)

    def test_ranks(self):
        stages = list(ProgressionStage.objects.select_related('system'))
        self.assertEqual(switching.match_rank('Blue', stages)[0].name, 'Blue Belt')
        self.assertEqual(switching.match_rank('purple belt - 2 stripes', stages)[0].name, 'Purple Belt')
        self.assertEqual(switching.match_rank('BLUE BELT', stages)[0].name, 'Blue Belt')
        stage, problem = switching.match_rank('Orange', stages)
        self.assertIsNone(stage)
        self.assertIn("doesn't match any of your grades", problem)


class FileTests(SwitchTestBase):
    def test_excel_files_and_empty_files_are_explained(self):
        response = self.client.post(self.url, {'action': 'upload',
                                                'file': SimpleUploadedFile('export.xlsx', b'PK\x03\x04rest')})
        self.assertContains(response, 'save it as CSV first', status_code=400)
        self.assertContains(self.upload('First Name,Last Name\n'), 'nobody in it', status_code=400)

    def test_windows_encoding(self):
        response = self.upload('First Name;Last Name\nZoë;Brontë\n'.replace(';', ','), encoding='cp1252')
        self.assertEqual(response.status_code, 200)
        response = self.submit('First Name,Last Name\nZoë,Brontë\n', 'import')
        self.assertTrue(Member.objects.filter(name='Zoë Brontë').exists())


class ImportTests(SwitchTestBase):
    def test_match_step_shows_the_guess_and_samples(self):
        response = self.upload(GYMDESK_STYLE)
        self.assertContains(response, 'Which column is which?')
        self.assertContains(response, 'rows. Dojo has matched')
        self.assertContains(response, 'Asthma: inhaler in bag')
        self.assertContains(response, '<option value="7" selected>Rank</option>', html=True)

    def test_preview_says_what_will_happen_and_changes_nothing(self):
        response = self.submit(GYMDESK_STYLE, 'preview')
        counts = response.context['counts']
        self.assertEqual((counts['importing'], counts['leads'], counts['graded']), (2, 1, 2))
        self.assertContains(response, 'Lead: left out')
        self.assertContains(response, 'Import 2 members')
        self.assertFalse(Member.objects.exists())

    def test_gymdesk_style_import(self):
        response = self.submit(GYMDESK_STYLE, 'import')
        self.assertContains(response, '2 members brought over, 2 with their grade.')
        ola = Member.objects.get(email='ola@example.com')
        self.assertEqual((ola.first_name, ola.surname, ola.date_of_birth, ola.joined_date),
                         ('Ola', 'Nowak', date(2014, 5, 2), date(2022, 9, 10)))
        self.assertEqual((ola.emergency_contact_name, ola.medical_info), ('Piotr Nowak', 'Asthma: inhaler in bag'))
        self.assertTrue(ola.joining_fee_settled)
        guardian = Guardian.objects.get(member=ola)
        self.assertEqual((guardian.name, guardian.email), ('Piotr Nowak', 'piotr@example.com'))
        self.assertEqual(MemberProgression.objects.get(member=ola).stage.name, 'Blue Belt')
        ben = Member.objects.get(email='ben@example.com')
        self.assertEqual([p.stage.name for p in ben.progressions.all()], ['Purple Belt'])
        self.assertIn('Brought over from your old platform', ben.notes.get().body)
        self.assertFalse(Member.objects.filter(email='cy@example.com').exists())

    def test_us_dates_and_former_members(self):
        self.submit(MINDBODY_STYLE, 'import', include_former='1')
        ava = Member.objects.get(first_name='Ava')
        self.assertEqual((ava.date_of_birth, ava.joined_date, ava.postcode, ava.phone),
                         (date(2012, 3, 14), date(2023, 9, 1), 'CF10 1AA', '07700 900001'))
        zain = Member.objects.get(first_name='Zain')
        self.assertFalse(zain.is_active)
        self.assertFalse(Member.objects.filter(first_name='Mia').exists())   # a prospect

    def test_former_members_left_out_unless_asked(self):
        self.submit(MINDBODY_STYLE, 'import')
        self.assertEqual(list(Member.objects.values_list('first_name', flat=True)), ['Ava'])

    def test_licences_and_whole_names(self):
        self.submit(BMABA_STYLE, 'import', 'bmaba')
        ella = Member.objects.get(name='Ella Rhys')
        self.assertEqual((ella.first_name, ella.surname, ella.licence_number, ella.licence_expiry, ella.city),
                         ('Ella', 'Rhys', 'BM-12345', date(2027, 3, 31), 'Newport'))
        self.assertIn('Prefers Thursday class', ella.notes.get().body)
        # No rank column: they get the default grade, as when adding a member by hand.
        self.assertEqual(ella.progressions.get().stage.name, 'White Belt')

    def test_people_already_in_dojo_and_repeats_are_left_alone(self):
        Member.objects.create(organisation=self.org, name='Existing Person', email='OLA@example.com')
        text = GYMDESK_STYLE + 'Ben,Hall,ben@example.com,,,,Active,,,,,,\n'
        response = self.submit(text, 'preview')
        self.assertEqual(response.context['counts']['already'], 1)
        self.assertContains(response, 'Already in Dojo')
        self.assertContains(response, 'Appears earlier in the file too')
        self.submit(text, 'import')
        self.assertEqual(Member.objects.filter(email='ben@example.com').count(), 1)
        self.assertEqual(Member.objects.filter(email__iexact='ola@example.com').count(), 1)

    def test_unmatched_grades_are_listed(self):
        text = 'Name,Belt\nKit Kim,Orange\n'
        response = self.submit(text, 'preview')
        self.assertContains(response, "Grades that don't match yours:</strong> Orange")

    def test_the_club_can_change_a_column(self):
        text = 'Name,Contact\nAnn Ash,ann@example.com\n'
        self.submit(text, 'import', map_email='1')
        self.assertEqual(Member.objects.get().email, 'ann@example.com')

    def test_a_name_column_is_needed(self):
        response = self.submit('Name,Email\nAnn,ann@example.com\n', 'preview', map_full_name='')
        self.assertContains(response, 'Choose which column has their name.')

    def test_bad_values_are_reported_not_imported(self):
        text = 'Name,Email,DOB\nAnn Ash,not-an-email,31/31/2010\n'
        response = self.submit(text, 'preview')
        self.assertContains(response, 'isn&#x27;t an email address')
        self.assertContains(response, 'isn&#x27;t a date I can read')
        self.submit(text, 'import')
        ann = Member.objects.get()
        self.assertEqual((ann.email, ann.date_of_birth), ('', None))


class AccessTests(SwitchTestBase):
    def test_admins_only(self):
        coach = User.objects.create_user('coach', password='pw')
        OrganisationMember.objects.create(user=coach, organisation=self.org, role='coach')
        self.client.force_login(coach)
        self.assertIn(self.client.get(self.url).status_code, (302, 403))

    def test_upload_page_is_a_quick_switch(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'Quick switch')
        self.assertContains(page, 'From any other system or a spreadsheet')
        self.assertNotContains(page, 'Which system are you moving from?')
        self.assertNotContains(page, '<details')
        for name in ('Mindbody', 'Gymdesk', 'Mat Track', '1Club', 'BMABA'):
            self.assertNotContains(page, name)

    def test_import_data_page_links_to_it(self):
        page = self.client.get(reverse('org_import', kwargs={'org_slug': self.org.slug}))
        self.assertContains(page, self.url)
        self.assertContains(page, 'Moving from an old platform?')


class CustomFieldTests(SwitchTestBase):
    def offers(self, response):
        return {o['heading']: o for o in response.context['offers']}

    def test_columns_with_no_dojo_field_are_offered_with_a_guessed_kind(self):
        offers = self.offers(self.upload(CUSTOM_STYLE))
        self.assertEqual({h: o['type'] for h, o in offers.items()},
                         {'Photo Consent': 'text', 'Kit Size': 'select', 'Insurance Renewed': 'date', 'Club ID': 'text'})
        self.assertFalse(any(o['picked'] for o in offers.values()))   # nothing made unless ticked
        self.assertNotIn('First Name', offers)

    def test_yes_no_columns_are_guessed(self):
        offers = self.offers(self.upload('Name,Photo OK\nA B,Yes\nC D,no\nE F,\n'))
        self.assertEqual(offers['Photo OK']['type'], 'boolean')

    def test_an_existing_custom_field_is_matched_and_filled(self):
        photo = CustomField.objects.create(organisation=self.org, name='Photo consent', field_type='boolean')
        first = self.upload(CUSTOM_STYLE)
        self.assertContains(first, 'Your custom field')
        self.assertEqual([i['column'] for i in first.context['custom_fields']], [2])
        self.assertNotIn('Photo Consent', self.offers(first))
        preview = self.submit(CUSTOM_STYLE, 'preview')
        self.assertContains(preview, 'Photo consent &quot;maybe&quot; isn&#x27;t a yes or a no')
        self.submit(CUSTOM_STYLE, 'import')
        values = {m.first_name: m.custom_field_values.get(str(photo.pk)) for m in Member.objects.filter(organisation=self.org)}
        self.assertEqual(values, {'Ava': True, 'Ben': False, 'Cy': None, 'Dee': True})

    def test_a_column_can_go_into_any_existing_field(self):
        kit = CustomField.objects.create(organisation=self.org, name='Shirt', field_type='select', options=['M', 'L'])
        self.submit(CUSTOM_STYLE, 'import', **{f'map_cf_{kit.pk}': '3'})
        self.assertEqual(Member.objects.get(first_name='Ben').custom_field_values, {str(kit.pk): 'L'})

    def test_ticked_columns_become_new_custom_fields_on_import(self):
        choices = {'new_cf_3': '1', 'new_cf_name_3': 'Kit size', 'new_cf_type_3': 'select',
                   'new_cf_4': '1', 'new_cf_name_4': 'Insurance renewed', 'new_cf_type_4': 'date',
                   'new_cf_name_5': 'Club ID', 'new_cf_type_5': 'text'}   # not ticked
        preview = self.submit(CUSTOM_STYLE, 'preview', date_order='dmy', **choices)
        self.assertFalse(CustomField.objects.exists())   # nothing made until Import
        self.assertContains(preview, '<th class="small">Kit size (new field)</th>', html=True)
        self.assertContains(preview, '<input type="hidden" name="new_cf_name_3" value="Kit size">', html=True)
        response = self.submit(CUSTOM_STYLE, 'import', date_order='dmy', **choices)
        self.assertContains(response, '2 new custom fields made')
        kit = CustomField.objects.get(name='Kit size')
        renewed = CustomField.objects.get(name='Insurance renewed')
        self.assertEqual((kit.field_type, kit.options, renewed.field_type), ('select', ['M', 'L'], 'date'))
        self.assertFalse(CustomField.objects.filter(name='Club ID').exists())
        self.assertEqual(Member.objects.get(first_name='Ava').custom_field_values,
                         {str(kit.pk): 'M', str(renewed.pk): '2026-01-05'})
        self.assertEqual(Member.objects.get(first_name='Ben').custom_field_values, {str(kit.pk): 'L'})

    def test_a_new_field_named_like_an_existing_one_uses_it(self):
        kit = CustomField.objects.create(organisation=self.org, name='Kit size', field_type='text')
        self.submit(CUSTOM_STYLE, 'import', **{f'map_cf_{kit.pk}': '', 'new_cf_3': '1',
                                                'new_cf_name_3': 'kit size', 'new_cf_type_3': 'select'})
        self.assertEqual(CustomField.objects.count(), 1)
        self.assertEqual(Member.objects.get(first_name='Ava').custom_field_values, {str(kit.pk): 'M'})

    def test_values_that_arent_a_choice_are_left_out(self):
        kit = CustomField.objects.create(organisation=self.org, name='Kit size', field_type='select', options=['S', 'M'])
        preview = self.submit(CUSTOM_STYLE, 'preview')
        self.assertContains(preview, 'Kit size &quot;L&quot; isn&#x27;t one of its choices (S, M)')
        self.submit(CUSTOM_STYLE, 'import')
        self.assertEqual(Member.objects.get(first_name='Ben').custom_field_values, {})


class SecondContactImportTests(SwitchTestBase):
    def test_both_emergency_contacts_come_over(self):
        text = ('Name,Emergency Contact Name,Emergency Contact Phone,Emergency Contact 2 Name,Emergency Contact 2 Phone\n'
                'Ava Jones,Tom Jones,07700 900020,Gwen Jones,07700 900021\n')
        first = self.upload(text)
        self.assertContains(first, 'Second emergency contact phone')
        preview = self.submit(text, 'preview')
        self.assertContains(preview, 'Gwen Jones')
        self.submit(text, 'import')
        ava = Member.objects.get(name='Ava Jones')
        self.assertEqual((ava.emergency_contact_name, ava.emergency_contact_phone,
                          ava.emergency_contact_2_name, ava.emergency_contact_2_phone),
                         ('Tom Jones', '07700 900020', 'Gwen Jones', '07700 900021'))
