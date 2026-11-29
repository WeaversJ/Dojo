"""Staff side of self check-in: its rules and the club's kiosks (Settings → Check-in), and members' PINs."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views import View

from dojo.mixins import OrgAdminMixin

from . import rules
from .models import Kiosk


def _back(org):
    return redirect(reverse('org_settings', kwargs={'org_slug': org.slug}) + '#check_in')


def settings_context(request, org):
    """For the Check-in tab of Settings."""
    from members.models import Member
    kiosks = list(Kiosk.objects.filter(organisation=org))
    for kiosk in kiosks:
        kiosk.url = request.build_absolute_uri(reverse('kiosk_home', kwargs={'token': kiosk.token}))
    active = Member.objects.filter(organisation=org, is_active=True)
    return {
        'kiosks': kiosks,
        'check_in_opens': rules.opens_minutes(org), 'check_in_opens_choices': rules.OPENS_CHOICES,
        'check_in_block_unsigned': bool((org.settings or {}).get('check_in_block_unsigned')),
        'check_in_block_overdue': bool((org.settings or {}).get('check_in_block_overdue')),
        'check_in_with_pin': active.exclude(check_in_pin='').count(), 'check_in_members': active.count(),
        'check_in_secure': request.is_secure() or request.get_host().split(':')[0] in ('localhost', '127.0.0.1'),
    }


class CheckInSettingsView(OrgAdminMixin, View):
    required_feature = 'self_check_in'

    def post(self, request, org_slug):
        try:
            opens = int(request.POST.get('check_in_opens', rules.DEFAULT_OPENS))
        except ValueError:
            opens = rules.DEFAULT_OPENS
        self.org.settings = {**(self.org.settings or {}),
                             'check_in_opens': opens if opens in rules.OPENS_CHOICES else rules.DEFAULT_OPENS,
                             'check_in_block_unsigned': request.POST.get('check_in_block_unsigned') == '1',
                             'check_in_block_overdue': request.POST.get('check_in_block_overdue') == '1'}
        self.org.save(update_fields=['settings'])
        messages.success(request, 'Check-in settings saved.')
        return _back(self.org)


class KioskAddView(OrgAdminMixin, View):
    required_feature = 'self_check_in'

    def post(self, request, org_slug):
        name = request.POST.get('name', '').strip()[:80] or 'Kiosk'
        Kiosk.objects.create(organisation=self.org, name=name, created_by=request.user)
        messages.success(request, f'Kiosk "{name}" added. Open its link on the tablet at your club.')
        return _back(self.org)


class KioskRemoveView(OrgAdminMixin, View):
    required_feature = 'self_check_in'

    def post(self, request, org_slug, pk):
        kiosk = get_object_or_404(Kiosk, pk=pk, organisation=self.org)
        kiosk.delete()
        messages.success(request, f'Kiosk "{kiosk.name}" removed. Its link no longer works.')
        return _back(self.org)


class MemberPinView(OrgAdminMixin, View):
    """Staff set or clear a member's check-in PIN (for members without the portal, such as young children)."""
    required_feature = 'self_check_in'

    def post(self, request, org_slug, pk):
        from members.models import Member
        member = get_object_or_404(Member, pk=pk, organisation=self.org)
        back = redirect('member_detail', org_slug=self.org.slug, pk=member.pk)
        if request.POST.get('action') == 'clear':
            rules.set_pin(member, '')
            messages.success(request, f'{member.name}\'s check-in PIN is cleared.')
            return back
        pin = request.POST.get('pin', '').strip()
        if not rules.valid_pin(pin):
            messages.error(request, 'A check-in PIN is 4 digits.')
            return back
        rules.set_pin(member, pin)
        messages.success(request, f'{member.name}\'s check-in PIN is set. Let them know it.')
        return back
