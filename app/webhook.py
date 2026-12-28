import hashlib
import hmac
import json
import logging

from aiogram import Bot
from decimal import Decimal, InvalidOperation

from fastapi import FastAPI, Request, HTTPException
from app.config import settings
from app.db import db_conn

web = FastAPI(title="CrazyStore")


def signature_ok(raw: bytes, timestamp: str, signature: str) -> bool:
    if not settings.signing_secret or not timestamp or not signature:
        return False
    signed_payload = timestamp.encode("utf-8") + b"." + raw
    expected = hmac.new(
        settings.signing_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    supplied = signature.strip().lower()
    if supplied.startswith("sha256="):
        supplied = supplied[7:]
    return hmac.compare_digest(expected, supplied)


def amount_matches(event_amount, expected_amount) -> bool:
    try:
        return Decimal(str(event_amount)) == Decimal(str(expected_amount))
    except (InvalidOperation, TypeError, ValueError):
        return False


@web.post("/webhooks/rollypay")
async def rollypay_callback(request: Request):
    raw = await request.body()
    timestamp = request.headers.get("X-Timestamp", "")
    signature = request.headers.get("X-Signature", "")
    if not signature_ok(raw, timestamp, signature):
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        event = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON")

    logging.info("RollyPay webhook received: event_type=%s status=%s order_id=%s payment_id=%s test=%s", event.get("event_type"), event.get("status"), event.get("order_id"), event.get("payment_id"), event.get("test"))

    order_id = str(event.get("order_id") or "")
    payment_id = str(event.get("payment_id") or "")
    status = str(event.get("status") or "")
    event_type = str(event.get("event_type") or "")

    if not order_id or not payment_id:
        raise HTTPException(status_code=400, detail="Missing order_id/payment_id")

    notification = None
    with db_conn() as db:
        order = db.execute(
            "SELECT * FROM orders WHERE order_id=?",
            (order_id,),
        ).fetchone()

        # Ignore unknown or mismatched payments; never deliver based on order_id alone.
        if not order or order["payment_id"] != payment_id:
            logging.warning("RollyPay webhook ignored: order not found or payment_id mismatch (order_id=%s)", order_id)
            return {"ok": True, "ignored": True}

        # Test callbacks cannot trigger real inventory delivery unless explicitly enabled.
        is_test = bool(event.get("test")) or request.headers.get("X-Test-Mode", "").lower() == "true"
        if is_test and not settings.deliver_test_orders:
            logging.warning("RollyPay test payment not fulfilled: order_id=%s", order_id)
            return {"ok": True, "test": True}

        if event.get("currency") != "RUB" or not amount_matches(event.get("amount"), order["amount_rub"]):
            logging.error("RollyPay payment mismatch: order_id=%s event_amount=%s expected=%s currency=%s", order_id, event.get("amount"), order["amount_rub"], event.get("currency"))
            raise HTTPException(status_code=400, detail="Payment amount/currency mismatch")

        if status == "paid" and event_type == "payment.paid":
            # Idempotent: an already fulfilled order never consumes another key.
            if order["status"] not in ("paid", "paid_no_stock"):
                quantity = max(1, int(order["quantity"] or 1))
                items = db.execute(
                    "SELECT id,key_value FROM stock "
                    "WHERE product_id=? AND status='available' ORDER BY id LIMIT ?",
                    (order["product_id"], quantity),
                ).fetchall()
                if len(items) == quantity:
                    ids = [item["id"] for item in items]
                    placeholders = ",".join("?" for _ in ids)
                    updated = db.execute(
                        f"UPDATE stock SET status='sold',order_id=? "
                        f"WHERE status='available' AND id IN ({placeholders})",
                        [order_id, *ids],
                    ).rowcount
                    if updated == quantity:
                        db.execute(
                            "UPDATE orders SET status='paid' WHERE order_id=?",
                            (order_id,),
                        )
                        promo_use = db.execute(
                            "SELECT code FROM promo_uses WHERE order_id=? AND redeemed=0",
                            (order_id,),
                        ).fetchone()
                        if promo_use:
                            db.execute(
                                "UPDATE promo_codes SET used_count=used_count+1 WHERE code=?",
                                (promo_use["code"],),
                            )
                            db.execute(
                                "UPDATE promo_uses SET redeemed=1 WHERE order_id=? AND redeemed=0",
                                (order_id,),
                            )
                        combined_keys = "\n".join(item["key_value"] for item in items)
                        db.execute(
                            "INSERT OR IGNORE INTO outbox(order_id,telegram_id,key_value) VALUES(?,?,?)",
                            (order_id, order["telegram_id"], combined_keys),
                        )
                else:
                    logging.error(
                        "Payment confirmed but insufficient stock: order_id=%s product_id=%s requested=%s available=%s",
                        order_id, order["product_id"], quantity, len(items)
                    )
                    db.execute(
                        "UPDATE orders SET status='paid_no_stock' WHERE order_id=?",
                        (order_id,),
                    )
                    promo_use = db.execute(
                        "SELECT code FROM promo_uses WHERE order_id=? AND redeemed=0",
                        (order_id,),
                    ).fetchone()
                    if promo_use:
                        db.execute(
                            "UPDATE promo_codes SET used_count=used_count+1 WHERE code=?",
                            (promo_use["code"],),
                        )
                        db.execute(
                            "UPDATE promo_uses SET redeemed=1 WHERE order_id=? AND redeemed=0",
                            (order_id,),
                        )

        elif status in ("refunded", "chargeback"):
            db.execute(
                "UPDATE orders SET status=? WHERE order_id=?",
                (status, order_id),
            )
        elif status in ("expired", "canceled", "failed", "declined", "underpaid"):
            if order["status"] not in ("paid", "paid_no_stock", "refunded", "chargeback"):
                changed = db.execute(
                    "UPDATE orders SET status=? WHERE order_id=? AND status<>?",
                    (status, order_id, status),
                ).rowcount
                if changed:
                    db.execute("DELETE FROM promo_uses WHERE order_id=? AND redeemed=0", (order_id,))
                    notification = {
                        "telegram_id": order["telegram_id"],
                        "order_id": order_id,
                        "amount": order["amount_rub"],
                        "status": status,
                    }

    if notification:
        messages = {
            "expired": "⌛ Время на оплату заказа истекло. Заказ закрыт. Вы можете оформить новый заказ в каталоге.",
            "canceled": "❌ Платёж отменён. Деньги не были подтверждены, ключ не выдан. Если вы уже оплатили, обратитесь в поддержку @kmcvc.",
            "failed": "❌ Платёж не прошёл. Ключ не выдан. Попробуйте оформить заказ ещё раз. Если деньги списались, напишите @kmcvc.",
            "declined": "❌ Банк или платёжная система отклонили платёж. Попробуйте другой способ оплаты. Если деньги списались, напишите @kmcvc.",
            "underpaid": "⚠️ Поступила не вся сумма оплаты. Ключ пока не выдан. Обратитесь в поддержку @kmcvc.",
        }
        message = (
            "🧾 <b>ИЗМЕНЕНИЕ СТАТУСА ЗАКАЗА</b>\n"
            f"Номер: <code>{notification['order_id']}</code>\n"
            f"Сумма: <b>{notification['amount']} ₽</b>\n\n"
            + messages.get(status, "Платёж не завершён. Ключ не выдан. По вопросам оплаты напишите @kmcvc.")
        )
        client = Bot(settings.bot_token)
        try:
            await client.send_message(notification["telegram_id"], message, parse_mode="HTML")
        except Exception:
            logging.exception("Failed to notify user about unsuccessful payment: order_id=%s", order_id)
        finally:
            await client.session.close()

    logging.info("RollyPay webhook processed: order_id=%s status=%s", order_id, status)
    return {"ok": True}


@web.get("/payment/success")
async def success():
    return {"message": "Платёж обрабатывается. Вернитесь в Telegram-бот."}


@web.get("/payment/fail")
async def fail():
    return {"message": "Платёж не завершён. Вернитесь в Telegram-бот."}
