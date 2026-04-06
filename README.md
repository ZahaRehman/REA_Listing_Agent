# Final Pipeline — Production

Self-contained, production-ready agentic listing pipeline.

## Structure

```
final_pipeline/
  pipeline.ipynb          ← Run this notebook to process all agencies
  config.py               ← Env var validation + feature flags
  runner_utils.py         ← Per-agency processing logic
  agentic_pipeline/       ← 4-node LangGraph graph (Planner→Executor→Validator→Evaluator)
  schemas/
    rea_listing.xsd       ← GPN V7.0 XSD schema (required)
  listingService.py       ← Supabase DB client
  pipeline_utils.py       ← Utilities (extract_listing_details_from_gpn, etc.)
  validation_utils.py     ← XML validation + email helpers
  s3_utils.py             ← S3 upload helpers
  sftp_utils.py           ← SFTP download helpers
  llm_utils.py            ← LLM call helpers
  constants.py            ← Env var constants
  requirements.txt        ← Python dependencies
  .env.example            ← Copy to .env and fill in production values
```

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure environment
cp .env.example .env
# Edit .env with production Supabase URL, LLM key, SFTP creds, S3 creds

# 3. Run the pipeline
jupyter notebook pipeline.ipynb
# OR: jupyter nbconvert --to notebook --execute pipeline.ipynb
```

## Key Differences from Dev Pipeline

| Feature | Dev (`pipeline.ipynb`) | Prod (`final_pipeline/pipeline.ipynb`) |
|---|---|---|
| Agency filter | `TEST_AGENCY_ID` hardcoded | All verified agencies |
| Phoenix tracing | Enabled (localhost:6006) | Disabled by default |
| Emails | `DISABLE_EMAILS=true` | Enabled (set false) |
| Auto-subscription | `DISABLE_AUTO_SUBSCRIPTION=true` | Enabled (set false) |
| Reasonableness agent | Called | Removed — Evaluator node handles sanity |
| RAGAS eval cells | Inline | Separate (`eval/evals_pipeline.ipynb`) |
| team_queue writes | Yes | Never — FIX via `sanity_check_status` only |

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `SUPABASE_URL` | yes | — | Production Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | — | Supabase service-role key |
| `LLM_API_KEY` | yes | — | API key for the configured LLM provider |
| `LLM_PROVIDER` | yes | — | `google` or `openai` |
| `LLM_MODEL` | yes | — | Model name (e.g. `gemini-2.0-flash`) |
| `DISABLE_EMAILS` | no | `false` | Set `true` to suppress Resend emails |
| `DISABLE_AUTO_SUBSCRIPTION` | no | `false` | Set `true` to skip Stripe auto-subscription |
| `PHOENIX_ENABLED` | no | `false` | Set `true` to enable Arize Phoenix OTel tracing |
| `REA_XSD_PATH` | no | `schemas/rea_listing.xsd` | Path to GPN V7.0 XSD file |

`config.validate_env()` is called at notebook startup and halts with a descriptive error if any required variable is missing.

## Pre-validation

Before each listing is sent to the LLM graph, `pre_validate_listing()` rejects:
- Rental / holiday-rental listings (root tag, channel, or listing-type) — saves LLM credits
- Listings from restricted countries in any address field (country, suburb, city, state, municipality, district)

Rejected listings are recorded in the `listings` table with `transformation_status=rejected` and a descriptive `feedback_message`. The agentic graph is never called for rejected listings.

## DB Columns Written Per Listing

Every successfully transformed listing writes the following columns to the `listings` table:

| Column | Values | Source |
|---|---|---|
| `structural_validation_status` | `pass` / `fail` | `validator_result.passed` |
| `sanity_check_status` | `PASS` / `FAIL` / `FIX` | `evaluator_assessment.sanity` + `warning_note` |
| `sanity_check_response` | JSON object | `_build_ui_sanity_response()` |
| `warning_note` | string or `None` | Planner `final_status` (Withdrawn, Sold, price anomaly) |
| `listing_details.*` | upserted row | `extract_listing_details_from_gpn()` on final GPN XML |

`sanity_check_status` is set to `FIX` whenever `warning_note` is non-null or `evaluator_assessment.sanity.check_required` is `True`. The `team_queue` table is **never** written by this pipeline — all flagging is done via `sanity_check_status` and `sanity_check_response`.

## Notebook Cell Structure

| Cell | Purpose |
|---|---|
| 1 | `pip install` (no Phoenix/openinference packages) |
| 2 | Imports, `validate_env()`, `get_xsd_path()`, logger init, DB init, SFTP download, load all agencies |
| 3 | XML validation + pre-validation + agentic processing loop + emails |
| 4 | Deactivation — `batch_deactivate_flag_only()` for listings absent from current feed |
| 5 | Auto-subscription — `subscribe_agency_to_monthly_plan()` for eligible agencies |
| 6 | S3 upload — `complete.xml`, per-agency XMLs, pipeline logs |
| 7 | SFTP cleanup — delete local files from `sftp_download/<agency>/` |
| 8 | Markdown note pointing to `eval/evals_pipeline.ipynb` |

## Logging

Logs are written to `pipeline_logs/logfile_<YYYYMMDD>.log`. The directory is created automatically if it does not exist.

## Evaluation

Run `eval/evals_pipeline.ipynb` separately for RAGAS and deterministic scoring.
Do **not** add eval cells to this notebook.
