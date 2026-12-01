"""Project-scoped retrieval.

``search_project_documents`` is the single entry point for finding evidence.
It only ever reads chunks whose ``project_id`` matches, from documents that
finished processing, and ranks them with BM25 over the stored embeddings.
"""
import hashlib
import math
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from siteintel.documents.embedding import EMBEDDING_MODEL, term_counts, tokenize
from siteintel.extensions import db
from siteintel.projects.models import Document, DocumentChunk
from siteintel.reports.models import DailyConstructionReport

BM25_K1 = 1.4
BM25_B = 0.75
# Share of the question's (idf-weighted) terms the best passage must contain
# before we treat the documents as holding an answer.
MIN_COVERAGE = 0.3
EXCERPT_CHARS = 700
_QUESTION_FILLER = re.compile(r"\b(?:(?:that|this)\s+day|much|many)\b", re.IGNORECASE)
_DATE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\s+"
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
    r"\s+\d{4})\b",
    re.IGNORECASE,
)
_SUMMARY_WORDS = frozenset(
    "what happened happen occurred occur summary summarize summarise overview "
    "daily day report reports construction site work activity activities".split()
)
logger = logging.getLogger(__name__)
_NAME_FILLER = frozenset({"me", "my", "us", "compare", "comparison", "content", "contents"})
_QUERY_FILLER = frozenset({"me", "my", "us", "much", "many", "latest", "last", "recent"})
_EXTENSION = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_RELATED_TERMS = {
    "pric": "cost rate amount bdt",
    "cost": "price rate amount bdt",
    "payment": "paid payable",
    "material": "cement sand steel",
}


@dataclass(frozen=True)
class SourceChunk:
    chunk_id: int
    document_id: int
    document_name: str
    category: str
    page_number: int
    text: str
    excerpt: str
    score: float
    coverage: float
    reporting_date: str | None = None


@dataclass
class SearchResult:
    question: str
    chunks: list[SourceChunk] = field(default_factory=list)
    indexed_documents: int = 0
    sufficient: bool = False
    # Documents named in the question that exist but have no searchable text.
    unindexed_documents: list[str] = field(default_factory=list)


def _excerpt(text: str, question_terms: set[str]) -> str:
    """The sentence window with the most question terms, cut to a readable size."""
    if len(text) <= EXCERPT_CHARS:
        return text
    sentences = re.split(r"(?<=[.!?])\s+|\n", text)
    best, best_score = 0, -1
    for index, sentence in enumerate(sentences):
        score = len(question_terms.intersection(tokenize(sentence)))
        if score > best_score:
            best, best_score = index, score
    start = max(best - 1, 0)
    window = " ".join(sentences[start:best + 2])
    if len(window) > EXCERPT_CHARS:
        positions = [0] + [
            match.start() for match in re.finditer(r"\b\w+", window)
            if set(tokenize(match.group())) & question_terms
        ]
        start = max(
            (min(max(pos - EXCERPT_CHARS // 3, 0), len(window) - EXCERPT_CHARS)
             for pos in positions),
            key=lambda offset: len(question_terms.intersection(
                tokenize(window[offset:offset + EXCERPT_CHARS])
            )),
        )
        end = start + EXCERPT_CHARS
        window = ("…" if start else "") + window[start:end].strip() + ("…" if end < len(window) else "")
    return window


def _query_text_and_dates(question: str) -> tuple[str, set[date]]:
    dates: set[date] = set()

    def remove_date(match):
        value = match.group()
        for fmt in ("%Y-%m-%d", "%d %B %Y"):
            try:
                dates.add(datetime.strptime(value, fmt).date())
                return " "
            except ValueError:
                continue
        return value

    return _QUESTION_FILLER.sub(" ", _DATE.sub(remove_date, question)), dates


def _name_tokens(text: str) -> list[str]:
    text = re.sub(r"\b(?:pdf|jpg|jpeg|png)\b", " ", text, flags=re.I)
    text = re.sub(r"[_./\-]+", " ", text)
    return [term for term in tokenize(text) if term not in _NAME_FILLER]


def _name_terms(text: str) -> set[str]:
    return set(_name_tokens(text))


def _named_documents(project_id: int, query_text: str) -> list[tuple[int, str, set[str]]]:
    """Project documents whose file name the question refers to.

    A document matches when every searchable word of the question appears in
    its name (a partial title) or the whole name appears in the question.
    """
    wanted = _name_terms(query_text)
    if not any(term.isalpha() for term in wanted):
        return []
    matches = []
    for doc_id, file_name in db.session.execute(
        db.select(Document.id, Document.file_name).where(Document.project_id == project_id)
    ):
        name = _name_terms(_EXTENSION.sub("", file_name))
        if name and (wanted <= name or name <= wanted):
            matches.append((doc_id, file_name, name))
    return matches


def _leading_chunks(rows, top_k: int) -> list[SourceChunk]:
    ordered = sorted(rows, key=lambda row: (row.document_id, row.page_number, row.id))
    # Give each named document a source before selecting additional pages.
    by_document = {}
    for row in ordered:
        by_document.setdefault(row.document_id, []).append(row)
    ordered = []
    while len(ordered) < top_k and any(by_document.values()):
        for document_rows in by_document.values():
            if document_rows and len(ordered) < top_k:
                ordered.append(document_rows.pop(0))
    return [
        SourceChunk(
            chunk_id=row.id, document_id=row.document_id, document_name=row.file_name,
            category=row.category, page_number=row.page_number, text=row.text,
            excerpt=_excerpt(row.text, set()), score=1.0, coverage=1.0,
            reporting_date=row.reporting_date.isoformat() if row.reporting_date else None,
        )
        for row in ordered[:top_k]
    ]


def _log_result(result: SearchResult, reason: str) -> None:
    logger.debug(
        "RAG result reason=%s indexed_documents=%d chunks=%d sufficient=%s sources=%s",
        reason, result.indexed_documents, len(result.chunks), result.sufficient,
        [(c.document_name, c.page_number, c.score, c.coverage) for c in result.chunks],
    )


def search_project_documents(
    project_id: int,
    question: str,
    *,
    top_k: int = 5,
    document_ids: list[int] | None = None,
    _by_name: bool = True,
    _allow_related_only: bool = False,
) -> SearchResult:
    """Rank the project's indexed passages against ``question``."""
    result = SearchResult(question=question)
    query = (
        db.select(
            DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.page_number,
            DocumentChunk.text, DocumentChunk.token_count, DocumentChunk.embedding,
            Document.file_name, Document.category, DailyConstructionReport.reporting_date,
        )
        .join(Document, Document.id == DocumentChunk.document_id)
        .outerjoin(
            DailyConstructionReport,
            (DailyConstructionReport.document_id == Document.id)
            & (DailyConstructionReport.project_id == Document.project_id),
        )
        .where(
            DocumentChunk.project_id == project_id,
            Document.project_id == project_id,
            Document.category.is_not(None),
            Document.processing_status == "completed",
            DocumentChunk.embedding_model == EMBEDDING_MODEL,
        )
    )
    if document_ids:
        query = query.where(DocumentChunk.document_id.in_(document_ids))
    else:
        query = query.where(
            (DailyConstructionReport.id.is_(None)) | (DailyConstructionReport.is_current.is_(True))
        )
    rows = db.session.execute(query).all()
    result.indexed_documents = len({row.document_id for row in rows})
    question_id = hashlib.sha256(question.encode("utf-8")).hexdigest()[:12]
    logger.debug("RAG retrieval project=%s question_hash=%s indexed_documents=%d chunks_considered=%d",
                 project_id, question_id, result.indexed_documents, len(rows))
    if top_k <= 0:
        return result

    query_text, requested_dates = _query_text_and_dates(question)
    latest_report = (
        not requested_dates
        and re.search(r"\b(?:latest|last|most recent)\b", query_text, re.I)
        and re.search(r"\b(?:daily|construction)\s+reports?\b", query_text, re.I)
    )
    if latest_report:
        report_rows = [row for row in rows if row.reporting_date]
        if report_rows:
            latest = max(row.reporting_date for row in report_rows)
            latest_rows = [row for row in report_rows if row.reporting_date == latest]
            report_words = set(tokenize(
                "latest last recent most daily construction report reports summary summarize summarise overview"
            ))
            detail = " ".join(
                term for term in _name_tokens(query_text)
                if term not in report_words and term not in _QUERY_FILLER
            )
            if detail:
                narrowed = search_project_documents(
                    project_id, detail, top_k=top_k,
                    document_ids=list({row.document_id for row in latest_rows}),
                    _by_name=False,
                )
                if narrowed.sufficient:
                    narrowed.question = question
                    _log_result(narrowed, "latest_daily_report_content")
                    return narrowed
            result.chunks = _leading_chunks(latest_rows, top_k)
            result.sufficient = bool(result.chunks)
            _log_result(result, "latest_daily_report")
            return result
    general_summary_terms = set(tokenize(query_text)) - _QUERY_FILLER
    if (
        rows and re.search(r"\b(?:documents?|files?)\b", query_text, re.I)
        and re.search(r"\b(?:summary|summari[sz]e|overview)\b", query_text, re.I)
        and general_summary_terms <= set(tokenize("summary summarize summarise overview file files"))
    ):
        result.chunks = _leading_chunks(rows, top_k)
        result.sufficient = bool(result.chunks)
        _log_result(result, "project_document_overview")
        return result
    if _by_name and not requested_dates:
        named = _named_documents(project_id, query_text)
        if document_ids:
            named = [item for item in named if item[0] in document_ids]
        indexed_ids = {row.document_id for row in rows}
        result.unindexed_documents = sorted(
            {name for doc_id, name, _ in named if doc_id not in indexed_ids}
        )
        named_ids = [doc_id for doc_id, _, _ in named if doc_id in indexed_ids]
        if named_ids:
            title_words = set().union(*(terms for doc_id, _, terms in named if doc_id in indexed_ids))
            remainder = " ".join(term for term in _name_tokens(query_text) if term not in title_words)
            if _name_terms(remainder):
                narrowed = search_project_documents(
                    project_id, remainder, top_k=top_k, document_ids=named_ids,
                    _by_name=False, _allow_related_only=True,
                )
                if narrowed.sufficient:
                    narrowed.question = question
                    narrowed.unindexed_documents = result.unindexed_documents
                    _log_result(narrowed, "named_document_content")
                    return narrowed
            result.chunks = _leading_chunks(
                [row for row in rows if row.document_id in named_ids], top_k
            )
            result.sufficient = True
            _log_result(result, "named_document_overview")
            return result
    if not rows:
        return result
    summary_terms = set(tokenize(query_text))
    summary_vocabulary = set(tokenize(" ".join(_SUMMARY_WORDS)))
    is_summary = bool(summary_terms) and summary_terms <= summary_vocabulary and bool(
        re.search(r"\b(?:happened|occurred|summary|summari[sz]e|overview)\b", query_text, re.I)
    )
    if is_summary:
        report_rows = [
            row for row in rows
            if row.reporting_date and (not requested_dates or row.reporting_date in requested_dates)
        ]
        report_rows.sort(key=lambda row: (-row.reporting_date.toordinal(), row.page_number, row.id))
        for row in report_rows[:top_k]:
            result.chunks.append(SourceChunk(
                chunk_id=row.id, document_id=row.document_id, document_name=row.file_name,
                category=row.category, page_number=row.page_number, text=row.text,
                excerpt=_excerpt(row.text, set()), score=1.0, coverage=1.0,
                reporting_date=row.reporting_date.isoformat(),
            ))
        if result.chunks:
            result.sufficient = True
            _log_result(result, "daily_report_summary")
            return result
    query_tokens = [term for term in tokenize(query_text) if term not in _QUERY_FILLER]
    query_text = " ".join(query_tokens)
    unigrams, bigrams, _ = term_counts(query_text)
    unigram_terms = set(unigrams)
    expanded = " ".join(_RELATED_TERMS.get(term, "") for term in query_tokens)
    related, _, _ = term_counts(expanded)
    query_terms = unigram_terms | set(bigrams) | set(related)
    if not unigram_terms:
        return result
    alternatives = {}
    for token in query_tokens:
        original, _, _ = term_counts(token)
        synonyms, _, _ = term_counts(_RELATED_TERMS.get(token, ""))
        for term in original:
            alternatives.setdefault(term, set()).update(synonyms)

    vectors = [dict(zip(row.embedding["i"], row.embedding["v"])) for row in rows]
    total = len(rows)
    average_length = sum(row.token_count for row in rows) / total or 1.0
    frequency = {term: sum(1 for vector in vectors if term in vector) for term in query_terms}
    idf = {
        term: math.log(1 + (total - count + 0.5) / (count + 0.5))
        for term, count in frequency.items()
    }
    weight_total = sum(idf[term] for term in unigram_terms) or 1.0

    scored = []
    for row, vector in zip(rows, vectors):
        norm = BM25_K1 * (1 - BM25_B + BM25_B * row.token_count / average_length)
        score = 0.0
        for term in query_terms:
            count = vector.get(term, 0)
            if count:
                weight = 0.35 if term in related and term not in unigram_terms else 1.0
                score += weight * idf[term] * count * (BM25_K1 + 1) / (count + norm)
        if score <= 0:
            continue
        if row.reporting_date in requested_dates:
            score *= 1.5
        exact_matches = sum(term in vector for term in unigram_terms)
        related_matches = {
            term for term in unigram_terms if term not in vector
            and any(alternative in vector for alternative in alternatives.get(term, ()))
        }
        matches = exact_matches + len(related_matches)
        coverage = (
            sum(idf[term] for term in unigram_terms if term in vector)
            + 0.65 * sum(idf[term] for term in related_matches)
        ) / weight_total
        if not exact_matches and not (_allow_related_only and related_matches):
            logger.debug("RAG reject document=%r page=%s reason=no_original_terms score=%.3f",
                         row.file_name, row.page_number, score)
            continue
        scored.append((score, coverage, row, matches))
    scored.sort(key=lambda item: (-item[0], item[2].document_id, item[2].page_number))

    selected = []
    seen_documents = set()
    if scored:
        for item in scored:
            if (item[2].document_id not in seen_documents
                    and item[0] >= scored[0][0] * 0.3 and item[1] >= 0.25):
                selected.append(item)
                seen_documents.add(item[2].document_id)
                if len(selected) == top_k:
                    break
        if top_k > 1:
            target = next(
                (item for item in scored
                 if item[2].reporting_date
                 and (not requested_dates or item[2].reporting_date in requested_dates)
                 and item[1] >= MIN_COVERAGE),
                None,
            )
            if target and target not in selected:
                if len(selected) == top_k:
                    selected[-1] = target
                else:
                    selected.append(target)
        for item in scored:
            if len(selected) == top_k:
                break
            if item not in selected:
                selected.append(item)
        selected.sort(key=lambda item: (-item[0], item[2].document_id, item[2].page_number))

    question_tokens = set(tokenize(question))
    for score, coverage, row, matches in selected:
        result.chunks.append(SourceChunk(
            chunk_id=row.id, document_id=row.document_id, document_name=row.file_name,
            category=row.category, page_number=row.page_number, text=row.text,
            excerpt=_excerpt(row.text, question_tokens), score=round(score, 4),
            coverage=round(coverage, 3),
            reporting_date=row.reporting_date.isoformat() if row.reporting_date else None,
        ))
    selected_ids = {row.id for _, _, row, _ in selected}
    combined_terms = set().union(*(
        vector.keys() for row, vector in zip(rows, vectors) if row.id in selected_ids
    ))
    combined_exact = {term for term in unigram_terms if term in combined_terms}
    combined_related = {
        term for term in unigram_terms - combined_exact
        if any(alt in combined_terms for alt in alternatives.get(term, ()))
    }
    combined_coverage = (
        sum(idf[term] for term in combined_exact)
        + 0.65 * sum(idf[term] for term in combined_related)
    ) / weight_total
    result.sufficient = bool(selected) and (
        len(combined_exact) + len(combined_related) >= min(2, len(unigram_terms))
        and combined_coverage >= MIN_COVERAGE
    )
    _log_result(result, f"keyword_ranking candidates={len(scored)}")
    if not result.sufficient:
        logger.debug("RAG rejected candidates: insufficient query coverage or matching terms")
    return result
