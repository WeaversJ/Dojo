"""Switch to Dojo (members/switching.py): upload another system's member export, check the columns, preview, import."""
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views import View

from dojo.mixins import OrgAdminMixin

from . import switching

PREVIEW_ROWS = 200


class SwitchView(OrgAdminMixin, View):
    template_name = 'members/switch.html'

    def get(self, request, org_slug):
        return self.page(request, 'upload')

    def page(self, request, step, status=200, **context):
        return render(request, self.template_name, {
            'org': self.org, 'org_membership': self.org_membership, 'step': step,
            'grades_on': self.org.has_feature('grades'),
            **context,
        }, status=status)

    def post(self, request, org_slug):
        action = request.POST.get('action', 'upload')
        try:
            if 'file' in request.FILES:
                text = switching.decode(request.FILES['file'].read())
            else:
                text = request.POST.get('raw_csv', '')
            headings, rows = switching.parse(text)
        except switching.FileError as error:
            messages.error(request, str(error))
            return self.page(request, 'upload', status=400)

        fields = switching.available_fields(self.org)
        date_columns = []
        if action == 'upload':
            mapping = switching.match_columns(headings, fields)
        else:
            mapping = {}
            for f in fields:
                value = request.POST.get(f'map_{f.key}', '')
                if value.isdigit() and int(value) < len(headings):
                    mapping[f.key] = int(value)
        date_columns = [i for key, i in mapping.items() if key in switching.DATE_FIELDS]
        guessed_order, sure = switching.guess_date_order(rows, date_columns)
        date_order = request.POST.get('date_order') if request.POST.get('date_order') in ('dmy', 'mdy') else guessed_order
        include_former = request.POST.get('include_former') == '1'
        custom, offers = switching.custom_plan(self.org, headings, rows, mapping, request.POST, action == 'upload', date_order)
        context = {
            'raw_csv': text, 'headings': list(enumerate(headings)), 'row_count': len(rows),
            'date_order': date_order, 'date_order_sure': sure, 'include_former': include_former,
            'mapping': mapping, 'custom': custom,
            'new_custom': [o for o in offers if o['picked'] and any(c.column == o['column'] for c in custom)],
        }
        if action == 'upload' or ('full_name' not in mapping and 'first_name' not in mapping and 'surname' not in mapping):
            if action != 'upload':
                messages.error(request, 'Choose which column has their name.')
            from .models import CustomField
            mapped = {c.existing.pk: c.column for c in custom if c.existing is not None}
            return self.page(request, 'match', **context, fields=[
                {'field': f, 'column': mapping.get(f.key),
                 'samples': switching.column_values(rows, mapping[f.key])[:3] if f.key in mapping else []}
                for f in fields
            ], custom_fields=[
                {'field': cf, 'column': mapped.get(cf.pk), 'kind': switching.CUSTOM_TYPE_KEYS.get(cf.field_type, '').lower(),
                 'samples': switching.column_values(rows, mapped[cf.pk])[:3] if cf.pk in mapped else []}
                for cf in CustomField.objects.filter(organisation=self.org)
            ], offers=[o for o in offers if not o['empty'] or o['picked']],
                custom_types=switching.CUSTOM_TYPES)

        read = switching.read_rows(self.org, rows, mapping, date_order, custom)
        if action == 'import':
            result = switching.import_rows(self.org, read, include_former, request.user, custom)
            text = f'{result["created"]} member{"s" if result["created"] != 1 else ""} brought over'
            if result['former']:
                text += f' ({result["former"]} of them as former members)'
            if result['graded']:
                text += f', {result["graded"]} with their grade'
            if result['custom_fields_made']:
                made = result['custom_fields_made']
                text += f'. {made} new custom field{"s" if made != 1 else ""} made (Settings → Custom fields)'
            messages.success(request, text + '. Each has a note saying where they came from.')
            return redirect('member_list', org_slug=self.org.slug)

        counts = switching.summary(read, include_former)
        shown = [switching.FIELDS_BY_KEY[k] for k in mapping if k not in ('full_name', 'first_name', 'surname', 'status')]
        shown += custom
        for row in read[:PREVIEW_ROWS]:
            row.cells = [switching.cell(row, f.key) for f in shown]
        unmatched_ranks = sorted({r.values['rank'] for r in read if r.values.get('rank') and r.stage is None
                                  and r.importable})
        return self.page(request, 'preview', **context, rows=read[:PREVIEW_ROWS], more=max(0, len(read) - PREVIEW_ROWS),
                         counts=counts, unmatched_ranks=unmatched_ranks, shown=shown)
