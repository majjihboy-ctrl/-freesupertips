"""Blocked accounts stay blocked, and a VIP code works once."""
import re
import smtplib
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import Profile, VIPCode


class BlockedAccountTests(TestCase):
    def setUp(self):
        cache.clear()      # rate limits

    def _user(self, name, **kw):
        return User.objects.create_user(name, f"{name}@example.com", "Sup3r-pass", is_active=False, **kw)

    def _resend(self, email):
        return self.client.post(reverse("resend_verification"), {"email": email})

    def test_new_signup_can_still_ask_for_a_link_and_confirm(self):
        user = self._user("fresh")
        self._resend("FRESH@example.com")
        self.client.get(re.search(r"http://testserver(\S+)", mail.outbox[0].body).group(1))
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertIsNotNone(user.last_login)

    def test_blocked_user_gets_no_link_and_the_same_reply(self):
        self._user("blocked", last_login=timezone.now())
        self.assertRedirects(self._resend("blocked@example.com"), reverse("check_email"))
        self.assertRedirects(self._resend("nobody@example.com"), reverse("check_email"))
        self.assertEqual(mail.outbox, [])

    def test_blocked_user_cannot_use_a_valid_link(self):
        user = self._user("blocked", last_login=timezone.now())
        self.client.get(reverse("verify_email", args=[
            urlsafe_base64_encode(force_bytes(user.pk)), default_token_generator.make_token(user)]))
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_two_signups_with_one_email_do_not_crash(self):
        for name in ("a", "b"):
            User.objects.create_user(name, "same@example.com", "Sup3r-pass", is_active=False)
        self.assertEqual(self._resend("same@example.com").status_code, 302)


class EmailDownTests(TestCase):
    """The mail server refuses our login or cannot be reached."""
    FORM = {"username": "newfan", "email": "newfan@example.com", "password1": "Sup3r-pass", "password2": "Sup3r-pass"}

    def setUp(self):
        cache.clear()
        logger = mock.patch("predictions.views.logger")
        self.logger = logger.start()
        self.addCleanup(logger.stop)

    def _down(self, error):
        return mock.patch("predictions.views.send_mail", side_effect=error)

    def test_signup_explains_and_can_be_repeated(self):
        for error in (smtplib.SMTPAuthenticationError(535, b"no"), TimeoutError()):
            with self._down(error):
                response = self.client.post(reverse("register"), self.FORM)
            self.assertContains(response, "send the confirmation email", status_code=503)
            self.assertFalse(User.objects.exists())
        self.assertEqual(self.logger.exception.call_count, 2)
        self.assertRedirects(self.client.post(reverse("register"), self.FORM), reverse("check_email"))
        self.assertEqual(len(mail.outbox), 1)

    def test_resend_says_it_failed(self):
        User.objects.create_user("p", "p@example.com", "Sup3r-pass", is_active=False)
        with self._down(smtplib.SMTPAuthenticationError(535, b"no")):
            response = self.client.post(reverse("resend_verification"), {"email": "p@example.com"}, follow=True)
        self.assertContains(response, "send the email. Please try again later")
        self.assertNotContains(response, "a new link has been sent")

    def test_opening_the_form_does_not_use_up_attempts(self):
        for _ in range(8):
            self.assertEqual(self.client.get(reverse("register")).status_code, 200)


@skipUnless(connection.vendor == "postgresql", "needs a database with real concurrent writes")
class VIPCodeRaceTests(TransactionTestCase):
    """Run with DATABASE_URL pointing at PostgreSQL, as in production."""

    def setUp(self):
        cache.clear()

    def _redeem_together(self, pairs):
        gate = threading.Barrier(len(pairs))

        def go(user, code):
            client = Client()
            client.force_login(user)
            gate.wait()
            client.post(reverse("redeem_vip_code"), {"code": code})
            connection.close()

        threads = [threading.Thread(target=go, args=pair) for pair in pairs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def test_one_code_gives_vip_to_one_user(self):
        users = [User.objects.create_user(f"u{i}", password="pw") for i in range(8)]
        code = VIPCode.objects.create(duration_days=30)
        self._redeem_together([(u, code.code) for u in users])
        self.assertEqual(Profile.objects.filter(is_vip=True).count(), 1)
        code.refresh_from_db()
        self.assertTrue(code.used_by.profile.is_vip)

    def test_two_codes_at_once_both_add_their_days(self):
        user = User.objects.create_user("u", password="pw")
        codes = [VIPCode.objects.create(duration_days=10) for _ in range(4)]
        self._redeem_together([(user, c.code) for c in codes])
        left = Profile.objects.get(user=user).vip_expires_at - timezone.now()
        self.assertGreater(left, timedelta(days=39))
