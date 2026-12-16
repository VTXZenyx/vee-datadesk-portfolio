from django.db import DatabaseError, transaction
from django.test import TestCase
from django.urls import reverse

from .models import Approval, Revision
from .test_services import DomainSetup


class HistoricalReleaseTests(DomainSetup, TestCase):
    def test_database_preserves_released_evidence_and_approval(self):
        item, revision = self.release()
        approval = Approval.objects.get(revision=revision)
        for update in (
            lambda: Revision.objects.filter(pk=revision.pk).update(facts={"grade": "changed"}),
            lambda: Approval.objects.filter(pk=approval.pk).update(profile_version="unreviewed"),
            lambda: Approval.objects.filter(pk=approval.pk).delete(),
        ):
            with self.assertRaises(DatabaseError), transaction.atomic():
                update()
        self.assertEqual(Revision.objects.get(pk=revision.pk).facts["grade"], "Q")
        self.assertTrue(Approval.objects.filter(pk=approval.pk).exists())

    def test_authorized_old_version_is_read_only_and_scoped(self):
        from .services import save
        from .models import Membership
        item, released = self.release()
        later = save(self.operator, self.w, item.pk, released.number, {"grade": "Updated"}, True)
        url = reverse("released_snapshot", args=[self.w, item.pk, released.number])
        self.client.force_login(self.publisher)
        response = self.client.get(url)
        self.assertContains(response, "Q")
        self.assertNotContains(response, "Updated")
        self.assertNotContains(response, "SECRET-ALBATROSS")
        self.assertNotContains(response, "DEMO-PRIVATE")
        self.assertEqual(self.client.get(reverse("released_snapshot", args=[self.w, item.pk, later.number])).status_code, 404)
        self.assertEqual(self.client.post(url, {}).status_code, 405)
        Membership.objects.create(user=self.publisher, workspace_id=self.other, role="publisher")
        self.assertEqual(self.client.get(reverse("released_snapshot", args=[self.other, item.pk, released.number])).status_code, 404)

