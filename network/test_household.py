"""People on a Dojo account (a parent's children): My details, applying for several at once, approval and syncing."""
import io
import re
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from members.family import family_members
from members.models import Guardian, Member, MemberApplication
from network.models import AccountPerson
from organisations.models import OrganisationMember

from .tests import NetworkTestBase

SIG = 'data:image/png;base64,AAAA'


class HouseholdTestBase(NetworkTestBase):
    def setUp(self):
        self.sign_up()   # Sam Smith, signed in
        self.account = self.account()   # the instance from here on

    def add_person(self, **data):
        return self.client.post(reverse('network_person_add'), {'first_name': 'Abby', 'surname': 'Smith',
                                                                'date_of_birth': '2015-03-02', **data})

    def staff_client(self, org):
        staff, created = User.objects.get_or_create(username=f'coach-{org.slug}')
        if created:
            OrganisationMember.objects.create(user=staff, organisation=org, role='org_admin')
        client = Client()
        client.force_login(staff)
        return client

    def approve(self, application, org=None):
        org = org or self.cardiff
        with mock.patch('documents.pdf_utils.stamp_signature_on_pdf', return_value=io.BytesIO(b'%PDF-1.4 signed')):
            self.staff_client(org).post(reverse('application_approve', kwargs={'org_slug': org.slug, 'pk': application.pk}))
        return Member.objects.get(organisation=org, name=application.name)

    def review_url(self, org=None):
        return reverse('network_join_review', kwargs={'slug': (org or self.cardiff).slug})


class PeopleInMyDetailsTests(HouseholdTestBase):
    def test_add_someone_then_switch_between_them(self):
        page = self.client.get(reverse('network_details')).content.decode()
        self.assertIn('Add someone', page)
        response = self.add_person(pronouns='she/her', medical_info='Asthma')
        abby = AccountPerson.objects.get()
        self.assertRedirects(response, reverse('network_person', kwargs={'pk': abby.pk}))
        self.assertEqual((abby.account, abby.name, str(abby.date_of_birth), abby.own_contact),
                         (self.account, 'Abby Smith', '2015-03-02', False))
        page = self.client.get(reverse('network_details')).content.decode()
        # The switcher: the account holder, then Abby.
        self.assertLess(page.index('Sam Smith'), page.index('Abby Smith'))
        self.assertIn(reverse('network_person', kwargs={'pk': abby.pk}), page)
        page = self.client.get(reverse('network_person', kwargs={'pk': abby.pk})).content.decode()
        self.assertIn("Abby's details", page)
        self.assertIn('aria-current="page" title="Abby Smith"', page)

    def test_a_first_name_is_needed(self):
        response = self.add_person(first_name='')
        self.assertContains(response, 'Enter their first name.')
        self.assertFalse(AccountPerson.objects.exists())

    def test_shared_contact_details_are_the_account_holders_unless_they_have_their_own(self):
        from network import people
        self.add_person(phone='07000 1')   # not their own: ignored
        abby = AccountPerson.objects.get()
        self.assertEqual(abby.phone, '')
        self.assertEqual(people.value(abby, 'phone'), self.account.phone)
        self.assertEqual(people.value(abby, 'email'), '')
        self.client.post(reverse('network_person', kwargs={'pk': abby.pk}),
                         {'first_name': 'Abby', 'surname': 'Smith', 'own_contact': '1', 'phone': '07000 2', 'email': 'abby@example.com'})
        abby.refresh_from_db()
        self.assertEqual((people.value(abby, 'phone'), people.value(abby, 'email')), ('07000 2', 'abby@example.com'))

    def test_only_the_account_holder_sees_their_people(self):
        self.add_person()
        abby = AccountPerson.objects.get()
        other = Client()
        other.post(reverse('network_signup'), {'first_name': 'Alex', 'surname': 'Jones', 'email': 'alex@example.com',
                                               'password': 'a-long-passphrase-2', 'password_confirm': 'a-long-passphrase-2',
                                               'date_of_birth': '1990-01-01', 'phone': '1', 'address_line1': '1 St',
                                               'city': 'C', 'postcode': 'CF1 1AA', 'emergency_contact_name': 'P',
                                               'emergency_contact_phone': '2'})
        self.assertEqual(other.get(reverse('network_person', kwargs={'pk': abby.pk})).status_code, 404)

    def test_remove_someone_keeps_their_club_record(self):
        self.add_person()
        abby = AccountPerson.objects.get()
        member = Member.objects.create(organisation=self.cardiff, name='Abby Smith', account=self.account,
                                       account_role=Member.AccountRole.DEPENDANT, account_person=abby)
        self.client.post(reverse('network_person', kwargs={'pk': abby.pk}), {'action': 'remove'})
        self.assertFalse(AccountPerson.objects.exists())
        member.refresh_from_db()
        self.assertIsNone(member.account_person)


class ApplyingForSeveralTests(HouseholdTestBase):
    def setUp(self):
        super().setUp()
        from documents.models import WaiverTemplate
        self.waiver = WaiverTemplate.objects.create(organisation=self.cardiff, name='Code of conduct',
                                                    file=SimpleUploadedFile('coc.pdf', b'%PDF-1.4'), is_required=True)
        self.add_person(medical_info='Asthma')
        self.add_person(first_name='Alice', date_of_birth='2017-06-01')
        self.abby, self.alice = AccountPerson.objects.order_by('pk')

    def send(self, who, **data):
        post = {'who': who, f'agree_{self.waiver.pk}': '1', 'signer_name': 'Sam Smith', 'signature_data': SIG}
        for key in who:
            person = None if key == 'me' else AccountPerson.objects.get(pk=key)
            post[f'a{key}-first_name'] = person.first_name if person else 'Sam'
            post[f'a{key}-surname'] = 'Smith'
            if person:   # as the review page fills it in
                post[f'a{key}-date_of_birth'] = person.date_of_birth.isoformat()
        post.update(data)
        return self.client.post(self.review_url(), post)

    def test_the_club_page_lists_everyone_and_offers_the_who_is_joining_popup(self):
        page = self.client.get(reverse('network_club', kwargs={'slug': self.cardiff.slug})).content.decode()
        self.assertIn('id="whoDialog"', page)
        for key in ('me', str(self.abby.pk), str(self.alice.pk)):
            self.assertIn(f'name="who" value="{key}"', page)
        # The join link (e.g. from the timetable's "Try a class") opens the pop-up on the club page.
        response = self.client.get(reverse('network_join', kwargs={'slug': self.cardiff.slug}) + '?class=7')
        self.assertRedirects(response, reverse('network_club', kwargs={'slug': self.cardiff.slug}) + '?apply=1&class=7#join',
                             fetch_redirect_response=False)

    def test_review_shows_each_chosen_persons_details_prefilled(self):
        page = self.client.get(self.review_url(), {'who': [self.abby.pk, self.alice.pk]}).content.decode()
        self.assertIn(f'name="a{self.abby.pk}-first_name"', page)
        self.assertIn(f'name="a{self.alice.pk}-first_name"', page)
        self.assertNotIn('name="ame-first_name"', page)
        self.assertIn('2015-03-02', page)   # Abby's date of birth
        self.assertIn('Asthma', page)
        self.assertIn('Parent or guardian', page)
        self.assertIn('Code of conduct', page)   # step 2

    def test_nobody_chosen_goes_back_to_the_club(self):
        response = self.client.get(self.review_url())
        self.assertRedirects(response, reverse('network_club', kwargs={'slug': self.cardiff.slug}) + '#join',
                             fetch_redirect_response=False)

    def test_one_signature_sends_an_application_for_each_person(self):
        response = self.send(['me', str(self.abby.pk), str(self.alice.pk)], **{f'a{self.abby.pk}-medical_info': 'Asthma, inhaler in bag'})
        self.assertContains(response, '3 applications received')
        apps = {a.name: a for a in MemberApplication.objects.all()}
        self.assertEqual(set(apps), {'Sam Smith', 'Abby Smith', 'Alice Smith'})
        self.assertTrue(apps['Sam Smith'].for_account_holder)
        self.assertEqual(apps['Abby Smith'].account_person, self.abby)
        self.assertEqual(apps['Abby Smith'].guardian_email, 'sam@example.com')
        self.assertEqual(apps['Sam Smith'].guardian_name, '')
        for app in apps.values():
            self.assertEqual((app.account, app.agreed_waivers, app.signer_name, app.signature_data),
                             (self.account, [self.waiver.pk], 'Sam Smith', SIG))
        self.abby.refresh_from_db()
        self.assertEqual(self.abby.medical_info, 'Asthma, inhaler in bag')   # kept in My details

    def test_a_problem_with_anyone_sends_nothing(self):
        response = self.send([str(self.abby.pk), str(self.alice.pk)], **{f'a{self.alice.pk}-first_name': ''})
        self.assertContains(response, 'Alice: First name is required.')
        self.assertFalse(MemberApplication.objects.exists())
        response = self.send([str(self.abby.pk)], signature_data='')
        self.assertContains(response, 'Please sign the document before submitting.')
        self.assertFalse(MemberApplication.objects.exists())

    def test_people_who_have_applied_cant_apply_again(self):
        self.send([str(self.abby.pk)])
        page = self.client.get(reverse('network_club', kwargs={'slug': self.cardiff.slug})).content.decode()
        self.assertIn(f'name="who" value="{self.abby.pk}" class="form-check-input" disabled', page)
        self.send([str(self.abby.pk), str(self.alice.pk)])
        self.assertEqual(MemberApplication.objects.filter(account_person=self.abby).count(), 1)
        self.assertEqual(MemberApplication.objects.filter(account_person=self.alice).count(), 1)

    def test_approving_links_the_account_as_a_family_and_edits_reach_the_club(self):
        self.send(['me', str(self.abby.pk), str(self.alice.pk)])
        apps = {a.name: a for a in MemberApplication.objects.all()}
        sam = self.approve(apps['Sam Smith'])
        abby = self.approve(apps['Abby Smith'])
        alice = self.approve(apps['Alice Smith'])
        self.assertEqual((abby.account_person, abby.account_role), (self.abby, Member.AccountRole.DEPENDANT))
        self.assertIsNone(sam.account_person)
        self.assertEqual({m.pk for m in family_members(alice)}, {sam.pk, abby.pk, alice.pk})
        self.assertTrue(Guardian.objects.filter(member=abby, account=self.account).exists())
        # Later edits in My details reach Abby's record at the club...
        self.client.post(reverse('network_person', kwargs={'pk': self.abby.pk}),
                         {'first_name': 'Abby', 'surname': 'Smith', 'date_of_birth': '2015-03-02', 'medical_info': 'None now'})
        abby.refresh_from_db()
        self.assertEqual(abby.medical_info, 'None now')
        # ...and so do the parent's contact details, which she shares.
        self.client.post(reverse('network_details'), {'first_name': 'Sam', 'surname': 'Smith', 'phone': '07999 111222',
                                                      'date_of_birth': '1990-05-01', 'address_line1': '1 Test St',
                                                      'city': 'Cardiff', 'postcode': 'CF10 1AA',
                                                      'emergency_contact_name': 'Pat Contact',
                                                      'emergency_contact_phone': '07700 900099'})
        abby.refresh_from_db()
        self.assertEqual(abby.phone, '07999 111222')

    def test_clubs_keep_the_name_and_date_of_birth_they_hold(self):
        self.send([str(self.abby.pk)])
        abby = self.approve(MemberApplication.objects.get())
        self.client.post(reverse('network_person', kwargs={'pk': self.abby.pk}),
                         {'first_name': 'Abigail', 'surname': 'Smith', 'date_of_birth': '2015-03-03'})
        abby.refresh_from_db()
        self.assertEqual((abby.first_name, str(abby.date_of_birth)), ('Abby', '2015-03-02'))


class SinglePersonAccountsTests(HouseholdTestBase):
    def test_without_people_on_the_account_joining_is_the_clubs_own_form(self):
        page = self.client.get(reverse('network_club', kwargs={'slug': self.cardiff.slug})).content.decode()
        self.assertNotIn('id="whoDialog"', page)
        response = self.client.get(reverse('network_join', kwargs={'slug': self.cardiff.slug}))
        self.assertRedirects(response, reverse('member_signup', kwargs={'org_slug': self.cardiff.slug}),
                             fetch_redirect_response=False)


class SpinOffTests(HouseholdTestBase):
    """A child moved off the parent's account onto their own."""

    def setUp(self):
        super().setUp()
        from datetime import date
        from network.models import FavouriteClub
        self.add_person(date_of_birth=date(date.today().year - 16, 1, 1).isoformat(), medical_info='Asthma')
        self.abby = AccountPerson.objects.get()
        self.url = reverse('network_person_spin_off', kwargs={'pk': self.abby.pk})
        # Abby and her parent are members at Cardiff, linked as a family; Abby has applied to Newport.
        self.sam_member = Member.objects.create(organisation=self.cardiff, name='Sam Smith', account=self.account,
                                                account_role=Member.AccountRole.HOLDER)
        self.abby_member = Member.objects.create(organisation=self.cardiff, name='Abby Smith', account=self.account,
                                                 account_role=Member.AccountRole.DEPENDANT, account_person=self.abby)
        Guardian.objects.create(member=self.abby_member, name='Sam Smith', email='sam@example.com', account=self.account)
        from members.family import link
        link(self.sam_member, self.abby_member)
        self.application = MemberApplication.objects.create(organisation=self.newport, name='Abby Smith', first_name='Abby',
                                                            account=self.account, account_person=self.abby,
                                                            for_account_holder=False)
        for org in (self.cardiff, self.newport, self.london):
            FavouriteClub.objects.create(account=self.account, organisation=org)

    def test_the_button_is_at_the_bottom_of_their_details(self):
        page = self.client.get(reverse('network_person', kwargs={'pk': self.abby.pk})).content.decode()
        self.assertIn('Move to their own account', page)
        self.assertGreater(page.index('Move to their own account'), page.index("Save Abby's details"))
        page = self.client.get(self.url).content.decode()
        self.assertIn('Cardiff Judo', page)
        self.assertIn('Newport BJJ', page)
        # A last warning before it goes ahead, once the email and tick box are filled in.
        self.assertIn('data-confirm="Create Abby\'s own account? This can\'t be undone.', page)
        self.assertIn('data-confirm-button="Yes, create Abby\'s account"', page)

    def test_moving_them_takes_memberships_applications_and_favourites_and_keeps_the_family(self):
        from django.core import mail
        response = self.client.post(self.url, {'email': 'abby@example.com', 'confirm': '1'})
        self.assertRedirects(response, reverse('network_details'), fetch_redirect_response=False)
        self.assertFalse(AccountPerson.objects.exists())
        abby = self.account_cls().objects.get(user__email='abby@example.com')
        self.assertEqual((abby.name, abby.medical_info, abby.phone), ('Abby Smith', 'Asthma', self.account.phone))
        self.abby_member.refresh_from_db()
        self.assertEqual((self.abby_member.account, self.abby_member.account_role, self.abby_member.account_person),
                         (abby, Member.AccountRole.HOLDER, None))
        self.application.refresh_from_db()
        self.assertEqual((self.application.account, self.application.for_account_holder), (abby, True))
        # Still a family at the club, with the parent as guardian.
        self.assertEqual({m.pk for m in family_members(self.abby_member)}, {self.sam_member.pk, self.abby_member.pk})
        self.assertTrue(Guardian.objects.filter(member=self.abby_member, account=self.account).exists())
        # Favourites copied; the parent keeps those for clubs they're still connected to (Cardiff) or not Abby's (London).
        self.assertEqual(set(abby.favourites.values_list('organisation__name', flat=True)),
                         {'Cardiff Judo', 'Newport BJJ', 'London Karate'})
        self.assertEqual(set(self.account.favourites.values_list('organisation__name', flat=True)),
                         {'Cardiff Judo', 'London Karate'})
        # The parent's My clubs no longer has Abby's membership; she's emailed a link to set her password.
        self.assertEqual(list(self.account.memberships.all()), [self.sam_member])
        self.assertEqual(mail.outbox[-1].to, ['abby@example.com'])
        link = re.search(r'https?://\S+/account/password-reset/\S+/', mail.outbox[-1].body).group(0)
        path = link.split('://', 1)[1].split('/', 1)[1]
        client = Client()
        response = client.get('/' + path, follow=True)
        client.post(response.redirect_chain[-1][0], {'new_password1': 'a-new-passphrase-9', 'new_password2': 'a-new-passphrase-9'})
        abby.refresh_from_db()
        self.assertTrue(abby.is_verified)
        self.assertTrue(client.login(username='abby@example.com', password='a-new-passphrase-9'))

    def test_they_need_their_own_unused_email_and_to_be_old_enough(self):
        for email, error in (('sam@example.com', "That&#x27;s your email."), ('', 'Enter the email address'),
                             ('not-an-email', 'Enter a valid email address.')):
            self.assertContains(self.client.post(self.url, {'email': email, 'confirm': '1'}), error)
        self.assertContains(self.client.post(self.url, {'email': 'abby@example.com'}), 'Tick to confirm')
        from datetime import date
        self.abby.date_of_birth = date(date.today().year - 10, 1, 1)
        self.abby.save()
        self.assertContains(self.client.post(self.url, {'email': 'abby@example.com', 'confirm': '1'}), 'needs to be 13 or over')
        self.assertTrue(AccountPerson.objects.exists())
        self.abby_member.refresh_from_db()
        self.assertEqual(self.abby_member.account_person, self.abby)

    def test_only_the_parent_can_move_them(self):
        other = Client()
        other.force_login(User.objects.create_user('someone@example.com', email='someone@example.com'))
        self.assertEqual(other.post(self.url, {'email': 'abby@example.com', 'confirm': '1'}).status_code, 404)

    @staticmethod
    def account_cls():
        from network.models import MemberAccount
        return MemberAccount
