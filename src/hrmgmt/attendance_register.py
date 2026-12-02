"""The attendance register for a week, a month or chosen dates (product owner, 2 Dec 2026).

One line per employee: what each day was (present, half day, paid leave, unpaid leave, absent, day
off, worked on a day off), the hours clocked, the days worked and the eligible working days.

What a day is comes from hrmgmt.attendance_calendar (the same as the calendar and the team views);
this module only counts it:

- Eligible working days: the working days of the person's own calendar while they were employed
  (Sundays and their declared holidays left out, a half-day holiday 0.5, a Sunday made a working
  day counted), up to the day the register is counted to.
- Days worked: working days with a check-in (a rejected late/early/fence exception or a half-day
  correction makes it 0.5; on a half-day holiday at most 0.5), plus a Sunday worked in a swap.
- Any other Sunday or holiday worked is shown (WS/WH, with its hours) and earns a comp-off; it is
  never counted as an extra day (product owner, 2 Dec 2026: "no one is paid twice, it is just comp
  off"). The day is counted when the comp-off is taken, as paid leave (CO).
- Sunday swap (bandh or strike): when more than 2 people worked on a Sunday and those same people
  were absent or on unpaid leave on one working day of the week before it (or, failing that, of
  the six days after it), the Sunday was worked
  in place of that day. For each of them that day is a swap day (SW): it is neither absent nor
  unpaid leave, and the Sunday (SS) counts as the day worked. Swaps are found across the whole company, so every
  viewer sees the same ones, whatever part of the company they can see.

Nothing is written: payroll keeps its own count."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, text

from hrmgmt import holidays as hol
from hrmgmt.attendance_calendar import Cell, cells
from hrmgmt.attendance_correction import VALUES
from hrmgmt.leavers import LAST_DAY_SQL, employed_on_or_after
from hrmgmt.timeutil import IST, is_sunday, ist_date

MAX_RANGE_DAYS = 93
# "More than 2 employees" worked the Sunday, and the same people missed one working day.
SWAP_MIN_PEOPLE = 3
SWAP_WINDOW_DAYS = 6

ZERO = Decimal(0)
HALF = Decimal("0.5")
ONE = Decimal(1)

PAID_LEAVE_CODES = {"PAID": "PL", "COMP_OFF": "CO", "SPECIAL": "BL", "SICK": "PL", "EARNED": "PL"}

LEGEND: list[tuple[str, str]] = [
    ("P", "Present"),
    ("HD", "Half day (a late/early/location exception rejected, or a half-day correction)"),
    ("NC", "Checked in, no check-out (counted present, as in payroll)"),
    ("WA", "Waiting for the Team Lead's approval (counted present when checked in)"),
    ("PL", "Paid leave"),
    ("CO", "Comp-off"),
    ("BL", "Birthday leave"),
    ("UL", "Unpaid leave"),
    ("LA", "Leave applied, not approved yet (payroll treats it as absent until approved)"),
    ("A", "Absent (no check-in, no approved leave)"),
    ("SW", "Swap day: worked the Sunday instead (bandh/strike)"),
    ("WO", "Weekly off (Sunday)"),
    ("H", "Holiday"),
    ("SS", "Sunday worked in a swap: counted as the day worked in place of the swap day"),
    ("WS", "Worked on a Sunday: earns a comp-off, not counted as an extra day"),
    ("WH", "Worked on a holiday: earns a comp-off, not counted as an extra day"),
    ("x/y", "Half and half, e.g. HD/PL: worked half the day, half-day paid leave"),
    ("-", "Before joining or after leaving"),
    ("NI", "Not checked in yet (today)"),
]


@dataclass
class Mark:
    """One person's day, counted."""

    day: date
    code: str
    meaning: str
    eligible: Decimal = ZERO
    worked: Decimal = ZERO  # on a working day
    worked_off_day: Decimal = ZERO  # a Sunday worked in a swap: counted
    comp_off_day: Decimal = ZERO  # any other Sunday or holiday worked: comp-off, not counted
    paid_leave: Decimal = ZERO
    unpaid_leave: Decimal = ZERO
    absent: Decimal = ZERO
    applied: Decimal = ZERO
    waiting: Decimal = ZERO
    swapped: Decimal = ZERO
    minutes: int = 0
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    leave_type: str | None = None
    note: str = ""
    comp_off: str | None = None  # Sunday/holiday work: the comp-off's state, when one was asked


@dataclass
class Person:
    employee_id: str
    employee_code: str
    name: str
    designation: str | None
    joined: date | None
    last_day: date | None
    projects: dict[str, str | None] = field(default_factory=dict)  # code -> name
    roles: set[str] = field(default_factory=set)
    marks: list[Mark] = field(default_factory=list)

    def total(self, name: str) -> Decimal:
        return sum((getattr(m, name) for m in self.marks), ZERO)

    @property
    def minutes(self) -> int:
        return sum(m.minutes for m in self.marks)

    def totals(self) -> dict[str, Any]:
        worked = self.total("worked")
        off = self.total("worked_off_day")
        paid = self.total("paid_leave")
        days_worked = worked + off
        worked_days_count = sum(1 for m in self.marks if m.minutes > 0)
        return {
            "eligibleDays": float(self.total("eligible")),
            "daysWorked": float(days_worked),
            "workedOnWorkingDays": float(worked),
            "workedOnOffDays": float(off),
            "compOffDays": float(self.total("comp_off_day")),
            "paidLeaveDays": float(paid),
            "unpaidLeaveDays": float(self.total("unpaid_leave")),
            "absentDays": float(self.total("absent")),
            "leaveAppliedDays": float(self.total("applied")),
            "waitingDays": float(self.total("waiting")),
            "swapDays": float(self.total("swapped")),
            "attendanceDays": float(days_worked + paid),
            "minutes": self.minutes,
            "averageMinutes": round(self.minutes / worked_days_count)
            if worked_days_count
            else None,
        }


@dataclass(frozen=True)
class Swap:
    sunday: date
    day: date
    employee_ids: tuple[str, ...]


@dataclass
class Register:
    first: date
    last: date
    counted_to: date
    people: list[Person]
    swaps: list[Swap]
    names: dict[str, tuple[str, str]]  # employee -> (code, name), for the swap list

    @property
    def days(self) -> list[date]:
        return [self.first + timedelta(days=i) for i in range((self.last - self.first).days + 1)]


# ---- who is in the register ---------------------------------------------------------------


def members(
    conn: Connection,
    first: date,
    last: date,
    *,
    projects: set[str] | None,
    project_code: str | None,
) -> list[Person]:
    """Everyone employed on some day of the period, with the projects they were on in it.
    `projects`: the projects the viewer may see (None: all, and people on no project too)."""
    start = datetime.combine(first, time.min, tzinfo=IST)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=IST)
    rows = (
        conn.execute(
            text(
                f"""
                SELECT e.employee_id, e.employee_code, e.full_name, e.security_user_id,
                       e.date_of_joining, d.label AS designation, {LAST_DAY_SQL} AS last_day
                FROM hr.employee e LEFT JOIN hr.designation d ON d.code = e.designation_code
                WHERE {employed_on_or_after("a")}
                  AND (e.date_of_joining IS NULL OR e.date_of_joining <= :b)
                ORDER BY lower(e.full_name), e.employee_code
                """
            ),
            {"a": first, "b": last},
        )
        .mappings()
        .all()
    )
    on: dict[str, list[tuple[str, str | None, str]]] = defaultdict(list)
    for a in conn.execute(
        text(
            "SELECT security_user_id, project_code, project_name, role_code FROM hr.work_assignment"
            " WHERE project_code IS NOT NULL AND valid_from < :end"
            " AND (valid_to IS NULL OR valid_to > :start)"
        ),
        {"start": start, "end": end},
    ):
        on[str(a[0])].append((str(a[1]), a[2], str(a[3])))
    people: list[Person] = []
    for r in rows:
        mine = on.get(str(r["security_user_id"]), []) if r["security_user_id"] else []
        person = Person(
            employee_id=str(r["employee_id"]),
            employee_code=str(r["employee_code"]),
            name=str(r["full_name"]),
            designation=r["designation"],
            joined=r["date_of_joining"],
            last_day=r["last_day"],
        )
        for code, name, role in mine:
            person.projects[code] = name
            person.roles.add(role)
        codes = set(person.projects)
        if project_code and project_code not in codes:
            continue
        if projects is not None and not (codes & projects):
            continue
        people.append(person)
    return people


def everyone_employed(conn: Connection, first: date, last: date) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            text(
                f"SELECT e.employee_id FROM hr.employee e WHERE {employed_on_or_after('a')}"
                " AND (e.date_of_joining IS NULL OR e.date_of_joining <= :b)"
            ),
            {"a": first, "b": last},
        )
    ]


# ---- the Sunday swap ----------------------------------------------------------------------


def _missed(cell: Cell) -> bool:
    """A working day the person did not work and was not paid for: absent, or full-day unpaid
    leave (approved or applied)."""
    if cell.status == "ABSENT":
        return True
    leave = cell.leave
    return bool(
        cell.status in ("LEAVE_APPROVED", "LEAVE_APPLIED")
        and leave
        and leave["leaveType"] == "UNPAID"
        and not leave["halfDay"]
    )


def find_swaps(by_person: dict[str, dict[date, Cell]], today: date) -> list[Swap]:
    """Sundays worked by more than 2 people who were all absent (or on unpaid leave) on the same
    working day within six days of it. Each person's missed day is used once."""
    if not by_person:
        return []
    some = next(iter(by_person.values()))
    sundays = sorted(d for d in some if is_sunday(d) and d <= today)
    used: set[tuple[str, date]] = set()
    swaps: list[Swap] = []
    for sunday in sundays:
        workers = {
            eid
            for eid, days in by_person.items()
            if (c := days.get(sunday)) is not None
            and c.status == "OFF_DAY_WORKED"
            and c.day_kind == "SUNDAY"
        }
        if len(workers) < SWAP_MIN_PEOPLE:
            continue
        # The missed day is looked for in the week before the Sunday first (the team is asked to
        # work "the coming Sunday"), then in the six days after it. Within each: the day most of
        # the Sunday's people missed, the nearer one on a tie.
        found: tuple[date, set[str]] | None = None
        for direction in (-1, 1):
            best: tuple[int, int, date, set[str]] | None = None
            for offset in range(1, SWAP_WINDOW_DAYS + 1):
                day = sunday + timedelta(days=direction * offset)
                if day > today or day not in some:
                    continue
                group = {
                    eid
                    for eid in workers
                    if (eid, day) not in used
                    and (c := by_person[eid].get(day)) is not None
                    and c.day_kind == "WORKING"
                    and _missed(c)
                }
                if best is None or (len(group), -offset) > best[:2]:
                    best = (len(group), -offset, day, group)
            if best is not None and best[0] >= SWAP_MIN_PEOPLE:
                found = (best[2], best[3])
                break
        if found is None:
            continue
        day, group = found
        for eid in group:
            used.add((eid, day))
        swaps.append(Swap(sunday=sunday, day=day, employee_ids=tuple(sorted(group))))
    return swaps


# ---- one day, counted ---------------------------------------------------------------------


def _comp_off_states(
    conn: Connection, employee_ids: list[str], first: date, last: date
) -> dict[tuple[str, date], str]:
    out: dict[tuple[str, date], str] = {}
    for eid, day, status in conn.execute(
        text(
            "SELECT employee_id, work_date, status FROM hr.attendance_exception"
            " WHERE kind = 'OFF_DAY_WORK' AND employee_id = ANY(CAST(:ids AS uuid[]))"
            " AND work_date >= :a AND work_date <= :b ORDER BY created_at"
        ),
        {"ids": employee_ids, "a": first, "b": last},
    ):
        out[(str(eid), day)] = str(status)
    return out


def _half_value(corrections: dict[tuple[str, date], Decimal], eid: str, cell: Cell) -> Decimal:
    if cell.status == "HALF_DAY":
        return HALF
    if cell.status == "CORRECTED":
        return corrections.get((eid, cell.day), ONE)
    return ONE


def mark(
    eid: str,
    cell: Cell,
    *,
    fraction: Decimal,
    corrections: dict[tuple[str, date], Decimal],
    swap: Swap | None,
    worked_sunday_for: date | None,
    comp_off: str | None,
) -> Mark:
    m = Mark(day=cell.day, code="", meaning="", minutes=cell.minutes)
    m.check_in_at, m.check_out_at = cell.check_in_at, cell.check_out_at
    status = cell.status
    if status in ("NOT_JOINED", "LEFT"):
        m.code, m.meaning = "-", ("Before joining" if status == "NOT_JOINED" else "After leaving")
        return m
    if status in ("OFF_DAY", "OFF_DAY_WORKED"):
        sunday = cell.day_kind == "SUNDAY"
        if status == "OFF_DAY":
            m.code = "WO" if sunday else "H"
            m.meaning = "Weekly off" if sunday else f"Holiday: {cell.holiday or ''}".rstrip(": ")
            return m
        m.comp_off = comp_off
        if worked_sunday_for is not None:
            m.code, m.worked_off_day = "SS", ONE
            m.meaning = (
                f"Sunday worked in place of {worked_sunday_for:%a %d %b} (bandh/strike swap)"
            )
        else:
            m.code, m.comp_off_day = ("WS" if sunday else "WH"), ONE
            m.meaning = (
                "Worked on Sunday (comp-off)"
                if sunday
                else f"Worked on holiday {cell.holiday or ''} (comp-off)".replace("  ", " ")
            )
        if comp_off:
            m.note = f"Comp-off request {comp_off.lower()}"
        return m
    if status == "UPCOMING":
        m.code, m.meaning = "", "Not yet"
        return m

    m.eligible = fraction
    leave = cell.leave
    if leave:
        m.leave_type = leave["leaveType"]
    if swap is not None:
        m.code, m.swapped = "SW", fraction
        m.meaning = f"Swap day: worked Sunday {swap.sunday:%d %b} instead"
        return m

    half_leave = bool(leave and leave["halfDay"] and leave["status"] == "APPROVED")
    leave_share = min(HALF, fraction) if half_leave else ZERO
    rest = fraction - leave_share
    if half_leave and leave:
        if leave["leaveType"] == "UNPAID":
            m.unpaid_leave = leave_share
        else:
            m.paid_leave = leave_share
    leave_code = PAID_LEAVE_CODES.get(leave["leaveType"], "PL") if leave else "PL"
    if leave and leave["leaveType"] == "UNPAID":
        leave_code = "UL"

    if cell.check_in_at is not None or status == "CORRECTED":
        value = min(_half_value(corrections, eid, cell), rest) if rest > 0 else ZERO
        m.worked = value
        code = {
            "PENDING_APPROVAL": "WA",
            "MISSING_CHECK_OUT": "NC",
            "CHECKED_IN": "P",
        }.get(status, "P")
        if value < fraction - leave_share:
            # Half a day worked and the other half not: absent for it, unless leave covers it.
            m.absent = fraction - leave_share - value
            code = "HD"
        if status == "PENDING_APPROVAL":
            m.waiting = fraction
        if status == "CORRECTED":
            m.note = "Counted from an approved correction"
        if half_leave:
            code = f"{code}/{leave_code}"
        m.code, m.meaning = code, cell.view()["label"]
        if half_leave:
            m.meaning += f", half-day {leave_code_meaning(leave_code)}"
        return m

    if status in ("LEAVE_APPROVED", "LEAVE_APPLIED") and leave:
        if status == "LEAVE_APPLIED":
            m.code, m.applied = "LA", fraction
            m.meaning = f"Leave applied, not approved ({leave_code_meaning(leave_code)})"
        elif leave_code == "UL":
            m.code, m.unpaid_leave = "UL", fraction
            m.meaning = "Unpaid leave"
        else:
            m.code, m.paid_leave = leave_code, fraction
            m.meaning = leave_code_meaning(leave_code).capitalize()
        return m
    if status == "PENDING_APPROVAL":
        m.code, m.waiting = "WA", fraction
        m.meaning = "Correction waiting for approval"
        return m
    if status == "NOT_CHECKED_IN":
        m.code, m.meaning, m.eligible = "NI", "Not checked in yet", ZERO
        return m
    # ABSENT
    m.absent = rest
    m.code = f"A/{leave_code}" if half_leave else "A"
    m.meaning = "Absent" + (f", half-day {leave_code_meaning(leave_code)}" if half_leave else "")
    return m


def leave_code_meaning(code: str) -> str:
    return {
        "PL": "paid leave",
        "CO": "comp-off",
        "BL": "birthday leave",
        "UL": "unpaid leave",
    }.get(code, "leave")


# ---- the register -------------------------------------------------------------------------


def _approved_corrections(
    conn: Connection, employee_ids: list[str], first: date, last: date
) -> dict[tuple[str, date], Decimal]:
    return {
        (str(r[0]), r[1]): VALUES[r[2]]
        for r in conn.execute(
            text(
                "SELECT employee_id, work_date, requested FROM hr.attendance_correction"
                " WHERE status = 'APPROVED' AND requested IN ('FULL_DAY', 'HALF_DAY')"
                " AND employee_id = ANY(CAST(:ids AS uuid[])) AND work_date >= :a AND work_date <= :b"
            ),
            {"ids": employee_ids, "a": first, "b": last},
        )
    }


def build(
    conn: Connection,
    first: date,
    last: date,
    *,
    now: datetime,
    values: dict[str, Any],
    projects: set[str] | None,
    project_code: str | None = None,
) -> Register:
    """The register from `first` to `last` (inclusive), counted up to today."""
    today = ist_date(now)
    counted_to = min(last, today)
    people = members(conn, first, last, projects=projects, project_code=project_code)
    ids = [p.employee_id for p in people]

    # Swaps are looked for across the whole company and a week either side of the period, so a
    # Sunday at the edge of a week still finds its day.
    wide_first = first - timedelta(days=SWAP_WINDOW_DAYS)
    wide_last = min(last + timedelta(days=SWAP_WINDOW_DAYS), today)
    company = everyone_employed(conn, wide_first, wide_last)
    wide = cells(conn, company, wide_first, wide_last, now=now, values=values) if company else {}
    swaps = [
        s
        for s in find_swaps(wide, today)
        if first <= s.day <= counted_to or first <= s.sunday <= counted_to
    ]
    swap_day: dict[tuple[str, date], Swap] = {}
    swap_sunday: dict[tuple[str, date], date] = {}
    for s in swaps:
        for eid in s.employee_ids:
            swap_day[(eid, s.day)] = s
            swap_sunday[(eid, s.sunday)] = s.day

    holidays = hol.holidays_by_employee(conn, ids, first, counted_to) if ids else {}
    corrections = _approved_corrections(conn, ids, first, counted_to) if ids else {}
    comp_offs = _comp_off_states(conn, ids, first, counted_to) if ids else {}
    for person in people:
        mine = wide.get(person.employee_id, {})
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        for day in days:
            if day > counted_to:
                person.marks.append(Mark(day=day, code="", meaning="Not yet"))
                continue
            cell = mine.get(day)
            if cell is None:  # employed only outside the wide window's company list
                continue
            fraction = hol.working_fraction(day, holidays.get(person.employee_id, {}).get(day))
            person.marks.append(
                mark(
                    person.employee_id,
                    cell,
                    fraction=fraction,
                    corrections=corrections,
                    swap=swap_day.get((person.employee_id, day)),
                    worked_sunday_for=swap_sunday.get((person.employee_id, day)),
                    comp_off=comp_offs.get((person.employee_id, day)),
                )
            )
    names = {
        str(r[0]): (str(r[1]), str(r[2]))
        for r in conn.execute(
            text(
                "SELECT employee_id, employee_code, full_name FROM hr.employee"
                " WHERE employee_id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": sorted({e for s in swaps for e in s.employee_ids})},
        )
    }
    return Register(
        first=first, last=last, counted_to=counted_to, people=people, swaps=swaps, names=names
    )


def visible_swaps(register: Register) -> list[dict[str, Any]]:
    """Swaps with only the people of this register named; the group size stays whole."""
    shown = {p.employee_id for p in register.people}
    out = []
    for s in register.swaps:
        mine = [e for e in s.employee_ids if e in shown]
        if not mine:
            continue
        out.append(
            {
                "sunday": s.sunday.isoformat(),
                "swapDay": s.day.isoformat(),
                "groupSize": len(s.employee_ids),
                "employees": [
                    {
                        "employeeId": e,
                        "employeeCode": register.names.get(e, ("", ""))[0],
                        "employeeName": register.names.get(e, ("", ""))[1],
                    }
                    for e in mine
                ],
            }
        )
    return out
