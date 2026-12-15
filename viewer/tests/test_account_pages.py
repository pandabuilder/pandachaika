from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import Profile
from viewer.models.user import COVER_VIEW_DEFAULT_PER_PAGE, COVER_VIEW_MAX_PER_PAGE


class ChangePasswordViewTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="password_user", password="old-Passw0rd!x")

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.user)
        self.url = reverse("viewer:change-password")

    def test_requires_login(self):
        response = Client().get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_renders_three_hidden_fields(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        for name in ("old_password", "new_password1", "new_password2"):
            self.assertContains(response, f'name="{name}"')
        self.assertEqual(response.content.decode().count('type="password"'), 3)

    def test_wrong_old_password_shows_error_and_keeps_password(self):
        response = self.client.post(
            self.url, {"old_password": "nope", "new_password1": "n3w-Passw0rd!y", "new_password2": "n3w-Passw0rd!y"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is-invalid")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-Passw0rd!x"))

    def test_success_changes_password_and_keeps_session(self):
        response = self.client.post(
            self.url,
            {"old_password": "old-Passw0rd!x", "new_password1": "n3w-Passw0rd!y", "new_password2": "n3w-Passw0rd!y"},
        )
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("n3w-Passw0rd!y"))
        self.assertEqual(self.client.get(self.url).status_code, 200)


class ProfileFormTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="profile_user", password="password123")

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.user)
        self.url = reverse("viewer:change-profile")

    def test_saves_email(self):
        response = self.client.post(self.url, {"email": "me@example.com"})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "me@example.com")
        self.assertTrue(Profile.objects.filter(user=self.user).exists())

    def test_links_to_the_notification_channels(self):
        response = self.client.get(self.url)
        self.assertContains(response, reverse("viewer:notification-settings"))

    def test_private_archive_notification_is_shown_disabled_and_not_saved(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, 'name="notify_new_private_archive"')
        self.assertContains(response, 'id="notify-private-archive" disabled')

        self.client.post(self.url, {"email": "me@example.com", "notify_new_private_archive": "on"})
        self.assertFalse(Profile.objects.get(user=self.user).notify_new_private_archive)


class CoverViewPerPageTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="cover_user", password="password123")

    def setUp(self):
        self.client = Client()
        self.search_url = reverse("viewer:archive-search") + "?view=cover"

    def per_page(self) -> int:
        response = self.client.get(self.search_url)
        self.assertEqual(response.status_code, 200)
        return response.context["results"].paginator.per_page

    def test_anonymous_users_get_the_default(self):
        self.assertEqual(self.per_page(), COVER_VIEW_DEFAULT_PER_PAGE)

    def test_users_without_a_value_get_the_default(self):
        self.client.force_login(self.user)
        self.assertEqual(self.per_page(), COVER_VIEW_DEFAULT_PER_PAGE)

    def test_users_get_their_own_value(self):
        Profile.objects.filter(user=self.user).update(cover_view_per_page=84)
        self.client.force_login(self.user)
        self.assertEqual(self.per_page(), 84)

    def test_other_views_keep_their_page_size(self):
        Profile.objects.filter(user=self.user).update(cover_view_per_page=84)
        self.client.force_login(self.user)
        response = self.client.get(reverse("viewer:archive-search") + "?view=extended")
        self.assertEqual(response.context["results"].paginator.per_page, 24)

    def test_profile_form_saves_and_clears_the_value(self):
        self.client.force_login(self.user)
        url = reverse("viewer:change-profile")
        self.client.post(url, {"email": "", "cover_view_per_page": "84"})
        self.assertEqual(Profile.objects.get(user=self.user).cover_view_per_page, 84)
        self.client.post(url, {"email": "", "cover_view_per_page": ""})
        self.assertIsNone(Profile.objects.get(user=self.user).cover_view_per_page)

    def test_profile_form_rejects_values_over_the_maximum(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("viewer:change-profile"), {"email": "", "cover_view_per_page": str(COVER_VIEW_MAX_PER_PAGE + 1)}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(Profile.objects.get(user=self.user).cover_view_per_page)
