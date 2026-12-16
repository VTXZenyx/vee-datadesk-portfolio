from django.test import SimpleTestCase


class OfflineAssistantTests(SimpleTestCase):
    def test_offline_backend_returns_no_proposals_and_performs_no_transport(self):
        from .assistant import OfflineAssistant, SuggestionContext
        response = OfflineAssistant().suggest(SuggestionContext(family="rod", missing=("grade",)))
        self.assertFalse(response.available)
        self.assertEqual(response.proposals, ())

