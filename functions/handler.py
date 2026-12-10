import json
import logging
import os
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

LEDGER_TABLE = os.environ["LEDGER_TABLE"]
BALANCES_TABLE = os.environ["BALANCES_TABLE"]

dynamodb = boto3.client("dynamodb")
_serializer = TypeSerializer()

MAX_TRANSACTION_ATTEMPTS = 4


def _typed(item):
    return {key: _serializer.serialize(value) for key, value in item.items()}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _required_string(payload, name):
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _validate_refund(payload):
    if not isinstance(payload, dict):
        raise ValueError("refund request must be a JSON object")

    refund_id = _required_string(payload, "refund_id")
    order_id = _required_string(payload, "order_id")
    account_id = _required_string(payload, "customer_account_id")
    currency = _required_string(payload, "currency")
    reason = _required_string(payload, "reason")
    requested_at = _required_string(payload, "requested_at")

    amount_cents = payload.get("amount_cents")
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer")
    if currency != "USD":
        raise ValueError("only USD refunds are supported in this workflow")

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


def _pay_out_via_provider(refund):
    # Stands in for the call to the external payout provider.
    delay_ms = refund.get("processing_delay_ms", 0)
    if delay_ms:
        time.sleep(min(delay_ms / 1000.0, 6.0))


def _cancellation_codes(exc):
    return [reason.get("Code") for reason in exc.response.get("CancellationReasons", [])]


def _settle_refund(refund, message_id):
    """Settle one refund exactly once. Returns "SETTLED" or "DUPLICATE"."""
    # The payout provider call happens first; the ledger row and the balance
    # change are then committed together, or not at all.
    _pay_out_via_provider(refund)

    # One refund id -> one settlement id, so a repeat can never look like a new refund.
    settlement_id = f"set-{refund['refund_id']}"
    item = {
        "settlement_id": settlement_id,
        "refund_id": refund["refund_id"],
        "order_id": refund["order_id"],
        "customer_account_id": refund["customer_account_id"],
        "amount_cents": refund["amount_cents"],
        "currency": refund["currency"],
        "reason": refund["reason"],
        "requested_at": refund["requested_at"],
        "settled_at": _now_iso(),
        "source_message_id": message_id,
        "correlation_id": refund.get("correlation_id", ""),
        "status": "SETTLED",
    }
    transact_items = [
        {
            "Put": {
                "TableName": LEDGER_TABLE,
                "Item": _typed(item),
                "ConditionExpression": "attribute_not_exists(settlement_id)",
            }
        },
        {
            "Update": {
                "TableName": BALANCES_TABLE,
                "Key": {"customer_account_id": {"S": refund["customer_account_id"]}},
                "UpdateExpression": "ADD refunded_cents :amount",
                "ExpressionAttributeValues": {":amount": {"N": str(refund["amount_cents"])}},
            }
        },
    ]

    for attempt in range(1, MAX_TRANSACTION_ATTEMPTS + 1):
        try:
            dynamodb.transact_write_items(TransactItems=transact_items)
            return "SETTLED"
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            codes = _cancellation_codes(exc)
            if "ConditionalCheckFailed" in codes:
                return "DUPLICATE"
            if "TransactionConflict" in codes and attempt < MAX_TRANSACTION_ATTEMPTS:
                # Another delivery of the same refund is committing right now; look again.
                time.sleep(0.1 * attempt)
                continue
            raise
    return "DUPLICATE"


def _record_rejection(message_id, body, reason):
    correlation_id = ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            correlation_id = str(parsed.get("correlation_id", ""))
    except (TypeError, ValueError):
        pass

    item = {
        "settlement_id": f"rejected-{message_id}",
        "status": "REJECTED",
        "reason": reason,
        "raw_body": body if isinstance(body, str) else json.dumps(body),
        "source_message_id": message_id,
        "correlation_id": correlation_id,
        "received_at": _now_iso(),
    }
    try:
        dynamodb.put_item(
            TableName=LEDGER_TABLE,
            Item=_typed(item),
            ConditionExpression="attribute_not_exists(settlement_id)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def lambda_handler(event, context):
    records = event.get("Records", [])
    logger.info("received batch with %s records", len(records))

    results = []
    failures = []

    for record in records:
        message_id = record.get("messageId", "unknown")
        body = record.get("body", "")

        try:
            refund = _validate_refund(json.loads(body))
        except (TypeError, ValueError) as exc:
            logger.warning("rejected message_id=%s reason=%s", message_id, exc)
            try:
                _record_rejection(message_id, body, str(exc))
                results.append({"messageId": message_id, "status": "REJECTED"})
            except Exception:
                logger.exception("could not record rejection message_id=%s", message_id)
                failures.append({"itemIdentifier": message_id})
            continue

        try:
            status = _settle_refund(refund, message_id)
        except Exception:
            logger.exception(
                "settlement failed refund_id=%s correlation_id=%s message_id=%s",
                refund["refund_id"],
                refund["correlation_id"],
                message_id,
            )
            failures.append({"itemIdentifier": message_id})
            continue

        logger.info(
            "%s refund_id=%s correlation_id=%s message_id=%s",
            status.lower(),
            refund["refund_id"],
            refund["correlation_id"],
            message_id,
        )
        results.append(
            {"messageId": message_id, "refundId": refund["refund_id"], "status": status}
        )

    logger.info("completed batch results=%s failures=%s", len(results), len(failures))
    return {"results": results, "batchItemFailures": failures}
