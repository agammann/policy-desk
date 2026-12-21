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

    def test_qualifications_in_single_part_answers(self):
        cases = (
            ("How early should I submit a permit request?",
             "Submit permit requests two weeks in advance.",
             "A supervisor must approve the request before installation."),
            ("How many shifts per week may staff swap?",
             "Staff may swap two shifts per week.",
             "Teams handling emergencies may have different schedules."),
            ("What approval is needed for field visits?",
             "Field visits need written approval.",
             "Approval depends on a safety review."),
            ("What is the daily rental limit?",
             "The daily rental limit is $90.",
             "Supervisors may approve a higher rate for accessible rentals."),
            ("Who pays for replacement tools?",
             "Replacement tools are paid for by the technician.",
             "Reimbursement is capped at the original purchase price."),
        )
        for question, rule, condition in cases:
            text = f"{rule} {condition}"
            docs = [{"id": "a", "name": "rules.pdf", "chunks": [{"page": 3, "text": text}]}]
            with self.subTest(question=question), patch.object(main, "load", return_value=docs), patch.dict(
                main.os.environ, OLLAMA_MODEL=""
            ):
                result = main.ask(main.Question(question=question))
                self.assertEqual(result["answer"], f"{text} [1]")
                self.assertEqual(result["citations"][0]["text"], text)
                self.assertEqual(result["citations"][0]["page"], 3)

    def test_unrelated_neighbors_stay_in_sources(self):
        question = "How much study leave do full-time employees receive?"
        rule = "Full-time employees receive six days of paid study leave."
        for neighbor in (
            "Sick leave is prorated for new hires.",
            "Part-time employees must apply for study leave in writing.",
            "Employees must return their badges within six days.",
            "Equipment\nThis is subject to inspection.",
            "Study leave is described in the handbook.",
            "Study leave is limited to",
        ):
            text = f"{rule} {neighbor}"
            docs = [{"id": "a", "name": "rules.pdf", "chunks": [{"page": 1, "text": text}]}]
            with self.subTest(neighbor=neighbor), patch.object(main, "load", return_value=docs), patch.dict(
                main.os.environ, OLLAMA_MODEL=""
            ):
                result = main.ask(main.Question(question=question))
                self.assertEqual(result["answer"], f"{rule} [1]")
                self.assertEqual(result["citations"][0]["text"], text)

    def test_shared_policy_terms_do_not_link_different_rules(self):
        for rule, neighbor in (
            ("Parking reimbursement is $70.", "Tuition reimbursement is limited to $200."),
            ("Submit relocation requests online.", "Parking requests require a permit."),
            ("Drivers need approval.", "Equipment approval depends on a safety check."),
            ("Badges expire after 30 days.", "Drivers have different schedules."),
        ):
            with self.subTest(neighbor=neighbor):
                self.assertFalse(main.qualifies(rule, neighbor))

    def test_two_part_answers_use_only_relevant_neighbors(self):
        question = "What is the meal limit and is alcohol covered?"
        limit = "Meals are limited to $40."
        exclusion = "Alcohol is not reimbursable."
        other = "Hotel stays are covered."
        for text, expected in (
            (f"{limit} {exclusion}", f"{limit} {exclusion}"),
            (f"{exclusion} {limit}", f"{exclusion} {limit}"),
            (f"{limit} {other}", limit),
            (f"{other} {exclusion}", exclusion),
        ):
            docs = [{"id": "a", "name": "travel.pdf", "chunks": [{"page": 2, "text": text}]}]
            with self.subTest(text=text), patch.object(main, "load", return_value=docs), patch.dict(
                main.os.environ, OLLAMA_MODEL=""
            ):
                result = main.ask(main.Question(question=question))
                self.assertEqual(result["answer"], f"{expected} [1]")
                self.assertEqual(result["citations"][0]["page"], 2)

    def test_receipt_deadline_matches_the_benefit(self):
        generic = "Submit receipts within 14 days of purchase."
        for lead, grant, other, deadline in (
            ("What is the meal limit", "The meal limit is $40.",
             "Taxi receipts are due within 10 days.", "Meal receipts are due within 30 days."),
            ("What is the home-office allowance", "The home-office allowance is $500.",
             "Travel receipts are due within 10 days.", "Home-office receipts are due within 30 days."),
            ("How much is the commuter reimbursement", "The commuter reimbursement is $80.",
             "Taxi receipts are due within 10 days.", "Submit receipts for commuter travel within 30 days."),
        ):
            question = f"{lead} and when are receipts due?"
            for text, expected in (
                (f"{grant} {other} {deadline}", f"{grant} {deadline}"),
                (f"{deadline} {grant} {other}", f"{deadline} {grant}"),
                (f"{grant} {other}", grant),
                (f"{grant} {generic}", f"{grant} {generic}"),
                (f"{grant} {generic} {deadline}", f"{grant} {deadline}"),
                (f"{grant} Submit receipts for taxis within 10 days.", grant),
            ):
                docs = [{"id": "a", "name": "expenses.pdf", "chunks": [{"page": 2, "text": text}]}]
                with (
                    self.subTest(question=question, text=text),
                    patch.object(main, "load", return_value=docs),
                    patch.dict(main.os.environ, OLLAMA_MODEL=""),
                ):
                    result = main.ask(main.Question(question=question))
                    self.assertEqual(result["answer"], f"{expected} [1]")
                    self.assertEqual(result["citations"][0]["text"], expected)

    def test_two_part_leave_scope_and_inflection(self):
        question = "How many study leave days do interns get, and when must I use them?"
        grant = "Interns get three study leave days."
        for deadline in ("Days must be used by June.", "Study leave must be used by June."):
            with self.subTest(deadline=deadline):
                self.assertEqual(main.excerpt(question, f"{grant} {deadline}"), f"{grant} {deadline}")
        for other in ("Contractors must use their days by May.", "Sick leave must be used by May."):
            with self.subTest(other=other):
                self.assertEqual(main.excerpt(question, f"{grant} {other}"), grant)

    def test_prorated_entitlement(self):
        question = "What is the study leave allowance?"
        grant = "Seasonal employees receive 6 days of study leave per year."
        caveat = "Study leave is prorated for new hires."
        self.assertEqual(main.prorated_answer(question, grant, caveat),
                         f"6 days of study leave per year for seasonal employees. {caveat}")
        combined = f"{grant} {caveat}"
        self.assertEqual(main.excerpt("What is the study leave allowance and how is it prorated?", combined),
                         combined)
        for other in (
            "This is false:\nIt is not true that\n" + grant,
            "No employees receive 6 days of study leave per year.",
            "Seasonal employees do not receive 6 days of study leave per year.",
            "Seasonal employees receive 6 days of study leave only after probation.",
        ):
            with self.subTest(grant=other):
                self.assertIsNone(main.prorated_answer(question, other, caveat))
        self.assertIsNone(main.prorated_answer(question, grant, "Sick leave is prorated for new hires."))

    def test_unmentioned_leave_does_not_answer_with_a_different_benefit(self):
        from pypdf import PdfReader

        sample = main.SAMPLE
        docs = [{"id": "sample", "name": sample.name, "chunks": [
            {"page": page, "text": pdf_page.extract_text()}
            for page, pdf_page in enumerate(PdfReader(sample).pages, 1)
        ]}]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            for question in ("Does this policy cover parental leave?", "How much parental leave can I take?"):
                with self.subTest(question=question):
                    with patch.object(main, "generate") as generate:
                        related = client.post("/api/ask", json={"question": question}).json()
                    generate.assert_not_called()
                    self.assertIn("couldn't confirm parental leave", related["answer"])
                    self.assertIn("family-leave clause is related", related["answer"])
                    self.assertNotIn("12 weeks", related["answer"])
                    self.assertEqual(related["mode"], "extractive")
                    self.assertEqual(len(related["citations"]), 1)
                    self.assertEqual(related["citations"][0]["page"], 2)
                    self.assertIn("12 weeks of unpaid family leave", related["citations"][0]["text"])
            for question, amount in [
                ("Does this policy cover sick leave?", "8 paid sick days"),
                ("Does this policy cover family leave?", "12 weeks of unpaid family leave"),
            ]:
                with self.subTest(question=question):
                    answered = client.post("/api/ask", json={"question": question}).json()
                    self.assertIn(amount, answered["answer"])
                    self.assertEqual(answered["citations"][0]["page"], 2)

    def test_explicit_parental_leave_takes_priority_over_related_family_leave(self):
        docs = [{"id": "fictional", "name": "leave.pdf", "chunks": [
            {"page": 1, "text": "Eligible staff receive up to 12 weeks of unpaid family leave."},
            {"page": 2, "text": "Eligible staff receive two weeks of paid parental leave."},
            {"page": 3, "text": "Eligible staff receive eight days of paid sick leave."},
        ]}]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            question = main.Question(question="What does the policy say about parental leave?")
            result = main.ask(question)
            self.assertEqual(result["answer"], "Eligible staff receive two weeks of paid parental leave. [1]")
            self.assertEqual(result["citations"][0]["page"], 2)
            docs[0]["chunks"][1]["text"] = "Contractors are not eligible for parental leave."
            self.assertEqual(main.ask(question)["answer"], "Contractors are not eligible for parental leave. [1]")
            del docs[0]["chunks"][:2]
            result = main.ask(question)
            self.assertIn("couldn't find relevant evidence", result["answer"])
            self.assertEqual(result["citations"], [])

    def test_reimbursement_amount_comes_from_the_page_with_the_amount(self):
        docs = [{"id": "sample", "name": "commuter.pdf", "chunks": [
            {"page": 1, "text": "Fictional HR notebook. See page two for commuter reimbursement."},
            {"page": 2, "text": "Commuter reimbursement: eligible riders receive forty dollars per month."},
        ]}, {"id": "training", "name": "training.pdf", "chunks": [
            {"page": 1, "text": "Fictional training handbook. The workshop opens at eight on Tuesdays."},
        ]}]
        question = main.Question(question="How much is the commuter reimbursement?")
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            result = main.ask(question)
            self.assertEqual(result["answer"], "Commuter reimbursement: eligible riders receive forty dollars per month. [1]")
            self.assertEqual(result["citations"][0]["page"], 2)
            docs[0]["chunks"].pop()
            missing = main.ask(question)
            self.assertIn("couldn't find relevant evidence", missing["answer"])
            self.assertEqual(missing["citations"], [])

    def test_questions_require_evidence_of_the_asked_scope(self):
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            main, DATA=Path(tmp), INDEX=Path(tmp) / "index.json"
        ), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            bundled = sorted(main.SAMPLE.parent.glob("*.pdf"))
            upload = client.post("/api/documents", files=[
                ("files", (p.name, p.read_bytes(), "application/pdf")) for p in bundled
            ])
            self.assertFalse(upload.json()["errors"])
            for question in (
                "What is the daily lunch allowance?",
                "Can contractors work remotely?",
                "Can I roll over my sick leave?",
                "Can sick days be carried over?",
            ):
                with self.subTest(question=question):
                    result = client.post("/api/ask", json={"question": question}).json()
                    self.assertIn("couldn't find relevant evidence", result["answer"])
                    self.assertEqual(result["citations"], [])
            ambiguous = client.post("/api/ask", json={
                "question": "What is the deadline for submitting receipts?"
            }).json()
            self.assertIn("Which receipts", ambiguous["answer"])
            self.assertEqual(ambiguous["citations"], [])

    def test_receipt_deadline_paraphrases(self):
        for question in ("When do I need to submit receipts?",
                         "What is the deadline for submitting my receipts?"):
            with self.subTest(question=question):
                self.assertEqual(main.evidence_intent(question), ("receipt_deadline", ""))

    def test_explicit_scope_can_still_find_a_cited_answer(self):
        docs = [{"id": "fictional", "name": "expenses.pdf", "chunks": [
            {"page": 1, "text": "The equipment allowance is $500. Submit an itemized receipt for purchases over $25."},
            {"page": 2, "text": "The lunch allowance is $13 per person. Contractors may work remotely on Fridays."},
            {"page": 3, "text": "Employees may carry over 2 sick days. Submit equipment receipts within 14 days of purchase."},
        ]}]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            for question, expected, page in (
                ("What is the daily lunch allowance?", "The lunch allowance is $13 per person.", 2),
                ("Can contractors work remotely?", "Contractors may work remotely on Fridays.", 2),
                ("Can I roll over my sick leave?", "Employees may carry over 2 sick days.", 3),
                ("Can sick days be carried over?", "Employees may carry over 2 sick days.", 3),
                ("When do I need to submit my equipment receipts?",
                 "Submit equipment receipts within 14 days of purchase.", 3),
                ("What is the deadline for submitting equipment receipts?",
                 "Submit equipment receipts within 14 days of purchase.", 3),
            ):
                with self.subTest(question=question):
                    result = client.post("/api/ask", json={"question": question}).json()
                    self.assertEqual(result["answer"], f"{expected} [1]")
                    self.assertEqual(result["citations"][0]["page"], page)

    def test_lunch_denial_beats_unrelated_dinner_allowance_and_lunch_charge(self):
        docs = [
            {"id": "policy", "name": "expenses.pdf", "chunks": [
                {"page": 2, "text": "The company does not provide a lunch allowance."},
            ]},
            {"id": "poster", "name": "poster.pdf", "chunks": [
                {"page": 1, "text": "The $30 dinner allowance is separate from the $5 lunch charge."},
                {"page": 2, "text": "Ask about the lunch allowance before paying the $5 cafeteria charge."},
            ]},
        ]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            def ask(question):
                return client.post("/api/ask", json={"question": question}).json()
            lunch = ask("What is the daily lunch allowance?")
            self.assertEqual(lunch["answer"], "The company does not provide a lunch allowance. [1]")
            self.assertEqual([(c["document_id"], c["page"]) for c in lunch["citations"]], [("policy", 2)])
            dinner = ask("What is the dinner allowance?")
            self.assertIn("$30 dinner allowance", dinner["answer"])
            self.assertEqual(dinner["citations"][0]["document_id"], "poster")
            docs.pop(0)
            self.assertEqual(ask("What is the daily lunch allowance?")["citations"], [])

    def test_meal_allowance_amount_and_denial_forms(self):
        for sentence in (
            "There is no lunch allowance.",
            "Lunch reimbursement is not available.",
            "Lunch is not reimbursable.",
            "There is a $12.50 lunch allowance.",
            "The lunch allowance is capped at $12.50.",
            "Lunch reimbursement: twelve dollars per person.",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(main.scoped_evidence(("meal", "lunch"), sentence), sentence)
        for sentence in (
            "The dinner allowance is $30; the lunch charge is $5.",
            "The lunch reimbursement guide is separate from a $50 equipment credit.",
            "The lunch reimbursement threshold appears on page two.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(main.scoped_evidence(("meal", "lunch"), sentence))

    def test_receipt_deadlines_require_all_requested_scope_words(self):
        docs = [
            {"id": "travel", "name": "travel.pdf", "chunks": [{
                "page": 2, "text": (
                    "Submit receipts for international work travel within 60 days of your return. "
                    "Domestic travel receipts must be submitted within 21 days of returning. "
                    "Do not submit receipts for personal travel."
                ),
            }]},
            {"id": "equipment", "name": "equipment.pdf", "chunks": [{
                "page": 3, "text": "Submit receipts for office equipment within 14 days of purchase.",
            }]},
        ]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            cases = (
                ("international travel", "Submit receipts for international work travel within 60 days of your return.", 2),
                ("domestic travel", "Domestic travel receipts must be submitted within 21 days of returning.", 2),
                ("personal travel", "Do not submit receipts for personal travel.", 2),
                ("office equipment", "Submit receipts for office equipment within 14 days of purchase.", 3),
            )
            for scope, answer, page in cases:
                with self.subTest(scope=scope):
                    result = client.post("/api/ask", json={
                        "question": f"When should I submit {scope} receipts?"
                    }).json()
                    self.assertEqual(result["answer"], f"{answer} [1]")
                    self.assertEqual([(c["page"], c["text"]) for c in result["citations"]], [(page, answer)])
            missing = client.post("/api/ask", json={
                "question": "When should I submit conference travel receipts?"
            }).json()
            self.assertIn("couldn't find relevant evidence", missing["answer"])
            self.assertEqual(missing["citations"], [])

    def test_explicit_leave_scope_selects_the_matching_sentence(self):
        docs = [{"id": "policy", "name": "leave.pdf", "chunks": [{"page": 1, "text": (
            "Full-time employees receive 20 days of annual leave. "
            "Part-time employees get 10 days of annual leave. "
            "Contractors are not eligible for bereavement leave."
        )}]}]
        with patch.object(main, "load", return_value=docs), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            for question, expected in (
                ("How many annual leave days do part time employees receive?", "Part-time employees get 10 days"),
                ("Does this policy cover annual leave for part-time staff?", "Part-time employees get 10 days"),
                ("Can a contractor take bereavement leave?", "Contractors are not eligible"),
                ("Do contractors get annual leave?", "I couldn't find relevant evidence"),
            ):
                with self.subTest(question=question):
                    result = main.ask(main.Question(question=question))
                    self.assertTrue(result["answer"].startswith(expected), result)

    def test_missing_sample(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "SAMPLE", Path(tmp) / "missing.pdf"):
            response = TestClient(main.app).get("/api/sample/employee-leave-policy.pdf")
            self.assertEqual(response.status_code, 404)

    def test_leave_answer_and_source(self):
        sample = main.BASE.parent / "sample_data" / "employee-leave-policy.pdf"
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            main, DATA=Path(tmp), INDEX=Path(tmp) / "index.json"
        ), patch.dict(main.os.environ, OLLAMA_MODEL=""):
            client = TestClient(main.app)
            response = client.get("/api/sample/employee-leave-policy.pdf")
            self.assertEqual(response.headers["content-type"], "application/pdf")
            self.assertEqual(response.content, sample.read_bytes())
            self.assertEqual(client.get("/api/documents").json()["documents"], [])
            upload = client.post("/api/documents", files={"files": (sample.name, response.content)})
            self.assertFalse(upload.json()["errors"])
            document = upload.json()["documents"][0]
            self.assertEqual(document["pages"], 2)
            pdf = client.get(f"/api/documents/{document['id']}/file")
            self.assertEqual(pdf.content, sample.read_bytes())

            for question in (
                "How many annual leave days do part-time employees receive?",
                "Can contractors take annual leave?",
                "How many days of bereavement leave can I take?",
                "How many bereavement days are allowed?",
                "How many days do I have to submit travel receipts?",
                "By what date must I turn in receipts?",
            ):
                with self.subTest(question=question), patch.object(main, "generate") as generate:
                    result = client.post("/api/ask", json={"question": question}).json()
                    generate.assert_not_called()
                    self.assertIn("couldn't find relevant evidence", result["answer"])
                    self.assertEqual(result["citations"], [])

            ambiguous = client.post("/api/ask", json={
                "question": "How many days do I have to submit receipts?"
            }).json()
            self.assertIn("Which receipts", ambiguous["answer"])
            self.assertEqual(ambiguous["citations"], [])

            entitlement = "Full-time employees receive 20 days of paid annual leave each calendar year."
            caveat = "Annual leave is prorated for employees who join during the year."
            broad = f"20 days of paid annual leave each calendar year for full-time employees. {caveat}"
            for question, expected in (
                ("How many days of annual leave do employees get?", broad),
                ("What is the annual leave allowance?", broad),
                ("How many annual leave days do full-time employees receive?", f"{entitlement} {caveat}"),
                ("Is annual leave prorated?", caveat),
                ("What happens to annual leave for employees who join during the year?", caveat),
            ):
                with self.subTest(question=question):
                    result = client.post("/api/ask", json={"question": question}).json()
                    self.assertEqual(result["mode"], "extractive")
                    self.assertEqual(result["answer"], f"{expected} [1]")
                    source = result["citations"][0]
                    self.assertEqual((source["id"], source["document_name"], source["page"]), (1, sample.name, 1))
                    self.assertEqual(source["document_id"], document["id"])
                    passage = " ".join(source["text"].split())
                    self.assertIn(caveat if expected == caveat else f"{entitlement} {caveat}", passage)
