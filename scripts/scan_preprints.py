#!/usr/bin/env python3
"""Scan arXiv and bioRxiv preprints and rank them for lab relevance."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import feedparser
import requests
import yaml

FETCH_TIMEOUT_SECONDS = 45
FETCH_MAX_ATTEMPTS = 4
FETCH_BACKOFF_SECONDS = 10
FETCH_CACHE_TTL_SECONDS = 6 * 60 * 60
FETCH_CACHE_DIR = ".cache/preprint-scanner/http"

# Politeness: arXiv documents ~1 request per 3s. A 429 from their edge means we
# must wait substantially, not hammer through four quick retries.
FETCH_MIN_INTERVAL_SECONDS = 3.0
FETCH_RATE_LIMIT_BACKOFF_SECONDS = 60
FETCH_BACKOFF_CAP_SECONDS = 300

# arXiv's OAI-PMH endpoint is built for date-range harvesting and is not behind
# the search API's rate limiter.
ARXIV_OAI_URL = "https://oaipmh.arxiv.org/oai"
ARXIV_OAI_SETS = ("cs", "stat", "q-bio")
OAI_NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "arx": "http://arxiv.org/OAI/arXiv/",
}

# Fallback preprint index used when bioRxiv's own API returns nothing.
EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "into",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "their",
    "this",
    "to",
    "with",
    "we",
    "our",
    "using",
    "use",
}
TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9-]{2,}")
CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", flags=re.IGNORECASE | re.DOTALL)
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
BIORXIV_VERSION_ID_RE = re.compile(r"^biorxiv:(?P<doi>.+):v(?P<version>\d+)$", flags=re.IGNORECASE)
ARXIV_VERSION_SUFFIX_RE = re.compile(r"^(?P<core>.+?)v(?P<version>\d+)$", flags=re.IGNORECASE)
SCORING_SCHEMA = {
    "type": "object",
    "properties": {
        "papers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "paper_id": {"type": "string"},
                    "interest_score": {"type": "number"},
                },
                "required": ["paper_id", "interest_score"],
            },
        }
    },
    "required": ["papers"],
}
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "papers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "paper_id": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["paper_id", "summary"],
            },
        }
    },
    "required": ["papers"],
}


@dataclass
class Paper:
    paper_id: str
    source: str
    title: str
    abstract: str
    authors: list[str]
    published: datetime
    url: str
    heuristic_score: float = 0.0
    interest_score: float = 0.0
    summary: str = ""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/lab_profile.yaml")
    parser.add_argument("--lab-description")
    parser.add_argument("--days-back", type=int)
    parser.add_argument("--max-arxiv", type=int)
    parser.add_argument("--max-biorxiv", type=int)
    parser.add_argument("--prefilter-size", type=int)
    parser.add_argument("--max-interesting", type=int)
    parser.add_argument("--min-score", type=float)
    parser.add_argument("--ollama-model", "--model", dest="ollama_model")
    parser.add_argument("--ollama-url")
    parser.add_argument("--ollama-timeout", type=int)
    parser.add_argument("--ollama-reprompt-attempts", type=int)
    parser.add_argument("--local-llm-url")
    parser.add_argument("--local-llm-model")
    parser.add_argument("--arxiv-user-agent")
    parser.add_argument("--arxiv-contact-email")
    parser.add_argument("--cache-dir")
    parser.add_argument("--fetch-cache-ttl-seconds", type=int)
    parser.add_argument("--output", default="reports/preprint-report.md")
    parser.add_argument("--json-output", default="reports/preprint-report.json")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def load_config(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a mapping: {path}")
    return data


def merged_settings(args: argparse.Namespace, config: dict[str, Any]) -> dict[str, Any]:
    defaults = {
        "days_back": 7,
        "max_arxiv": 300,
        "max_biorxiv": 300,
        "prefilter_size": 40,
        "max_interesting": 10,
        "min_score": 60.0,
        "ollama_model": "llama3.1:latest",
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_timeout": 90,
        "ollama_reprompt_attempts": 2,
        "local_llm_url": "http://localhost:8000",
        "local_llm_model": "Qwen3.8-27B-8bit",
        "local_llm_api_key": "",
        "arxiv_user_agent": "",
        "arxiv_oai_sets": list(ARXIV_OAI_SETS),
        "arxiv_contact_email": "",
        "cache_dir": FETCH_CACHE_DIR,
        "fetch_cache_ttl_seconds": FETCH_CACHE_TTL_SECONDS,
    }

    settings = dict(defaults)
    settings.update({k: v for k, v in config.items() if v is not None})
    if "model" in config and "ollama_model" not in config and config.get("model"):
        settings["ollama_model"] = config["model"]

    cli_values = {
        "lab_description": args.lab_description,
        "days_back": args.days_back,
        "max_arxiv": args.max_arxiv,
        "max_biorxiv": args.max_biorxiv,
        "prefilter_size": args.prefilter_size,
        "max_interesting": args.max_interesting,
        "min_score": args.min_score,
        "ollama_model": args.ollama_model,
        "ollama_url": args.ollama_url,
        "ollama_timeout": args.ollama_timeout,
        "ollama_reprompt_attempts": args.ollama_reprompt_attempts,
        "local_llm_url": args.local_llm_url,
        "local_llm_model": args.local_llm_model,
        "arxiv_user_agent": args.arxiv_user_agent,
        "arxiv_contact_email": args.arxiv_contact_email,
        "cache_dir": args.cache_dir,
        "fetch_cache_ttl_seconds": args.fetch_cache_ttl_seconds,
    }
    settings.update({k: v for k, v in cli_values.items() if v is not None})

    env_lab = os.getenv("LAB_DESCRIPTION")
    if env_lab and not settings.get("lab_description"):
        settings["lab_description"] = env_lab
    env_ollama_model = os.getenv("OLLAMA_MODEL")
    if env_ollama_model:
        settings["ollama_model"] = env_ollama_model
    env_ollama_url = os.getenv("OLLAMA_URL") or os.getenv("OLLAMA_BASE_URL")
    if env_ollama_url:
        settings["ollama_url"] = env_ollama_url
    env_local_llm_url = os.getenv("LOCAL_LLM_URL")
    if env_local_llm_url:
        settings["local_llm_url"] = env_local_llm_url
    env_local_llm_model = os.getenv("LOCAL_LLM_MODEL")
    if env_local_llm_model:
        settings["local_llm_model"] = env_local_llm_model
    env_local_llm_api_key = os.getenv("LOCAL_LLM_API_KEY")
    if env_local_llm_api_key:
        settings["local_llm_api_key"] = env_local_llm_api_key
    env_ollama_reprompts = os.getenv("OLLAMA_REPROMPT_ATTEMPTS")
    if env_ollama_reprompts:
        try:
            settings["ollama_reprompt_attempts"] = max(0, int(env_ollama_reprompts))
        except ValueError:
            logging.warning("Invalid OLLAMA_REPROMPT_ATTEMPTS value %r; using configured default", env_ollama_reprompts)
    env_arxiv_oai_sets = os.getenv("ARXIV_OAI_SETS")
    if env_arxiv_oai_sets:
        parsed_sets = [s.strip() for s in env_arxiv_oai_sets.split(",") if s.strip()]
        if parsed_sets:
            settings["arxiv_oai_sets"] = parsed_sets
    env_arxiv_user_agent = os.getenv("ARXIV_USER_AGENT")
    if env_arxiv_user_agent:
        settings["arxiv_user_agent"] = env_arxiv_user_agent
    env_arxiv_contact = os.getenv("ARXIV_CONTACT_EMAIL")
    if env_arxiv_contact:
        settings["arxiv_contact_email"] = env_arxiv_contact
    env_cache_dir = os.getenv("PREPRINT_CACHE_DIR")
    if env_cache_dir:
        settings["cache_dir"] = env_cache_dir
    env_fetch_cache_ttl = os.getenv("FETCH_CACHE_TTL_SECONDS")
    if env_fetch_cache_ttl:
        try:
            settings["fetch_cache_ttl_seconds"] = max(0, int(env_fetch_cache_ttl))
        except ValueError:
            logging.warning(
                "Invalid FETCH_CACHE_TTL_SECONDS value %r; using configured default",
                env_fetch_cache_ttl,
            )

    if not settings.get("lab_description"):
        raise ValueError(
            "Missing lab description. Set LAB_DESCRIPTION, --lab-description, or config/lab_profile.yaml"
        )

    return settings


def tokenize(text: str) -> set[str]:
    tokens = {m.group(0).lower() for m in TOKEN_RE.finditer(text)}
    return {token for token in tokens if token not in STOPWORDS}


def heuristic_score(lab_keywords: set[str], paper: Paper) -> float:
    if not lab_keywords:
        return 0.0

    body_tokens = tokenize(f"{paper.title} {paper.abstract}")
    title_tokens = tokenize(paper.title)
    if not body_tokens:
        return 0.0

    body_overlap = len(body_tokens & lab_keywords) / len(lab_keywords)
    title_overlap = len(title_tokens & lab_keywords) / len(lab_keywords)
    token_density = len(body_tokens & lab_keywords) / len(body_tokens)

    score = (0.6 * body_overlap) + (0.3 * title_overlap) + (0.1 * min(token_density * 10, 1.0))
    return round(score * 100, 2)


def build_arxiv_user_agent(settings: dict[str, Any]) -> str:
    explicit = str(settings.get("arxiv_user_agent", "") or "").strip()
    if explicit:
        return explicit

    contact_email = str(settings.get("arxiv_contact_email", "") or "").strip()
    if contact_email:
        return f"preprint-scanner/1.0 (mailto:{contact_email})"

    return "preprint-scanner/1.0 (+https://github.com/)"


def is_usable_response_body(body: str | None) -> bool:
    """A 2xx response with an empty body is a server-side failure, not data.

    bioRxiv in particular can answer HTTP 200 with a zero-length body; treating
    that as valid silently poisons the cache for the whole TTL.
    """
    return bool(body and body.strip())


def cache_file_path(cache_dir: str, source_name: str, cache_key: dict[str, Any]) -> Path:
    cache_root = Path(cache_dir)
    source_dir = cache_root / source_name.lower().replace(" ", "-")
    digest_input = json.dumps(cache_key, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(digest_input).hexdigest()
    return source_dir / f"{digest}.json"


def load_cached_response_text(
    cache_dir: str,
    source_name: str,
    cache_key: dict[str, Any],
    cache_ttl_seconds: int,
) -> str | None:
    if cache_ttl_seconds <= 0:
        return None

    cache_path = cache_file_path(cache_dir, source_name, cache_key)
    if not cache_path.exists():
        return None

    try:
        with open(cache_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        fetched_at = datetime.fromisoformat(str(payload.get("fetched_at", "")))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logging.warning("Ignoring unreadable %s cache file %s: %s", source_name, cache_path, exc)
        return None

    age_seconds = (datetime.now(timezone.utc) - fetched_at).total_seconds()
    if age_seconds > cache_ttl_seconds:
        return None

    body = str(payload.get("body", ""))
    if not is_usable_response_body(body):
        logging.warning(
            "Ignoring %s cache file %s with an empty body; refetching",
            source_name,
            cache_path,
        )
        return None

    logging.info(
        "Using cached %s response from %s",
        source_name,
        fetched_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )
    return body


def save_cached_response_text(
    cache_dir: str,
    source_name: str,
    cache_key: dict[str, Any],
    body: str,
    url: str,
    params: dict[str, Any] | None,
) -> None:
    if not is_usable_response_body(body):
        logging.warning("Refusing to cache empty %s response", source_name)
        return

    cache_path = cache_file_path(cache_dir, source_name, cache_key)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": source_name,
        "url": url,
        "params": params or {},
        "body": body,
    }
    with open(cache_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


_LAST_REQUEST_AT: dict[str, float] = {}


def throttle_host(url: str, min_interval: float = FETCH_MIN_INTERVAL_SECONDS) -> None:
    """Keep at least `min_interval` seconds between requests to the same host."""
    host = urlparse(url).netloc
    last = _LAST_REQUEST_AT.get(host)
    if last is not None:
        wait = min_interval - (time.monotonic() - last)
        if wait > 0:
            logging.debug("Throttling %s for %.1fs", host, wait)
            time.sleep(wait)
    _LAST_REQUEST_AT[host] = time.monotonic()


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either delta-seconds or an HTTP-date."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return float(int(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def compute_backoff(attempt: int, *, rate_limited: bool, retry_after: float | None) -> float:
    """Exponential backoff with jitter; an explicit Retry-After always wins."""
    if retry_after is not None:
        return min(max(retry_after, 1.0), FETCH_BACKOFF_CAP_SECONDS)
    base = FETCH_RATE_LIMIT_BACKOFF_SECONDS if rate_limited else FETCH_BACKOFF_SECONDS
    delay = min(base * (2 ** (attempt - 1)), FETCH_BACKOFF_CAP_SECONDS)
    jitter = random.uniform(0.0, min(delay * 0.1, 5.0))
    return min(delay + jitter, FETCH_BACKOFF_CAP_SECONDS)


def request_with_retries(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: int = FETCH_TIMEOUT_SECONDS,
    source_name: str,
    cache_dir: str | None = None,
    cache_key: dict[str, Any] | None = None,
    cache_ttl_seconds: int = FETCH_CACHE_TTL_SECONDS,
) -> str:
    last_error: Exception | None = None
    if cache_dir and cache_key:
        cached_body = load_cached_response_text(cache_dir, source_name, cache_key, cache_ttl_seconds)
        if cached_body is not None:
            return cached_body

    for attempt in range(1, FETCH_MAX_ATTEMPTS + 1):
        try:
            throttle_host(url)
            response = session.get(url, params=params, timeout=timeout)

            if response.status_code == 429 or 500 <= response.status_code < 600:
                rate_limited = response.status_code == 429
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                delay = compute_backoff(attempt, rate_limited=rate_limited, retry_after=retry_after)

                last_error = requests.HTTPError(
                    f"{source_name} returned HTTP {response.status_code}",
                    response=response,
                )
                if attempt < FETCH_MAX_ATTEMPTS:
                    logging.warning(
                        "%s request failed on attempt %s/%s with HTTP %s%s; backing off %.0fs",
                        source_name,
                        attempt,
                        FETCH_MAX_ATTEMPTS,
                        response.status_code,
                        " (rate limited)" if rate_limited else "",
                        delay,
                    )
                    time.sleep(delay)
                    continue

            response.raise_for_status()
            body = response.text
            if not is_usable_response_body(body):
                raise requests.HTTPError(
                    f"{source_name} returned HTTP {response.status_code} with an empty body",
                    response=response,
                )
            if cache_dir and cache_key:
                save_cached_response_text(cache_dir, source_name, cache_key, body, url, params)
            return body
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            last_error = exc
            if attempt >= FETCH_MAX_ATTEMPTS:
                break

            delay = compute_backoff(attempt, rate_limited=False, retry_after=None)
            logging.warning(
                "%s request failed on attempt %s/%s: %s; retrying in %.0fs",
                source_name,
                attempt,
                FETCH_MAX_ATTEMPTS,
                exc,
                delay,
            )
            time.sleep(delay)

    if last_error is not None:
        raise last_error
    raise RuntimeError(f"{source_name} request failed without a captured exception")


def parse_arxiv_oai_record(record: ET.Element, start: datetime, end: datetime) -> Paper | None:
    """Map one OAI-PMH <record> to a Paper, or None if outside the window."""
    meta = record.find("oai:metadata/arx:arXiv", OAI_NS)
    if meta is None:
        return None

    def field(tag: str) -> str:
        element = meta.find(f"arx:{tag}", OAI_NS)
        if element is None or not element.text:
            return ""
        return " ".join(element.text.split())

    arxiv_id = field("id")
    if not arxiv_id:
        return None

    # OAI from/until filter on datestamp (last modification), so an old paper
    # revised this week also comes back. Keep the submission-date semantics the
    # search API gave us by filtering on <created>.
    try:
        created = datetime.strptime(field("created"), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if not (start.date() <= created.date() <= end.date()):
        return None

    authors: list[str] = []
    for author in meta.findall("arx:authors/arx:author", OAI_NS):
        keyname = author.find("arx:keyname", OAI_NS)
        forenames = author.find("arx:forenames", OAI_NS)
        parts = [
            (forenames.text or "").strip() if forenames is not None else "",
            (keyname.text or "").strip() if keyname is not None else "",
        ]
        name = " ".join(part for part in parts if part)
        if name:
            authors.append(name)

    return Paper(
        paper_id=f"http://arxiv.org/abs/{arxiv_id}",
        source="arXiv",
        title=field("title"),
        abstract=field("abstract"),
        authors=authors,
        published=created,
        url=f"https://arxiv.org/abs/{arxiv_id}",
    )


def fetch_arxiv_oai(
    start: datetime,
    end: datetime,
    max_results: int,
    session: requests.Session,
    cache_dir: str,
    cache_ttl_seconds: int,
    sets: list[str] | tuple[str, ...] = ARXIV_OAI_SETS,
) -> list[Paper]:
    """Harvest arXiv via OAI-PMH, which is not behind the search rate limiter."""
    from_date = start.date().isoformat()
    to_date = end.date().isoformat()
    by_id: dict[str, Paper] = {}

    for set_spec in sets:
        token = ""
        page = 0
        while True:
            page += 1
            if token:
                params: dict[str, Any] = {"verb": "ListRecords", "resumptionToken": token}
            else:
                params = {
                    "verb": "ListRecords",
                    "from": from_date,
                    "until": to_date,
                    "metadataPrefix": "arXiv",
                    "set": set_spec,
                }

            body = request_with_retries(
                session,
                ARXIV_OAI_URL,
                params=params,
                source_name=f"arXiv OAI[{set_spec}]",
                cache_dir=cache_dir,
                cache_ttl_seconds=cache_ttl_seconds,
                cache_key={
                    "source": "arxiv-oai",
                    "set": set_spec,
                    "from_date": from_date,
                    "to_date": to_date,
                    "page": page,
                },
            )

            try:
                root = ET.fromstring(body)
            except ET.ParseError as exc:
                logging.warning("arXiv OAI[%s] page %s: unparsable XML: %s", set_spec, page, exc)
                break

            error = root.find("oai:error", OAI_NS)
            if error is not None:
                code = str(error.get("code", "")).strip()
                if code != "noRecordsMatch":
                    logging.warning(
                        "arXiv OAI[%s] returned error %s: %s",
                        set_spec,
                        code,
                        (error.text or "").strip(),
                    )
                break

            for record in root.findall(".//oai:record", OAI_NS):
                paper = parse_arxiv_oai_record(record, start, end)
                if paper is not None:
                    # Cross-listed papers appear in several sets; keep one copy.
                    by_id.setdefault(paper.paper_id, paper)

            token_element = root.find(".//oai:resumptionToken", OAI_NS)
            token = (token_element.text or "").strip() if token_element is not None else ""
            if not token:
                break

    papers = sorted(by_id.values(), key=lambda paper: paper.published, reverse=True)
    logging.info(
        "arXiv OAI harvest: %s unique papers in window across sets [%s]",
        len(papers),
        ", ".join(sets),
    )
    if len(papers) > max_results:
        logging.info(
            "Keeping the %s most recent of %s harvested arXiv papers (max_arxiv)",
            max_results,
            len(papers),
        )
    return papers[:max_results]


def fetch_europepmc_biorxiv(
    start: datetime,
    end: datetime,
    max_results: int,
    session: requests.Session,
    cache_dir: str,
    cache_ttl_seconds: int,
) -> list[Paper]:
    """Fallback source for bioRxiv preprints when api.biorxiv.org returns nothing."""
    from_date = start.date().isoformat()
    to_date = end.date().isoformat()
    query = f'SRC:PPR AND PUBLISHER:"bioRxiv" AND FIRST_PDATE:[{from_date} TO {to_date}]'

    papers: list[Paper] = []
    cursor = "*"
    page = 0

    while len(papers) < max_results:
        page += 1
        body = request_with_retries(
            session,
            EUROPEPMC_SEARCH_URL,
            params={
                "query": query,
                "format": "json",
                "resultType": "core",
                "pageSize": 100,
                "cursorMark": cursor,
            },
            source_name="Europe PMC",
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
            cache_key={
                "source": "europepmc",
                "from_date": from_date,
                "to_date": to_date,
                "page": page,
            },
        )

        payload = json.loads(body)
        results = payload.get("resultList", {}).get("collection", []) or payload.get(
            "resultList", {}
        ).get("result", [])
        if not results:
            break

        for item in results:
            title = " ".join(str(item.get("title", "")).split())
            if not title:
                continue
            doi = str(item.get("doi", "")).strip()
            epmc_id = str(item.get("id", "")).strip()
            author_list = (item.get("authorList") or {}).get("author") or []
            authors = [
                " ".join(str(a.get("fullName", "")).split())
                for a in author_list
                if str(a.get("fullName", "")).strip()
            ]
            papers.append(
                Paper(
                    paper_id=f"biorxiv:{doi}:v1" if doi else f"europepmc:{epmc_id}",
                    source="bioRxiv",
                    title=title,
                    abstract=" ".join(str(item.get("abstractText") or "").split()),
                    authors=authors,
                    published=parse_biorxiv_date(str(item.get("firstPublicationDate", ""))),
                    url=(
                        f"https://doi.org/{doi}"
                        if doi
                        else f"https://europepmc.org/article/PPR/{epmc_id}"
                    ),
                )
            )
            if len(papers) >= max_results:
                break

        next_cursor = str(payload.get("nextCursorMark", "")).strip()
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor

    return papers


def fetch_arxiv(
    start: datetime,
    end: datetime,
    max_results: int,
    session: requests.Session,
    cache_dir: str,
    cache_ttl_seconds: int,
) -> list[Paper]:
    query = f"submittedDate:[{start:%Y%m%d%H%M} TO {end:%Y%m%d%H%M}]"
    params = {
        "search_query": query,
        "start": 0,
        "max_results": max_results,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }

    body = request_with_retries(
        session,
        "https://export.arxiv.org/api/query",
        params=params,
        source_name="arXiv",
        cache_dir=cache_dir,
        cache_ttl_seconds=cache_ttl_seconds,
        cache_key={
            "source": "arxiv",
            "window_start_date": start.date().isoformat(),
            "window_end_date": end.date().isoformat(),
            "max_results": max_results,
        },
    )

    feed = feedparser.parse(body)
    papers: list[Paper] = []

    for entry in feed.entries:
        published = parse_published_datetime(str(entry.get("published", "")))

        papers.append(
            Paper(
                paper_id=str(entry.get("id", "")),
                source="arXiv",
                title=" ".join(str(entry.get("title", "")).split()),
                abstract=" ".join(str(entry.get("summary", "")).split()),
                authors=[a.get("name", "") for a in entry.get("authors", [])],
                published=published,
                url=str(entry.get("link", entry.get("id", ""))),
            )
        )

    return papers


def parse_biorxiv_date(raw: str) -> datetime:
    try:
        return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def parse_published_datetime(raw: str) -> datetime:
    value = raw.strip()
    if not value:
        return datetime.now(timezone.utc)

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass

    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def biorxiv_url(doi: str, version: str) -> str:
    base = doi.strip()
    if not base:
        return "https://www.biorxiv.org"
    version = version.strip() or "1"
    return f"https://www.biorxiv.org/content/{base}v{version}"


def fetch_biorxiv(
    start: datetime,
    end: datetime,
    max_results: int,
    session: requests.Session,
    cache_dir: str,
    cache_ttl_seconds: int,
) -> list[Paper]:
    def parse_int(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    from_date = start.date().isoformat()
    to_date = end.date().isoformat()
    papers: list[Paper] = []
    cursor = 0

    while len(papers) < max_results:
        url = f"https://api.biorxiv.org/details/biorxiv/{from_date}/{to_date}/{cursor}"
        body = request_with_retries(
            session,
            url,
            source_name="bioRxiv",
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
            cache_key={
                "source": "biorxiv",
                "from_date": from_date,
                "to_date": to_date,
                "cursor": cursor,
                "max_results": max_results,
            },
        )
        payload = json.loads(body)
        messages = payload.get("messages", [])
        message = messages[0] if messages else {}

        collection = payload.get("collection", [])
        if not collection:
            break

        for item in collection:
            doi = str(item.get("doi", "")).strip()
            version = str(item.get("version", "1")).strip()
            papers.append(
                Paper(
                    paper_id=f"biorxiv:{doi}:v{version}",
                    source="bioRxiv",
                    title=" ".join(str(item.get("title", "")).split()),
                    abstract=" ".join(str(item.get("abstract", "")).split()),
                    authors=[a.strip() for a in str(item.get("authors", "")).split(";") if a.strip()],
                    published=parse_biorxiv_date(str(item.get("date", ""))),
                    url=biorxiv_url(doi, version),
                )
            )
            if len(papers) >= max_results:
                break

        page_count = parse_int(message.get("count"))
        total = parse_int(message.get("total"))
        next_cursor = cursor + (page_count if page_count is not None else len(collection))
        if next_cursor <= cursor:
            break
        cursor = next_cursor

        if total is not None and cursor >= total:
            break

    return papers


def parse_arxiv_id(raw: str) -> tuple[str, int] | None:
    value = raw.strip()
    if not value:
        return None

    if "://" in value:
        parsed = urlparse(value)
        path = parsed.path.strip()
        if path.startswith("/abs/"):
            value = path[len("/abs/") :]
        elif path.startswith("/pdf/"):
            value = path[len("/pdf/") :]
        else:
            value = path.rsplit("/", maxsplit=1)[-1]

    value = value.strip().removesuffix(".pdf")
    value = value.split("?", maxsplit=1)[0].split("#", maxsplit=1)[0].strip()
    if not value:
        return None

    match = ARXIV_VERSION_SUFFIX_RE.match(value)
    if match:
        return match.group("core").lower(), int(match.group("version"))
    return value.lower(), 0


def paper_version_key(paper: Paper) -> tuple[str, int]:
    source = paper.source.lower()
    if source == "biorxiv":
        match = BIORXIV_VERSION_ID_RE.match(paper.paper_id.strip())
        if match:
            return f"biorxiv:{match.group('doi').lower()}", int(match.group("version"))
        return f"biorxiv:{paper.paper_id.strip().lower()}", 0

    if source == "arxiv":
        parsed = parse_arxiv_id(paper.paper_id) or parse_arxiv_id(paper.url)
        if parsed:
            core, version = parsed
            return f"arxiv:{core}", version
        return f"arxiv:{paper.paper_id.strip().lower()}", 0

    fallback = paper.paper_id.strip().lower()
    fallback = re.sub(r"v\d+$", "", fallback)
    return f"{source}:{fallback}", 0


def deduplicate_latest_versions(papers: list[Paper]) -> tuple[list[Paper], int]:
    best_by_key: dict[str, tuple[Paper, int, float]] = {}
    for paper in papers:
        key, version = paper_version_key(paper)
        published_epoch = paper.published.timestamp()
        existing = best_by_key.get(key)
        if existing is None:
            best_by_key[key] = (paper, version, published_epoch)
            continue

        _, existing_version, existing_epoch = existing
        if version > existing_version or (version == existing_version and published_epoch > existing_epoch):
            best_by_key[key] = (paper, version, published_epoch)

    deduped = [entry[0] for entry in best_by_key.values()]
    removed = len(papers) - len(deduped)
    return deduped, removed


def fallback_summary(abstract: str, max_words: int = 32) -> str:
    cleaned = " ".join(abstract.split())
    if not cleaned:
        return "No abstract summary available."

    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    candidate = sentences[0]
    words = candidate.split()
    if len(words) > max_words:
        candidate = " ".join(words[:max_words]).rstrip(".,;:") + "."

    if candidate and candidate[-1] not in ".!?":
        candidate += "."

    return candidate


def trim_one_sentence(text: str, max_words: int = 36) -> str:
    text = " ".join(text.split())
    if not text:
        return ""

    first = re.split(r"(?<=[.!?])\s+", text)[0]
    words = first.split()
    if len(words) > max_words:
        first = " ".join(words[:max_words]).rstrip(".,;:") + "."
    if first and first[-1] not in ".!?":
        first += "."
    return first


def truncate_text(text: str, max_chars: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 4].rstrip() + " ..."


def extract_json_object(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    for idx, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            payload, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    raise ValueError("No JSON object found in model response")


def decode_json_candidate(candidate: str) -> Any:
    value: Any = candidate.strip()
    for _ in range(2):
        if not isinstance(value, str):
            return value
        value = json.loads(value)
    return value


def normalize_scoring_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Payload is not a JSON object")
    if isinstance(payload.get("papers"), list):
        return payload
    for alias in ("results", "items", "predictions"):
        if isinstance(payload.get(alias), list):
            return {"papers": payload[alias]}
    nested = payload.get("data")
    if isinstance(nested, dict):
        return normalize_scoring_payload(nested)
    raise ValueError("JSON payload missing papers list")


def parse_scoring_payload(text: str) -> dict[str, Any]:
    candidates: list[str] = []
    cleaned = text.strip()
    if cleaned:
        candidates.append(cleaned)

    for match in CODE_FENCE_RE.finditer(text):
        snippet = match.group(1).strip()
        if snippet:
            candidates.append(snippet)

    try:
        candidates.append(json.dumps(extract_json_object(text), ensure_ascii=True))
    except ValueError:
        pass

    for candidate in candidates:
        try:
            payload = decode_json_candidate(candidate)
            return normalize_scoring_payload(payload)
        except (ValueError, TypeError, json.JSONDecodeError):
            continue

    raise ValueError("No valid scoring JSON payload found in model response")


def build_rerank_prompt(lab_description: str, papers_payload: list[dict[str, str]]) -> str:
    return (
        "Rank papers for lab relevance.\n"
        "Return ONLY valid JSON matching this schema exactly:\n"
        "{\"papers\":[{\"paper_id\":\"string\",\"interest_score\":0}]}\n"
        "Rules:\n"
        "- interest_score must be a number in [0, 100]\n"
        "- include each paper_id at most once\n"
        "- use this score rubric:\n"
        "  90-100: direct high-priority fit to lab scope with strong methodological or dataset relevance\n"
        "  70-89: strong fit with clear relevance to core themes\n"
        "  50-69: moderate/adjacent relevance\n"
        "  30-49: weak relevance\n"
        "  0-29: mostly out of scope\n"
        "- do not include markdown, prose, comments, or code fences\n\n"
        f"Lab description:\n{lab_description}\n\n"
        f"Papers JSON:\n{json.dumps(papers_payload, ensure_ascii=True)}"
    )


def build_summary_prompt(lab_description: str, papers_payload: list[dict[str, str]]) -> str:
    return (
        "Write one concise sentence summary for each paper.\n"
        "Return ONLY valid JSON matching this schema exactly:\n"
        "{\"papers\":[{\"paper_id\":\"string\",\"summary\":\"string\"}]}\n"
        "Rules:\n"
        "- summary must be exactly one sentence and <= 36 words\n"
        "- include each paper_id at most once\n"
        "- do not include markdown, prose, comments, or code fences\n\n"
        f"Lab description:\n{lab_description}\n\n"
        f"Papers JSON:\n{json.dumps(papers_payload, ensure_ascii=True)}"
    )


def build_repair_prompt(
    original_prompt: str,
    previous_output: str,
    previous_error: str,
) -> str:
    snippet = " ".join(previous_output.split())
    if len(snippet) > 6000:
        snippet = snippet[:6000] + " ..."
    prompt_snippet = original_prompt
    if len(prompt_snippet) > 12000:
        prompt_snippet = prompt_snippet[:12000] + " ..."
    return (
        "Your previous response was invalid JSON for the required schema.\n"
        f"Validation error: {previous_error}\n"
        "Retry the original task exactly and output strict JSON only.\n"
        "No markdown. No explanation.\n\n"
        f"Original task prompt:\n{prompt_snippet}\n\n"
        f"Previous output:\n{snippet}"
    )


def strip_reasoning_blocks(text: str) -> str:
    return THINK_BLOCK_RE.sub("", text).strip()


def check_reasoning_complete(text: str) -> None:
    if "<think>" in text.lower() and "</think>" not in text.lower():
        raise ValueError("Local LLM response was truncated mid-reasoning before reaching an answer")


def local_llm_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def local_llm_available(base_url: str, session: requests.Session, timeout: int = 3, api_key: str = "") -> bool:
    try:
        response = session.get(
            f"{base_url.rstrip('/')}/v1/models",
            headers=local_llm_headers(api_key),
            timeout=timeout,
        )
    except requests.RequestException:
        return False
    if response.status_code in (401, 403):
        logging.warning(
            "Local LLM at %s rejected the request (HTTP %s); %s",
            base_url,
            response.status_code,
            "check LOCAL_LLM_API_KEY" if api_key else "set LOCAL_LLM_API_KEY or local_llm_api_key",
        )
    return response.status_code == 200


def ollama_available(base_url: str, session: requests.Session, timeout: int = 3) -> bool:
    try:
        response = session.get(f"{base_url.rstrip('/')}/api/tags", timeout=timeout)
        return response.status_code == 200
    except requests.RequestException:
        return False


def resolve_llm_backend(settings: dict[str, Any], session: requests.Session) -> dict[str, Any] | None:
    local_url = str(settings["local_llm_url"])
    local_model = str(settings["local_llm_model"])
    local_api_key = str(settings.get("local_llm_api_key") or "")
    if local_model and local_llm_available(local_url, session, api_key=local_api_key):
        logging.info("Local LLM reachable; using %s at %s", local_model, local_url)
        return {"kind": "local", "model": local_model, "url": local_url, "api_key": local_api_key}

    ollama_url = str(settings["ollama_url"])
    ollama_model = str(settings["ollama_model"])
    if ollama_model and ollama_available(ollama_url, session):
        logging.info("Local LLM unavailable; falling back to Ollama model %s at %s", ollama_model, ollama_url)
        return {"kind": "ollama", "model": ollama_model, "url": ollama_url}

    logging.warning("No LLM backend reachable (local or Ollama); using heuristic scoring and abstract fallback")
    return None


def local_llm_generate(
    model: str,
    prompt: str,
    base_url: str,
    timeout: int,
    session: requests.Session,
    api_key: str = "",
) -> str:
    endpoint = f"{base_url.rstrip('/')}/v1/completions"
    response: requests.Response | None = None
    for attempt in range(3):
        try:
            response = session.post(
                endpoint,
                json={
                    "model": model,
                    "prompt": prompt,
                    "max_tokens": 24576,
                    "temperature": 0,
                },
                headers=local_llm_headers(api_key),
                timeout=timeout,
            )
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            if attempt >= 2:
                raise
            logging.warning("Local LLM request failed on attempt %s/3: %s", attempt + 1, exc)

    if response is None:
        return ""

    payload = response.json()
    choices = payload.get("choices") or []
    if not choices:
        return ""
    raw_text = str(choices[0].get("text", "")).strip()
    check_reasoning_complete(raw_text)
    return strip_reasoning_blocks(raw_text)


def ollama_generate(
    model: str,
    prompt: str,
    endpoint: str,
    timeout: int,
    response_format: Any,
    session: requests.Session,
) -> str:
    response: requests.Response | None = None
    for attempt in range(3):
        try:
            request_payload: dict[str, Any] = {
                "model": model,
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0},
            }
            if response_format is not None:
                request_payload["format"] = response_format
            response = session.post(
                endpoint,
                json=request_payload,
                timeout=timeout,
            )
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            if attempt >= 2:
                raise
            logging.warning("Ollama request failed on attempt %s/3: %s", attempt + 1, exc)

    if response is None:
        return ""

    payload = response.json()
    raw_text = str(payload.get("response", "")).strip()
    if raw_text:
        return strip_reasoning_blocks(raw_text)
    return ""


def run_llm_structured(
    backend: dict[str, Any],
    timeout: int,
    max_reprompts: int,
    prompt: str,
    schema: dict[str, Any],
    session: requests.Session,
) -> dict[str, Any]:
    model = str(backend["model"])
    kind = backend["kind"]
    is_ollama = kind == "ollama"
    model_lower = model.lower()
    use_schema_format = is_ollama and "gpt-oss" not in model_lower
    attempts = max(0, int(max_reprompts))
    raw_text = ""
    last_error = ""
    response_format: Any = schema if use_schema_format else None
    fallback_format: Any = "json" if use_schema_format else None
    current_prompt = prompt

    for attempt in range(attempts + 1):
        try:
            if is_ollama:
                endpoint = f"{backend['url'].rstrip('/')}/api/generate"
                raw_text = ollama_generate(model, current_prompt, endpoint, timeout, response_format, session)
            else:
                raw_text = local_llm_generate(
                    model, current_prompt, backend["url"], timeout, session, api_key=backend.get("api_key", "")
                )
            payload = parse_scoring_payload(raw_text)
            break
        except ValueError as exc:
            last_error = str(exc)
            if attempt >= attempts:
                raise ValueError(f"{last_error}. Last model output: {raw_text[:300]}") from exc
            if response_format != fallback_format:
                logging.warning("Switching structured response format for retry")
            response_format = fallback_format
            logging.warning(
                "Invalid JSON output on attempt %s/%s; requesting repair",
                attempt + 1,
                attempts + 1,
            )
            current_prompt = build_repair_prompt(prompt, raw_text, last_error)
    return payload


def is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, requests.Timeout):
        return True
    return "timed out" in str(exc).lower()


def extract_summary_results(payload: dict[str, Any]) -> dict[str, str]:
    results: dict[str, str] = {}
    for item in payload.get("papers", []):
        if not isinstance(item, dict):
            continue
        paper_id = str(item.get("paper_id") or item.get("paperId") or item.get("id") or "").strip()
        if not paper_id:
            continue
        summary = trim_one_sentence(
            str(item.get("summary") or item.get("one_sentence_summary") or item.get("reason") or "").strip()
        )
        if not summary:
            continue
        results[paper_id] = summary
    return results


def summarize_top_n_individually(
    selected: list[Paper],
    lab_description: str,
    backend: dict[str, Any],
    timeout: int,
    max_reprompts: int,
    session: requests.Session,
    top_n: int = 3,
) -> dict[str, str]:
    results: dict[str, str] = {}
    for paper in selected[: max(0, top_n)]:
        paper_payload = [
            {
                "paper_id": paper.paper_id,
                "source": paper.source,
                "title": truncate_text(paper.title, 220),
                "abstract": truncate_text(paper.abstract, 520),
                "published": paper.published.date().isoformat(),
                "url": paper.url,
                "interest_score": round(paper.interest_score, 2),
            }
        ]
        prompt = build_summary_prompt(lab_description, paper_payload)
        try:
            payload = run_llm_structured(
                backend=backend,
                timeout=timeout,
                max_reprompts=max_reprompts,
                prompt=prompt,
                schema=SUMMARY_SCHEMA,
                session=session,
            )
            extracted = extract_summary_results(payload)
            if paper.paper_id in extracted:
                results[paper.paper_id] = extracted[paper.paper_id]
            elif extracted:
                results[paper.paper_id] = next(iter(extracted.values()))
        except Exception as exc:  # noqa: BLE001
            logging.warning("Per-paper summary failed for %s: %s", paper.paper_id, exc)
    return results


def evaluate_with_llm_rerank(
    candidates: list[Paper],
    lab_description: str,
    backend: dict[str, Any],
    timeout: int,
    max_reprompts: int,
    session: requests.Session,
) -> dict[str, float]:
    if not candidates:
        return {}

    papers_payload = [
        {
            "paper_id": p.paper_id,
            "source": p.source,
            "title": truncate_text(p.title, 220),
            "abstract": truncate_text(p.abstract, 520),
            "published": p.published.date().isoformat(),
            "url": p.url,
        }
        for p in candidates
    ]
    prompt = build_rerank_prompt(lab_description, papers_payload)
    payload = run_llm_structured(
        backend=backend,
        timeout=timeout,
        max_reprompts=max_reprompts,
        prompt=prompt,
        schema=SCORING_SCHEMA,
        session=session,
    )
    results: dict[str, float] = {}
    for item in payload.get("papers", []):
        if not isinstance(item, dict):
            continue
        paper_id = str(item.get("paper_id") or item.get("paperId") or item.get("id") or "").strip()
        if not paper_id:
            continue
        try:
            score = float(item.get("interest_score", item.get("score", item.get("relevance_score", 0.0))))
        except (TypeError, ValueError):
            score = 0.0
        results[paper_id] = round(max(0.0, min(100.0, score)), 2)
    return results


def summarize_selected_with_llm(
    selected: list[Paper],
    lab_description: str,
    backend: dict[str, Any],
    timeout: int,
    max_reprompts: int,
    session: requests.Session,
) -> dict[str, str]:
    if not selected:
        return {}

    papers_payload = [
        {
            "paper_id": p.paper_id,
            "source": p.source,
            "title": truncate_text(p.title, 220),
            "abstract": truncate_text(p.abstract, 520),
            "published": p.published.date().isoformat(),
            "url": p.url,
            "interest_score": round(p.interest_score, 2),
        }
        for p in selected
    ]
    prompt = build_summary_prompt(lab_description, papers_payload)
    try:
        payload = run_llm_structured(
            backend=backend,
            timeout=timeout,
            max_reprompts=max_reprompts,
            prompt=prompt,
            schema=SUMMARY_SCHEMA,
            session=session,
        )
        return extract_summary_results(payload)
    except requests.RequestException as exc:
        if not is_timeout_exception(exc):
            raise
        logging.warning(
            "Batch summarization timed out after retries; attempting one-prompt-per-paper summaries for top 3"
        )
        return summarize_top_n_individually(
            selected=selected,
            lab_description=lab_description,
            backend=backend,
            timeout=timeout,
            max_reprompts=max_reprompts,
            session=session,
            top_n=3,
        )


def render_markdown_report(
    lab_description: str,
    start: datetime,
    end: datetime,
    arxiv_count: int,
    biorxiv_count: int,
    selected: list[Paper],
    selection_note: str = "",
) -> str:
    lines = [
        "# Preprint Scan Report",
        "",
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"Window: {start.date().isoformat()} to {end.date().isoformat()}",
        f"Scanned: {arxiv_count} arXiv papers, {biorxiv_count} bioRxiv papers",
        "",
        "## Lab Profile",
        "",
        lab_description.strip(),
        "",
        "## Most Interesting Papers",
        "",
    ]

    if selection_note:
        lines.extend([f"Note: {selection_note}", ""])

    if not selected:
        lines.append("No papers met the interest threshold in this run.")
        return "\n".join(lines)

    for idx, paper in enumerate(selected, start=1):
        lines.extend(
            [
                (
                    f"{idx}. [{paper.title}]({paper.url}) "
                    f"({paper.source}, {paper.published.date().isoformat()}, score {paper.interest_score:.1f})"
                ),
                f"   {paper.summary}",
                "",
            ]
        )

    return "\n".join(lines).rstrip() + "\n"


def serialize_report(
    lab_description: str,
    start: datetime,
    end: datetime,
    arxiv_count: int,
    biorxiv_count: int,
    selected: list[Paper],
    selection_note: str = "",
) -> dict[str, Any]:
    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
        "lab_description": lab_description,
        "counts": {
            "arxiv": arxiv_count,
            "biorxiv": biorxiv_count,
            "selected": len(selected),
        },
        "selection_note": selection_note,
        "selected_by_fallback": bool(selection_note),
        "papers": [
            {
                "paper_id": p.paper_id,
                "source": p.source,
                "title": p.title,
                "url": p.url,
                "published": p.published.date().isoformat(),
                "interest_score": p.interest_score,
                "summary": p.summary,
            }
            for p in selected
        ],
    }


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    config = load_config(args.config)
    settings = merged_settings(args, config)

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(settings["days_back"]))

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": build_arxiv_user_agent(settings)
        }
    )

    arxiv_papers: list[Paper] = []
    biorxiv_papers: list[Paper] = []

    logging.info("Fetching arXiv papers via OAI-PMH")
    try:
        arxiv_papers = fetch_arxiv_oai(
            start,
            end,
            int(settings["max_arxiv"]),
            session,
            str(settings["cache_dir"]),
            int(settings["fetch_cache_ttl_seconds"]),
            list(settings["arxiv_oai_sets"]),
        )
        logging.info("Fetched %s arXiv papers via OAI-PMH", len(arxiv_papers))
    except Exception as exc:  # noqa: BLE001
        logging.warning("arXiv OAI-PMH fetch failed: %s", exc)

    if not arxiv_papers:
        logging.info("Falling back to the arXiv search API")
        try:
            arxiv_papers = fetch_arxiv(
                start,
                end,
                int(settings["max_arxiv"]),
                session,
                str(settings["cache_dir"]),
                int(settings["fetch_cache_ttl_seconds"]),
            )
            logging.info("Fetched %s arXiv papers via search API", len(arxiv_papers))
        except Exception as exc:  # noqa: BLE001
            logging.warning("arXiv fetch failed; continuing without arXiv papers: %s", exc)

    logging.info("Fetching bioRxiv papers")
    try:
        biorxiv_papers = fetch_biorxiv(
            start,
            end,
            int(settings["max_biorxiv"]),
            session,
            str(settings["cache_dir"]),
            int(settings["fetch_cache_ttl_seconds"]),
        )
        logging.info("Fetched %s bioRxiv papers", len(biorxiv_papers))
    except Exception as exc:  # noqa: BLE001
        logging.warning("bioRxiv fetch failed: %s", exc)

    if not biorxiv_papers:
        logging.info("bioRxiv returned no papers; falling back to Europe PMC")
        try:
            biorxiv_papers = fetch_europepmc_biorxiv(
                start,
                end,
                int(settings["max_biorxiv"]),
                session,
                str(settings["cache_dir"]),
                int(settings["fetch_cache_ttl_seconds"]),
            )
            logging.info(
                "Fetched %s bioRxiv preprints via Europe PMC fallback", len(biorxiv_papers)
            )
        except Exception as exc:  # noqa: BLE001
            logging.warning(
                "Europe PMC fallback failed; continuing without bioRxiv papers: %s", exc
            )

    papers = arxiv_papers + biorxiv_papers
    if not papers:
        raise RuntimeError("No papers were fetched from either source")
    papers, removed_versions = deduplicate_latest_versions(papers)
    if removed_versions:
        logging.info("Removed %s older-version duplicates; %s unique papers remain", removed_versions, len(papers))

    keywords = tokenize(settings["lab_description"])
    for paper in papers:
        paper.heuristic_score = heuristic_score(keywords, paper)

    candidates = sorted(papers, key=lambda p: p.heuristic_score, reverse=True)[: int(settings["prefilter_size"])]
    logging.info("Selected %s candidates for scoring", len(candidates))

    backend = resolve_llm_backend(settings, session)

    model_scores: dict[str, float] = {}
    if backend is not None:
        try:
            model_scores = evaluate_with_llm_rerank(
                candidates,
                settings["lab_description"],
                backend,
                int(settings["ollama_timeout"]),
                int(settings["ollama_reprompt_attempts"]),
                session,
            )
            if model_scores:
                logging.info("Applied %s reranking to %s candidates", backend["kind"], len(model_scores))
        except Exception as exc:  # noqa: BLE001
            logging.warning("%s reranking failed, continuing with heuristic scores: %s", backend["kind"], exc)

    for paper in candidates:
        if paper.paper_id in model_scores:
            paper.interest_score = model_scores[paper.paper_id]
        else:
            paper.interest_score = paper.heuristic_score

    ranked_candidates = sorted(candidates, key=lambda p: p.interest_score, reverse=True)
    selected = [
        paper
        for paper in ranked_candidates
        if paper.interest_score >= float(settings["min_score"])
    ][: int(settings["max_interesting"])]
    selection_note = ""
    if not selected and ranked_candidates:
        selected = [ranked_candidates[0]]
        selection_note = (
            f"No papers met min_score {float(settings['min_score']):.1f}; "
            "showing the best available match from this run."
        )
        logging.info("No papers met threshold; selected top candidate as fallback")

    summaries: dict[str, str] = {}
    if selected and backend is not None:
        try:
            summaries = summarize_selected_with_llm(
                selected,
                settings["lab_description"],
                backend,
                int(settings["ollama_timeout"]),
                int(settings["ollama_reprompt_attempts"]),
                session,
            )
            if summaries:
                logging.info("Generated %s summaries for %s selected papers", backend["kind"], len(summaries))
        except Exception as exc:  # noqa: BLE001
            logging.warning("%s summarization failed, using abstract fallback: %s", backend["kind"], exc)

    for paper in selected:
        paper.summary = summaries.get(paper.paper_id, fallback_summary(paper.abstract))

    markdown = render_markdown_report(
        settings["lab_description"],
        start,
        end,
        len(arxiv_papers),
        len(biorxiv_papers),
        selected,
        selection_note,
    )
    report_json = serialize_report(
        settings["lab_description"],
        start,
        end,
        len(arxiv_papers),
        len(biorxiv_papers),
        selected,
        selection_note,
    )

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(markdown)

    os.makedirs(os.path.dirname(args.json_output) or ".", exist_ok=True)
    with open(args.json_output, "w", encoding="utf-8") as handle:
        json.dump(report_json, handle, indent=2)

    logging.info("Wrote markdown report to %s", args.output)
    logging.info("Wrote JSON report to %s", args.json_output)
    logging.info("Selected %s interesting papers", len(selected))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
