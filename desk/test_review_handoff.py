from django.core.exceptions import ValidationError
from django.test import TestCase

from . import services
from .models import Audit
from .test_services import DomainSetup


class ReviewHandoffTests(DomainSetup, TestCase):
    def test_operator_gets_actionable_fixed_instruction_with_private_note_excluded(self):
        item, revision = self.draft()
        services.submit(self.operator, self.w, item.pk, revision.number)
        with self.assertRaises(ValidationError):
            services.review(self.reviewer, self.w, item.pk, revision.number, False,
                            "private background", correction="unclassified text")
        services.review(self.reviewer, self.w, item.pk, revision.number, False,
                        "private background", correction="Check the drawing reference and revision.")
        history = services.detail(self.operator, self.w, item.pk)["history"]
        self.assertEqual(history[0]["correction"], "Check the drawing reference and revision.")
        self.assertNotIn("private background", str(history))

    def test_successful_download_records_the_actual_revision(self):
        item, revision = self.release()
        output = services.publish(self.publisher, self.w, item.pk, revision.number)
        services.download(self.publisher, self.w, output.pk)
        event = Audit.objects.get(kind="downloaded")
        self.assertEqual((event.item_id, event.number, event.actor_id), (item.pk, revision.number, self.publisher.pk))

