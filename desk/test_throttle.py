"""KI-02: sign-in throttling through the real login view."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import throttle
from .models import SignInThrottle


class SignInThrottleTests(TestCase):
    def setUp(self):
        self.password = "correct-horse-battery-9"
        get_user_model().objects.create_user("worker", password=self.password)

    def attempt(self, username="worker", password="wrong", address="127.0.0.1"):
        return self.client.post(reverse("login"), {"username": username, "password": password},
                                REMOTE_ADDR=address)

    def test_fifth_failure_locks_even_the_correct_password_for_that_address(self):
        for _ in range(throttle.PAIR_LIMIT):
            self.assertContains(self.attempt(), "Sign-in failed", status_code=200)
        locked = self.attempt(password=self.password)
        self.assertContains(locked, "Too many sign-in attempts", status_code=200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_lock_is_per_address_so_a_colleague_cannot_lock_you_out_elsewhere(self):
        for _ in range(throttle.PAIR_LIMIT):
            self.attempt(address="10.0.0.9")
        response = self.attempt(password=self.password, address="127.0.0.1")
        self.assertEqual(response.status_code, 302)

    def test_unknown_usernames_get_identical_feedback_and_are_throttled(self):
        for _ in range(throttle.PAIR_LIMIT):
            self.assertContains(self.attempt(username="nobody"), "Sign-in failed")
        self.assertContains(self.attempt(username="nobody"), "Too many sign-in attempts")

    def test_address_limit_covers_many_usernames(self):
        for n in range(throttle.ADDRESS_LIMIT):
            self.attempt(username=f"guess-{n}")
        self.assertContains(self.attempt(password=self.password), "Too many sign-in attempts")

    def test_lock_expires_and_success_resets_the_counter(self):
        for _ in range(throttle.PAIR_LIMIT):
            self.attempt()
        SignInThrottle.objects.update(locked_until=timezone.now() - timedelta(seconds=1),
                                      window_start=timezone.now() - throttle.WINDOW - timedelta(seconds=1))
        self.assertEqual(self.attempt(password=self.password).status_code, 302)
        pair = SignInThrottle.objects.get(key=throttle.keys("worker", "127.0.0.1")["pair"])
        self.assertEqual((pair.failures, pair.locked_until), (0, None))

    def test_counters_store_no_usernames_or_passwords(self):
        self.attempt(username="Visible-Name", password="Visible-Secret")
        stored = str(list(SignInThrottle.objects.values()))
        self.assertNotIn("Visible", stored)
