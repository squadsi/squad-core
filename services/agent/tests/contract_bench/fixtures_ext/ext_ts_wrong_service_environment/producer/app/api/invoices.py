from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/invoices/{invoice_id}")
async def get_invoice(invoice_id: int):
    return await repo.invoice(invoice_id)
