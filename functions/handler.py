import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Attr

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

ENDPOINT_URL = os.getenv("AWS_ENDPOINT_URL")
BUCKET = os.environ["SETTLEMENT_BUCKET"]
TABLE_NAME = os.environ["LEDGER_TABLE"]
DLQ_QUEUE_URL = os.environ.get("DLQ_QUEUE_URL")

s3 = boto3.client("s3", endpoint_url=ENDPOINT_URL)
dynamodb = boto3.resource("dynamodb", endpoint_url=ENDPOINT_URL)
ledger = dynamodb.Table(TABLE_NAME)

sqs = boto3.client("sqs", endpoint_url=ENDPOINT_URL) if DLQ_QUEUE_URL else None


def _required_string(payload, name):
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _validate_refund(payload):
    refund_id = _required_string(payload, "refund_id")
    order_id = _required_string(payload, "order_id")
    account_id = _required_string(payload, "customer_account_id")
    currency = _required_string(payload, "currency")
    reason = _required_string(payload, "reason")
    requested_at = _required_string(payload, "requested_at")

    amount_cents = payload.get("amount_cents")
    if not isinstance(amount_cents, int) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer")
    if currency != "USD":
        raise ValueError("only USD refunds are supported in this local workflow")

    delay_ms = payload.get("processing_delay_ms", 0)
    if not isinstance(delay_ms, int) or delay_ms < 0:
        raise ValueError("processing_delay_ms must be a non-negative integer")

    return {
        "refund_id": refund_id,
        "order_id": order_id,
        "customer_account_id": account_id,
        "amount_cents": amount_cents,
        "currency": currency,
        "reason": reason,
        "requested_at": requested_at,
        "processing_delay_ms": delay_ms,
        "correlation_id": payload.get("correlation_id", ""),
    }


def _settlement_id(refund_id: str) -> str:
    # Business idempotency: same refund_id must settle once.
    return refund_id


def _settlement_s3_key(refund_id: str) -> str:
    # Deterministic S3 location to guarantee "exactly one" object for a refund.
    return f"settlements/{refund_id}/settlement.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_settlement_document(refund: dict, message_id: str, settled_at: str, status: str = "SETTLED"):
    return {
        "settlement_id": _settlement_id(refund["refund_id"]),
        "refund_id": refund["refund_id"],
        "order_id": refund["order_id"],
        "customer_account_id": refund["customer_account_id"],
        "amount_cents": int(refund["amount_cents"]),
        "currency": refund["currency"],
        "reason": refund["reason"],
        "requested_at": refund["requested_at"],
        "settled_at": settled_at,
        "source_message_id": message_id,
        "correlation_id": refund.get("correlation_id", ""),
        "status": status,
    }


def _dynamodb_item_for(refund: dict, message_id: str, settled_at: str, s3_key: str, status: str = "SETTLED"):
    return {
        "settlement_id": _settlement_id(refund["refund_id"]),
        "refund_id": refund["refund_id"],
        "order_id": refund["order_id"],
        "customer_account_id": refund["customer_account_id"],
        "amount_cents": Decimal(refund["amount_cents"]),
        "currency": refund["currency"],
        "reason": refund["reason"],
        "requested_at": refund["requested_at"],
        "settled_at": settled_at,
        "s3_key": s3_key,
        "source_message_id": message_id,
        "correlation_id": refund.get("correlation_id", ""),
        "status": status,
    }


def _ensure_s3_object(refund_or_item: dict, message_id: str, settled_at: str, s3_key: str):
    # If S3 already has the deterministic object, do nothing.
    try:
        s3.head_object(Bucket=BUCKET, Key=s3_key)
        return
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if code not in {"404", "NoSuchKey", "NotFound"}:
            raise

    # Build doc either from the refund payload or from a DynamoDB item.
    if "processing_delay_ms" in refund_or_item or "order_id" in refund_or_item:
        doc_refund = {
            "refund_id": refund_or_item["refund_id"],
            "order_id": refund_or_item["order_id"],
            "customer_account_id": refund_or_item["customer_account_id"],
            "amount_cents": refund_or_item["amount_cents"],
            "currency": refund_or_item["currency"],
            "reason": refund_or_item["reason"],
            "requested_at": refund_or_item["requested_at"],
            "correlation_id": refund_or_item.get("correlation_id", ""),
        }
    else:
        # Dynamo item form
        doc_refund = {
            "refund_id": refund_or_item["refund_id"],
            "order_id": refund_or_item["order_id"],
            "customer_account_id": refund_or_item["customer_account_id"],
            "amount_cents": refund_or_item["amount_cents"],
            "currency": refund_or_item["currency"],
            "reason": refund_or_item["reason"],
            "requested_at": refund_or_item["requested_at"],
            "correlation_id": refund_or_item.get("correlation_id", ""),
        }

    doc = _build_settlement_document(doc_refund, message_id=message_id, settled_at=settled_at)

    s3.put_object(
        Bucket=BUCKET,
        Key=s3_key,
        Body=json.dumps(doc, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
    )


def _settle_refund_idempotent(refund: dict, message_id: str):
    delay_ms = refund.get("processing_delay_ms", 0)
    if delay_ms:
        time.sleep(min(delay_ms / 1000.0, 6.0))

    settled_at = _now_iso()
    settlement_key = _settlement_id(refund["refund_id"])
    s3_key = _settlement_s3_key(refund["refund_id"])

    item = _dynamodb_item_for(refund, message_id=message_id, settled_at=settled_at, s3_key=s3_key)

    try:
        ledger.put_item(Item=item, ConditionExpression=Attr("settlement_id").not_exists())
        # First writer: ensure S3 artifact exists.
        _ensure_s3_object(refund, message_id=message_id, settled_at=settled_at, s3_key=s3_key)
        logger.info("settled refund_id=%s (new), message_id=%s", refund["refund_id"], message_id)
        return settlement_key
    except ClientError as e:
        # Conditional failure -> already settled by another attempt.
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise

    existing = ledger.get_item(Key={"settlement_id": settlement_key}).get("Item")
    if not existing:
        # Very unlikely, but handle safely.
        _ensure_s3_object(refund, message_id=message_id, settled_at=settled_at, s3_key=s3_key)
        # Try again to create ledger (best-effort). If this also fails, we still return.
        try:
            ledger.put_item(Item=item, ConditionExpression=Attr("settlement_id").not_exists())
        except ClientError:
            pass
        return settlement_key

    # Ensure the deterministic S3 artifact exists (in case of prior partial failure).
    _ensure_s3_object(
        existing,
        message_id=existing.get("source_message_id", message_id) or message_id,
        settled_at=existing.get("settled_at", settled_at) or settled_at,
        s3_key=existing.get("s3_key", s3_key) or s3_key,
    )

    logger.info("refund_id=%s already settled, message_id=%s", refund["refund_id"], message_id)
    return settlement_key


def _route_malformed(message_id: str, body_str: str, error: str, record: dict):
    # Persist malformed payload out-of-band for operator inspection.
    now = _now_iso()
    correlation_id = ""
    refund_id = ""
    try:
        parsed = json.loads(body_str) if body_str else {}
        correlation_id = parsed.get("correlation_id", "") if isinstance(parsed, dict) else ""
        refund_id = parsed.get("refund_id", "") if isinstance(parsed, dict) else ""
    except Exception:
        parsed = None

    malformed = {
        "malformed_at": now,
        "message_id": message_id,
        "correlation_id": correlation_id,
        "refund_id": refund_id,
        "error": error,
        "event_source": {
            "eventSource": record.get("eventSource"),
            "eventSourceARN": record.get("eventSourceARN"),
            "awsRegion": record.get("awsRegion"),
        },
        "raw_body": parsed if parsed is not None else body_str,
    }

    # Store in S3 under malformed/ for easy browsing.
    # Deterministic key per message_id: no growth explosion if retried.
    malformed_key = f"malformed/{message_id}.json"
    s3.put_object(
        Bucket=BUCKET,
        Key=malformed_key,
        Body=json.dumps(malformed, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
    )

    if not sqs:
        logger.warning("DLQ_QUEUE_URL not configured; malformed persisted only to S3: %s", malformed_key)
        return

    # Also enqueue a DLQ message so operators can see it in DLQ tooling.
    dlq_payload = {
        "reason": error,
        "s3_malformed_key": malformed_key,
        "original_body": body_str,
        "message_id": message_id,
        "received_at": now,
        "correlation_id": correlation_id,
        "refund_id": refund_id,
    }

    # Best-effort: avoid failing the whole invocation due to DLQ send.
    try:
        sqs.send_message(QueueUrl=DLQ_QUEUE_URL, MessageBody=json.dumps(dlq_payload, separators=(",", ":")))
    except Exception:
        logger.exception("failed sending malformed message to DLQ")


def lambda_handler(event, context):
    records = event.get("Records", []) or []
    logger.info("received batch with %s records", len(records))

    settlement_ids = []
    malformed_count = 0
    failures = []

    for record in records:
        message_id = record.get("messageId", "unknown")
        body_str = record.get("body", "")

        try:
            payload = json.loads(body_str) if body_str else {}
            refund = _validate_refund(payload)
            settlement_id = _settle_refund_idempotent(refund, message_id=message_id)
            settlement_ids.append(settlement_id)
        except ValueError as e:
            malformed_count += 1
            logger.warning("malformed refund message_id=%s: %s", message_id, str(e))
            _route_malformed(message_id=message_id, body_str=body_str, error=str(e), record=record)
            # Treat as successfully handled: we don't want to reprocess the rest of the batch.
            continue
        except Exception as e:
            logger.exception("failed processing record message_id=%s", message_id)
            failures.append({"itemIdentifier": message_id})

    response = {
        "processed": len(records),
        "settlements": len(settlement_ids),
        "malformed_handled": malformed_count,
        "settlement_ids": settlement_ids,
    }

    if failures:
        # For non-malformed unexpected errors, allow SQS partial retry semantics.
        # Even if the emulator doesn't strictly enforce it, idempotency protects from duplicates.
        response["batchItemFailures"] = failures

    logger.info(
        "completed batch settlements=%s malformed=%s failures=%s",
        len(settlement_ids),
        malformed_count,
        len(failures),
    )
    return response
