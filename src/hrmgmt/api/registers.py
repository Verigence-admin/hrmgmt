"""Attendance and reimbursement registers for a week, a month or chosen dates (product owner,
2 Dec 2026).

Who sees what:
- On screen: Team Leads, Project Managers and Executives for the projects they lead; HR, System Admin
  (SuperAdmin) and the CEO for everyone.
- Download (Excel): Project Manager and Executive (their projects), HR and System Admin (everyone;
  the CEO too, who already downloads the attendance report). A Team Lead sees the register but
  cannot download it."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import Connection, text

from hrmgmt import attendance_register as ar
from hrmgmt import permissions as perm
from hrmgmt import register_xlsx as rx
from hrmgmt import settings_store as cfg
from hrmgmt.api.attendance import get_clock
from hrmgmt.api.claims import STAGE_LABELS
from hrmgmt.approvals import is_ceo
from hrmgmt.audit import record_audit
from hrmgmt.authz import Authorizer
from hrmgmt.db import get_conn
from hrmgmt.errors import ApiError, forbidden
from hrmgmt.night_control import night_file_download
from hrmgmt.principal import current_user, get_authorizer, has_permission
from hrmgmt.security import HumanPrincipal
from hrmgmt.timeutil import Clock, ist_date, to_ist

router = APIRouter(prefix="/hr/v1", tags=["Registers"])

LEAD_ROLES = ("TL", "PM", "EXECUTIVE")
DOWNLOAD_ROLES = ("PM", "EXECUTIVE")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
NO_DOWNLOAD = "Only a Project Manager, Executive, HR or System Admin can download this register."


@dataclass(frozen=True)
class Scope:
    """projects: the projects shown (None: everyone). download: may download, and for which
    projects (None: everyone)."""

    projects: set[str] | None
    names: dict[str, str | None]
    can_download: bool
    download_projects: set[str] | None


def _led(
    conn: Connection, user_id: str, roles: tuple[str, ...], at: datetime
) -> dict[str, str | None]:
    return {
        str(r[0]): r[1]
        for r in conn.execute(
            text(
                "SELECT DISTINCT project_code, project_name FROM hr.work_assignment"
                " WHERE security_user_id = CAST(:u AS uuid) AND role_code = ANY(:r)"
                " AND project_code IS NOT NULL"
                " AND valid_from <= :n AND (valid_to IS NULL OR valid_to > :n)"
            ),
            {"u": user_id, "r": list(roles), "n": at},
        )
    }


def scope_for(
    conn: Connection,
    authorizer: Authorizer,
    user: HumanPrincipal,
    at: datetime,
    everyone_permission: str,
) -> Scope:
    """HR (and System Admin, who passes every HR permission) and the CEO: everyone. Otherwise the
    projects the person leads today; a Project Manager or Executive may download, for the projects
    where they hold that role."""
    if is_ceo(authorizer, user.user_id) or has_permission(authorizer, user, everyone_permission):
        return Scope(None, {}, True, None)
    led = _led(conn, user.user_id, LEAD_ROLES, at)
    if not led:
        raise forbidden(
            "Only a Team Lead, Project Manager, Executive, HR or System Admin can see this."
        )
    managed = set(_led(conn, user.user_id, DOWNLOAD_ROLES, at))
    return Scope(set(led), led, bool(managed), managed or None)


def download_scope(scope: Scope, project_code: str | None) -> set[str] | None:
    if not scope.can_download:
        raise forbidden(NO_DOWNLOAD)
    if scope.download_projects is None:
        return None
    if project_code and project_code not in scope.download_projects:
        raise forbidden(
            "You can download only the projects where you are the Project Manager or Executive."
        )
    return scope.download_projects


def period(start: str | None, end: str | None, today: date) -> tuple[date, date]:
    """From and to (inclusive). The end may be after today (a month still running); it is counted
    to today."""
    try:
        first = date.fromisoformat(start) if start else today.replace(day=1)
        last = date.fromisoformat(end) if end else today
    except ValueError as exc:
        raise ApiError(422, "HR_VALIDATION_FAILED", "Dates must look like 2026-11-05.") from exc
    if last < first:
        raise ApiError(422, "HR_VALIDATION_FAILED", "The end date is before the start date.")
    if first > today:
        raise ApiError(422, "HR_VALIDATION_FAILED", "The period cannot start in the future.")
    if (last - first).days >= ar.MAX_RANGE_DAYS:
        raise ApiError(
            422, "HR_VALIDATION_FAILED", f"Choose at most {ar.MAX_RANGE_DAYS} days at a time."
        )
    return first, last


def _project_label(conn: Connection, project_code: str | None, names: dict[str, str | None]) -> str:
    if not project_code:
        return "All projects" if not names else "All my projects"
    if names.get(project_code):
        return str(names[project_code])
    found = conn.execute(
        text("SELECT project_name FROM hr.work_assignment WHERE project_code = :c LIMIT 1"),
        {"c": project_code},
    ).scalar()
    return str(found or project_code)


def _who(conn: Connection, user_id: str) -> str:
    name = conn.execute(
        text("SELECT full_name FROM hr.employee WHERE security_user_id = CAST(:u AS uuid)"),
        {"u": user_id},
    ).scalar()
    return str(name) if name else "System Admin"


def _file(content: bytes, name: str) -> Response:
    return Response(
        content=content,
        media_type=XLSX,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
        },
    )


def _projects_seen(people: list[ar.Person], scope: Scope) -> list[dict[str, Any]]:
    seen: dict[str, str | None] = dict(scope.names)
    for p in people:
        for code, name in p.projects.items():
            if scope.projects is None or code in scope.projects:
                seen[code] = name
    return [
        {"projectCode": c, "projectName": n}
        for c, n in sorted(seen.items(), key=lambda kv: str(kv[1] or kv[0]))
    ]


# ---- attendance ---------------------------------------------------------------------------


def _register(
    conn: Connection,
    first: date,
    last: date,
    now: datetime,
    projects: set[str] | None,
    code: str | None,
) -> ar.Register:
    return ar.build(
        conn,
        first,
        last,
        now=now,
        values=cfg.load_all(conn),
        projects=projects,
        project_code=code or None,
    )


@router.get("/registers/attendance")
def attendance_register(
    start: Annotated[str | None, Query(alias="from", max_length=10)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=10)] = None,
    project_code: Annotated[str | None, Query(alias="projectCode", max_length=60)] = None,
    user: HumanPrincipal = Depends(current_user),
    authorizer: Authorizer = Depends(get_authorizer),
    clock: Clock = Depends(get_clock),
    conn: Connection = Depends(get_conn),
) -> dict[str, Any]:
    """The register on screen: each person's days (code and hours) and totals."""
    now = clock()
    first, last = period(start, end, ist_date(now))
    scope = scope_for(conn, authorizer, user, now, perm.HR_ATTENDANCE_READ_ALL)
    if project_code and scope.projects is not None and project_code not in scope.projects:
        raise forbidden("You do not lead that project.")
    reg = _register(conn, first, last, now, scope.projects, project_code)
    return {
        "from": first.isoformat(),
        "to": last.isoformat(),
        "countedTo": reg.counted_to.isoformat(),
        "days": [d.isoformat() for d in reg.days],
        "canDownload": scope.can_download,
        "projects": _projects_seen(reg.people, scope),
        "legend": [{"code": c, "meaning": m} for c, m in ar.LEGEND],
        "swaps": ar.visible_swaps(reg),
        "people": [
            {
                "employeeId": p.employee_id,
                "employeeCode": p.employee_code,
                "employeeName": p.name,
                "designation": p.designation,
                "projects": [
                    {"projectCode": c, "projectName": n} for c, n in sorted(p.projects.items())
                ],
                "joined": p.joined.isoformat() if p.joined else None,
                "lastDay": p.last_day.isoformat() if p.last_day else None,
                "totals": p.totals(),
                "days": [
                    {
                        "date": m.day.isoformat(),
                        "code": m.code,
                        "meaning": m.meaning,
                        "minutes": m.minutes,
                        "note": m.note or None,
                    }
                    for m in p.marks
                ],
            }
            for p in reg.people
        ],
    }


@router.get("/registers/attendance/download", dependencies=[Depends(night_file_download)])
def attendance_register_download(
    request: Request,
    start: Annotated[str | None, Query(alias="from", max_length=10)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=10)] = None,
    project_code: Annotated[str | None, Query(alias="projectCode", max_length=60)] = None,
    user: HumanPrincipal = Depends(current_user),
    authorizer: Authorizer = Depends(get_authorizer),
    clock: Clock = Depends(get_clock),
    conn: Connection = Depends(get_conn),
) -> Response:
    now = clock()
    first, last = period(start, end, ist_date(now))
    scope = scope_for(conn, authorizer, user, now, perm.HR_ATTENDANCE_READ_ALL)
    projects = download_scope(scope, project_code)
    reg = _register(conn, first, last, now, projects, project_code)
    content = rx.attendance_workbook(
        reg,
        project_label=_project_label(conn, project_code, scope.names),
        generated_at=now,
        generated_by=_who(conn, user.user_id),
    )
    record_audit(
        conn,
        actor_user_id=user.user_id,
        action="ATTENDANCE_REGISTER_DOWNLOADED",
        entity_type="attendance_register",
        entity_id=f"{first.isoformat()}..{last.isoformat()}",
        changes={"projectCode": project_code, "employees": len(reg.people)},
        request=request,
    )
    return _file(content, f"attendance-register-{first.isoformat()}-to-{last.isoformat()}.xlsx")


# ---- reimbursements -----------------------------------------------------------------------

APPROVED = ("APPROVED", "HANDED_TO_PAYROLL", "PAID")
WAITING = ("SUBMITTED", "CORRECTION_REQUESTED")


def _money(value: Decimal) -> float:
    return float(round(value, 2))


def _stamp(moment: datetime | None) -> str | None:
    return to_ist(moment).strftime("%Y-%m-%d %H:%M") if moment else None


def claims_register_data(
    conn: Connection, first: date, last: date, projects: set[str] | None, project_code: str | None
) -> dict[str, Any]:
    people = ar.members(conn, first, last, projects=projects, project_code=project_code or None)
    by_id = {p.employee_id: p for p in people}
    categories = [
        (str(r[0]), str(r[1]))
        for r in conn.execute(
            text("SELECT category_code, label FROM hr.claim_category ORDER BY sort_order, label")
        )
    ]
    labels = dict(categories)
    rows = (
        conn.execute(
            text(
                "SELECT c.*, (SELECT count(*) FROM hr.claim_receipt r WHERE r.claim_id = c.claim_id"
                " AND r.removed_at IS NULL) AS receipts FROM hr.claim c"
                " WHERE c.employee_id = ANY(CAST(:ids AS uuid[]))"
                " AND c.expense_date >= :a AND c.expense_date <= :b"
                " ORDER BY c.expense_date, c.submitted_at"
            ),
            {"ids": list(by_id), "a": first, "b": last},
        )
        .mappings()
        .all()
        if by_id
        else []
    )
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    counts: dict[str, int] = defaultdict(int)
    by_category: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    claims: list[dict[str, Any]] = []
    for r in rows:
        eid = str(r["employee_id"])
        p = by_id[eid]
        amount = Decimal(r["amount"])
        status = r["status"]
        if status != "CANCELLED":
            counts[eid] += 1
            totals[eid]["claimed"] += amount
        if status in APPROVED:
            totals[eid]["approved"] += amount
        if status == "PAID":
            totals[eid]["paid"] += amount
        if status in WAITING:
            totals[eid]["waiting"] += amount
        if status == "REJECTED":
            totals[eid]["rejected"] += amount
        if status not in ("CANCELLED", "REJECTED"):
            by_category[eid][r["category_code"]] += amount
        stage = (
            r["stage_plan"][r["stage_index"]]
            if status == "SUBMITTED" and r["stage_index"] < len(r["stage_plan"])
            else None
        )
        claims.append(
            {
                "claimId": str(r["claim_id"]),
                "employeeId": eid,
                "employeeCode": p.employee_code,
                "employeeName": p.name,
                "projects": rx.project_names(p.projects),
                "expenseDate": r["expense_date"].isoformat(),
                "category": r["category_code"],
                "categoryLabel": labels.get(r["category_code"], r["category_code"]),
                "description": r["description"],
                "distanceKm": float(r["distance_km"]) if r["distance_km"] is not None else None,
                "amount": _money(amount),
                "status": status,
                "waitingFor": STAGE_LABELS.get(stage) if stage else None,
                "payrollMonth": r["payroll_month"].isoformat()[:7],
                "receipts": int(r["receipts"] or 0),
                "submittedAt": r["submitted_at"].isoformat(),
                "submittedAtText": _stamp(r["submitted_at"]),
                "decidedAtText": _stamp(r["decided_at"]),
            }
        )
    summary = []
    for p in people:
        t = totals.get(p.employee_id, {})
        summary.append(
            {
                "employeeId": p.employee_id,
                "employeeCode": p.employee_code,
                "employeeName": p.name,
                "projects": rx.project_names(p.projects),
                "projectCodes": sorted(p.projects),
                "totals": {
                    "count": counts.get(p.employee_id, 0),
                    **{
                        k: _money(t.get(k, Decimal(0)))
                        for k in ("claimed", "approved", "paid", "waiting", "rejected")
                    },
                },
                "byCategory": {k: _money(v) for k, v in by_category.get(p.employee_id, {}).items()},
            }
        )
    return {"people": summary, "claims": claims, "categories": categories, "members": people}


@router.get("/registers/claims")
def claims_register(
    start: Annotated[str | None, Query(alias="from", max_length=10)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=10)] = None,
    project_code: Annotated[str | None, Query(alias="projectCode", max_length=60)] = None,
    only_with_claims: Annotated[bool, Query(alias="onlyWithClaims")] = False,
    user: HumanPrincipal = Depends(current_user),
    authorizer: Authorizer = Depends(get_authorizer),
    clock: Clock = Depends(get_clock),
    conn: Connection = Depends(get_conn),
) -> dict[str, Any]:
    now = clock()
    first, last = period(start, end, ist_date(now))
    scope = scope_for(conn, authorizer, user, now, perm.HR_CLAIM_REVIEW)
    if project_code and scope.projects is not None and project_code not in scope.projects:
        raise forbidden("You do not lead that project.")
    data = claims_register_data(conn, first, last, scope.projects, project_code)
    people = data["people"]
    if only_with_claims:
        people = [p for p in people if p["totals"]["count"]]
    grand = {
        k: round(sum(p["totals"][k] for p in data["people"]), 2)
        for k in ("count", "claimed", "approved", "paid", "waiting", "rejected")
    }
    return {
        "from": first.isoformat(),
        "to": last.isoformat(),
        "canDownload": scope.can_download,
        "projects": _projects_seen(data["members"], scope),
        "categories": [{"code": c, "label": label} for c, label in data["categories"]],
        "summary": grand,
        "people": people,
        "claims": [
            {k: v for k, v in c.items() if k not in ("submittedAtText", "decidedAtText")}
            for c in data["claims"]
        ],
    }


@router.get("/registers/claims/download", dependencies=[Depends(night_file_download)])
def claims_register_download(
    request: Request,
    start: Annotated[str | None, Query(alias="from", max_length=10)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=10)] = None,
    project_code: Annotated[str | None, Query(alias="projectCode", max_length=60)] = None,
    user: HumanPrincipal = Depends(current_user),
    authorizer: Authorizer = Depends(get_authorizer),
    clock: Clock = Depends(get_clock),
    conn: Connection = Depends(get_conn),
) -> Response:
    now = clock()
    first, last = period(start, end, ist_date(now))
    scope = scope_for(conn, authorizer, user, now, perm.HR_CLAIM_REVIEW)
    projects = download_scope(scope, project_code)
    data = claims_register_data(conn, first, last, projects, project_code)
    used = {c["category"] for c in data["claims"]}
    content = rx.claims_workbook(
        first,
        last,
        data["people"],
        data["claims"],
        [(c, label) for c, label in data["categories"] if c in used],
        project_label=_project_label(conn, project_code, scope.names),
        generated_at=now,
        generated_by=_who(conn, user.user_id),
    )
    record_audit(
        conn,
        actor_user_id=user.user_id,
        action="CLAIMS_REGISTER_DOWNLOADED",
        entity_type="claims_register",
        entity_id=f"{first.isoformat()}..{last.isoformat()}",
        changes={"projectCode": project_code, "claims": len(data["claims"])},
        request=request,
    )
    return _file(content, f"reimbursement-register-{first.isoformat()}-to-{last.isoformat()}.xlsx")
