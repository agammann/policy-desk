from __future__ import annotations

import hashlib
import io
import json
import math
from collections import Counter
import os
import re
import threading
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("POLICY_DATA_DIR", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
INDEX = DATA / "index.json"
SAMPLE = BASE.parent / "sample_data" / "employee-leave-policy.pdf"
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_DOCUMENTS = 10
lock = threading.RLock()
app = FastAPI(title="Policy Q&A API")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"], allow_methods=["*"], allow_headers=["*"])

class Question(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


def load() -> list[dict]:
    if not INDEX.exists():
        return []
    try:
        value = json.loads(INDEX.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except (OSError, json.JSONDecodeError):
        raise HTTPException(500, "The document index could not be read.")


def save(docs: list[dict]) -> None:
    temporary = INDEX.with_suffix(".tmp")
    temporary.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
    temporary.replace(INDEX)


def public(doc: dict) -> dict:
    return {"id": doc["id"], "name": doc["name"], "pages": doc["pages"], "chunks": len(doc["chunks"])}


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def split_page(text: str, size: int = 850, overlap: int = 120) -> list[str]:
    # Retain line breaks so headings can be separated from the answer.
    text = "\n".join(clean(line) for line in text.splitlines() if line.strip())
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        part = text[start:end].strip()
        if part:
            chunks.append(part)
        if end == len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


@app.get("/api/health")
def health():
    with lock:
        docs = load()
    return {"status": "ok", "documents": len(docs), "chunks": sum(len(d["chunks"]) for d in docs)}


@app.get("/api/documents")
def documents():
    with lock:
        return {"documents": [public(d) for d in load()]}


@app.get("/api/sample/employee-leave-policy.pdf")
def sample_pdf():
    if not SAMPLE.is_file():
        raise HTTPException(404, "The fictional leave policy is missing from sample_data.")
    return FileResponse(SAMPLE, media_type="application/pdf")


@app.post("/api/documents")
async def upload(files: Annotated[list[UploadFile], File()]):
    errors = []
    for file in files:
        name = Path((file.filename or "document.pdf").replace("\\", "/")).name
        if not name.lower().endswith(".pdf"):
            errors.append(f"{name}: only PDF files are supported.")
            continue
        # Do not await while holding a threading.RLock. Multiple upload
        # coroutines run on the same event-loop thread and can re-enter it.
        contents = await file.read(MAX_FILE_BYTES + 1)
        if len(contents) > MAX_FILE_BYTES:
            errors.append(f"{name}: file exceeds the 20 MB limit.")
            continue
        if not contents.startswith(b"%PDF-"):
            errors.append(f"{name}: this is not a valid PDF.")
            continue
        identifier = hashlib.sha256(contents).hexdigest()[:20]
        with lock:
            # Refresh the index inside each transaction so another upload,
            # deletion, or reset cannot be overwritten with stale state.
            docs = load()
            if len(docs) >= MAX_DOCUMENTS:
                errors.append(f"{name}: the library holds at most {MAX_DOCUMENTS} PDFs.")
                continue
            if any(d["id"] == identifier for d in docs):
                errors.append(f"{name}: this PDF is already in the library.")
                continue
            try:
                reader = PdfReader(io.BytesIO(contents))
                if reader.is_encrypted:
                    raise ValueError("encrypted PDFs are not supported")
                chunks = []
                for index, page in enumerate(reader.pages):
                    for text in split_page(page.extract_text() or ""):
                        chunks.append({"page": index + 1, "text": text})
                if not chunks:
                    raise ValueError("no selectable text found; scanned PDFs require OCR")
                doc = {"id": identifier, "name": name, "pages": len(reader.pages), "chunks": chunks}
                (DATA / f"{identifier}.pdf").write_bytes(contents)
                docs.append(doc)
                save(docs)
            except Exception as exc:
                errors.append(f"{name}: could not index PDF ({str(exc)[:160]}).")
    with lock:
        return {"documents": [public(d) for d in load()], "errors": errors}


@app.delete("/api/documents/{document_id}")
def delete(document_id: str):
    with lock:
        docs = load()
        remaining = [d for d in docs if d["id"] != document_id]
        if len(remaining) == len(docs):
            raise HTTPException(404, "Document not found.")
        save(remaining)
        (DATA / f"{document_id}.pdf").unlink(missing_ok=True)
    return {"documents": [public(d) for d in remaining]}


@app.get("/api/documents/{document_id}/file")
def pdf_file(document_id: str):
    with lock:
        doc = next((d for d in load() if d["id"] == document_id), None)
        path = DATA / f"{document_id}.pdf"
        if not doc or not path.is_file():
            raise HTTPException(404, "Document not found.")
        return FileResponse(path, media_type="application/pdf", filename=doc["name"], content_disposition_type="inline")


@app.post("/api/reset")
def reset():
    with lock:
        docs = load()
        save([])
        for doc in docs:
            (DATA / f"{doc['id']}.pdf").unlink(missing_ok=True)
    return {"documents": []}


STOP_WORDS = set("a an and are as at be been but by can could did do does for from had has have how i if in into is it its may of on or our should that the their then there these they this those to was we were what when where which who will with would you your".split())


def terms(text: str) -> list[str]:
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP_WORDS]
    # Normalize common inflections so "request" matches "requests", etc.
    def normalize(word: str) -> str:
        if len(word) > 5 and word.endswith("ies"):
            return word[:-3] + "y"
        if len(word) > 5 and word.endswith("ing"):
            return word[:-3]
        if len(word) > 4 and word.endswith("ed"):
            return word[:-2]
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            return word[:-1]
        return word
    words = [normalize(w) for w in words]
    return words + [f"{a} {b}" for a, b in zip(words, words[1:])]


def cosine_scores(question: str, documents: list[str]) -> list[float]:
    """Sparse TF-IDF cosine similarity over the uploaded passages."""
    tokenized = [terms(document) for document in documents]
    counts = [Counter(row) for row in tokenized]
    frequency = Counter(term for row in counts for term in row)
    n = len(documents)
    idf = {term: math.log((1 + n) / (1 + freq)) + 1 for term, freq in frequency.items()}
    query = Counter(terms(question))
    qvector = {term: (1 + math.log(count)) * idf[term] for term, count in query.items() if term in idf}
    qnorm = math.sqrt(sum(value * value for value in qvector.values()))
    if not qnorm:
        return [0.0] * n
    scores = []
    for row in counts:
        vector = {term: (1 + math.log(count)) * idf[term] for term, count in row.items()}
        norm = math.sqrt(sum(value * value for value in vector.values()))
        scores.append(sum(qvalue * vector.get(term, 0) for term, qvalue in qvector.items()) / (qnorm * norm) if norm else 0.0)
    return scores


MONEY = re.compile(
    r"\$\s*\d[\d,.]*|\b[\d,.]+\s*(?:dollars?|usd)\b"
    r"|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|"
    r"forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)"
    r"(?:[- ][a-z]+){0,3}\s+dollars?\b",
    re.I,
)


SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
PARENTAL_LEAVE = re.compile(r"\bparental[- ]leave\b")
WORKER_GROUP = re.compile(r"\b(?:(part|full)[\s‐‑-]?time|(contractor|intern|volunteer)s?|seasonal|temporary)\b")
LEAVE_TYPE = re.compile(r"\b([a-z]+)[ -]leave\b|\b(bereavement|sick|parental|family) days?\b")
LEAVE_MODIFIERS = {"much", "my", "take", "get", "request", "paid", "unpaid", "unused", "over", "about"}
ROLLOVER = re.compile(r"\b(?:roll(?:ed)?|carry|carried)[ -]?over\b")
MEAL = re.compile(r"\b(breakfast|lunch|dinner)\b")
RECEIPT = re.compile(r"\breceipts?\b", re.I)
RECEIPT_DEADLINE = re.compile(
    r"\b(?:deadline\b|due\b|(?:no later than|within|by)\s+(?:\w+\s+){0,2}"
    r"(?:\d+|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b)", re.I
)


RECEIPT_PROHIBITION = re.compile(
    r"\b(?:do|must|should|may) not (?:submit|file|send|be submitted|be filed|be sent)\b"
    r"|\b(?:submission|submitting|filing)\b[^.!?]*\b(?:prohibited|not allowed)\b",
    re.I,
)


def receipt_evidence(topic: str, sentence: str) -> bool:
    if not RECEIPT.search(sentence):
        return False
    # Shared words (e.g. "travel") do not establish domestic vs.
    # international applicability. Match every significant scope word, but
    # permit supporting text to reorder them ("receipts for domestic travel").
    requested = {word for word in terms(topic) if " " not in word}
    if not requested <= set(terms(sentence)):
        return False
    return bool(RECEIPT_DEADLINE.search(sentence) or RECEIPT_PROHIBITION.search(sentence))


def evidence_intent(question: str) -> tuple[str, str] | None:
    """Recognize explicit scope that shared keywords cannot satisfy."""
    q = clean(question.lower())
    if (meal := MEAL.search(q)) and re.search(r"\b(?:allowance|reimbursement|limit|how much)\b", q):
        return "meal", meal[0]
    for pattern in (
        r"(?:what is the |what's the )?deadline for (?:submitting|filing) (.*?)receipts?\??",
        r"how (?:many days|long) do (?:i|we|employees) have to (?:submit|file) (.*?)receipts?\??",
        r"(?:what is the |what's the )?(.*?)receipt (?:submission )?deadline\??",
        r"when (?:are|is) (.*?)receipts? due\??",
        r"when (?:must|should|do) (?:i|we|employees) (?:(?:need|have) to )?(?:submit|file) (.*?)receipts?\??",
    ):
        if m := re.fullmatch(pattern, q):
            return "receipt_deadline", re.sub(r"^(?:my|our|the)\b", "", m[1]).strip()
    if (m := re.search(r"\b(contractors?|interns?|volunteers?)\b", q)) and re.search(r"\bremote(?:ly)?\b", q):
        return "remote_group", m[1].rstrip("s")
    if ROLLOVER.search(q):
        if re.search(r"\bsick (?:days?|leave)\b", q):
            return "leave_rollover", "sick"
    return None


def meal_evidence(meal: str, sentence: str) -> bool:
    """Require a denial or tie the amount to the named meal's benefit."""
    benefit = rf"{meal} (?:allowance|reimbursement|limit)"
    if re.search(
        rf"\b(?:no|not (?:provide|offer|pay)(?: an?)?) {benefit}\b"
        rf"|\b{benefit} (?:is|will) not (?:available|provided|offered|paid)\b"
        rf"|\b{meal} (?:is|will) not (?:be )?(?:reimbursed|reimbursable|covered)\b",
        sentence,
    ):
        return True

    # A price for the lunch itself, or money attached to a different meal
    # in the same sentence, does not establish a lunch allowance.
    after = re.search(
        rf"\b{benefit}\s*(?::|(?:is )?capped at\b|(?:is|of|equals|up to)\b)\s*(?:up to\s+)?",
        sentence,
    )
    if after and MONEY.match(sentence, after.end()):
        return True
    return any(re.match(rf"\s+{benefit}\b", sentence[amount.end():])
               for amount in MONEY.finditer(sentence))


def scoped_evidence(intent: tuple[str, str], text: str) -> str | None:
    kind, topic = intent
    for part in SENTENCE_BREAK.split(text):
        sentence = clean(part.lower())
        if kind == "meal" and meal_evidence(topic, sentence):
            return part
        if kind == "receipt_deadline" and receipt_evidence(topic, sentence):
            return part
        if kind == "remote_group" and re.search(rf"\b{topic}s?\b", sentence) and re.search(r"\bremote(?:ly)?\b", sentence):
            return part
        if (kind == "leave_rollover" and re.search(rf"\b{topic}\b", sentence)
                and ROLLOVER.search(sentence)):
            return part
    return None


def leave_scope(question: str) -> list[str]:
    """Keep explicit worker and leave categories together in the answering sentence."""
    q = clean(question.lower())
    required = []
    if group := WORKER_GROUP.search(q):
        if group[1]:
            required.append(rf"\b{group[1]}[\s‐‑-]?time\b")
        elif group[2]:
            required.append(rf"\b{group[2]}s?\b")
        else:
            required.append(rf"\b{group[0]}\b")
    if leave := LEAVE_TYPE.search(q):
        topic = leave[1] or leave[2]
        if topic not in STOP_WORDS and topic not in LEAVE_MODIFIERS:
            required.append(rf"\b{topic}[ -](?:leave|days?)\b")
    if group and len(required) == 1 and re.search(r"\bleave\b", q):
        required.append(r"\bleave\b")
    return required


def matches_scope(scope: list[str], sentence: str) -> bool:
    sentence = clean(sentence.lower())
    return all(re.search(pattern, sentence) for pattern in scope)


def question_evidence(question: str, text: str) -> str | None:
    """Return supporting text for a narrow, explicitly requested benefit or amount."""
    if RECEIPT.search(question) and not RECEIPT.search(text):
        return None
    q = clean(question.lower())
    scope = leave_scope(q)
    coverage = re.search(r"\b(?:cover|covers|provide|provides|include|includes) ([a-z]+(?:-[a-z]+)? leave)\b", q)
    amount = re.search(r"\bhow much (?:is|does) (?:the )?([a-z]+(?:[- ][a-z]+)? reimbursement)\b", q)
    intent = evidence_intent(q)
    if intent or amount:
        lead, *follow = FOLLOW_UP.split(q, maxsplit=1)
        if follow and receipt_topic(lead, follow[0]):
            # Validate the benefit without discarding its receipt instructions.
            return text if question_evidence(lead, text) else None
    if scope:
        matching = [part for part in SENTENCE_BREAK.split(text) if matches_scope(scope, part)]
        if not matching:
            return None
        # Narrow lookups return a single matching sentence. For general
        # extracts keep the adjacent context, including proration clauses.
        if intent or PARENTAL_LEAVE.search(q) or coverage or amount:
            text = " ".join(matching)
    if intent:
        return scoped_evidence(intent, text)
    if PARENTAL_LEAVE.search(q):
        return next((part for part in SENTENCE_BREAK.split(text)
                     if PARENTAL_LEAVE.search(clean(part.lower()))), None)
    if not coverage and not amount:
        return text

    # Do not let the shared words "leave" or "reimbursement" substitute
    # for the requested kind. A reimbursement pointer alone has no amount.
    topic = (coverage or amount)[1]
    if not re.search(rf"\b{re.escape(topic)}\b", clean(text.lower())):
        return None
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", text)]
    if coverage:
        for part in sentences:
            if re.search(rf"\b{re.escape(topic)}\b", clean(part.lower())):
                return part
        return None
    for part in sentences:
        if (re.search(rf"\b{re.escape(topic)}\b", clean(part.lower()))
                and MONEY.search(part)):
            return part
    return None


def retrieve(question: str, docs: list[dict]) -> list[dict]:
    chunks = [{**chunk, "document_id": d["id"], "document_name": d["name"]} for d in docs for chunk in d["chunks"]]
    chunks = [{**chunk, "text": evidence} for chunk in chunks
              if (evidence := question_evidence(question, chunk["text"]))]
    if not chunks:
        return []
    scores = cosine_scores(question, [chunk["text"] for chunk in chunks])
    ranked = sorted(range(len(chunks)), key=lambda i: scores[i], reverse=True)
    selected = []
    for index in ranked:
        if scores[index] < max(0.025, scores[ranked[0]] * 0.65):
            break
        item = chunks[index]
        if any(c["document_id"] == item["document_id"] and c["page"] == item["page"] for c in selected):
            continue
        selected.append({**item, "score": round(float(scores[index]), 4)})
        if len(selected) == 4:
            break
    return selected


HEADERS = re.compile(r"^(?:[^\n]{1,48}\n){2,}(?=[A-Z][a-z])")
ENTITLEMENT = re.compile(
    r"(?P<group>[A-Z][a-z]+(?:-[a-z]+)? employees) receive "
    r"(?P<amount>\d+(?:\.\d+)? (?:hours?|days?|weeks?|months?) of (?:paid |unpaid )?"
    r"(?P<benefit>[a-z]+(?: [a-z]+)?)(?: (?:each|per) (?:calendar )?(?:week|month|year))?)\."
)


def prorated_answer(question: str, grant: str, caveat: str) -> str | None:
    """Reorder only a simple grant and its matching qualification for broad amount questions."""
    body = HEADERS.sub("", grant)
    match = ENTITLEMENT.fullmatch(clean(body))
    if not match or match["group"].split()[0] in {"No", "Not", "Neither", "Zero", "Only", "Few"}:
        return None
    benefit = match["benefit"]
    # A wrapped condition before the grant must not be mistaken for a heading.
    headers = grant.removesuffix(body)
    if headers and not headers.lower().endswith(f"\n{benefit}\n"):
        return None
    caveat = clean(caveat)
    if not re.fullmatch(rf"{benefit} is pro[- ]?rated for [^.!?]+\.", caveat, re.I):
        return None

    # Extra terms can specify a group, a condition or proration itself.
    words = set(re.findall(r"[a-z0-9]+", question.lower())) - STOP_WORDS
    intent = {"many", "much", "allowance", "entitlement"}
    allowed = intent | {"employees", "get", "receive"} | set(match["amount"].split())
    if words.isdisjoint(intent) or not set(benefit.split()) <= words <= allowed:
        return None
    return f'{match["amount"]} for {match["group"].lower()}. {caveat}'


QUALIFICATION = re.compile(
    r"\b(?:pro[- ]?rated|must|requires?|required|subject to|depends? on|conditional on|"
    r"except(?:ions?)?|unless|only|may approve|higher|lower|differ(?:s|ent)?|var(?:y|ies)|"
    r"limited to|capped at|cannot exceed|does not apply)\b"
)
# Generic policy vocabulary alone does not connect two rules.
GENERIC_TERMS = set(
    "employee staff worker manager company policy must require receive paid time hour day daily week month year".split()
)
RULE_NOUNS = {"approval", "request", "allowance", "reimbursement", "expense", "limit", "rate", "cost"}


def qualifies(rule: str, neighbor: str) -> bool:
    """Keep a complete adjacent condition only when it refers back to the rule."""
    # A new heading can be part of the next sentence in extracted PDF text.
    if not neighbor.endswith((".", "!")) or re.match(r"[^\n]{1,48}\n[A-Z][a-z]", neighbor):
        return False
    condition = clean(neighbor.lower())
    if not QUALIFICATION.search(condition) or not matches_scope(leave_scope(condition), rule):
        return False
    if re.match(r"(?:this|these|it|exceptions?)\b", condition):
        return True

    words = set(terms(rule))
    other = set(terms(condition))
    shared = words & other
    # "The request" refers back; "parking requests" may introduce a new rule.
    if any(re.search(rf"(?:^|\bthe ){word}s?\b", condition) for word in shared & RULE_NOUNS):
        return True
    if any(word.isalpha() and len(word) >= 4 for word in shared - GENERIC_TERMS - RULE_NOUNS):
        return True

    # A cap or schedule variation can refer to a cost or time without repeating it.
    if (re.match(r"(?:the )?(?:reimbursement|payment|refund) (?:is|cannot|must)\b", condition)
            or re.search(r"\b(?:higher|lower) (?:rate|fee|amount|limit)s?\b", condition)):
        return bool(MONEY.search(rule) or re.search(r"\b(?:pays?|paid (?:by|for)|costs?|expenses?)\b", rule, re.I))
    return bool(
        words & {"hour", "week", "shift", "schedule"}
        and other & {"schedule", "hour", "shift"}
        and other & {"different", "differ", "vary"}
    )


FOLLOW_UP = re.compile(r",?\s+and\s+(?=(?:when|which|what|how|is|are)\b)", re.I)


def answers_follow_up(lead: str, follow: str, sentence: str) -> bool:
    # Shared topic words and generic predicates alone do not answer a second request.
    keywords = {word for word in terms(follow) if " " not in word}
    keywords -= set(terms(lead)) | {"must", "them", "cover", "require", "due"}
    # A follow-up may omit the worker group or leave type, but cannot change either.
    if not matches_scope(leave_scope(lead), sentence) and not matches_scope(leave_scope(sentence), lead):
        return False
    if intent := evidence_intent(follow):
        return bool(scoped_evidence(intent, sentence))
    words = set(terms(sentence))
    # terms strips both letters of -ed, so also retain silent-e stems (use/used).
    words.update(re.findall(r"\b([a-z]+e)d\b", sentence.lower()))
    return bool(keywords & words)


def receipt_topic(lead: str, follow: str) -> str:
    if evidence_intent(follow) != ("receipt_deadline", ""):
        return ""
    topic, *benefit = re.split(r"\b(?:allowance|reimbursement|limit)\b", clean(lead.lower()), maxsplit=1)
    topic = topic.removeprefix("how much ").strip()
    return topic if benefit and terms(topic) else ""


def receipt_follow_up(topic: str, sentences: list[str], best: int) -> str:
    # Prefer the nearest named deadline. Only a neighbor can inherit the topic.
    named = generic = None
    for i, sentence in enumerate(sentences):
        if i == best:
            continue
        if receipt_evidence(topic, sentence):
            if named is None or abs(i - best) < abs(named - best):
                named = i
        elif abs(i - best) == 1 and receipt_evidence("", sentence):
            before, after = RECEIPT.split(clean(sentence.lower()), maxsplit=1)
            if (set(before.split()) <= {"submit", "file", "send", "your", "itemized"}
                    and not after.startswith(" for ")):
                generic = i
    match = named if named is not None else generic
    if match is None:
        return sentences[best]
    first, second = sorted((best, match))
    return f"{sentences[first]} {sentences[second]}"


def excerpt(question: str, text: str) -> str:
    sentences = [s.strip() for s in SENTENCE_BREAK.split(text) if s.strip()]
    if len(sentences) < 2:
        return text[:1000]
    lead, *follow = FOLLOW_UP.split(question, maxsplit=1)
    scores = cosine_scores(lead, sentences)
    scope = leave_scope(question)
    eligible = [i for i, sentence in enumerate(sentences) if matches_scope(scope, sentence)]
    best = max(eligible, key=lambda i: scores[i])
    if follow and not scores[best]:
        for i in eligible:
            if answers_follow_up(lead, follow[0], sentences[i]):
                return sentences[i][:1000]
        scores = cosine_scores(question, sentences)
        return sentences[max(eligible, key=lambda i: scores[i])][:1000]
    # A proration can outrank the grant it qualifies.
    if best and prorated_answer(lead, sentences[best - 1], sentences[best]):
        best -= 1
    if follow:
        first = sentences[best]
        if topic := receipt_topic(lead, follow[0]):
            return receipt_follow_up(topic, sentences, best)[:1000]
        if best + 1 < len(sentences):
            second = sentences[best + 1]
            if prorated_answer(lead, first, second) or answers_follow_up(lead, follow[0], second):
                return f"{first} {second}"[:1000]
        if best and answers_follow_up(lead, follow[0], sentences[best - 1]):
            return f"{sentences[best - 1]} {first}"[:1000]
        return first[:1000]
    # The next sentence often carries exceptions or deadlines that qualify a policy.
    # Keep it verbatim so the reader can judge the complete source passage.
    return " ".join(sentences[best:best + 2])[:1000]


def generate(question: str, citations: list[dict]) -> str | None:
    # Opt in to a locally running Ollama model; the default requires no external service.
    model = os.environ.get("OLLAMA_MODEL", "").strip()
    if not model:
        return None
    context = "\n\n".join(f"[{c['id']}] {c['document_name']}, page {c['page']}: {c['text']}" for c in citations)
    prompt = ("Answer the question using only the evidence below. Cite every factual claim using [1], [2], etc. "
              "If the evidence is insufficient, say so. Never invent policy details.\n\n"
              f"Evidence:\n{context}\n\nQuestion: {question}\nAnswer:")
    try:
        with httpx.Client(timeout=60) as client:
            response = client.post(os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434") + "/api/generate", json={"model": model, "prompt": prompt, "stream": False, "options": {"temperature": 0}})
            response.raise_for_status()
            result = response.json().get("response", "").strip()
            # Don't present an unreferenced model response as grounded.
            if result and re.search(r"\[[1-" + str(len(citations)) + r"]\]", result):
                return result
    except (httpx.HTTPError, ValueError):
        pass
    return None


@app.post("/api/ask")
def ask(body: Question):
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "Enter a question.")
    with lock:
        docs = load()
    if not docs:
        raise HTTPException(400, "Upload at least one text-based PDF first.")
    if evidence_intent(question) == ("receipt_deadline", ""):
        return {"answer": "Which receipts do you mean? Include the expense type so I can look for the right deadline.",
                "citations": [], "mode": "extractive"}
    found = retrieve(question, docs)
    related_question = "Does this policy cover family leave?"
    related = not found and bool(PARENTAL_LEAVE.search(clean(question.lower())))
    if related:
        found = retrieve(related_question, docs)[:1]
    if not found:
        return {"answer": "I couldn't find relevant evidence in the uploaded documents. Try a more specific question or check that the right policy is uploaded.", "citations": [], "mode": "extractive"}
    citations = [{"id": index + 1, "document_id": item["document_id"], "document_name": item["document_name"], "page": item["page"], "text": excerpt(related_question if related else question, item["text"]), "score": item["score"]} for index, item in enumerate(found)]
    if related:
        return {"answer": "I couldn't confirm parental leave from the uploaded documents. "
                          "The family-leave clause is related, but it doesn't explicitly address parental leave. [1]",
                "citations": citations, "mode": "extractive"}
    answer = generate(question, citations)
    if answer:
        return {"answer": answer, "citations": citations, "mode": "generated"}
    # Keep the longer excerpt (including qualifications) in Sources.
    top = citations[0]
    first, *rest = SENTENCE_BREAK.split(top["text"], maxsplit=1)
    if rest:
        lead, *follow = FOLLOW_UP.split(question, maxsplit=1)
        reordered = prorated_answer(lead, first, rest[0])
        if reordered:
            first = reordered
        elif follow or qualifies(HEADERS.sub("", first), rest[0]):
            first = top["text"]
    # Only strip a stack of short document headers, never a single wrapped line.
    body = HEADERS.sub("", first)
    if body != first and cosine_scores(question, [body])[0] > 0:
        first = body
    answer = f"{clean(first)} [{top['id']}]"
    return {"answer": answer, "citations": citations[:3], "mode": "extractive"}

