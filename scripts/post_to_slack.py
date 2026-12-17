#!/usr/bin/env python3
"""Post the weekly preprint report to Slack via incoming webhook."""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime
from typing import Any

import requests

ITEM_RE = re.compile(
    r"^\d+\.\s+\[(?P<title>.+?)\]\((?P<url>https?://[^)]+)\)\s+"
    r"\((?P<source>[^,]+),\s*(?P<date>\d{4}-\d{2}-\d{2}),\s*score\s*(?P<score>[0-9.]+)\)"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="reports/preprint-report.md")
    parser.add_argument("--json-report", default="reports/preprint-report.json")
    parser.add_argument("--max-items", type=int, default=5)
    parser.add_argument("--ollama-timeout", type=int, default=45)
    return parser.parse_args()


def parse_report_items(report_text: str) -> list[dict[str, str]]:
    lines = report_text.splitlines()
    items: list[dict[str, str]] = []

    for idx, line in enumerate(lines):
        match = ITEM_RE.match(line.strip())
        if not match:
            continue

        summary = ""
        if idx + 1 < len(lines):
            summary = lines[idx + 1].strip()

        items.append(
            {
                "title": match.group("title"),
                "url": match.group("url"),
                "source": match.group("source"),
                "date": match.group("date"),
                "score": match.group("score"),
                "summary": summary,
            }
        )

    return items


def one_line(text: str, max_chars: int = 120) -> str:
    cleaned = " ".join(text.split()).replace("`", "")
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 4].rstrip() + " ..."


def ai_opener(report_text: str, timeout: int) -> str:
    ollama_url = os.getenv("OLLAMA_URL", "").strip()
    ollama_model = os.getenv("OLLAMA_MODEL", "").strip()
    fallback_options = [
        "Grab your lab coat - this week's preprint digest is here.",
        "This week's preprints are in - enjoy reading.",
        "Fresh preprints just landed - happy reading.",
    ]
    fallback = fallback_options[datetime.now().isocalendar().week % len(fallback_options)]
    if not ollama_url or not ollama_model:
        return fallback

    prompt = (
        "Write one short fun opener for a weekly preprint digest. "
        "Constraints: plain text only, no emoji, 6-12 words, generic tone, and keep it concise.\n\n"
        f"Report excerpt:\n{report_text[:2000]}"
    )

    endpoint = f"{ollama_url.rstrip('/')}/api/generate"
    try:
        response = requests.post(
            endpoint,
            json={
                "model": ollama_model,
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.6},
            },
            timeout=timeout,
        )
        response.raise_for_status()
        text = str(response.json().get("response", "")).strip()
        if not text:
            raise ValueError("empty model response")
        return one_line(text, max_chars=90)
    except Exception:
        return fallback


def load_report_meta(json_path: str) -> tuple[dict[str, Any], str]:
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return dict(payload.get("counts", {})), str(payload.get("selection_note", "")).strip()
    except Exception:
        return {}, ""


def build_payload(
    opener: str,
    items: list[dict[str, str]],
    counts: dict[str, Any],
    selection_note: str,
    max_items: int,
) -> dict[str, Any]:
    top_cap = max(0, max_items)
    top = items[:top_cap]
    extra = items[top_cap:]
    lines = []
    for item in top:
        line = (
            f"- *<{item['url']}|{item['title']}>* "
            f"({item['source']}, score {item['score']})"
        )
        if item["summary"]:
            line += f"\n  {one_line(item['summary'], max_chars=220)}"
        lines.append(line)

    if not lines:
        lines = ["- No papers cleared the threshold this week; tune `min_score` or widen the search window."]

    cap_text = ""
    if extra:
        cap_text = f" | Showing top {len(top)} in detail, plus {len(extra)} more as titles only"

    count_text = (
        f"Scanned: {counts.get('arxiv', '?')} arXiv, {counts.get('biorxiv', '?')} bioRxiv "
        f"| Selected: {counts.get('selected', len(items))}{cap_text}"
    )

    date_text = datetime.now().strftime("%Y-%m-%d")
    body = "\n".join(lines)
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Weekly Preprint Scan"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"{opener}\n\n_{count_text}_"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": body},
        },
    ]
    if selection_note:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Selection note:* {selection_note}"},
            }
        )

    if extra:
        extra_lines: list[str] = []
        max_chars = 2800
        total = len("*More selected papers (titles only)*\n")
        omitted = 0
        for item in extra:
            line = f"- *<{item['url']}|{one_line(item['title'], max_chars=150)}>*"
            add_len = len(line) + 1
            if total + add_len > max_chars:
                omitted += 1
                continue
            extra_lines.append(line)
            total += add_len

        if omitted > 0:
            extra_lines.append(f"- ... and {omitted} more.")

        extra_body = "*More selected papers (titles only)*\n" + "\n".join(extra_lines)
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": extra_body},
            }
        )

    return {
        "text": f"Weekly preprint scan ({date_text})",
        "blocks": blocks,
    }


def main() -> int:
    args = parse_args()
    webhook = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not webhook:
        raise SystemExit("SLACK_WEBHOOK_URL is not set")

    with open(args.report, "r", encoding="utf-8") as handle:
        report_text = handle.read()

    items = parse_report_items(report_text)
    counts, selection_note = load_report_meta(args.json_report)
    opener = ai_opener(report_text, timeout=args.ollama_timeout)
    payload = build_payload(opener, items, counts, selection_note, args.max_items)

    response = requests.post(webhook, json=payload, timeout=30)
    response.raise_for_status()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
