"""Bounded, inspectable scholarly retrieval; retrieved text is untrusted evidence.

Adapters retain records and query diagnostics. A successful query never establishes
exhaustive coverage. Network failures and unknown publication dates are explicit.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx

from .config import ResearchConfig
from .contracts import Evidence

MAX_RESPONSE_BYTES = 4_000_000
ARXIV_LOCK = threading.Lock()
ARXIV_LAST_REQUEST = 0.0
PUBMED_LOCK = threading.Lock()
PUBMED_LAST_REQUEST = 0.0
EUROPE_PMC_LOCK = threading.Lock()
EUROPE_PMC_LAST_REQUEST = 0.0
# Bounded transient-failure policy shared with the official-writer discovery worker.
# Keyless Semantic Scholar often needs more than three short waits before a 429 clears.
RETRY_ATTEMPTS = 5
MAX_BACKOFF_SECONDS = 90.0
MAX_QUERY_TERMS = 8
# Minimum polite spacing for NCBI E-utilities / Europe PMC without an API key.
PUBMED_MIN_INTERVAL = 0.4
EUROPE_PMC_MIN_INTERVAL = 0.25
# Query kinds. "title": exact lookups (citation audit, writer task foci and hints, review
# queries) are sent as written, as before. "topic": free text such as a hypothesis is
# reduced to salient terms before reaching a built-in provider.
TITLE_QUERY, TOPIC_QUERY = "title", "topic"
QUERY_KINDS = (TITLE_QUERY, TOPIC_QUERY)
ARXIV_REQUIRED_TERMS = 3

_STOPWORDS = frozenset(
    """a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing down during each
    either few for from further had has have having he her here hers him his how however i
    if in into is it its itself just let may me might more most must my no nor not now of
    off on once only or other our ours out over own per same shall she should so some such
    than that the their theirs them then there these they this those through thus to too
    under until up upon us very via was we were what when where whether which while who
    whom why will with within without would yet you your
    andnot approach based compared hypothesis hypothesize hypothesized improve improves
    improving method methods new novel paper propose proposed research result results show
    shows study surpass surpasses use used using versus vs whereas
    carrying certain person people makes make raising raises likely first generate then
    search literature supporting contradicting evidence""".split()
)
_CODE = frozenset("py ipynb json yaml yml csv txt cfg toml sh md pt pth pkl npy npz".split())
_CODE_TOKEN = re.compile(
    r"(?:[\w-]*[_/\\=<>{}()\[\]`$@]|^--?|://|\.(?:" + "|".join(sorted(_CODE)) + r")$|^\.)",
    re.IGNORECASE,
)
_NUMERIC = re.compile(r"[\d.,eE+-]+")
# Provider/model names and run-title decorations must never become literature keywords.
_CONFIG_TOKENS = frozenset(
    """deepseek openai anthropic google gemini claude gpt chatgpt gemma llama mistral qwen
    flash pro turbo opus sonnet haiku o1 o3 o4 kimi kimi-k2 grok xai metis scientisttwo
    autoresearch vllm ollama together fireworks openrouter replicate huggingface hf
    thinking reasoner chat completion completions tokens token context window out max
    temperature top-p topp provider model models api key keys preset presets""".split()
)
_TOKEN_BUDGET = re.compile(r"^\d+k$", re.IGNORECASE)
_RUN_METADATA_PAREN = re.compile(
    r"\((?:[^()]*\b(?:deepseek|openai|anthropic|gpt|claude|gemini|flash|pro|tokens?|out|"
    r"context|window|v\d+|\d+k)\b[^()]*)\)",
    re.IGNORECASE,
)


def query_terms(query: str, limit: int = MAX_QUERY_TERMS) -> list[str]:
    """Salient lower-case search terms from free text, in order of first appearance.

    Hypothesis-length text is reduced to at most ``limit`` terms: stopwords and research
    filler, punctuation, code/path tokens (``train.py``, ``learning_rate``) and number-only
    tokens are dropped. Hyphenated compounds are kept together as phrases.
    """
    terms: list[str] = []
    for chunk in query.split():
        stripped = chunk.strip(".,;:!?\"'“”‘’()[]{}")
        if not stripped or _CODE_TOKEN.search(stripped):
            continue
        for word in re.findall(r"[^\W_]+(?:-[^\W_]+)*", stripped):
            term = word.lower()
            if (
                term in _STOPWORDS
                or term in _CODE
                or term in _CONFIG_TOKENS
                or _TOKEN_BUDGET.fullmatch(term)
                or len(term) < 2
                or _NUMERIC.fullmatch(term)
                or term in terms
            ):
                continue
            terms.append(term)
    # Empty when nothing salient remains; callers then send the raw text and say so.
    return terms[:limit]


def _check_kind(kind: str) -> None:
    if kind not in QUERY_KINDS:
        raise ValueError(f"unknown query kind {kind!r}; expected one of {QUERY_KINDS}")


def keyword_query(query: str, kind: str = TOPIC_QUERY) -> str:
    """Plain-text provider query: titles unchanged, topics as salient keywords.

    Hyphens in keyword terms become spaces (Semantic Scholar matches nothing else). A topic
    with no salient term falls back to the raw text rather than resurrecting dropped tokens.
    Run-title decorations such as ``(DeepSeek, 64k out)`` are stripped before topic reduction
    so model/token metadata never becomes a Crossref or Semantic Scholar term.
    """
    _check_kind(kind)
    cleaned = strip_run_metadata(query) if kind == TOPIC_QUERY else query
    terms = query_terms(cleaned) if kind == TOPIC_QUERY else []
    if not terms:
        return cleaned[:1000] if kind == TOPIC_QUERY else query[:1000]
    return " ".join(term.replace("-", " ") for term in terms)


def strip_run_metadata(text: str) -> str:
    """Remove parenthetical run/config decorations from a title or free-text search string.

    Literature queries must come from the scientific brief, not from provider names, model
    ids, or output-token settings that operators sometimes embed in the run title.
    """
    cleaned = _RUN_METADATA_PAREN.sub(" ", text)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def biomedical_query(query: str, kind: str = TOPIC_QUERY) -> str:
    """PubMed / Europe PMC query text: keep hyphenated alleles; avoid over-AND-ing synonyms.

    Semantic Scholar needs hyphens flattened; NCBI and Europe PMC match ``HLA-A33`` and
    ``EV71`` better when the hyphen (or compact token) is preserved. Requiring every
    salient term with AND often zeroes PubMed (e.g. HLA-A33 AND enterovirus AND EV71),
    so the lead term is required and the rest form an OR group.
    """
    _check_kind(kind)
    cleaned = strip_run_metadata(query) if kind == TOPIC_QUERY else query
    if kind != TOPIC_QUERY:
        return cleaned[:1000]
    terms = query_terms(cleaned)
    if not terms:
        return cleaned[:1000]
    if len(terms) == 1:
        return terms[0][:1000]
    # Prefer hyphenated alleles / longer tokens as the required lead so broad words
    # like "class" do not dominate PubMed (which ANDs the lead against an OR group).
    lead_index = min(
        range(len(terms)),
        key=lambda i: (0 if "-" in terms[i] else 1, -len(terms[i]), i),
    )
    lead = terms[lead_index]
    rest = [term for i, term in enumerate(terms) if i != lead_index]
    return f"{lead} AND ({' OR '.join(rest)})"[:1000]


def arxiv_expression(query: str, kind: str = TOPIC_QUERY) -> str:
    """arXiv ``search_query``: a few required core terms plus an optional relevance group.

    AND-ing every word of a hypothesis sentence returns nothing; arXiv relevance ranking
    still uses the OR-group terms. Phrases are quoted; no user text becomes an operator.
    Title lookups (and topics with no salient term) keep the established conjunction.
    """
    _check_kind(kind)
    cleaned = strip_run_metadata(query) if kind == TOPIC_QUERY else query
    terms = query_terms(cleaned) if kind == TOPIC_QUERY else []
    if not terms:
        words = re.findall(r"[\w-]+", cleaned if kind == TOPIC_QUERY else query, flags=re.UNICODE)[:30]
        return " AND ".join(f"all:{word}" for word in words)
    fields = [f'all:"{term.replace("-", " ")}"' if "-" in term else f"all:{term}" for term in terms]
    required, optional = fields[:ARXIV_REQUIRED_TERMS], fields[ARXIV_REQUIRED_TERMS:]
    expression = " AND ".join(required)
    if optional:
        expression += " AND (" + " OR ".join(optional) + ")"
    return expression


def retry_decision(error: Exception, attempt: int, now: datetime | None = None) -> dict[str, Any]:
    """Whether a provider failure is transient and how long to wait before the next attempt.

    HTTP 429, 5xx and transport errors are transient. A numeric or HTTP-date Retry-After is
    honoured; otherwise, or when it is zero or already past, exponential backoff (2, 4, ...
    s) is the floor. Every wait, and the recorded Retry-After, is capped and finite.
    """
    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
    transient = isinstance(error, httpx.TransportError) or (
        status is not None and (status == 429 or status >= 500)
    )
    retry_after: float | None = None
    if isinstance(error, httpx.HTTPStatusError):
        header = error.response.headers.get("retry-after", "").strip()
        try:
            retry_after = float(header)
        except ValueError:
            try:
                moment = parsedate_to_datetime(header)
                current = now or datetime.now(UTC)
                retry_after = (moment - current).total_seconds()
            except (TypeError, ValueError, IndexError):
                retry_after = None
        if retry_after is not None:
            # NaN is unusable; infinity and huge values are clamped so reports stay valid JSON.
            retry_after = (
                None if math.isnan(retry_after) else min(max(retry_after, 0.0), MAX_BACKOFF_SECONDS)
            )
    backoff = 2.0 * 2 ** (attempt - 1)
    delay = min(MAX_BACKOFF_SECONDS, retry_after if retry_after else backoff)
    return {
        "transient": transient,
        "http_status": status,
        "retry_after": retry_after,
        "delay": delay,
    }


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self.ignored:
            self.ignored -= 1
        if tag in {"p", "div", "section", "tr", "h1", "h2", "h3", "li"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.ignored:
            self.parts.append(data)


def plain_text(value: str) -> str:
    parser = TextExtractor()
    parser.feed(value)
    return re.sub(r"[ \t]+", " ", "".join(parser.parts)).strip()


def _date(parts: list[int | None]) -> str:
    if not parts or not isinstance(parts[0], int) or not 1 <= parts[0] <= 9999:
        return ""
    # Uncertain dates use the end of the known interval to avoid cutoff leakage.
    year = parts[0]
    if len(parts) == 1 or not isinstance(parts[1], int):
        return f"{year:04d}-12-31"
    month = parts[1]
    if not 1 <= month <= 12:
        return ""
    import calendar

    day = (
        parts[2]
        if len(parts) > 2 and isinstance(parts[2], int)
        else calendar.monthrange(year, month)[1]
    )
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def _get(client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
    # Fixed API endpoints / allowlisted fulltext only, and no automatic redirects.
    with client.stream("GET", url, **kwargs) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("retrieval exceeded 4 MB response limit")
        headers = dict(response.headers)
        # iter_bytes() already decompresses; copying content-encoding would decode twice.
        headers.pop("content-encoding", None)
        headers.pop("content-length", None)
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=bytes(body),
            request=response.request,
        )


def _evidence(item: dict[str, Any]) -> Evidence:
    url = str(item.get("url", ""))
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        raise ValueError("reference URL must be public HTTP(S) without credentials")
    fields = {
        "title": str(item.get("title", "")),
        "url": url,
        "excerpt": str(item.get("excerpt", item.get("abstract", ""))),
        "abstract": str(item.get("abstract", item.get("excerpt", ""))),
        "provider": str(item.get("provider", "supplied")),
        "identifiers": item.get("identifiers", {}),
        "published_at": str(item.get("published_at", "")),
        "full_text": str(item.get("full_text", "")),
        "full_text_url": str(item.get("full_text_url", "")),
        "retrieval": item.get("retrieval", {}),
    }
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    # ID includes content: later retrievals cannot silently replace earlier evidence.
    return Evidence(
        id=digest[:16], content_hash=digest, retrieved_at=datetime.now(UTC).isoformat(), **fields
    )


@dataclass
class ProviderResult:
    papers: list[Evidence] = field(default_factory=list)
    total: int | None = None
    raw_response: str = ""
    endpoint: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


class PaperProvider(Protocol):
    name: str

    def search(self, query: str, count: int, cutoff: str) -> ProviderResult: ...


class CrossrefProvider:
    name = "crossref"

    def __init__(self, timeout: float = 30, endpoint: str = "https://api.crossref.org/works"):
        if endpoint != "https://api.crossref.org/works":
            raise ValueError("Crossref adapter requires https://api.crossref.org/works")
        self.timeout, self.endpoint = timeout, endpoint

    query_kinds = QUERY_KINDS

    @staticmethod
    def provider_query(query: str, kind: str = TITLE_QUERY) -> str:
        return keyword_query(query, kind)[:1000]

    def search(
        self, query: str, count: int, cutoff: str, kind: str = TITLE_QUERY
    ) -> ProviderResult:
        params: dict[str, Any] = {
            "query.bibliographic": self.provider_query(query, kind),
            "rows": min(count, 1000),
        }
        if cutoff:
            params["filter"] = f"until-pub-date:{cutoff}"
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = _get(client, self.endpoint, params=params)
        message = response.json()["message"]
        papers = []
        for item in message["items"]:
            abstract = plain_text(item.get("abstract", ""))
            dates = item.get("published", item.get("issued", {})).get("date-parts", [[]])
            papers.append(
                _evidence(
                    {
                        "title": " ".join(item.get("title", [])),
                        "url": item.get("URL", ""),
                        "abstract": abstract,
                        "provider": self.name,
                        "identifiers": {"doi": str(item.get("DOI", "")).lower()},
                        "published_at": _date(dates[0]),
                        "retrieval": {
                            "record": item,
                            "venue": " ".join(item.get("container-title", [])),
                            "content_level": "abstract" if abstract else "metadata",
                        },
                    }
                )
            )
        return ProviderResult(
            papers, message.get("total-results"), response.text, self.endpoint, params
        )


class SemanticScholarProvider:
    name = "semantic_scholar"
    endpoint = "https://api.semanticscholar.org/graph/v1/paper/search"

    def __init__(self, timeout: float = 30, api_key_env: str = "SEMANTIC_SCHOLAR_API_KEY"):
        self.timeout, self.api_key_env = timeout, api_key_env

    query_kinds = QUERY_KINDS

    @staticmethod
    def provider_query(query: str, kind: str = TITLE_QUERY) -> str:
        return keyword_query(query, kind)[:1000]

    def search(
        self, query: str, count: int, cutoff: str, kind: str = TITLE_QUERY
    ) -> ProviderResult:
        params: dict[str, Any] = {
            "query": self.provider_query(query, kind),
            "limit": min(count, 100),
            "fields": "title,abstract,url,externalIds,publicationDate,year,venue,authors,openAccessPdf",
        }
        if cutoff:
            params["publicationDateOrYear"] = f":{cutoff}"
        key = os.environ.get(self.api_key_env, "")
        headers = {"x-api-key": key} if key else {}
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = _get(client, self.endpoint, params=params, headers=headers)
        data = response.json()
        papers = []
        for item in data["data"]:
            ids = {k.lower(): str(v) for k, v in (item.get("externalIds") or {}).items()}
            abstract = item.get("abstract") or ""
            papers.append(
                _evidence(
                    {
                        "title": item["title"],
                        "url": item.get("url")
                        or f"https://www.semanticscholar.org/paper/{item['paperId']}",
                        "provider": self.name,
                        "identifiers": ids,
                        "abstract": abstract,
                        "published_at": item.get("publicationDate")
                        or (_date([item["year"]]) if item.get("year") else ""),
                        "retrieval": {
                            "record": item,
                            "venue": item.get("venue", ""),
                            "content_level": "abstract" if abstract else "metadata",
                            "open_access_pdf": (item.get("openAccessPdf") or {}).get("url", ""),
                        },
                    }
                )
            )
        return ProviderResult(papers, data.get("total"), response.text, self.endpoint, params)


class ArxivProvider:
    name = "arxiv"
    endpoint = "https://export.arxiv.org/api/query"

    def __init__(self, timeout: float = 30):
        self.timeout = timeout

    query_kinds = QUERY_KINDS

    @staticmethod
    def provider_query(query: str, kind: str = TITLE_QUERY) -> str:
        return arxiv_expression(query, kind)

    def search(
        self, query: str, count: int, cutoff: str, kind: str = TITLE_QUERY
    ) -> ProviderResult:
        # Free-text queries must not inject arXiv query-language operators.
        expression = self.provider_query(query, kind)
        if cutoff:
            expression += f" AND submittedDate:[000001010000 TO {cutoff.replace('-', '')}2359]"
        params = {"search_query": expression, "max_results": min(count, 100), "sortBy": "relevance"}
        global ARXIV_LAST_REQUEST
        with ARXIV_LOCK:
            delay = 3 - (time.monotonic() - ARXIV_LAST_REQUEST)
            if delay > 0:
                time.sleep(delay)
            try:
                with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
                    response = _get(client, self.endpoint, params=params)
            finally:
                ARXIV_LAST_REQUEST = time.monotonic()
        if "<!DOCTYPE" in response.text.upper() or "<!ENTITY" in response.text.upper():
            raise ValueError("unsafe XML declaration in arXiv response")
        root = ET.fromstring(response.text)  # noqa: S314 - DTD/entities rejected above.
        ns = {"a": "http://www.w3.org/2005/Atom", "o": "http://a9.com/-/spec/opensearch/1.1/"}
        papers = []
        for item in root.findall("a:entry", ns):
            url = item.findtext("a:id", "", ns).replace("http://", "https://", 1)
            if "arxiv.org/api/errors" in url:
                raise ValueError("arXiv rejected the search query")
            arxiv_id = url.split("/abs/")[-1]
            abstract = item.findtext("a:summary", "", ns).strip()
            papers.append(
                _evidence(
                    {
                        "title": " ".join(item.findtext("a:title", "", ns).split()),
                        "url": url,
                        "abstract": abstract,
                        "provider": self.name,
                        "identifiers": {"arxiv": arxiv_id},
                        "published_at": item.findtext("a:published", "", ns)[:10],
                        "retrieval": {
                            "record": ET.tostring(item, encoding="unicode"),
                            "venue": "arXiv",
                            "updated_at": item.findtext("a:updated", "", ns)[:10],
                            "content_level": "abstract",
                        },
                    }
                )
            )
        total = root.findtext("o:totalResults", "", ns)
        return ProviderResult(
            papers, int(total) if total else None, response.text, self.endpoint, params
        )


def _polite_get(
    lock: threading.Lock,
    last_attr: str,
    min_interval: float,
    client_timeout: float,
    url: str,
    **kwargs: Any,
) -> httpx.Response:
    """Space successive calls to a rate-limited public API and perform the GET."""
    globals_dict = globals()
    with lock:
        delay = min_interval - (time.monotonic() - globals_dict[last_attr])
        if delay > 0:
            time.sleep(delay)
        try:
            with httpx.Client(timeout=client_timeout, follow_redirects=False) as client:
                return _get(client, url, **kwargs)
        finally:
            globals_dict[last_attr] = time.monotonic()


class PubMedProvider:
    """NCBI E-utilities PubMed search (esearch + efetch). No API key required for light use."""

    name = "pubmed"
    esearch_endpoint = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    efetch_endpoint = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

    def __init__(self, timeout: float = 30, email: str = "metis-literature@localhost"):
        self.timeout, self.email = timeout, email

    query_kinds = QUERY_KINDS

    @staticmethod
    def provider_query(query: str, kind: str = TITLE_QUERY) -> str:
        return biomedical_query(query, kind)

    def search(
        self, query: str, count: int, cutoff: str, kind: str = TITLE_QUERY
    ) -> ProviderResult:
        term = self.provider_query(query, kind)
        if cutoff:
            # PubMed date range filter: publications on or before the cutoff day.
            term = (
                f"({term}) AND "
                f"(0001/01/01[Date - Publication] : {cutoff.replace('-', '/')}[Date - Publication])"
            )
        params: dict[str, Any] = {
            "db": "pubmed",
            "term": term,
            "retmax": min(count, 100),
            "retmode": "json",
            "sort": "relevance",
            "tool": "metis",
            "email": self.email,
        }
        response = _polite_get(
            PUBMED_LOCK, "PUBMED_LAST_REQUEST", PUBMED_MIN_INTERVAL, self.timeout,
            self.esearch_endpoint, params=params,
        )
        payload = response.json()
        ids = payload.get("esearchresult", {}).get("idlist", []) or []
        total_raw = payload.get("esearchresult", {}).get("count")
        total = int(total_raw) if total_raw not in (None, "") else None
        papers: list[Evidence] = []
        raw_parts = [response.text]
        if ids:
            fetch_params = {
                "db": "pubmed",
                "id": ",".join(ids[: min(count, 100)]),
                "retmode": "xml",
                "rettype": "abstract",
                "tool": "metis",
                "email": self.email,
            }
            fetch = _polite_get(
                PUBMED_LOCK, "PUBMED_LAST_REQUEST", PUBMED_MIN_INTERVAL, self.timeout,
                self.efetch_endpoint, params=fetch_params,
            )
            raw_parts.append(fetch.text)
            if "<!DOCTYPE" in fetch.text.upper() and "<!ENTITY" in fetch.text.upper():
                raise ValueError("unsafe XML declaration in PubMed response")
            # NCBI PubMed XML has no external DTD entities we need; reject ENTITY decls above.
            root = ET.fromstring(fetch.text)  # noqa: S314
            for article in root.findall(".//PubmedArticle"):
                papers.append(self._parse_article(article))
        return ProviderResult(
            papers,
            total,
            "\n".join(raw_parts),
            self.esearch_endpoint,
            params,
        )

    def _parse_article(self, article: ET.Element) -> Evidence:
        medline = article.find("MedlineCitation")
        article_node = medline.find("Article") if medline is not None else None
        pmid = (medline.findtext("PMID") if medline is not None else None) or ""
        title = ""
        if article_node is not None:
            title_node = article_node.find("ArticleTitle")
            if title_node is not None:
                title = " ".join("".join(title_node.itertext()).split())
        abstracts = []
        if article_node is not None:
            for node in article_node.findall(".//AbstractText"):
                label = node.attrib.get("Label")
                chunk = "".join(node.itertext()).strip()
                if not chunk:
                    continue
                abstracts.append(f"{label}: {chunk}" if label else chunk)
        abstract = plain_text("\n".join(abstracts))
        doi = ""
        pubmed_data = article.find("PubmedData")
        if pubmed_data is not None:
            for article_id in pubmed_data.findall(".//ArticleId"):
                if article_id.attrib.get("IdType") == "doi" and article_id.text:
                    doi = article_id.text.lower().strip()
                    break
        published = ""
        if article_node is not None:
            pub = article_node.find("Journal/JournalIssue/PubDate")
            if pub is not None:
                year = pub.findtext("Year")
                month = pub.findtext("Month")
                day = pub.findtext("Day")
                month_map = {
                    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
                    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
                }
                month_n = None
                if month:
                    month_n = int(month) if month.isdigit() else month_map.get(month[:3].title())
                parts = [int(year) if year and year.isdigit() else None, month_n]
                if day and day.isdigit():
                    parts.append(int(day))
                published = _date(parts)
        url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "https://pubmed.ncbi.nlm.nih.gov/"
        identifiers: dict[str, str] = {}
        if pmid:
            identifiers["pmid"] = pmid
        if doi:
            identifiers["doi"] = doi
        return _evidence(
            {
                "title": title or f"PubMed {pmid}",
                "url": url,
                "abstract": abstract,
                "provider": self.name,
                "identifiers": identifiers,
                "published_at": published,
                "retrieval": {
                    "record": {"pmid": pmid, "doi": doi},
                    "venue": "PubMed",
                    "content_level": "abstract" if abstract else "metadata",
                },
            }
        )


class EuropePMCProvider:
    """Europe PMC REST search; returns abstracts and open-access full-text URLs when present."""

    name = "europe_pmc"
    endpoint = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

    def __init__(self, timeout: float = 45):
        self.timeout = timeout

    query_kinds = QUERY_KINDS

    @staticmethod
    def provider_query(query: str, kind: str = TITLE_QUERY) -> str:
        return biomedical_query(query, kind)

    def search(
        self, query: str, count: int, cutoff: str, kind: str = TITLE_QUERY
    ) -> ProviderResult:
        expression = self.provider_query(query, kind)
        if cutoff:
            expression = f"({expression}) AND (FIRST_PDATE:[0001-01-01 TO {cutoff}])"
        params: dict[str, Any] = {
            "query": expression,
            "format": "json",
            "pageSize": min(count, 100),
            "resultType": "core",
        }
        response = _polite_get(
            EUROPE_PMC_LOCK, "EUROPE_PMC_LAST_REQUEST", EUROPE_PMC_MIN_INTERVAL, self.timeout,
            self.endpoint, params=params,
        )
        data = response.json()
        papers: list[Evidence] = []
        for item in data.get("resultList", {}).get("result", []) or []:
            abstract = plain_text(item.get("abstractText") or "")
            doi = str(item.get("doi") or "").lower().strip()
            pmid = str(item.get("pmid") or "").strip()
            pmcid = str(item.get("pmcid") or "").strip()
            identifiers: dict[str, str] = {}
            if doi:
                identifiers["doi"] = doi
            if pmid:
                identifiers["pmid"] = pmid
            if pmcid:
                identifiers["pmcid"] = pmcid
            full_text_url = ""
            urls = ((item.get("fullTextUrlList") or {}).get("fullTextUrl") or [])
            # Prefer open-access / PDF links when Europe PMC lists them.
            for entry in urls:
                candidate = str(entry.get("url") or "")
                style = str(entry.get("documentStyle") or "").lower()
                availability = str(entry.get("availability") or "").lower()
                if not candidate:
                    continue
                if "pdf" in style or "open" in availability or entry.get("availabilityCode") == "OA":
                    full_text_url = candidate
                    break
            if not full_text_url and urls:
                full_text_url = str(urls[0].get("url") or "")
            published = str(item.get("firstPublicationDate") or item.get("pubYear") or "")
            if published and len(published) == 4 and published.isdigit():
                published = _date([int(published)])
            source_id = str(item.get("id") or pmid or doi or "unknown")
            url = (
                f"https://europepmc.org/article/{item.get('source', 'MED')}/{source_id}"
                if source_id != "unknown"
                else (f"https://doi.org/{doi}" if doi else "https://europepmc.org/")
            )
            papers.append(
                _evidence(
                    {
                        "title": " ".join(str(item.get("title") or "").split()),
                        "url": url,
                        "abstract": abstract,
                        "provider": self.name,
                        "identifiers": identifiers,
                        "published_at": published[:10] if published else "",
                        "full_text_url": full_text_url,
                        "retrieval": {
                            "record": {
                                "id": item.get("id"),
                                "source": item.get("source"),
                                "isOpenAccess": item.get("isOpenAccess"),
                                "fullTextUrlList": item.get("fullTextUrlList"),
                            },
                            "venue": item.get("journalTitle") or "Europe PMC",
                            "content_level": "abstract" if abstract else "metadata",
                            "open_access": str(item.get("isOpenAccess") or ""),
                            "full_text_url": full_text_url,
                        },
                    }
                )
            )
        total = data.get("hitCount")
        return ProviderResult(
            papers,
            int(total) if total is not None else None,
            response.text,
            self.endpoint,
            params,
        )


def _aliases(evidence: Evidence) -> set[str]:
    identifiers = {key.lower(): value.lower() for key, value in evidence.identifiers.items()}
    aliases = {"url:" + evidence.url.rstrip("/").lower().replace("http://", "https://")}
    # A canonical record can outlive the query that connected DOI/arXiv aliases.
    # Retain every connection when it passes through a cache or persisted state.
    aliases.update(evidence.retrieval.get("identity_aliases", []))
    for key in ("doi", "arxiv", "pmid", "pmcid"):
        if identifiers.get(key):
            value = identifiers[key]
            if key == "arxiv":
                value = re.sub(r"v\d+$", "", value)
            aliases.add(f"{key}:{value}")
    return aliases


def _unique_papers(evidence: list[Evidence]) -> list[Evidence]:
    """Join papers through any shared DOI/arXiv identity, including bridge records."""
    groups: list[tuple[set[str], list[Evidence]]] = []
    for item in evidence:
        aliases, members = _aliases(item), [item]
        separate = []
        for known, papers in groups:
            if known & aliases:
                aliases.update(known)
                members.extend(papers)
            else:
                separate.append((known, papers))
        groups = [*separate, (aliases, members)]
    return [_merge_paper(aliases, papers) for aliases, papers in groups]


def _merge_paper(aliases: set[str], papers: list[Evidence]) -> Evidence:
    if len(papers) == 1:
        return papers[0]
    # Never label supplied content as independently inspected. Keep the best
    # external observation even when a supplied duplicate has a longer full text.
    chosen = max(
        papers,
        key=lambda item: (item.provider != "supplied", len(item.full_text), len(item.abstract)),
    )
    identifiers: dict[str, str] = {}
    sources: dict[str, dict[str, Any]] = {}
    for paper in [chosen, *papers]:
        for key, value in paper.identifiers.items():
            identifiers.setdefault(key.lower(), value)
        previous = paper.retrieval.get("merged_sources")
        if previous is None:
            previous = [
                {
                    "id": paper.id,
                    "content_hash": paper.content_hash,
                    "provider": paper.provider,
                    "url": paper.url,
                    "identifiers": paper.identifiers,
                    "published_at": paper.published_at,
                    "retrieval": paper.retrieval,
                }
            ]
        for source in previous:
            # Flatten repeat merges rather than nesting canonical observations.
            sources[json.dumps(source, sort_keys=True)] = source
    data = chosen.model_dump()
    data["identifiers"] = identifiers
    data["retrieval"] = {
        **chosen.retrieval,
        "identity_aliases": sorted(aliases),
        "merged_sources": [sources[key] for key in sorted(sources)],
        "content_source_id": chosen.retrieval.get("content_source_id", chosen.id),
    }
    # Merging changes evidence content/provenance, so issue a matching new hash/ID.
    return _evidence(data)


class Literature:
    def __init__(self, config: ResearchConfig, providers: list[PaperProvider] | None = None):
        self.config = config
        options = config.literature
        available: dict[str, PaperProvider] = {
            "crossref": CrossrefProvider(options.timeout_seconds, config.search_endpoint),
            "semantic_scholar": SemanticScholarProvider(
                options.timeout_seconds, options.semantic_scholar_api_key_env
            ),
            "arxiv": ArxivProvider(options.timeout_seconds),
            "pubmed": PubMedProvider(options.timeout_seconds),
            "europe_pmc": EuropePMCProvider(options.timeout_seconds),
        }
        self.providers = (
            providers if providers is not None else [available[name] for name in options.providers]
        )
        self.search_history: list[dict[str, Any]] = []
        self.last_report: dict[str, Any] = {}
        self._cache: dict[tuple[str, int, str, str], list[Evidence]] = {}
        self._lock = threading.RLock()
        self.publication_cutoff = options.publication_cutoff
        # Injectable for deterministic tests; waits are bounded by retry_decision.
        self.sleep: Callable[[float], None] = time.sleep

    def behavior_identity(self) -> dict[str, Any]:
        """Describe actual retrieval dependencies, including injected providers."""
        from .behavior import extension_manifest

        providers: dict[str, Any] = {}
        for index, provider in enumerate(self.providers):
            if type(provider) is CrossrefProvider:
                settings: dict[str, Any] = {
                    "timeout": provider.timeout,
                    "endpoint": provider.endpoint,
                }
            elif type(provider) is SemanticScholarProvider:
                settings = {"timeout": provider.timeout, "api_key_env": provider.api_key_env}
            elif type(provider) is ArxivProvider:
                settings = {"timeout": provider.timeout}
            elif type(provider) is PubMedProvider:
                settings = {"timeout": provider.timeout, "email": provider.email}
            elif type(provider) is EuropePMCProvider:
                settings = {"timeout": provider.timeout}
            else:
                providers[str(index)] = extension_manifest({"provider": provider}, strict=True)
                continue
            providers[str(index)] = {
                "implementation": type(provider).__name__,
                "settings": settings,
            }
        return {
            "configuration": self.config.model_dump(mode="json", exclude={"budget"}),
            "providers": providers,
            "publication_cutoff": self.publication_cutoff,
        }

    def search(self, query: str, count: int = 40, kind: str = TITLE_QUERY) -> list[Evidence]:
        found = [self._evidence(item) for item in self.config.references]
        external = self.search_external(query, count, kind)
        if self.publication_cutoff:
            found = [
                e for e in found if e.published_at and e.published_at <= self.publication_cutoff
            ]
        return _unique_papers([*found, *external])

    def search_topic(self, query: str, count: int = 40) -> list[Evidence]:
        """Search free-text topics (hypotheses, objectives) by salient keywords."""
        return self.search(query, count, TOPIC_QUERY)

    def search_external(
        self, query: str, count: int = 40, kind: str = TITLE_QUERY
    ) -> list[Evidence]:
        """Search independent providers; returned supplied corpus is never self-verification.

        ``kind="title"`` (default) sends the text as written, for exact lookups such as
        citation titles. ``kind="topic"`` lets built-in providers send salient keywords.
        """
        _check_kind(kind)
        with self._lock:
            return self._search_external(query, count, kind)

    def _search_external(self, query: str, count: int, kind: str) -> list[Evidence]:
        cutoff = self.publication_cutoff
        if cutoff:
            date.fromisoformat(cutoff)
        options = self.config.literature
        limit = min(count, options.max_results)
        if limit < 1 or not query.strip():
            raise ValueError("literature search requires a query and positive limit")
        report: dict[str, Any] = {
            "query": query,
            "query_kind": kind,
            # Built-in providers send this plain-text form; exact per-provider queries are in
            # providers[].provider_query.
            "keyword_query": keyword_query(query, kind),
            "cutoff": cutoff,
            "retrieved_at": datetime.now(UTC).isoformat(),
            "limit": limit,
            "results_per_provider": options.results_per_provider,
            "providers": [],
            "evidence_ids": [],
            "excluded": [],
            "limitations": [],
            "exhaustive": False,
        }
        self.last_report = report
        self.search_history.append(report)
        if not self.config.search_enabled:
            report["limitations"].append(
                "external search disabled; novelty and independent citation verification are unverified"
            )
            return []
        if kind == TOPIC_QUERY and not query_terms(query):
            report["limitations"].append(
                "topic query has no salient terms after filtering; raw text was sent"
            )
        cache_key = (query, limit, cutoff, kind)
        if cache_key in self._cache:
            cached = self._cache[cache_key]
            report.update({"cached": True, "evidence_ids": [e.id for e in cached]})
            report["limitations"].append(
                "cached bounded search; see original report for provider failures"
            )
            return cached
        candidates: list[Evidence] = []
        for provider in self.providers:
            detail: dict[str, Any] = {"provider": provider.name, "status": "failed"}
            # Recorded before the request, so failed providers keep their exact query too.
            # Providers without query kinds (injected adapters) receive the raw text.
            detail["provider_query"] = (
                provider.provider_query(query, kind)  # type: ignore[attr-defined]
                if kind in getattr(provider, "query_kinds", ())
                else query
            )
            report["providers"].append(detail)
            try:
                response = self._provider_search(
                    provider, query, min(limit, options.results_per_provider), cutoff, detail, kind
                )
                detail.update(
                    {
                        "status": "completed",
                        "returned": len(response.papers),
                        "total": response.total,
                        "endpoint": response.endpoint,
                        "parameters": response.parameters,
                        "raw_response": response.raw_response,
                        "response_sha256": hashlib.sha256(
                            response.raw_response.encode()
                        ).hexdigest(),
                    }
                )
                if response.total is None or response.total > len(response.papers):
                    report["limitations"].append(
                        f"{provider.name}: bounded first-page search; more or unknown total results"
                    )
                for evidence in response.papers:
                    reason = ""
                    if cutoff and (not evidence.published_at or evidence.published_at > cutoff):
                        reason = (
                            "missing publication date"
                            if not evidence.published_at
                            else "after publication cutoff"
                        )
                    # A post-cutoff revision can change abstracts as well as full text.
                    if cutoff and evidence.retrieval.get("updated_at", "") > cutoff:
                        reason = "retrieved revision updated after publication cutoff"
                    if reason:
                        report["excluded"].append(
                            {"reason": reason, "evidence": evidence.model_dump()}
                        )
                        continue
                    candidates.append(evidence)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ET.ParseError) as error:
                # Never persist request headers or credentials in exception messages.
                detail["error"] = type(error).__name__
                if isinstance(error, httpx.HTTPStatusError):
                    detail["http_status"] = error.response.status_code
                report["limitations"].append(
                    f"{provider.name}: retrieval failed ({detail['error']})"
                )
        unique = _unique_papers(candidates)
        papers = unique[:limit]
        if len(unique) > limit:
            report["limitations"].append("merged results truncated to configured max_results")
        if options.full_text:
            for index, paper in enumerate(papers[: options.max_full_text_papers]):
                papers[index] = self.inspect(paper)
        report["evidence_ids"] = [e.id for e in papers]
        report["content_counts"] = {
            level: sum(bool(getattr(e, level)) for e in papers)
            for level in ("abstract", "full_text")
        }
        if len(papers) < 3:
            report["limitations"].append(
                "fewer than three independent references: insufficient for a novelty conclusion"
            )
        if not any(e.abstract or e.full_text for e in papers):
            report["limitations"].append(
                "no inspectable abstract/full text; metadata alone cannot support novelty"
            )
        self._cache[cache_key] = papers
        return papers

    def _provider_search(
        self,
        provider: PaperProvider,
        query: str,
        count: int,
        cutoff: str,
        detail: dict[str, Any],
        kind: str = TITLE_QUERY,
    ) -> ProviderResult:
        """Bounded retries for 429/5xx/transport failures; every wait is recorded."""

        def call() -> ProviderResult:
            if kind in getattr(provider, "query_kinds", ()):
                return provider.search(query, count, cutoff, kind=kind)  # type: ignore[call-arg]
            return provider.search(query, count, cutoff)

        if getattr(provider, "handles_backoff", False):
            # The caller's wrapper already spaces, retries and records this provider.
            return call()
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                return call()
            except (httpx.HTTPStatusError, httpx.TransportError) as error:
                decision = retry_decision(error, attempt)
                final = not decision["transient"] or attempt == RETRY_ATTEMPTS
                detail.setdefault("backoff", []).append(
                    {
                        "attempt": attempt,
                        "error": type(error).__name__,
                        "http_status": decision["http_status"],
                        "retry_after": decision["retry_after"],
                        "wait_seconds": 0.0 if final else decision["delay"],
                        "gave_up": final,
                    }
                )
                if final:
                    raise
                self.sleep(decision["delay"])
        raise AssertionError("unreachable")

    def inspect(self, evidence: Evidence) -> Evidence:
        """Retrieve arXiv HTML full text only; no model-controlled arbitrary URL fetching."""
        data = evidence.model_dump()
        retrieval = dict(evidence.retrieval)
        arxiv_id = evidence.identifiers.get("arxiv", "")
        if not arxiv_id or not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z-]+/\d{7})(?:v\d+)?", arxiv_id):
            retrieval["full_text_status"] = "unavailable: no supported open full-text identifier"
        elif self.publication_cutoff and not re.search(r"v\d+$", arxiv_id):
            retrieval["full_text_status"] = (
                "unverified: unversioned full text excluded under publication cutoff"
            )
        else:
            url = f"https://arxiv.org/html/{arxiv_id}"
            try:
                with httpx.Client(
                    timeout=self.config.literature.timeout_seconds, follow_redirects=False
                ) as client:
                    response = _get(client, url)
                text = plain_text(response.text)
                if len(text) < 500:
                    raise ValueError("full text unavailable or too short")
                maximum = self.config.literature.max_full_text_chars
                data.update(full_text=text[:maximum], full_text_url=url)
                retrieval.update(
                    full_text_status="retrieved",
                    full_text_sha256=hashlib.sha256(response.content).hexdigest(),
                    full_text_truncated=len(text) > maximum,
                    full_text_original_chars=len(text),
                    content_level="full_text",
                )
            except (httpx.HTTPError, ValueError) as error:
                retrieval["full_text_status"] = f"unavailable: {type(error).__name__}"
        data["retrieval"] = retrieval
        return _evidence(data)

    @staticmethod
    def _evidence(item: dict[str, Any]) -> Evidence:
        return _evidence(item)


def novelty_coverage(
    evidence: list[Evidence], reports: list[dict[str, Any]], minimum: int = 3
) -> dict[str, Any]:
    """A minimum evidence gate, explicitly not a claim of exhaustive novelty search."""
    # Deduplicate before testing content: a metadata-only record may be the
    # DOI/arXiv bridge joining two otherwise inspectable copies.
    external = _unique_papers([e for e in evidence if e.provider != "supplied"])
    substantive = [e for e in external if e.abstract or e.full_text or e.excerpt]
    errors = [
        p
        for report in reports
        for p in report.get("providers", [])
        if p.get("status") != "completed"
    ]
    return {
        "sufficient_for_assessment": len(substantive) >= minimum and bool(reports),
        "independent_papers": len(external),
        "inspectable_papers": len(substantive),
        "provider_failures": errors,
        "exhaustive": False,
        "limits": [item for report in reports for item in report.get("limitations", [])],
    }
