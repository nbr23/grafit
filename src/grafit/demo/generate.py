"""Deterministic synthetic Garmin dataset built from data/persona.json + data/routes.json.

Files are written per UTC day, while sleep, activity and the wellness counters follow Los
Angeles local time: like the watch, the counters reset at local midnight, where the
previous day's totals are written.
"""

import json
import random
from datetime import UTC, date, datetime, time, timedelta
from importlib import resources
from pathlib import Path

from fitparse.base import BASE_TYPES

from grafit import plane_spotting
from grafit.demo import activity as activity_writer
from grafit.demo.fitwrite import FitWriter, timestamp_16
from grafit.demo.localtime import to_utc, utc_offset
from grafit.demo.track import Route, distance_m, semicircles
from grafit.schema import SUMMARY_FILE_TYPE

MONITORING_INTERVAL_S = 900
HEART_RATE_INTERVAL_S = 60
MARKER_INTERVAL_S = 3600
STRESS_INTERVAL_S = 180
SPO2_INTERVAL_S = 180
HRV_INTERVAL_S = 300
SKIN_TEMP_INTERVAL_S = 60
WRIST_TEMP_SLOT_S = 1800
WRIST_TEMP_SLOTS = 48
WRIST_TEMP_REWRITTEN_SLOTS = 2
RESPIRATION_ASLEEP_INTERVAL_S = 120
RESPIRATION_AWAKE_INTERVAL_S = 600

# 49/68/69 are undocumented Garmin file types.
FILE_TYPE_MONITOR = "monitoring_b"
FILE_TYPE_SLEEP = 49
FILE_TYPE_HRV = 68
FILE_TYPE_SKIN_TEMP = 69
FILE_TYPE_LOCATIONS = 8
FILE_TYPE_METRICS = 44
FILE_TYPE_SLEEP_DISRUPTION = 79
VO2_MAX_SPORTS = frozenset({"running"})
VO2_MAX_DELAY_S = 10
FIT_WEEK_ORIGIN = date(1990, 1, 1)
RUNNING_LOAD_MIDNIGHT_S = (150, 240)
RUNNING_LOAD_EVENING = (time(17, 30), 150 * 60)
RUNNING_LOAD_EVENING_PROBABILITY = 0.4
RUNNING_TOLERANCE_HEADROOM = 1.1
RUNNING_TOLERANCE_CHRONIC_DAYS = 28
RUNNING_TOLERANCE_TIME_CONSTANT_DAYS = 14
ROTATED_ACTIVITIES = 3
# Far enough back that no running-load write in the window would have counted them.
ROTATED_GAP_DAYS = 14
ROTATED_SEARCH_DAYS = 60

# Byte width of each string sighting field; names and types come from plane_spotting.
_SIGHTING_STRING_SIZES = {0: 9, 1: 8, 2: 12, 3: 8, 8: 12, 9: 32, 10: 32, 11: 32, 12: 24, 16: 4}

# Share of the day's background steps per local hour, midnight first.
# fmt: off
_STEP_PROFILE = (
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.01, 0.07,
    0.08, 0.05, 0.05, 0.05, 0.09, 0.08, 0.05, 0.05,
    0.06, 0.08, 0.07, 0.05, 0.04, 0.03, 0.01, 0.0,
)
# fmt: on

# Deep sleep dominates early cycles, REM the later ones (see _sleep_stages).
_SLEEP_CYCLE = (("light", 34.0), ("deep", 19.0), ("light", 21.0), ("rem", 20.0))
_DISRUPTION = {
    "none": ((6, 30), {"low": 0.9, "medium": 0.1}),
    "low": ((1, 15), {"none": 0.7, "medium": 0.25, "high": 0.05}),
    "medium": ((1, 6), {"low": 0.7, "none": 0.2, "high": 0.1}),
    "high": ((1, 2), {"medium": 0.6, "low": 0.4}),
}
_DISRUPTION_UNSCORED = (2, 4)

_SKIN_TEMP_AWAKE = -4.0
_SKIN_TEMP_ASLEEP_DROP = 1.0
_SKIN_TEMP_SETTLE = timedelta(minutes=45)
_WRIST_TEMP_EXERCISING = -6.0

# The FIT activity_type enum has no hiking.
_MONITORING_ACTIVITY_TYPE = {
    "running": "running",
    "cycling": "cycling",
    "walking": "walking",
    "hiking": "walking",
}

_INTENSITY = {"sedentary": 0, "walking": 3, "running": 6, "cycling": 5}

_WATCH_ORDER_WITHIN_A_SECOND = (
    "totals",
    "stress_level",
    "respiration_rate",
    "spo2_data",
    "marker",
    "heart_rate",
    "counter",
    "monitoring_hr_data",
)


def _load(name):
    return json.loads((resources.files("grafit.demo") / "data" / name).read_text())


def _parse_local_time(text):
    hour, minute = (int(part) for part in text.split(":"))
    return time(hour, minute)


def _lerp(low, high, fraction):
    return low + (high - low) * fraction


def _clamp(value, low, high):
    return max(low, min(value, high))


def _progress(activity, when):
    elapsed = (when - activity["start"]).total_seconds()
    return _clamp(elapsed / activity["expected_duration_s"], 0.0, 1.0)


class DayPlan:
    def __init__(self, generator, day):
        self.day = day
        self.persona = generator.persona
        self.rng = random.Random(f"{generator.seed}:{day.isoformat()}")
        self.start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        self.end = self.start + timedelta(days=1)
        self.local_start = to_utc(datetime.combine(day, time()))
        self.local_end = to_utc(datetime.combine(day + timedelta(days=1), time()))
        self.tz_offset = utc_offset(self.start + timedelta(hours=12))
        self.fitness = generator.fitness_at(day)

        self._plan_sleep()
        self._plan_wellness()
        self.activity = generator.activity_for(day, self)
        self._plan_battery(generator)
        self._plan_stress()
        self.counters = self._plan_counters(
            random.Random(f"{generator.seed}:steps:{day.isoformat()}")
        )

    def _plan_sleep(self):
        daily = self.persona["daily"]
        bedtime = _parse_local_time(daily["bedtime_local"])
        jitter = self.rng.uniform(-1, 1) * daily["bedtime_jitter_minutes"]
        bed_local = datetime.combine(self.day - timedelta(days=1), bedtime) + timedelta(
            minutes=jitter
        )
        self.sleep_start = to_utc(bed_local) + timedelta(minutes=self.rng.uniform(4, 18))
        hours_low, hours_high = daily["sleep_hours"]
        self.sleep_hours = self.rng.uniform(hours_low, hours_high)
        self.sleep_end = self.sleep_start + timedelta(hours=self.sleep_hours)

        self.stages = self._sleep_stages()
        self.stage_minutes = {"awake": 0.0, "light": 0.0, "deep": 0.0, "rem": 0.0}
        for (when, level), (next_when, _) in zip(self.stages, self.stages[1:]):
            self.stage_minutes[level] += (next_when - when).total_seconds() / 60.0
        self.awakenings = sum(1 for _when, level in self.stages[1:-1] if level == "awake")
        self._plan_sleep_scores()

    def _sleep_stages(self):
        stages = [(self.sleep_start, "awake")]
        when = self.sleep_start + timedelta(minutes=self.rng.uniform(6, 14))
        index = 0
        while when < self.sleep_end:
            level, mean_minutes = _SLEEP_CYCLE[index % len(_SLEEP_CYCLE)]
            cycle = index // len(_SLEEP_CYCLE)
            if level == "deep":
                mean_minutes *= max(0.3, 1.25 - 0.3 * cycle)
            elif level == "rem":
                mean_minutes *= min(1.6, 0.6 + 0.3 * cycle)
            index += 1
            stages.append((when, level))
            when += timedelta(minutes=mean_minutes * self.rng.uniform(0.7, 1.35))
            if when < self.sleep_end and self.rng.random() < 0.15:
                stages.append((when, "awake"))
                when += timedelta(minutes=self.rng.uniform(2, 8))
        stages.append((self.sleep_end, "awake"))
        return [(when, level) for when, level in stages if when <= self.sleep_end]

    def _plan_sleep_scores(self):
        asleep = sum(self.stage_minutes[level] for level in ("light", "deep", "rem"))
        duration_score = _clamp(asleep / (8 * 60) * 100, 25, 100)
        deep_score = _clamp(self.stage_minutes["deep"] / max(asleep, 1) / 0.18 * 85, 20, 100)
        rem_score = _clamp(self.stage_minutes["rem"] / max(asleep, 1) / 0.21 * 85, 20, 100)
        awake_score = _clamp(100 - self.stage_minutes["awake"] * 2.2, 20, 100)
        overall = _clamp(
            0.4 * duration_score
            + 0.2 * deep_score
            + 0.2 * rem_score
            + 0.2 * awake_score
            + self.rng.uniform(-6, 6),
            20,
            99,
        )
        self.sleep_scores = {
            "overall_sleep_score": int(overall),
            "sleep_duration_score": int(duration_score),
            "deep_sleep_score": int(deep_score),
            "rem_sleep_score": int(rem_score),
            "light_sleep_score": int(_clamp(duration_score + self.rng.uniform(-8, 8), 20, 100)),
            "awake_time_score": int(awake_score),
            "combined_awake_score": int(_clamp(awake_score + self.rng.uniform(-6, 6), 20, 100)),
            "awakenings_count_score": int(_clamp(100 - self.awakenings * 9, 25, 100)),
            "awakenings_count": self.awakenings,
            "interruptions_score": int(_clamp(100 - self.awakenings * 7, 30, 100)),
            "sleep_quality_score": int(_clamp(overall + self.rng.uniform(-7, 7), 20, 99)),
            "sleep_recovery_score": int(_clamp(overall + self.rng.uniform(-9, 9), 20, 99)),
            "sleep_restlessness_score": int(_clamp(96 - self.awakenings * 4, 45, 99)),
        }

    def _plan_wellness(self):
        physiology = self.persona["physiology"]
        daily = self.persona["daily"]
        resting_low, resting_high = physiology["resting_hr_range"]
        quality = self.sleep_scores["overall_sleep_score"] / 100.0
        self.resting_hr = round(
            _lerp(resting_high, resting_low, self.fitness)
            - 2.0 * (quality - 0.6)
            + self.rng.uniform(-1.5, 1.5)
        )
        hrv_low, hrv_high = physiology["hrv_range"]
        self.hrv = _lerp(hrv_low, hrv_high, _clamp(0.35 + 0.5 * quality + 0.2 * self.fitness, 0, 1))
        self.hrv += self.rng.uniform(-4, 4)
        self.skin_temp_deviation = self.rng.gauss(0.0, 0.22)
        self.sleep_stress = self.rng.uniform(*daily["sleep_stress"])
        self.background_steps = int(
            self.rng.uniform(*daily["background_steps"]) * (0.85 if self.is_weekend else 1.0)
        )
        self.nap = self._plan_nap()

    @property
    def is_weekend(self):
        return self.day.weekday() >= 5

    def _plan_nap(self):
        if self.rng.random() >= self.persona["daily"]["nap_probability"]:
            return None
        start_local = datetime.combine(self.day, time(13, 30)) + timedelta(
            minutes=self.rng.uniform(-60, 150)
        )
        start = to_utc(start_local)
        minutes = self.rng.uniform(18, 65)
        feedback = (
            "long_duration_low_need" if minutes > 45 else "ideal_timing_ideal_duration_low_need"
        )
        return {"start": start, "end": start + timedelta(minutes=minutes), "feedback": feedback}

    def _plan_battery(self, generator):
        self.battery_start = generator.battery_anchor(self.day)
        self.battery_end = generator.battery_anchor(self.day + timedelta(days=1))
        quality = self.sleep_scores["overall_sleep_score"] / 100.0
        charge = _clamp(self.sleep_hours * 7.0 * (0.55 + 0.6 * quality), 18, 65)
        self.battery_at_sleep = _clamp(self.battery_start - 6, 5, 95)
        self.battery_at_wake = _clamp(self.battery_at_sleep + charge, 25, 97)

    def battery(self, when):
        if when <= self.sleep_start:
            fraction = (when - self.start) / max(
                self.sleep_start - self.start, timedelta(seconds=1)
            )
            return _lerp(self.battery_start, self.battery_at_sleep, _clamp(fraction, 0, 1))
        if when <= self.sleep_end:
            fraction = (when - self.sleep_start) / (self.sleep_end - self.sleep_start)
            return _lerp(self.battery_at_wake, self.battery_at_sleep, 1 - fraction)
        fraction = (when - self.sleep_end) / max(self.end - self.sleep_end, timedelta(seconds=1))
        level = _lerp(self.battery_at_wake, self.battery_end, _clamp(fraction, 0, 1))
        if self.activity and when > self.activity["start"]:
            # fades by end of day so the curve still lands on the next day's anchor
            span = max(self.end - self.activity["start"], timedelta(seconds=1))
            remaining = _clamp((self.end - when) / span, 0.0, 1.0)
            level -= min(14.0, self.activity["distance_m"] / 1400.0) * remaining
        return _clamp(level, 5, 100)

    def asleep(self, when):
        return self.sleep_start <= when <= self.sleep_end

    def exercising(self, when):
        activity = self.activity
        if not activity:
            return False
        return (
            activity["start"]
            <= when
            <= activity["start"] + timedelta(seconds=activity["expected_duration_s"] + 600)
        )

    def _plan_stress(self):
        low, high = self.persona["daily"]["sedentary_stress"]
        self.stress = []
        when = self.start
        drift = self.rng.uniform(-6, 6)
        value = self.rng.uniform(low, high)
        while when < self.end:
            if self.exercising(when):
                value = -1
            elif self.asleep(when):
                value = _clamp(self.sleep_stress + self.rng.gauss(0, 4), 3, 45)
            else:
                target = _clamp(
                    _lerp(low, high, self.rng.random()) + drift - 12 * (self.fitness - 0.5),
                    5,
                    95,
                )
                value = target if value < 0 else value + (target - value) * 0.35
            self.stress.append((when, round(value)))
            when += timedelta(seconds=STRESS_INTERVAL_S)

    def _plan_counters(self, rng):
        rows = self._background_counters(rng)
        if self.activity:
            sport_type = _MONITORING_ACTIVITY_TYPE[self.activity["route"].sport]
            if sport_type == "walking":
                self._merge_walk(rows)
            else:
                rows.extend(self._activity_counters(sport_type))
            rows.sort(key=lambda row: row["timestamp"])
        return rows

    def _background_counters(self, rng):
        step_length_m = self.persona["daily"]["step_length_mm"] / 1000.0
        rows = []
        steps = 0.0
        active_seconds = 0.0
        calories = 0.0
        when = self.local_start
        while when < self.local_end:
            local_hour = (when + timedelta(seconds=utc_offset(when))).hour
            share = _STEP_PROFILE[local_hour] * MONITORING_INTERVAL_S / 3600.0
            bucket_steps = self.background_steps * share * rng.uniform(0.6, 1.4)
            steps += bucket_steps
            active_seconds += bucket_steps * 0.75
            calories += bucket_steps * 0.045
            rows.append(
                {
                    "timestamp": when,
                    "activity_type": "walking",
                    "steps": int(steps),
                    "distance": round(steps * step_length_m, 2),
                    "active_time": round(active_seconds, 1),
                    "active_calories": int(calories),
                }
            )
            when += timedelta(seconds=MONITORING_INTERVAL_S)
        return rows

    def _merge_walk(self, rows):
        activity = self.activity
        step_length_m = self.persona["daily"]["step_length_mm"] / 1000.0
        for row in rows:
            progress = _progress(activity, row["timestamp"])
            if progress <= 0:
                continue
            distance = activity["distance_m"] * progress
            row["steps"] += int(distance / step_length_m)
            row["distance"] = round(row["distance"] + distance, 2)
            row["active_time"] = round(
                row["active_time"] + activity["expected_duration_s"] * progress, 1
            )

    def _activity_counters(self, sport_type):
        activity = self.activity
        step_length_m = self.persona["daily"]["step_length_mm"] / 1000.0 * 1.35
        duration = activity["expected_duration_s"]
        rows = []
        elapsed = MONITORING_INTERVAL_S
        while elapsed <= duration + MONITORING_INTERVAL_S:
            fraction = min(elapsed / duration, 1.0)
            distance = activity["distance_m"] * fraction
            row = {
                "timestamp": activity["start"] + timedelta(seconds=min(elapsed, duration)),
                "activity_type": sport_type,
                "distance": round(distance, 2),
                "active_time": round(duration * fraction, 1),
                "active_calories": int(
                    distance
                    / 1000
                    * self.persona["sports"][activity["route"].sport]["calories_per_km"]
                ),
            }
            if sport_type == "running":
                row["steps"] = int(distance / step_length_m)
            else:
                row["cycles"] = int(distance / 4.2)
            rows.append(row)
            elapsed += MONITORING_INTERVAL_S
        return rows

    def totals(self):
        return {row["activity_type"]: row for row in self.counters}


class RunningLoad:
    def __init__(self, first_day, initial_tolerance):
        self.first_day = first_day
        self.initial_tolerance = initial_tolerance
        self.tolerance = float(initial_tolerance)
        self.runs = []
        self.day = None

    def start_day(self, day):
        if self.day is not None:
            gap = self._target() - self.tolerance
            self.tolerance += gap / RUNNING_TOLERANCE_TIME_CONSTANT_DAYS
        self.day = day

    def add_run(self, impact_load, total_distance):
        self.runs.append((self.day, impact_load, int(total_distance)))

    # Days before the window carry the load the initial tolerance was rated for.
    def _target(self):
        first = self.day - timedelta(days=RUNNING_TOLERANCE_CHRONIC_DAYS - 1)
        recorded = sum(load for _day, load, _distance in self._runs_since(first))
        unrecorded_days = max(0, (self.first_day - first).days)
        baseline = self.initial_tolerance / RUNNING_TOLERANCE_HEADROOM / 7
        weekly = (recorded + baseline * unrecorded_days) * 7 / RUNNING_TOLERANCE_CHRONIC_DAYS
        return RUNNING_TOLERANCE_HEADROOM * weekly

    def _runs_since(self, first):
        return [run for run in self.runs if run[0] >= first]

    def messages(self):
        week = self._runs_since(self.day - timedelta(days=self.day.weekday()))
        seven_days = self._runs_since(self.day - timedelta(days=6))
        tolerance = round(self.tolerance)
        return (
            (
                "running_tolerance",
                {
                    "seven_day_distance": sum(distance for _day, _load, distance in seven_days),
                    "running_tolerance": tolerance,
                },
            ),
            (
                "weekly_running_load",
                {
                    "impact_load": sum(load for _day, load, _distance in week),
                    "distance": sum(distance for _day, _load, distance in week),
                    "running_tolerance": tolerance,
                    "week": (self.day - FIT_WEEK_ORIGIN).days // 7,
                },
            ),
        )


class DemoDataGenerator:
    def __init__(self, seed=20260101, end_date=None, days=365, device="device"):
        self.seed = seed
        self.persona = _load("persona.json")
        self.device = self.persona[device]
        self.omits = frozenset(self.device.get("omits", ()))
        self.routes = {spec["name"]: Route(spec) for spec in _load("routes.json")["routes"]}
        self.end_date = end_date or (datetime.now(UTC).date() - timedelta(days=1))
        self.days = days
        self.start_date = self.end_date - timedelta(days=days - 1)
        self.summaries = 0

    def fitness_at(self, day):
        span = max((self.end_date - self.start_date).days, 1)
        return _clamp((day - self.start_date).days / span, 0.0, 1.0)

    def battery_anchor(self, day):
        """Shared by the days on both sides of that midnight, so their curves join."""
        rng = random.Random(f"{self.seed}:battery:{day.isoformat()}")
        return rng.uniform(28, 52)

    def activity_for(self, day, plan):
        if day < self.start_date:
            return None
        return self.scheduled_activity(day, plan)

    def scheduled_activity(self, day, plan):
        rng = random.Random(f"{self.seed}:activity:{day.isoformat()}")
        for slot in self.persona["schedule"].get(str(day.weekday()), []):
            if rng.random() >= slot["probability"]:
                continue
            route = self.routes[slot["route"]]
            start_local = datetime.combine(day, _parse_local_time(slot["start_local"]))
            start_local += timedelta(minutes=rng.uniform(0, slot["jitter_minutes"]))
            km_low, km_high = slot["distance_km"]
            distance = rng.uniform(km_low, km_high) * 1000 * _lerp(0.94, 1.06, plan.fitness)
            profile = self.persona["sports"][route.sport]
            speed = sum(profile["speed_ms"]) / 2
            return {
                "route": route,
                "start": to_utc(start_local),
                "distance_m": distance,
                "expected_duration_s": distance / speed,
                "rng": rng,
            }
        return None

    def one_off_sighting_day(self, sessions):
        """Every dataset gets the one-off sighting, even a window too short for a session."""
        rng = random.Random(f"{self.seed}:one-off-sighting")
        return rng.choice(sessions) if sessions else self.end_date

    def spotting_days(self):
        rng = random.Random(f"{self.seed}:spotting")
        low, high = self.persona["plane_spotting"]["interval_days"]
        day = self.start_date + timedelta(days=rng.randint(0, high))
        days = []
        while day <= self.end_date:
            days.append(day)
            day += timedelta(days=rng.randint(low, high))
        return days

    def writes(self, output):
        return output not in self.omits

    def add_file_id(self, writer, file_type, created):
        device = self.device
        writer.add(
            "file_id",
            type=file_type,
            manufacturer=device["manufacturer"],
            garmin_product=device["garmin_product"],
            serial_number=device["serial_number"],
            time_created=created,
            number=0,
        )
        writer.add("file_creator", software_version=device["software_version"])

    def summary_path(self, dest):
        if not self.writes("activity_summary"):
            return None
        self.summaries += 1
        return dest / "SUMMARY" / f"{self.device['summary_prefix']}{self.summaries:04d}.FIT"

    def write_activity(self, plan, dest, running_load=None):
        paths, session = activity_writer.write(self, plan, dest, self.summary_path(dest))
        if plan.activity["route"].sport not in VO2_MAX_SPORTS:
            return paths
        if running_load is not None and session["impact_load"] is not None:
            running_load.add_run(session["impact_load"], session["total_distance"])
        updated = session["end"] + timedelta(seconds=VO2_MAX_DELAY_S)
        return [*paths, self.write_vo2_max(plan, updated, dest, running_load)]

    def rotated_plans(self):
        plans = []
        newest = self.start_date - timedelta(days=ROTATED_GAP_DAYS)
        for offset in range(ROTATED_SEARCH_DAYS):
            plan = DayPlan(self, newest - timedelta(days=offset))
            plan.activity = self.scheduled_activity(plan.day, plan)
            if plan.activity:
                plans.append(plan)
            if len(plans) == ROTATED_ACTIVITIES:
                break
        return plans[::-1]

    def write_rotated_activities(self, dest):
        written = []
        for plan in self.rotated_plans():
            summary_path = self.summary_path(dest)
            paths, _ = activity_writer.write(self, plan, dest, summary_path, rotated=True)
            written.extend(paths)
        return written

    def write_vo2_max(self, plan, updated, dest, running_load=None):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_METRICS, updated)
        writer.add(
            "max_met_data",
            update_time=updated,
            vo2_max=round(_lerp(*self.persona["physiology"]["vo2_max_range"], plan.fitness)),
            max_met_category="generic",
            calibrated_data=False,
        )
        if running_load is not None:
            _add_running_load(writer, running_load, updated)
        path = dest / "Metrics" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def running_load_writes(self, day):
        rng = random.Random(f"{self.seed}:runload:{day.isoformat()}")
        midnight = to_utc(datetime.combine(day, time()))
        midnight += timedelta(seconds=rng.randint(*RUNNING_LOAD_MIDNIGHT_S))
        if rng.random() >= RUNNING_LOAD_EVENING_PROBABILITY:
            return midnight, None
        start, span_s = RUNNING_LOAD_EVENING
        evening = datetime.combine(day, start) + timedelta(seconds=rng.randint(0, span_s))
        return midnight, to_utc(evening)

    def write_running_load(self, running_load, written, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_METRICS, written)
        _add_running_load(writer, running_load, written)
        local = written + timedelta(seconds=utc_offset(written))
        path = dest / "Metrics" / f"{local:%Y-%m-%d-%H-%M-%S}.fit"
        _write(path, writer)
        return path

    def write_sleep_disruption(self, plan, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_SLEEP_DISRUPTION, plan.sleep_end)
        periods = self._disruption_periods(plan)
        for index, (when, severity) in enumerate(periods):
            writer.add(
                "sleep_disruption_severity_period",
                timestamp=when,
                severity=severity,
                message_index=index,
            )
        writer.add(
            "sleep_disruption_overnight_severity",
            timestamp=plan.sleep_end,
            severity=_overnight_severity(periods, plan.sleep_end),
        )
        path = dest / "SlpDisr" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def _disruption_periods(self, plan):
        rng = random.Random(f"{self.seed}:disruption:{plan.day.isoformat()}")
        periods = [(plan.sleep_start, None)]
        when = plan.sleep_start + timedelta(minutes=5 * rng.randint(*_DISRUPTION_UNSCORED))
        severity = "none"
        while when < plan.sleep_end:
            periods.append((when, severity))
            steps, following = _DISRUPTION[severity]
            when += timedelta(minutes=5 * rng.randint(*steps))
            severity = rng.choices(list(following), weights=list(following.values()))[0]
        periods.append((plan.sleep_end, severity))
        return periods

    def write_monitor(self, previous, plan, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_MONITOR, plan.start)
        writer.add(
            "monitoring_info",
            timestamp=plan.start,
            local_timestamp=plan.start + timedelta(seconds=plan.tz_offset),
            activity_type=["walking", "running"],
            cycles_to_distance=self.persona["daily"]["cycles_to_distance_m"],
            cycles_to_calories=self.persona["daily"]["cycles_to_calories_kcal"],
            resting_metabolic_rate=self.persona["physiology"]["resting_metabolic_rate"],
        )

        messages = sorted(
            self._monitor_messages(previous, plan),
            key=lambda entry: (entry[0], _WATCH_ORDER_WITHIN_A_SECOND.index(entry[1])),
        )
        for _when, _kind, message_name, fields in messages:
            writer.add(message_name, **fields)

        path = dest / "Monitor" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def _monitor_messages(self, previous, plan):
        for row in previous.totals().values():
            yield plan.local_start, "totals", "monitoring", dict(row, timestamp=plan.local_start)

        for when, value in plan.stress:
            stress = {
                "stress_level_time": when,
                "stress_level_value": value,
                "body_battery": round(plan.battery(when)) if self.writes("body_battery") else None,
            }
            yield when, "stress_level", "stress_level", stress

        for when, rate in self._respiration_rows(plan):
            yield when, "respiration_rate", "respiration_rate", {
                "timestamp": when,
                "respiration_rate": rate,
            }

        for when, spo2 in self._spo2_rows(plan):
            yield when, "spo2_data", "spo2_data", spo2

        for when, activity_type in self._marker_rows(plan):
            yield when, "marker", "monitoring", {
                "timestamp": when,
                "current_activity_type_intensity": _type_intensity(activity_type),
            }

        for when, heart_rate in self._heart_rate_rows(plan):
            yield when, "heart_rate", "monitoring", {
                "timestamp_16": timestamp_16(when),
                "heart_rate": heart_rate,
            }

        for row in previous.counters + plan.counters:
            if plan.start <= row["timestamp"] < plan.end:
                yield row["timestamp"], "counter", "monitoring", _counter_fields(row)

        for when, current_day in (
            (plan.sleep_end, plan.resting_hr),
            (plan.end - timedelta(minutes=5), plan.resting_hr + plan.rng.choice([0, 0, 1, 2])),
        ):
            yield when, "monitoring_hr_data", "monitoring_hr_data", {
                "timestamp": when,
                "resting_heart_rate": plan.resting_hr,
                "current_day_resting_heart_rate": current_day,
            }

    def _heart_rate_rows(self, plan):
        exercising_hr = int(self.persona["physiology"]["max_hr"] * 0.78)
        awake_level = plan.resting_hr
        wander = 0.0
        rows = []
        when = plan.start
        while when < plan.end:
            if plan.asleep(when):
                level = plan.resting_hr + 1
            elif plan.exercising(when):
                level = exercising_hr
            else:
                if (when - plan.start).total_seconds() % MONITORING_INTERVAL_S == 0:
                    awake_level = plan.resting_hr + plan.rng.randint(8, 30)
                level = awake_level
            wander = wander * 0.9 + plan.rng.gauss(0.0, 0.7)
            rows.append((when, round(level + wander)))
            when += timedelta(seconds=HEART_RATE_INTERVAL_S)
        return rows

    def _marker_rows(self, plan):
        rows = []
        when = plan.start
        while when < plan.end:
            if plan.exercising(when):
                rows.append((when, _MONITORING_ACTIVITY_TYPE[plan.activity["route"].sport]))
            else:
                rows.append((when, "sedentary"))
            when += timedelta(seconds=MARKER_INTERVAL_S)
        return rows

    def _spo2_rows(self, plan):
        low, high = self.persona["daily"]["spo2_percent"]
        rows = []
        when = plan.sleep_start
        while when < plan.sleep_end:
            spo2 = {
                "timestamp": when,
                "reading_spo2": round(_clamp(plan.rng.gauss(high - 2, 1.8), low, high)),
                "reading_confidence": plan.rng.randint(70, 100),
                "mode": "periodic",
            }
            rows.append((when, spo2))
            when += timedelta(seconds=SPO2_INTERVAL_S)
        return rows

    def _respiration_rows(self, plan):
        awake_low, awake_high = self.persona["daily"]["respiration_awake"]
        asleep_low, asleep_high = self.persona["daily"]["respiration_asleep"]
        rows = []
        when = plan.start
        while when < plan.end:
            if plan.asleep(when):
                rate = plan.rng.uniform(asleep_low, asleep_high)
                step = RESPIRATION_ASLEEP_INTERVAL_S
            else:
                rate = plan.rng.uniform(awake_low, awake_high)
                step = RESPIRATION_AWAKE_INTERVAL_S
            rows.append((when, round(rate, 2)))
            when += timedelta(seconds=step)
        return rows

    def write_sleep(self, plan, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_SLEEP, plan.sleep_end)
        # 74 is Garmin's undocumented sleep-window event
        writer.add("event", timestamp=plan.sleep_start, event=74, event_type="start")
        for when, level in plan.stages:
            writer.add("sleep_level", timestamp=when, sleep_level=level)
        writer.add("event", timestamp=plan.sleep_end, event=74, event_type="stop")

        if self.writes("sleep_assessment"):
            sleep_stress = [value for when, value in plan.stress if plan.asleep(when) and value > 0]
            writer.add(
                "sleep_assessment",
                average_stress_during_sleep=round(
                    sum(sleep_stress) / len(sleep_stress) if sleep_stress else plan.sleep_stress, 2
                ),
                **plan.sleep_scores,
            )

        if plan.nap:
            offset_minutes = plan.tz_offset // 60
            writer.add(
                "nap_event",
                timestamp=plan.nap["end"],
                message_index=0,
                start_time=plan.nap["start"],
                end_time=plan.nap["end"],
                start_timezone_offset=offset_minutes,
                end_timezone_offset=offset_minutes,
                feedback=plan.nap["feedback"],
                source="automatic",
                update_timestamp=plan.nap["end"],
            )

        path = dest / "Sleep" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def write_hrv(self, plan, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_HRV, plan.sleep_end)
        baseline = self.persona["physiology"]["hrv_range"]
        status = (
            "balanced"
            if plan.hrv > _lerp(*baseline, 0.4)
            else "unbalanced" if plan.hrv > _lerp(*baseline, 0.2) else "low"
        )
        writer.add(
            "hrv_status_summary",
            timestamp=plan.sleep_end,
            weekly_average=round(plan.hrv + plan.rng.uniform(-3, 3), 2),
            last_night_average=round(plan.hrv, 2),
            last_night_5_min_high=round(plan.hrv * plan.rng.uniform(1.25, 1.7), 2),
            baseline_low_upper=round(_lerp(*baseline, 0.25), 2),
            baseline_balanced_lower=round(_lerp(*baseline, 0.35), 2),
            baseline_balanced_upper=round(_lerp(*baseline, 0.8), 2),
            status=status,
        )
        when = plan.sleep_start
        while when < plan.sleep_end:
            writer.add(
                "hrv_value",
                timestamp=when,
                value=round(_clamp(plan.rng.gauss(plan.hrv, 9), 12, 180), 2),
            )
            when += timedelta(seconds=HRV_INTERVAL_S)

        path = dest / "HRVStatus" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def write_skin_temp(self, plan, dest):
        writer = FitWriter()
        self.add_file_id(writer, FILE_TYPE_SKIN_TEMP, plan.sleep_end)
        writer.add(
            "skin_temp_overnight",
            timestamp=plan.sleep_end,
            local_timestamp=plan.sleep_end + timedelta(seconds=plan.tz_offset),
            average_deviation=round(plan.skin_temp_deviation, 4),
            average_7_day_deviation=round(plan.skin_temp_deviation * 0.4, 4),
            nightly_value=round(
                self.persona["physiology"]["skin_temp_c"] + plan.skin_temp_deviation, 3
            ),
        )
        for when, deviation in self._skin_temp_samples(plan):
            writer.add("skin_temp_sample", timestamp=when, deviation=deviation)
        path = dest / "SkinTemp" / f"{plan.day.isoformat()}.fit"
        _write(path, writer)
        return path

    def _skin_temp_samples(self, plan):
        rng = random.Random(f"{self.seed}:skintemp:{plan.day.isoformat()}")
        wobble = 0.0
        when = plan.sleep_end - timedelta(days=1)
        while when < plan.sleep_end:
            settled = _clamp((when - plan.sleep_start) / _SKIN_TEMP_SETTLE, 0.0, 1.0)
            wobble = _skin_temp_wobble(rng, wobble, settled)
            yield when, round(_skin_temp_level(plan, settled) + wobble, 4)
            when += timedelta(seconds=SKIN_TEMP_INTERVAL_S)

    def write_wrist_temperature(self, previous, plan, dest):
        last_writes, last_samples = self._wrist_temperature_day(previous)
        writes, samples = self._wrist_temperature_day(plan)
        samples = last_samples + samples
        paths = []
        rewrite = timedelta(seconds=WRIST_TEMP_SLOT_S * (WRIST_TEMP_REWRITTEN_SLOTS - 1))
        last = last_writes[-1]
        for written in writes:
            start = _wrist_temp_slot(last) - rewrite
            temperatures = _wrist_temp_slots(samples, previous.start, start, written)
            writer = FitWriter()
            self.add_file_id(writer, FILE_TYPE_METRICS, written)
            writer.add(
                "wrist_temperature",
                timestamp=written,
                start_time=start,
                temperature=temperatures + [None] * (WRIST_TEMP_SLOTS - len(temperatures)),
            )
            local = written + timedelta(seconds=utc_offset(written))
            path = dest / "Metrics" / f"{local:%Y-%m-%d-%H-%M-%S}.fit"
            _write(path, writer)
            paths.append(path)
            last = written
        return paths

    def _wrist_temperature_day(self, plan):
        rng = random.Random(f"{self.seed}:wristtemp:{plan.day.isoformat()}")
        writes = [
            plan.sleep_start - timedelta(seconds=rng.randint(30 * 60, 90 * 60)),
            plan.sleep_end + timedelta(seconds=rng.randint(10 * 60, 40 * 60)),
            plan.end - timedelta(seconds=rng.randint(20 * 60, 90 * 60)),
        ]
        reference = self.persona["physiology"]["wrist_temp_c"]
        samples = []
        wobble = 0.0
        when = plan.start
        while when < plan.end:
            asleep_for = min(when - plan.sleep_start, plan.sleep_end + _SKIN_TEMP_SETTLE - when)
            settled = _clamp(asleep_for / _SKIN_TEMP_SETTLE, 0.0, 1.0)
            wobble = _skin_temp_wobble(rng, wobble, settled)
            if plan.exercising(when):
                level = _WRIST_TEMP_EXERCISING
            else:
                level = _skin_temp_level(plan, settled)
            samples.append(reference + level + wobble)
            when += timedelta(seconds=SKIN_TEMP_INTERVAL_S)
        return writes, samples

    def write_locations(self, dest):
        """The device names a saved location after the local time it was saved."""
        writer = FitWriter()
        created = to_utc(datetime.combine(self.end_date, time(9, 12)))
        self.add_file_id(writer, FILE_TYPE_LOCATIONS, created)
        rng = random.Random(f"{self.seed}:locations")
        for index, location in enumerate(self.persona["saved_locations"]):
            saved = to_utc(
                datetime.combine(self.start_date, time(9, 0))
                + timedelta(days=rng.randint(0, max(self.days - 1, 1)), minutes=rng.randint(0, 600))
            )
            local = saved + timedelta(seconds=utc_offset(saved))
            writer.add(
                "location",
                position_lat=semicircles(location["lat"]),
                position_long=semicircles(location["lon"]),
                name=f"{local.day} {local:%b} {local.hour}:{local:%M}",
                message_index=index,
            )
        path = dest / "Location" / "Lctns.fit"
        _write(path, writer)
        return path

    def write_plane_spotting(self, day, dest, one_off=None):
        spotting = self.persona["plane_spotting"]
        rng = random.Random(f"{self.seed}:spotting:{day.isoformat()}")
        opens_at, closes_at = (_parse_local_time(t) for t in spotting["start_local_window"])
        minutes = rng.uniform(0, (closes_at.hour - opens_at.hour) * 60 + closes_at.minute)
        start_local = datetime.combine(day, opens_at) + timedelta(minutes=minutes)
        start = to_utc(start_local)
        tz_offset = utc_offset(start)
        vantage = rng.choice(spotting["vantage_points"])

        count = rng.randint(*spotting["sightings"])
        sightings = []
        when = start + timedelta(seconds=rng.randint(20, 90))
        catalog = list(rng.sample(spotting["aircraft"], min(count, len(spotting["aircraft"]))))
        if one_off:
            catalog.append(one_off)
        for aircraft in catalog:
            sightings.append(self._sighting(rng, aircraft, when, spotting, vantage))
            when += timedelta(seconds=rng.randint(40, 220))
        end = when + timedelta(seconds=rng.randint(20, 90))

        writer = FitWriter()
        self.add_file_id(writer, "activity", start)
        session = {
            "timestamp": start,
            "start_time": start,
            "sport": "generic",
            "sub_sport": "generic",
            "sport_profile_name": plane_spotting.SPORT_PROFILE_NAME,
            "total_elapsed_time": (end - start).total_seconds(),
            "total_timer_time": (end - start).total_seconds(),
            "num_laps": len(sightings) + 1,
            "first_lap_index": 0,
            "trigger": "activity_end",
            "start_position_lat": semicircles(vantage["lat"]),
            "start_position_long": semicircles(vantage["lon"]),
        }
        writer.add("session", **session)

        for index, sighting in enumerate(sightings):
            self._write_sighting_lap(writer, sighting, index, "manual")
        # the logger closes with an auto lap duplicating the last sighting
        self._write_sighting_lap(writer, sightings[-1], len(sightings), "session_end", end)

        activity = {
            "timestamp": end,
            "local_timestamp": end + timedelta(seconds=tz_offset),
            "total_timer_time": (end - start).total_seconds(),
            "num_sessions": 1,
            "type": "manual",
            "event": "activity",
            "event_type": "stop",
        }
        writer.add("activity", **activity)

        path = dest / "Activity" / f"{start_local:%Y-%m-%d-%H-%M-%S}.fit"
        _write(path, writer)
        return [path, *self.write_plane_spotting_summary(dest, session, activity)]

    def write_plane_spotting_summary(self, dest, session, activity):
        summary_path = self.summary_path(dest)
        if summary_path is None:
            return []
        writer = FitWriter()
        self.add_file_id(writer, SUMMARY_FILE_TYPE, session["start_time"])
        writer.add("session", **session)
        writer.add("activity", **activity)
        _write(summary_path, writer)
        return [summary_path]

    def _sighting(self, rng, template, when, spotting, vantage):
        aircraft = _airframe(rng, template)
        observer_lat = vantage["lat"] + rng.gauss(0, 0.0012)
        observer_lon = vantage["lon"] + rng.gauss(0, 0.0012)
        corridor = _corridor(rng, spotting, aircraft)
        lat = rng.uniform(*corridor["lat"])
        lon = rng.uniform(*corridor["lon"])
        if "glide_slope_m_per_km" in corridor:
            threshold = spotting["runway_threshold"]
            to_threshold_km = distance_m(lat, lon, threshold["lat"], threshold["lon"]) / 1000.0
            altitude = corridor["glide_slope_m_per_km"] * to_threshold_km
        else:
            altitude = rng.uniform(
                *(_AIRCRAFT_ALTITUDE_M.get(aircraft["category"]) or corridor["altitude_m"])
            )
        # 0.0 is the recorder's "unknown" sentinel
        no_fix = rng.random() < 0.1
        no_adsb_position = rng.random() < 0.08
        speed = _AIRCRAFT_SPEED_MS.get(aircraft["category"]) or corridor["speed_ms"]
        speed = rng.uniform(*speed)
        vertical_rate = rng.uniform(*corridor["vertical_rate_ms"])
        track = rng.randint(*corridor["track_deg"])
        return {
            "aircraft": aircraft,
            "timestamp": when,
            "user_lat": 0.0 if no_fix else observer_lat,
            "user_lon": 0.0 if no_fix else observer_lon,
            "aircraft_lat": 0.0 if no_adsb_position else lat,
            "aircraft_lon": 0.0 if no_adsb_position else lon,
            "distance": (
                0.0
                if (no_fix or no_adsb_position)
                else round(distance_m(observer_lat, observer_lon, lat, lon) / 1000.0, 3)
            ),
            "altitude": round(altitude, 1),
            "telemetry": f"{speed:.1f}/{track}/{vertical_rate:.1f}/{rng.randint(1000, 7777)}",
        }

    def _write_sighting_lap(self, writer, sighting, message_index, trigger, timestamp=None):
        aircraft = sighting["aircraft"]
        values = {
            "callsign": aircraft["callsign"],
            "icao24": aircraft["icao24"],
            "registration": aircraft["registration"],
            "type": aircraft["type"],
            "user_lat": sighting["user_lat"],
            "user_lon": sighting["user_lon"],
            "distance": sighting["distance"],
            "altitude": sighting["altitude"],
            "route": aircraft["route"] or "",
            "operator": aircraft["operator"] or "",
            "description": aircraft["description"],
            "owner_country": aircraft["owner_country"],
            "telemetry": sighting["telemetry"],
            "aircraft_lat": sighting["aircraft_lat"],
            "aircraft_lon": sighting["aircraft_lon"],
            "category": aircraft["category"],
        }
        when = timestamp or sighting["timestamp"]
        writer.add(
            "lap",
            timestamp=when,
            start_time=when,
            message_index=message_index,
            lap_trigger=trigger,
            _dev=_dev_fields(values),
        )

    def generate(self, dest):
        dest = Path(dest)
        written = []
        spotting, one_off_day = set(), None
        if self.writes("plane_spotting"):
            sessions = self.spotting_days()
            one_off_day = self.one_off_sighting_day(sessions)
            spotting = set(sessions) | {one_off_day}
        running_load = None
        if self.writes("running_load"):
            initial = self.persona["physiology"]["running_tolerance"]
            running_load = RunningLoad(self.start_date, initial)
        if self.writes("activity_summary"):
            written.extend(self.write_rotated_activities(dest))
        previous = DayPlan(self, self.start_date - timedelta(days=1))
        for offset in range(self.days):
            day = self.start_date + timedelta(days=offset)
            plan = DayPlan(self, day)
            evening = None
            if running_load is not None:
                running_load.start_day(day)
                midnight, evening = self.running_load_writes(day)
                written.append(self.write_running_load(running_load, midnight, dest))
            written.append(self.write_sleep(plan, dest))
            written.append(self.write_monitor(previous, plan, dest))
            if self.writes("hrv_status"):
                written.append(self.write_hrv(plan, dest))
            if self.writes("skin_temp"):
                written.append(self.write_skin_temp(plan, dest))
            if self.writes("sleep_disruption"):
                written.append(self.write_sleep_disruption(plan, dest))
            if self.writes("wrist_temperature"):
                written.extend(self.write_wrist_temperature(previous, plan, dest))
            if plan.activity:
                written.extend(self.write_activity(plan, dest, running_load))
            if evening:
                written.append(self.write_running_load(running_load, evening, dest))
            if day in spotting:
                one_off = (
                    self.persona["plane_spotting"]["always_sighted"] if day == one_off_day else None
                )
                written.extend(self.write_plane_spotting(day, dest, one_off=one_off))
            previous = plan
        if self.writes("locations"):
            written.append(self.write_locations(dest))
        return written


# Light aircraft and helicopters don't fly the airline approach.
_TRANSIT_ONLY_CATEGORIES = frozenset({"A1", "A7", "B1", "B4"})
_AIRCRAFT_SPEED_MS = {"A1": (35, 62), "A7": (25, 58)}
_AIRCRAFT_ALTITUDE_M = {"A1": (300, 2200), "A7": (120, 900)}


def _corridor(rng, spotting, aircraft):
    corridors = spotting["corridors"]
    name = aircraft.get("corridor")
    if name is None and aircraft["category"] in _TRANSIT_ONLY_CATEGORIES:
        name = "transit"
    if name:
        return next(c for c in corridors if c["name"] == name)
    return rng.choices(corridors, weights=[c["weight"] for c in corridors])[0]


_TAIL_ALPHABET = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _bump_tail(registration, step):
    last = registration[-1].upper()
    if last not in _TAIL_ALPHABET:
        return registration
    index = _TAIL_ALPHABET.index(last)
    if last.isdigit():
        shifted = _TAIL_ALPHABET[(index + step) % 10]
    else:
        letters = _TAIL_ALPHABET[10:]
        shifted = letters[(letters.index(last) + step) % len(letters)]
    return registration[:-1] + shifted


def _airframe(rng, template):
    """One aircraft of the template's fleet, so a year of spotting shows far more
    airframes than the catalog has entries."""
    if template.get("unique"):
        return dict(template)
    step = rng.randint(0, 7)
    registration = _bump_tail(template["registration"], step)
    aircraft = dict(template)
    aircraft["registration"] = registration
    aircraft["icao24"] = f"{int(template['icao24'], 16) + step:06x}"
    aircraft["callsign"] = (
        f"{template['callsign'][:3]}{rng.randint(1, 1899):04d}"
        if template["operator"]
        else registration
    )
    return aircraft


def _skin_temp_level(plan, settled):
    asleep = plan.skin_temp_deviation - _SKIN_TEMP_ASLEEP_DROP
    return _lerp(_SKIN_TEMP_AWAKE, asleep, settled)


def _skin_temp_wobble(rng, wobble, settled):
    spread = _lerp(1.2, 0.25, settled)
    return wobble + (-0.08 * wobble + rng.gauss(0.0, spread * 0.4))


def _wrist_temp_slot(when):
    epoch = int(when.timestamp())
    return datetime.fromtimestamp(epoch - epoch % WRIST_TEMP_SLOT_S, UTC)


def _wrist_temp_slots(samples, origin, start, written):
    slots = []
    slot = start
    while slot < written:
        until = min(slot + timedelta(seconds=WRIST_TEMP_SLOT_S), written)
        first = int((slot - origin).total_seconds()) // SKIN_TEMP_INTERVAL_S
        last = -(-int((until - origin).total_seconds()) // SKIN_TEMP_INTERVAL_S)
        values = samples[first:last]
        slots.append(round(sum(values) / len(values), 3))
        slot += timedelta(seconds=WRIST_TEMP_SLOT_S)
    return slots


def _type_intensity(activity_type):
    return {"activity_type": activity_type, "intensity": _INTENSITY[activity_type]}


def _counter_fields(row):
    fields = {
        "timestamp_16": timestamp_16(row["timestamp"]),
        "current_activity_type_intensity": _type_intensity(row["activity_type"]),
        "active_time": row["active_time"],
        "active_calories": row["active_calories"],
    }
    for counter in ("steps", "cycles"):
        if counter in row:
            fields[counter] = row[counter]
    return fields


def _dev_fields(values):
    fields = []
    for def_num, (name, base_type_id) in sorted(plane_spotting.DEV_PROFILE.items()):
        if name == plane_spotting.HEARTBEAT_FIELD:
            continue
        fields.append(
            (
                def_num,
                BASE_TYPES[base_type_id].name,
                _SIGHTING_STRING_SIZES.get(def_num),
                values[name],
            )
        )
    return fields


def _overnight_severity(periods, wake):
    minutes = {}
    for (when, severity), (until, _) in zip(periods, periods[1:] + [(wake, None)]):
        if severity is not None:
            minutes[severity] = minutes.get(severity, 0.0) + (until - when).total_seconds() / 60
    scored = sum(minutes.values()) or 1.0
    if (minutes.get("medium", 0.0) + minutes.get("high", 0.0)) / scored > 0.25:
        return "medium"
    if sum(value for key, value in minutes.items() if key != "none") / scored > 0.35:
        return "low"
    return "none"


def _add_running_load(writer, running_load, written):
    for message, fields in running_load.messages():
        writer.add(message, timestamp=written, **fields)


def _write(path, writer):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(writer.build())


def generate(dest, *, days=365, end_date=None, seed=20260101, device="device"):
    """Write the FIT tree to `dest` and return the paths written."""
    return DemoDataGenerator(seed=seed, end_date=end_date, days=days, device=device).generate(dest)
