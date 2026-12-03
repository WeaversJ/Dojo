"""'Download template' on each import page: a CSV of just the column headings the import reads."""
import csv
import io

from django.urls import reverse

from dojo.csv_import import importer_classes
from members.models import Member

from .test_csv_import import ImportTestBase


def headings(response):
    text = response.content.decode('utf-8')
    assert text.startswith('﻿'), 'starts with a byte order mark so Excel reads it as UTF-8'
    rows = list(csv.reader(io.StringIO(text[1:])))
    assert len(rows) == 1, 'just the heading row'
    return rows[0]


class SharedImportTemplateTests(ImportTestBase):
    def template_url(self, kind, org=None):
        return reverse('org_import_template', kwargs={'org_slug': (org or self.org).slug, 'kind': kind})

    def test_every_import_has_a_template_with_its_columns(self):
        for kind, importer in importer_classes().items():
            response = self.client.get(self.template_url(kind))
            self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8', kind)
            self.assertEqual(response['Content-Disposition'], f'attachment; filename="dojo-{kind}-template.csv"')
            self.assertEqual(headings(response), [name for name, _, _ in importer.columns], kind)

    def test_a_filled_in_template_imports(self):
        heads = headings(self.client.get(self.template_url('classes')))
        row = {'name': 'Adults', 'schedule': 'Wed 19:00-20:00', 'max_capacity': '20'}
        text = ','.join(heads) + '\n' + ','.join(f'"{row.get(h, "")}"' for h in heads) + '\n'
        self.do_import('classes', text)
        self.assertEqual(self.org.classes.get(name='Adults').max_capacity, 20)

    def test_an_empty_template_isnt_missing_any_columns(self):
        for kind in importer_classes():
            text = self.client.get(self.template_url(kind)).content.decode('utf-8-sig')
            response = self.preview(kind, text)
            self.assertContains(response, 'header row but no data', msg_prefix=kind)

    def test_the_page_links_to_it(self):
        self.assertContains(self.client.get(self.url('registers')), f'href="{self.template_url("registers")}"', count=2)

    def test_same_access_as_the_import(self):
        self.client.force_login(self.coach_user)
        self.assertEqual(self.client.get(self.template_url('expenses')).status_code, 403)
        self.coach.can_manage_billing = True
        self.coach.save()
        self.assertEqual(self.client.get(self.template_url('expenses')).status_code, 200)
        self.assertEqual(self.client.get(self.template_url('classes')).status_code, 403)
        self.client.force_login(self.other_admin)
        self.assertIn(self.client.get(self.template_url('expenses')).status_code, (403, 404))
        self.assertEqual(self.client.get(self.template_url('passwords', org=self.other)).status_code, 404)

    def test_posting_to_it_does_nothing(self):
        response = self.client.post(self.template_url('classes'), {'action': 'import', 'raw_csv': 'name\nSneaky\n'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.org.classes.filter(name='Sneaky').exists())


class MemberImportTemplateTests(ImportTestBase):
    def template(self):
        return self.client.get(reverse('member_import', kwargs={'org_slug': self.org.slug}) + '?template=1')

    def test_columns_the_import_reads(self):
        self.org.set_optional_fields({'date_of_birth': True, 'phone': True, 'joined_date': True})
        self.org.save()
        response = self.template()
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="dojo-members-template.csv"')
        self.assertEqual(headings(response), ['name', 'date_of_birth', 'email', 'phone', 'joined_date'])

    def test_switched_off_fields_are_left_out(self):
        self.org.set_optional_fields({'date_of_birth': True, 'phone': False, 'joined_date': False})
        self.org.save()
        self.assertEqual(headings(self.template()), ['name', 'date_of_birth', 'email'])

    def test_a_filled_in_template_imports(self):
        heads = headings(self.template())
        values = {'name': 'Cara Cole', 'email': 'cara@example.com', 'date_of_birth': '2012-04-01'}
        text = ','.join(heads) + '\n' + ','.join(values.get(h, '') for h in heads) + '\n'
        self.client.post(reverse('member_import', kwargs={'org_slug': self.org.slug}), {'action': 'import', 'raw_csv': text})
        self.assertEqual(Member.objects.get(name='Cara Cole').email, 'cara@example.com')

    def test_page_links_to_it_and_coaches_cant_download(self):
        page = self.client.get(reverse('member_import', kwargs={'org_slug': self.org.slug}))
        self.assertContains(page, '?template=1"', count=2)
        self.client.force_login(self.coach_user)
        self.assertEqual(self.template().status_code, 403)


class GradeHistoryTemplateTests(ImportTestBase):
    def test_template(self):
        url = reverse('progression_import', kwargs={'org_slug': self.org.slug})
        response = self.client.get(url + '?template=1')
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="dojo-grade-history-template.csv"')
        self.assertEqual(headings(response), ['member_name', 'system_name', 'stage_name', 'achieved_date', 'notes'])
        self.assertContains(self.client.get(url), '?template=1"', count=2)
