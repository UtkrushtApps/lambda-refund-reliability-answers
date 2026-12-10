# Solution Steps

1. Make Lambda settlements idempotent at the business key level: treat `refund_id` as the single logical settlement. In the handler, compute a deterministic `settlement_id=refund_id` and a deterministic S3 key like `settlements/{refund_id}/settlement.json`. Remove any random UUID from the artifact identity.

2. Prevent duplicate ledger inserts under redelivery/concurrency: write to DynamoDB using a conditional `PutItem` with `ConditionExpression attribute_not_exists(settlement_id)`. If the insert condition fails, fetch the existing item and skip settlement creation (but still ensure the deterministic S3 artifact exists to handle prior partial failures).

3. Harden the batch handler to isolate malformed messages: wrap each SQS record processing in try/except. For validation errors (`ValueError`), do not throw and do not fail the batch; instead route the malformed payload to an operator-inspectable location and continue processing other records in the batch.

4. Route malformed payloads for inspection without blocking healthy work: persist a `malformed/{message_id}.json` object to the settlements S3 bucket, and also send a message to the SQS DLQ (configure DLQ URL in Lambda env). Ensure this routing is best-effort and never causes healthy processing to fail.

5. Adjust queue/Lambda timing to avoid unsafe redelivery during slow processing: in Terraform set `aws_sqs_queue.refund_requests.visibility_timeout_seconds` to a value strictly greater than the Lambda function `timeout` (keep Lambda timeout at 10s and set visibility to 30s). This satisfies the provided timing check.

6. Update Terraform IAM and configuration: allow the Lambda role to `sqs:SendMessage` to the DLQ queue, and pass `DLQ_QUEUE_URL` to the Lambda via environment variables.

7. Redeploy Terraform and confirm with the provided scripts/tests: run `build.sh`, then run `tests/check_idempotent_replay.sh`, `tests/check_mixed_batch_isolation.sh`, and `tests/check_delivery_timing.sh`. Verify that replaying the same refund produces exactly one S3 object and one DynamoDB item, and that malformed items are visible in the DLQ while healthy items settle exactly once.

