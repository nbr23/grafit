"""Activity FIT file writer: every `session` / `lap` / `time_in_zone` aggregate is
derived from the generated `record` stream, so they agree with the points."""

from bisect import bisect_right
from datetime import timedelta

from grafit.demo import track
from grafit.demo import weather as demo_weather
from grafit.demo.fitwrite import FitWriter
from grafit.schema import SUMMARY_FILE_TYPE

RECORD_INTERVAL_S = 2
LAP_DISTANCE_M = {"cycling": 5000.0}
DEFAULT_LAP_DISTANCE_M = 1000.0
PERFORMANCE_CONDITION_AFTER_S = 6 * 60
RUN_WALK_STAND_SPORTS = frozenset({"running"})
STAND_BELOW_MS = 0.5
WALK_BELOW_MS = 1.9
IMPACT_LOAD_SPORTS = frozenset({"running"})
IMPACT_RATE_FLOOR = 50.0
IMPACT_GRADE_WINDOW_S = 60
IMPACT_GRADE_MIN_SPAN_M = 20.0
IMPACT_STEEPEST_DESCENT = -4.0


def _mean(values):
    return sum(values) / len(values) if values else None


def _stamina(samples, interval_s, max_hr, fitness):
    potential = 92.0 + 8.0 * fitness
    fatigue = load = 0.0
    rows = []
    for sample in samples:
        effort = sample["heart_rate"] / max_hr
        load += max(effort - 0.6, 0.0) * interval_s
        fatigue = min(max(fatigue + (effort - 0.78) * interval_s * 0.4, 0.0), 25.0)
        reserve = max(potential - load * 0.04, 0.0)
        condition = None
        if sample["elapsed"] >= PERFORMANCE_CONDITION_AFTER_S:
            condition = round(-3.0 + 7.0 * fitness - load / 900.0)
        rows.append(
            {
                "stamina_potential": round(reserve),
                "stamina": round(max(reserve - fatigue, 0.0)),
                "performance_condition": condition,
            }
        )
    return rows


def _climb(elevations, window=9, threshold=3.0):
    """Smoothed and thresholded, the way a barometric altimeter reports it: summing every
    rise in a sampled elevation profile turns terrain noise into hundreds of false metres."""
    smoothed = [
        sum(elevations[max(i - window, 0) : i + window + 1])
        / len(elevations[max(i - window, 0) : i + window + 1])
        for i in range(len(elevations))
    ]
    ascent = descent = 0.0
    reference = smoothed[0]
    for elevation in smoothed[1:]:
        delta = elevation - reference
        if delta > threshold:
            ascent += delta
            reference = elevation
        elif delta < -threshold:
            descent -= delta
            reference = elevation
    return ascent, descent


def _zone_index(boundaries, heart_rate):
    return bisect_right(boundaries, heart_rate - 1)


def _summarize(samples, interval_s):
    heart_rates = [s["heart_rate"] for s in samples]
    speeds = [s["speed"] for s in samples]
    cadences = [s["cadence"] for s in samples]
    powers = [s["power"] for s in samples if "power" in s]
    elevations = [s["elevation"] for s in samples]
    ascent, descent = _climb(elevations)

    return {
        "avg_heart_rate": round(_mean(heart_rates)),
        "max_heart_rate": max(heart_rates),
        "min_heart_rate": min(heart_rates),
        "enhanced_avg_speed": round(_mean(speeds), 3),
        "enhanced_max_speed": round(max(speeds), 3),
        "avg_cadence": round(_mean(cadences)),
        "max_cadence": round(max(cadences)),
        "avg_power": round(_mean(powers)) if powers else None,
        "max_power": max(powers) if powers else None,
        "total_ascent": round(ascent),
        "total_descent": round(descent),
        "enhanced_avg_altitude": round(_mean(elevations), 2),
        "enhanced_max_altitude": round(max(elevations), 2),
        "enhanced_min_altitude": round(min(elevations), 2),
        "avg_temperature": round(_mean([s["temperature"] for s in samples])),
        "max_temperature": max(s["temperature"] for s in samples),
        "total_elapsed_time": len(samples) * interval_s,
    }


def _lap_rows(samples, start, interval_s, split_m):
    laps = []
    current = []
    split_end = split_m
    for sample in samples:
        current.append(sample)
        if sample["distance"] >= split_end:
            laps.append(current)
            current = [sample]
            split_end += split_m
    if len(current) > 1:
        laps.append(current)

    rows = []
    for index, group in enumerate(laps):
        first, last = group[0], group[-1]
        summary = _summarize(group, interval_s)
        rows.append(
            {
                "message_index": index,
                "start_time": start + timedelta(seconds=first["elapsed"]),
                "timestamp": start + timedelta(seconds=last["elapsed"] + interval_s),
                "total_distance": round(last["distance"] - first["distance"], 2),
                "total_elapsed_time": last["elapsed"] - first["elapsed"] + interval_s,
                "total_timer_time": last["elapsed"] - first["elapsed"] + interval_s,
                "start_position_lat": track.semicircles(first["lat"]),
                "start_position_long": track.semicircles(first["lon"]),
                "end_position_lat": track.semicircles(last["lat"]),
                "end_position_long": track.semicircles(last["lon"]),
                "lap_trigger": "distance" if index < len(laps) - 1 else "session_end",
                "avg_heart_rate": summary["avg_heart_rate"],
                "max_heart_rate": summary["max_heart_rate"],
                "avg_cadence": summary["avg_cadence"],
                "enhanced_avg_speed": summary["enhanced_avg_speed"],
                "enhanced_max_speed": summary["enhanced_max_speed"],
                "total_ascent": summary["total_ascent"],
                "total_descent": summary["total_descent"],
                "avg_power": summary["avg_power"],
                "max_power": summary["max_power"],
            }
        )
    return rows


def _impact_rate(speed, grade):
    descent_grade = max(grade, IMPACT_STEEPEST_DESCENT)
    return max(IMPACT_RATE_FLOOR, 80.0 * speed - 183.0 - 7.0 * descent_grade)


def _impact_load(samples):
    load = 0.5 * samples[-1]["distance"]
    origin = 0
    previous = 0.0
    for sample in samples:
        while sample["elapsed"] - samples[origin]["elapsed"] > IMPACT_GRADE_WINDOW_S:
            origin += 1
        span = sample["distance"] - samples[origin]["distance"]
        rise = sample["altitude"] - samples[origin]["altitude"]
        grade = rise / span * 100.0 if span >= IMPACT_GRADE_MIN_SPAN_M else 0.0
        load += _impact_rate(sample["speed"], grade) / 100.0 * (sample["distance"] - previous)
        previous = sample["distance"]
    return round(load)


def _gait(speed):
    if speed < STAND_BELOW_MS:
        return "rwd_stand"
    if speed < WALK_BELOW_MS:
        return "rwd_walk"
    return "rwd_run"


def _split_summary_row(split_type, groups, interval_s):
    samples = [sample for group in groups for sample in group]
    timer = len(samples) * interval_s
    distance = sum(sample["step"] for sample in samples)
    heart_rates = [sample["heart_rate"] for sample in samples]
    return {
        "split_type": split_type,
        "num_splits": len(groups),
        "total_timer_time": timer,
        "total_distance": round(distance, 2),
        "avg_speed": round(distance / timer, 3),
        "max_speed": round(max(sample["speed"] for sample in samples), 3),
        "avg_heart_rate": round(_mean(heart_rates)),
        "max_heart_rate": max(heart_rates),
    }


def _split_summary_rows(samples, interval_s):
    previous = 0.0
    stepped = []
    for sample in samples:
        stepped.append({**sample, "step": sample["distance"] - previous})
        previous = sample["distance"]
    runs = []
    for sample in stepped:
        gait = _gait(sample["speed"])
        if runs and runs[-1][0] == gait:
            runs[-1][1].append(sample)
        else:
            runs.append((gait, [sample]))
    rows = [_split_summary_row("interval_active", [stepped], interval_s)]
    for split_type in ("rwd_run", "rwd_walk", "rwd_stand"):
        groups = [group for gait, group in runs if gait == split_type]
        if groups:
            rows.append(_split_summary_row(split_type, groups, interval_s))
    return rows


def _add(writers, message_name, **values):
    for writer in writers:
        writer.add(message_name, **values)


def write(generator, plan, dest, summary_path, rotated=False):
    activity = plan.activity
    route = activity["route"]
    persona = generator.persona
    profile = persona["sports"][route.sport]
    physiology = persona["physiology"]
    interval_s = RECORD_INTERVAL_S
    start = activity["start"]

    samples = track.synthesize(
        route,
        activity["distance_m"],
        profile,
        activity["rng"],
        interval_s=interval_s,
        max_hr=physiology["max_hr"],
        air_temp_c=demo_weather.temperature_c(start, plan.tz_offset),
    )
    summary = _summarize(samples, interval_s)
    end = start + timedelta(seconds=summary["total_elapsed_time"])
    total_distance = samples[-1]["distance"]
    distance_km = total_distance / 1000.0

    writer = FitWriter()
    generator.add_file_id(writer, "activity", start)
    writer.add("event", timestamp=start, event="timer", event_type="start")
    summary_writer = FitWriter()
    generator.add_file_id(summary_writer, SUMMARY_FILE_TYPE, start)
    both = (writer, summary_writer)

    readiness = _stamina(samples, interval_s, physiology["max_hr"], plan.fitness)
    wellness = generator.writes("record_wellness")
    for sample, ready in zip(samples, readiness, strict=True):
        cadence = int(sample["cadence"])
        when = start + timedelta(seconds=sample["elapsed"])
        writer.add(
            "record",
            timestamp=when,
            position_lat=track.semicircles(sample["lat"]),
            position_long=track.semicircles(sample["lon"]),
            altitude=round(sample["altitude"], 2),
            distance=round(sample["distance"], 2),
            enhanced_speed=round(sample["speed"], 3),
            heart_rate=sample["heart_rate"],
            cadence=cadence,
            fractional_cadence=round((sample["cadence"] - cadence) * 2) / 2,
            power=sample.get("power"),
            step_length=round(sample["step_length"], 1) if "step_length" in sample else None,
            grade=round(sample["grade"], 2),
            temperature=sample["temperature"],
            **(
                dict(
                    wrist_heart_rate=sample["heart_rate"],
                    body_battery=round(plan.battery(when)),
                    **ready,
                )
                if wellness
                else {}
            ),
        )

    laps = _lap_rows(
        samples, start, interval_s, LAP_DISTANCE_M.get(route.sport, DEFAULT_LAP_DISTANCE_M)
    )
    for lap in laps:
        _add(both, "lap", **lap)

    writer.add("event", timestamp=end, event="timer", event_type="stop_all")

    impact_load = (
        _impact_load(samples)
        if route.sport in IMPACT_LOAD_SPORTS and generator.writes("impact_load")
        else None
    )
    hr_fraction = summary["avg_heart_rate"] / physiology["max_hr"]
    duration_h = summary["total_elapsed_time"] / 3600.0
    _add(
        both,
        "session",
        timestamp=end,
        start_time=start,
        sport=route.sport,
        sub_sport=route.sub_sport,
        sport_profile_name=route.name,
        message_index=0,
        trigger="activity_end",
        first_lap_index=0,
        num_laps=len(laps),
        start_position_lat=track.semicircles(samples[0]["lat"]),
        start_position_long=track.semicircles(samples[0]["lon"]),
        end_position_lat=track.semicircles(samples[-1]["lat"]),
        end_position_long=track.semicircles(samples[-1]["lon"]),
        nec_lat=track.semicircles(max(s["lat"] for s in samples)),
        nec_long=track.semicircles(max(s["lon"] for s in samples)),
        swc_lat=track.semicircles(min(s["lat"] for s in samples)),
        swc_long=track.semicircles(min(s["lon"] for s in samples)),
        total_distance=round(total_distance, 2),
        total_timer_time=summary["total_elapsed_time"],
        total_calories=round(distance_km * profile["calories_per_km"]),
        total_training_effect=round(min(5.0, 0.6 + duration_h * hr_fraction * 3.0), 1),
        total_anaerobic_training_effect=round(
            min(5.0, max(0.0, (hr_fraction - 0.75) * 9.0 * duration_h)), 1
        ),
        avg_step_length=(
            round(_mean([s["step_length"] for s in samples]), 1)
            if "step_length" in samples[0]
            else None
        ),
        avg_grade=round(_mean([s["grade"] for s in samples]), 2),
        impact_load=impact_load,
        **summary,
    )

    boundaries = physiology["hr_zone_boundaries"]
    zones = [0.0] * (len(boundaries) + 1)
    for sample in samples:
        zones[_zone_index(boundaries, sample["heart_rate"])] += interval_s
    _add(
        both,
        "time_in_zone",
        timestamp=end,
        reference_mesg="session",
        reference_index=0,
        time_in_hr_zone=zones,
        hr_zone_high_boundary=boundaries,
        hr_calc_type="percent_max_hr",
        max_heart_rate=physiology["max_hr"],
        resting_heart_rate=plan.resting_hr,
        threshold_heart_rate=physiology["lactate_threshold_hr"],
    )

    if route.sport in RUN_WALK_STAND_SPORTS:
        for index, row in enumerate(_split_summary_rows(samples, interval_s)):
            _add(both, "split_summary", timestamp=end, start_time=start, message_index=index, **row)

    _add(
        both,
        "activity",
        timestamp=end,
        local_timestamp=end + timedelta(seconds=plan.tz_offset),
        total_timer_time=summary["total_elapsed_time"],
        num_sessions=1,
        type="manual",
        event="activity",
        event_type="stop",
    )

    written = [(summary_path, summary_writer)] if summary_path else []
    if not rotated:
        start_local = start + timedelta(seconds=plan.tz_offset)
        written.insert(0, (dest / "Activity" / f"{start_local:%Y-%m-%d-%H-%M-%S}.fit", writer))
    for path, built in written:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(built.build())
    return [path for path, _ in written], {
        "end": end,
        "impact_load": impact_load,
        "total_distance": round(total_distance, 2),
    }
