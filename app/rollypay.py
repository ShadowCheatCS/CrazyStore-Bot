import uuid
import httpx
from app.config import settings

API = "https://rollypay.io/api/v1"


async def new_payment(order_id: str, amount: int, title: str) -> dict:
    if not settings.api_key:
        raise RuntimeError("Не задан ROLLYPAY_API_KEY")
    if not settings.public_url.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL должен быть публичным HTTPS-адресом")

    body = {
        "amount": f"{amount:.2f}",
        "payment_currency": "RUB",
        "order_id": order_id,
        "description": f"CrazyStore: {title}",
        "success_redirect_url": settings.public_url + "/payment/success",
        "fail_redirect_url": settings.public_url + "/payment/fail",
    }
    if settings.test_mode:
        body["test"] = True

    headers = {
        "Content-Type": "application/json",
        "X-API-Key": settings.api_key,
        "X-Nonce": str(uuid.uuid4()),
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(API + "/payments", json=body, headers=headers)
    response.raise_for_status()
    result = response.json()
    if not result.get("payment_id") or not result.get("pay_url"):
        raise RuntimeError("RollyPay не вернул payment_id/pay_url")
    return result


async def get_payment(payment_id: str) -> dict:
    if not settings.api_key:
        raise RuntimeError("Не задан ROLLYPAY_API_KEY")
    headers = {
        "X-API-Key": settings.api_key,
        "X-Nonce": str(uuid.uuid4()),
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(f"{API}/payments/{payment_id}", headers=headers)
    response.raise_for_status()
    return response.json()
