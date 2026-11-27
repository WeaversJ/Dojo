"""
Moving someone off a parent's Dojo account onto their own: for a child who's grown up.

Their club memberships (with each club's plans, bookings and grades, which live on those records)
and any applications move to the new account, as its account holder's own. The parent stays their
parent or guardian at each club, and the clubs keep them linked as a family. Favourite clubs are
copied across; the parent keeps theirs, except for clubs only this person was connected to.

The new account gets a random password; an email to them has a link to choose their own (which
also confirms the address).
"""
import secrets
from datetime import date

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from . import accounts, people
from .models import FavouriteClub

# Their own account must be for someone old enough to have one (UK GDPR's age for online services).
MIN_AGE = 13


def age(person, today=None):
    if not person.date_of_birth:
        return None
    today = today or date.today()
    dob = person.date_of_birth
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def what_moves(person):
    """What goes with them: {'memberships': [Member], 'applications': [MemberApplication], 'clubs': {Organisation}}."""
    from members.models import MemberApplication
    memberships = list(person.memberships.filter(is_active=True).select_related('organisation', 'billing_policy'))
    applications = list(person.applications.filter(status=MemberApplication.Status.PENDING).select_related('organisation'))
    return {'memberships': memberships, 'applications': applications,
            'clubs': {m.organisation for m in memberships} | {a.organisation for a in applications}}


def problems(person, email):
    """Why they can't have their own account with this email yet (empty: they can)."""
    errors = []
    years = age(person)
    if years is not None and years < MIN_AGE:
        errors.append(f'{person.first_name} needs to be {MIN_AGE} or over to have their own Dojo account.')
    email = accounts.normalise_email(email)
    if not email:
        errors.append(f'Enter the email address {person.first_name} will sign in with.')
    else:
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        try:
            validate_email(email)
        except ValidationError:
            errors.append('Enter a valid email address.')
        else:
            if email == accounts.normalise_email(person.account.email):
                errors.append(f'That\'s your email. {person.first_name} needs their own to sign in with.')
            elif accounts.email_taken(email):
                errors.append('That email already has a Dojo account. Use a different one, or ask them to apply '
                              'from that account.')
    return errors


def spin_off(person, email):
    """
    Give `person` their own account with `email`, moving their memberships and applications to it.
    Returns the new account. The AccountPerson is removed from the parent's account.
    """
    from members.models import Member, MemberApplication
    parent = person.account
    moving = what_moves(person)
    with transaction.atomic():
        account = accounts.create_account(person.name, email, secrets.token_urlsafe(32),
                                          first_name=person.first_name, surname=person.surname)
        # Their details, as clubs see them: their contact details are the parent's unless they had their own.
        for field in people.PERSONAL + people.CONTACT:
            setattr(account, field, people.value(person, field) or (None if field == 'date_of_birth' else ''))
        account.save()

        # Their club records, active or not, become the new account holder's own. Guardian rows (the parent)
        # and the clubs' family links are left as they are.
        Member.objects.filter(account_person=person).update(
            account=account, account_role=Member.AccountRole.HOLDER, account_person=None)
        MemberApplication.objects.filter(account_person=person).update(
            account=account, for_account_holder=True, account_person=None)

        # Favourite clubs: copied across. The parent's favourites of this person's clubs go, unless they or
        # someone else on their account still trains there or has applied.
        for favourite in parent.favourites.all():
            FavouriteClub.objects.get_or_create(account=account, organisation=favourite.organisation)
        for org in moving['clubs']:
            FavouriteClub.objects.get_or_create(account=account, organisation=org)
        still_there = (set(parent.memberships.filter(is_active=True).values_list('organisation_id', flat=True))
                       | set(parent.applications.filter(status=MemberApplication.Status.PENDING)
                             .values_list('organisation_id', flat=True)))
        parent.favourites.filter(organisation__in=[o.pk for o in moving['clubs'] if o.pk not in still_there]).delete()

        person.delete()
    return account


def invite_link(account):
    uid = urlsafe_base64_encode(force_bytes(account.user.pk))
    token = default_token_generator.make_token(account.user)
    return settings.SITE_URL.rstrip('/') + reverse('network_password_reset_confirm', kwargs={'uidb64': uid, 'token': token})


def send_invite(account, parent):
    """Email the new account holder a link to choose their password."""
    context = {'account': account, 'parent': parent, 'link': invite_link(account),
               'clubs': sorted(m.organisation.name for m in account.memberships.filter(is_active=True).select_related('organisation'))}
    send_mail(
        'Your own Dojo account',
        render_to_string('network/emails/spin_off.txt', context),
        None, [account.email],
        html_message=render_to_string('network/emails/spin_off.html', context),
    )
