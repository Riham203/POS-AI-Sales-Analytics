"""Kitchen and customer receipt jobs.

Jobs are created only after an order is actually paid. Viewing an unpaid order
still shows a NOT PAID slip, and nothing is marked printed for it.
"""

from datetime import datetime, timezone

from sqlalchemy import select

from app.extensions import db
from app.models.receipt import ReceiptPrintJob
from app.services.audit import record_audit


def ensure_jobs(order) -> None:
    """Create the kitchen and customer jobs once the order is paid."""
    if order.status != order.STATUS_PAID:
        return
    for kind in (ReceiptPrintJob.KIND_KITCHEN, ReceiptPrintJob.KIND_CUSTOMER):
        existing = db.session.scalar(
            select(ReceiptPrintJob.id).where(
                ReceiptPrintJob.order_id == order.id,
                ReceiptPrintJob.kind == kind,
            )
        )
        if existing is None:
            db.session.add(
                ReceiptPrintJob(
                    order=order,
                    kind=kind,
                    status=ReceiptPrintJob.STATUS_PENDING,
                )
            )


def job_for(order, kind: str) -> ReceiptPrintJob | None:
    return db.session.scalar(
        select(ReceiptPrintJob)
        .where(ReceiptPrintJob.order_id == order.id, ReceiptPrintJob.kind == kind)
        .order_by(ReceiptPrintJob.id.desc())
    )


def mark_printed(order, kind: str) -> ReceiptPrintJob:
    if order.status != order.STATUS_PAID:
        raise ValueError("Unpaid orders are not printed as paid receipts.")
    ensure_jobs(order)
    db.session.flush()
    job = job_for(order, kind)
    if job is None:
        raise ValueError("Receipt job is missing.")
    job.status = ReceiptPrintJob.STATUS_PRINTED
    job.printed_at = datetime.now(timezone.utc)
    job.attempt_count = int(job.attempt_count or 0) + 1
    record_audit("receipt_printed", entity="receipt", entity_id=job.id, detail=f"{kind} {order.order_number}")
    db.session.commit()
    return job


def mark_reprint(order, kind: str) -> ReceiptPrintJob:
    if order.status != order.STATUS_PAID:
        raise ValueError("Unpaid orders cannot be reprinted as paid.")
    ensure_jobs(order)
    db.session.flush()
    job = job_for(order, kind)
    if job is None:
        raise ValueError("Receipt job is missing.")
    job.is_reprint = True
    job.status = ReceiptPrintJob.STATUS_PENDING
    record_audit("receipt_reprint", entity="receipt", entity_id=job.id, detail=f"{kind} {order.order_number}")
    db.session.commit()
    return job
