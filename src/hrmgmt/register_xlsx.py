"""The attendance and reimbursement registers as Excel files (product owner, 2 Dec 2026)."""

from __future__ import annotations

import io
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from hrmgmt.attendance_register import LEGEND, Register, visible_swaps
from hrmgmt.timeutil import to_ist

BOLD = Font(bold=True)
TITLE = Font(bold=True, size=13)
MUTED = Font(color="525252", italic=True)
HEADER_FILL = PatternFill("solid", fgColor="E0E0E0")
# IBM Carbon tints, so the register reads like the screens.
FILLS = {
    "P": "DEFBE6",
    "WA": "FCF4D6",
    "NC": "FCF4D6",
    "HD": "FCF4D6",
    "A": "FFD7D9",
    "UL": "FFD7D9",
    "LA": "FFE2CC",
    "PL": "D0E2FF",
    "CO": "D0E2FF",
    "BL": "D0E2FF",
    "WO": "F4F4F4",
    "H": "F4F4F4",
    "SS": "A7F0BA",
    "WS": "D0E2FF",
    "WH": "D0E2FF",
    "SW": "E8DAFF",
}


def _text(value: Any) -> Any:
    """A spreadsheet cell that starts with = + - or @ would be read as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") and value != "-":
        return "'" + value
    return value


def _num(value: Decimal | float | int | None) -> float | int | None:
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() else f


def _hours(minutes: int | None) -> float | None:
    return None if minutes is None else round(minutes / 60, 2)


def _time(moment: datetime | None) -> str | None:
    return to_ist(moment).strftime("%H:%M") if moment else None


def _header(ws: Worksheet, row: int, labels: list[str]) -> None:
    for col, label in enumerate(labels, start=1):
        cell = ws.cell(row=row, column=col, value=label)
        cell.font = BOLD
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")


def _widths(ws: Worksheet, widths: list[int]) -> None:
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _intro(ws: Worksheet, title: str, lines: list[str]) -> int:
    ws.cell(row=1, column=1, value=title).font = TITLE
    for i, line in enumerate(lines, start=2):
        ws.cell(row=i, column=1, value=line).font = MUTED
    return len(lines) + 3


def _save(book: Workbook) -> bytes:
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _period_line(first: date, last: date, counted_to: date | None = None) -> str:
    line = f"Period: {first:%d %b %Y} to {last:%d %b %Y}"
    if counted_to is not None and counted_to < last:
        line += f" (counted to {counted_to:%d %b %Y}, today)"
    return line


def project_names(names: dict[str, str | None]) -> str:
    return ", ".join(sorted((n or c) for c, n in names.items())) or "No project"


SUMMARY_COLUMNS = [
    ("Employee ID", 13),
    ("Name", 26),
    ("Designation", 18),
    ("Projects", 26),
    ("Joined", 11),
    ("Last day", 11),
    ("Eligible working days", 10),
    ("Days worked", 10),
    ("Worked on working days", 10),
    ("Swap Sundays worked", 10),
    ("Paid leave days", 9),
    ("Unpaid leave days", 9),
    ("Absent days", 9),
    ("Leave applied, not approved", 10),
    ("Swap days (Sunday worked instead)", 11),
    ("Attendance days (worked + paid leave)", 12),
    ("Hours worked", 9),
    ("Average hours per day worked", 10),
    ("Waiting for approval (days)", 10),
    ("Sundays/holidays worked for comp-off (not counted)", 13),
]


def attendance_workbook(
    register: Register, *, project_label: str, generated_at: datetime, generated_by: str
) -> bytes:
    book = Workbook()
    days = register.days
    intro = [
        _period_line(register.first, register.last, register.counted_to),
        f"Project: {project_label}",
        f"Downloaded {to_ist(generated_at):%d %b %Y %H:%M} IST by {generated_by}",
        "Eligible working days: the person's working days while employed (Sundays and their holidays"
        " left out, a half-day holiday 0.5).",
        "A Sunday or holiday worked earns a comp-off and is not counted as an extra day; it is counted"
        " when the comp-off is taken (CO). A Sunday worked in a swap (SS) counts in place of the swap day.",
        "Sunday swap: more than 2 people worked a Sunday and the same people were absent or on unpaid"
        " leave on one working day of the week before it (or the 6 days after); that day is SW and"
        " not counted absent.",
        "Payroll is not changed by this register.",
    ]

    # Summary
    ws = book.active
    ws.title = "Summary"
    start = _intro(ws, "Attendance register", intro)
    _header(ws, start, [c for c, _ in SUMMARY_COLUMNS])
    _widths(ws, [w for _, w in SUMMARY_COLUMNS])
    for i, p in enumerate(register.people, start=start + 1):
        t = p.totals()
        row = [
            _text(p.employee_code),
            _text(p.name),
            _text(p.designation),
            _text(project_names(p.projects)),
            p.joined.isoformat() if p.joined else None,
            p.last_day.isoformat() if p.last_day else None,
            _num(t["eligibleDays"]),
            _num(t["daysWorked"]),
            _num(t["workedOnWorkingDays"]),
            _num(t["workedOnOffDays"]),
            _num(t["paidLeaveDays"]),
            _num(t["unpaidLeaveDays"]),
            _num(t["absentDays"]),
            _num(t["leaveAppliedDays"]),
            _num(t["swapDays"]),
            _num(t["attendanceDays"]),
            _hours(t["minutes"]),
            _hours(t["averageMinutes"]),
            _num(t["waitingDays"]),
            _num(t["compOffDays"]),
        ]
        for col, value in enumerate(row, start=1):
            ws.cell(row=i, column=col, value=value)
    ws.freeze_panes = ws.cell(row=start + 1, column=3)

    # Register: one code a day
    reg = book.create_sheet("Register")
    _header(
        reg,
        1,
        ["Employee ID", "Name"]
        + [f"{d:%a}\n{d:%d %b}" for d in days]
        + ["Eligible", "Worked", "Paid leave", "Unpaid leave", "Absent", "Hours"],
    )
    _widths(reg, [13, 26] + [7] * len(days) + [9, 9, 9, 9, 9, 9])
    reg.row_dimensions[1].height = 30
    for i, p in enumerate(register.people, start=2):
        t = p.totals()
        reg.cell(row=i, column=1, value=_text(p.employee_code))
        reg.cell(row=i, column=2, value=_text(p.name))
        for j, m in enumerate(p.marks, start=3):
            cell = reg.cell(row=i, column=j, value=m.code or None)
            cell.alignment = Alignment(horizontal="center")
            fill = FILLS.get(m.code.split("/")[0])
            if fill:
                cell.fill = PatternFill("solid", fgColor=fill)
        k = 3 + len(days)
        for offset, key in enumerate(
            ["eligibleDays", "daysWorked", "paidLeaveDays", "unpaidLeaveDays", "absentDays"]
        ):
            reg.cell(row=i, column=k + offset, value=_num(t[key]))
        reg.cell(row=i, column=k + 5, value=_hours(t["minutes"]))
    reg.freeze_panes = "C2"

    # Hours a day
    hrs = book.create_sheet("Hours")
    _header(hrs, 1, ["Employee ID", "Name"] + [f"{d:%a}\n{d:%d %b}" for d in days] + ["Total"])
    _widths(hrs, [13, 26] + [7] * len(days) + [9])
    hrs.row_dimensions[1].height = 30
    for i, p in enumerate(register.people, start=2):
        hrs.cell(row=i, column=1, value=_text(p.employee_code))
        hrs.cell(row=i, column=2, value=_text(p.name))
        for j, m in enumerate(p.marks, start=3):
            hrs.cell(row=i, column=j, value=_hours(m.minutes) if m.minutes else None)
        hrs.cell(row=i, column=3 + len(days), value=_hours(p.minutes))
    hrs.freeze_panes = "C2"

    # Day by day
    det = book.create_sheet("Day details")
    cols = [
        ("Date", 11),
        ("Day", 5),
        ("Employee ID", 13),
        ("Name", 26),
        ("Code", 7),
        ("What the day was", 34),
        ("Check-in", 8),
        ("Check-out", 9),
        ("Hours", 7),
        ("Eligible", 8),
        ("Worked", 8),
        ("Paid leave", 8),
        ("Unpaid leave", 8),
        ("Absent", 8),
        ("Note", 40),
    ]
    _header(det, 1, [c for c, _ in cols])
    _widths(det, [w for _, w in cols])
    r = 2
    for p in register.people:
        for m in p.marks:
            if m.day > register.counted_to:
                continue
            for col, value in enumerate(
                [
                    m.day.isoformat(),
                    f"{m.day:%a}",
                    _text(p.employee_code),
                    _text(p.name),
                    m.code,
                    _text(m.meaning),
                    _time(m.check_in_at),
                    _time(m.check_out_at),
                    _hours(m.minutes) if m.minutes else None,
                    _num(m.eligible),
                    _num(m.worked + m.worked_off_day),
                    _num(m.paid_leave),
                    _num(m.unpaid_leave),
                    _num(m.absent),
                    _text(m.note),
                ],
                start=1,
            ):
                det.cell(row=r, column=col, value=value)
            r += 1
    det.freeze_panes = "E2"

    # Sunday swaps
    sw = book.create_sheet("Sunday swaps")
    _header(
        sw, 1, ["Sunday worked", "Day it replaced", "People in the swap", "Employee ID", "Name"]
    )
    _widths(sw, [14, 15, 10, 13, 26])
    r = 2
    for s in visible_swaps(register):
        for e in s["employees"]:
            for col, value in enumerate(
                [
                    s["sunday"],
                    s["swapDay"],
                    s["groupSize"],
                    _text(e["employeeCode"]),
                    _text(e["employeeName"]),
                ],
                start=1,
            ):
                sw.cell(row=r, column=col, value=value)
            r += 1
    if r == 2:
        sw.cell(row=2, column=1, value="No Sunday swap in this period.").font = MUTED

    # Legend
    lg = book.create_sheet("Legend")
    _header(lg, 1, ["Code", "Meaning"])
    _widths(lg, [8, 90])
    for i, (code, meaning) in enumerate(LEGEND, start=2):
        c = lg.cell(row=i, column=1, value=code)
        fill = FILLS.get(code)
        if fill:
            c.fill = PatternFill("solid", fgColor=fill)
        lg.cell(row=i, column=2, value=meaning)
    return _save(book)


# ---- reimbursements -----------------------------------------------------------------------

CLAIM_STATUS_LABELS = {
    "SUBMITTED": "Submitted",
    "CORRECTION_REQUESTED": "Correction asked",
    "APPROVED": "Approved",
    "HANDED_TO_PAYROLL": "With payroll",
    "PAID": "Paid",
    "REJECTED": "Rejected",
    "CANCELLED": "Cancelled",
}


def claims_workbook(
    first: date,
    last: date,
    people: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    categories: list[tuple[str, str]],
    *,
    project_label: str,
    generated_at: datetime,
    generated_by: str,
) -> bytes:
    book = Workbook()
    ws = book.active
    ws.title = "Summary"
    start = _intro(
        ws,
        "Reimbursement register",
        [
            _period_line(first, last) + " (by expense date)",
            f"Project: {project_label}",
            f"Downloaded {to_ist(generated_at):%d %b %Y %H:%M} IST by {generated_by}",
            "Claimed: every claim not cancelled. Approved includes claims with payroll and paid."
            " Category columns: claims not rejected or cancelled.",
        ],
    )
    fixed = [
        ("Employee ID", 13),
        ("Name", 26),
        ("Projects", 26),
        ("Claims", 8),
        ("Claimed (₹)", 12),
        ("Approved (₹)", 12),
        ("Paid (₹)", 12),
        ("Waiting (₹)", 12),
        ("Rejected (₹)", 12),
    ]
    _header(ws, start, [c for c, _ in fixed] + [f"{label} (₹)" for _, label in categories])
    _widths(ws, [w for _, w in fixed] + [14] * len(categories))
    for i, p in enumerate(people, start=start + 1):
        t = p["totals"]
        row: list[Any] = [
            _text(p["employeeCode"]),
            _text(p["employeeName"]),
            _text(p["projects"]),
            t["count"],
            t["claimed"],
            t["approved"],
            t["paid"],
            t["waiting"],
            t["rejected"],
        ] + [p["byCategory"].get(code, 0) or None for code, _ in categories]
        for col, value in enumerate(row, start=1):
            ws.cell(row=i, column=col, value=value)
    total_row = start + 1 + len(people)
    ws.cell(row=total_row, column=2, value="Total").font = BOLD
    totals: dict[int, float] = defaultdict(float)
    for p in people:
        for col, key in enumerate(
            ["count", "claimed", "approved", "paid", "waiting", "rejected"], 4
        ):
            totals[col] += p["totals"][key]
        for j, (code, _) in enumerate(categories, start=len(fixed) + 1):
            totals[j] += p["byCategory"].get(code, 0)
    for col, value in totals.items():
        ws.cell(row=total_row, column=col, value=round(value, 2)).font = BOLD
    ws.freeze_panes = ws.cell(row=start + 1, column=3)

    lines = book.create_sheet("Claims")
    cols = [
        ("Expense date", 11),
        ("Employee ID", 13),
        ("Name", 26),
        ("Projects", 24),
        ("Category", 20),
        ("Description", 36),
        ("Distance (km)", 9),
        ("Amount (₹)", 11),
        ("Status", 14),
        ("Waiting for", 18),
        ("Payroll month", 10),
        ("Receipts", 8),
        ("Submitted", 16),
        ("Decided", 16),
    ]
    _header(lines, 1, [c for c, _ in cols])
    _widths(lines, [w for _, w in cols])
    for i, c in enumerate(claims, start=2):
        for col, value in enumerate(
            [
                c["expenseDate"],
                _text(c["employeeCode"]),
                _text(c["employeeName"]),
                _text(c["projects"]),
                _text(c["categoryLabel"]),
                _text(c["description"]),
                c["distanceKm"],
                c["amount"],
                CLAIM_STATUS_LABELS.get(c["status"], c["status"]),
                c["waitingFor"],
                c["payrollMonth"],
                c["receipts"],
                c["submittedAtText"],
                c["decidedAtText"],
            ],
            start=1,
        ):
            lines.cell(row=i, column=col, value=value)
    lines.freeze_panes = "D2"
    return _save(book)
