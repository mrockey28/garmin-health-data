-- Analysis views for read-only access by humans and AI assistants.
-- These are created as TEMP views on each read-only connection, so the
-- database file itself is never modified.
-- All timestamps in the base tables are UTC. Local dates are derived from the
-- timezone offset of the sleep record for the same day, falling back to the
-- most recent known offset.

-- Timezone offset (hours) per calendar date, from sleep records.
CREATE TEMP VIEW IF NOT EXISTS v_day_tz AS
SELECT
    calendar_date AS day
    , MAX(timezone_offset_hours) AS tz_offset_hours
FROM sleep
GROUP BY calendar_date;

-- One row per activity with human-friendly units and local start time.
CREATE TEMP VIEW IF NOT EXISTS v_activity_summary AS
SELECT
    a.activity_id
    , a.activity_type_key AS activity_type
    , a.activity_name
    , a.average_hr AS avg_hr
    , a.max_hr
    , a.aerobic_training_effect
    , a.anaerobic_training_effect
    , a.training_effect_label
    , a.activity_training_load AS training_load
    , a.calories
    , a.difference_body_battery AS body_battery_change
    , r.avg_running_cadence AS avg_cadence
    , r.avg_ground_contact_time
    , r.avg_vertical_ratio
    , r.avg_power
    , a.ts_data_available
    , DATETIME(
        a.start_ts, PRINTF('%+d hours', CAST(a.timezone_offset_hours AS INTEGER))
    ) AS start_local
    , DATE(
        a.start_ts, PRINTF('%+d hours', CAST(a.timezone_offset_hours AS INTEGER))
    ) AS day
    , ROUND(a.duration / 60.0, 1) AS duration_min
    , ROUND(a.moving_duration / 60.0, 1) AS moving_min
    , ROUND(a.distance / 1000.0, 2) AS distance_km
    , ROUND(a.distance / 1609.344, 2) AS distance_mi
    , CASE
        WHEN a.distance > 0
            THEN ROUND(
                    (COALESCE(a.moving_duration, a.duration) / 60.0)
                    / (a.distance / 1609.344)
                    , 2
                )
    END AS pace_min_per_mi
    , ROUND(a.hr_time_in_zone_1 / 60.0, 1) AS z1_min
    , ROUND(a.hr_time_in_zone_2 / 60.0, 1) AS z2_min
    , ROUND(a.hr_time_in_zone_3 / 60.0, 1) AS z3_min
    , ROUND(a.hr_time_in_zone_4 / 60.0, 1) AS z4_min
    , ROUND(a.hr_time_in_zone_5 / 60.0, 1) AS z5_min
FROM activity AS a
    LEFT JOIN running_agg_metrics AS r ON a.activity_id = r.activity_id;

-- Daily wellness aggregates by local date.
CREATE TEMP VIEW IF NOT EXISTS v_daily_wellness AS
WITH
    latest_tz AS (
        SELECT timezone_offset_hours AS tz
        FROM sleep
        ORDER BY start_ts DESC
        LIMIT 1
    )

    , stress_local AS (
        SELECT
            s.value
            , DATE(
                s.timestamp
                , PRINTF(
                    '%+d hours'
                    , CAST(COALESCE(t.tz_offset_hours, l.tz) AS INTEGER)
                )
            ) AS day
        FROM stress AS s
            CROSS JOIN latest_tz AS l
            LEFT JOIN v_day_tz AS t ON DATE(s.timestamp) = t.day
    )

    , bb_local AS (
        SELECT
            b.value
            , DATE(
                b.timestamp
                , PRINTF(
                    '%+d hours'
                    , CAST(COALESCE(t.tz_offset_hours, l.tz) AS INTEGER)
                )
            ) AS day
        FROM body_battery AS b
            CROSS JOIN latest_tz AS l
            LEFT JOIN v_day_tz AS t ON DATE(b.timestamp) = t.day
    )

    , steps_local AS (
        SELECT
            st.value
            , DATE(
                st.timestamp
                , PRINTF(
                    '%+d hours'
                    , CAST(COALESCE(t.tz_offset_hours, l.tz) AS INTEGER)
                )
            ) AS day
        FROM steps AS st
            CROSS JOIN latest_tz AS l
            LEFT JOIN v_day_tz AS t ON DATE(st.timestamp) = t.day
    )

    , im_local AS (
        SELECT
            i.value
            , DATE(
                i.timestamp
                , PRINTF(
                    '%+d hours'
                    , CAST(COALESCE(t.tz_offset_hours, l.tz) AS INTEGER)
                )
            ) AS day
        FROM intensity_minutes AS i
            CROSS JOIN latest_tz AS l
            LEFT JOIN v_day_tz AS t ON DATE(i.timestamp) = t.day
    )

    , stress_day AS (
        SELECT
            day
            , ROUND(AVG(CASE WHEN value >= 0 THEN value END), 1) AS avg_stress
            , ROUND(
                100.0 * SUM(CASE WHEN value > 50 THEN 1 ELSE 0 END)
                / NULLIF(SUM(CASE WHEN value >= 0 THEN 1 ELSE 0 END), 0)
                , 1
            ) AS high_stress_pct
        FROM stress_local
        GROUP BY day
    )

    , bb_day AS (
        SELECT
            day
            , MAX(value) AS body_battery_max
            , MIN(value) AS body_battery_min
        FROM bb_local
        GROUP BY day
    )

    , steps_day AS (
        SELECT
            day
            , SUM(value) AS steps
        FROM steps_local
        GROUP BY day
    )

    , im_day AS (
        SELECT
            day
            , SUM(value) AS intensity_minutes
        FROM im_local
        GROUP BY day
    )

SELECT
    s.day
    , s.avg_stress
    , s.high_stress_pct
    , b.body_battery_max
    , b.body_battery_min
    , st.steps
    , i.intensity_minutes
FROM stress_day AS s
    LEFT JOIN bb_day AS b ON s.day = b.day
    LEFT JOIN steps_day AS st ON s.day = st.day
    LEFT JOIN im_day AS i ON s.day = i.day;

-- One row per local day: sleep, recovery, stress, activity and training load.
-- Sleep metrics belong to the night ending on that day.
CREATE TEMP VIEW IF NOT EXISTS v_daily_summary AS
WITH
    days AS (
        SELECT calendar_date AS day FROM sleep
        UNION
        SELECT day FROM v_daily_wellness
    )

    , sleep_day AS (
        SELECT
            calendar_date AS day
            , ROUND(SUM(sleep_time_seconds) / 3600.0, 2) AS sleep_hours
            , ROUND(SUM(deep_sleep_seconds) / 60.0, 0) AS deep_min
            , ROUND(SUM(rem_sleep_seconds) / 60.0, 0) AS rem_min
            , ROUND(SUM(awake_sleep_seconds) / 60.0, 0) AS awake_min
            , MAX(score_overall_value) AS sleep_score
            , MAX(avg_overnight_hrv) AS hrv_overnight
            , MAX(hrv_status) AS hrv_status
            , MAX(resting_heart_rate) AS resting_hr
            , MAX(avg_sleep_stress) AS sleep_stress
            , MAX(body_battery_change) AS sleep_body_battery_gain
            , MAX(average_respiration) AS sleep_respiration
            , MAX(average_spo2) AS sleep_spo2
        FROM sleep
        GROUP BY calendar_date
    )

    , readiness_day AS (
        SELECT
            DATE(
                tr.timestamp
                , PRINTF('%+d hours', CAST(tr.timezone_offset_hours AS INTEGER))
            ) AS day
            , MAX(tr.score) AS readiness_max
            , MIN(tr.score) AS readiness_min
        FROM training_readiness AS tr
        GROUP BY day
    )

    , activity_day AS (
        SELECT
            day
            , COUNT(*) AS workouts
            , ROUND(SUM(duration_min), 1) AS workout_min
            , ROUND(SUM(distance_mi), 2) AS workout_mi
            , ROUND(SUM(training_load), 1) AS workout_load
        FROM v_activity_summary
        WHERE activity_type != 'incident_detected'
        GROUP BY day
    )

SELECT
    d.day
    , sd.sleep_hours
    , sd.sleep_score
    , sd.deep_min
    , sd.rem_min
    , sd.awake_min
    , sd.hrv_overnight
    , sd.hrv_status
    , sd.resting_hr
    , sd.sleep_stress
    , sd.sleep_body_battery_gain
    , sd.sleep_respiration
    , sd.sleep_spo2
    , rd.readiness_max
    , rd.readiness_min
    , w.avg_stress
    , w.high_stress_pct
    , w.body_battery_max
    , w.body_battery_min
    , w.steps
    , w.intensity_minutes
    , ad.workout_load
    , tl.daily_training_load_acute AS acute_load
    , tl.daily_training_load_chronic AS chronic_load
    , tl.daily_acute_chronic_workload_ratio AS acwr
    , tl.training_status
    , COALESCE(ad.workouts, 0) AS workouts
    , COALESCE(ad.workout_min, 0) AS workout_min
    , COALESCE(ad.workout_mi, 0) AS workout_mi
FROM days AS d
    LEFT JOIN sleep_day AS sd ON d.day = sd.day
    LEFT JOIN readiness_day AS rd ON d.day = rd.day
    LEFT JOIN v_daily_wellness AS w ON d.day = w.day
    LEFT JOIN activity_day AS ad ON d.day = ad.day
    LEFT JOIN training_load AS tl ON d.day = tl.date;
