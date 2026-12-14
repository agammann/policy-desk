"""Check the default extract and its supporting page with the bundled PDF."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main


class AnswerTest(unittest.TestCase):
    def test_wrapped_restriction_is_preserved(self):
        text = "Employees must not use\nPersonal devices for work."
        docs = [{"id": "sample", "name": "devices.pdf", "chunks": [{"page": 2, "text": text}]}]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            result = main.ask(main.Question(question="Can I use personal devices for work?"))
        self.assertEqual(result["answer"], "Employees must not use Personal devices for work. [1]")
        self.assertEqual(result["citations"][0]["page"], 2)

    def test_leave_answer_and_source(self):
        sample = main.BASE.parent / "sample_data" / "employee-leave-policy.pdf"
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            main, DATA=Path(tmp), INDEX=Path(tmp) / "index.json"
        ), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            upload = client.post("/api/documents", files={"files": (sample.name, sample.read_bytes())})
            self.assertFalse(upload.json()["errors"])
            question = "How many annual leave days do full-time employees receive?"
            result = client.post("/api/ask", json={"question": question}).json()
            self.assertEqual(result["mode"], "extractive")
            self.assertEqual(result["answer"],
                             "Full-time employees receive 20 days of paid annual leave each calendar year. [1]")
            source = result["citations"][0]
            self.assertEqual((source["id"], source["document_name"], source["page"]), (1, sample.name, 1))
            self.assertIn("prorated", source["text"])
