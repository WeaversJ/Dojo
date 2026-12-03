import secrets

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


def kiosk_token():
    return secrets.token_urlsafe(24)


class Kiosk(models.Model):
    """
    A tablet or computer at the club where members check themselves in. Its link (/kiosk/<token>/)
    needs no staff sign-in and can only check members in; staff remove it to stop it working.
    """
    organisation = models.ForeignKey('organisations.Organisation', on_delete=models.CASCADE, related_name='kiosks')
    name = models.CharField(max_length=80, help_text='Where it is, e.g. "Front desk tablet".')
    token = models.CharField(max_length=64, unique=True, default=kiosk_token)
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return f'{self.organisation} — {self.name}'
