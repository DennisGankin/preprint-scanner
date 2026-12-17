# Preprint Scanner

A weekly agent that reads the new arXiv and bioRxiv preprints, picks the ones that matter to a specific lab, summarises each in one sentence, and posts the digest to Slack. It runs unattended on a Mac and uses only local LLMs, so no paper text or lab profile leaves the machine apart from the final Slack message.

## How it works

1. **Fetch.** Harvests the last 7 days of arXiv (OAI-PMH, with the search API as fallback) and bioRxiv (official API, with Europe PMC as fallback). Responses are cached, requests are throttled per host, and failures are retried with backoff.
2. **Prefilter.** Deduplicates paper versions and ranks everything with a cheap keyword heuristic built from the lab description, keeping the top candidates.
3. **Rerank.** A local LLM scores each candidate from 0 to 100 against the lab profile and returns structured JSON. Invalid JSON triggers a repair prompt, up to a configurable number of attempts.
4. **Summarise.** The same model writes a one-sentence summary for each selected paper. If a batch times out, it falls back to one prompt per paper.
5. **Report and post.** Writes a Markdown and a JSON report, then posts the digest to Slack through an incoming webhook.

### LLM backends

The scanner picks a backend at run time and degrades gracefully:

| Order | Backend | Notes |
|---|---|---|
| 1 | OpenAI-compatible server (`/v1/completions`) | For example an MLX or llama.cpp server. Optional bearer API key. Default model `Qwen3.8-27B-8bit`. |
| 2 | Ollama (`/api/generate`) | Used when the first server is unreachable or rejects the request. |
| 3 | No model | Heuristic scores and abstract-based summaries, so a digest still goes out. |

## Example output

```markdown
## Most Interesting Papers

1. [AI-Steered Experimentation Scales Discovery and Design of TCR Mimetic Antibodies](https://www.biorxiv.org/content/10.64898/2026.12.04.771381v1) (bioRxiv, 2026-12-08, score 95.0)
   An AI-driven platform generates and screens vast libraries of TCR-mimetic antibodies, producing high-throughput, single-cell activity data that accelerates therapeutic protein design.

2. [A genomic foundation model for interpreting human genetic diversity](https://www.biorxiv.org/content/10.64898/2026.10.19.760276v2) (bioRxiv, 2026-12-08, score 80.0)
   hEVO, a genomic foundation model trained on billions of haplotypes, captures shared biology and allelic variation to improve interpretation of human genetic diversity and disease risk.
```

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp config/lab_profile.example.yaml config/lab_profile.yaml
```

Edit `config/lab_profile.yaml` and describe your lab's interests in a few sentences. This file is git-ignored, because it is personal and may hold an API key.

Start a local model. The simplest option is [Ollama](https://ollama.com), using the model named in the example config:

```bash
ollama pull llama3.1:latest
ollama serve
```

Run a scan:

```bash
uv run python scripts/scan_preprints.py --config config/lab_profile.yaml
```

A run takes roughly 5 to 15 minutes: a few minutes to harvest the week's papers politely, the rest for the model. Reports are written to `reports/preprint-report.md` and `reports/preprint-report.json`.

The scan also runs with no model at all, but the heuristic scores are much lower than LLM scores, so with the default `min_score: 60` the report usually holds a single best match. Lower `min_score` if you want a model-free digest.

Post a report to Slack:

```bash
SLACK_WEBHOOK_URL="https://hooks.slack.com/services/..." uv run python scripts/post_to_slack.py
```

## Configuration

Settings are resolved in this order, later ones winning: built-in defaults, the YAML config, command-line flags, environment variables.

| Setting (YAML) | Environment variable | Purpose |
|---|---|---|
| `lab_description` | `LAB_DESCRIPTION` | What the lab cares about. Drives both the prefilter and the LLM scoring. The variable is only used when the config has none. |
| `local_llm_url` | `LOCAL_LLM_URL` | OpenAI-compatible server, default `http://localhost:8000`. |
| `local_llm_model` | `LOCAL_LLM_MODEL` | Model name on that server. |
| `local_llm_api_key` | `LOCAL_LLM_API_KEY` | Bearer key, if the server requires one. |
| `ollama_url`, `ollama_model` | `OLLAMA_URL`, `OLLAMA_MODEL` | Fallback Ollama backend. |
| `ollama_timeout` | | Per-request timeout in seconds, for both backends. |
| `ollama_reprompt_attempts` | `OLLAMA_REPROMPT_ATTEMPTS` | JSON repair attempts. |
| `days_back`, `max_arxiv`, `max_biorxiv` | | Scan window and per-source caps. |
| `prefilter_size`, `max_interesting`, `min_score` | | Funnel sizes and score threshold. |
| `arxiv_contact_email` | `ARXIV_CONTACT_EMAIL` | Contact address in the arXiv User-Agent, as arXiv asks of automated clients. |
| `cache_dir`, `fetch_cache_ttl_seconds` | `PREPRINT_CACHE_DIR`, `FETCH_CACHE_TTL_SECONDS` | HTTP response cache. |

`SLACK_WEBHOOK_URL` is read from the environment only.

## Weekly schedule (macOS launchd)

`scripts/run_weekly_preprint_scan.sh` runs the scan, posts to Slack and keeps timestamped copies of each report. It loads secrets from `~/.config/preprint-scanner.env`:

```bash
SLACK_WEBHOOK_URL='https://hooks.slack.com/services/...'
LOCAL_LLM_URL='http://localhost:8000'
LOCAL_LLM_MODEL='Qwen3.8-27B-8bit'
OLLAMA_URL='http://127.0.0.1:11434'
OLLAMA_MODEL='gpt-oss:latest'
ARXIV_CONTACT_EMAIL='your.email@example.org'
```

Schedule it with a LaunchAgent at `~/Library/LaunchAgents/com.example.preprint-scan.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.preprint-scan</string>
  <key>ProgramArguments</key>
  <array><string>/path/to/repo/scripts/run_weekly_preprint_scan.sh</string></array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key><integer>2</integer>
    <key>Hour</key><integer>11</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key><string>/tmp/preprint-scan.log</string>
  <key>StandardErrorPath</key><string>/tmp/preprint-scan.err.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.preprint-scan.plist
launchctl kickstart -k gui/$(id -u)/com.example.preprint-scan
```

The Mac has to be awake and online at the scheduled time; launchd does not retry a failed run.

## GitHub Actions (optional)

`.github/workflows/preprint-scan.yml` can run the scan by hand from the Actions tab. It has no schedule, expects a committed `config/lab_profile.yaml` and a `SLACK_WEBHOOK_URL` secret, and falls back to heuristic scoring unless `OLLAMA_URL` points at a reachable server.

## Project layout

```
scripts/scan_preprints.py            fetch, prefilter, LLM rerank, summaries, reports
scripts/post_to_slack.py             Slack digest via incoming webhook
scripts/run_weekly_preprint_scan.sh  scheduled entry point
config/lab_profile.example.yaml      template for the lab profile and settings
```
