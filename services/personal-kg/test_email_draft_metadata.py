import json
import unittest
from unittest.mock import MagicMock

from graph_store import GraphStore
from models import EmailDraft


class EmailDraftMetadataTest(unittest.TestCase):
    def setUp(self):
        self.store = GraphStore()
        self.store.driver = MagicMock()
        self.session = self.store.driver.session.return_value.__enter__.return_value

    def test_workflow_metadata_round_trips_through_neo4j_properties(self):
        metadata = {
            "context_applied": True,
            "source_workflow": "email-respond-with-approval",
        }
        draft = EmailDraft(
            id="draft_test", to_email="test@example.com", subject="Test",
            body="Draft only", metadata=metadata,
        )
        node = {}

        def run(query, **params):
            if "CREATE (d:EmailDraft" in query or "SET d.metadata" in query:
                value = params["metadata"]
                self.assertIsInstance(value, str, "Neo4j cannot store a map property")
                node.update(id=draft.id, metadata=value)
            result = MagicMock()
            result.single.return_value = {"d": dict(node)}
            result.__iter__.return_value = iter([{"d": dict(node)}])
            return result

        self.session.run.side_effect = run
        created = self.store.create_email_draft(draft)
        self.assertEqual(created.metadata, metadata)
        self.assertEqual(json.loads(node["metadata"]), metadata)
        self.assertEqual(self.store.get_email_draft(draft.id)["metadata"], metadata)
        self.assertEqual(self.store.list_email_drafts()[0]["metadata"], metadata)

        updated_metadata = {**metadata, "review": {"labels": ["checked"]}}
        updated = self.store.update_email_draft(draft.id, {"metadata": updated_metadata})
        self.assertEqual(json.loads(node["metadata"]), updated_metadata)
        self.assertEqual(updated["metadata"], updated_metadata)

    def test_legacy_plain_string_and_missing_metadata_read_as_empty_objects(self):
        for node in (
            {"id": "draft_test", "metadata": "legacy text"},
            {"id": "draft_test", "metadata": '"legacy JSON string"'},
            {"id": "draft_test"},
        ):
            with self.subTest(node=node):
                self.session.run.return_value.single.return_value = {"d": node}
                self.assertEqual(self.store.get_email_draft("draft_test")["metadata"], {})
