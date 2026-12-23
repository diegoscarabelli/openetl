"""
Garmin Connect data processor for ETL pipeline.

This module implements the GarminProcessor class that inherits from the base Processor
class to handle processing of Garmin Connect data files. It provides specialized
processing logic for different Garmin data types including user profiles, activities,
and health metrics.
"""

import json
import re
from collections import OrderedDict
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Hashable, List, Optional, Tuple, TypeVar

import fitdecode
from sqlalchemy import and_, delete, select, text
from sqlalchemy.orm import Session

from dags.lib.dag_utils import Processor
from dags.lib.filesystem_utils import FileSet
from dags.lib.logging_utils import LOGGER
from dags.lib.sql_utils import upsert_model_instances
from dags.pipelines.garmin.constants import (
    GARMIN_DATA_REGISTRY,
    PR_TYPE_LABELS,
    SEMICIRCLES_TO_DEGREES,
    MenstrualCyclePhase,
    SleepStage,
)
from dags.pipelines.garmin.sqla_models import (
    Acclimation,
    Activity,
    ActivityEvent,
    ActivityHrv,
    ActivityLapMetric,
    ActivityPath,
    ActivitySplitMetric,
    ActivityTsMetric,
    BodyBattery,
    BodyComposition,
    BreathingDisruption,
    CyclingAggMetrics,
    Floors,
    HeartRate,
    HRV,
    IntensityMinutes,
    MenstrualCycleDay,
    MenstrualCycleSummary,
    MenstrualCycleTag,
    PersonalRecord,
    RacePredictions,
    Respiration,
    RunningAggMetrics,
    RunningTolerance,
    Sleep,
    SleepLevel,
    SleepMovement,
    SleepRestlessMoment,
    SpO2,
    Steps,
    StrengthExercise,
    StrengthSet,
    Stress,
    SupplementalActivityMetric,
    SwimLength,
    SwimmingAggMetrics,
    TrainingLoad,
    TrainingReadiness,
    User,
    UserProfile,
    VO2Max,
)

# Maps a per-sport aggregate column to the Garmin activity-detail ``summaryDTO`` field
# it is sourced from, for multi-sport legs. The detail ``summaryDTO`` uses different key
# names than the flat activities list (e.g. ``averageRunCadence`` vs the list's
# ``averageRunningCadenceInStepsPerMinute``), so legs cannot reuse the standalone
# sport-metric processors. Fields absent from the detail summaryDTO (power-curve
# buckets, per-zone times, VO2 max) are intentionally omitted. Sourced from the
# empirically-verified maps in garmin-health-data#72.
_MULTISPORT_RUNNING_AGG_MAP = {
    "avg_running_cadence": "averageRunCadence",
    "max_running_cadence": "maxRunCadence",
    "avg_vertical_oscillation": "verticalOscillation",
    "avg_ground_contact_time": "groundContactTime",
    "avg_stride_length": "strideLength",
    "avg_vertical_ratio": "verticalRatio",
    "avg_ground_contact_balance": "groundContactBalanceLeft",
    "avg_power": "averagePower",
    "max_power": "maxPower",
    "normalized_power": "normalizedPower",
    "steps": "steps",
    "min_respiration_rate": "minRespirationRate",
    "max_respiration_rate": "maxRespirationRate",
    "avg_respiration_rate": "avgRespirationRate",
    "elevation_gain": "elevationGain",
    "elevation_loss": "elevationLoss",
    "min_elevation": "minElevation",
    "max_elevation": "maxElevation",
    "min_temperature": "minTemperature",
    "max_temperature": "maxTemperature",
}
_MULTISPORT_CYCLING_AGG_MAP = {
    "avg_power": "averagePower",
    "max_power": "maxPower",
    "normalized_power": "normalizedPower",
    "max_20min_power": "maxPowerTwentyMinutes",
    "avg_left_balance": "leftBalance",
    "avg_biking_cadence": "averageBikeCadence",
    "max_biking_cadence": "maxBikeCadence",
    "training_stress_score": "trainingStressScore",
    "intensity_factor": "intensityFactor",
    "min_respiration_rate": "minRespirationRate",
    "max_respiration_rate": "maxRespirationRate",
    "avg_respiration_rate": "avgRespirationRate",
    "elevation_gain": "elevationGain",
    "elevation_loss": "elevationLoss",
    "min_elevation": "minElevation",
    "max_elevation": "maxElevation",
    "min_temperature": "minTemperature",
    "max_temperature": "maxTemperature",
}
_MULTISPORT_SWIMMING_AGG_MAP = {
    "avg_swim_cadence": "averageSwimCadence",
    "avg_swolf": "averageSWOLF",
    "avg_stroke_distance": "averageStrokeDistance",
    "strokes": "totalNumberOfStrokes",
}

# FIT `session`-message scalar fields that the Connect API never exposes (advanced
# cycling pedal dynamics, mechanical work, subjective effort). Written 1:1 into
# supplemental_activity_metric, reusing the field name as the metric name. Ported from
# garmin-health-data#95.
_FIT_SESSION_SCALAR_METRICS = [
    "avg_left_torque_effectiveness",
    "avg_right_torque_effectiveness",
    "avg_left_pedal_smoothness",
    "avg_right_pedal_smoothness",
    "avg_left_pco",
    "avg_right_pco",
    "time_standing",
    "stand_count",
    "threshold_power",
    "avg_vam",
    "total_work",
    "workout_feel",
    "workout_rpe",
]

# FIT `session`-message seated/standing pair fields. Each value is a 2-element
# ``(seated, standing)`` tuple, unpacked into two supplemental_activity_metric rows
# named ``<field>_seated`` / ``<field>_standing``, skipping either slot that is None.
_FIT_SESSION_POSITION_PAIR_METRICS = [
    "avg_power_position",
    "max_power_position",
    "avg_cadence_position",
    "max_cadence_position",
]

_RowT = TypeVar("_RowT")


def _coalesce_by_key(
    rows: List[_RowT],
    key: Callable[[_RowT], Hashable],
    label: str,
    key_desc: str,
    activity_id: int,
    file_path: Path,
) -> List[_RowT]:
    """
    Drop rows that share a primary key, keeping the last one seen.

    A flush of rows that share a primary key fails the whole batch. Some devices emit
    such duplicates (repeated record frames, or one lap message that lists the same
    field twice), so they are coalesced before insert. Each kept row stays at the
    position of the first row with its key. A warning names the activity and file when
    any row is dropped.

    :param rows: Rows to insert, in parse order.
    :param key: Function that returns a row's primary key within the activity.
    :param label: Row kind for the warning (e.g. ``"lap"``).
    :param key_desc: Plain description of the key for the warning.
    :param activity_id: Activity primary key, used in the warning only.
    :param file_path: Source file path, used in the warning only.
    :return: Rows with unique keys, last value wins.
    """
    rows_by_key: Dict[Hashable, _RowT] = {}
    for row in rows:
        rows_by_key[key(row)] = row
    deduped_count = len(rows) - len(rows_by_key)
    if deduped_count > 0:
        LOGGER.warning(
            f"⚠️ Coalesced {deduped_count} duplicate {label} row(s) for "
            f"activity_id={activity_id} from {file_path.name} ({key_desc})."
        )
    return list(rows_by_key.values())


class GarminProcessor(Processor):
    """
    Custom processor for Garmin Connect data files.

    Processes various types of Garmin data files including user profiles, activities,
    and health metrics. Handles data extraction, transformation, and loading into the
    appropriate database tables.
    """

    def __init__(self, *args, **kwargs):
        """
        Initialize GarminProcessor with additional instance attributes.
        """
        super().__init__(*args, **kwargs)
        self.user_id = None
        self.must_update_user = False
        # Activity IDs the per-activity processors should skip because the
        # ACTIVITIES_LIST processor already determined they're duplicates of
        # another activity sharing the same (user_id, start_ts). Their parent
        # row was never inserted, so trying to write child rows (FIT
        # time-series, splits, laps, GPS path, EXERCISE_SETS) would FK-fail
        # and quarantine the whole FileSet. See garmin-health-data#67.
        self._skipped_activity_ids: set = set()

    def process_file_set(self, file_set: FileSet, session: Session):
        """
        Process all files in the given file set.

        Assumes all files in the file set belong to the same `user_id` and ensures that
        a user record exists before processing any files.

        :param file_set: FileSet containing Garmin data files to process.
        :param session: SQLAlchemy Session object.
        """
        # Reset per-FileSet coordination state. _skipped_activity_ids is scoped
        # to a single FileSet (the ACTIVITIES_LIST processor populates it and
        # the per-activity child processors consume it within the same
        # process_file_set call). A GarminProcessor instance is reused across
        # FileSets in a single batch, so without this reset the set would leak
        # ids across unrelated days and grow unbounded over long runs.
        self._skipped_activity_ids = set()

        # Extract `user_id` from the first file and set instance attribute.
        # All files in a file set have same `user_id` and `timestamp`.
        first_file = file_set.file_paths[0]
        filename_parts = self._parse_filename(first_file.name)
        self.user_id = filename_parts["user_id"]
        timestamp = filename_parts["timestamp"]

        LOGGER.info(
            f"📁 Processing file set:\n"
            f"  • Number of files: {len(file_set.file_paths)}\n"
            f"  • Timestamp: {timestamp}\n"
            f"  • User ID: {self.user_id}"
        )

        # Ensure user exists in user table.
        self._ensure_user_exists(self.user_id, session)

        # Process JSON files using enum-based routing.
        # USER_PROFILE is processed first to update user demographics if needed.
        # ACTIVITIES_LIST is processed before PERSONAL_RECORDS and ACTIVITY FIT files
        #  to ensure the `activity.activity_id` is available for foreign key reference.
        file_processors = OrderedDict(
            [
                ("USER_PROFILE", self._process_user_profile),
                ("ACTIVITIES_LIST", self._process_activities),
                ("MULTISPORT_CHILDREN", self._process_multisport_children),
                ("EXERCISE_SETS", self._process_exercise_sets),
                ("BODY_COMPOSITION", self._process_body_composition),
                ("FLOORS", self._process_floors),
                ("HEART_RATE", self._process_heart_rate),
                ("INTENSITY_MINUTES", self._process_intensity_minutes),
                ("MENSTRUAL_CYCLE_DAY", self._process_menstrual_cycle_day),
                ("MENSTRUAL_CYCLE_SUMMARY", self._process_menstrual_cycle_summary),
                ("PERSONAL_RECORDS", self._process_personal_records),
                ("RACE_PREDICTIONS", self._process_race_predictions),
                ("RUNNING_TOLERANCE", self._process_running_tolerance),
                ("RESPIRATION", self._process_respiration),
                ("SLEEP", self._process_sleep),
                ("STEPS", self._process_steps),
                ("STRESS", self._process_stress_body_battery),
                ("TRAINING_STATUS", self._process_training_status),
                ("TRAINING_READINESS", self._process_training_readiness),
                ("ACTIVITY", self._process_fit_file),
            ]
        )

        # Process all files in the order defined by `file_processors`.
        processed_enum_keys = set()

        for data_type_name, processor_func in file_processors.items():
            # Find the corresponding enum key in file_set for this data type.
            enum_key = next(
                (key for key in file_set.files.keys() if key.name == data_type_name),
                None,
            )

            # Process files if they exist for this data type.
            if enum_key:
                processed_enum_keys.add(enum_key)
                file_paths = file_set.files[enum_key]
                # Get emoji for this data type from registry.
                data_type = GARMIN_DATA_REGISTRY.get_by_name(enum_key.name)
                emoji = data_type.emoji
                for file_path in file_paths:
                    LOGGER.info(
                        f"{emoji} Processing {enum_key.name} file: {file_path.name}."
                    )
                    # Call processor function.
                    processor_func(file_path, session)
                    LOGGER.info(
                        f"✅ Successfully processed {enum_key.name} "
                        f"file {file_path.name}."
                    )

        # Check for any unprocessed files in the file set.
        unprocessed_keys = set(file_set.files.keys()) - processed_enum_keys
        for enum_key in unprocessed_keys:
            LOGGER.warning(
                f"⚠️ Processing Garmin data type {enum_key.name} not supported."
            )

        LOGGER.info("✅ Completed processing Garmin file set.")

    def _load_json_file(self, file_path: Path) -> dict:
        """
        Safely load and parse a JSON file.

        :param file_path: Path to the JSON file to load.
        :return: Parsed JSON data as a dictionary.
        """
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _parse_filename(self, filename: str) -> Dict[str, str]:
        """
        Parse a Garmin filename to extract `user_id`, `data_type`, and `timestamp`.

        Expected formats:
        - JSON files (based on extract._save_garmin_data()):
            {user_id}_{DATA_TYPE}_{timestamp}.json
        - FIT files (based on extract.extract_fit_activity()):
            {user_id}_ACTIVITY_{activity_id}_{timestamp}.fit

        :param filename: Name of the file to parse.
        :return: Dictionary with `user_id`, `data_type`, and `timestamp`.
        :raises ValueError: If filename doesn't match expected pattern.
        """
        # `+` in the timestamp class lets legacy filenames written by a pre-fix
        # extractor on pendulum 2.x (which stamped a `+00:00` UTC offset) still parse,
        # so files quarantined by an affected install can be recovered.
        pattern = r"^(\d+)_([A-Z_]+)(?:_\d+)?_([0-9T:+\-Z\.]+)\.(json|fit)$"
        match = re.match(pattern, filename)

        if not match:
            raise ValueError(f"Filename does not match expected pattern: {filename}.")

        user_id, data_type, timestamp, file_extension = match.groups()

        return {
            "user_id": user_id,
            "data_type": data_type,
            "timestamp": timestamp,
            "file_extension": file_extension,
        }

    @staticmethod
    def _convert_field_name(field_name: str) -> str:
        """
        Convert camelCase field name to snake_case for database storage.

        :param field_name: Field name in camelCase.
        :return: Field name in snake_case.
        """
        # Insert underscore before capital letters and convert to lowercase.
        snake_case = re.sub(r"(?<!^)(?=[A-Z])", "_", field_name).lower()
        return snake_case

    def _ensure_user_exists(self, user_id: str, session: Session) -> None:
        """
        Ensure that a user record exists in the `user` table for the given `user_id`.

        If no user record exists, creates a minimal user record with only `user_id`.
        Sets `self.must_update_user` to True if the user record has null `full_name`.

        :param user_id: User ID to check and create if necessary.
        :param session: SQLAlchemy Session object.
        """
        # Check if user exists in user table.
        existing_user = (
            session.execute(select(User).where(User.user_id == int(user_id)))
            .scalars()
            .first()
        )

        if not existing_user:
            # Create minimal user record with conflict handling.
            session.execute(
                text(
                    "INSERT INTO garmin.user (user_id, full_name, birth_date) "
                    "VALUES (:user_id, NULL, NULL) "
                    "ON CONFLICT (user_id) DO NOTHING"
                ),
                {"user_id": int(user_id)},
            )
            session.flush()
            self.must_update_user = True
            LOGGER.info(
                f"No existing user record found. "
                f"Created minimal user record for user {user_id}."
            )
        elif existing_user.full_name is None:
            # User exists but needs profile data update.
            self.must_update_user = True
            LOGGER.info(f"User {user_id} exists but needs profile data update.")

    def _process_user_profile(self, file_path: Path, session: Session) -> None:
        """
        Process a user profile file and update `user` and `user_profile` tables.

        If `self.must_update_user` is True, updates the `user` table with `full_name`
        and `birth_date`. Creates/updates `user_profile` record with fitness metrics.

        :param file_path: Path to the user profile JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        data = self._load_json_file(file_path)
        profile_data = data["userData"]

        # Extract user demographics.
        full_name = data.get("full_name")
        birth_date = (
            datetime.strptime(profile_data["birthDate"], "%Y-%m-%d").date()
            if profile_data.get("birthDate")
            else None
        )

        # Update user table with demographics if needed.
        if self.must_update_user:
            user_record = (
                session.execute(select(User).where(User.user_id == int(self.user_id)))
                .scalars()
                .first()
            )
            if user_record:
                user_record.full_name = full_name
                user_record.birth_date = birth_date
                LOGGER.info(f"Updated user demographics for user {self.user_id}.")

        # Get latest user profile.
        latest_profile = (
            session.execute(
                select(UserProfile).where(
                    and_(
                        UserProfile.user_id == int(self.user_id),
                        UserProfile.latest,
                    )
                )
            )
            .scalars()
            .first()
        )

        # Prepare user profile data (fitness metrics only).
        profile_data_dict = {
            "user_id": int(self.user_id),
            "gender": (
                profile_data.get("gender").lower()
                if profile_data.get("gender")
                else None
            ),
            "weight": profile_data.get("weight"),
            "height": profile_data.get("height"),
            "vo2_max_running": profile_data.get("vo2MaxRunning"),
            "vo2_max_cycling": profile_data.get("vo2MaxCycling"),
            "lactate_threshold_speed": profile_data.get("lactateThresholdSpeed"),
            "lactate_threshold_heart_rate": profile_data.get(
                "lactateThresholdHeartRate"
            ),
            "moderate_intensity_minutes_hr_zone": profile_data.get(
                "moderateIntensityMinutesHrZone"
            ),
            "vigorous_intensity_minutes_hr_zone": profile_data.get(
                "vigorousIntensityMinutesHrZone"
            ),
            "latest": True,
        }

        # Set `latest`=False for the existing latest profile.
        if latest_profile:
            latest_profile.latest = False
            LOGGER.info(
                f"Setting latest=False for previous latest user profile for user ID "
                f"{self.user_id}."
            )
            # Flush session to ensure the latest=False update is committed
            # before inserting the new record with latest=True.
            session.flush()

        # Create and insert the new user profile record.
        new_profile = UserProfile(**profile_data_dict)
        session.add(new_profile)
        session.flush()

    def _process_activities(self, file_path: Path, session: Session):
        """
        Process an activities list file and insert activity data into database tables.

        Processes each activity in the list, extracting data for the main activity
        table, sport-specific tables (running/cycling/swimming), and supplemental
        metrics table.

        :param file_path: Path to the activities list JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        activities_list = self._load_json_file(file_path)

        if not isinstance(activities_list, list):
            raise ValueError(f"Expected activities list to be an array: {file_path}.")

        if not activities_list:
            LOGGER.warning(f"⚠️ No activities found in {file_path}.")
            return
        for activity in activities_list:
            self._process_single_activity(activity, session)

    def _process_multisport_children(self, file_path: Path, session: Session) -> None:
        """
        Process a MULTISPORT_CHILDREN file into per-leg activity rows.

        The file wraps a multi_sport parent's legs (``{"parentActivityId",
        "children"}``). The parent activity row must already exist (created from
        ACTIVITIES_LIST, which the dispatch runs first); if it was skipped, its legs are
        skipped too so no leg FK-references a missing parent. Each leg is written by
        :meth:`_process_multisport_child`.

        :param file_path: Path to the MULTISPORT_CHILDREN JSON file.
        :param session: Active SQLAlchemy session.
        """
        payload = self._load_json_file(file_path)
        if not isinstance(payload, dict):
            LOGGER.warning(
                f"⚠️ MULTISPORT_CHILDREN file {file_path.name} is not a JSON object; "
                f"skipping."
            )
            return
        parent_id = payload.get("parentActivityId")
        children = payload.get("children") or []
        if parent_id is None or not children:
            LOGGER.warning(
                f"⚠️ MULTISPORT_CHILDREN file {file_path.name} has no parent or "
                f"children; skipping."
            )
            return

        parent_id = int(parent_id)
        parent_exists = session.execute(
            select(Activity.activity_id).where(Activity.activity_id == parent_id)
        ).scalar_one_or_none()
        if parent_exists is None:
            LOGGER.warning(
                f"⚠️ Parent activity {parent_id} not found; skipping its multi-sport "
                f"legs."
            )
            return

        written = 0
        for child in children:
            if not isinstance(child, dict):
                continue
            if self._process_multisport_child(child, parent_id, session):
                written += 1
        LOGGER.info(
            f"🔀 Processed {written} multi-sport leg(s) for parent {parent_id}."
        )

    def _process_multisport_child(
        self, child: Dict[str, Any], parent_id: int, session: Session
    ) -> bool:
        """
        Persist one multi-sport leg as its own activity row plus its sport aggregates.

        All fields come from the leg's own ``summaryDTO`` / ``activityTypeDTO`` /
        ``eventTypeDTO``. NOT-NULL flags the detail payload does not carry (media/PR
        flags, ``parent``, etc.) default conservatively: a leg is not itself a parent,
        carries no media of its own, and its combined FIT lives on the parent. Those
        defaulted flags are excluded from the on-conflict update so a re-run never
        overwrites them.

        :param child: One entry from the MULTISPORT_CHILDREN ``children`` list.
        :param parent_id: activity_id of the multi_sport parent.
        :param session: Active SQLAlchemy session.
        :return: True if a leg row was written, False if the leg was skipped as
            incomplete.
        """
        summary = child.get("summaryDTO") or {}
        type_dto = child.get("activityTypeDTO") or {}
        event_dto = child.get("eventTypeDTO") or {}
        activity_id = child.get("activityId")

        type_key = type_dto.get("typeKey")
        type_id = type_dto.get("typeId")
        event_id = event_dto.get("typeId")
        event_key = event_dto.get("typeKey")
        start_gmt = summary.get("startTimeGMT")
        start_local = summary.get("startTimeLocal")
        if not all(
            (
                activity_id is not None,
                type_key,
                type_id is not None,
                event_id is not None,
                event_key,
                start_gmt,
                start_local,
            )
        ):
            LOGGER.warning(
                f"⚠️ Skipping multi-sport leg with incomplete detail "
                f"(activity_id={activity_id})."
            )
            return False

        activity_id = int(activity_id)
        duration = summary.get("duration")
        end_gmt = summary.get("endTimeGMT")
        # Guard timestamp parsing: a malformed leg is skipped rather than aborting the
        # whole MULTISPORT_CHILDREN file (one bad leg never loses its siblings).
        try:
            start_ts = datetime.fromisoformat(start_gmt).replace(tzinfo=timezone.utc)
            utc_naive = datetime.fromisoformat(start_gmt)
            local_naive = datetime.fromisoformat(start_local)
            if end_gmt:
                end_ts = datetime.fromisoformat(end_gmt).replace(tzinfo=timezone.utc)
            elif duration is not None:
                end_ts = start_ts + timedelta(seconds=duration)
            else:
                end_ts = start_ts
        except ValueError:
            LOGGER.warning(
                f"⚠️ Skipping multi-sport leg {activity_id} with unparseable "
                f"timestamps."
            )
            return False
        timezone_offset_hours = (local_naive - utc_naive).total_seconds() / 3600

        leg = Activity(
            activity_id=activity_id,
            user_id=int(self.user_id),
            parent_activity_id=parent_id,
            activity_type_id=type_id,
            activity_type_key=type_key,
            event_type_id=event_id,
            event_type_key=event_key,
            start_ts=start_ts,
            end_ts=end_ts,
            timezone_offset_hours=timezone_offset_hours,
            activity_name=child.get("activityName"),
            duration=duration,
            elapsed_duration=summary.get("elapsedDuration"),
            moving_duration=summary.get("movingDuration"),
            distance=summary.get("distance"),
            average_speed=summary.get("averageSpeed"),
            max_speed=summary.get("maxSpeed"),
            calories=summary.get("calories"),
            average_hr=summary.get("averageHR"),
            max_hr=summary.get("maxHR"),
            # NOT-NULL flags the leg detail payload lacks, defaulted conservatively.
            parent=False,
            purposeful=False,
            favorite=False,
            pr=False,
            has_polyline=False,
            has_images=False,
            has_video=False,
            has_heat_map=False,
            manual_activity=False,
            auto_calc_calories=False,
            ts_data_available=False,
        )
        # Exclude the defaulted NOT-NULL flags and create_ts from the on-conflict update
        # so re-processing a leg refreshes its metrics without clobbering those defaults.
        update_columns = [
            "parent_activity_id",
            "user_id",
            "activity_type_id",
            "activity_type_key",
            "event_type_id",
            "event_type_key",
            "start_ts",
            "end_ts",
            "timezone_offset_hours",
            "activity_name",
            "duration",
            "elapsed_duration",
            "moving_duration",
            "distance",
            "average_speed",
            "max_speed",
            "calories",
            "average_hr",
            "max_hr",
        ]
        upsert_model_instances(
            session=session,
            model_instances=[leg],
            conflict_columns=["activity_id"],
            on_conflict_update=True,
            update_columns=update_columns,
        )
        self._write_multisport_leg_agg(activity_id, type_key, summary, session)
        return True

    def _write_multisport_leg_agg(
        self,
        activity_id: int,
        type_key: str,
        summary: Dict[str, Any],
        session: Session,
    ) -> None:
        """
        Write a multi-sport leg's sport-specific aggregate row from its ``summaryDTO``.

        Dispatches on the leg's sport to the matching aggregate table and summaryDTO
        field map. Only fields present in the summary are set, and the on-conflict
        update is scoped to those same columns so a later run with a sparser payload
        never clears a stored value. Transition legs (and any non-
        running/cycling/swimming type) have no sport-specific table and are a no-op.

        :param activity_id: activity_id of the leg.
        :param type_key: The leg's ``activityTypeDTO.typeKey``.
        :param summary: The leg's ``summaryDTO``.
        :param session: Active SQLAlchemy session.
        """
        tk = (type_key or "").lower()
        if tk == "running":
            model, mapping = RunningAggMetrics, _MULTISPORT_RUNNING_AGG_MAP
        elif "cycling" in tk or "biking" in tk:
            model, mapping = CyclingAggMetrics, _MULTISPORT_CYCLING_AGG_MAP
        elif "swimming" in tk:
            model, mapping = SwimmingAggMetrics, _MULTISPORT_SWIMMING_AGG_MAP
        else:
            # Transitions and any other leg type have no sport-specific table.
            return

        values = {
            col: summary.get(field)
            for col, field in mapping.items()
            if summary.get(field) is not None
        }
        if not values:
            return
        record = model(activity_id=activity_id, **values)
        upsert_model_instances(
            session=session,
            model_instances=[record],
            conflict_columns=["activity_id"],
            on_conflict_update=True,
            update_columns=list(values.keys()),
        )

    def _process_single_activity(self, activity_data: Dict[str, Any], session: Session):
        """
        Process a single activity and upsert into appropriate database tables.

        :param activity_data: Activity data from JSON.
        :param session: SQLAlchemy Session object.
        """
        # Determine activity type for sport-specific processing.
        activity_type_key = (
            activity_data.get("activityType", {}).get("typeKey", "").lower()
        )
        LOGGER.info(f"Processing {activity_type_key} activity data.")

        # Process main activity fields to database.
        activity_id = self._process_activity_base(activity_data, session)

        # Skip processing additional metrics if `activity_id` is None
        # (no valid activity data).
        if activity_id is None:
            return

        # Process sport-specific metrics.
        if activity_type_key == "running":
            self._process_running_metrics(activity_data, activity_id, session)
        elif "cycling" in activity_type_key or "biking" in activity_type_key:
            self._process_cycling_metrics(activity_data, activity_id, session)
        elif "swimming" in activity_type_key:
            self._process_swimming_metrics(activity_data, activity_id, session)
        elif activity_type_key in ("strength_training", "fitness_equipment"):
            self._process_strength_metrics(activity_data, activity_id, session)

        # Process supplemental metrics from remaining fields.
        self._process_supplemental_metrics(activity_data, activity_id, session)

        LOGGER.info(f"Processed {activity_type_key} activity with ID {activity_id}.")

    def _process_activity_base(
        self, activity_data: Dict[str, Any], session: Session
    ) -> Optional[int]:
        """
        Extract activity fields and upsert the parent row in ``garmin.activity``.

        The table is keyed by the single-column PK ``activity_id`` with a secondary
        ``UNIQUE(user_id, start_ts)`` constraint. Upserts conflict on the PK; the UNIQUE
        constraint is enforced separately, and this function detects a same-``(user_id,
        start_ts)`` collision with a different ``activity_id`` before the upsert to
        avoid an IntegrityError that would quarantine the whole FileSet (see garmin-
        health-data#67).

        Uses pop() to remove processed fields from activity_data, enabling automatic
        supplemental metrics extraction without hardcoded exclusion lists.

        Returns ``None`` when the activity is skipped (empty record, no derivable
        ``end_ts``, or a duplicate-start_ts collision). The caller treats ``None`` as
        "skip the rest of the per-activity pipeline" so sport-specific aggregates and
        supplemental metrics are not attached to a non-existent parent row.

        :param activity_data: Activity data from JSON (will be modified by pop()).
        :param session: SQLAlchemy Session object.
        :return: Activity ID from the processed record, or ``None`` if skipped.
        """
        # Extract activity ID.
        # Cast to int immediately: Garmin's JSON can return activityId as a
        # string. Downstream code expects int (the BIGINT column, the
        # _skipped_activity_ids set populated/queried by per-activity child
        # processors that parse activity_id from filenames as int). Casting
        # once here keeps types consistent throughout.
        activity_id = int(activity_data.pop("activityId"))

        # Extract nested structures, all non-nullable, must be present.
        activity_type = activity_data.pop("activityType")
        event_type = activity_data.pop("eventType")

        # Extract timezone-naive timestamp strings.
        start_time_gmt_str = activity_data.pop("startTimeGMT")
        start_time_local_str = activity_data.pop("startTimeLocal")
        end_time_gmt_str = activity_data.pop("endTimeGMT", None)

        # Handle missing endTimeGMT in historical data by calculating from duration.
        if end_time_gmt_str is None:
            duration_seconds = activity_data.get("duration")
            if duration_seconds is not None:
                start_dt = datetime.fromisoformat(start_time_gmt_str)
                end_dt = start_dt + timedelta(seconds=duration_seconds)
                end_time_gmt_str = end_dt.isoformat()

        # If both endTimeGMT and duration are absent we have no way to derive
        # end_ts (the column is NOT NULL). Skip with a warning rather than
        # raising on the fromisoformat(None) below. Register the activity_id
        # in _skipped_activity_ids so the FIT downloader's per-activity file
        # processor short-circuits cleanly instead of FK-failing on the
        # missing parent row and quarantining the FileSet.
        if end_time_gmt_str is None:
            LOGGER.warning(
                f"⚠️ Skipping activity {activity_id}: no endTimeGMT and no "
                f"duration to compute it from. Activity row cannot be created."
            )
            self._skipped_activity_ids.add(activity_id)
            return None

        # Create timezone-aware datetimes and calculate offset.
        start_ts = datetime.fromisoformat(start_time_gmt_str).replace(
            tzinfo=timezone.utc
        )
        end_ts = datetime.fromisoformat(end_time_gmt_str).replace(tzinfo=timezone.utc)

        # Activity-level deduplication. The `activity` table has a
        # UNIQUE (user_id, start_ts) constraint expressing the real-world
        # invariant "one user, one activity at any given instant" (a sensible
        # guard against accidental upserts). Garmin Connect, however, does not
        # itself enforce this: users can create multiple activities with the
        # same start_ts (e.g. manually entering the same workout twice, or
        # uploading from two devices that recorded the same session). When
        # that happens the API returns both as distinct activity_ids and a
        # naive upsert keyed on the PK would raise IntegrityError on the
        # secondary UNIQUE constraint, quarantining the entire (user, day)
        # FileSet - losing sleep, HR, stress, and everything else for that
        # day. Detect the conflict and skip the duplicate with a warning so
        # the rest of the day's data still loads. The first-seen activity for
        # that start_ts wins; subsequent duplicates are dropped. The user can
        # resolve the underlying duplication by deleting one entry in Garmin
        # Connect.
        existing_dup = session.execute(
            select(Activity.activity_id).where(
                Activity.user_id == int(self.user_id),
                Activity.start_ts == start_ts,
                Activity.activity_id != activity_id,
                # Exclude multi-sport legs: a leg may legitimately share a start
                # instant with an independently-recorded standalone activity of the
                # same event, so it must not count as a duplicate of standalones or
                # parents. Only non-leg rows participate in the #66/#67 guard.
                Activity.parent_activity_id.is_(None),
            )
        ).scalar_one_or_none()
        if existing_dup is not None:
            LOGGER.warning(
                f"⚠️ Skipping duplicate activity {activity_id} for user "
                f"{self.user_id}: another activity (activity_id={existing_dup}) "
                f"already exists with start_ts={start_ts}. This usually means "
                f"the same workout was entered twice (e.g. a manual entry "
                f"created twice by accident). Delete one in Garmin Connect to "
                f"clean it up."
            )
            # Remember this id so the per-activity-file processors (FIT,
            # EXERCISE_SETS) downstream in the same FileSet also skip cleanly
            # rather than FK-failing on the missing parent row.
            self._skipped_activity_ids.add(activity_id)
            return None

        # Calculate timezone offset in hours (decimal precision for half-hour zones).
        utc_naive = datetime.fromisoformat(start_time_gmt_str)
        local_naive = datetime.fromisoformat(start_time_local_str)
        offset_seconds = (local_naive - utc_naive).total_seconds()
        timezone_offset_hours = offset_seconds / 3600

        # Create activity record - main fields.
        activity_record = {
            "activity_id": activity_id,
            "user_id": int(self.user_id),
            # Computed timestamp fields.
            "start_ts": start_ts,
            "end_ts": end_ts,
            "timezone_offset_hours": timezone_offset_hours,
        }

        # Non-nullable fields requiring custom mapping.
        activity_record.update(
            {
                "activity_type_id": activity_type.pop("typeId"),
                "activity_type_key": activity_type.pop("typeKey"),
                "event_type_id": event_type.pop("typeId"),
                "event_type_key": event_type.pop("typeKey"),
            }
        )

        # Auto-convert other non-nullable activity fields to snake_case.
        activity_fields_non_nullable = [
            "parent",
            "purposeful",
            "favorite",
            "pr",
            # Boolean flags (always present in historical data).
            "hasPolyline",
            "hasImages",
            "hasVideo",
            "hasHeatMap",
            "manualActivity",
            "autoCalcCalories",
        ]
        for field_name in activity_fields_non_nullable:
            snake_case_name = self._convert_field_name(field_name)
            activity_record[snake_case_name] = activity_data.pop(field_name)

        # Nullable fields requiring custom mapping.
        activity_record.update(
            {
                "average_hr": activity_data.pop("averageHR", None),
                "max_hr": activity_data.pop("maxHR", None),
            }
        )

        # Auto-convert other nullable activity fields to snake_case.
        activity_fields_nullable = [
            "duration",
            "distance",
            "calories",
            # Device and technical info (nullable for historical data).
            "activityName",
            "deviceId",
            "timeZoneId",
            "manufacturer",
            # Boolean flags (missing in historical data).
            "hasSplits",
            "elevationCorrected",
            "atpActivity",
            # Duration and timing.
            "elapsedDuration",
            "movingDuration",
            # Distance and speed.
            "lapCount",
            "averageSpeed",
            "maxSpeed",
            # Location.
            "startLatitude",
            "startLongitude",
            "endLatitude",
            "endLongitude",
            "locationName",
            # Training effects.
            "aerobicTrainingEffect",
            "aerobicTrainingEffectMessage",
            "anaerobicTrainingEffect",
            "anaerobicTrainingEffectMessage",
            "trainingEffectLabel",
            "activityTrainingLoad",
            # Body metrics.
            "differenceBodyBattery",
            "moderateIntensityMinutes",
            "vigorousIntensityMinutes",
            # Calories and hydration.
            "bmrCalories",
            "waterEstimated",
            # HR zones.
            "hrTimeInZone_1",
            "hrTimeInZone_2",
            "hrTimeInZone_3",
            "hrTimeInZone_4",
            "hrTimeInZone_5",
        ]
        for field_name in activity_fields_nullable:
            snake_case_name = self._convert_field_name(field_name)
            activity_record[snake_case_name] = activity_data.pop(field_name, None)

        # Process to database.
        if activity_record:
            activity = Activity(**activity_record)

            # Exclude columns that should not be overwritten on re-runs:
            # - ts_data_available: set by FIT file processing, not activity list upserts
            # - create_ts: audit column, should only reflect initial insert time
            update_columns = [
                col.name
                for col in Activity.__table__.columns
                if col.name not in ["activity_id", "ts_data_available", "create_ts"]
            ]

            persisted_activity = upsert_model_instances(
                session=session,
                model_instances=[activity],
                update_columns=update_columns,
                conflict_columns=["activity_id"],
                on_conflict_update=True,
                returning_columns=["activity_id"],
            )
            LOGGER.info("Processed main activity metrics.")
            return persisted_activity[0].activity_id
        else:
            LOGGER.warning("⚠️ No main activity metrics found.")
            return None

    def _process_swimming_metrics(
        self, activity_data: Dict[str, Any], activity_id: int, session: Session
    ):
        """
        Process swimming-specific metrics from activity data and insert into database.

        Uses pop() to remove processed fields from activity_data.

        :param activity_data: Activity data from JSON (will be modified by pop()).
        :param activity_id: Activity ID for foreign key reference.
        :param session: SQLAlchemy Session object.
        """
        # Extract fields requiring custom mapping first (all nullable).
        swimming_metrics = {
            "avg_swim_cadence": activity_data.pop(
                "averageSwimCadenceInStrokesPerMinute", None
            ),
            "avg_swolf": activity_data.pop("averageSwolf", None),
        }

        # Auto-convert other swimming-specific fields to snake_case.
        swimming_fields = [
            "poolLength",
            "activeLengths",
            "strokes",
            "avgStrokeDistance",
            "avgStrokes",
        ]
        for field_name in swimming_fields:
            snake_case_name = self._convert_field_name(field_name)
            swimming_metrics[snake_case_name] = activity_data.pop(field_name, None)

        # Insert swimming metrics into database if any metrics were found.
        if swimming_metrics:
            swimming_record = SwimmingAggMetrics(
                activity_id=activity_id, **swimming_metrics
            )
            # Adds the record to the session using .merge() semantics: SELECT to check
            # existence, then INSERT if new or UPDATE if existing (based on primary key
            # or unique constraints). If autoflush is True (default), the session
            # changes are persisted automatically to the database, unlike .add(). This
            # is because the merge() operation performs a query to the primary key and
            # determines its existence before deciding to insert or update.
            # https://docs.sqlalchemy.org/en/20/orm/session_basics.html#flushing
            session.merge(swimming_record)
            LOGGER.info("Processed swimming metrics.")
        else:
            LOGGER.warning("⚠️ No swimming metrics found.")

    def _process_cycling_metrics(
        self, activity_data: Dict[str, Any], activity_id: int, session: Session
    ):
        """
        Process cycling-specific metrics from activity data and insert into database.

        Uses pop() to remove processed fields from activity_data.

        :param activity_data: Activity data from JSON (will be modified by pop()).
        :param activity_id: Activity ID for foreign key reference.
        :param session: SQLAlchemy Session object.
        """
        # Extract fields requiring custom mapping first (all nullable).
        cycling_metrics = {
            "vo2_max_value": activity_data.pop("vO2MaxValue", None),
            "normalized_power": activity_data.pop("normPower", None),
            "avg_biking_cadence": activity_data.pop(
                "averageBikingCadenceInRevPerMinute", None
            ),
            "max_biking_cadence": activity_data.pop(
                "maxBikingCadenceInRevPerMinute", None
            ),
            "max_20min_power": activity_data.pop("max20MinPower", None),
        }

        # Auto-convert other cycling-specific fields to snake_case.
        cycling_fields = [
            "trainingStressScore",
            "intensityFactor",
            "avgPower",
            "maxPower",
            "avgLeftBalance",
            # Power curve fields.
            "maxAvgPower_1",
            "maxAvgPower_2",
            "maxAvgPower_5",
            "maxAvgPower_10",
            "maxAvgPower_20",
            "maxAvgPower_30",
            "maxAvgPower_60",
            "maxAvgPower_120",
            "maxAvgPower_300",
            "maxAvgPower_600",
            "maxAvgPower_1200",
            "maxAvgPower_1800",
            "maxAvgPower_3600",
            "maxAvgPower_7200",
            "maxAvgPower_18000",
            # Power zones.
            "powerTimeInZone_1",
            "powerTimeInZone_2",
            "powerTimeInZone_3",
            "powerTimeInZone_4",
            "powerTimeInZone_5",
            "powerTimeInZone_6",
            "powerTimeInZone_7",
            # Environmental conditions.
            "minTemperature",
            "maxTemperature",
            # Elevation metrics.
            "elevationGain",
            "elevationLoss",
            "minElevation",
            "maxElevation",
            # Respiration metrics.
            "minRespirationRate",
            "maxRespirationRate",
            "avgRespirationRate",
        ]
        for field_name in cycling_fields:
            snake_case_name = self._convert_field_name(field_name)
            cycling_metrics[snake_case_name] = activity_data.pop(field_name, None)

        # Insert cycling metrics into database if any metrics were found.
        if cycling_metrics:
            cycling_record = CyclingAggMetrics(
                activity_id=activity_id, **cycling_metrics
            )
            session.merge(cycling_record)
            LOGGER.info("Processed cycling metrics.")
        else:
            LOGGER.warning("⚠️ No cycling metrics found.")

    def _process_running_metrics(
        self, activity_data: Dict[str, Any], activity_id: int, session: Session
    ):
        """
        Process running-specific metrics from activity data and insert into database.

        Uses pop() to remove processed fields from activity_data.

        :param activity_data: Activity data from JSON (will be modified by pop()).
        :param activity_id: Activity ID for foreign key reference.
        :param session: SQLAlchemy Session object.
        """
        # Extract fields requiring custom mapping first (all nullable).
        running_metrics = {
            "vo2_max_value": activity_data.pop("vO2MaxValue", None),
            "normalized_power": activity_data.pop("normPower", None),
            "avg_running_cadence": activity_data.pop(
                "averageRunningCadenceInStepsPerMinute", None
            ),
            "max_running_cadence": activity_data.pop(
                "maxRunningCadenceInStepsPerMinute", None
            ),
        }

        # Auto-convert other running-specific fields to snake_case.
        running_fields = [
            "steps",
            "maxDoubleCadence",
            # Running dynamics.
            "avgVerticalOscillation",
            "avgGroundContactTime",
            "avgStrideLength",
            "avgVerticalRatio",
            "avgGroundContactBalance",
            # Power metrics.
            "avgPower",
            "maxPower",
            # Power zones.
            "powerTimeInZone_1",
            "powerTimeInZone_2",
            "powerTimeInZone_3",
            "powerTimeInZone_4",
            "powerTimeInZone_5",
            # Environmental conditions.
            "minTemperature",
            "maxTemperature",
            # Elevation metrics.
            "elevationGain",
            "elevationLoss",
            "minElevation",
            "maxElevation",
            # Physiological metrics.
            "minRespirationRate",
            "maxRespirationRate",
            "avgRespirationRate",
        ]
        for field_name in running_fields:
            snake_case_name = self._convert_field_name(field_name)
            running_metrics[snake_case_name] = activity_data.pop(field_name, None)

        # Insert running metrics into database if any metrics were found.
        if running_metrics:
            running_record = RunningAggMetrics(
                activity_id=activity_id, **running_metrics
            )
            session.merge(running_record)
            LOGGER.info("Processed running metrics.")
        else:
            LOGGER.warning("⚠️ No running metrics found.")

    def _process_strength_metrics(
        self, activity_data: Dict[str, Any], activity_id: int, session: Session
    ):
        """
        Process strength training per-exercise aggregates from summarizedExerciseSets.

        Pops summarizedExerciseSets and related scalars from activity_data to prevent
        supplemental leakage. Uses delete+insert for reprocessing since exercise names
        can change.

        :param activity_data: Activity data from JSON (will be modified by pop()).
        :param activity_id: Activity ID for foreign key reference.
        :param session: SQLAlchemy Session object.
        """
        # Pop strength-specific fields to prevent supplemental leakage.
        summarized_sets = activity_data.pop("summarizedExerciseSets", None)
        activity_data.pop("totalSets", None)
        activity_data.pop("activeSets", None)
        activity_data.pop("totalReps", None)

        # Always delete existing rows for reprocessing (cleans stale data even
        # when the activity no longer has exercise sets).
        session.execute(
            delete(StrengthExercise)
            .where(StrengthExercise.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )

        if not summarized_sets:
            LOGGER.info("No summarized exercise sets found for strength activity.")
            return

        # Map each exercise entry to a StrengthExercise record.
        exercise_records = []
        for exercise in summarized_sets:
            category = exercise.get("category")
            name = exercise.get("subCategory")

            # Skip entries missing PK fields (avoids NOT NULL violation
            # and PK collision from multiple unknowns).
            if not category or not name:
                LOGGER.warning(
                    f"⚠️ Skipping exercise with missing category/name "
                    f"for activity {activity_id}."
                )
                continue

            record = StrengthExercise(
                activity_id=activity_id,
                exercise_category=category,
                exercise_name=name,
                sets=exercise.get("sets"),
                reps=exercise.get("reps"),
                volume=exercise.get("volume"),
                duration_ms=exercise.get("duration"),
                max_weight=exercise.get("maxWeight"),
            )
            exercise_records.append(record)

        if exercise_records:
            session.add_all(exercise_records)
            LOGGER.info(
                f"Processed {len(exercise_records)} strength exercise aggregates."
            )

    def _process_exercise_sets(self, file_path: Path, session: Session):
        """
        Process per-set granular exercise data from exercise sets API JSON files.

        Uses delete+insert for reprocessing since sets can be added or removed.

        :param file_path: Path to the EXERCISE_SETS JSON file.
        :param session: SQLAlchemy Session object.
        """
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        activity_id = data.get("activityId")
        exercise_sets = data.get("exerciseSets")

        if not activity_id:
            LOGGER.warning(f"⚠️ No activityId in {file_path.name}.")
            return

        # Skip if the parent activity was deduped (garmin-health-data#67):
        # the activity row was never inserted, so writing child rows
        # referencing it would FK-fail and quarantine the FileSet.
        if int(activity_id) in self._skipped_activity_ids:
            LOGGER.warning(
                f"⚠️ Skipping EXERCISE_SETS for activity {activity_id} in "
                f"{file_path.name}: parent activity was deduped (duplicate "
                f"(user_id, start_ts))."
            )
            return

        # Always delete existing rows for reprocessing (cleans stale data even
        # when the activity no longer has exercise sets).
        session.execute(
            delete(StrengthSet)
            .where(StrengthSet.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )

        if not exercise_sets:
            LOGGER.info(
                f"No exercise sets for activity {activity_id} in {file_path.name}."
            )
            return

        # Map each set to a StrengthSet record.
        set_records = []
        for exercise_set in exercise_sets:
            # Skip sets with no messageIndex (required for PK).
            if exercise_set.get("messageIndex") is None:
                LOGGER.warning(
                    f"⚠️ Skipping exercise set with no messageIndex for "
                    f"activity {activity_id}."
                )
                continue

            # Parse start time to timezone-aware datetime.
            start_time_str = exercise_set.get("startTime")
            start_time = None
            if start_time_str:
                start_time = datetime.fromisoformat(start_time_str).replace(
                    tzinfo=timezone.utc
                )

            # Pick highest-probability exercise from the exercises array.
            exercises = exercise_set.get("exercises", [])
            exercise_category = None
            exercise_name = None
            exercise_probability = None
            if exercises:
                best = max(exercises, key=lambda e: e.get("probability", 0))
                exercise_category = best.get("category")
                exercise_name = best.get("name")
                exercise_probability = best.get("probability")

            record = StrengthSet(
                activity_id=activity_id,
                set_idx=exercise_set.get("messageIndex"),
                set_type=exercise_set.get("setType") or "UNKNOWN",
                start_time=start_time,
                duration=exercise_set.get("duration"),
                wkt_step_index=exercise_set.get("wktStepIndex"),
                repetition_count=exercise_set.get("repetitionCount"),
                weight=exercise_set.get("weight"),
                exercise_category=exercise_category,
                exercise_name=exercise_name,
                exercise_probability=exercise_probability,
            )
            set_records.append(record)

        if set_records:
            session.add_all(set_records)
            LOGGER.info(
                f"Processed {len(set_records)} exercise sets for activity "
                f"{activity_id}."
            )

    def _process_supplemental_metrics(
        self, activity_data: Dict[str, Any], activity_id: int, session: Session
    ):
        """
        Process supplemental metrics from remaining fields and insert into database.

        This method processes fields that remain in activity_data after all other
        extraction methods have used pop() to remove their processed fields. This
        eliminates the need for hardcoded exclusion lists and ensures no fields are
        accidentally duplicated.

        :param activity_data: Activity data from JSON (remaining fields after pop()
            operations).
        :param activity_id: Activity ID for foreign key reference.
        :param session: SQLAlchemy Session object.
        """
        supplemental_metrics = {}
        for field_name, value in activity_data.items():
            # Skip dictionaries and lists (complex nested structures).
            if isinstance(value, (dict, list)):
                continue

            # Skip ownerProfileImageUrl fields (user-specific image URLs).
            if "ownerProfileImageUrl" in field_name:
                continue

            # Convert field name to snake_case and store numeric values as floats.
            # Include int, float, and bool (True=1.0, False=0.0) types only.
            if value is not None and isinstance(value, (int, float, bool)):
                snake_case_name = self._convert_field_name(field_name)
                supplemental_metrics[snake_case_name] = float(value)

        # Insert supplemental metrics into database if any metrics were found.
        if supplemental_metrics:
            supplemental_records = [
                SupplementalActivityMetric(
                    activity_id=activity_id,
                    metric=metric_name,
                    value=value,  # Already converted to float in extraction method.
                )
                for metric_name, value in supplemental_metrics.items()
            ]

            # Upsert supplemental metrics records in bulk.
            upsert_model_instances(
                session=session,
                model_instances=supplemental_records,
                conflict_columns=["activity_id", "metric"],
                on_conflict_update=True,
            )
            LOGGER.info("Processed supplemental activity metrics.")
        else:
            LOGGER.warning("⚠️ No supplemental activity metrics found.")

    def _process_sleep(self, file_path: Path, session: Session):
        """
        Process a SLEEP file and extract sleep session data.

        Extracts main sleep record and all timeseries data (movement, restless moments,
        SpO2, HRV, breathing disruption) according to prompt.md specifications.

        :param file_path: Path to the SLEEP JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        sleep_data = self._load_json_file(file_path)
        # Process main sleep record to database.
        sleep_id = self._process_sleep_base(sleep_data, session)

        # Skip timeseries processing if `sleep_id` is None
        # (no valid sleep data).
        if sleep_id is None:
            return

        # Extract and upsert timeseries data.
        self._process_sleep_level(sleep_data, sleep_id, session)
        self._process_sleep_movement(sleep_data, sleep_id, session)
        self._process_sleep_restless_moments(sleep_data, sleep_id, session)
        self._process_sleep_spo2_data(sleep_data, sleep_id, session)
        self._process_sleep_hrv_data(sleep_data, sleep_id, session)
        self._process_sleep_breathing_disruption(sleep_data, sleep_id, session)

    def _process_sleep_base(
        self, sleep_data: Dict[str, Any], session: Session
    ) -> Optional[int]:
        """
        Extract sleep fields and process to database using upsert with composite primary
        key.

        Uses pop() to remove processed fields from sleep_data, enabling time-series
        extraction without hardcoded exclusion lists.

        :param sleep_data: Sleep data from JSON (will be modified by pop()).
        :param session: SQLAlchemy Session object.
        :return: Sleep ID from the processed record, if the record was created.
        """
        # Extract dailySleepDTO section.
        daily_sleep_dto = sleep_data.pop("dailySleepDTO", {})

        # Skip processing if dailySleepDTO is empty.
        if not daily_sleep_dto:
            return None

        # Extract and convert timestamps: non-nullable fields, no defaults.
        sleep_start_gmt_ms = daily_sleep_dto.pop("sleepStartTimestampGMT")
        sleep_end_gmt_ms = daily_sleep_dto.pop("sleepEndTimestampGMT")
        sleep_start_local_ms = daily_sleep_dto.pop("sleepStartTimestampLocal")

        # Only skip if critical GMT timestamps are missing.
        if sleep_start_gmt_ms is None or sleep_end_gmt_ms is None:
            return None

        # Calendar date is required (NOT NULL with unique constraint on
        # (user_id, calendar_date)). Trust Garmin's calendarDate as the source of
        # truth and raise if it's missing rather than silently dropping the row.
        calendar_date_str = daily_sleep_dto.pop("calendarDate", None)
        if calendar_date_str is None:
            raise ValueError("Missing required field 'calendarDate' in dailySleepDTO.")
        calendar_date = date.fromisoformat(calendar_date_str)

        # Remove sleepEndTimestampLocal if present (not used, prevents auto-conversion).
        daily_sleep_dto.pop("sleepEndTimestampLocal", None)

        # Convert epoch milliseconds to datetime objects.
        start_ts = datetime.fromtimestamp(sleep_start_gmt_ms / 1000, tz=timezone.utc)
        end_ts = datetime.fromtimestamp(sleep_end_gmt_ms / 1000, tz=timezone.utc)
        sleep_start_local = datetime.fromtimestamp(
            sleep_start_local_ms / 1000, tz=timezone.utc
        )

        # Calculate timezone offset in hours (decimal precision for half-hour zones).
        offset_seconds = (sleep_start_local - start_ts).total_seconds()
        timezone_offset_hours = offset_seconds / 3600

        # Start building sleep record.
        sleep_record = {
            # Foreign key field.
            "user_id": int(self.user_id),
            # Non-nullable timestamps and calendar date.
            "start_ts": start_ts,
            "end_ts": end_ts,
            "timezone_offset_hours": timezone_offset_hours,
            "calendar_date": calendar_date,
        }

        # Remove the id field from JSON (not used: sleep_id is auto-generated).
        daily_sleep_dto.pop("id", None)

        # Nullable fields requiring custom mapping.
        sleep_record.update(
            {
                "sleep_quality_type_pk": daily_sleep_dto.pop(
                    "sleepQualityTypePK", None
                ),
                "sleep_result_type_pk": daily_sleep_dto.pop("sleepResultTypePK", None),
                "average_spo2": daily_sleep_dto.pop("averageSpO2Value", None),
                "lowest_spo2": daily_sleep_dto.pop("lowestSpO2Value", None),
                "highest_spo2": daily_sleep_dto.pop("highestSpO2Value", None),
                "average_spo2_hr_sleep": daily_sleep_dto.pop(
                    "averageSpO2HRSleep", None
                ),
                "average_respiration": daily_sleep_dto.pop(
                    "averageRespirationValue", None
                ),
                "lowest_respiration": daily_sleep_dto.pop(
                    "lowestRespirationValue", None
                ),
                "highest_respiration": daily_sleep_dto.pop(
                    "highestRespirationValue", None
                ),
            }
        )

        # Auto-convert other nullable sleep fields to snake_case.
        sleep_fields_nullable = [
            # Basic sleep data.
            "sleepVersion",
            "ageGroup",
            "respirationVersion",
            # Sleep durations.
            "sleepTimeSeconds",
            "napTimeSeconds",
            "unmeasurableSleepSeconds",
            "deepSleepSeconds",
            "lightSleepSeconds",
            "remSleepSeconds",
            "awakeSleepSeconds",
            "awakeCount",
            # Sleep detection.
            "sleepWindowConfirmed",
            "sleepWindowConfirmationType",
            "retro",
            "sleepFromDevice",
            "deviceRemCapable",
            # Stress and breathing disruption.
            "avgSleepStress",
            "breathingDisruptionSeverity",
            # Sleep insights.
            "sleepScoreFeedback",
            "sleepScoreInsight",
            "sleepScorePersonalizedInsight",
        ]
        for field_name in sleep_fields_nullable:
            snake_case_name = self._convert_field_name(field_name)
            sleep_record[snake_case_name] = daily_sleep_dto.pop(field_name, None)

        # Extract sleep scores fields (only specified ones).
        sleep_scores = daily_sleep_dto.pop("sleepScores", {})

        # Extract nested score objects.
        total_duration = sleep_scores.pop("totalDuration", {})
        stress = sleep_scores.pop("stress", {})
        awake_count = sleep_scores.pop("awakeCount", {})
        restlessness = sleep_scores.pop("restlessness", {})
        overall = sleep_scores.pop("overall", {})
        light_percentage = sleep_scores.pop("lightPercentage", {})
        deep_percentage = sleep_scores.pop("deepPercentage", {})
        rem_percentage = sleep_scores.pop("remPercentage", {})

        sleep_record.update(
            {
                "total_duration_key": total_duration.pop("qualifierKey", None),
                "stress_key": stress.pop("qualifierKey", None),
                "awake_count_key": awake_count.pop("qualifierKey", None),
                "restlessness_key": restlessness.pop("qualifierKey", None),
                "score_overall_key": overall.pop("qualifierKey", None),
                "score_overall_value": overall.pop("value", None),
                "light_pct_key": light_percentage.pop("qualifierKey", None),
                "light_pct_value": light_percentage.pop("value", None),
                "deep_pct_key": deep_percentage.pop("qualifierKey", None),
                "deep_pct_value": deep_percentage.pop("value", None),
                "rem_pct_key": rem_percentage.pop("qualifierKey", None),
                "rem_pct_value": rem_percentage.pop("value", None),
            }
        )

        # Extract sleep need fields.
        sleep_need = daily_sleep_dto.pop("sleepNeed", {})
        sleep_record.update(
            {
                "sleep_need_baseline": sleep_need.pop("baseline", None),
                "sleep_need_actual": sleep_need.pop("actual", None),
                "sleep_need_feedback": sleep_need.pop("feedback", None),
                "sleep_need_training_feedback": sleep_need.pop(
                    "trainingFeedback", None
                ),
                "sleep_need_history_adj": sleep_need.pop(
                    "sleepHistoryAdjustment", None
                ),
                "sleep_need_hrv_adj": sleep_need.pop("hrvAdjustment", None),
                "sleep_need_nap_adj": sleep_need.pop("napAdjustment", None),
            }
        )

        # Extract next sleep need fields.
        next_sleep_need = daily_sleep_dto.pop("nextSleepNeed", {})
        sleep_record.update(
            {
                "next_sleep_need_baseline": next_sleep_need.pop("baseline", None),
                "next_sleep_need_actual": next_sleep_need.pop("actual", None),
                "next_sleep_need_feedback": next_sleep_need.pop("feedback", None),
                "next_sleep_need_training_feedback": next_sleep_need.pop(
                    "trainingFeedback", None
                ),
                "next_sleep_need_history_adj": next_sleep_need.pop(
                    "sleepHistoryAdjustment", None
                ),
                "next_sleep_need_hrv_adj": next_sleep_need.pop("hrvAdjustment", None),
                "next_sleep_need_nap_adj": next_sleep_need.pop("napAdjustment", None),
            }
        )

        # Extract wellnessSpO2SleepSummaryDTO fields.
        wellness_spo2 = sleep_data.pop("wellnessSpO2SleepSummaryDTO", {})
        sleep_record.update(
            {
                "number_of_events_below_threshold": wellness_spo2.pop(
                    "numberOfEventsBelowThreshold", None
                ),
                "duration_of_events_below_threshold": wellness_spo2.pop(
                    "durationOfEventsBelowThreshold", None
                ),
            }
        )

        # Auto-convert remaining root-level fields (all nullable).
        root_level_fields_nullable = [
            "restlessMomentsCount",
            "avgOvernightHrv",
            "hrvStatus",
            "bodyBatteryChange",
            "restingHeartRate",
            "skinTempDataExists",
            "remSleepData",
        ]
        for field_name in root_level_fields_nullable:
            snake_case_name = self._convert_field_name(field_name)
            sleep_record[snake_case_name] = sleep_data.pop(field_name, None)

        # Process to database.
        if sleep_record:
            sleep = Sleep(**sleep_record)
            # Exclude `sleep_id` (serial primary key) from updates to avoid FK
            # constraint issues.
            update_columns = [
                col.name
                for col in Sleep.__table__.columns
                if col.name not in ["user_id", "start_ts", "sleep_id"]
            ]
            persisted_sleep = upsert_model_instances(
                session=session,
                model_instances=[sleep],
                conflict_columns=["user_id", "start_ts"],
                update_columns=update_columns,
                on_conflict_update=True,
                returning_columns=["sleep_id"],
            )
            LOGGER.info("Processed main sleep data.")
            return persisted_sleep[0].sleep_id
        else:
            LOGGER.warning("⚠️ No main sleep data found.")
            return None

    def _process_sleep_level(self, sleep_data: dict, sleep_id: int, session: Session):
        """
        Process sleep stage classification intervals from sleepLevels array.

        Each interval is a contiguous segment with a single discrete sleep stage (Deep,
        Light, REM, Awake). Uses INSERT ... ON CONFLICT DO NOTHING on (sleep_id,
        start_ts), matching the idempotency pattern of the sibling sleep time-series
        tables.

        :param sleep_data: Complete JSON sleep data (modified by pop()).
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        sleep_levels = sleep_data.pop("sleepLevels", [])
        if not sleep_levels:
            LOGGER.warning("⚠️ No sleep level data found.")
            return

        level_records = []
        for level in sleep_levels:
            start_gmt_str = level.pop("startGMT", None)
            end_gmt_str = level.pop("endGMT", None)
            activity_level = level.pop("activityLevel", None)
            if start_gmt_str is None or end_gmt_str is None or activity_level is None:
                continue
            try:
                stage = SleepStage(int(activity_level))
            except ValueError:
                LOGGER.warning(
                    f"⚠️ Unknown sleep stage code {activity_level} for sleep_id="
                    f"{sleep_id}; skipping interval."
                )
                continue
            level_records.append(
                SleepLevel(
                    sleep_id=sleep_id,
                    start_ts=datetime.fromisoformat(start_gmt_str).replace(
                        tzinfo=timezone.utc
                    ),
                    end_ts=datetime.fromisoformat(end_gmt_str).replace(
                        tzinfo=timezone.utc
                    ),
                    stage=stage.value,
                    stage_label=stage.name,
                )
            )

        if level_records:
            upsert_model_instances(
                session=session,
                model_instances=level_records,
                conflict_columns=["sleep_id", "start_ts"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(level_records)} sleep level records.")
        else:
            LOGGER.warning("⚠️ No valid sleep level records to insert.")

    def _process_sleep_movement(
        self, sleep_data: dict, sleep_id: int, session: Session
    ):
        """
        Process sleep movement data from sleepMovement array.

        Uses pop() to remove processed fields from sleep_data dictionary.

        :param sleep_data: Complete JSON sleep data.
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        sleep_movement = sleep_data.pop("sleepMovement", [])
        if not sleep_movement:
            return

        movement_records = []
        for movement in sleep_movement:
            timestamp_str = movement.pop("startGMT")
            if timestamp_str:
                timestamp = datetime.fromisoformat(timestamp_str).replace(
                    tzinfo=timezone.utc
                )
                movement_records.append(
                    SleepMovement(
                        sleep_id=sleep_id,
                        timestamp=timestamp,
                        activity_level=movement.pop("activityLevel", None),
                    )
                )

        if movement_records:
            upsert_model_instances(
                session=session,
                model_instances=movement_records,
                conflict_columns=["sleep_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(movement_records)} sleep movement records.")
        else:
            LOGGER.warning("⚠️ No sleep movement data found.")

    def _process_sleep_restless_moments(
        self, sleep_data: dict, sleep_id: int, session: Session
    ):
        """
        Process sleep restless moments from sleepRestlessMoments array.

        Uses pop() to remove processed fields from sleep_data dictionary.

        :param sleep_data: Complete JSON sleep data.
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        restless_moments = sleep_data.pop("sleepRestlessMoments", [])
        if not restless_moments:
            return

        restless_records = []
        for moment in restless_moments:
            start_gmt_ms = moment.pop("startGMT")
            if start_gmt_ms:
                timestamp = datetime.fromtimestamp(start_gmt_ms / 1000, tz=timezone.utc)
                restless_records.append(
                    SleepRestlessMoment(
                        sleep_id=sleep_id,
                        timestamp=timestamp,
                        value=moment.pop("value", None),
                    )
                )

        if restless_records:
            upsert_model_instances(
                session=session,
                model_instances=restless_records,
                conflict_columns=["sleep_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(
                f"Processed {len(restless_records)} sleep restless moment records."
            )
        else:
            LOGGER.warning("⚠️ No sleep restless moment data found.")

    def _process_sleep_spo2_data(
        self, sleep_data: dict, sleep_id: int, session: Session
    ):
        """
        Process SpO2 data from wellnessEpochSPO2DataDTOList array.

        Uses pop() to remove processed fields from sleep_data dictionary.

        :param sleep_data: Complete JSON sleep data.
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        spo2_data = sleep_data.pop("wellnessEpochSPO2DataDTOList", [])
        if not spo2_data:
            LOGGER.warning("⚠️ No SpO2 data found.")
            return

        spo2_records = []
        for spo2_reading in spo2_data:
            timestamp_str = spo2_reading.pop("epochTimestamp")
            if timestamp_str:
                timestamp = datetime.fromisoformat(timestamp_str).replace(
                    tzinfo=timezone.utc
                )
                spo2_records.append(
                    SpO2(
                        sleep_id=sleep_id,
                        timestamp=timestamp,
                        value=spo2_reading.pop("spo2Reading", None),
                    )
                )

        if spo2_records:
            upsert_model_instances(
                session=session,
                model_instances=spo2_records,
                conflict_columns=["sleep_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(spo2_records)} SpO2 records.")
        else:
            LOGGER.warning("⚠️ No SpO2 data found.")

    def _process_sleep_hrv_data(
        self, sleep_data: dict, sleep_id: int, session: Session
    ):
        """
        Process HRV data from hrvData array.

        Uses pop() to remove processed fields from sleep_data dictionary.

        :param sleep_data: Complete JSON sleep data.
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        hrv_data = sleep_data.pop("hrvData", [])
        if not hrv_data:
            LOGGER.warning("⚠️ No HRV data found.")
            return

        hrv_records = []
        for hrv_reading in hrv_data:
            start_gmt_ms = hrv_reading.pop("startGMT")
            if start_gmt_ms:
                timestamp = datetime.fromtimestamp(start_gmt_ms / 1000, tz=timezone.utc)
                hrv_records.append(
                    HRV(
                        sleep_id=sleep_id,
                        timestamp=timestamp,
                        value=hrv_reading.pop("value", None),
                    )
                )

        if hrv_records:
            upsert_model_instances(
                session=session,
                model_instances=hrv_records,
                conflict_columns=["sleep_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(hrv_records)} HRV records.")
        else:
            LOGGER.warning("⚠️ No HRV data found.")

    def _process_sleep_breathing_disruption(
        self, sleep_data: dict, sleep_id: int, session: Session
    ):
        """
        Process breathing disruption data from breathingDisruptionData array.

        Uses pop() to remove processed fields from sleep_data dictionary.

        :param sleep_data: Complete JSON sleep data.
        :param sleep_id: Sleep session ID.
        :param session: SQLAlchemy Session object.
        """
        breathing_data = sleep_data.pop("breathingDisruptionData", [])
        if not breathing_data:
            LOGGER.warning("⚠️ No breathing disruption data found.")
            return

        breathing_records = []
        for breathing_event in breathing_data:
            start_gmt_ms = breathing_event.pop("startGMT")
            if start_gmt_ms:
                timestamp = datetime.fromtimestamp(start_gmt_ms / 1000, tz=timezone.utc)
                breathing_records.append(
                    BreathingDisruption(
                        sleep_id=sleep_id,
                        timestamp=timestamp,
                        value=breathing_event.pop("value", None),
                    )
                )

        if breathing_records:
            upsert_model_instances(
                session=session,
                model_instances=breathing_records,
                conflict_columns=["sleep_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(
                f"Processed {len(breathing_records)} breathing disruption records."
            )
        else:
            LOGGER.warning("⚠️ No breathing disruption data found.")

    def _process_training_status(self, file_path: Path, session: Session):
        """
        Process a TRAINING_STATUS file.

        Extracts VO2 max data, acclimation metrics, and training load information.

        :param file_path: Path to the TRAINING_STATUS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        training_status_data = self._load_json_file(file_path)
        # Extract and process each data type.
        self._process_vo2_max_and_acclimation(training_status_data, session)
        self._process_training_load(training_status_data, session)

    def _process_vo2_max_and_acclimation(
        self, training_status_data: dict, session: Session
    ):
        """
        Extract and process VO2 max and acclimation data from mostRecentVO2Max section.
        Handles separate dates for generic and cycling VO2 max values, and processes
        heat/altitude acclimation data from the same section.

        :param training_status_data: Complete JSON training status data.
        :param session: SQLAlchemy Session object.
        """
        vo2_max_section = training_status_data.pop("mostRecentVO2Max", {})
        if not vo2_max_section:
            LOGGER.warning("⚠️ No VO2 max data found.")
            return

        generic_record = None

        # Process generic VO2 max data if available.
        generic_data = vo2_max_section.pop("generic", {})
        if generic_data and generic_data.get("calendarDate"):
            generic_date = generic_data.pop("calendarDate")
            vo2_max_generic = generic_data.pop("vo2MaxPreciseValue", None)

            # Create VO2Max record with generic data.
            generic_record = VO2Max(
                user_id=int(self.user_id),
                date=generic_date,
                vo2_max_generic=vo2_max_generic,
            )

            # UPSERT generic record with only generic columns.
            upsert_model_instances(
                session=session,
                model_instances=[generic_record],
                conflict_columns=["user_id", "date"],
                update_columns=["vo2_max_generic"],
                on_conflict_update=True,
            )
            LOGGER.info("Processed generic VO2 max data.")
        else:
            LOGGER.warning("⚠️ No generic VO2 max data found.")

        # Process cycling VO2 max data if available.
        cycling_data = vo2_max_section.pop("cycling", {})
        if cycling_data and cycling_data.get("calendarDate"):
            cycling_date = cycling_data.pop("calendarDate")
            vo2_max_cycling = cycling_data.pop("vo2MaxPreciseValue", None)

            target_record = None

            # Check if we can reuse the generic record.
            if generic_record and generic_record.date == cycling_date:
                # Same date: add cycling field to existing generic record.
                target_record = generic_record
            else:
                # Different date: create new record for cycling data.
                target_record = VO2Max(
                    user_id=int(self.user_id),
                    date=cycling_date,
                )

            # Set cycling field on target record.
            target_record.vo2_max_cycling = vo2_max_cycling

            # UPSERT cycling record with only cycling columns.
            upsert_model_instances(
                session=session,
                model_instances=[target_record],
                conflict_columns=["user_id", "date"],
                update_columns=["vo2_max_cycling"],
                on_conflict_update=True,
            )
            LOGGER.info("Processed cycling VO2 max data.")
        else:
            LOGGER.warning("⚠️ No cycling VO2 max data found.")

        # Process acclimation data from the same section.
        acclimation_data = vo2_max_section.pop("heatAltitudeAcclimation", {})
        if acclimation_data and acclimation_data.get("calendarDate"):
            # Extract fields requiring custom mapping first.
            record_data = {
                "user_id": int(self.user_id),
                "date": acclimation_data.pop("calendarDate"),
            }

            # Auto-convert all acclimation fields to snake_case.
            acclimation_fields = [
                "heatAcclimationPercentage",
                "altitudeAcclimation",
                "currentAltitude",
                "acclimationPercentage",
                "altitudeTrend",
                "heatTrend",
            ]
            for field_name in acclimation_fields:
                snake_case_name = self._convert_field_name(field_name)
                record_data[snake_case_name] = acclimation_data.pop(field_name, None)

            acclimation_record = Acclimation(**record_data)
            upsert_model_instances(
                session=session,
                model_instances=[acclimation_record],
                conflict_columns=["user_id", "date"],
                on_conflict_update=True,
            )
            LOGGER.info("Processed acclimation data.")
        else:
            LOGGER.warning("⚠️ No acclimation data found.")

    def _process_training_load(self, training_status_data: dict, session: Session):
        """
        Extract and process training load data from mostRecentTrainingLoadBalance and
        mostRecentTrainingStatus sections.

        :param training_status_data: Complete JSON training status data.
        :param session: SQLAlchemy Session object.
        """
        balance_record = None

        # Extract training load balance data.
        training_load_balance = training_status_data.pop(
            "mostRecentTrainingLoadBalance", {}
        )
        training_status = training_status_data.pop("mostRecentTrainingStatus", {})

        # Skip processing if both sections are empty.
        if not training_load_balance and not training_status:
            LOGGER.warning("⚠️ No training load data found.")
            return

        # Process balance data if available.
        if training_load_balance:
            device_map = training_load_balance.pop(
                "metricsTrainingLoadBalanceDTOMap", {}
            )
            if device_map:
                # Get data from the first device.
                first_device_id = next(iter(device_map.keys()))
                balance_device_data = device_map[first_device_id]
                balance_date = balance_device_data.pop("calendarDate", None)
                if balance_date:
                    # Create TrainingLoad record with balance data.
                    balance_record = TrainingLoad(
                        user_id=int(self.user_id),
                        date=balance_date,
                    )

                    # Auto-convert balance fields to snake_case and set on model.
                    balance_fields = [
                        "trainingBalanceFeedbackPhrase",
                        "monthlyLoadAerobicLow",
                        "monthlyLoadAerobicHigh",
                        "monthlyLoadAnaerobic",
                        "monthlyLoadAerobicLowTargetMin",
                        "monthlyLoadAerobicLowTargetMax",
                        "monthlyLoadAerobicHighTargetMin",
                        "monthlyLoadAerobicHighTargetMax",
                        "monthlyLoadAnaerobicTargetMin",
                        "monthlyLoadAnaerobicTargetMax",
                    ]
                    balance_update_columns = []
                    for field_name in balance_fields:
                        snake_case_name = self._convert_field_name(field_name)
                        field_value = balance_device_data.pop(field_name, None)
                        setattr(balance_record, snake_case_name, field_value)
                        balance_update_columns.append(snake_case_name)

                    # UPSERT balance record with only balance columns.
                    upsert_model_instances(
                        session=session,
                        model_instances=[balance_record],
                        conflict_columns=["user_id", "date"],
                        update_columns=balance_update_columns,
                        on_conflict_update=True,
                    )
                    LOGGER.info("Processed training load balance data.")
                else:
                    LOGGER.warning("⚠️ No training load balance data found.")

        # Process status data if available.
        if training_status:
            device_map = training_status.pop("latestTrainingStatusData", {})
            if device_map:
                # Get data from the first device.
                first_device_id = next(iter(device_map.keys()))
                status_device_data = device_map[first_device_id]
                status_date = status_device_data.pop("calendarDate", None)
                if status_date:
                    target_record = None

                    # Check if we can reuse the balance record.
                    if balance_record and balance_record.date == status_date:
                        # Same date: add status fields to existing balance record.
                        target_record = balance_record
                    else:
                        # Different date: create new record for status data.
                        target_record = TrainingLoad(
                            user_id=int(self.user_id),
                            date=status_date,
                        )

                    # Extract ACWR data.
                    acwr_data = status_device_data.pop("acuteTrainingLoadDTO", {})
                    if acwr_data is None:
                        acwr_data = {}

                    # Auto-convert ACWR fields to snake_case and set on model.
                    acwr_fields = [
                        "acwrPercent",
                        "acwrStatus",
                        "acwrStatusFeedback",
                        "dailyTrainingLoadAcute",
                        "maxTrainingLoadChronic",
                        "minTrainingLoadChronic",
                        "dailyTrainingLoadChronic",
                        "dailyAcuteChronicWorkloadRatio",
                    ]
                    status_update_columns = []
                    for field_name in acwr_fields:
                        snake_case_name = self._convert_field_name(field_name)
                        field_value = acwr_data.pop(field_name, None)
                        setattr(target_record, snake_case_name, field_value)
                        status_update_columns.append(snake_case_name)

                    # Auto-convert other status fields to snake_case and set on model.
                    status_fields = ["trainingStatus", "trainingStatusFeedbackPhrase"]
                    for field_name in status_fields:
                        snake_case_name = self._convert_field_name(field_name)
                        field_value = status_device_data.pop(field_name, None)
                        setattr(target_record, snake_case_name, field_value)
                        status_update_columns.append(snake_case_name)

                    # UPSERT status record with only status columns.
                    upsert_model_instances(
                        session=session,
                        model_instances=[target_record],
                        conflict_columns=["user_id", "date"],
                        update_columns=status_update_columns,
                        on_conflict_update=True,
                    )
                    LOGGER.info("Processed acute/chronic training load data.")
                else:
                    LOGGER.warning("⚠️ No acute/chronic training load data found.")

    def _process_training_readiness(self, file_path: Path, session: Session):
        """
        Process a TRAINING_READINESS file containing daily readiness scores and factors.

        Extracts training readiness records and loads them into the `training_readiness`
        table with upsert functionality based on `user_id` and `timestamp`.

        :param file_path: Path to the TRAINING_READINESS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        training_readiness_list = self._load_json_file(file_path)

        readiness_records = []
        for readiness_data in training_readiness_list:
            # Skip processing excluded fields per plan requirements.
            # Extract and exclude: userProfilePK, calendarDate, timestampLocal,
            # deviceId.
            readiness_data.pop("userProfilePK", None)
            readiness_data.pop("calendarDate", None)
            timestamp_local_str = readiness_data.pop("timestampLocal", None)
            readiness_data.pop("deviceId", None)

            # Extract timestamp and calculate timezone offset.
            timestamp_str = readiness_data.pop("timestamp", None)
            if not timestamp_str:
                continue

            # Parse timestamps and calculate timezone offset.
            timestamp_utc = datetime.fromisoformat(timestamp_str)
            timezone_offset_hours = 0.0

            if timestamp_local_str:
                timestamp_local = datetime.fromisoformat(timestamp_local_str)
                offset_seconds = (timestamp_local - timestamp_utc).total_seconds()
                timezone_offset_hours = offset_seconds / 3600

            # Start building the training readiness record.
            readiness_record = {
                "user_id": int(self.user_id),
                "timestamp": timestamp_utc.replace(tzinfo=timezone.utc),
                "timezone_offset_hours": timezone_offset_hours,
            }

            # Process remaining fields with snake_case conversion.
            for field_name, field_value in readiness_data.items():
                snake_case_name = self._convert_field_name(field_name)
                readiness_record[snake_case_name] = field_value

            readiness_records.append(TrainingReadiness(**readiness_record))

        if readiness_records:
            upsert_model_instances(
                session=session,
                model_instances=readiness_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=True,
            )
            LOGGER.info(
                f"Processed {len(readiness_records)} training readiness" f" records."
            )
        else:
            LOGGER.warning("⚠️ No training readiness data found.")

    def _process_stress_body_battery(self, file_path: Path, session: Session):
        """
        Process a STRESS file containing stress and body battery data.

        Extracts stress level and body battery level measurements from timeseries arrays
        and inserts them into the stress and body_battery tables with insert-only logic.

        :param file_path: Path to the STRESS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        stress_data = self._load_json_file(file_path)

        # Process stress values from stressValuesArray.
        stress_records = []
        stress_values_array = stress_data.pop("stressValuesArray", [])
        for stress_value in stress_values_array:
            if len(stress_value) >= 2:
                timestamp_ms, stress_level = stress_value[0], stress_value[1]
                # Skip negative values as they indicate unmeasurable periods.
                if stress_level >= 0:
                    timestamp = datetime.fromtimestamp(
                        timestamp_ms / 1000, tz=timezone.utc
                    )
                    stress_records.append(
                        Stress(
                            user_id=int(self.user_id),
                            timestamp=timestamp,
                            value=stress_level,
                        )
                    )

        # Bulk insert stress records with insert-only logic.
        if stress_records:
            upsert_model_instances(
                session=session,
                model_instances=stress_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info("Processed stress data.")
        else:
            LOGGER.warning("⚠️ No stress data found.")

        # Process body battery values from bodyBatteryValuesArray.
        body_battery_records = []
        body_battery_values_array = stress_data.pop("bodyBatteryValuesArray", [])
        for battery_value in body_battery_values_array:
            if len(battery_value) >= 3:
                timestamp_ms, _, body_battery_level = (
                    battery_value[0],
                    battery_value[1],
                    battery_value[2],
                )
                timestamp = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
                body_battery_records.append(
                    BodyBattery(
                        user_id=int(self.user_id),
                        timestamp=timestamp,
                        value=body_battery_level,
                    )
                )

        # Bulk insert body battery records with insert-only logic.
        if body_battery_records:
            upsert_model_instances(
                session=session,
                model_instances=body_battery_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(body_battery_records)} body battery records.")
        else:
            LOGGER.warning("⚠️ No body battery data found.")

    def _process_heart_rate(self, file_path: Path, session: Session):
        """
        Process a HEART_RATE file containing heart rate measurements.

        Extracts heart rate values from timeseries arrays and inserts them into the
        heart_rate table with insert-only logic to prevent data corruption from
        duplicate processing.

        :param file_path: Path to the HEART_RATE JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        heart_rate_data = self._load_json_file(file_path)

        # Extract heart rate timeseries data.
        heart_rate_values = heart_rate_data.pop("heartRateValues", [])

        # Process heart rate measurements.
        heart_rate_records = []
        for timestamp_ms, heart_rate_value in (
            heart_rate_values if heart_rate_values else []
        ):
            if timestamp_ms and heart_rate_value is not None:
                timestamp = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
                heart_rate_records.append(
                    HeartRate(
                        user_id=int(self.user_id),
                        timestamp=timestamp,
                        value=heart_rate_value,
                    )
                )

        # Bulk insert heart rate records.
        if heart_rate_records:
            upsert_model_instances(
                session=session,
                model_instances=heart_rate_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(heart_rate_records)} heart rate records.")
        else:
            LOGGER.warning("⚠️ No heart rate data found.")

    def _process_steps(self, file_path: Path, session: Session):
        """
        Process a STEPS file containing step count measurements.

        Extracts step counts from 15-minute intervals and upserts them into the `steps`
        table. A stored interval is replaced only by a larger total: an interval read
        before it ended or before the watch fully synced is refreshed, and zeros never
        overwrite stored steps.

        :param file_path: Path to the STEPS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        steps_data = self._load_json_file(file_path)

        # Process steps measurements.
        steps_records = []
        for record in steps_data if steps_data else []:
            end_gmt = record.pop("endGMT", None)
            steps = record.pop("steps", None)
            activity_level = record.pop("primaryActivityLevel", None)
            activity_level_constant = record.pop("activityLevelConstant", None)

            if end_gmt and steps is not None:
                timestamp = datetime.fromisoformat(end_gmt).replace(tzinfo=timezone.utc)
                steps_records.append(
                    Steps(
                        user_id=int(self.user_id),
                        timestamp=timestamp,
                        value=steps,
                        activity_level=activity_level,
                        activity_level_constant=activity_level_constant,
                    )
                )

        # Bulk upsert steps records, keeping the larger interval total.
        if steps_records:
            upsert_model_instances(
                session=session,
                model_instances=steps_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=True,
                only_if_greater=["value"],
            )
            LOGGER.info(f"Processed {len(steps_records)} steps records.")
        else:
            LOGGER.warning("⚠️ No steps data found.")

    def _process_respiration(self, file_path: Path, session: Session):
        """
        Process a RESPIRATION file containing respiration rate measurements.

        Extracts respiration rates from timeseries arrays and inserts them into the
        `respiration` table with insert-only logic to prevent data corruption from
        duplicate processing.

        :param file_path: Path to the RESPIRATION JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        respiration_data = self._load_json_file(file_path)

        # Extract respiration timeseries data.
        respiration_values = respiration_data.pop("respirationValuesArray", [])
        # Process respiration measurements.
        respiration_records = []
        for respiration_value in respiration_values if respiration_values else []:
            if len(respiration_value) >= 2:
                timestamp_ms, respiration_rate = (
                    respiration_value[0],
                    respiration_value[1],
                )
                # Skip negative values as they indicate unmeasurable periods.
                if respiration_rate >= 0:
                    timestamp = datetime.fromtimestamp(
                        timestamp_ms / 1000, tz=timezone.utc
                    )
                    respiration_records.append(
                        Respiration(
                            user_id=int(self.user_id),
                            timestamp=timestamp,
                            value=respiration_rate,
                        )
                    )

        # Bulk insert respiration records.
        if respiration_records:
            upsert_model_instances(
                session=session,
                model_instances=respiration_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(respiration_records)} respiration records.")
        else:
            LOGGER.warning("⚠️ No respiration data found.")

    def _process_intensity_minutes(self, file_path: Path, session: Session):
        """
        Process an INTENSITY_MINUTES file containing intensity minute measurements.

        Extracts intensity minutes from timeseries arrays and upserts them into the
        `intensity_minutes` table, replacing a stored interval only with a larger total.
        Also extracts aggregate intensity data for the `training_load` table.

        :param file_path: Path to the INTENSITY_MINUTES JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        intensity_data = self._load_json_file(file_path)

        # Extract intensity minutes timeseries data.
        intensity_values = intensity_data.pop("imValuesArray", [])
        # Process intensity minute measurements.
        intensity_records = []
        for intensity_value in intensity_values if intensity_values else []:
            if len(intensity_value) >= 2:
                timestamp_ms, intensity_minutes = (
                    intensity_value[0],
                    intensity_value[1],
                )
                # Skip negative values as they indicate unmeasurable periods.
                if intensity_minutes >= 0:
                    timestamp = datetime.fromtimestamp(
                        timestamp_ms / 1000, tz=timezone.utc
                    )
                    intensity_records.append(
                        IntensityMinutes(
                            user_id=int(self.user_id),
                            timestamp=timestamp,
                            value=intensity_minutes,
                        )
                    )

        # Bulk upsert intensity minutes records, keeping the larger total.
        if intensity_records:
            upsert_model_instances(
                session=session,
                model_instances=intensity_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=True,
                only_if_greater=["value"],
            )
            LOGGER.info(
                f"Processed {len(intensity_records)} intensity minutes records."
            )
        else:
            LOGGER.warning("⚠️ No intensity minutes data found.")

        # Process aggregate intensity data for the `training_load` table.
        training_load_records = []
        calendar_date = intensity_data.pop("calendarDate", None)
        if calendar_date:
            moderate_minutes = intensity_data.pop("moderateMinutes", None)
            vigorous_minutes = intensity_data.pop("vigorousMinutes", None)
            start_day_minutes = intensity_data.pop("startDayMinutes", None)
            end_day_minutes = intensity_data.pop("endDayMinutes", None)

            # Calculate total intensity minutes.
            total_intensity_minutes = None
            if start_day_minutes is not None and end_day_minutes is not None:
                total_intensity_minutes = end_day_minutes - start_day_minutes

            # Collect training_load record if we have data.
            if (
                moderate_minutes is not None
                or vigorous_minutes is not None
                or total_intensity_minutes is not None
            ):
                training_load = TrainingLoad(
                    user_id=int(self.user_id),
                    date=calendar_date,
                    moderate_minutes=moderate_minutes,
                    vigorous_minutes=vigorous_minutes,
                    total_intensity_minutes=total_intensity_minutes,
                )
                training_load_records.append(training_load)
        if training_load_records:
            upsert_model_instances(
                session=session,
                model_instances=training_load_records,
                conflict_columns=["user_id", "date"],
                update_columns=[
                    "moderate_minutes",
                    "vigorous_minutes",
                    "total_intensity_minutes",
                ],
                on_conflict_update=True,
            )
            LOGGER.info(
                f"Updated training load with intensity minutes for "
                f"date {calendar_date}."
            )
        else:
            LOGGER.warning("⚠️ No aggregated intensity minutes data found.")

    def _process_body_composition(self, file_path: Path, session: Session):
        """
        Process a BODY_COMPOSITION file containing scale weigh-ins.

        Extracts each entry from ``dateWeightList`` and inserts it into the
        ``body_composition`` table keyed by ``(user_id, timestamp)`` with insert-only
        semantics. Days with no weigh-in (empty list) are a no-op.

        :param file_path: Path to the BODY_COMPOSITION JSON file.
        :param session: SQLAlchemy Session object.
        """
        payload = self._load_json_file(file_path)

        entries = payload.get("dateWeightList") or []
        records = []
        for entry in entries:
            ts_ms = entry.get("timestampGMT") or entry.get("date")
            if ts_ms is None:
                LOGGER.warning(
                    f"⚠️ Skipping body composition entry with no timestamp: {entry}."
                )
                continue
            records.append(
                BodyComposition(
                    user_id=int(self.user_id),
                    timestamp=datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc),
                    weight=entry.get("weight"),
                    bmi=entry.get("bmi"),
                    body_fat=entry.get("bodyFat"),
                    body_water=entry.get("bodyWater"),
                    bone_mass=entry.get("boneMass"),
                    muscle_mass=entry.get("muscleMass"),
                    physique_rating=entry.get("physiqueRating"),
                    visceral_fat=entry.get("visceralFat"),
                    metabolic_age=entry.get("metabolicAge"),
                    source_type=entry.get("sourceType"),
                    sample_pk=entry.get("samplePk"),
                )
            )

        if records:
            upsert_model_instances(
                session=session,
                model_instances=records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=False,
            )
            LOGGER.info(f"Processed {len(records)} body composition records.")
        else:
            LOGGER.warning("⚠️ No body composition data found.")

    def _process_floors(self, file_path: Path, session: Session):
        """
        Process a FLOORS file containing floors ascended and descended measurements.

        Extracts floors data from timeseries arrays and upserts them into the `floors`
        table, replacing a stored interval only with a larger total.

        :param file_path: Path to the FLOORS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        floors_data = self._load_json_file(file_path)

        # Extract floors timeseries data.
        floor_values = floors_data.pop("floorValuesArray", [])
        # Process floors measurements.
        floors_records = []
        for floor_value in floor_values if floor_values else []:
            if len(floor_value) >= 4:
                end_time_str, ascended, descended = (
                    floor_value[1],
                    floor_value[2],
                    floor_value[3],
                )
                # Use endTimeGMT as timestamp.
                timestamp = datetime.fromisoformat(end_time_str.replace("Z", "+00:00"))
                floors_records.append(
                    Floors(
                        user_id=int(self.user_id),
                        timestamp=timestamp,
                        ascended=ascended,
                        descended=descended,
                    )
                )

        # Bulk upsert floors records, keeping the larger interval total.
        if floors_records:
            upsert_model_instances(
                session=session,
                model_instances=floors_records,
                conflict_columns=["user_id", "timestamp"],
                on_conflict_update=True,
                only_if_greater=["ascended", "descended"],
            )
            LOGGER.info(f"Processed {len(floors_records)} floors records.")
        else:
            LOGGER.warning("⚠️ No floors data found.")

    def _process_menstrual_cycle_day(self, file_path: Path, session: Session) -> None:
        """
        Process a MENSTRUAL_CYCLE_DAY file containing one day's cycle log.

        Upserts the day row keyed by ``(user_id, date)``. Then runs delete-then-insert
        for that day's tags (symptoms, moods, discharge) so user removals propagate on
        reprocess. The integer ``daySummary.currentPhase`` is translated to a textual
        label via :class:`MenstrualCyclePhase` and stored denormalized in
        ``current_phase``; the integer index is not persisted.

        :param file_path: Path to the MENSTRUAL_CYCLE_DAY JSON file.
        :param session: SQLAlchemy Session object.
        """
        payload = self._load_json_file(file_path)
        day_summary = payload.get("daySummary") or {}
        day_log = payload.get("dayLog") or {}

        # Recover the data date. Prefer dayLog.calendarDate; fall back to the
        # filename timestamp (a midday UTC stamp built from the queried date).
        date_str = day_log.get("calendarDate")
        if not date_str:
            ts_str = self._parse_filename(file_path.name)["timestamp"]
            date_str = ts_str.split("T", 1)[0]
        day_date = datetime.strptime(date_str, "%Y-%m-%d").date()

        # Translate the numeric phase to a denormalized text label.
        phase_int = day_summary.get("currentPhase")
        current_phase_label: Optional[str] = None
        if phase_int is not None:
            try:
                current_phase_label = MenstrualCyclePhase(phase_int).name
            except ValueError:
                LOGGER.warning(
                    f"⚠️ Unknown menstrual cycle phase code {phase_int!r} in "
                    f"{file_path.name}; storing as 'UNKNOWN_{phase_int}'."
                )
                current_phase_label = f"UNKNOWN_{phase_int}"

        # Parse cycle start date (may be missing for fully-unlogged days).
        cycle_start_str = day_summary.get("startDate")
        cycle_start_date = (
            datetime.strptime(cycle_start_str, "%Y-%m-%d").date()
            if cycle_start_str
            else None
        )

        # Parse the user's last-edit timestamp. Garmin returns ISO 8601 with a
        # single-digit fractional second (e.g. "2026-05-25T18:34:49.9"), which
        # Python 3.11+ fromisoformat accepts directly.
        report_ts_str = day_log.get("reportTimestamp")
        report_ts: Optional[datetime] = None
        if report_ts_str:
            # Strip a trailing "Z" so fromisoformat parses it under any Python
            # version, then tag as UTC.
            iso_str = report_ts_str.rstrip("Z")
            parsed = datetime.fromisoformat(iso_str)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            report_ts = parsed

        day_record = MenstrualCycleDay(
            user_id=int(self.user_id),
            date=day_date,
            cycle_start_date=cycle_start_date,
            day_in_cycle=day_summary.get("dayInCycle"),
            period_length=day_summary.get("periodLength"),
            current_phase=current_phase_label,
            length_of_current_phase=day_summary.get("lengthOfCurrentPhase"),
            days_until_next_phase=day_summary.get("daysUntilNextPhase"),
            predicted_cycle_length=day_summary.get("predictedCycleLength"),
            cycle_type=day_summary.get("cycleType"),
            predicted_cycle=day_summary.get("predictedCycle"),
            flow=day_log.get("flow"),
            sex_drive=day_log.get("sexDrive"),
            sexual_activity=day_log.get("sexualActivity"),
            notes=day_log.get("notes"),
            report_ts=report_ts,
            has_baby_movement=day_log.get("hasBabyMovement"),
            ovulation_day=day_log.get("ovulationDay"),
        )
        upsert_model_instances(
            session=session,
            model_instances=[day_record],
            conflict_columns=["user_id", "date"],
            on_conflict_update=True,
        )

        # Delete-then-insert per (user_id, date) for all three tag kinds. This is the
        # only safe pattern because users can REMOVE tags between extracts; a pure
        # upsert-by-PK would leave orphan rows for removed tags. One DELETE clears
        # symptoms, moods, and discharge together; one INSERT batch repopulates them.
        session.execute(
            delete(MenstrualCycleTag).where(
                and_(
                    MenstrualCycleTag.user_id == int(self.user_id),
                    MenstrualCycleTag.date == day_date,
                )
            )
        )

        # Garmin currently returns each tag list as a flat list of string enums
        # (e.g. ['BACKACHE', 'CRAMPS']). If a future Garmin change enriches the
        # shape (e.g. {'name': 'CRAMPS', 'severity': 'MILD'}), skip non-string
        # entries with a warning rather than silently stringifying the dict into
        # the `name` column.
        tag_records: List[MenstrualCycleTag] = []
        for kind, names in (
            ("SYMPTOM", day_log.get("symptoms") or []),
            ("MOOD", day_log.get("moods") or []),
            ("DISCHARGE", day_log.get("discharge") or []),
        ):
            # Defensive: if Garmin ever returns a non-list (e.g. a single
            # string), `for name in names` would iterate over characters and
            # write one tag per char. Skip with a warning instead.
            if not isinstance(names, list):
                LOGGER.warning(
                    f"⚠️ Skipping non-list {kind} payload in "
                    f"{file_path.name}: {names!r}."
                )
                continue
            for name in names:
                if not name:
                    continue
                if not isinstance(name, str):
                    LOGGER.warning(
                        f"⚠️ Skipping non-string {kind} tag in "
                        f"{file_path.name}: {name!r}."
                    )
                    continue
                tag_records.append(
                    MenstrualCycleTag(
                        user_id=int(self.user_id),
                        date=day_date,
                        kind=kind,
                        name=name,
                    )
                )

        if tag_records:
            session.add_all(tag_records)

        LOGGER.info(
            f"Processed menstrual cycle day for {day_date} "
            f"({len(tag_records)} tags)."
        )

    def _process_menstrual_cycle_summary(
        self, file_path: Path, session: Session
    ) -> None:
        """
        Process a MENSTRUAL_CYCLE_SUMMARY file from the calendar endpoint.

        Wipes all ``predicted_cycle=True`` rows for the current user before inserting
        the new payload. Real (user-logged) cycles use upsert by ``(user_id,
        start_date)`` because their start date is anchored to an observed event and does
        not drift between extracts. Predictions, by contrast, shift dates as Garmin
        recomputes projections, so wipe-and-replace is the only way to keep the table
        mirroring the current Garmin state without accumulating stale predicted rows.

        :param file_path: Path to the MENSTRUAL_CYCLE_SUMMARY JSON file.
        :param session: SQLAlchemy Session object.
        """
        payload = self._load_json_file(file_path)
        cycle_summaries = payload.get("cycleSummaries") or []

        # Wipe stale predictions before insert so the table reflects Garmin's
        # current projection set rather than the union of every past projection.
        wipe_result = session.execute(
            delete(MenstrualCycleSummary).where(
                and_(
                    MenstrualCycleSummary.user_id == int(self.user_id),
                    MenstrualCycleSummary.predicted_cycle.is_(True),
                )
            )
        )
        wiped_predicted = wipe_result.rowcount or 0

        if not cycle_summaries:
            LOGGER.info(
                f"No cycle summaries in {file_path.name}; "
                f"wiped {wiped_predicted} stale predicted row(s)."
            )
            return

        records: List[MenstrualCycleSummary] = []
        for cycle in cycle_summaries:
            # Defensive: each cycle entry should be a dict. Skip malformed
            # entries (non-dicts) rather than raise on cycle.get(...).
            if not isinstance(cycle, dict):
                LOGGER.warning(
                    f"⚠️ Skipping non-dict cycle summary entry in "
                    f"{file_path.name}: {cycle!r}."
                )
                continue
            start_date_str = cycle.get("startDate")
            if not start_date_str:
                LOGGER.warning(
                    f"⚠️ Skipping cycle summary entry with no startDate in "
                    f"{file_path.name}: {cycle}."
                )
                continue
            records.append(
                MenstrualCycleSummary(
                    user_id=int(self.user_id),
                    start_date=datetime.strptime(start_date_str, "%Y-%m-%d").date(),
                    period_length=cycle.get("periodLength"),
                    # `is True` accepts only the literal bool: a string like
                    # "false" or any non-bool corrupted payload defaults to
                    # False instead of being silently truthy-cast.
                    predicted_cycle=cycle.get("predictedCycle") is True,
                )
            )

        if records:
            upsert_model_instances(
                session=session,
                model_instances=records,
                conflict_columns=["user_id", "start_date"],
                on_conflict_update=True,
            )
            LOGGER.info(
                f"Processed {len(records)} menstrual cycle summary record(s); "
                f"wiped {wiped_predicted} stale predicted row(s) first."
            )

    def _process_personal_records(self, file_path: Path, session: Session):
        """
        Process a PERSONAL_RECORDS file containing personal record achievements.

        Extracts personal record data and upserts them into the `personal_record` table
        with update logic. Manages the `latest` flag by setting previous records to
        `latest`=false when new records with the same `user_id` and `type_id` are
        processed.

        :param file_path: Path to the PERSONAL_RECORDS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        personal_records_data = self._load_json_file(file_path)

        # Collect all existing latest PR records that need to be set to False.
        all_latest_prs = []
        personal_records = []
        skipped_records_count = 0
        for record in personal_records_data if personal_records_data else []:
            type_id = record.pop("typeId")
            activity_id = record.pop("activityId")
            pr_start_time_gmt = record.pop("prStartTimeGmt")
            value = record.pop("value", None)

            # Convert timestamp from milliseconds to datetime.
            timestamp = datetime.fromtimestamp(
                pr_start_time_gmt / 1000, tz=timezone.utc
            )

            # Get label from mapping or set to None if not found.
            label = PR_TYPE_LABELS.get(type_id)

            # Determine if this is a steps-based PR (typeId 12-16).
            # Steps PRs don't belong to activities and should have NULL `activity_id`.
            is_steps_record = type_id in [12, 13, 14, 15, 16]

            if is_steps_record:
                final_activity_id = None
            else:
                # Check if activity exists to avoid FK violations.
                activity_exists = (
                    session.execute(
                        select(Activity).where(Activity.activity_id == activity_id)
                    )
                    .scalars()
                    .first()
                    is not None
                )

                if not activity_exists:
                    skipped_records_count += 1
                    LOGGER.warning(
                        f"⚠️ Skipping personal record for `activity_id` {activity_id} "
                        f"(`type_id`: {type_id}, `label`: {label}). Activity not found."
                        f" This is expected during backfilling when only partial "
                        f"data is processed."
                    )
                    continue

                final_activity_id = activity_id

            # Find all PersonalRecord rows with `latest`=True and same `type_id` for
            # this user.
            latest_prs = (
                session.execute(
                    select(PersonalRecord).where(
                        and_(
                            PersonalRecord.user_id == int(self.user_id),
                            PersonalRecord.type_id == type_id,
                            PersonalRecord.latest,
                        )
                    )
                )
                .scalars()
                .all()
            )

            # Collect existing records to update later.
            all_latest_prs.extend(latest_prs)

            personal_records.append(
                PersonalRecord(
                    user_id=int(self.user_id),
                    activity_id=final_activity_id,
                    timestamp=timestamp,
                    type_id=type_id,
                    label=label,
                    value=value,
                    latest=True,
                )
            )

        # Set `latest`=False for all previous latest personal records.
        if all_latest_prs:
            for record in all_latest_prs:
                record.latest = False
            LOGGER.info(
                f"Setting `latest`=False for {len(all_latest_prs)} "
                f"previous latest personal record(s) for user ID {self.user_id}."
            )
            # Flush session to ensure the latest=False updates are committed
            # before inserting new records with latest=True.
            session.flush()

        # Then bulk insert personal records with update logic.
        if personal_records:
            upsert_model_instances(
                session=session,
                model_instances=personal_records,
                conflict_columns=[
                    "user_id",
                    "type_id",
                    "timestamp",
                ],
                on_conflict_update=True,
            )
            LOGGER.info(
                f"Processed {len(personal_records)} personal records. "
                f"Skipped {skipped_records_count} records with missing activities."
            )
        else:
            if skipped_records_count > 0:
                LOGGER.warning(
                    f"⚠️ No personal records processed. "
                    f"Skipped {skipped_records_count} records with missing activities."
                )
            else:
                LOGGER.warning("⚠️ No personal records data found.")

    @staticmethod
    def _safe_iso_date(value: Any) -> Optional[date]:
        """
        Parse the ``YYYY-MM-DD`` prefix of ``value`` into a date, tolerating bad input.

        :param value: A date-like value (typically a Garmin ``YYYY-MM-DD`` string).
        :return: The parsed date, or ``None`` if ``value`` is falsy or unparseable.
        """
        if not value:
            return None
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    def _process_running_tolerance(self, file_path: Path, session: Session):
        """
        Process a RUNNING_TOLERANCE per-day file into garmin.running_tolerance.

        The file holds a list of daily running-tolerance objects (usually one). Each is
        upserted by (user_id, date). Malformed rows (non-dict, or missing/unparseable
        ``calendarDate``) are skipped with a warning rather than aborting the file, so
        one bad row never loses the good rows in the same window; a malformed
        ``startOfWeek`` / ``endOfWeek`` is stored as NULL rather than dropping the row.

        :param file_path: Path to the RUNNING_TOLERANCE JSON file.
        :param session: Active SQLAlchemy session.
        """
        payload = self._load_json_file(file_path)
        rows = payload if isinstance(payload, list) else []

        records = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_date = self._safe_iso_date(row.get("calendarDate"))
            if row_date is None:
                LOGGER.warning(
                    f"⚠️ Skipping running-tolerance row with missing/unparseable "
                    f"calendarDate in {file_path.name}."
                )
                continue
            records.append(
                RunningTolerance(
                    user_id=int(self.user_id),
                    date=row_date,
                    total_impact_load=row.get("totalImpactLoad"),
                    total_distance=row.get("totalDistance"),
                    tolerance=row.get("tolerance"),
                    start_of_week=self._safe_iso_date(row.get("startOfWeek")),
                    end_of_week=self._safe_iso_date(row.get("endOfWeek")),
                    week_index=row.get("weekIndex"),
                )
            )

        if records:
            upsert_model_instances(
                session=session,
                model_instances=records,
                conflict_columns=["user_id", "date"],
                on_conflict_update=True,
            )

    def _process_race_predictions(self, file_path: Path, session: Session):
        """
        Process a RACE_PREDICTIONS file containing race time predictions.

        Extracts race prediction data and inserts them into the race_predictions table
        with upsert logic. Manages the `latest` flag by setting previous records to
        `latest`=false when new records with the same `user_id` are inserted.

        :param file_path: Path to the RACE_PREDICTIONS JSON file.
        :param session: SQLAlchemy Session object.
        """
        # Load and parse the JSON data.
        race_prediction_data = self._load_json_file(file_path)

        if not race_prediction_data:
            LOGGER.warning("⚠️ No race predictions data found.")
            return
        # Find all race predictions with `latest`=True for this user.
        latest_race_predictions = (
            session.execute(
                select(RacePredictions).where(
                    and_(
                        RacePredictions.user_id == int(self.user_id),
                        RacePredictions.latest,
                    )
                )
            )
            .scalars()
            .all()
        )

        # Extract race time predictions.
        race_prediction = RacePredictions(
            user_id=int(self.user_id),
            date=race_prediction_data.pop("calendarDate"),
            time_5k=race_prediction_data.pop("time5K", None),
            time_10k=race_prediction_data.pop("time10K", None),
            time_half_marathon=race_prediction_data.pop("timeHalfMarathon", None),
            time_marathon=race_prediction_data.pop("timeMarathon", None),
            latest=True,
        )

        # Set `latest`=False for previous latest race predictions.
        if latest_race_predictions:
            for record in latest_race_predictions:
                record.latest = False
            LOGGER.info(
                f"Setting `latest`=False for {len(latest_race_predictions)} previous "
                f"latest race prediction record(s) for user ID {self.user_id}."
            )
            # Flush session to ensure the latest=False updates are committed
            # before inserting the new record with latest=True.
            session.flush()

        # Then use insert-only logic with on conflict do nothing.
        upsert_model_instances(
            session=session,
            model_instances=[race_prediction],
            conflict_columns=["user_id", "date"],
            on_conflict_update=False,
        )

    def _process_fit_file(self, file_path: Path, session: Session):
        """
        Process a FIT file and extract its per-frame metrics.

        Parses the FIT binary using fitdecode and extracts record frames
        (time-series and GPS path), split frames, lap frames, length frames
        (per-length pool swim data), event frames (gear/timer/etc.), and hrv
        frames (beat-to-beat R-R intervals). All of these use delete+insert for
        idempotent reprocessing: existing rows for the activity are deleted
        before inserting fresh data. Time-series, split and lap rows that share a
        primary key are coalesced first (last value wins). FIT `session`-message
        metrics (advanced cycling pedal dynamics, mechanical work, subjective
        effort) are upserted into `supplemental_activity_metric` via
        `_persist_fit_session_metrics`.

        :param file_path: Path to the FIT file.
        :param session: SQLAlchemy Session object.
        """
        # Extract `activity_id` from filename.
        # FIT files have format: {user_id}_ACTIVITY_{activity_id}_{timestamp}.fit
        # Use regex to extract activity_id directly from filename. `+` in the timestamp
        # class keeps legacy pre-fix `+00:00`-offset filenames parseable for recovery.
        pattern = r"^(\d+)_ACTIVITY_(\d+)_([0-9T:+\-Z\.]+)\.fit$"
        match = re.match(pattern, file_path.name)

        if not match:
            raise ValueError(
                f"Cannot extract activity_id from filename: {file_path.name}"
            )

        activity_id = int(match.groups()[1])

        # Skip if the parent activity was deduped (garmin-health-data#67):
        # the activity row was never inserted, so writing child rows
        # referencing it would FK-fail and quarantine the FileSet.
        if activity_id in self._skipped_activity_ids:
            LOGGER.warning(
                f"⚠️ Skipping FIT file for activity {activity_id} in "
                f"{file_path.name}: parent activity was deduped (duplicate "
                f"(user_id, start_ts))."
            )
            return

        # Verify activity exists (FIT file requires a parent activity record).
        existing_activity = (
            session.execute(select(Activity).where(Activity.activity_id == activity_id))
            .scalars()
            .first()
        )

        if not existing_activity:
            raise ValueError(
                f"Activity {activity_id} not found in database. "
                f"FIT file processing requires existing activity record."
            )

        # Initialize metric lists and counters.
        ts_metrics = []
        split_metrics = []
        lap_metrics = []
        length_metrics = []
        event_rows = []
        rr_values: List[float] = []
        split_idx = 0
        lap_idx = 0
        event_idx = 0

        # Collect raw GPS samples for activity_path materialization. One entry per
        # record frame that contains both position_lat and position_long. Stored as
        # (timestamp, lon_semicircles, lat_semicircles) tuples and converted to
        # decimal degrees only when building the final path. Using a list (rather
        # than a dict keyed by timestamp) preserves all points even if multiple
        # record frames share the same timestamp.
        gps_records: List[Tuple[datetime, int, int]] = []

        # Collect FIT `session`-message allowlisted metrics, keyed by metric name.
        # Named `session_fields`, not `session`, so it cannot shadow the SQLAlchemy
        # `session` parameter. Keying by metric name is exact for the common
        # single-session activity. A multi-sport FIT carries one session frame per leg;
        # there the last frame wins, so an additive metric (e.g. total_work) reflects
        # the final leg rather than the summed total across legs.
        session_fields: Dict[str, float] = {}

        with fitdecode.FitReader(file_path) as fit:
            for frame in fit:
                if frame.frame_type == fitdecode.FIT_FRAME_DATA:
                    # Process record frames for time-series data.
                    if frame.name == "record":
                        # Two-pass approach: first find timestamp, then process
                        # all fields.
                        timestamp = None
                        fractional = 0.0

                        # First pass: find timestamp + optional sub-second
                        # offset. FIT's `record.timestamp` is a uint32 second-
                        # resolution field; high-frequency devices (e.g. Fenix
                        # at 2Hz smart-recording) emit a paired
                        # `fractional_timestamp` (range [0, 1) seconds) so we
                        # can recover sub-second precision and avoid UNIQUE-
                        # constraint collisions on
                        # (activity_id, timestamp, name).
                        for field in frame.fields:
                            if field.name == "timestamp" and field.value:
                                timestamp = field.value.replace(tzinfo=timezone.utc)
                            elif (
                                field.name == "fractional_timestamp"
                                and field.value is not None
                            ):
                                fractional = float(field.value)

                        if timestamp is not None and fractional:
                            timestamp = timestamp + timedelta(seconds=fractional)

                        # Second pass: process all fields if timestamp was found.
                        if timestamp is not None:
                            # Per-frame GPS capture so duplicate timestamps across
                            # frames each contribute their own point.
                            frame_lat: Optional[int] = None
                            frame_lon: Optional[int] = None
                            for field in frame.fields:
                                if (
                                    field.name is not None
                                    and field.name != "timestamp"
                                    and "unknown" not in field.name.lower()
                                    and field.value is not None
                                    and isinstance(field.value, (int, float, bool))
                                ):
                                    ts_metrics.append(
                                        ActivityTsMetric(
                                            activity_id=activity_id,
                                            timestamp=timestamp,
                                            name=field.name,
                                            value=float(field.value),
                                            units=field.units if field.units else None,
                                        )
                                    )

                                    # Capture GPS coordinates from this frame.
                                    if field.name == "position_lat":
                                        frame_lat = field.value
                                    elif field.name == "position_long":
                                        frame_lon = field.value

                            # Only record the GPS point if BOTH coordinates are
                            # present in this frame.
                            if frame_lat is not None and frame_lon is not None:
                                gps_records.append((timestamp, frame_lon, frame_lat))

                    # Process split frames.
                    elif frame.name == "split":
                        split_idx += 1
                        split_type_value = None

                        # Extract split_type first.
                        for field in frame.fields:
                            if field.name == "split_type" and field.value is not None:
                                split_type_value = field.value
                                break

                        # Process all fields.
                        for field in frame.fields:
                            if (
                                field.name is not None
                                and "unknown" not in field.name.lower()
                                and field.value is not None
                            ):
                                try:
                                    # Handle split_type as string, others as float.
                                    if field.name == "split_type":
                                        continue  # Already captured above.

                                    # Handle array values with suffix.
                                    if isinstance(field.value, list):
                                        for i, array_val in enumerate(field.value, 1):
                                            if array_val is not None:
                                                split_metrics.append(
                                                    ActivitySplitMetric(
                                                        activity_id=activity_id,
                                                        split_idx=split_idx,
                                                        split_type=split_type_value,
                                                        name=f"{field.name}_{i}",
                                                        value=float(array_val),
                                                        units=(
                                                            field.units
                                                            if field.units
                                                            else None
                                                        ),
                                                    )
                                                )
                                    else:
                                        split_metrics.append(
                                            ActivitySplitMetric(
                                                activity_id=activity_id,
                                                split_idx=split_idx,
                                                split_type=split_type_value,
                                                name=field.name,
                                                value=float(field.value),
                                                units=(
                                                    field.units if field.units else None
                                                ),
                                            )
                                        )
                                except (ValueError, TypeError):
                                    # Skip fields that can't be converted to float.
                                    continue

                    # Process lap frames.
                    elif frame.name == "lap":
                        lap_idx += 1

                        # Process all fields.
                        for field in frame.fields:
                            if (
                                field.name is not None
                                and "unknown" not in field.name.lower()
                                and field.value is not None
                            ):
                                try:
                                    # Handle array values with suffix.
                                    if isinstance(field.value, list):
                                        for i, array_val in enumerate(field.value, 1):
                                            if array_val is not None:
                                                lap_metrics.append(
                                                    ActivityLapMetric(
                                                        activity_id=activity_id,
                                                        lap_idx=lap_idx,
                                                        name=f"{field.name}_{i}",
                                                        value=float(array_val),
                                                        units=(
                                                            field.units
                                                            if field.units
                                                            else None
                                                        ),
                                                    )
                                                )
                                    else:
                                        lap_metrics.append(
                                            ActivityLapMetric(
                                                activity_id=activity_id,
                                                lap_idx=lap_idx,
                                                name=field.name,
                                                value=float(field.value),
                                                units=(
                                                    field.units if field.units else None
                                                ),
                                            )
                                        )
                                except (ValueError, TypeError):
                                    # Skip fields that can't be converted to float.
                                    continue

                    # Process length frames: one per pool length (each
                    # wall-to-wall segment), active (swum) or idle (rest).
                    # Unlike lap/split, length carries categorical fields
                    # (length_type, swim_stroke) and a datetime (start_time)
                    # that the generic name/value pattern cannot hold, so fields
                    # are extracted by name into a typed SwimLength row.
                    elif frame.name == "length":
                        length_idx = None
                        length_type_value = None
                        swim_stroke_value = None
                        start_time_value = None
                        total_timer_time_value = None
                        total_elapsed_time_value = None
                        total_strokes_value = None
                        avg_speed_value = None
                        avg_swimming_cadence_value = None
                        total_calories_value = None

                        for field in frame.fields:
                            if field.name is None or field.value is None:
                                continue
                            try:
                                if field.name == "message_index":
                                    length_idx = int(field.value)
                                elif field.name == "length_type":
                                    length_type_value = str(field.value)
                                elif field.name == "swim_stroke":
                                    swim_stroke_value = str(field.value)
                                elif field.name == "start_time":
                                    start_time_value = field.value.replace(
                                        tzinfo=timezone.utc
                                    )
                                elif field.name == "total_timer_time":
                                    total_timer_time_value = float(field.value)
                                elif field.name == "total_elapsed_time":
                                    total_elapsed_time_value = float(field.value)
                                elif field.name == "total_strokes":
                                    total_strokes_value = int(field.value)
                                elif field.name == "avg_speed":
                                    avg_speed_value = float(field.value)
                                elif field.name == "avg_swimming_cadence":
                                    avg_swimming_cadence_value = float(field.value)
                                elif field.name == "total_calories":
                                    total_calories_value = float(field.value)
                            except (ValueError, TypeError, AttributeError):
                                # Skip fields that can't be converted to the
                                # expected type.
                                continue

                        # message_index is the ordinal PK component alongside
                        # activity_id; skip malformed length frames without it.
                        if length_idx is not None:
                            length_metrics.append(
                                SwimLength(
                                    activity_id=activity_id,
                                    length_idx=length_idx,
                                    length_type=length_type_value,
                                    swim_stroke=swim_stroke_value,
                                    start_time=start_time_value,
                                    total_timer_time=total_timer_time_value,
                                    total_elapsed_time=total_elapsed_time_value,
                                    total_strokes=total_strokes_value,
                                    avg_speed=avg_speed_value,
                                    avg_swimming_cadence=avg_swimming_cadence_value,
                                    total_calories=total_calories_value,
                                )
                            )

                    # Process event frames: capture every FIT `event` message
                    # generically (gear changes, rider position, timer,
                    # recovery_hr, off_course, ...). The common event,
                    # event_type, and timestamp fields stay first-class columns;
                    # every other named field goes into data_json so current and
                    # future event subtypes are captured without schema changes.
                    elif frame.name == "event":
                        event_timestamp = None
                        event_value = None
                        event_type_value = None
                        event_data: Dict[str, Any] = {}

                        for field in frame.fields:
                            # Only a datetime timestamp is usable; a non-datetime
                            # value leaves event_timestamp None so the frame is
                            # skipped below rather than raising on .replace().
                            if field.name == "timestamp" and isinstance(
                                field.value, datetime
                            ):
                                event_timestamp = field.value.replace(
                                    tzinfo=timezone.utc
                                )
                            elif field.name == "event":
                                event_value = field.value
                            elif field.name == "event_type":
                                event_type_value = field.value
                            elif (
                                field.name is not None
                                and "unknown" not in field.name.lower()
                                and field.value is not None
                            ):
                                field_value = field.value
                                # JSON has no datetime type; store any datetime
                                # field as ISO 8601 text.
                                if isinstance(field_value, datetime):
                                    field_value = field_value.isoformat()
                                else:
                                    # Some FIT event fields carry exotic types
                                    # (enums, bytes, ...) or non-finite floats
                                    # (NaN/Infinity) that PostgreSQL's jsonb rejects.
                                    # allow_nan=False makes json.dumps raise on those
                                    # too, so the str() fallback covers them and one
                                    # odd field never aborts the file at bind time.
                                    try:
                                        json.dumps(field_value, allow_nan=False)
                                    except (TypeError, ValueError):
                                        field_value = str(field_value)
                                event_data[field.name] = field_value

                        # Skip frames missing the two NOT NULL columns
                        # (timestamp, event); avoids an insert failure on a
                        # malformed frame.
                        if event_timestamp is not None and event_value is not None:
                            event_rows.append(
                                ActivityEvent(
                                    activity_id=activity_id,
                                    event_idx=event_idx,
                                    timestamp=event_timestamp,
                                    event=str(event_value),
                                    event_type=(
                                        str(event_type_value)
                                        if event_type_value is not None
                                        else None
                                    ),
                                    data_json=event_data if event_data else None,
                                )
                            )
                            event_idx += 1

                    # Process session frames: pull the allowlisted FIT-only
                    # fields (see the module-level constants) into
                    # `session_fields`. Everything else in `session` restates
                    # columns already populated from the Connect API and is
                    # intentionally not collected here.
                    elif frame.name == "session":
                        field_map = {field.name: field.value for field in frame.fields}

                        for metric_name in _FIT_SESSION_SCALAR_METRICS:
                            value = field_map.get(metric_name)
                            # Accept only numeric int/float/bool; skip anything
                            # else so a stray non-numeric field cannot abort the
                            # whole file.
                            if isinstance(value, (int, float, bool)):
                                session_fields[metric_name] = float(value)

                        for metric_name in _FIT_SESSION_POSITION_PAIR_METRICS:
                            pair = field_map.get(metric_name)
                            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                                continue
                            seated, standing = pair
                            if isinstance(seated, (int, float, bool)):
                                session_fields[f"{metric_name}_seated"] = float(seated)
                            if isinstance(standing, (int, float, bool)):
                                session_fields[f"{metric_name}_standing"] = float(
                                    standing
                                )

                    # Process hrv frames: beat-to-beat R-R intervals in seconds.
                    # The `time` field is a tuple of up to 5 R-R intervals,
                    # right-padded with None; null padding is dropped and the
                    # remaining values are appended in recorded order.
                    elif frame.name == "hrv":
                        for field in frame.fields:
                            if field.name == "time" and isinstance(
                                field.value, (tuple, list)
                            ):
                                # Keep only numeric R-R intervals: drop the None
                                # padding and any non-numeric entries, and coerce
                                # to float for JSONB serialization. bool is
                                # excluded since it is a subclass of int.
                                for interval in field.value:
                                    if isinstance(
                                        interval, (int, float)
                                    ) and not isinstance(interval, bool):
                                        rr_values.append(float(interval))

        # Flush session to ensure foreign key relationships are resolved.
        session.flush()

        # Delete existing FIT metric rows for this activity before re-inserting.
        # This handles added/removed laps, splits, or records between reprocesses.
        session.execute(
            delete(ActivityTsMetric)
            .where(ActivityTsMetric.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(ActivitySplitMetric)
            .where(ActivitySplitMetric.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(ActivityLapMetric)
            .where(ActivityLapMetric.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(ActivityPath)
            .where(ActivityPath.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(ActivityHrv)
            .where(ActivityHrv.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(SwimLength)
            .where(SwimLength.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )
        session.execute(
            delete(ActivityEvent)
            .where(ActivityEvent.activity_id == activity_id)
            .execution_options(synchronize_session=False)
        )

        # Bulk insert all metrics.
        if ts_metrics:
            # Belt-and-suspenders: even after fractional_timestamp parsing,
            # some FIT files may emit two record frames with identical
            # (timestamp, name) (devices without fractional_timestamp,
            # corrupted writes, etc.). Coalesce by (timestamp, name)
            # keeping the last seen value so the unique constraint
            # (activity_id, timestamp, name) is never violated.
            ts_metrics = _coalesce_by_key(
                ts_metrics,
                key=lambda m: (m.timestamp, m.name),
                label="time-series",
                key_desc="same timestamp + metric name",
                activity_id=activity_id,
                file_path=file_path,
            )

            session.add_all(ts_metrics)
            LOGGER.info(f"Processed {len(ts_metrics)} time-series records.")
        else:
            LOGGER.warning("⚠️ No time-series data found.")

        existing_activity.ts_data_available = bool(ts_metrics)

        if split_metrics:
            # Coalesce duplicate (split_idx, name) entries: a split message can
            # list the same field twice.
            split_metrics = _coalesce_by_key(
                split_metrics,
                key=lambda m: (m.split_idx, m.name),
                label="split",
                key_desc="same split index + metric name",
                activity_id=activity_id,
                file_path=file_path,
            )
            session.add_all(split_metrics)
            LOGGER.info(f"Processed {len(split_metrics)} split records.")
        else:
            LOGGER.warning("⚠️ No split data found.")

        if lap_metrics:
            # Coalesce duplicate (lap_idx, name) entries: some devices (e.g. the
            # Garmin Cirqa band) write one lap message that lists the same field
            # twice.
            lap_metrics = _coalesce_by_key(
                lap_metrics,
                key=lambda m: (m.lap_idx, m.name),
                label="lap",
                key_desc="same lap index + metric name",
                activity_id=activity_id,
                file_path=file_path,
            )
            session.add_all(lap_metrics)
            LOGGER.info(f"Processed {len(lap_metrics)} lap records.")
        else:
            LOGGER.warning("⚠️ No lap data found.")

        # Non-swim activities legitimately have no length data, so absence is
        # info rather than a warning.
        if length_metrics:
            session.add_all(length_metrics)
            LOGGER.info(f"Processed {len(length_metrics)} swim length records.")
        else:
            LOGGER.info("ℹ️ No swim length data found.")

        if event_rows:
            session.add_all(event_rows)
            LOGGER.info(f"Processed {len(event_rows)} event records.")
        else:
            # Absence of event messages is normal for many activities, so this is
            # info rather than a warning (matching the hrv/swim-length branches).
            LOGGER.info("ℹ️ No event data found.")

        # Build and insert activity GPS path for deck.gl visualization.
        if gps_records:
            # Sort ascending by timestamp so path order matches activity progress.
            # FIT iteration order is not guaranteed monotonic.
            gps_records.sort(key=lambda r: r[0])

            # Convert raw semicircles to decimal degrees and emit deck.gl path layer
            # format: [[lon, lat], [lon, lat], ...]. JSONB column accepts a Python
            # list directly via psycopg2.
            path_coords = [
                [
                    lon_semi * SEMICIRCLES_TO_DEGREES,
                    lat_semi * SEMICIRCLES_TO_DEGREES,
                ]
                for _, lon_semi, lat_semi in gps_records
            ]

            session.add_all(
                [
                    ActivityPath(
                        activity_id=activity_id,
                        path_json=path_coords,
                        point_count=len(path_coords),
                    )
                ]
            )
            LOGGER.info(f"Materialized GPS path with {len(path_coords)} points.")
        else:
            LOGGER.info("ℹ️ No GPS data found, skipping activity_path materialization.")

        # Materialize the beat-to-beat R-R interval series (raw HRV) as one row.
        # Activities recorded without a compatible heart rate source have no hrv
        # frames and get no row; the delete above still clears any stale row.
        if rr_values:
            session.add_all(
                [
                    ActivityHrv(
                        activity_id=activity_id,
                        rr_json=rr_values,
                        interval_count=len(rr_values),
                    )
                ]
            )
            LOGGER.info(f"Processed {len(rr_values)} HRV R-R intervals.")
        else:
            LOGGER.info("ℹ️ No HRV data found, skipping activity_hrv materialization.")

        self._persist_fit_session_metrics(
            activity_id=activity_id,
            session_fields=session_fields,
            session=session,
        )

    def _persist_fit_session_metrics(
        self,
        activity_id: int,
        session_fields: Dict[str, float],
        session: Session,
    ) -> None:
        """
        Upsert FIT `session`-message metrics into supplemental_activity_metric.

        Writes the FIT-only fields collected from the `session` frame(s) by
        `_process_fit_file` (advanced cycling pedal dynamics, mechanical work,
        subjective effort) using the same upsert-by-(activity_id, metric) pattern as the
        Connect API path (`_process_supplemental_metrics`). These metric names are never
        written by that API path, so this upsert can never collide with or overwrite its
        rows.

        Upsert (rather than delete+insert) keeps reprocessing idempotent: the set of
        session fields in a given FIT file is deterministic across reprocesses of that
        file, so re-upserting always writes the same values for the same (activity_id,
        metric) keys.

        :param activity_id: Activity primary key.
        :param session_fields: Metric name to value collected from the FIT `session`
            frame(s). Empty for activities with no session frame or none of the
            allowlisted fields, in which case this is a no-op.
        :param session: SQLAlchemy Session object.
        """
        if not session_fields:
            return

        records = [
            SupplementalActivityMetric(
                activity_id=activity_id,
                metric=metric_name,
                value=value,
            )
            for metric_name, value in session_fields.items()
        ]

        upsert_model_instances(
            session=session,
            model_instances=records,
            conflict_columns=["activity_id", "metric"],
            on_conflict_update=True,
        )
        LOGGER.info(f"Processed {len(records)} FIT session supplemental metrics.")
