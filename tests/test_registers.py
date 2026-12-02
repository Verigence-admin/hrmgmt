"""Attendance and reimbursement registers for a week, a month or chosen dates, the Sunday swap,
and who may see and download them (product owner, 2 Dec 2026)."""

from __future__ import annotations

import io
import uuid
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from hrmgmt import permissions as perm
from tests.support import World, ist

PROJECT = ("P1", "Project One")
OTHER = ("P2", "Project Two")
MON = date(2026, 11, 23)  # the week of Mon 23 to Sun 29 Nov 2026
BANDH = date(2026, 11, 24)  # Tuesday
SUNDAY = date(2026, 11, 29)


@pytest.fixture()
def world(migrated_engine):
    w = World(migrated_engine, now=ist(2026, 12, 2, 12, 0))
    w.clean_assignments()
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM hr.holiday WHERE status = 'DECLARED'"))
        conn.execute(text("DELETE FROM hr.setting"))
        # Earlier tests' people (with their days, leave and claims) leave the register: only the
        # people made here are employed.
        conn.execute(text("UPDATE hr.employee SET employment_status = 'TERMINATED'"))
    return w


def person(world, hr, name, role="PC", project=PROJECT):
    emp, user = world.employee(hr, full_name=name, date_of_joining="2026-01-01")
    world.assign(user, role, project=project)
    return emp["employeeId"], user


def day(world, eid, on, came=(10, 0), left=(19, 0)):
    with world.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO hr.attendance_day (employee_id, work_date, check_in_at, check_out_at)"
                " VALUES (CAST(:e AS uuid), :d, :i, :o)"
            ),
            {
                "e": eid,
                "d": on,
                "i": ist(on.year, on.month, on.day, *came),
                "o": ist(on.year, on.month, on.day, *left) if left else None,
            },
        )


def leave(world, eid, on, kind, status="APPROVED", half=False):
    with world.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO hr.leave_request (employee_id, leave_type, from_date, to_date, days,"
                " half_day, status, approver_rule) VALUES (CAST(:e AS uuid), :t, :d, :d, :n, :h,"
                " :s, 'HR')"
            ),
            {"e": eid, "t": kind, "d": on, "n": 0.5 if half else 1, "h": half, "s": status},
        )


def week(world, eid, *, skip=()):
    """Monday to Saturday of the week, and the Monday and Tuesday after it (so the days after the
    Sunday are worked, as they were)."""
    for i in (0, 1, 2, 3, 4, 5, 7, 8):
        d = MON + timedelta(days=i)
        if d not in skip:
            day(world, eid, d)


@pytest.fixture()
def team(world):
    hr = world.grant(str(uuid.uuid4()), perm.HR_EMPLOYEE_MANAGE, perm.HR_EMPLOYEE_READ)
    swapped = [person(world, hr, f"Swap {n}") for n in "ABC"]
    for eid, _ in swapped:
        week(world, eid, skip=(BANDH,))
        day(world, eid, SUNDAY)
    lone_absent, _ = person(world, hr, "Absent Only")
    week(world, lone_absent, skip=(BANDH,))
    sunday_only, _ = person(world, hr, "Sunday Extra")
    week(world, sunday_only)
    day(world, sunday_only, SUNDAY)
    leaver, _ = person(world, hr, "Leave Taker")
    week(world, leaver, skip=(date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)))
    leave(world, leaver, date(2026, 11, 25), "PAID")
    leave(world, leaver, date(2026, 11, 26), "UNPAID")
    leave(world, leaver, date(2026, 11, 27), "PAID", status="PENDING")
    _, tl = person(world, hr, "Team Lead", role="TL")
    _, executive = person(world, hr, "Exec", role="EXECUTIVE")
    _, manager = person(world, hr, "Manager", role="PM")
    other, _ = person(world, hr, "Elsewhere", project=OTHER)
    week(world, other)
    hr_user = world.grant(str(uuid.uuid4()), perm.HR_ATTENDANCE_READ_ALL, perm.HR_CLAIM_REVIEW)
    return {
        "swapped": [e for e, _ in swapped],
        "lone": lone_absent,
        "sunday": sunday_only,
        "leaver": leaver,
        "tl": tl,
        "exec": executive,
        "pm": manager,
        "other": other,
        "hr": hr_user,
    }


def get(world, user, path, **params):
    return world.client.get(path, params=params, headers=world.headers(user))


def by_id(body, eid):
    return next(p for p in body["people"] if p["employeeId"] == eid)


def code(p, on):
    return next(d["code"] for d in p["days"] if d["date"] == on.isoformat())


def test_week_register_counts_days_hours_leave_and_the_sunday_swap(world, team):
    r = get(
        world,
        team["hr"],
        "/hr/v1/registers/attendance",
        **{"from": "2026-11-23", "to": "2026-11-29"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["canDownload"] is True and len(body["days"]) == 7

    for eid in team["swapped"]:
        p = by_id(body, eid)
        assert code(p, BANDH) == "SW" and code(p, SUNDAY) == "SS"
        t = p["totals"]
        assert t["eligibleDays"] == 6 and t["absentDays"] == 0 and t["swapDays"] == 1
        assert t["daysWorked"] == 6 and t["workedOnOffDays"] == 1
        assert t["minutes"] == 6 * 9 * 60

    lone = by_id(body, team["lone"])  # absent on the bandh day but did not work the Sunday
    assert code(lone, BANDH) == "A" and lone["totals"]["absentDays"] == 1
    # Worked the Sunday on top of a full week: a comp-off, never an extra day; the hours show.
    extra = by_id(body, team["sunday"])
    assert code(extra, SUNDAY) == "WS" and extra["totals"]["daysWorked"] == 6
    assert extra["totals"]["compOffDays"] == 1 and extra["totals"]["swapDays"] == 0
    assert extra["totals"]["attendanceDays"] == 6 and extra["totals"]["minutes"] == 7 * 9 * 60

    leaver = by_id(body, team["leaver"])
    assert [code(leaver, date(2026, 11, d)) for d in (25, 26, 27)] == ["PL", "UL", "LA"]
    t = leaver["totals"]
    assert (t["paidLeaveDays"], t["unpaidLeaveDays"], t["leaveAppliedDays"]) == (1, 1, 1)
    assert t["daysWorked"] == 3 and t["attendanceDays"] == 4 and t["eligibleDays"] == 6

    (swap,) = body["swaps"]
    assert swap["sunday"] == "2026-11-29" and swap["swapDay"] == "2026-11-24"
    assert swap["groupSize"] == 3


def test_two_people_on_a_sunday_is_not_a_swap(world, team):
    with world.engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM hr.attendance_day WHERE employee_id = CAST(:e AS uuid) AND work_date = :d"
            ),
            {"e": team["swapped"][0], "d": SUNDAY},
        )
    body = get(
        world,
        team["hr"],
        "/hr/v1/registers/attendance",
        **{"from": "2026-11-23", "to": "2026-11-29"},
    ).json()
    assert body["swaps"] == []
    assert code(by_id(body, team["swapped"][1]), BANDH) == "A"
    assert code(by_id(body, team["swapped"][1]), SUNDAY) == "WS"  # comp-off, no swap


def test_a_swap_whose_sunday_is_outside_the_period_still_shows_on_the_missed_day(world, team):
    body = get(
        world,
        team["hr"],
        "/hr/v1/registers/attendance",
        **{"from": "2026-11-23", "to": "2026-11-28"},
    ).json()
    assert code(by_id(body, team["swapped"][0]), BANDH) == "SW"


def test_team_lead_sees_their_project_but_cannot_download(world, team):
    params = {"from": "2026-11-01", "to": "2026-11-30"}
    body = get(world, team["tl"], "/hr/v1/registers/attendance", **params).json()
    ids = {p["employeeId"] for p in body["people"]}
    assert team["leaver"] in ids and team["other"] not in ids
    assert body["canDownload"] is False
    refused = get(world, team["tl"], "/hr/v1/registers/attendance/download", **params)
    assert refused.status_code == 403
    claims = get(world, team["tl"], "/hr/v1/registers/claims", **params)
    assert claims.status_code == 200 and claims.json()["canDownload"] is False
    assert get(world, team["tl"], "/hr/v1/registers/claims/download", **params).status_code == 403


def test_executive_downloads_their_project_only(world, team):
    params = {"from": "2026-11-23", "to": "2026-11-29"}
    r = get(world, team["exec"], "/hr/v1/registers/attendance/download", **params)
    assert r.status_code == 200, r.text
    book = load_workbook(io.BytesIO(r.content))
    assert book.sheetnames == [
        "Summary",
        "Register",
        "Hours",
        "Day details",
        "Sunday swaps",
        "Legend",
    ]
    names = [row[1] for row in book["Register"].iter_rows(min_row=2, values_only=True)]
    assert "Leave Taker" in names and "Elsewhere" not in names
    swaps = list(book["Sunday swaps"].iter_rows(min_row=2, values_only=True))
    assert len(swaps) == 3 and swaps[0][:2] == ("2026-11-29", "2026-11-24")
    assert (
        get(
            world, team["exec"], "/hr/v1/registers/attendance/download", projectCode="P2", **params
        ).status_code
        == 403
    )


def test_project_manager_downloads_their_project_only(world, team):
    params = {"from": "2026-11-01", "to": "2026-11-30"}
    body = get(world, team["pm"], "/hr/v1/registers/attendance", **params).json()
    assert body["canDownload"] is True
    for path in ("/hr/v1/registers/attendance/download", "/hr/v1/registers/claims/download"):
        r = get(world, team["pm"], path, **params)
        assert r.status_code == 200, r.text
        assert get(world, team["pm"], path, projectCode="P2", **params).status_code == 403
    names = [
        row[1]
        for row in load_workbook(
            io.BytesIO(
                get(world, team["pm"], "/hr/v1/registers/attendance/download", **params).content
            )
        )["Register"].iter_rows(min_row=2, values_only=True)
    ]
    assert "Leave Taker" in names and "Elsewhere" not in names


def test_hr_downloads_everyone_and_others_are_refused(world, team):
    params = {"from": "2026-11-23", "to": "2026-11-29"}
    r = get(world, team["hr"], "/hr/v1/registers/attendance/download", **params)
    assert r.status_code == 200
    summary = load_workbook(io.BytesIO(r.content))["Summary"]
    names = [row[1] for row in summary.iter_rows(values_only=True)]
    assert "Elsewhere" in names and "Leave Taker" in names
    nobody = world.grant(str(uuid.uuid4()))
    assert get(world, nobody, "/hr/v1/registers/attendance", **params).status_code == 403
    assert get(world, nobody, "/hr/v1/registers/attendance/download", **params).status_code == 403


def test_period_is_checked(world, team):
    hr = team["hr"]
    assert (
        get(
            world, hr, "/hr/v1/registers/attendance", **{"from": "2026-11-30", "to": "2026-11-01"}
        ).status_code
        == 422
    )
    assert (
        get(
            world, hr, "/hr/v1/registers/attendance", **{"from": "2026-12-10", "to": "2026-12-31"}
        ).status_code
        == 422
    )
    assert (
        get(
            world, hr, "/hr/v1/registers/attendance", **{"from": "2026-01-01", "to": "2026-06-30"}
        ).status_code
        == 422
    )
    # A month still running is counted to today.
    body = get(
        world, hr, "/hr/v1/registers/attendance", **{"from": "2026-12-01", "to": "2026-12-31"}
    ).json()
    assert body["countedTo"] == "2026-12-02" and len(body["days"]) == 31


def claim(world, eid, on, amount, status, category="BIKE_TAXI"):
    with world.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO hr.claim (employee_id, category_code, expense_date, amount, status,"
                " payroll_month) VALUES (CAST(:e AS uuid), :c, :d, :a, :s, :m)"
            ),
            {"e": eid, "c": category, "d": on, "a": amount, "s": status, "m": on.replace(day=1)},
        )


def test_claims_register_totals_and_download(world, team):
    eid = team["leaver"]
    claim(world, eid, date(2026, 11, 3), 120, "PAID")
    claim(world, eid, date(2026, 11, 10), 80, "APPROVED", "MEALS")
    claim(world, eid, date(2026, 11, 12), 50, "SUBMITTED")
    claim(world, eid, date(2026, 11, 14), 40, "REJECTED")
    claim(world, eid, date(2026, 11, 15), 30, "CANCELLED")
    claim(world, eid, date(2026, 10, 30), 999, "PAID")  # outside the period
    claim(world, team["other"], date(2026, 11, 5), 70, "APPROVED")
    params = {"from": "2026-11-01", "to": "2026-11-30"}

    body = get(world, team["tl"], "/hr/v1/registers/claims", **params).json()
    p = by_id(body, eid)
    assert p["totals"] == {
        "count": 4,
        "claimed": 290.0,
        "approved": 200.0,
        "paid": 120.0,
        "waiting": 50.0,
        "rejected": 40.0,
    }
    assert p["byCategory"] == {"BIKE_TAXI": 170.0, "MEALS": 80.0}
    assert all(c["employeeId"] != team["other"] for c in body["claims"])

    r = get(world, team["hr"], "/hr/v1/registers/claims/download", **params)
    assert r.status_code == 200, r.text
    book = load_workbook(io.BytesIO(r.content))
    lines = list(book["Claims"].iter_rows(min_row=2, values_only=True))
    assert len(lines) == 6  # every claim of the period, cancelled and rejected included
    r = get(world, team["exec"], "/hr/v1/registers/claims/download", **params)
    assert r.status_code == 200
    lines = list(
        load_workbook(io.BytesIO(r.content))["Claims"].iter_rows(min_row=2, values_only=True)
    )
    assert len(lines) == 5 and all(line[2] != "Elsewhere" for line in lines)


def test_half_day_leave_with_work_counts_half_and_half(world, team):
    eid = team["leaver"]
    day(world, eid, date(2026, 11, 27), came=(14, 0))
    with world.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE hr.leave_request SET half_day = true, days = 0.5, status = 'APPROVED'"
                " WHERE employee_id = CAST(:e AS uuid) AND from_date = :d"
            ),
            {"e": eid, "d": date(2026, 11, 27)},
        )
    body = get(
        world,
        team["hr"],
        "/hr/v1/registers/attendance",
        **{"from": "2026-11-27", "to": "2026-11-27"},
    ).json()
    p = by_id(body, eid)
    assert code(p, date(2026, 11, 27)) == "P/PL"
    assert p["totals"]["daysWorked"] == 0.5 and p["totals"]["paidLeaveDays"] == 0.5


def test_swap_day_after_the_sunday_when_none_before(world, team):
    from hrmgmt.attendance_calendar import Cell
    from hrmgmt.attendance_register import find_swaps

    def person_days(missed: date | None) -> dict[date, Cell]:
        out = {}
        for i in range(-6, 7):
            d = SUNDAY + timedelta(days=i)
            if d == SUNDAY:
                out[d] = Cell(day=d, status="OFF_DAY_WORKED", day_kind="SUNDAY")
            else:
                out[d] = Cell(day=d, status="ABSENT" if d == missed else "PRESENT")
        return out

    after = SUNDAY + timedelta(days=2)
    people = {f"e{i}": person_days(after) for i in range(3)}
    (swap,) = find_swaps(people, date(2026, 12, 31))
    assert swap.day == after and len(swap.employee_ids) == 3
    before = SUNDAY - timedelta(days=3)
    people["e0"] = person_days(before)
    people["e1"] = person_days(before)
    assert find_swaps(people, date(2026, 12, 31)) == []  # two before, one after: no group of 3
