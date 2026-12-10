# Solution Steps

1. Make settlement idempotent at the business key. Derive the settlement id from `refund_id` (`set-<refund_id>`) instead of from the message id plus a random suffix, so every delivery of the same refund, under any message id, aims at the same ledger row.

2. Make the ledger write and the balance change one atomic unit. Replace the separate `put_item` and `update_item` with a single DynamoDB `TransactWriteItems` call: a `Put` on the ledger with `ConditionExpression attribute_not_exists(settlement_id)` and an `Update` on the balances table with `ADD refunded_cents :amount`. If the condition fails the whole transaction is cancelled, so a repeat delivery neither adds a second ledger row nor credits the customer again. Treat a `TransactionCanceledException` whose cancellation reason is `ConditionalCheckFailed` as "already settled" and move on.

3. Handle the payout call before committing. Run the (slow) payout provider call first and commit the ledger row and the balance together afterwards, so a function that is cut off mid-way can no longer leave a ledger entry without the matching balance change.

4. Cope with two deliveries of the same refund committing at the same instant. DynamoDB can cancel one of two concurrent transactions on the same item with a `TransactionConflict` reason. Retry a few times with a short pause; the retry then sees the committed row and returns "already settled".

5. Isolate bad records. Wrap the handling of each record separately. Validation and JSON errors must not stop the loop. Report records that really fail to process in `batchItemFailures` and let the invocation return normally.

6. Make bad requests findable. For a record that fails validation, write a `REJECTED` row to the ledger table (`settlement_id = rejected-<message id>`) holding the reason, the raw body and the correlation id, using a conditional put so replays do not duplicate it.

7. Raise the Lambda timeout in `infra/main.tf` from 3 seconds to 15 seconds so that a slow payout (up to 6 seconds in this workflow) finishes, and the transaction retries still fit.

8. Add the refund id, correlation id and message id to every log line the function writes for a record, and store the correlation id on every ledger row.

9. Redeploy with `bash build.sh`, then run `tests/check_idempotent_replay.sh`, `tests/check_mixed_batch_isolation.sh` and `tests/check_slow_refund.sh`. Replaying a refund leaves one ledger row and one credit; the mixed batch settles both healthy refunds once and leaves the bad request visible as a `REJECTED` row; two simultaneous slow deliveries finish cleanly with one ledger row and a single credit.
