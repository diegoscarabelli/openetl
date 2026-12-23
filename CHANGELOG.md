# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

- **Garmin steps, floors and intensity minutes no longer keep partial interval totals** (ported from `garmin-health-data` [#112](https://github.com/diegoscarabelli/garmin-health-data/pull/112)): Garmin reports these as totals per 15-minute interval, and an interval read before it ended, or before the watch fully synced, has a partial total. The rows were insert-only (`ON CONFLICT DO NOTHING`), so reprocessing the same date never corrected them and daily sums stayed too low. A stored interval is now replaced when the new total is larger (for floors, `ascended + descended`); a smaller or zero total never replaces a stored one. This uses a new `only_if_greater` argument of `upsert_model_instances` in `dags/lib/sql_utils.py` (NULL counts as 0); other callers are unchanged. To correct existing rows, extract and process the affected dates again. No schema or permission change is needed: `airflow_garmin` already has `UPDATE` on the `garmin` schema.

- **A Garmin FIT lap or split message that lists a field twice no longer quarantines the FileSet** (ported from `garmin-health-data` [#113](https://github.com/diegoscarabelli/garmin-health-data/pull/113)): some devices (seen on walking activities from the Garmin Cirqa band) write one lap message with `enhanced_avg_speed` and `enhanced_max_speed` twice. Both copies were flushed into `garmin.activity_lap_metric`, the primary key `(activity_id, lap_idx, name)` rejected them, and the whole FileSet failed and was moved to quarantine. Lap metrics by `(lap_idx, name)` and split metrics by `(split_idx, name)` are now coalesced before insert, the same way as duplicate time-series rows: the last value wins and a warning names the activity and file.

- **Garmin extract no longer issues backwards-range API calls when the pipeline is already up to date** (ported from `garmin-health-data` [#77](https://github.com/diegoscarabelli/garmin-health-data/issues/77)): the resolved start date (`prev_data_interval_end_success`, or an inverted caller-supplied range) can land after the resolved end date. Previously `extract()` still discovered accounts, constructed a `GarminExtractor`, and issued per-data-type API calls over the backwards range (including `MENSTRUAL_CYCLE_DAY`'s ~90-day retroactive-refresh window) before finally raising `AirflowSkipException` ("No Garmin Connect data found"). It now raises `AirflowSkipException` immediately when the resolved start is after the end, before any account discovery or API calls. Same-day windows stay inclusive and still dispatch.

- **Garmin extract task silently masked all-account failures as `Success`**: when every discovered Garmin account hit an account-level exception (e.g., the per-account try/except caught a DNS resolution error during auth, or every token expired at once), the per-account loop swallowed the exceptions, no files were extracted, and the task raised `AirflowSkipException` ("No Garmin Connect data found"). Airflow marked the DagRun **Success** in the UI (with downstream tasks pink-skipped), so the operator had no signal anything was wrong. Worse, `prev_data_interval_end_success` advanced past the failure window, breaking the `data_interval_start` resume mechanism — subsequent manual or scheduled triggers would not auto-backfill the gap. The extract task now distinguishes the two cases: if every discovered account failed, it raises `AirflowFailException`, marking the run **Failed** so the operator is alerted, callbacks fire, and `prev_data_interval_end_success` does not advance — the next successful run automatically backfills the missing window. The legitimate-empty case (every account authenticated, the API returned no data for the requested window) still raises `AirflowSkipException` as before.

### Added

- **Garmin strength training data** ([#113](https://github.com/diegoscarabelli/openetl/issues/113), [#114](https://github.com/diegoscarabelli/openetl/pull/114)): First-class support for strength training activities with two new tables and a new API data source.
  - `garmin.strength_exercise`: Per-exercise aggregates (sets, reps, volume, duration, max weight) derived from `summarizedExerciseSets` in the activities list.
  - `garmin.strength_set`: Per-set granular data (set type, duration, reps, weight, ML-classified exercise name/category) from the `/activity-service/activity/{id}/exerciseSets` API endpoint.
  - Extraction automatically fetches exercise sets for `strength_training` and `fitness_equipment` activity types alongside FIT file downloads.
  - Both tables use delete+insert for reprocessing since composite PK components can change.
  - `EXERCISE_SETS` registered as a new data type in `GarminDataRegistry`.

  **Database migration:**

  Run the following SQL against the `lens` database as a superuser (e.g., `postgres`):

  ```sql
  -- 1. Create tables, indexes, and comments.
  -- Execute the strength_exercise and strength_set DDL blocks from:
  --   dags/pipelines/garmin/tables.ddl (lines 2188-2310)
  --
  -- Or run the full DDL file (all CREATE statements use IF NOT EXISTS):
  \i dags/pipelines/garmin/tables.ddl

  -- 2. Grant permissions.
  -- The airflow_garmin user needs INSERT/UPDATE (already granted schema-wide)
  -- plus table-specific DELETE for the delete+insert pattern:
  GRANT DELETE ON garmin.strength_exercise TO airflow_garmin;
  GRANT DELETE ON garmin.strength_set TO airflow_garmin;

  -- 3. Grant read access (if not already covered by default privileges):
  GRANT SELECT ON garmin.strength_exercise TO readers;
  GRANT SELECT ON garmin.strength_set TO readers;
  ```

  Alternatively, re-run the full IAM script (idempotent):
  ```bash
  psql -U postgres -d lens -f dags/iam.sql
  ```

- **Garmin extraction: failure isolation, retries, and ACTIVITIES_LIST disk-read** ([#134](https://github.com/diegoscarabelli/openetl/issues/134)): back-port of the Garmin pipeline hardening from [garmin-health-data#38](https://github.com/diegoscarabelli/garmin-health-data/pull/38). The Garmin extract task now isolates failures at three levels (per-date, per-data-type, per-activity), retries transient network errors with exponential backoff (2s → 8s → 30s, 4 attempts), and reads the saved `ACTIVITIES_LIST` JSON from `ingest/` instead of re-calling `get_activities_by_date` for every multi-day extract.
  - `_with_retries(fn, *args, **kwargs)` helper wraps every Garmin API call (per-day data, NO_DATE types, activity-list fetch, activity download, exercise-sets fetch) for transient-error absorption.
  - Per-date isolation in `_extract_day_by_day` (renamed from `_process_day_by_day`): one failed day no longer aborts the rest of the date range.
  - Per-data-type isolation in `extract_garmin_data`: one failed type no longer aborts the rest of the account.
  - Per-activity isolation in `extract_fit_activities`: any exception on one activity download is logged with the activity ID; the loop continues. The `get_activities_by_date` call is wrapped so a list-fetch failure records an `ACTIVITIES_LIST` failure cleanly instead of silently producing zero activities.
  - `_load_activities_list_from_disk()` reads and merges per-day `ACTIVITIES_LIST_<date>.json` files within the extractor's `[start_date, end_date]` window, deduping by `activityId` and dropping entries without one. Stale leftover files outside the window are skipped so they never trigger out-of-window FIT downloads. Falls back to a live API call if any file is unreadable OR if the on-disk files don't cover every day in the window (a partial extract that recorded per-day failures would otherwise silently make the FIT-download loop skip activities for the missing days).
  - End-of-task summary lists every per-data-type / per-date / per-activity failure grouped by account first then by data type (capped at 5 per type), so multi-account runs can attribute every gap to the right user. The summary is logged BEFORE the no-files `AirflowSkipException` so a "no files extracted, but per-day failures recorded" run still surfaces what went wrong.
  - `ExtractionFailure` carries the extractor's `user_id`, populated automatically at every append site.

### Fixed

- **`UNIQUE constraint failed: activity_ts_metric` on FIT files with sub-second sampling** (back-port of [garmin-health-data#36](https://github.com/diegoscarabelli/garmin-health-data/issues/36)): the FIT record-frame parser now reads the optional `fractional_timestamp` field paired with `timestamp` and combines them, so high-frequency devices (e.g. Fenix 7 at 2Hz smart-recording) get distinct rows per sub-second sample. Belt-and-suspenders dedup-by-(timestamp, name) before `session.add_all` handles legacy FIT files without `fractional_timestamp`, with a warning that names the activity_id and source filename.
- **Makefile `format` target accepts docformatter exit code 3**: `docformatter --in-place` exits 3 to signal "files modified"; the `format` target now treats exit 3 as non-fatal so the pre-commit hook passes on the first run after editing any docstring. Exit 1 (real docformatter errors like parse failures) continues to fail the target as intended.
