from datetime import date, datetime, timedelta, timezone
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, func  # noqa: F401 — delete used in update_project
from sqlalchemy.orm import selectinload

from ..core.dependencies import get_db, get_current_user, require_founder_ceo, is_privileged
from ..core.database import not_deleted
from ..common.workflow import (
    DELIVERY_MAX_STAGE,
    DELIVERY_MIN_STAGE,
    HANDOVER_PHASE,
    WARRANTY_DEFAULT_DAYS,
)
from ..models import (
    Project,
    User,
    ProjectWorker,
    ProjectStatusEvent,
    ProjectFeatureEvent,
    ProjectChecklistEvent,
    RecurringInvoice,
    ProjectFeature,
    ProjectFeatureDoc,
    ProjectDocument,
    ProjectPhaseNote,
    Engagement,
)
from ..schemas import (
    ProjectResponse,
    ProjectCreate,
    ProjectUpdate,
    ProjectMilestoneRequest,
    ProjectClientAdd,
    ProjectClientBrief,
    ProjectProrataResponse,
    ProjectGoLiveRequest,
    ProjectInvoiceCreateResponse,
    UserResponse,
    ProjectChecklistItemResponse,
    ProjectPhaseNoteResponse,
    ProjectPhaseNoteUpdate,
    ProjectDeliveryDetailResponse,
    ProjectFeatureCreate,
    ProjectFeatureUpdate,
    ProjectFeatureResponse,
    ProjectFeatureDocCreate,
    ProjectFeatureDocResponse,
    ProjectDocumentResponse,
    ProjectDocumentUpdate,
)
from ..services.project_status import (
    apply_status_fields,
    assert_can_complete,
    assert_transition,
)
from ..services.feature_status import (
    CLIENT_VISIBLE as CLIENT_VISIBLE_FEATURE_STATUSES,
    CR_STATUSES as FEATURE_STATUSES,
    REQUEST_TYPES as FEATURE_REQUEST_TYPES,
    assert_transition as assert_feature_transition,
    normalize_status as normalize_feature_status,
)
from ..services.audit import snapshot_entity, write_audit
from ..services.client_project import (
    add_client_to_project,
    create_project as create_project_record,
    delete_project as delete_project_record,
    project_has_client,
    remove_client_from_project,
    set_project_clients,
)
from ..services.project_visibility import client_is_on_project, projects_visible_to_client
from ..models import Invoice, InvoiceItem
from ..services.project_money import AMC_TYPES, ledger_for
from ..services.project_delivery import (
    checklist_progress,
    ensure_project_checklist,
    phase_name,
    sync_engagement_from_project,
)
from ..services.project_files import (
    DOC_KINDS,
    delete_stored,
    read_stored,
    save_project_upload,
)
from ..services.maintenance_billing import (
    create_prorata_invoice,
    create_project_amount_invoice,
    upsert_project_maintenance,
)

router = APIRouter(prefix="/projects", tags=["Projects"])

FEATURE_PRIORITIES = {"low", "medium", "high", "urgent"}


async def _next_cr_number(db: AsyncSession) -> str:
    year = date.today().year
    prefix = f"CR-{year}-"
    result = await db.execute(
        select(func.count())
        .select_from(ProjectFeature)
        .where(ProjectFeature.cr_number.like(f"{prefix}%"))
    )
    n = int(result.scalar() or 0) + 1
    return f"{prefix}{n:04d}"


def sanitize_project_for_role(
    project: Project,
    role: str,
    *,
    invoiced_paise: Optional[int] = None,
    paid_paise: Optional[int] = None,
    outstanding_paise: Optional[int] = None,
    outstanding_development_paise: Optional[int] = None,
    outstanding_maintenance_paise: Optional[int] = None,
) -> ProjectResponse:
    # Build from scalar fields only — ORM `clients`/`workers` are not ProjectClientBrief/UserResponse
    linked = list(getattr(project, "clients", None) or [])
    if not linked and project.client:
        linked = [project.client]
    resp = ProjectResponse.model_validate(
        {
            "id": project.id,
            "name": project.name,
            "client_id": project.client_id,
            "description": project.description,
            "start_date": project.start_date,
            "end_date": project.end_date,
            "budget_paise": project.budget_paise,
            "development_days": getattr(project, "development_days", None),
            "advance_invoice_id": getattr(project, "advance_invoice_id", None),
            "balance_invoice_id": getattr(project, "balance_invoice_id", None),
            "go_live_at": getattr(project, "go_live_at", None),
            "status": project.status,
            "status_reason": getattr(project, "status_reason", None),
            "reopened_at": getattr(project, "reopened_at", None),
            "reopened_by": getattr(project, "reopened_by", None),
            "development_completed_at": getattr(project, "development_completed_at", None),
            "development_completed_by": getattr(project, "development_completed_by", None),
            "client_accepted_at": getattr(project, "client_accepted_at", None),
            "client_accepted_by": getattr(project, "client_accepted_by", None),
            "project_closed_at": getattr(project, "project_closed_at", None),
            "project_closed_by": getattr(project, "project_closed_by", None),
            "closed_reason": getattr(project, "closed_reason", None),
            "delivery_phase": getattr(project, "delivery_phase", None) or 5,
            "engagement_id": getattr(project, "engagement_id", None),
            "created_at": project.created_at,
            "updated_at": project.updated_at,
            "clients": [],
            "client_ids": [],
            "workers": [],
        }
    )
    # Release-1: API still exposes client_id, but is_primary comes from M2M when present.
    primary_id = project.client_id
    for c in linked:
        # Client ORM objects may carry transient _is_primary from loader
        if getattr(c, "_is_primary", None) is True:
            primary_id = c.id
            break
    resp.clients = [
        ProjectClientBrief(
            id=c.id,
            name=c.name,
            is_primary=(c.id == primary_id),
        )
        for c in linked
    ]
    resp.client_id = primary_id
    resp.client_ids = [c.id for c in linked] or ([primary_id] if primary_id else [])
    primary_client = next((c for c in linked if c.id == primary_id), None)
    resp.client_name = (
        primary_client.name if primary_client else (
            project.client.name if project.client else (linked[0].name if linked else None)
        )
    )
    resp.workers = [UserResponse.model_validate(w) for w in project.workers]
    resp.delivery_phase = getattr(project, "delivery_phase", None) or 5
    resp.delivery_phase_name = phase_name(resp.delivery_phase)
    resp.engagement_id = getattr(project, "engagement_id", None)
    resp.development_days = getattr(project, "development_days", None)
    resp.advance_paise = 0
    resp.advance_invoice_id = getattr(project, "advance_invoice_id", None)
    resp.balance_invoice_id = getattr(project, "balance_invoice_id", None)
    resp.go_live_at = getattr(project, "go_live_at", None)
    budget = int(getattr(project, "budget_paise", 0) or 0)
    invoiced = int(invoiced_paise or 0)
    paid = int(paid_paise or 0)
    outstanding = int(outstanding_paise or 0)
    outstanding_dev = int(outstanding_development_paise or 0)
    outstanding_mnt = int(outstanding_maintenance_paise or 0)
    # balance_paise / remaining_paise = still to raise development bills
    resp.balance_paise = max(budget - invoiced, 0)
    resp.invoiced_paise = invoiced
    resp.remaining_paise = max(budget - invoiced, 0)
    resp.paid_paise = paid
    resp.outstanding_paise = outstanding
    resp.outstanding_development_paise = outstanding_dev
    resp.outstanding_maintenance_paise = outstanding_mnt

    # Maintenance billing status
    if getattr(project, "recurring_invoices", None) and len(project.recurring_invoices) > 0:
        rec = project.recurring_invoices[0]
        resp.maintenance_status = "active" if rec.active else "paused"
        resp.maintenance_amount_paise = rec.amount_paise
        resp.maintenance_send_day = rec.send_day
        resp.maintenance_due_after_days = rec.due_after_days
        resp.maintenance_next_run_date = rec.next_run_date
    else:
        resp.maintenance_status = "none"

    # Hide budget/advance from worker role
    if role == "worker":
        resp.budget_paise = None
        resp.advance_paise = None
        resp.balance_paise = None
        resp.invoiced_paise = None
        resp.remaining_paise = None
        resp.paid_paise = None
        resp.outstanding_paise = None
        resp.outstanding_development_paise = None
        resp.outstanding_maintenance_paise = None
        resp.maintenance_amount_paise = None
    return resp


def _is_amc_kind(kind: Optional[str]) -> bool:
    lk = (kind or "").strip().lower()
    return lk in AMC_TYPES or lk in ("maintenance", "amc", "mnt")


def _line_split(
    line_amounts_by_kind: list[tuple[Optional[str], int]],
) -> tuple[int, int]:
    """Return (development_line_paise, maintenance_line_paise)."""
    dev = 0
    mnt = 0
    for kind, amt in line_amounts_by_kind:
        a = max(0, int(amt or 0))
        if a <= 0:
            continue
        if _is_amc_kind(kind):
            mnt += a
        else:
            dev += a
    return dev, mnt


def _dev_invoiced_from_invoice(
    *,
    ledger: str,
    invoice_type: str,
    subtotal: int,
    line_amounts_by_kind: list[tuple[Optional[str], int]],
) -> int:
    """Development share that counts toward project budget / still-to-bill."""
    led = (ledger or "").strip().lower() or ledger_for(invoice_type or "")
    itype = (invoice_type or "").strip().lower()
    if led == "maintenance" or itype in AMC_TYPES:
        return 0
    if led == "mixed" or itype == "mixed" or (
        line_amounts_by_kind
        and len({(k or "").strip().lower() for k, _ in line_amounts_by_kind if k}) > 1
    ):
        dev, _mnt = _line_split(line_amounts_by_kind)
        return dev
    return max(0, int(subtotal or 0))


def _outstanding_split(
    *,
    ledger: str,
    invoice_type: str,
    outstanding: int,
    subtotal: int,
    line_amounts_by_kind: list[tuple[Optional[str], int]],
) -> tuple[int, int]:
    """Split unpaid amount into (development, maintenance)."""
    if outstanding <= 0:
        return 0, 0
    led = (ledger or "").strip().lower() or ledger_for(invoice_type or "")
    itype = (invoice_type or "").strip().lower()
    if led == "maintenance" or itype in AMC_TYPES:
        return 0, outstanding
    if led == "development" and itype != "mixed":
        return outstanding, 0

    dev_lines, mnt_lines = _line_split(line_amounts_by_kind)
    parts = dev_lines + mnt_lines
    if parts <= 0:
        # Fallback: mixed without line kinds → treat as development
        if led == "mixed" or itype == "mixed":
            return outstanding, 0
        return outstanding, 0

    # Allocate unpaid by line share of ex-GST subtotal (prefer lines sum; else invoice subtotal)
    base = parts if parts > 0 else max(1, int(subtotal or 0))
    dev_share = int(round(outstanding * (dev_lines / base))) if base else 0
    dev_share = max(0, min(outstanding, dev_share))
    mnt_share = outstanding - dev_share
    return dev_share, mnt_share


async def _project_money_map(db: AsyncSession, project_ids: List[str]) -> dict:
    """Per-project money: development invoiced, paid received, balance due.

    - invoiced: development share (ex-GST), including mixed-invoice line items
    - paid / outstanding: across development + maintenance invoices (incl. GST totals)
    - outstanding_development / outstanding_maintenance: unpaid split for UI hints
    Excludes cancelled/void/deleted and credit/debit/late-fee docs.
    """
    empty = {
        "invoiced": 0,
        "paid": 0,
        "outstanding": 0,
        "outstanding_development": 0,
        "outstanding_maintenance": 0,
    }
    if not project_ids:
        return {}
    rows = (
        await db.execute(
            select(
                Invoice.id,
                Invoice.project_id,
                Invoice.ledger,
                Invoice.status,
                Invoice.invoice_type,
                Invoice.subtotal_paise,
                Invoice.total_paise,
                Invoice.amount_paid_paise,
            ).where(
                Invoice.project_id.in_(project_ids),
                not_deleted(Invoice),
                Invoice.status.notin_(["cancelled", "void"]),
                Invoice.invoice_type.notin_(["credit_note", "debit_note", "late_fee"]),
            )
        )
    ).all()
    invoice_ids = [r[0] for r in rows]
    lines_by_invoice: dict[str, list[tuple[Optional[str], int]]] = {iid: [] for iid in invoice_ids}
    if invoice_ids:
        line_rows = (
            await db.execute(
                select(
                    InvoiceItem.invoice_id,
                    InvoiceItem.line_kind,
                    InvoiceItem.amount_paise,
                ).where(
                    InvoiceItem.invoice_id.in_(invoice_ids),
                    not_deleted(InvoiceItem),
                )
            )
        ).all()
        for inv_id, kind, amt in line_rows:
            lines_by_invoice.setdefault(inv_id, []).append((kind, int(amt or 0)))

    out: dict = {pid: dict(empty) for pid in project_ids}
    for inv_id, pid, ledger, status, itype, subtotal, total, amount_paid in rows:
        if pid not in out:
            out[pid] = dict(empty)
        total_i = int(total or 0)
        paid_i = int(amount_paid or 0)
        if (status or "") == "paid" and paid_i <= 0 and total_i > 0:
            paid_i = total_i
        paid_i = max(0, min(paid_i, total_i)) if total_i > 0 else max(0, paid_i)
        outstanding_i = max(total_i - paid_i, 0)
        lines = lines_by_invoice.get(inv_id, [])
        out[pid]["invoiced"] += _dev_invoiced_from_invoice(
            ledger=ledger or "",
            invoice_type=itype or "",
            subtotal=int(subtotal or 0),
            line_amounts_by_kind=lines,
        )
        out[pid]["paid"] += paid_i
        out[pid]["outstanding"] += outstanding_i
        d_share, m_share = _outstanding_split(
            ledger=ledger or "",
            invoice_type=itype or "",
            outstanding=outstanding_i,
            subtotal=int(subtotal or 0),
            line_amounts_by_kind=lines,
        )
        out[pid]["outstanding_development"] += d_share
        out[pid]["outstanding_maintenance"] += m_share
    return out


async def _sanitize_project(
    db: AsyncSession, project: Project, role: str
) -> ProjectResponse:
    money = (await _project_money_map(db, [project.id])).get(
        project.id,
        {
            "invoiced": 0,
            "paid": 0,
            "outstanding": 0,
            "outstanding_development": 0,
            "outstanding_maintenance": 0,
        },
    )
    return sanitize_project_for_role(
        project,
        role,
        invoiced_paise=money["invoiced"],
        paid_paise=money["paid"],
        outstanding_paise=money["outstanding"],
        outstanding_development_paise=money["outstanding_development"],
        outstanding_maintenance_paise=money["outstanding_maintenance"],
    )


async def _load_project(db: AsyncSession, project_id: str, *extra_opts) -> Project:
    opts = [
        selectinload(Project.client),
        selectinload(Project.clients),
        selectinload(Project.workers),
        selectinload(Project.recurring_invoices),
        *extra_opts,
    ]
    stmt = (
        select(Project)
        .options(*opts)
        .where(Project.id == project_id, not_deleted(Project))
    )
    project = (await db.execute(stmt)).scalars().first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return project


async def _assert_project_access(
    project: Project, user: User, *, db: AsyncSession, write: bool = False
) -> None:
    if is_privileged(user.role):
        return
    if user.role == "worker":
        if user.id not in [w.id for w in project.workers]:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
        return
    if user.role == "client":
        if write or not await client_is_on_project(db, project.id, user.client_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

@router.get("", response_model=List[ProjectResponse])
async def list_projects(
    status_filter: Optional[str] = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    stmt = (
        select(Project)
        .options(
            selectinload(Project.client),
            selectinload(Project.clients),
            selectinload(Project.workers),
            selectinload(Project.recurring_invoices)
        )
        .where(not_deleted(Project))
        .order_by(Project.created_at.desc())
    )

    if current_user.role == "worker":
        # Workers see only projects assigned to them
        stmt = stmt.join(Project.workers).where(User.id == current_user.id)
    elif current_user.role == "client":
        # Clients see projects they are linked to (M2M via project_clients)
        if not current_user.client_id:
            return []
        stmt = stmt.where(projects_visible_to_client(current_user.client_id))
    elif not is_privileged(current_user.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    if status_filter and status_filter != "all":
        stmt = stmt.where(Project.status == status_filter)

    res = await db.execute(stmt)
    projects = res.scalars().all()
    money_map = await _project_money_map(db, [p.id for p in projects])
    return [
        sanitize_project_for_role(
            p,
            current_user.role,
            invoiced_paise=money_map.get(p.id, {}).get("invoiced", 0),
            paid_paise=money_map.get(p.id, {}).get("paid", 0),
            outstanding_paise=money_map.get(p.id, {}).get("outstanding", 0),
            outstanding_development_paise=money_map.get(p.id, {}).get(
                "outstanding_development", 0
            ),
            outstanding_maintenance_paise=money_map.get(p.id, {}).get(
                "outstanding_maintenance", 0
            ),
        )
        for p in projects
    ]

@router.get("/{project_id}/money")
async def project_money(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Live development and maintenance figures. Invoices are the only source."""
    from ..services.project_money import summarize_invoices

    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    invoices = (
        await db.execute(
            select(Invoice)
            .options(selectinload(Invoice.items))
            .where(
                Invoice.project_id == project.id,
                not_deleted(Invoice),
            )
        )
    ).scalars().all()
    summary = summarize_invoices(project, invoices)
    if current_user.role == "worker":
        return {"development": None, "maintenance": None, "variance": None}
    return summary


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    return await _sanitize_project(db, project, current_user.role)


@router.post("/{project_id}/clients", response_model=ProjectResponse)
async def link_project_client(
    project_id: str,
    payload: ProjectClientAdd,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    await add_client_to_project(db, project_id, payload.client_id)
    await write_audit(
        db,
        current_user,
        "project_clients",
        project_id,
        "membership_add",
        after={"client_id": payload.client_id, "project_id": project_id},
        request=request,
    )
    await db.commit()
    project = await _load_project(db, project_id)
    return sanitize_project_for_role(project, "founder_ceo")


@router.delete("/{project_id}/clients/{client_id}", response_model=ProjectResponse)
async def unlink_project_client(
    project_id: str,
    client_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    await remove_client_from_project(db, project_id, client_id)
    await write_audit(
        db,
        current_user,
        "project_clients",
        project_id,
        "membership_remove",
        before={"client_id": client_id, "project_id": project_id},
        request=request,
    )
    await db.commit()
    project = await _load_project(db, project_id)
    return sanitize_project_for_role(project, "founder_ceo")

@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    payload: ProjectCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo)
):
    project = await create_project_record(
        db,
        name=payload.name,
        client_ids=payload.client_ids,
        client_id=payload.client_id,
        description=payload.description,
        budget_paise=payload.budget_paise or 0,
        development_days=payload.development_days,
        status="lead",
        delivery_phase=5,
    )
    from ..services.client_project import resolve_primary_client_id

    primary_id = await resolve_primary_client_id(db, project.id) or project.client_id
    await ensure_project_checklist(db, project, done_through_stage=0)

    if payload.worker_ids:
        for w_id in payload.worker_ids:
            w_res = await db.execute(select(User).where(User.id == w_id, User.role == "worker"))
            if w_res.scalars().first():
                db.add(ProjectWorker(project_id=project.id, user_id=w_id))

    # Maintenance is saved here. The first bill is created on Go Live, not on create.
    if payload.maintenance and payload.maintenance.amount_paise > 0:
        m = payload.maintenance
        send_day = min(max(1, m.send_day), 28)

        rec = RecurringInvoice(
            client_id=primary_id,
            project_id=project.id,
            amount_paise=m.amount_paise,
            send_day=send_day,
            due_after_days=m.due_after_days or 5,
            reminder_every_days=m.reminder_every_days or 2,
            starts_on=date.today(),
            ends_on=m.ends_on,
            day_of_month=send_day,
            next_run_date=date(2099, 1, 1),
            active=True,
            notes=m.notes or f"Monthly maintenance for {payload.name}",
            line_items_template=[{
                "description": f"{payload.name} - Monthly Maintenance",
                "quantity": 1,
                "unit_rate_paise": m.amount_paise
            }]
        )
        db.add(rec)

    await write_audit(
        db,
        current_user,
        "projects",
        project.id,
        "create",
        after=snapshot_entity(project, ["name", "status", "client_id", "budget_paise"]),
        request=request,
    )
    await db.commit()

    created_prj = await _load_project(db, project.id)
    return sanitize_project_for_role(created_prj, "founder_ceo")


@router.post("/{project_id}/start", response_model=ProjectResponse)
async def start_project(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    """Start a not-started project: today + development days becomes the deadline."""
    project = await _load_project(db, project_id)
    if project.status != "lead":
        raise HTTPException(status_code=400, detail="This project has already started")
    days = int(project.development_days or 0)
    if days <= 0:
        raise HTTPException(
            status_code=400,
            detail="Set the development duration before starting this project",
        )
    today = date.today()
    project.start_date = today
    project.end_date = today + timedelta(days=days)
    await _apply_project_status_change(
        db,
        project,
        new_status="running",
        current_user=current_user,
        privileged=True,
        reason="Project started",
    )
    await write_audit(
        db,
        current_user,
        "projects",
        project.id,
        "update",
        after={"status": "running", "start_date": str(today)},
        request=request,
    )
    await db.commit()
    project = await _load_project(db, project_id)
    return sanitize_project_for_role(project, "founder_ceo")


@router.get("/{project_id}/documents", response_model=List[ProjectDocumentResponse])
async def list_project_documents(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    rows = (
        await db.execute(
            select(ProjectDocument)
            .where(ProjectDocument.project_id == project_id)
            .order_by(ProjectDocument.created_at.desc())
        )
    ).scalars().all()
    return [ProjectDocumentResponse.model_validate(row) for row in rows]


@router.post("/{project_id}/documents", response_model=ProjectDocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_project_document(
    project_id: str,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    doc_kind: str = Form("other"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id)
    kind = doc_kind if doc_kind in DOC_KINDS else "other"
    stored, original, content_type, size = await save_project_upload(project.id, file)
    label = (title or "").strip() or {
        "quotation": "Quotation",
        "agreement": "Agreement",
        "other": "Other",
    }[kind]
    doc = ProjectDocument(
        project_id=project.id,
        title=label,
        description=(description or "").strip() or None,
        original_filename=original,
        stored_filename=stored,
        content_type=content_type,
        size_bytes=size,
        doc_kind=kind,
        uploaded_by=current_user.id,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return ProjectDocumentResponse.model_validate(doc)


@router.patch("/{project_id}/documents/{doc_id}", response_model=ProjectDocumentResponse)
async def update_project_document(
    project_id: str,
    doc_id: str,
    payload: ProjectDocumentUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo),
):
    await _load_project(db, project_id)
    doc = (
        await db.execute(
            select(ProjectDocument).where(
                ProjectDocument.id == doc_id,
                ProjectDocument.project_id == project_id,
                not_deleted(ProjectDocument),
            )
        )
    ).scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    data = payload.model_dump(exclude_unset=True)
    if "title" in data:
        title = (data["title"] or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title is required")
        doc.title = title
    if "description" in data:
        desc = data["description"]
        doc.description = (desc or "").strip() or None
    if "doc_kind" in data and data["doc_kind"] is not None:
        kind = data["doc_kind"]
        doc.doc_kind = kind if kind in DOC_KINDS else doc.doc_kind

    await db.commit()
    await db.refresh(doc)
    return ProjectDocumentResponse.model_validate(doc)


@router.get("/{project_id}/documents/{doc_id}/file")
async def download_project_document(
    project_id: str,
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    doc = (
        await db.execute(
            select(ProjectDocument).where(
                ProjectDocument.id == doc_id,
                ProjectDocument.project_id == project_id,
                not_deleted(ProjectDocument),
            )
        )
    ).scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    from ..services.file_mime import inline_content_disposition, resolve_media_type

    data = read_stored(project_id, doc.stored_filename)
    filename = (doc.original_filename or "document").replace('"', "")
    media = resolve_media_type(doc.content_type, doc.original_filename, doc.stored_filename)
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": inline_content_disposition(filename)},
    )


@router.delete("/{project_id}/documents/{doc_id}", status_code=status.HTTP_200_OK)
async def delete_project_document(
    project_id: str,
    doc_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    await _load_project(db, project_id)
    doc = (
        await db.execute(
            select(ProjectDocument).where(
                ProjectDocument.id == doc_id,
                ProjectDocument.project_id == project_id,
                not_deleted(ProjectDocument),
            )
        )
    ).scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    # Soft-delete: keep file on disk for history; do not unlink yet
    doc.soft_delete()
    await write_audit(
        db,
        current_user,
        "project_documents",
        doc.id,
        "soft_delete",
        after={"deleted": True, "project_id": project_id},
        request=request,
    )
    await db.commit()
    return {"message": "Document archived"}


@router.post("/{project_id}/maintenance/toggle", response_model=ProjectResponse)
async def toggle_project_maintenance(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo)
):
    project = await _load_project(db, project_id)

    if not project.recurring_invoices or len(project.recurring_invoices) == 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No recurring maintenance configured for this project")

    rec = project.recurring_invoices[0]
    rec.active = not rec.active
    await db.commit()
    await db.refresh(rec)
    return sanitize_project_for_role(project, "founder_ceo")


@router.post("/{project_id}/go-live", response_model=ProjectProrataResponse)
async def go_live_project(
    project_id: str,
    payload: ProjectGoLiveRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo),
):
    """Idempotent Go Live: set go_live_at, create+email prorata MIN (inclusive of go-live day)."""
    from ..services.scheduler import _dispatch_invoice_email

    project = await _load_project(db, project_id)
    go_live_date = payload.go_live_date or date.today()

    # Already live → return existing stub, do not re-email
    if project.go_live_at:
        period_key = f"{project.go_live_at.year}-{project.go_live_at.month:02d}"
        existing_id = None
        if project.recurring_invoices:
            existing_id = await db.scalar(
                select(Invoice.id).where(
                    Invoice.recurring_id == project.recurring_invoices[0].id,
                    Invoice.period_key == period_key,
                )
            )
        resp = sanitize_project_for_role(project, "founder_ceo")
        if existing_id:
            resp.maintenance_prorata_invoice_id = existing_id
        return ProjectProrataResponse(
            created=False,
            skipped=False,
            emailed=False,
            reason="Already went live — prorata was not resent",
            invoice_id=existing_id,
            period_key=period_key,
            next_run_date=(
                project.recurring_invoices[0].next_run_date if project.recurring_invoices else None
            ),
            project=resp,
        )

    project.go_live_at = go_live_date
    inv = None
    calc = None
    emailed = False
    send_day = 1

    if project.recurring_invoices and (project.recurring_invoices[0].amount_paise or 0) > 0:
        rec = project.recurring_invoices[0]
        if not rec.active:
            raise HTTPException(status_code=400, detail="Maintenance is paused — activate before Go Live")
        send_day = min(int(rec.send_day or 1), 28)
        inv, calc = await create_prorata_invoice(db, rec, go_live_date, commit=False)
    else:
        # No MIN configured — still mark go-live
        calc = None

    await db.commit()

    if inv:
        send_on = date(go_live_date.year, go_live_date.month, send_day)
        if send_on <= date.today():
            emailed = await _dispatch_invoice_email(inv.id, is_new=True)

    project = await _load_project(db, project_id)
    resp = sanitize_project_for_role(project, "founder_ceo")
    if inv:
        resp.maintenance_prorata_invoice_id = inv.id

    return ProjectProrataResponse(
        created=inv is not None and calc is not None and not calc.skipped,
        skipped=bool(calc and calc.skipped) or (calc is None and not inv),
        emailed=emailed,
        reason=(
            None
            if inv
            else (
                "No monthly maintenance configured — go-live recorded only"
                if not project.recurring_invoices
                else "Prorata amount was zero"
            )
        ),
        invoice_id=inv.id if inv else None,
        invoice_number=inv.invoice_number if inv else None,
        period_key=calc.period_key if calc else None,
        billable_days=calc.billable_days if calc else None,
        days_in_month=calc.days_in_month if calc else None,
        amount_paise=calc.amount_paise if calc and inv else 0,
        next_run_date=(
            project.recurring_invoices[0].next_run_date if project.recurring_invoices else None
        ),
        project=resp,
    )


@router.post("/{project_id}/invoices/advance", response_model=ProjectInvoiceCreateResponse)
async def create_project_advance_invoice(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id)
    raise HTTPException(status_code=400, detail="Create a development invoice from the invoice form and enter the amount yourself")

    if project.advance_invoice_id:
        existing = (
            await db.execute(select(Invoice).where(Invoice.id == project.advance_invoice_id))
        ).scalars().first()
        if existing:
            return ProjectInvoiceCreateResponse(
                invoice_id=existing.id,
                invoice_number=existing.invoice_number,
                total_paise=existing.total_paise,
                status=existing.status,
                kind="advance",
                project=sanitize_project_for_role(project, "founder_ceo"),
            )

    inv = await create_project_amount_invoice(
        db,
        client_id=project.client_id,
        project_id=project.id,
        amount_paise=int(project.advance_paise),
        description=f"Project advance — {project.name}",
        notes=f"Development advance · {project.name}",
    )
    project.advance_invoice_id = inv.id
    await db.commit()
    project = await _load_project(db, project_id)
    return ProjectInvoiceCreateResponse(
        invoice_id=inv.id,
        invoice_number=inv.invoice_number,
        total_paise=inv.total_paise,
        status=inv.status,
        kind="advance",
        project=sanitize_project_for_role(project, "founder_ceo"),
    )


@router.post("/{project_id}/invoices/balance", response_model=ProjectInvoiceCreateResponse)
async def create_project_balance_invoice(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id)
    balance = int(project.budget_paise or 0)
    if balance <= 0:
        raise HTTPException(status_code=400, detail="No development balance remaining")

    if project.balance_invoice_id:
        existing = (
            await db.execute(select(Invoice).where(Invoice.id == project.balance_invoice_id))
        ).scalars().first()
        if existing:
            return ProjectInvoiceCreateResponse(
                invoice_id=existing.id,
                invoice_number=existing.invoice_number,
                total_paise=existing.total_paise,
                status=existing.status,
                kind="balance",
                project=sanitize_project_for_role(project, "founder_ceo"),
            )

    inv = await create_project_amount_invoice(
        db,
        client_id=project.client_id,
        project_id=project.id,
        amount_paise=balance,
        description=f"Development balance — {project.name}",
        notes=f"Development balance (total − advance) · {project.name}",
        due_after_days=5,
        invoice_type="balance",
    )
    project.balance_invoice_id = inv.id
    await db.commit()
    project = await _load_project(db, project_id)
    return ProjectInvoiceCreateResponse(
        invoice_id=inv.id,
        invoice_number=inv.invoice_number,
        total_paise=inv.total_paise,
        status=inv.status,
        kind="balance",
        project=sanitize_project_for_role(project, "founder_ceo"),
    )


async def _record_status_change(
    db: AsyncSession,
    project: Project,
    *,
    from_status: str,
    to_status: str,
    actor_id: Optional[str],
    reason: Optional[str] = None,
) -> None:
    if from_status == to_status:
        return
    db.add(
        ProjectStatusEvent(
            project_id=project.id,
            from_status=from_status,
            to_status=to_status,
            reason=(reason or None),
            actor_id=actor_id,
        )
    )


async def _apply_project_status_change(
    db: AsyncSession,
    project: Project,
    *,
    new_status: str,
    current_user: User,
    privileged: bool,
    reason: Optional[str] = None,
    force_complete: bool = False,
    force_complete_reason: Optional[str] = None,
) -> None:
    prev = project.status
    reopen_reason = reason if prev in ("stopped", "completed") and new_status == "running" else reason
    assert_transition(prev, new_status, privileged=privileged, reason=reopen_reason)
    if new_status == "completed" and prev != "completed":
        # Ensure checklist is loaded when completing via PATCH
        if not getattr(project, "checklist_items", None):
            project = await _load_project(
                db, project.id, selectinload(Project.checklist_items)
            )
        assert_can_complete(
            delivery_phase=project.delivery_phase or DELIVERY_MIN_STAGE,
            checklist_items=project.checklist_items or [],
            force=force_complete,
            force_reason=force_complete_reason,
        )
        project.project_closed_at = datetime.now(timezone.utc)
        project.project_closed_by = current_user.id
        if force_complete_reason:
            project.closed_reason = force_complete_reason.strip()
        elif reason:
            project.closed_reason = reason.strip()
    apply_status_fields(
        project,
        new_status=new_status,
        actor_id=current_user.id,
        reason=reason if new_status == "stopped" else (reopen_reason if prev in ("stopped", "completed") else reason),
    )
    await _record_status_change(
        db,
        project,
        from_status=prev,
        to_status=new_status,
        actor_id=current_user.id,
        reason=reopen_reason or reason or force_complete_reason,
    )


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: str,
    payload: ProjectUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    project = await _load_project(db, project_id, selectinload(Project.checklist_items))
    before = snapshot_entity(project, ["name", "status", "client_id", "budget_paise", "description"])

    if current_user.role == "worker":
        worker_ids = [w.id for w in project.workers]
        if current_user.id not in worker_ids:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

        if payload.status and payload.status != project.status:
            await _apply_project_status_change(
                db,
                project,
                new_status=payload.status,
                current_user=current_user,
                privileged=False,
                reason=payload.status_reason or payload.reopen_reason,
            )
        await write_audit(
            db,
            current_user,
            "projects",
            project.id,
            "update",
            before=before,
            after=snapshot_entity(project, ["name", "status", "client_id", "budget_paise", "description"]),
            request=request,
        )
        await db.commit()
        project = await _load_project(db, project_id)
        return sanitize_project_for_role(project, current_user.role)

    elif current_user.role == "client":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Clients cannot edit projects")
    elif not is_privileged(current_user.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    update_data = payload.model_dump(exclude_unset=True)
    worker_ids = update_data.pop("worker_ids", None)
    maintenance_amount = update_data.pop("maintenance_amount_paise", None)
    update_data.pop("advance_paise", None)
    client_ids = update_data.pop("client_ids", None)
    primary_client_id = update_data.pop("client_id", None)
    new_status = update_data.pop("status", None)
    status_reason = update_data.pop("status_reason", None)
    reopen_reason = update_data.pop("reopen_reason", None)
    force_complete = bool(update_data.pop("force_complete", False) or False)
    force_complete_reason = update_data.pop("force_complete_reason", None)

    if client_ids is not None:
        await set_project_clients(
            db,
            project,
            client_ids,
            primary_client_id=primary_client_id,
        )
    elif primary_client_id is not None:
        # Promote an already-linked client to primary, or add+promote
        if not project_has_client(project, primary_client_id):
            await add_client_to_project(db, project.id, primary_client_id)
        project.client_id = primary_client_id

    for k, v in update_data.items():
        setattr(project, k, v)

    # Timeline starts only when a start date is set by hand.
    if "start_date" in update_data and not project.start_date:
        project.end_date = None
        if project.status == "running" and new_status is None:
            await _apply_project_status_change(
                db,
                project,
                new_status="lead",
                current_user=current_user,
                privileged=True,
                reason="Start date cleared",
            )
    elif project.start_date and project.development_days and int(project.development_days) > 0:
        if "end_date" not in update_data:
            project.end_date = project.start_date + timedelta(days=int(project.development_days))
        if "start_date" in update_data and project.status == "lead" and new_status is None:
            await _apply_project_status_change(
                db,
                project,
                new_status="running",
                current_user=current_user,
                privileged=True,
                reason="Start date set",
            )

    if new_status is not None and new_status != project.status:
        reason = reopen_reason or status_reason
        await _apply_project_status_change(
            db,
            project,
            new_status=new_status,
            current_user=current_user,
            privileged=True,
            reason=reason,
            force_complete=force_complete,
            force_complete_reason=force_complete_reason,
        )

    if worker_ids is not None:
        await db.execute(delete(ProjectWorker).where(ProjectWorker.project_id == project.id))
        for w_id in worker_ids:
            w_res = await db.execute(
                select(User).where(User.id == w_id, User.is_active == True)  # noqa: E712
            )
            user_row = w_res.scalars().first()
            if user_row:
                db.add(ProjectWorker(project_id=project.id, user_id=w_id))

    if maintenance_amount is not None:
        await upsert_project_maintenance(db, project, maintenance_amount)

    await write_audit(
        db,
        current_user,
        "projects",
        project.id,
        "update",
        before=before,
        after=snapshot_entity(project, ["name", "status", "client_id", "budget_paise", "description"]),
        request=request,
    )
    await db.commit()

    refreshed = await _load_project(db, project.id)
    return await _sanitize_project(db, refreshed, "founder_ceo")

@router.delete("/{project_id}", status_code=status.HTTP_200_OK)
async def delete_project(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo)
):
    await delete_project_record(db, project_id)
    await write_audit(
        db,
        current_user,
        "projects",
        project_id,
        "soft_delete",
        after={"deleted": True},
        request=request,
    )
    await db.commit()
    return {"message": "Project deleted successfully"}


@router.post("/{project_id}/milestones/development-completed", response_model=ProjectResponse)
async def mark_development_completed(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id)
    if not project.development_completed_at:
        project.development_completed_at = datetime.now(timezone.utc)
        project.development_completed_by = current_user.id
        await write_audit(
            db,
            current_user,
            "projects",
            project.id,
            "update",
            after={"milestone": "development_completed"},
            request=request,
        )
        await db.commit()
    refreshed = await _load_project(db, project.id)
    return await _sanitize_project(db, refreshed, "founder_ceo")


@router.post("/{project_id}/milestones/client-accepted", response_model=ProjectResponse)
async def mark_client_accepted(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id)
    if not project.client_accepted_at:
        project.client_accepted_at = datetime.now(timezone.utc)
        project.client_accepted_by = current_user.id
        await write_audit(
            db,
            current_user,
            "projects",
            project.id,
            "update",
            after={"milestone": "client_accepted"},
            request=request,
        )
        await db.commit()
    refreshed = await _load_project(db, project.id)
    return await _sanitize_project(db, refreshed, "founder_ceo")


@router.post("/{project_id}/milestones/close", response_model=ProjectResponse)
async def mark_project_closed(
    project_id: str,
    payload: ProjectMilestoneRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    project = await _load_project(db, project_id, selectinload(Project.checklist_items))
    reason = (payload.reason or "").strip() or None
    if project.status != "completed":
        await _apply_project_status_change(
            db,
            project,
            new_status="completed",
            current_user=current_user,
            privileged=True,
            reason=reason,
            force_complete=False,
        )
    elif not project.project_closed_at:
        project.project_closed_at = datetime.now(timezone.utc)
        project.project_closed_by = current_user.id
        project.closed_reason = reason
    await write_audit(
        db,
        current_user,
        "projects",
        project.id,
        "update",
        after={"milestone": "project_closed", "reason": reason},
        request=request,
    )
    await db.commit()
    refreshed = await _load_project(db, project.id)
    return await _sanitize_project(db, refreshed, "founder_ceo")


# ---------- Delivery (phases 05–11) ----------

def _phase_notes_for_response(
    project: Project, *, include: bool
) -> List[ProjectPhaseNoteResponse]:
    if not include:
        return []
    return [
        ProjectPhaseNoteResponse(
            stage_number=n.stage_number,
            body=n.body,
            updated_at=getattr(n, "updated_at", None),
            updated_by=n.updated_by,
        )
        for n in (project.phase_notes or [])
        if n.body and str(n.body).strip()
    ]


def _delivery_detail_from_project(
    project: Project,
    current_user: User,
) -> ProjectDeliveryDetailResponse:
    base = sanitize_project_for_role(project, current_user.role)
    all_items = list(project.checklist_items or [])
    items = all_items
    show_notes = current_user.role != "client"
    if current_user.role == "client":
        # Clients see phase progress only — no internal checklist ticks / notes
        items = []
    return ProjectDeliveryDetailResponse(
        **base.model_dump(),
        checklist_items=[ProjectChecklistItemResponse.model_validate(i) for i in items],
        checklist_progress_percent=checklist_progress(all_items, project.delivery_phase),
        phase_notes=_phase_notes_for_response(project, include=show_notes),
    )


async def _delivery_detail_response(
    project_id: str,
    db: AsyncSession,
    current_user: User,
) -> ProjectDeliveryDetailResponse:
    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    return _delivery_detail_from_project(project, current_user)


@router.get("/{project_id}/delivery", response_model=ProjectDeliveryDetailResponse)
async def get_project_delivery(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Single load: checklist + notes only (no second round-trip / no empty commit).
    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    await _assert_project_access(project, current_user, db=db)
    seeded = await ensure_project_checklist(db, project, done_through_stage=0)
    if seeded:
        await db.commit()
        # Collection was empty at load time — reload seeded rows once.
        await db.refresh(project, attribute_names=["checklist_items"])
    return _delivery_detail_from_project(project, current_user)


@router.patch(
    "/{project_id}/delivery/phases/{stage_number}/note",
    response_model=ProjectDeliveryDetailResponse,
)
async def upsert_project_phase_note(
    project_id: str,
    stage_number: int,
    payload: ProjectPhaseNoteUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Save or clear an optional note for one delivery phase. Not required to advance."""
    if current_user.role == "client":
        raise HTTPException(status_code=403, detail="Clients cannot edit delivery notes")
    if stage_number < DELIVERY_MIN_STAGE or stage_number > DELIVERY_MAX_STAGE:
        raise HTTPException(
            status_code=400,
            detail=f"Stage must be a delivery phase ({DELIVERY_MIN_STAGE}–{DELIVERY_MAX_STAGE})",
        )

    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    await _assert_project_access(project, current_user, db=db)

    body = (payload.body or "").strip() or None
    existing = next(
        (n for n in (project.phase_notes or []) if n.stage_number == stage_number),
        None,
    )
    if body is None:
        if existing:
            await db.delete(existing)
    elif existing:
        existing.body = body
        existing.updated_by = current_user.id
    else:
        db.add(
            ProjectPhaseNote(
                project_id=project.id,
                stage_number=stage_number,
                body=body,
                updated_by=current_user.id,
            )
        )

    await db.commit()
    return await _delivery_detail_response(project_id, db, current_user)


@router.post("/{project_id}/checklist/{item_id}/toggle", response_model=ProjectDeliveryDetailResponse)
async def toggle_project_checklist(
    project_id: str,
    item_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role == "client":
        raise HTTPException(status_code=403, detail="Clients cannot update delivery checklist")
    # Load notes once so we can return without a second full project fetch.
    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    await _assert_project_access(project, current_user, db=db)
    item = next((i for i in project.checklist_items if i.id == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Checklist item not found")
    becoming_done = not item.is_done
    if not becoming_done and item.is_done:
        db.add(
            ProjectChecklistEvent(
                item_id=item.id,
                project_id=project.id,
                action="undone",
                actor_id=current_user.id,
                done_at_snapshot=item.done_at,
                done_by_snapshot=item.done_by,
            )
        )
    item.is_done = becoming_done
    item.done_at = datetime.now(timezone.utc) if becoming_done else None
    item.done_by = current_user.id if becoming_done else None
    if becoming_done:
        db.add(
            ProjectChecklistEvent(
                item_id=item.id,
                project_id=project.id,
                action="done",
                actor_id=current_user.id,
                done_at_snapshot=item.done_at,
                done_by_snapshot=item.done_by,
            )
        )
    await write_audit(
        db,
        current_user,
        "project_checklist_items",
        item.id,
        "update",
        after={"is_done": item.is_done, "project_id": project.id},
        request=None,
    )
    # Phase is unchanged on toggle — skip engagement sync (runs on advance/regress).
    resp = _delivery_detail_from_project(project, current_user)
    await db.commit()
    return resp


@router.post("/{project_id}/delivery/advance", response_model=ProjectDeliveryDetailResponse)
async def advance_project_delivery(
    project_id: str,
    close_without_amc: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role == "client":
        raise HTTPException(status_code=403, detail="Forbidden")
    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    await _assert_project_access(project, current_user, db=db)

    phase = project.delivery_phase or DELIVERY_MIN_STAGE
    stage_items = [i for i in (project.checklist_items or []) if i.stage_number == phase]
    if stage_items and not all(i.is_done for i in stage_items):
        raise HTTPException(status_code=400, detail="Complete current delivery checklist before advancing")

    if phase >= DELIVERY_MAX_STAGE:
        if close_without_amc or is_privileged(current_user.role):
            if project.status != "completed":
                await _apply_project_status_change(
                    db,
                    project,
                    new_status="completed",
                    current_user=current_user,
                    privileged=is_privileged(current_user.role),
                    reason="Delivery complete at maintenance phase",
                )
            await sync_engagement_from_project(db, project)
            resp = _delivery_detail_from_project(project, current_user)
            await db.commit()
            return resp
        raise HTTPException(status_code=400, detail="Already at maintenance phase")

    if phase == HANDOVER_PHASE:
        # Set warranty on linked engagement when leaving handover / closing without MIN
        if project.engagement_id:
            eng = (
                await db.execute(select(Engagement).where(Engagement.id == project.engagement_id))
            ).scalars().first()
            if eng and not eng.warranty_ends_on:
                eng.warranty_ends_on = date.today() + timedelta(days=WARRANTY_DEFAULT_DAYS)
        if close_without_amc:
            if not is_privileged(current_user.role):
                raise HTTPException(status_code=403, detail="Only founders can close without MIN")
            project.delivery_phase = HANDOVER_PHASE
            if project.status != "completed":
                await _apply_project_status_change(
                    db,
                    project,
                    new_status="completed",
                    current_user=current_user,
                    privileged=True,
                    reason="Closed without MIN at handover",
                )
            await sync_engagement_from_project(db, project)
            resp = _delivery_detail_from_project(project, current_user)
            await db.commit()
            return resp

    project.delivery_phase = min(phase + 1, DELIVERY_MAX_STAGE)
    await sync_engagement_from_project(db, project)
    resp = _delivery_detail_from_project(project, current_user)
    await db.commit()
    return resp


@router.post("/{project_id}/delivery/regress", response_model=ProjectDeliveryDetailResponse)
async def regress_project_delivery(
    project_id: str,
    reopen_reason: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    project = await _load_project(
        db,
        project_id,
        selectinload(Project.checklist_items),
        selectinload(Project.phase_notes),
    )
    if project.delivery_phase <= DELIVERY_MIN_STAGE:
        raise HTTPException(status_code=400, detail="Already at requirement analysis phase")
    project.delivery_phase -= 1
    if project.status == "completed":
        await _apply_project_status_change(
            db,
            project,
            new_status="running",
            current_user=current_user,
            privileged=True,
            reason=reopen_reason or "Delivery phase regress from completed",
        )
    await sync_engagement_from_project(db, project)
    resp = _delivery_detail_from_project(project, current_user)
    await db.commit()
    return resp


# ---------- Additional features + docs ----------

def _feature_to_response(
    feat: ProjectFeature,
    role: str,
    *,
    project: Optional[Project] = None,
) -> ProjectFeatureResponse:
    resp = ProjectFeatureResponse.model_validate(feat)
    resp.docs = [
        ProjectFeatureDocResponse.model_validate(d)
        for d in (feat.docs or [])
        if not getattr(d, "deleted_at", None)
    ]
    resp.status = normalize_feature_status(feat.status)
    if project is not None:
        resp.project_name = project.name
        resp.client_name = project.client.name if project.client else None
    if role == "client":
        resp.internal_notes = None
        resp.dev_cost_paise = None
        resp.expense_paise = None
        resp.dev_hours = None
        resp.test_hours = None
    return resp


@router.get("/{project_id}/features", response_model=List[ProjectFeatureResponse])
async def list_project_features(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    stmt = (
        select(ProjectFeature)
        .options(selectinload(ProjectFeature.docs))
        .where(ProjectFeature.project_id == project_id, not_deleted(ProjectFeature))
        .order_by(ProjectFeature.created_at.desc())
    )
    feats = (await db.execute(stmt)).scalars().all()
    if current_user.role == "client":
        feats = [
            f
            for f in feats
            if normalize_feature_status(f.status) in CLIENT_VISIBLE_FEATURE_STATUSES
        ]
    return [_feature_to_response(f, current_user.role, project=project) for f in feats]


@router.post("/{project_id}/features", response_model=ProjectFeatureResponse, status_code=status.HTTP_201_CREATED)
async def create_project_feature(
    project_id: str,
    payload: ProjectFeatureCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    if current_user.role == "worker":
        raise HTTPException(status_code=403, detail="Workers cannot create change requests")

    # Clients may submit only; founders control estimation / commercial fields
    is_client = current_user.role == "client"
    if not is_client and not is_privileged(current_user.role):
        raise HTTPException(status_code=403, detail="Access denied")

    status_val = "submitted" if is_client else normalize_feature_status(
        payload.status if payload.status in FEATURE_STATUSES else "submitted"
    )
    if status_val not in FEATURE_STATUSES:
        status_val = "submitted"
    request_type = (
        payload.request_type if payload.request_type in FEATURE_REQUEST_TYPES else "new_feature"
    )
    priority = payload.priority if payload.priority in FEATURE_PRIORITIES else "medium"
    feat = ProjectFeature(
        project_id=project.id,
        cr_number=await _next_cr_number(db),
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        business_purpose=(payload.business_purpose or "").strip() or None,
        request_type=request_type,
        expected_functionality=(payload.expected_functionality or "").strip() or None,
        priority=priority,
        expected_date=payload.expected_date,
        acceptance_criteria=(payload.acceptance_criteria or "").strip() or None,
        status=status_val,
        quoted_paise=None if is_client else payload.quoted_paise,
        submitted_by=current_user.id,
        is_billable=True if is_client else bool(payload.is_billable),
        dev_hours=None if is_client else payload.dev_hours,
        test_hours=None if is_client else payload.test_hours,
        complexity=None if is_client else payload.complexity,
        dev_cost_paise=None if is_client else payload.dev_cost_paise,
        expense_paise=None if is_client else payload.expense_paise,
        estimated_delivery_date=None if is_client else payload.estimated_delivery_date,
        assignee_user_id=None if is_client else payload.assignee_user_id,
        internal_notes=None if is_client else ((payload.internal_notes or "").strip() or None),
    )
    db.add(feat)
    await db.flush()
    db.add(
        ProjectFeatureEvent(
            feature_id=feat.id,
            from_status="-",
            to_status=status_val,
            actor_id=current_user.id,
            reason="created",
        )
    )
    await write_audit(
        db,
        current_user,
        "project_features",
        feat.id,
        "create",
        after={"cr_number": feat.cr_number, "title": feat.title, "status": feat.status},
        request=request,
    )
    await db.commit()
    feat = (
        await db.execute(
            select(ProjectFeature).options(selectinload(ProjectFeature.docs)).where(ProjectFeature.id == feat.id)
        )
    ).scalars().first()
    return _feature_to_response(feat, current_user.role, project=project)


@router.patch("/{project_id}/features/{feature_id}", response_model=ProjectFeatureResponse)
async def update_project_feature(
    project_id: str,
    feature_id: str,
    payload: ProjectFeatureUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    if current_user.role == "client":
        raise HTTPException(status_code=403, detail="Forbidden")

    feat = (
        await db.execute(
            select(ProjectFeature)
            .options(selectinload(ProjectFeature.docs))
            .where(
                ProjectFeature.id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeature),
            )
        )
    ).scalars().first()
    if not feat:
        raise HTTPException(status_code=404, detail="Feature not found")

    data = payload.model_dump(exclude_unset=True)
    status_reason = data.pop("status_reason", None)
    new_status = data.pop("status", None)
    privileged = is_privileged(current_user.role)

    if current_user.role == "worker":
        data = {}
        if new_status is None:
            raise HTTPException(status_code=400, detail="Workers may only update status")

    if "request_type" in data and data["request_type"] not in FEATURE_REQUEST_TYPES:
        raise HTTPException(status_code=400, detail="Invalid request type")
    if "priority" in data and data["priority"] not in FEATURE_PRIORITIES:
        raise HTTPException(status_code=400, detail="Invalid priority")

    for k, v in data.items():
        setattr(feat, k, v)

    if new_status is not None:
        target = normalize_feature_status(new_status)
        assert_feature_transition(
            feat.status,
            target,
            privileged=privileged,
            reason=status_reason,
            is_billable=bool(getattr(feat, "is_billable", True)),
        )
        prev = normalize_feature_status(feat.status)
        feat.status = target
        if target == "cancelled":
            feat.cancel_reason = (status_reason or "").strip() or feat.cancel_reason
        if target == "rejected":
            feat.rejection_reason = (status_reason or "").strip() or feat.rejection_reason
        if target == "completed" and not feat.client_accepted_at:
            feat.client_accepted_at = datetime.now(timezone.utc)
            feat.client_accepted_by = current_user.id
        db.add(
            ProjectFeatureEvent(
                feature_id=feat.id,
                from_status=prev,
                to_status=target,
                reason=status_reason,
                actor_id=current_user.id,
            )
        )

    await write_audit(
        db,
        current_user,
        "project_features",
        feat.id,
        "update",
        after={"status": feat.status, "title": feat.title},
        request=request,
    )
    await db.commit()
    feat = (
        await db.execute(
            select(ProjectFeature).options(selectinload(ProjectFeature.docs)).where(ProjectFeature.id == feature_id)
        )
    ).scalars().first()
    return _feature_to_response(feat, current_user.role, project=project)


@router.delete("/{project_id}/features/{feature_id}", status_code=status.HTTP_200_OK)
async def delete_project_feature(
    project_id: str,
    feature_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    await _load_project(db, project_id)
    feat = (
        await db.execute(
            select(ProjectFeature).where(
                ProjectFeature.id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeature),
            )
        )
    ).scalars().first()
    if not feat:
        raise HTTPException(status_code=404, detail="Feature not found")
    feat.soft_delete()
    await write_audit(
        db,
        current_user,
        "project_features",
        feat.id,
        "soft_delete",
        after={"deleted": True},
        request=request,
    )
    await db.commit()
    return {"message": "Change request archived"}


@router.post(
    "/{project_id}/features/{feature_id}/docs",
    response_model=ProjectFeatureDocResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_feature_doc(
    project_id: str,
    feature_id: str,
    payload: ProjectFeatureDocCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    await _load_project(db, project_id)
    feat = (
        await db.execute(
            select(ProjectFeature).where(
                ProjectFeature.id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeature),
            )
        )
    ).scalars().first()
    if not feat:
        raise HTTPException(status_code=404, detail="Feature not found")
    doc_type = payload.doc_type if payload.doc_type in ("note", "link", "spec") else "note"
    doc = ProjectFeatureDoc(
        feature_id=feature_id,
        title=payload.title,
        body_or_url=payload.body_or_url,
        doc_type=doc_type,
        created_by=current_user.id,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return ProjectFeatureDocResponse.model_validate(doc)


@router.post(
    "/{project_id}/features/{feature_id}/attachments",
    response_model=ProjectFeatureDocResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_feature_attachment(
    project_id: str,
    feature_id: str,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_founder_ceo),
):
    """Upload screenshot / document / video against a change request."""
    await _load_project(db, project_id)
    feat = (
        await db.execute(
            select(ProjectFeature).where(
                ProjectFeature.id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeature),
            )
        )
    ).scalars().first()
    if not feat:
        raise HTTPException(status_code=404, detail="Feature not found")

    stored, original, content_type, size = await save_project_upload(project_id, file)
    doc = ProjectFeatureDoc(
        feature_id=feature_id,
        title=(title or original).strip() or original,
        body_or_url=original,
        doc_type="attachment",
        original_filename=original,
        stored_filename=stored,
        content_type=content_type,
        size_bytes=size,
        created_by=current_user.id,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return ProjectFeatureDocResponse.model_validate(doc)


@router.get("/{project_id}/features/{feature_id}/attachments/{doc_id}/file")
async def download_feature_attachment(
    project_id: str,
    feature_id: str,
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = await _load_project(db, project_id)
    await _assert_project_access(project, current_user, db=db)
    doc = (
        await db.execute(
            select(ProjectFeatureDoc)
            .join(ProjectFeature)
            .where(
                ProjectFeatureDoc.id == doc_id,
                ProjectFeatureDoc.feature_id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeatureDoc),
            )
        )
    ).scalars().first()
    if not doc or not doc.stored_filename:
        raise HTTPException(status_code=404, detail="Attachment not found")
    data = read_stored(project_id, doc.stored_filename)
    return Response(
        content=data,
        media_type=doc.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{doc.original_filename or doc.title}"'
        },
    )


@router.delete("/{project_id}/features/{feature_id}/docs/{doc_id}", status_code=status.HTTP_200_OK)
async def delete_feature_doc(
    project_id: str,
    feature_id: str,
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_founder_ceo),
):
    await _load_project(db, project_id)
    doc = (
        await db.execute(
            select(ProjectFeatureDoc)
            .join(ProjectFeature)
            .where(
                ProjectFeatureDoc.id == doc_id,
                ProjectFeatureDoc.feature_id == feature_id,
                ProjectFeature.project_id == project_id,
                not_deleted(ProjectFeatureDoc),
            )
        )
    ).scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Doc not found")
    doc.soft_delete()
    await db.commit()
    return {"message": "Doc archived"}

