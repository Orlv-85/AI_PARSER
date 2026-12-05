<!-- code-doc
module: src/app/usecases/daily/enrichment.py
covers:
  - src/app/usecases/daily/enrichment.py
  - src/app/core/daily/provider_requests.py
  - src/app/core/daily/titles.py
  - scripts/run_daily_digest_job.sh
  - scripts/run_daily_fetch_job.sh
-->
# Daily digest enrichment

## Behavior

```mermaid
flowchart LR
  fetch["Daily fetch"] --> pause{"Collection paused?"}
  pause -- yes --> held["Keep prior digest; write held report"]
  pause -- no --> scope["Load complete UTC day with day_articles"]
  scope --> reuse["Reuse validated summaries"]
  reuse --> paid["Enrich remaining articles through PilotJournal"]
  paid --> publish["Back up prior digest; publish atomically"]
  held --> catchup["Next successful fetch requests catch-up"]
  publish --> catchup
  catchup --> days["Publish eligible held days oldest first"]
```

- `day_articles` selects the complete stored UTC day; previously validated summaries are reused.
  Tests: `test_complete_day_more_than_200_and_preserves_history`,
  `test_new_summary_review_then_resume_without_provider_calls`,
  `test_day_articles_end_is_exclusive_and_undated_rows_use_publication_day`.
- Only pending sources without matching admission proof are acquired. Admission proof must match
  both rubric and source hash. Tests: `test_publish_day_acquires_only_pending_sources`,
  `test_admission_from_proof_rejects_wrong_rubric_or_source`.
- Remaining articles use `PilotJournal`, bounded by `CAPS`; uncertain transport failures retain
  their reservation and retry under `TRANSPORT_REVIEW_REASON` and `TRANSPORT_RETRY_DELAYS`.
  Tests: `test_dropped_connection_is_retried_after_one_then_five_minutes`,
  `test_transport_retries_exhausted_fails_day_without_more_dispatch`,
  `test_publish_day_dispatch_sees_committed_reservation`.
- Provider bodies, schema versions and request keys stay deterministic; reservations include the
  byte allowance, accept exact bounds, reject unsupported output caps, and use `PRICES`.
  Tests: `test_publish_day_preserves_request_fields_and_comparison_provenance`,
  `test_summary_request_schema_and_key_versions`,
  `test_jev_request_byte_bound_includes_allowance_and_accepts_exact_limit`,
  `test_deepseek_reservation_exact_byte_bound_and_pricing`,
  `test_deepseek_reservation_rejects_unapproved_output_cap_with_small_input`.
- Reuse checks the applied summary, fact count, word and character limits, source hash and
  literal quotes after rubric, semantic support and category. Invalid proof returns false.
  Tests: `test_reusable_rejects_invalid_proof`, `test_reusable_rejects_malformed_provenance`,
  `test_reusable_summary_boundaries`, `test_reusable_rejects_mismatched_applied_summary`.
- Review validates model, finish reason and boolean flags in that order; reasons are bounded.
  Invalid paid assessments or reviews stop the day with their billed responses retained;
  unresolved assessments, unsupported or overlong summaries hold an article. Only the
  conservative fallback input/output bound is converted from a value error to an input hold.
  Tests: `test_parse_review_flags_and_reason`, `test_parse_review_rejects_invalid_schema`,
  `test_parse_review_checks_model_before_choices_and_finish_before_json`,
  `test_invalid_provider_answers_preserve_digest_and_billed_journal`,
  `test_non_kept_assessment_holds_without_summary_calls`,
  `test_enrich_fallback_bound_is_held_but_other_value_errors_propagate`,
  `test_long_grounded_summary_is_held_before_semantic_review`,
  `test_grounded_summary_accepts_exact_length_limits`,
  `test_malformed_summary_records_exception_class`, `test_salvage_accepts_exact_length_limits`,
  `test_review_schema_recovery_does_not_regenerate_summary`.
- A collection pause is checked before provider setup. It writes `held_collection_paused`, makes no
  provider call and leaves the previous digest unchanged. Tests:
  `test_paused_collection_holds_day_without_paid_calls`,
  `test_daily_publish_exits_two_for_held_collection`, `test_publish_day_preserves_pause_reason`.
- Publication backs up an existing digest, commits the new groups, and records the report with
  `private_write`. Failed work keeps the prior digest. Tests:
  `test_new_summary_review_then_resume_without_provider_calls`,
  `test_failure_retains_good_digest_and_records_reason`,
  `test_publish_day_scope_change_preserves_previous_digest`.
- `--catch-up` considers the last `DAILY_CATCH_UP_DAYS` completed UTC days, oldest first: days with
  a latest `held_collection_paused` report and yesterday when no report exists. The digest job runs
  signals for days it publishes; the fetch job requests catch-up after a successful fetch when a
  recent held report exists. After the daily signals the job runs `ai-news period-signals` (017) under
  the same lock with its own bounded timeout; its failure never changes the job result. Tests:
  `test_daily_job_period_signals_failure_keeps_success_and_removes_container`,
  `test_catch_up_publishes_held_days_oldest_first`,
  `test_catch_up_keeps_days_held_while_paused`, `test_catch_up_ignores_days_older_than_limit`,
  `test_daily_publish_catch_up_exits_two_when_a_day_is_held`,
  `test_digest_job_held_skips_signals_and_exits_zero`,
  `test_digest_job_catch_up_runs_signals_for_each_published_day`,
  `test_fetch_job_runs_catch_up_only_after_success_with_recent_hold`,
  `test_fetch_job_preserves_success_status_when_catch_up_fails`,
  `test_nightly_health_workflow_is_read_only`.
- Nightly health (`.github/workflows/nightly-health.yml`, 03:00 UTC, read-only) fails, and GitHub
  e-mails the failure, when collection is paused, today's fetch did not finish, yesterday's digest
  is not published with a scope of at least 5, or yesterday's daily-signals report in
  `logs/daily-digest.log` is missing, has a state other than `ok` (`cap_reached`,
  `deadline_reached`, ...) or a skipped brief. "Today" is the UTC day of the last 03:00 UTC slot
  (`date -u -d '3 hours ago'`), so a run GitHub starts late, after midnight but before the 02:00
  digest, checks the day it was scheduled for. Tests: `test_nightly_health_workflow_is_read_only`,
  `test_nightly_health_flags_signals_stopped_by_a_limit`, `test_nightly_health_days_follow_the_schedule`.
- The first summary request (`grounded_summary`, attempt 0) carries the rule tagged
  `SUMMARY_PROMPT_VERSION`: every name, number, role, product and attribution in a sentence appears
  in its own quote, and a claim is attributed only to a speaker its quote names. The repair requests
  and the review are unchanged. `enrichment_provenance` records the version as `summary_prompt`.
  Tests: `test_first_summary_request_keeps_details_in_quote`,
  `test_provenance_records_summary_prompt_version`.

## Decisions

- 2026-10-22 (owner): during a collection pause, publish the digest later when complete rather than
  on time with an incomplete one.
- 2026-10-22 (agent): nightly health requires a digest scope of at least 5,
  based on the observed scope of 11-100 on 2026-10-10..20 and 1 on the broken night.
- 2026-10-30 (owner): a paid cap or deadline that leaves a day unprocessed is reported by the
  nightly health failure e-mail from GitHub, not by a separate alert channel.
- 2026-10-24 (owner): the first summary request keeps every detail inside its quote (pilots 1-3,
  `docs/archive/2026-10/report-summary-grounding-pilot-2026-10-24.md`); a stricter review gate was rejected because
  it held ~20% of the digest.

## Invariants

- A held or failed publication never replaces an existing digest.
- Only completed UTC days are eligible for publication or catch-up.
- Daily fetch and digest share the host lock; catch-up stays inside the existing job budget.
- Summaries already published are reused as before: `reusable` does not depend on the summary
  prompt version. Tests: `test_reuse_ignores_summary_prompt_version`.

## Code map

- `enrichment.py`: day scope, validation/reuse, provider journal, publication and catch-up selection.
  - `source_row` picks the evidence for one article in this order: admitted stored content, an
    extracted source page (`_extracted_page_row`) unless its date disagrees with the stored one
    (`_page_dates_conflict`, which rejects the article), then confirmed stored content; both
    content paths need `SOURCE_MIN_CHARS` characters. Tests: the `test_source_row_*` set.
  - `publish_day` is the sequence pause check, `_provider_keys`, scope and acquisition,
    `_enrich_scope` (per-row resume, progress file), `_publish_digest` (groups, scope recheck,
    `_back_up_digest`, save).
  - `reusable` delegates applied limits to `_applied_summary_matches` and source hash to
    `_source_content_matches`; `source_row` uses `_confirmed_stored_row` for the final fallback.
  - `grounded_summary` uses `_daily_summary_request` for initial and repair prompts and
    `_check_summary_length` before review; `parse_review` checks flags with `_review_flags_valid`.
  - `enrich` uses `_daily_assessment`, `_daily_topic` and `_apply_enrichment` for validation,
    topic selection and stored fields/provenance.
- `core/daily/titles.py`: `digest_title`, the article title without aggregator decorations.
  Tests: `test_digest_title_strips_only_aggregator_decorations`.
- `core/daily/provider_requests.py`: request bodies, keys, reservations and parsing; `parse_jev` uses
  `_jev_topic` for the topic threshold. Tests: `test_jev_parse_topic_and_comparison_thresholds`,
  `test_jev_topic_boundary_and_unresolved_comparison`,
  `test_jev_choice_validation_precedes_probability_and_cleanup`,
  `test_summary_length_review_starts_after_eighty_words`.
- `cli/daily.py`: `daily-publish` options and exit codes.
- `run_daily_fetch_job.sh`: fetch lock and post-fetch catch-up dispatch.
- `run_daily_digest_job.sh`: publication, held result handling, signals and shared budget.
- `.github/workflows/nightly-health.yml`: read-only checks for collection, fetch, digest and signals health.

## Tests

- `tests/unit/test_daily_enrichment.py`: publication, reuse, holds and catch-up selection;
  `test_source_row_*` pin source selection (admitted stored content, extracted page, date checks,
  stored fallback).
- `tests/unit/test_daily_publish_day.py` (fixtures in `tests/unit/daily_fixtures.py`):
  `test_publish_day_*` pin the key guards, the progress file (not written for reused articles), the
  digest backup file content and the per-article commit.
- `tests/unit/test_deepseek_digest.py`: digest/fetch job shells and nightly workflow safety checks.
