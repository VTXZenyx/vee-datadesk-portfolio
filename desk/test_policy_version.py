from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import TestCase

from . import services
from .test_services import DomainSetup


class PolicyChangeTests(DomainSetup, TestCase):
    def test_old_approval_stops_authorizing_disclosure_and_reuse(self):
        item, revision = self.release()
        release = services.publish(self.publisher, self.w, item.pk, revision.number)
        for setting in ("SCHEMA", "PROFILE"):
            with self.subTest(setting=setting), patch.object(services, setting, "policy-replaced"):
                self.assertEqual(services.search(self.publisher, self.w, item.material_id), [])
                with self.assertRaises(Http404):
                    services.detail(self.publisher, self.w, item.pk)
                with self.assertRaises(ValidationError):
                    services.create(self.operator, self.w, "NEW", "rod", item.pk, revision.number)
                with self.assertRaises((PermissionDenied, Http404)):
                    services.download(self.publisher, self.w, release.pk)

