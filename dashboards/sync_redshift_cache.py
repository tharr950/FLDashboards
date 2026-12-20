#!/usr/bin/env python3
"""
sync_redshift_cache.py
Daily sync of key Redshift tables to GitHub as CSV fallback cache.
Cron: 0 3 * * * (3am daily, after sync_ar_data.py at 2am)
"""

import os, io, sys, base64, json
from datetime import datetime
import pandas as pd
import psycopg2
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

REDSHIFT_HOST = os.environ["REDSHIFT_HOST"]
REDSHIFT_PORT = int(os.environ.get("REDSHIFT_PORT", 5439))
REDSHIFT_DB   = os.environ["REDSHIFT_DB"]
REDSHIFT_USER = os.environ["REDSHIFT_USER"]
REDSHIFT_PASS = os.environ["REDSHIFT_PASSWORD"]
GITHUB_TOKEN  = os.environ["GITHUB_TOKEN"]
GITHUB_REPO   = os.environ["GITHUB_REPO"]

def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)

def get_conn():
    return psycopg2.connect(
        host=REDSHIFT_HOST, port=REDSHIFT_PORT,
        dbname=REDSHIFT_DB, user=REDSHIFT_USER,
        password=REDSHIFT_PASS, connect_timeout=30
    )

def push_to_github(df, path, label):
    url     = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    df["_cached_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    csv_bytes = df.to_csv(index=False).encode("utf-8")
    encoded   = base64.b64encode(csv_bytes).decode("utf-8")
    r = requests.get(url, headers=headers, timeout=15)
    sha = r.json().get("sha") if r.status_code == 200 else None
    payload = {"message": f"cache: {label} {datetime.utcnow():%Y-%m-%d}", "content": encoded}
    if sha:
        payload["sha"] = sha
    r2 = requests.put(url, json=payload, headers=headers, timeout=30)
    if r2.status_code in (200, 201):
        log(f"✅ Pushed {label} ({len(df)} rows) → {path}")
    else:
        # Raise so the caller's retry loop re-fetches a fresh sha. A 409 means
        # another job pushed between our GET and PUT -- retrying resolves it.
        raise RuntimeError(f"push {label} failed: {r2.status_code} {r2.text[:120]}")

QUERIES = {
    "master_tutor": (
        "data/cache/master_tutor.csv",
        """
        SELECT DISTINCT
            e.id AS user_id,
            DATE(e.hire_date) AS hire_date,
            tu.first_name||' '||tu.last_name AS tutor_name,
            flu.first_name||' '||flu.last_name AS faculty_leader,
            CASE WHEN e.delivery_target < 30 THEN 'Adjunct' ELSE 'Professional' END AS tutor_type,
            t.name AS tier,
            e.delivery_target,
            e.accept_new_students,
            e.featured
        FROM dw.employees e
        JOIN dw.team_members tm ON tm.member_id = e.id
        JOIN dw.teams ON dw.teams.id = tm.team_id
        JOIN dw.users tu ON e.user_id = tu.id
        JOIN dw.employees mgr ON mgr.id = dw.teams.manager_id
        JOIN dw.users flu ON mgr.user_id = flu.id
        JOIN dw.tiers t ON e.tier_id = t.id
        WHERE e.type = 'Tutor'
          AND e.end_date IS NULL
          AND e.tier_id IS NOT NULL
          AND tu.title = 'Tutor'
        ORDER BY tutor_name
        """
    ),
    "archivable_unscheduled": (
        "data/cache/archivable_unscheduled.csv",
        """
        WITH cte_courses AS (
            SELECT dw.courses.id AS course_id,
                dw.students.id AS student_id,
                student_users.first_name||' '||student_users.last_name AS student_name,
                dw.brands.name AS brand,
                ROUND(dw.courses.provisioned_duration/60.00,2) AS provisioned_hours,
                ROUND(dw.courses.delivered_duration/60.00,2) AS delivered_hours,
                ROUND(dw.courses.duration/60.00,2) AS duration_hours
            FROM dw.courses
            JOIN dw.enrollments ON dw.courses.id = dw.enrollments.course_id
            JOIN dw.students ON dw.enrollments.enrollee_id = dw.students.id
            JOIN dw.users student_users ON dw.students.user_id = student_users.id
            JOIN dw.brands ON dw.courses.brand_id = dw.brands.id
            WHERE dw.courses.brand_id IN (2,36,41,42,43,47)
            GROUP BY 1,2,3,4,5,6,7
        )
        SELECT dw.tutoring_histories.tutor_id AS tutor_id,
            tutor_users.first_name||' '||tutor_users.last_name AS tutor_name,
            fl_users.first_name||' '||fl_users.last_name AS faculty_leader,
            dw.tiers.name AS tier,
            dw.teams.name AS team_name,
            cte_courses.course_id,
            cte_courses.student_id,
            cte_courses.brand,
            cte_courses.student_name,
            MIN(dw.sessions.starts_at) AS first_session_day,
            MAX(dw.sessions.starts_at) AS last_session_day,
            CASE WHEN MAX(dw.sessions.starts_at) IS NULL
                 THEN CASE WHEN dw.tutoring_histories.created_at < (GETDATE()-30) THEN 1 ELSE 0 END
                 ELSE CASE WHEN MAX(dw.sessions.starts_at) < (GETDATE()-30) THEN 1 ELSE 0 END
            END AS should_archive,
            cte_courses.provisioned_hours - cte_courses.delivered_hours AS hours_remaining,
            CASE WHEN cte_courses.brand = 'Academics'
                 AND (cte_courses.provisioned_hours - cte_courses.duration_hours) < 0
                 THEN 0
                 ELSE cte_courses.provisioned_hours - cte_courses.duration_hours
            END AS unscheduled_hours
        FROM dw.tutoring_histories
        JOIN dw.employees ON dw.employees.id = dw.tutoring_histories.tutor_id
        JOIN dw.tiers ON dw.employees.tier_id = dw.tiers.id
        JOIN dw.users tutor_users ON tutor_users.id = dw.employees.user_id
        JOIN dw.team_members ON dw.team_members.member_id = dw.employees.id
        JOIN dw.teams ON dw.teams.id = dw.team_members.team_id
        JOIN dw.employees managers ON managers.id = dw.teams.manager_id
        JOIN dw.users fl_users ON fl_users.id = managers.user_id
        LEFT JOIN dw.enrollments ON dw.enrollments.id = dw.tutoring_histories.enrollment_id
        LEFT JOIN dw.sessions ON dw.sessions.course_id = dw.enrollments.course_id
            AND dw.sessions.supervisor_id = dw.employees.id
        JOIN cte_courses ON dw.enrollments.course_id = cte_courses.course_id
        WHERE dw.tutoring_histories.active = TRUE
          AND dw.employees.end_date IS NULL
          AND dw.team_members.member_type = 'Employee'
        GROUP BY 1,2,3,4,5,6,7,8,9,cte_courses.provisioned_hours,cte_courses.duration_hours,
                 cte_courses.delivered_hours,dw.tutoring_histories.created_at
        ORDER BY unscheduled_hours
        """
    ),
    "grades_data": (
        "data/cache/grades_data.csv",
        """
        WITH cte_grades AS (
            SELECT orbit_stitch.study_areas.student_id,
            dw.subjects.name AS subject, sas.score, sas.updated_at
            FROM orbit_stitch.study_areas
            LEFT JOIN dw.subjects ON orbit_stitch.study_areas.subject_id = dw.subjects.id
            LEFT JOIN orbit_stitch.study_area_snapshots sas ON orbit_stitch.study_areas.id = sas.study_area_id
            WHERE dw.subjects.category_id IN (1,2,3,4,5,8,9,10,11)
            AND CAST(dw.subjects.high_grade AS INT) > 8
            AND orbit_stitch.study_areas.archived_at IS NULL
            AND orbit_stitch.study_areas._sdc_deleted_at IS NULL
        ),
        cte_last_30_days_brands AS (
            SELECT dw.enrollments.enrollee_id AS student_id,
            dw.sessions.supervisor_id AS tutor_id,
            CASE WHEN dw.courses.brand_id = 2  THEN COUNT(DISTINCT dw.sessions.id) END AS private_tutoring_sessions,
            CASE WHEN dw.courses.brand_id = 42 THEN COUNT(DISTINCT dw.sessions.id) END AS buc_sessions,
            CASE WHEN dw.courses.brand_id = 43 THEN COUNT(DISTINCT dw.sessions.id) END AS trial_sessions,
            CASE WHEN dw.courses.brand_id = 41 THEN COUNT(DISTINCT dw.sessions.id) END AS academics_sessions,
            CASE WHEN dw.courses.brand_id = 47 THEN COUNT(DISTINCT dw.sessions.id) END AS school_pay_sessions
            FROM dw.sessions
            JOIN dw.courses ON dw.sessions.course_id = dw.courses.id
            JOIN dw.enrollments ON dw.enrollments.course_id = dw.courses.id
            WHERE dw.sessions.starts_at::DATE BETWEEN (GETDATE()::DATE)-31 AND (GETDATE()::DATE)-1
            AND dw.sessions.attendances_attended_count > 0
            AND dw.courses.brand_id IN (2,41,42,43,47)
            GROUP BY dw.enrollments.enrollee_id, dw.sessions.supervisor_id, dw.courses.brand_id
        ),
        cte_last_30_days_sessions AS (
            SELECT dw.enrollments.enrollee_id AS student_id,
            dw.sessions.supervisor_id AS tutor_id,
            COUNT(DISTINCT dw.sessions.id) AS session_count
            FROM dw.sessions
            JOIN dw.courses ON dw.sessions.course_id = dw.courses.id
            JOIN dw.enrollments ON dw.enrollments.course_id = dw.courses.id
            WHERE dw.sessions.starts_at::DATE BETWEEN (GETDATE()::DATE)-31 AND (GETDATE()::DATE)-1
            AND dw.sessions.attendances_attended_count > 0
            AND dw.courses.brand_id IN (2,41,42,43,47)
            GROUP BY dw.enrollments.enrollee_id, dw.sessions.supervisor_id
        ),
        cte_future AS (
            SELECT dw.enrollments.enrollee_id AS student_id,
            dw.sessions.supervisor_id AS tutor_id,
            CAST((dw.students.graduation_year||'-06-30') AS DATE) AS grad_date,
            CASE WHEN dw.courses.brand_id = 2  THEN COUNT(DISTINCT dw.sessions.id) END AS private_tutoring_sessions,
            CASE WHEN dw.courses.brand_id = 42 THEN COUNT(DISTINCT dw.sessions.id) END AS buc_sessions,
            CASE WHEN dw.courses.brand_id = 43 THEN COUNT(DISTINCT dw.sessions.id) END AS trial_sessions,
            CASE WHEN dw.courses.brand_id = 41 THEN COUNT(DISTINCT dw.sessions.id) END AS academics_sessions,
            CASE WHEN dw.courses.brand_id = 47 THEN COUNT(DISTINCT dw.sessions.id) END AS school_pay_sessions
            FROM dw.sessions
            JOIN dw.courses ON dw.sessions.course_id = dw.courses.id
            JOIN dw.enrollments ON dw.enrollments.course_id = dw.courses.id
            JOIN dw.students ON dw.students.id = dw.enrollments.enrollee_id
            WHERE dw.sessions.starts_at >= (GETDATE()::DATE)
            AND dw.courses.brand_id IN (2,41,42,43,47)
            GROUP BY dw.enrollments.enrollee_id, dw.sessions.supervisor_id,
                dw.courses.brand_id, dw.students.graduation_year
        )
        SELECT cte_future.tutor_id,
            tutor_users.first_name||' '||tutor_users.last_name AS tutor_name,
            dw.teams.name AS team_name,
            cte_future.student_id,
            student_users.first_name||' '||student_users.last_name AS student_name,
            cte_future.grad_date,
            CASE WHEN cte_future.grad_date - (GETDATE()::DATE) >= 0
                THEN 12 - FLOOR((cte_future.grad_date - (GETDATE()::DATE))::FLOAT/365)
                ELSE 12 - CEILING((cte_future.grad_date - (GETDATE()::DATE))::FLOAT/365) END AS grade_lvl,
            COUNT(DISTINCT lds2.tutor_id) AS tutor_count,
            CASE WHEN MAX(cte_last_30_days_brands.private_tutoring_sessions) > 0
                OR MAX(cte_future.private_tutoring_sessions) > 0 THEN TRUE ELSE FALSE END AS private_tutoring,
            CASE WHEN MAX(cte_last_30_days_brands.buc_sessions) > 0
                OR MAX(cte_future.buc_sessions) > 0 THEN TRUE ELSE FALSE END AS buc,
            CASE WHEN MAX(cte_last_30_days_brands.academics_sessions) > 0
                OR MAX(cte_future.academics_sessions) > 0 THEN TRUE ELSE FALSE END AS academics,
            CASE WHEN MAX(cte_last_30_days_brands.school_pay_sessions) > 0
                OR MAX(cte_future.school_pay_sessions) > 0 THEN TRUE ELSE FALSE END AS school_pay,
            cte_grades.subject, cte_grades.score,
            CAST(cte_grades.updated_at AS DATE) AS updated_at
        FROM cte_future
        JOIN cte_last_30_days_brands ON cte_future.student_id = cte_last_30_days_brands.student_id
            AND cte_future.tutor_id = cte_last_30_days_brands.tutor_id
        JOIN cte_last_30_days_sessions lds1 ON cte_future.student_id = lds1.student_id
            AND cte_future.tutor_id = lds1.tutor_id
        JOIN cte_last_30_days_sessions lds2 ON cte_future.student_id = lds2.student_id
        JOIN dw.students ON cte_future.student_id = dw.students.id
        JOIN dw.users student_users ON dw.students.user_id = student_users.id
        JOIN dw.employees ON cte_future.tutor_id = dw.employees.id
        JOIN dw.users tutor_users ON dw.employees.user_id = tutor_users.id
        JOIN dw.team_members ON dw.team_members.member_id = dw.employees.id
        JOIN dw.teams ON dw.teams.id = dw.team_members.team_id
        LEFT JOIN cte_grades ON dw.students.id = cte_grades.student_id
        WHERE dw.employees.end_date IS NULL
        AND dw.team_members.member_type = 'Employee'
        AND tutor_users.title = 'Tutor'
        GROUP BY cte_future.student_id, student_name, cte_future.tutor_id,
            tutor_name, team_name, lds1.session_count, cte_grades.subject,
            cte_grades.score, cte_grades.updated_at, cte_future.grad_date
        HAVING lds1.session_count > 1
        ORDER BY 1,4
        """
    ),
    "availability_compliance": (
        "data/cache/availability_compliance.csv",
        """
        WITH cte_avail AS (
            SELECT a.employee_id,
                a.starts_at AT TIME ZONE 'America/Los_Angeles' AT TIME ZONE u.time_zone AS tutor_starts_at,
                u.first_name||' '||u.last_name AS tutor,
                addr.state, t.name AS team, u.time_zone AS tutor_time_zone
            FROM dw.availabilities a
            JOIN dw.employees e ON a.employee_id = e.id
            JOIN dw.users u ON u.id = e.user_id
            JOIN dw.team_members tm ON e.id = tm.member_id
            JOIN dw.teams t ON tm.team_id = t.id
            JOIN dw.addresses addr ON u.address_id = addr.id
        )
        SELECT a.tutor AS tutor_name, a.employee_id, a.tutor_time_zone, a.state, a.team,
            d.first_day_of_week_sunday_start AS week_start
        FROM cte_avail a
        JOIN rp_bi.dates d ON a.tutor_starts_at::DATE = d.full_date
        WHERE d.first_day_of_week_sunday_start = DATE_TRUNC('week', GETDATE())::DATE - 1
        GROUP BY a.tutor, a.employee_id, a.tutor_time_zone, a.state, a.team,
            d.first_day_of_week_sunday_start
        HAVING COUNT(DISTINCT a.tutor_starts_at::DATE) > 6
        ORDER BY a.team, a.tutor
        """
    ),
    "ar_kpi": (
        "data/cache/ar_kpi.csv",
        """
        WITH time_period AS (
            SELECT '2025-01-01'::date AS day_start, GETDATE()::date AS day_end
        ),
        cte_sessions AS (
            SELECT id as session_id, starts_at, launched_at, supervisor_id, duration, course_id,
                DATEDIFF(minute, starts_at, launched_at) minutes_launched_late,
                attendances_attended_count,
                CASE WHEN automatic_attendance IS TRUE THEN 1 ELSE 0 END AS automatic_attendance
            FROM dw.sessions
            WHERE sessions.starts_at >= (SELECT day_start FROM time_period)
              AND sessions.starts_at < (SELECT day_end FROM time_period)
        ),
        cte_deliveries AS (
            SELECT employee_id, first_day_of_week_sunday_start AS first_day_of_week,
                instruction_actual AS delivery, instruction_target AS delivery_target,
                CASE WHEN instruction_actual >= instruction_target THEN 1 ELSE 0 END AS meeting_target,
                availability_target
            FROM rp_bi.tutor_capacity
            WHERE first_day_of_week_sunday_start >= (SELECT day_start FROM time_period)
              AND first_day_of_week_sunday_start < (SELECT day_end FROM time_period)
        ),
        cte_availabilities AS (
            SELECT tc.employee_id,
                AVG(tc.availability_actual) AS availability,
                AVG(tc.availability_target) AS availability_target
            FROM rp_bi.tutor_capacity tc
            WHERE tc.first_day_of_week_sunday_start >= (SELECT day_start FROM time_period)
              AND tc.first_day_of_week_sunday_start < (SELECT day_end FROM time_period)
            GROUP BY tc.employee_id
        ),
        cte_ontime AS (
            SELECT supervisor_id AS employee_id,
                SUM(CASE WHEN minutes_launched_late <= 5 THEN 1 ELSE 0 END) AS ontime_sessions
            FROM cte_sessions GROUP BY supervisor_id
        ),
        cte_sessiondelivery AS (
            SELECT supervisor_id AS employee_id,
                COUNT(CASE WHEN attendances_attended_count > 0 THEN session_id END) AS launched_sessions
            FROM cte_sessions GROUP BY supervisor_id
        ),
        cte_parent_updates AS (
            SELECT DISTINCT th.tutor_id AS supervisor_id,
                COUNT(DISTINCT CASE WHEN th.progress_update_last_sent_at IS NOT NULL
                    AND DATEDIFF(day, s.starts_at, th.progress_update_last_sent_at) BETWEEN -1 AND 60
                    THEN e.enrollee_id END)::FLOAT /
                NULLIF(COUNT(DISTINCT e.enrollee_id), 0) AS percent_parent_updates
            FROM dw.tutoring_histories th
            JOIN dw.enrollments e ON th.enrollment_id = e.id
            JOIN dw.sessions s ON s.course_id = e.course_id AND s.supervisor_id = th.tutor_id
            WHERE s.starts_at >= (SELECT day_start FROM time_period)
              AND s.starts_at < (SELECT day_end FROM time_period)
              AND s.attendances_attended_count > 0
            GROUP BY th.tutor_id
        ),
        cte_NPS AS (
            SELECT tutor_id,
                COUNT(id) AS number_of_nps,
                AVG(score::FLOAT) AS avg_nps_score
            FROM dw.nps_histories
            WHERE responded_at >= (SELECT day_start FROM time_period)
              AND responded_at < (SELECT day_end FROM time_period)
            GROUP BY tutor_id
        ),
        cte_prep1 AS (
            SELECT events.attendee_id AS tutor_id,
                CASE WHEN events.type = 'Event::PrepTime' THEN 'PrepTime'
                     WHEN events.type = 'Event::Session' THEN 'Attended Session' END AS type,
                REPLACE(events.type,'Event::','') AS event_type, events.duration/60.0 AS duration_hours,
                dates.first_day_of_week_sunday_start
            FROM dw.events
            JOIN rp_bi.dates ON (datepart(year,events.starts_at)=dates.year
                AND datepart(month,events.starts_at)=dates.month
                AND datepart(day,events.starts_at)=dates.day)
            WHERE events.starts_at >= (SELECT day_start FROM time_period)
              AND events.starts_at < (SELECT day_end FROM time_period)
              AND events.category IN ('Session Preparation','Email or Slack Communication')
        ),
        cte_prep2 AS (
            SELECT tutor_id,
                CASE WHEN type='PrepTime' THEN SUM(duration_hours) ELSE NULL END AS Total_Prep,
                CASE WHEN type='Attended Session' THEN SUM(duration_hours) ELSE NULL END AS Attended_Sessions
            FROM cte_prep1 GROUP BY tutor_id, type
        )
        SELECT DISTINCT
            dw.employees.id,
            tutor_users.first_name||' '||tutor_users.last_name AS tutor_name,
            dw.tiers.name AS tier,
            dw.employees.skill_score AS current_sci,
            manager_users.first_name||' '||manager_users.last_name AS fl_name,
            DATE(dw.employees.hire_date) AS hire_date,
            dw.employees.delivery_target,
            ROUND(AVG(cte_deliveries.delivery),2) AS avg_delivery,
            ROUND(AVG(cte_deliveries.delivery)/dw.employees.delivery_target,4) AS delivery_pct,
            COUNT(DISTINCT CASE WHEN cte_deliveries.meeting_target=1 THEN cte_deliveries.first_day_of_week END) AS weeks_at_target,
            ROUND(AVG(cte_availabilities.availability),2) AS avg_availability,
            ROUND(AVG(cte_availabilities.availability)/dw.employees.availability_target,4) AS availability_pct,
            (cte_ontime.ontime_sessions/cte_sessiondelivery.launched_sessions)*1.00 AS sessions_on_time_pct,
            cte_parent_updates.percent_parent_updates AS parent_update_pct,
            cte_NPS.number_of_nps,
            CASE WHEN cte_NPS.number_of_nps>0 THEN cte_NPS.avg_nps_score END AS avg_nps,
            COUNT(DISTINCT CASE WHEN cte_sessions.automatic_attendance=1 THEN cte_sessions.session_id END) AS autoattendance_sessions,
            CASE WHEN MAX(cte_prep2.Attended_Sessions)>0
                THEN MAX(cte_prep2.Total_Prep)/MAX(cte_prep2.Attended_Sessions) END AS prep_time_ratio
        FROM dw.employees
        JOIN dw.users tutor_users ON employees.user_id = tutor_users.id
        JOIN dw.tiers ON employees.tier_id = tiers.id
        JOIN dw.team_members ON employees.id = team_members.member_id
        JOIN dw.teams ON team_members.team_id = teams.id
        JOIN dw.employees managers ON teams.manager_id = managers.id
        JOIN dw.users manager_users ON managers.user_id = manager_users.id
        LEFT JOIN cte_sessions ON employees.id = cte_sessions.supervisor_id
        LEFT JOIN cte_ontime ON employees.id = cte_ontime.employee_id
        LEFT JOIN cte_sessiondelivery ON employees.id = cte_sessiondelivery.employee_id
        LEFT JOIN cte_parent_updates ON employees.id = cte_parent_updates.supervisor_id
        LEFT JOIN cte_deliveries ON employees.id = cte_deliveries.employee_id
        LEFT JOIN cte_availabilities ON employees.id = cte_availabilities.employee_id
        LEFT JOIN cte_NPS ON cte_NPS.tutor_id = employees.id
        LEFT JOIN cte_prep2 ON employees.id = cte_prep2.tutor_id
        WHERE employees.end_date IS NULL
          AND employees.delivery_target > 0
          AND employees.type = 'Tutor'
          AND tutor_users.title = 'Tutor'
        GROUP BY employees.id, tutor_users.first_name, tutor_users.last_name,
            dw.tiers.name, employees.skill_score, manager_users.first_name, manager_users.last_name,
            employees.hire_date, employees.delivery_target, cte_ontime.ontime_sessions,
            cte_sessiondelivery.launched_sessions, cte_nps.number_of_nps, cte_nps.avg_nps_score,
            employees.availability_target, cte_parent_updates.percent_parent_updates
        """
    ),
    "low_delivery": (
        "data/cache/low_delivery.csv",
        """
        SELECT u.first_name||' '||u.last_name AS tutor,
            flu.first_name||' '||flu.last_name AS faculty_leader,
            e.delivery_target,
            ROUND(AVG(tc.instruction_actual)::numeric, 1) AS avg_delivery_next_3wks,
            ROUND(AVG(tc.instruction_actual)::numeric / NULLIF(e.delivery_target,0) * 100, 1) AS delivery_pct
        FROM dw.employees e
        JOIN dw.users u ON e.user_id = u.id
        JOIN dw.team_members ON e.id = team_members.member_id
        JOIN dw.teams ON team_members.team_id = teams.id
        JOIN dw.employees managers ON teams.manager_id = managers.id
        JOIN dw.users flu ON managers.user_id = flu.id
        JOIN rp_bi.tutor_capacity tc ON tc.employee_id = e.id
        WHERE e.end_date IS NULL
          AND e.type = 'Tutor'
          AND u.title = 'Tutor'
          AND e.accept_new_students = FALSE
          AND tc.first_day_of_week_sunday_start >= CURRENT_DATE
          AND tc.first_day_of_week_sunday_start <= CURRENT_DATE + 21
        GROUP BY u.first_name, u.last_name, flu.first_name, flu.last_name, e.delivery_target
        HAVING AVG(tc.instruction_actual) < e.delivery_target * 0.80
        ORDER BY faculty_leader, delivery_pct
        """
    ),
    "ar_skills": (
        "data/cache/ar_skills.csv",
        """
        SELECT dw.employees.id AS emp_id,
            dw.users.first_name||' '||dw.users.last_name AS tutor_name,
            dw.categories.name AS category,
            dw.subjects.name AS subject,
            dw.skills.created_at AS created,
            dw.subjects.difficulty AS subject_sci
        FROM dw.skills
        JOIN dw.employees ON employees.id = skills.tutor_id
        JOIN dw.users ON dw.employees.user_id = dw.users.id
        JOIN dw.subjects ON skills.subject_id = subjects.id
        JOIN dw.categories ON subjects.category_id = categories.id
        WHERE dw.employees.end_date IS NULL
          AND dw.employees.delivery_target > 0
          AND dw.skills.created_at >= '2025-01-01'
        ORDER BY tutor_name, created
        """
    ),
    "featured_tutors": (
        "data/cache/featured_tutors.csv",
        """
        SELECT tu.first_name||' '||tu.last_name AS tutor,
            flu.first_name||' '||flu.last_name AS faculty_leader,
            t.name AS tutor_tier,
            e.delivery_target
        FROM dw.employees e
        JOIN dw.users tu ON e.user_id = tu.id
        JOIN dw.team_members tm ON e.id = tm.member_id
        JOIN dw.teams ON dw.teams.id = tm.team_id
        JOIN dw.employees mgr ON dw.teams.manager_id = mgr.id
        JOIN dw.users flu ON mgr.user_id = flu.id
        JOIN dw.tiers t ON e.tier_id = t.id
        WHERE e.end_date IS NULL
          AND e.delivery_target > 0
          AND e.type = 'Tutor'
          AND tu.title = 'Tutor'
          AND e.featured IS TRUE
        ORDER BY faculty_leader, tutor_tier, tutor
        """
    ),
    # One row per active tutor: which test prep certifications they hold and the
    # resulting category. NOT date-filtered -- ar_skills only keeps skills created
    # since 2025-01-01, which leaves 8 long-tenured tutors with no rows at all and
    # would label them as having no certifications.
    # Certifications come at two granularities: the older scheme certified the whole
    # test (SAT, ACT, PSAT/NMSQT), which covers both halves, so a whole-test cert
    # counts as Math AND ELA. ACT Science counts as test prep but does not decide
    # the Math/ELA split.
    "tutor_cert_category": (
        "data/cache/tutor_cert_category.csv",
        """
        WITH certs AS (
            SELECT e.id AS emp_id,
                u.first_name||' '||u.last_name AS tutor_name,
                s.name AS subject,
                c.name AS category
            FROM dw.skills sk
            JOIN dw.employees e  ON e.id = sk.tutor_id
            JOIN dw.users u      ON u.id = e.user_id
            JOIN dw.subjects s   ON s.id = sk.subject_id
            JOIN dw.categories c ON c.id = s.category_id
            WHERE e.end_date IS NULL
              AND e.delivery_target > 0
        ),
        agg AS (
            SELECT emp_id, tutor_name,
                MAX(CASE WHEN subject IN ('SAT Math','ACT Math','PSAT/NMSQT Math')
                         THEN 1 ELSE 0 END) AS has_math_section,
                MAX(CASE WHEN subject IN ('SAT Reading and Writing','ACT English',
                                          'ACT Reading','PSAT/NMSQT Reading and Writing')
                         THEN 1 ELSE 0 END) AS has_ela_section,
                MAX(CASE WHEN subject IN ('SAT','Digital SAT','Paper SAT','ACT','Digital ACT',
                                          'PSAT/NMSQT','Paper PSAT/NMSQT','PSAT 8/9',
                                          'Paper PSAT 8/9')
                         THEN 1 ELSE 0 END) AS has_whole_test,
                MAX(CASE WHEN subject = 'ACT Science' THEN 1 ELSE 0 END) AS has_act_science,
                MAX(CASE WHEN category = 'Test Prep' THEN 1 ELSE 0 END) AS has_any_test_prep,
                COUNT(DISTINCT CASE WHEN category = 'Test Prep' THEN subject END) AS test_prep_subjects
            FROM certs
            GROUP BY 1,2
        )
        SELECT emp_id, tutor_name,
            has_math_section, has_ela_section, has_whole_test, has_act_science,
            has_any_test_prep, test_prep_subjects,
            CASE
                WHEN (has_math_section = 1 OR has_whole_test = 1)
                 AND (has_ela_section  = 1 OR has_whole_test = 1) THEN 'Full Test Prep'
                WHEN (has_math_section = 1 OR has_whole_test = 1) THEN 'Math Only Test Prep'
                WHEN (has_ela_section  = 1 OR has_whole_test = 1) THEN 'ELA Only Test Prep'
                -- Test Prep certs that are neither Math nor ELA (entrance exams such
                -- as HSPT and the ISEE levels) count as Academics Only, not their own
                -- bucket. has_any_test_prep is kept as a column for reference.
                ELSE 'Academics Only'
            END AS cert_category
        FROM agg
        ORDER BY tutor_name
        """
    ),
    "noshow_triggers": (
        "data/cache/noshow_triggers.csv",
        """
        -- Repeat no-show policy: after two consecutive missed sessions, or three
        -- missed within 30 days, the tutor must contact the family and the
        -- Academic Advisor.  Policy scope is Private / Academics / Back-Up Care
        -- (School-Pay Private included).  A missed session is one where attendance
        -- was taken and the student was not marked attended; sessions cancelled
        -- with notice are deleted in Orbit and so never appear here.  Launched vs
        -- not-launched is deliberately NOT used to split no-shows from late
        -- cancels: tutors often launch anyway when a cancellation arrives too
        -- late to process.
        WITH policy_sessions AS (
            SELECT en.enrollee_id    AS student_id,
                   s.id              AS session_id,
                   s.course_id,
                   s.starts_at::date AS session_date,
                   a.attended,
                   s.supervisor_id   AS tutor_id
            FROM dw.attendances a
            JOIN dw.enrollments en ON en.id = a.enrollment_id
            JOIN dw.sessions s     ON s.id  = a.session_id
            JOIN dw.courses c      ON c.id  = s.course_id
            JOIN dw.brands b       ON b.id  = c.brand_id
            WHERE s.starts_at >= DATEADD(month, -15, CURRENT_DATE)
              AND s.starts_at <  CURRENT_DATE
              AND s.attendance_taken_at IS NOT NULL
              AND b.name IN ('Private Tutoring','Academics','Back-Up Care Tutoring',
                             'School-Pay Private Tutoring')
        ),
        seq AS (
            SELECT ps.*,
                   LAG(attended) OVER (PARTITION BY student_id
                                       ORDER BY session_date, session_id) AS prev_attended
            FROM policy_sessions ps
        ),
        missed AS (SELECT * FROM seq WHERE NOT attended),
        consec AS (
            SELECT student_id, session_date AS trigger_date, course_id, tutor_id,
                   '2 consecutive' AS trigger_type
            FROM seq WHERE NOT attended AND prev_attended = FALSE
        ),
        three_in_30 AS (
            SELECT m1.student_id, m1.session_date AS trigger_date, m1.course_id, m1.tutor_id,
                   '3 in 30 days' AS trigger_type
            FROM missed m1
            JOIN missed m2 ON m2.student_id = m1.student_id
                 AND m2.session_date <= m1.session_date
                 AND m2.session_date >= DATEADD(day, -30, m1.session_date)
            GROUP BY m1.student_id, m1.session_date, m1.course_id, m1.tutor_id
            HAVING COUNT(DISTINCT m2.session_id) >= 3
        ),
        all_trig AS (
            SELECT * FROM consec UNION ALL SELECT * FROM three_in_30
        ),
        trig_enriched AS (
            SELECT t.*,
                   (SELECT COUNT(DISTINCT m.session_id) FROM missed m
                     WHERE m.student_id = t.student_id
                       AND m.session_date <= t.trigger_date
                       AND m.session_date >= DATEADD(day, -30, t.trigger_date)
                   ) AS missed_last_30d
            FROM all_trig t
        ),
        deduped AS (
            SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY student_id, tutor_id, trigger_type,
                                     DATE_TRUNC('month', trigger_date)
                        ORDER BY trigger_date) AS rn
            FROM trig_enriched
        ),
        outreach AS (
            -- Every logged contact kind, not just updates: we record WHICH kinds
            -- followed the trigger so a routine Parent Update can be discounted
            -- later without rebuilding this table.
            SELECT ca.employee_id,
                   COALESCE(s.course_id, ca.regarding_id) AS course_id,
                   ca.created_at::date AS sent_date,
                   COALESCE(NULLIF(ca.message_type,''),
                            REPLACE(ca.type,'Contact::','')) AS outreach_kind
            FROM dw.contact_activities ca
            LEFT JOIN dw.sessions s ON s.id = ca.regarding_id AND ca.regarding_type = 'Session'
            WHERE ca.type IN ('Contact::Message','Contact::Email','Contact::Note')
              AND ca.regarding_type IN ('Session','Course')
              AND ca.created_at >= DATEADD(month, -16, CURRENT_DATE)
        )
        SELECT d.trigger_date,
               d.trigger_type,
               su.first_name||' '||su.last_name     AS student,
               tu.first_name||' '||tu.last_name     AS tutor,
               fl_u.first_name||' '||fl_u.last_name AS faculty_leader,
               tms.name AS team,
               d.missed_last_30d,
               COUNT(o.sent_date) AS outreach_count,
               LISTAGG(DISTINCT o.outreach_kind, ', ')
                    WITHIN GROUP (ORDER BY o.outreach_kind) AS outreach_types,
               MIN(DATEDIFF(day, d.trigger_date, o.sent_date)) AS days_to_outreach,
               d.student_id, d.tutor_id, d.course_id
        FROM deduped d
        LEFT JOIN outreach o
               ON o.employee_id = d.tutor_id
              AND o.course_id   = d.course_id
              AND o.sent_date  >= d.trigger_date
              AND o.sent_date  <= DATEADD(day, 7, d.trigger_date)
        LEFT JOIN dw.students st  ON st.id = d.student_id
        LEFT JOIN dw.users su     ON su.id = st.user_id
        LEFT JOIN dw.employees te ON te.id = d.tutor_id
        LEFT JOIN dw.users tu     ON tu.id = te.user_id
        LEFT JOIN dw.team_members tmm ON tmm.member_id = te.id AND tmm.member_type = 'Employee'
        LEFT JOIN dw.teams tms        ON tms.id = tmm.team_id
        LEFT JOIN dw.employees fl_e   ON fl_e.id = tms.manager_id
        LEFT JOIN dw.users fl_u       ON fl_u.id = fl_e.user_id
        WHERE d.rn = 1
        GROUP BY d.trigger_date, d.trigger_type, su.first_name, su.last_name,
                 tu.first_name, tu.last_name, fl_u.first_name, fl_u.last_name, tms.name,
                 d.missed_last_30d, d.student_id, d.tutor_id, d.course_id
        ORDER BY d.trigger_date DESC
        """
    ),
}

def main():
    log("sync_redshift_cache.py — starting")

    MAX_ATTEMPTS = 3
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            conn = get_conn()
            log(f"Connected to Redshift ✅ (attempt {attempt})")
            break
        except Exception as e:
            log(f"❌ Connection attempt {attempt}/{MAX_ATTEMPTS} failed: {e}")
            if attempt < MAX_ATTEMPTS:
                import time; time.sleep(60 * attempt)
            else:
                log("❌ All connection attempts failed — aborting.")
                sys.exit(1)

    failed = []
    for name, (cache_path, query) in QUERIES.items():
        success = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                log(f"Fetching {name} (attempt {attempt})...")
                df = pd.read_sql(query, conn)
                push_to_github(df, cache_path, name)
                success = True
                break
            except Exception as e:
                log(f"❌ {name} attempt {attempt}/{MAX_ATTEMPTS} failed: {e}")
                if attempt < MAX_ATTEMPTS:
                    import time; time.sleep(30 * attempt)
        if not success:
            failed.append(name)

    conn.close()

    if failed:
        log(f"⚠️ The following tables failed to cache: {', '.join(failed)}")
        log("⚠️ Manual run required: python3 dashboards/sync_redshift_cache.py")
        sys.exit(1)
    else:
        log("Done ✅ All tables cached successfully.")

if __name__ == "__main__":
    main()
