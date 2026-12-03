"""
The kiosk: a club's check-in screen on a tablet, at /kiosk/<token>/. It needs no staff sign-in and
can only check members in (checkin/rules.py). Members tap their class, then their name, then type
their PIN; or scan the QR code from their member portal with the tablet's camera.
"""
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views import View

from . import rules
from .models import Kiosk


class KioskMixin:
    def dispatch(self, request, token, *args, **kwargs):
        self.kiosk = get_object_or_404(Kiosk.objects.select_related('organisation'), token=token)
        self.org = self.kiosk.organisation
        if not self.org.has_feature('self_check_in'):
            raise Http404
        Kiosk.objects.filter(pk=self.kiosk.pk).update(last_used_at=timezone.now())
        return super().dispatch(request, token, *args, **kwargs)

    def render(self, request, template, **context):
        return render(request, template, {'kiosk': self.kiosk, 'org': self.org, **context})

    def _session(self, session_pk):
        for session in rules.sessions_open(self.org):
            if session.pk == session_pk:
                return session
        return None


class KioskHomeView(KioskMixin, View):
    """The camera's always on, so members just hold up their QR code; or they tap their class and name."""
    def get(self, request, token):
        sessions = [{'session': s, 'label': rules.session_label(s), 'count': len(rules.expected(s))}
                    for s in rules.sessions_open(self.org)]
        if request.GET.get('classes') == '1':
            # The page refreshes its list of classes without reloading, so the camera keeps running.
            return self.render(request, 'checkin/_kiosk_classes.html', sessions=sessions)
        return self.render(request, 'checkin/kiosk_home.html', sessions=sessions)


class KioskClassView(KioskMixin, View):
    def get(self, request, token, session_pk):
        session = self._session(session_pk)
        if session is None:
            return self.render(request, 'checkin/kiosk_result.html',
                               result=rules.CheckInResult(rules.CheckInResult.NONE, 'That class isn\'t open for check-in now.'))
        from classes.models import Attendance
        present = set(Attendance.objects.filter(session=session, present=True).values_list('member_id', flat=True))
        people = [{'member': m, 'name': rules.short_name(m), 'present': m.pk in present} for m in rules.expected(session)]
        people.sort(key=lambda p: p['name'].lower())
        return self.render(request, 'checkin/kiosk_class.html', session=session, label=rules.session_label(session),
                           people=people)


class KioskPinView(KioskMixin, View):
    def _member(self, session, member_pk):
        member = next((m for m in rules.expected(session) if m.pk == member_pk), None) if session else None
        if member is None:
            raise Http404
        return member

    def get(self, request, token, session_pk, member_pk):
        session = self._session(session_pk)
        member = self._member(session, member_pk)
        return self.render(request, 'checkin/kiosk_pin.html', session=session, member=member,
                           name=rules.short_name(member), label=rules.session_label(session))

    def post(self, request, token, session_pk, member_pk):
        session = self._session(session_pk)
        member = self._member(session, member_pk)
        result = rules.check_in_by_pin(member, request.POST.get('pin', ''), session)
        if result.outcome == rules.CheckInResult.BAD_PIN:
            return self.render(request, 'checkin/kiosk_pin.html', session=session, member=member,
                               name=rules.short_name(member), label=rules.session_label(session), error=result.message)
        return self.render(request, 'checkin/kiosk_result.html', result=result)


class KioskScanView(KioskMixin, View):
    """A QR code read by the kiosk's camera: checks them straight in."""

    def post(self, request, token):
        result = rules.check_in_by_code(self.org, request.POST.get('code', ''))
        return JsonResponse(result.as_json())
