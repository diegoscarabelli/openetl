# Data Pipeline: Garmin Connect

## Context

This document describes the ETL data pipeline which processes data sourced from Garmin Connect. The pipeline collects comprehensive health, fitness, and activity data using a vendored [`garmin_client/`](garmin_client/) module that handles SSO authentication and exposes the 16 Garmin Connect API endpoints used by the pipeline. The vendored client uses a five-strategy login fallback chain (portal web with `curl_cffi` TLS fingerprint impersonation, plain `requests` portal web, mobile cffi, mobile requests, and SSO embed widget as a last-resort) with a 30-45s anti-rate-limit delay between SSO page GET and credential POST, native DI OAuth2 token exchange and rotating-refresh persistence, and multi-factor authentication (MFA) support. No external Garmin client library is required.

The goal of this pipeline is to support downstream data consumers in generating analytics that provide insights into personal health metrics, training performance, sleep quality, and activity tracking for comprehensive wellness monitoring and optimization.

The data includes:

| Dataset | Content | API Endpoint | Example |
|-------------|--------|-------------|---------------|
| **Sleep** | Sleep stage duration, movement, levels, restless moments, heart rate (redundant with Heart Rate dataset), stress levels (redundant with Stress dataset), body battery (redundant with Stress dataset), HRV (5 mins interval time series), breathing disruptions count (event time-series), detailed scores, and sleep need. | `/wellness-service/wellness/dailySleepData/{display_name}?date={date}&nonSleepBufferMinutes=60` | [12345678_SLEEP_2025-08-07T12:00:00Z.json](./example_data/12345678_SLEEP_2025-08-07T12:00:00Z.json) |
| **Stress** | Stress level and body battery measurements (3 mins interval time-series). | `/wellness-service/wellness/dailyStress/{date}` | [12345678_STRESS_2025-08-07T12:00:00Z.json](./example_data/12345678_STRESS_2025-08-07T12:00:00Z.json) |
| **Respiration** | Breathing rate readings (2 mins interval and 1 hour aggregates time-series) and aggregated statistics. | `/wellness-service/wellness/daily/respiration/{date}` | [12345678_RESPIRATION_2025-08-07T12:00:00Z.json](./example_data/12345678_RESPIRATION_2025-08-07T12:00:00Z.json) |
| **Heart Rate (HR)** | Heart rate readings (2 mins interval time-series). | `/wellness-service/wellness/dailyHeartRate/{display_name}?date={date}` | [12345678_HEART_RATE_2025-08-07T12:00:00Z.json](./example_data/12345678_HEART_RATE_2025-08-07T12:00:00Z.json) |
| **Training Readiness** | Daily training readiness scores (generated multiple times a day) and associated features. | `/metrics-service/metrics/trainingreadiness/{date}` | [12345678_TRAINING_READINESS_2025-08-07T12:00:00Z.json](./example_data/12345678_TRAINING_READINESS_2025-08-07T12:00:00Z.json) |
| **Training Status** | VO2 max (generic and cycling) including heat and altitude acclimation, training load balance (low and high aerobic, anaerobic) with targets, acute/chronic workload ratio (ACWR), and feedback. | `/metrics-service/metrics/trainingstatus/aggregated/{date}` | [12345678_TRAINING_STATUS_2025-08-07T12:00:00Z.json](./example_data/12345678_TRAINING_STATUS_2025-08-07T12:00:00Z.json) |
| **Steps** | Number of steps and activity level (sedentary, sleeping, active, etc.) (15 mins interval time-series). | `/wellness-service/wellness/dailySummaryChart/{display_name}?date={date}` | [12345678_STEPS_2025-08-07T12:00:00Z.json](./example_data/12345678_STEPS_2025-08-07T12:00:00Z.json) |
| **Floors** | Floors climbed and descended (15 mins interval time-series). | `/wellness-service/wellness/floorsChartData/daily/{date}` | [12345678_FLOORS_2025-08-07T12:00:00Z.json](./example_data/12345678_FLOORS_2025-08-07T12:00:00Z.json) |
| **Intensity Minutes** | Weekly and daily moderate/vigorous intensity minutes with time-series data and goal tracking. | `/wellness-service/wellness/daily/im/{date}` | [12345678_INTENSITY_MINUTES_2025-08-07T12:00:00Z.json](./example_data/12345678_INTENSITY_MINUTES_2025-08-07T12:00:00Z.json) |
| **Body Composition** | Scale weigh-ins: weight, BMI, body fat %, body water %, bone mass, muscle mass, physique rating, visceral fat, metabolic age. Every weigh-in is captured when the user weighs more than once a day. | `/weight-service/weight/range/{start}/{end}?includeAll=true` | [12345678_BODY_COMPOSITION_2025-08-07T12:00:00Z.json](./example_data/12345678_BODY_COMPOSITION_2025-08-07T12:00:00Z.json) |
| **Personal Records** | All-time personal bests steps, running, cycling, swimming, strength. | `/personalrecord-service/personalrecord/prs/{display_name}` | [12345678_PERSONAL_RECORDS_2025-08-07T12:00:00Z.json](./example_data/12345678_PERSONAL_RECORDS_2025-08-07T12:00:00Z.json) |
| **Race Predictions** | Predicted running times based on current fitness level. | `/metrics-service/metrics/racepredictions/latest/{display_name}` | [12345678_RACE_PREDICTIONS_2025-08-07T12:00:00Z.json](./example_data/12345678_RACE_PREDICTIONS_2025-08-07T12:00:00Z.json) |
| **Running Tolerance** | Daily biomechanical running-load model: total impact load, running distance, tolerated running-load ceiling, and week grouping. Populated only for accounts with a compatible watch. | `/metrics-service/metrics/runningtolerance/stats?startDate={start}&endDate={end}&aggregation=daily` | [12345678_RUNNING_TOLERANCE_2025-08-07T12:00:00Z.json](./example_data/12345678_RUNNING_TOLERANCE_2025-08-07T12:00:00Z.json) |
| **User Profile** | User profile settings including gender, weight, height, birthday, VO2 max (running and cycling), and lactate threshold (speed and heart rate). | `/userprofile-service/userprofile/user-settings` | [12345678_USER_PROFILE_2025-08-07T12:00:00Z.json](./example_data/12345678_USER_PROFILE_2025-08-07T12:00:00Z.json) |
| **Activities List** | Numerous aggregated metrics for user-recorded activities. | `/activitylist-service/activities/search/activities` | [12345678_ACTIVITIES_LIST_2025-08-07T12:00:00Z.json](./example_data/12345678_ACTIVITIES_LIST_2025-08-07T12:00:00Z.json) |
| **Multi-Sport Legs** | Per-leg child activities of a multi-sport (duathlon/triathlon) parent, fetched via the parent's `metadataDTO.childIds`. Each leg is stored as its own activity linked by `parent_activity_id`, with per-leg sport aggregates from the leg's `summaryDTO`. | `/activity-service/activity/{activity_id}` | [12345678_MULTISPORT_CHILDREN_20000000001_2025-08-07T12:00:00Z.json](./example_data/12345678_MULTISPORT_CHILDREN_20000000001_2025-08-07T12:00:00Z.json) |
| **Exercise Sets** | Per-set granular data from strength training activities, including exercise categories, repetition counts, weight, and set-level timing. Per-exercise aggregates are derived from summarized exercise data in the activities list. | `/activity-service/activity/{activity_id}/exerciseSets` | [12345678_EXERCISE_SETS_19983039914_2025-08-07T12:00:00Z.json](./example_data/12345678_EXERCISE_SETS_19983039914_2025-08-07T12:00:00Z.json) |
| **Activity Data (FIT)** | Detailed time-series metrics from sports activities including lap metrics, split metrics, and record-level data with device information. Proprietary binary format optimized for compactness and interoperability. Follows the [FIT Protocol](https://developer.garmin.com/fit/protocol/).| `/download-service/files/activity/{activity_id}` | [12345678_ACTIVITY_19983039914_2025-08-07T12:00:00Z.fit](./example_data/12345678_ACTIVITY_19983039914_2025-08-07T12:00:00Z.fit) |

### Standalone Python Package: garmin-health-data

The [garmin-health-data](https://pypi.org/project/garmin-health-data/) package provides a standalone Python CLI tool for extracting Garmin Connect health and fitness data to a local SQLite database. For minimal setup requirements, the database schema, extraction logic, and data processing code mirror this OpenETL pipeline, adapted to run without the enterprise-grade orchestration (Airflow) and time-series optimization (TimescaleDB) that OpenETL provides. This package is ideal for users who want a quick and easy way to extract their Garmin data locally in a well-structured SQLite file.

## Airflow DAG

* [DAG code](dag.py)

* DAG schedule: Daily at 1:00 AM Los Angeles time using `timedelta(days=1)`

* DAG ID: garmin

* Task dependency: `extract >> ingest >> batch >> process >> store`

The DAG uses a custom configuration with [`ETLConfig`](../../lib/etl_config.py) that defines file types from [`GARMIN_FILE_TYPES`](constants.py#GARMIN_FILE_TYPES), processing parameters (`max_process_tasks=3`, `min_file_sets_in_batch=1`), and custom task sequence using `apply_default_task_sequence=False`.

**Data Interval Management with Jinja Templating:**

The extract task uses Jinja templating to dynamically determine the date range for data extraction:

```python
op_kwargs={
    "data_interval_start": (
        "{{ dag_run.conf.get('data_interval_start', "
        "prev_data_interval_end_success) }}"
    ),
    "data_interval_end": (
        "{{ dag_run.conf.get('data_interval_end', " "data_interval_end) }}"
    ),
}
```

* **Schedule**: `timedelta(days=1)` starting at `2008-01-01 01:00:00 America/Los_Angeles`
* **Execution**: Daily at 1:00 AM Los Angeles time
* **Data Interval Behavior**: Each run processes data from the previous day.

**Manual Run Override:**
When triggering manually with custom configuration:
```json
{
  "data_interval_start": "2025-09-15T00:00:00Z",
  "data_interval_end": "2025-09-16T00:00:00Z"
}
```
The Jinja templates will use these custom values instead of the scheduled intervals, allowing for historical data processing or custom date ranges.

**Historical Data Backfill:**

To load historical data when first setting up the pipeline (or to fill gaps), follow these steps:

1. **Comment out the schedule interval** in [`dag.py`](dag.py) to prevent scheduled runs from triggering during backfill:
   ```python
   # dag_schedule_interval=timedelta(days=1),
   ```

2. Trigger a manual DAG run via the Airflow UI:
   - Click the "Trigger DAG" button for the garmin DAG
   - Select **"Single Run"** (NOT "Backfill")
     - **Single Run**: One DAG run processes the entire date range in a single execution
     - **Backfill**: Creates multiple DAG runs (one per schedule interval) - avoid this as it would create thousands of runs for a large date range
   - In the "Configuration JSON" field, specify your desired date range:
     ```json
     {
       "data_interval_start": "2015-01-01T00:00:00Z",
       "data_interval_end": "2025-01-01T00:00:00Z"
     }
     ```
   - Optionally filter by account or data type to scope the backfill:
     ```json
     {
       "data_interval_start": "2015-01-01T00:00:00Z",
       "data_interval_end": "2025-01-01T00:00:00Z",
       "accounts": ["12345678"],
       "data_types": ["SLEEP", "HEART_RATE", "ACTIVITY"]
     }
     ```
   - Click "Trigger" to start processing

3. **Uncomment the schedule interval** in [`dag.py`](dag.py) after backfill completes to resume normal daily scheduled runs:
   ```python
   dag_schedule_interval=timedelta(days=1),
   ```

The single DAG run will extract and process all Garmin data within the specified period. Note that processing years of historical data may take considerable time, and Garmin API rate limits may apply for very large date ranges.

### Extract task

[Code](extract.py)

The custom extract task uses the [`GarminExtractor`](extract.py) class to download data from Garmin Connect for the specified date range using the vendored [`garmin_client/`](garmin_client/) module. Files are saved with standardized naming conventions to the ingest directory for downstream processing.

**Multi-Account Support:**

The pipeline supports multiple Garmin Connect accounts (e.g., family members). Accounts are discovered automatically by scanning subdirectories in `~/.garminconnect/`, where each subdirectory is named by the Garmin user ID and contains authentication tokens:

```text
~/.garminconnect/
├── 12345678/    # Account A tokens
└── 87654321/    # Account B tokens
```

To set up a new account, run [`refresh_garmin_tokens.py`](utility_scripts/refresh_garmin_tokens.py) once per account. The script authenticates with Garmin Connect, auto-detects the user ID, and saves tokens to the appropriate subdirectory. Repeat for each account you want to include in the pipeline.

During extraction, the pipeline loops over all discovered accounts sequentially, so total extraction time scales linearly with the number of accounts. For most setups (a few family members) this is not a concern. If extraction latency becomes a bottleneck with many accounts, the extract task could be parallelized using Airflow dynamic task mapping in a future iteration.

Error isolation ensures that one account failing authentication does not block extraction for other accounts.

To extract data for specific accounts or data types only (e.g., during a backfill for a newly added account, or resuming a partial backfill), use the `accounts` and `data_types` keys in the DAG run configuration:

```json
{
  "data_interval_start": "2015-01-01T00:00:00Z",
  "data_interval_end": "2025-01-01T00:00:00Z",
  "accounts": ["12345678"],
  "data_types": ["TRAINING_STATUS", "STEPS", "ACTIVITY"]
}
```

If `accounts` is omitted, all discovered accounts are extracted. If `data_types` is omitted, all available data types are extracted. Valid data type names are defined in [`GARMIN_DATA_REGISTRY`](constants.py).

**Authentication Integration:**

* OAuth2 Bearer token authentication via the vendored [`garmin_client/`](garmin_client/) module. The pipeline calls `GarminClient.from_tokens(token_dir)`, which loads existing tokens, populates `display_name`/`full_name` from `/userprofile-service/socialProfile` (the `/userprofile-service/userprofile/profile` endpoint returns 404 against DI Bearer auth), and returns a client ready to make API calls.
* Token storage: `~/.garminconnect/<user_id>/garmin_tokens.json` per-account subdirectories. The file is a JSON object with three keys: `di_token` (~18h Bearer access token), `di_refresh_token` (~30d rotating refresh token), and `di_client_id` (DI OAuth2 client ID extracted from the JWT). The format is identical to the layout that the upstream `python-garminconnect` library used, so existing tokens migrate to the vendored client with no re-bootstrapping.
* Token bootstrap utility: [`refresh_garmin_tokens.py`](utility_scripts/refresh_garmin_tokens.py) script for initial setup (run once per account). Walks through the five-strategy SSO login chain, prompts for an MFA code if required, auto-detects the Garmin user ID via `client.get_user_profile()`, and writes the resulting tokens to disk.
* Multi-Factor Authentication (MFA) support with interactive prompts.
* Token lifecycle:
  * **Access token** (Bearer, ~18h): used in the `Authorization` header for every API request. Auto-refreshed transparently by the vendored client when within 15 minutes of expiry, or on a 401 retry.
  * **Refresh token** (~30d, rotates on use): used to obtain new access tokens without re-entering credentials. Each refresh response includes a new refresh token, which the client writes back to `garmin_tokens.json` immediately. As long as the pipeline runs at least once every 30 days, the chain stays alive indefinitely.
  * **30-day expiry**: if the pipeline is idle longer than that, the refresh token expires and `refresh_garmin_tokens.py` must be re-run with email + password (+ MFA) to bootstrap a fresh pair.
  * The token directory must be mounted read-write so refreshed tokens are persisted to disk.
* Error handling: Authentication failures are logged per-account with detailed troubleshooting instructions.

The task extracts data types defined in [`GARMIN_DATA_REGISTRY`](constants.py#GARMIN_DATA_REGISTRY):

1. **FIT Activity Files**: Downloads binary FIT files for activities within the date range using `download_activity()` method
2. **JSON Wellness Data**: Retrieves 13 different data types using respective API methods defined in the data registry:
   - Daily data types (SLEEP, STRESS, RESPIRATION, etc.) using single date parameters
   - Range data types (ACTIVITIES_LIST) using date range parameters  
   - No-date data types (PERSONAL_RECORDS, RACE_PREDICTIONS, USER_PROFILE) retrieved once per run

The extract function applies conditional end date logic based on whether the start and end dates differ: if `end_date > start_date`, applies exclusive logic (subtracts 1 day from end_date); if `end_date = start_date`, applies inclusive logic (keeps same date).

**Example for September 18, 2025 run:**
* **Scheduled execution time**: 2025-09-18 01:00:00 America/Los_Angeles  
* **data_interval_start**: 2025-09-17 01:00:00 America/Los_Angeles (previous day's execution time)
* **data_interval_end**: 2025-09-18 01:00:00 America/Los_Angeles (current execution time)
* **Extract processing**: Since `end_date > start_date` (Sept 18 > Sept 17), applies **exclusive logic**
* **Actual end_date used**: 2025-09-17 (Sept 18 - 1 day)
* **Data processed**: Garmin data for September 17, 2025 only (single day)

### Ingest task

The ingest task utilizes the standard `ingest()` function from the [Standard DAG](../../../README.md#standard-dag) pattern. It follows the default implementation, handling all extracted files without applying custom regular expressions for direct storage. This ensures consistent ingestion and prepares files for downstream batching and processing.

### Batch task

[Code](batch.py)

The batch task uses a custom [`batch()`](batch.py) callable (configured via `batch_callable` in ETLConfig) that groups files by `(user_id, timestamp)` instead of timestamp alone. This ensures files from different Garmin accounts are never mixed in the same FileSet, which is required for the processor's single-user assumption.

* Groups files by `(user_id, timestamp)` into processing batches using [`GARMIN_FILE_TYPES`](constants.py#GARMIN_FILE_TYPES) for file type coordination
* Extracts user_id from the filename prefix (before the first underscore)
* **Custom parameter**: `min_file_sets_in_batch=1`: sets the minimum number of file sets required in a batch to 1 (the lowest possible limit)
* **Custom parameter**: `max_process_tasks=8`: limits concurrent processing tasks for resource management

### Process task

[Code](process.py)

The custom process task uses the [`GarminProcessor`](process.py) class that inherits from the base [`Processor`](../../lib/dag_utils.py#Processor) class. It provides specialized processing logic for different Garmin data types including user profiles, activities, and health metrics.

**Database Schema Integration:**

* Database tables defined in [`tables.ddl`](tables.ddl).
* TimescaleDB hypertables defined in [`tables_tsdb.ddl`](tables_tsdb.ddl) for time-series data storage and efficient querying.
* PostGIS-dependent tables (e.g., `garmin.countries`) defined in [`tables_postgis.ddl`](tables_postgis.ddl); apply only when the PostGIS extension is installed.
* SQLAlchemy ORM models in [`sqla_models.py`](sqla_models.py) extending base class defined in [`sql_utils.make_base()`](../../lib/sql_utils.py#make_base).

The base schema in [`tables.ddl`](tables.ddl) contains 41 tables organized by category. The per-sample time-series tables are TimescaleDB hypertables (created from [`tables_tsdb.ddl`](tables_tsdb.ddl)). When PostGIS is enabled, an additional `garmin.countries` table is created from [`tables_postgis.ddl`](tables_postgis.ddl).

**User & Profile (2 tables)**
```
user (root table)
└── user_profile (fitness profile, physical characteristics)
```
*Foreign keys: `user_profile` → `user.user_id`*

**Activities (12 tables)**
```
activity (main activity records)
├── activity_event (FIT event messages: gear changes, timers, rider position, ...)
├── activity_hrv (beat-to-beat R-R interval series as a JSON array)
├── activity_lap_metric (lap-by-lap metrics)
├── activity_path (materialized GPS path as a JSON array)
├── activity_split_metric (split data)
├── activity_ts_metric (time-series sensor data, hypertable)
├── cycling_agg_metrics (cycling-specific aggregates)
├── running_agg_metrics (running-specific aggregates)
├── swim_length (per-length pool swim data)
├── swimming_agg_metrics (swimming-specific aggregates)
└── supplemental_activity_metric (additional activity metrics)
```
*Foreign keys: `activity` → `user.user_id`; all child tables → `activity.activity_id`*

**Sleep Metrics (7 tables)**
```
sleep (main sleep sessions)
├── sleep_level (sleep stage levels)
├── sleep_movement (movement during sleep)
├── sleep_restless_moment (restless periods)
├── spo2 (blood oxygen saturation)
├── hrv (overnight heart rate variability summary)
└── breathing_disruption (breathing events)
```
*Foreign keys: `sleep` → `user.user_id`; all child tables → `sleep.sleep_id`*

**Health Time-Series (8 tables)**
```
heart_rate (continuous heart rate measurements)
stress (stress level readings)
body_battery (energy level tracking)
respiration (breathing rate data)
steps (step counts and activity levels)
floors (floors climbed/descended)
intensity_minutes (activity intensity tracking)
body_composition (scale weigh-ins: weight, BMI, body fat, muscle mass, ...)
```
*Foreign keys: all tables → `user.user_id`*

**Training Metrics (5 tables)**
```
vo2_max (VO2 max estimates)
acclimation (heat/altitude acclimation)
training_load (training load metrics)
training_readiness (daily readiness scores)
running_tolerance (biomechanical running-load model)
```
*Foreign keys: all tables → `user.user_id`*

**Menstrual Cycle (3 tables)**
```
menstrual_cycle_day (per-day cycle state: phase, day-in-cycle)
menstrual_cycle_tag (per-day symptoms, moods, discharge)
menstrual_cycle_summary (per-cycle summaries: start date, period length, predicted)
```
*Foreign keys: all tables → `user.user_id`*

**Strength Training (2 tables)**
```
strength_exercise (per-exercise aggregates from summarizedExerciseSets)
strength_set (per-set granular data from exercise sets API)
```
*Primary keys: `strength_exercise` uses `(activity_id, exercise_category, exercise_name)`; `strength_set` uses `(activity_id, set_idx)`. Foreign keys: all tables → `activity.activity_id`*

**Records & Predictions (2 tables)**
```
personal_record (personal bests)
race_predictions (predicted race times)
```
*Foreign keys: all tables → `user.user_id`; `personal_record` → `activity.activity_id` (optional)*

**Database Upsert Methods:**

The ETL pipeline uses four complementary methods to populate the Garmin schema tables, each optimized for different data patterns and performance requirements.

**1. Bulk Upsert (`upsert_model_instances`). Used for 27 unique tables.**
- **Purpose**: Efficiently handle both inserts and updates using PostgreSQL's `INSERT ... ON CONFLICT DO UPDATE` syntax.
- **When used**: Standard tables where records may already exist (activities, daily summaries, body metrics, sleep data).
- **Why**: Provides optimal performance for batch operations while gracefully handling both new records and updates to existing data.
- **Key feature**: Automatically updates the `update_ts` timestamp (in tables that have one) on modifications while preserving `create_ts` on the original insert.

**2. ORM Merge (`session.merge`). Used for 3 sport-specific metrics tables.**
- **Purpose**: Upsert individual records using SQLAlchemy's ORM with primary key-based lookups.
- **When used**: Sport-specific metrics (swimming laps, cycling dynamics, running dynamics) with complex relationships.
- **Why**: Simplifies logic for low-volume tables where SQLAlchemy's relationship management provides value.
- **Tradeoff**: Lower performance than bulk upsert, but cleaner code for relationship-heavy single-record operations.

**3. Direct Insert (`session.add`). Used for 1 state-managed table.**
- **Purpose**: Insert new records after explicit state transitions on existing data.
- **When used**: Tables requiring pre-insert updates (e.g., `user_profile` where previous `latest=True` must become `latest=False`).
- **Why**: Provides explicit control over insertion order when state management is critical.
- **Pattern**: Typically follows `session.execute(update())` to modify existing records before inserting new ones.

**3b. Delete+Insert (`session.execute(delete())` + `session.add_all()`). Used for 9 tables.**
- **Purpose**: Full replacement of records for an activity to handle reprocessing where rows can be added, removed, or changed.
- **When used**: Strength training tables (`strength_exercise`, `strength_set`) and FIT-derived activity tables (`activity_ts_metric`, `activity_split_metric`, `activity_lap_metric`, `activity_path`, `activity_hrv`, `swim_length`, `activity_event`).
- **Why**: Standard upsert cannot handle removed rows (orphaned records persist). Delete+insert ensures a clean slate on each reprocessing.
- **Pattern**: Delete all rows for a given `activity_id`, then insert fresh rows within the same transaction. FIT metric tables use `add_all()` for straightforward ORM inserts. For very large row counts, a bulk insert approach could offer better performance.

The method selection balances three factors: **performance** (bulk operations preferred), **data integrity** (conflict handling when needed), and **code clarity** (ORM methods for complex relationships).

**Why There Are More Operations Than Tables:**

The pipeline runs more database operations than there are tables because some tables aggregate data from multiple sources:

- `vo2_max` receives 2 upsert operations both merging into the same daily record using different `update_columns`.
- `training_load` receives 3 upsert operations all contributing different columns to the same daily record.
- `user` is created via raw SQL `INSERT ... ON CONFLICT DO NOTHING` for initial user record creation.
- `strength_exercise` and `strength_set` each use a delete+insert pair (2 operations per table) for reprocessing safety.
- `activity_ts_metric`, `activity_split_metric`, `activity_lap_metric`, `activity_path`, `activity_hrv`, `swim_length`, and `activity_event` each use a delete+insert pair for idempotent FIT file reprocessing.
- FIT `session`-message metrics upsert into `supplemental_activity_metric` in addition to the API-sourced rows already written there.

This multi-source aggregation pattern (bulk upserts, ORM merges, a state-managed direct insert, delete+insert pairs, and one raw SQL insert) lets comprehensive daily records be built incrementally from different data sources while maintaining data integrity through conflict-aware upserts with column-specific updates.

**Processing Flow:**

The `process_file_set` method of the custom `GarminProcessor` class orchestrates the processing of all files in a `FileSet`, following a specific sequence to ensure data consistency and referential integrity.

#### 1. User Profile Information ([`_process_user_profile`](process.py#_process_user_profile))

User profile processing is executed first within `process_file_set` to establish the foundational user context required for all subsequent data processing. The method extracts the user ID from filenames and processes any USER_PROFILE files (under normal circumstances only one) to create or update the user's profile record. It ensures a minimal user record exists in the `garmin.user` table before proceeding with USER_PROFILE data processing.

* **JSON file structure**: Root object containing `userData` section with user demographics (gender, weight, height, birth date), preferences (time/measurement formats), and fitness metrics (VO2 max, lactate threshold, HR zones).
* **Target tables**: `garmin.user` for basic user identity and `garmin.user_profile` for detailed fitness metrics.
* **Database method**: Direct SQLAlchemy `session.add()` for `user_profile` table with manual `latest` flag management. User creation uses PostgreSQL `ON CONFLICT` SQL statements. When reprocessing, uses manual `latest` flag management: sets existing `latest=True` records to `latest=False`, then inserts new record with `latest=True`. All profile data updated except user identity.
* **User creation**: Uses `INSERT ... ON CONFLICT (user_id) DO NOTHING` to ensure user record exists in the `garmin.user` table.
* **Latest flag management**: Sets any existing `latest=True` record for same `user_id` to `latest=False`, then inserts new record with `latest=True`.
* **Data processing**: Extracts from `userData` section, processes 11 fields including demographics (full_name, gender, weight, height, birth_date) and fitness metrics (vo2_max_running/cycling, lactate thresholds, HR zones). Uses data as-is with no calculated fields. Uses `.get()` with conditional processing, gender lowercased if present, birthDate parsed to date if present, otherwise None.
* **Data excluded**:
  - All fields outside `userData` section ignored
  - `full_name` fallback from existing record if not in current data
* **Foreign key reference**: All other data tables use `user_id` as the foreign key reference to the `garmin.user` table.

#### 2. JSON Wellness Data Processing

The system processes 13 different JSON data types from [`GARMIN_DATA_REGISTRY`](constants.py) using enum-based routing with specialized functions:

**Activities List Processing** ([`_process_activities`](process.py#_process_activities))
* **JSON file structure**: Array of activity objects containing `activityId`, `activityName`, timestamps (`startTimeLocal`, `startTimeGMT`, `endTimeGMT`), nested objects (`activityType`, `eventType`, `privacy`), activity metrics (distance, duration, calories, heart rate), sport-specific fields (running cadence, power metrics, swimming metrics), and arrays (`userRoles`, `splitSummaries`).
* **Target tables**: `garmin.activity` (main), `running_agg_metrics`, `cycling_agg_metrics`, `swimming_agg_metrics`, `supplemental_activity_metric`.
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) for main activity with `["activity_id"]` with `on_conflict_update=True` (update logic); `session.merge()` for sport-specific tables, which uses primary keys for conflict resolution with update logic. When reprocessing, updates all mutable activity data except `activity_id`, `ts_data_available`, and `create_ts`.
* **Data processing**: Uses cascading `pop()` method to remove processed fields, enabling automatic supplemental metrics extraction from remaining fields with sport-specific metrics only processed if sport type matches. Separate processing functions for running, cycling, and swimming metrics with specialized field handling. Supplemental metrics capture all remaining fields not processed by other functions. Calculates `timezone_offset_hours` from local vs GMT time difference, creates timezone-aware `start_ts` and `end_ts` datetime objects, and adds `user_id` foreign key reference.
* **Data excluded**:
  - `userRoles` array containing API scope permissions for security.
  - `privacy` object with activity visibility settings for user privacy.
  - `splitSummaries` array containing detailed split/interval data structures. Detailed split and lap data is acquired via FIT files for each individual activity.
  - Complex nested structures (dictionaries and lists) from supplemental metrics.
  - User profile image URL fields (`ownerProfileImageUrl` variants) for privacy.
  - Non-numeric fields from supplemental metrics (only int, float, bool values stored).
  - Fields with null values from supplemental metrics.

**Sleep Data Processing** ([`_process_sleep`](process.py#_process_sleep))
* **JSON file structure**: Root object containing `dailySleepDTO` with sleep session metadata (sleep duration, window confirmation, timestamps) and five time-series arrays: `sleepMovement`, `restlessEndTimestampGMT`, `spo2Values`, `hrv`, `breathingDisruptions`.
* **Target tables**: `garmin.sleep` (main), `sleep_movement` (hypertable), `sleep_restless_moment` (hypertable), `spo2` (hypertable), `hrv` (hypertable), `breathing_disruption` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with dual conflict strategies: main `sleep` table uses `["user_id", "start_ts"]` with `on_conflict_update=True` for session metadata updates, five time-series tables use `["sleep_id", "timestamp"]` with `on_conflict_update=False` for insert-only data.
* **Data processing**: Extracts main sleep record from `dailySleepDTO` and processes 5 time-series arrays using cascading `pop()` operations. Movement (activity_level), restless moments (events), SpO2 (oxygen saturation), HRV (heart rate variability), breathing disruptions, with timestamp validation required (`if timestamp_str`) and empty arrays (`[]`) returning early without processing. Calculates `timezone_offset_hours` from local vs GMT time difference, creates timezone-aware `start_ts` and `end_ts` datetime objects, and adds `user_id` and `sleep_id` foreign key references.
* **Data excluded**: `sleepEndTimestampLocal` explicitly removed, any fields outside the 5 time-series arrays ignored.

**Training Status Processing** ([`_process_training_status`](process.py#_process_training_status))
* **JSON file structure**: Root object containing `mostRecentVO2Max` with nested `generic` and `cycling` VO2 max data including acclimation information, `mostRecentTrainingLoadBalance` with load balance metrics, and `mostRecentTrainingStatus` with ACWR and feedback data.
* **Target tables**: `garmin.vo2_max`, `acclimation`, `training_load`.
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True` across three interconnected tables using date-based conflict resolution. `vo2_max` uses `["user_id", "date"]` merging generic/cycling values per record, `acclimation` uses `["user_id", "date", "acclimation_type"]` for heat/altitude differentiation, `training_load` uses `["user_id", "date"]` aggregating balance/ACWR data from this function with intensity minutes data from cross-function processing, requiring `on_conflict_update=True` to merge complementary data fields.
* **Data excluded**: Fields outside the three main sections ignored; missing acclimation data handled gracefully.

**Training Readiness Processing** ([`_process_training_readiness`](process.py#_process_training_readiness))
* **JSON file structure**: Array of readiness objects containing `userProfilePK`, `calendarDate`, `timestamp`, `level` (MODERATE/HIGH/LOW), feedback messages (`feedbackLong`, `feedbackShort`), and associated feature scores.
* **Target table**: `garmin.training_readiness`.
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True` (update logic) and `["user_id", "timestamp"]` conflict columns. When reprocessing, updates all readiness data except `user_id`, `timestamp`.
* **Data processing**: Extracts daily readiness scores and associated features from JSON array with timestamp parsing and readiness score validation required. Calculates `timezone_offset_hours` from local vs UTC time difference, creates timezone-aware timestamp objects, and adds `user_id` foreign key reference.
* **Data excluded**: Fields outside readiness array ignored.

**Stress and Body Battery Processing** ([`_process_stress_body_battery`](process.py#_process_stress_body_battery))
* **JSON file structure**: Root object containing metadata (user profile, dates, min/max values) and two time-series arrays: `stressValuesArray` with timestamp-stress level pairs and `bodyBatteryValuesArray` with timestamp-battery level pairs.
* **Target tables**: `garmin.stress` (hypertable), `body_battery` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=False` (insert-only logic) and `["user_id", "timestamp"]` conflict columns for both tables. When reprocessing, duplicates are ignored, existing data unchanged.
* **Data processing**: Extracts from `stressValuesArray` and `bodyBatteryValuesArray` time-series with timestamp/value tuples. Adds `user_id` foreign key reference to all records.
* **Data excluded**: All fields outside the two time-series arrays ignored.

**Heart Rate Processing** ([`_process_heart_rate`](process.py#_process_heart_rate))
* **JSON file structure**: Root object containing metadata (user profile, dates, resting/min/max heart rates) and `heartRateValues` array with timestamp-heart rate pairs in 2-minute intervals.
* **Target table**: `garmin.heart_rate` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=False` (insert-only logic) and `["user_id", "timestamp"]` conflict columns. When reprocessing, duplicates are ignored, existing data unchanged.
* **Data processing**: Extracts from `heartRateValues` array, processes tuples of `[timestamp_ms, heart_rate_value]` requiring both `timestamp_ms` and `heart_rate_value` to be non-null (`if timestamp_ms and heart_rate_value is not None`). Adds `user_id` foreign key reference to all records.
* **Data excluded**: All fields outside `heartRateValues` array ignored.

**Steps Processing** ([`_process_steps`](process.py#_process_steps))
* **JSON file structure**: Array of step interval objects containing `startGMT`, `endGMT`, `steps` count, `pushes` count, and activity level classification (`primaryActivityLevel`).
* **Target table**: `garmin.steps` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True`, `only_if_greater=["value"]` and `["user_id", "timestamp"]` conflict columns. Each row is a 15-minute interval total, and an interval read before it ended, or before the watch fully synced, holds a partial total. When reprocessing, a stored interval is replaced only by a larger total; a smaller or zero total never replaces it.
* **Data processing**: Extracts from `summaryDTO` section, processes 15-minute intervals with step counts and activity levels. Creates timezone-aware timestamp objects from `endGMT` and adds `user_id` foreign key reference.
* **Data excluded**: All fields outside `summaryDTO` section ignored.

**Respiration Processing** ([`_process_respiration`](process.py#_process_respiration))
* **JSON file structure**: Root object containing metadata (user profile, dates, sleep periods) and `respirationValues` array with breathing rate measurements in 2-minute intervals.
* **Target table**: `garmin.respiration` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=False` (insert-only logic) and `["user_id", "timestamp"]` conflict columns. When reprocessing, duplicates are ignored, existing data unchanged.
* **Data processing**: Extracts from `respirationValues` time-series array with 2-minute interval measurements. Adds `user_id` foreign key reference to all records.
* **Data excluded**: Aggregated statistics and fields outside time-series array ignored.

**Intensity Minutes Processing** ([`_process_intensity_minutes`](process.py#_process_intensity_minutes))
* **JSON file structure**: Root object containing weekly/daily aggregate metrics (moderate/vigorous minutes, goals) and `wellnessIntensityDtoList` array with time-series intensity data.
* **Target tables**: `garmin.intensity_minutes` (hypertable), `training_load`.
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True` and `only_if_greater=["value"]` for `intensity_minutes` using `["user_id", "timestamp"]` conflict columns (a stored 15-minute interval total is replaced only by a larger one, as for steps), `on_conflict_update=True` (update logic) for `training_load` using `["user_id", "date"]` conflict columns. Multiple functions contribute to `training_load` records (this function contributes intensity minutes data, Training Status processing contributes balance and ACWR data). When reprocessing, training load data is updated except `user_id`, `date`.
* **Data processing**: Extracts from `wellnessIntensityDtoList` time-series and aggregate intensity data.
* **Dual processing**: Time-series data to intensity_minutes table, aggregate data to training_load table. Adds `user_id` foreign key reference and parses calendar date for training_load records.

**Floors Processing** ([`_process_floors`](process.py#_process_floors))
* **JSON file structure**: Root object containing metadata (timestamps) with `floorsValueDescriptorDTOList` describing array structure and `floorsValuesList` containing 15-minute interval floor ascent/descent data.
* **Target table**: `garmin.floors` (hypertable).
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True`, `only_if_greater=["ascended", "descended"]` and `["user_id", "timestamp"]` conflict columns. When reprocessing, a stored 15-minute interval is replaced only when the new `ascended + descended` total is larger, as for steps.
* **Data processing**: Extracts floors ascended/descended from 15-minute interval time-series arrays. Creates timezone-aware timestamp objects from `endTimeGMT` and adds `user_id` foreign key reference.
* **Data excluded**: Aggregate floor counts and non time-series fields ignored.

**Personal Records Processing** ([`_process_personal_records`](process.py#_process_personal_records))
* **JSON file structure**: Array of personal record objects containing `typeId`, `value`, activity information (`activityId`, `activityName`, `activityType`), and timestamps for achievement dates.
* **Target table**: `garmin.personal_record`.
* **Database method**: Manual `latest` flag management followed by [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=True` and `["user_id", "type_id", "timestamp"]` conflict columns. Sets existing `latest=True` records to `latest=False` for same `user_id` and `type_id`, then upserts new records with `latest=True`. When reprocessing, duplicate `user_id`, `type_id`, `timestamp` combinations are updated, ensuring `latest=True` flag is properly maintained.
* **Data processing**: Extracts personal achievement records using [`PR_TYPE_LABELS`](constants.py#PR_TYPE_LABELS) mapping for record validation. Creates timezone-aware timestamp objects from `prStartTimeGmt` milliseconds and adds `user_id` foreign key reference. Type IDs 12-16 (steps-based records) use `activity_id=NULL` as they represent daily/weekly/monthly aggregates not tied to specific activities. Activity-based records validate `activity_id` existence to prevent foreign key violations, skipping records for missing activities during backfilling.
* **Data excluded**: Records with `typeId` not in PR_TYPE_LABELS mapping, records referencing non-existent activities (with warning logged for backfilling scenarios).

**Race Predictions Processing** ([`_process_race_predictions`](process.py#_process_race_predictions))
* **JSON file structure**: Root object containing `userId`, `calendarDate`, and predicted race times in seconds (`time5K`, `time10K`, `timeHalfMarathon`, `timeMarathon`).
* **Target table**: `garmin.race_predictions`.
* **Database method**: [`upsert_model_instances`](../../lib/sql_utils.py#upsert_model_instances) with `on_conflict_update=False` (insert-only logic) and `["user_id", "date"]` conflict columns. When reprocessing, duplicates are ignored, existing predictions unchanged.
* **Data processing**: Extracts predicted race times (5K, 10K, half marathon, marathon) based on current fitness level. Parses calendar date and adds `user_id` foreign key reference.
* **Latest flag management**: Sets previous predictions for same user to `latest=False` before inserting new predictions.
* **Data excluded**: Fields outside race prediction data structure ignored.

#### 3. FIT Activity File Processing ([`_process_fit_file`](process.py#_process_fit_file))

FIT file processing occurs after JSON wellness data processing and handles detailed time-series activity data. Each activity present in the Activities List JSON file should have a corresponding FIT file containing granular sensor measurements, lap metrics, and split data. FIT files provide the detailed temporal data that complements the aggregate metrics already stored from the Activities List processing.

* **Target tables**: `garmin.activity_ts_metric` (hypertable), `activity_lap_metric`, `activity_split_metric`, `activity_hrv`, `swim_length`, `activity_event`.
* **Database method**: Delete+insert strategy for idempotent reprocessing. Deletes all existing rows for the activity across the FIT-derived child tables (`activity_ts_metric`, `activity_lap_metric`, `activity_split_metric`, `activity_path`, `activity_hrv`, `swim_length`, `activity_event`), then inserts fresh data via `session.add_all()`. This approach handles added/removed laps, splits, lengths, events, or records between reprocesses without UNIQUE constraint violations. Time-series rows that share `(timestamp, name)`, split rows that share `(split_idx, name)` and lap rows that share `(lap_idx, name)` (some devices list a field twice in one lap message) are coalesced before insert: the last value wins and a warning names the activity and file. FIT `session`-message metrics instead upsert into `supplemental_activity_metric` (keyed by `(activity_id, metric)`), since those metric names never collide with the API-sourced rows. After insertion, sets `activity.ts_data_available` to reflect whether time-series records were found in the FIT file.
* **Data processing**: Uses [`fitdecode`](https://pypi.org/project/fitdecode/) library for binary FIT file parsing with frame-based processing. Processes record, lap, split, and hrv frame types: Record frames (time-series sensor data with two-pass timestamp processing → `activity_ts_metric`), Lap frames (device-triggered segments with metric extraction → `activity_lap_metric`), Split frames (algorithmic intervals with type classification: rwd_run, rwd_walk, rwd_stand, interval_active → `activity_split_metric`), hrv frames (beat-to-beat R-R intervals in seconds, flattened across all hrv frames into a single ordered array → `activity_hrv`), length frames (per-length pool swim data, active and idle, extracted by name into typed rows → `swim_length`), event frames (every FIT event message: common event/event_type/timestamp fields as columns plus remaining fields as a JSON object → `activity_event`), and session frames (an allowlist of FIT-only fields the Connect API never exposes — advanced cycling pedal dynamics, seated/standing power and cadence, mechanical work, subjective effort — upserted into `supplemental_activity_metric`). Handles array fields using suffix indexing (`_1`, `_2`, etc.) for multiple values per timestamp with field name validation (`field.name is not None`), "unknown" field filtering, and null value checking. Includes binary format validation, type conversion error handling (ValueError, TypeError), and graceful degradation for corrupt data.
* **Data excluded**: "Unknown" field names, null values, fields with invalid field names (`field.name is None`), and corrupted binary data that fails parsing.

## Utility Scripts

### Schema Recreation Script ([`recreate_garmin_schema.sh`](utility_scripts/recreate_garmin_schema.sh))

The `recreate_garmin_schema.sh` utility script provides a convenient way to drop and recreate the entire `garmin` schema with all tables and permissions. This is useful during development, testing, or when schema modifications require a clean slate.

**Usage:**
```bash
./utility_scripts/recreate_garmin_schema.sh <airflow_garmin_password>
```

**What it does:**
1. Drops the existing `garmin` schema (if it exists) with CASCADE option
2. Creates a new empty `garmin` schema
3. Executes [`tables.ddl`](tables.ddl) to create all database tables
4. Applies [`iam.sql`](../../iam.sql) with the provided password to set up user permissions

**Prerequisites:**
- PostgreSQL connection to the `lens` database as `postgres` user
- Valid password for the `airflow_garmin` database user
- Accessible `tables.ddl` and `iam.sql` files in their expected locations

**Safety note:** This script performs a destructive operation by dropping the entire schema. All existing data will be permanently lost.

### Store task

The store task uses the standard `store()` function from the [Standard DAG](../../../README.md#standard-dag) pattern with default implementation.