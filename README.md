## Task Overview

This project models a marketplace refund-settlement worker running on real AWS Lambda and DynamoDB in the AWS account provided to you. A batch of refund requests is handed to the function; for each one it records the settlement in a ledger table and adds the amount to the customer's refunded total in a balances table. The worker has been in use for a few weeks and the basic happy path works. Recently, a few of the teams that depend on it have reported behaviour that does not match what they expect from a system that moves money. Their reports are listed under Objectives. Your job is to look into each one and harden the workflow so the business outcome stays correct.

## Objectives
The objectives in this assessment are open-ended on purpose. Use your skill and judgement to achieve the objectives in the best possible way. Mention your assumptions:

- The finance team was reconciling last week's payouts and noticed that one customer had been refunded twice for a single order. This should not happen.
- The QA team was running a routine batch of refund requests and noticed that when one request in the batch was bad, the good ones next to it did not go through either.
- The operations team went looking for the bad request that caused that batch to fail and could not find it anywhere.
- The QA team noticed that a refund that takes a little longer than usual to process was left half recorded: the ledger says it was settled, but the customer's refunded total never changed.
- The on-call engineer tried to follow a single refund through the system while investigating the above and found it was not possible to tell which log lines and records belonged to it.

## Working with AWS
- **Your workspace is already signed in.** The terminal and the editor are connected to the AWS account provided to you, so the AWS CLI works as it is (`aws sts get-caller-identity` shows which account). The Open AWS Console button opens the same account in your browser; use the Asia Pacific (Mumbai) region, `ap-south-1`, where this stack lives. AWS CloudShell, which you will also see in the console, is another place to run AWS CLI commands in the same account.
- **Here is what is deployed.** The Lambda function `refund-settlement-worker`, the DynamoDB tables `refund-settlement-ledger` and `refund-customer-balances`, and the function's log group in CloudWatch. In the console look under Lambda > Functions, DynamoDB > Tables (Explore items shows the rows) and CloudWatch > Log groups.
- **Editing code in the editor only changes your sandbox.** After your changes, run `bash build.sh` in the terminal. It rebuilds and redeploys, and then AWS reflects your work. Refresh the console to see it.
- **Experiments and checks run against what is deployed**, so rebuild before you try a change. `scripts/inspect_state.sh` shows what the tables hold, and `scripts/reset_state.sh` clears both tables between experiments.
- **Treat the console as read-only.** Changes made by hand there are not part of your solution, and the next build may overwrite them.

## Helpful Tips

- Get the stack running and watch a normal refund go through end to end before you touch anything.
- Reproduce what each team saw before deciding what to change.
- Think about what correct means for a system that moves money, not just whether the code runs without errors.
- Whatever you change should still be checkable by hand afterwards.

## How to Verify

- Delivering the same refund request more than once should result in that customer being refunded exactly once, with a single ledger record.
- A batch that contains one bad request should finish normally, and every good request in it should be recorded exactly once.
- A bad request should be findable afterwards by an operator, who can see exactly what was sent.
- A refund that takes longer than usual to process should finish, and its ledger entry and the customer's refunded total should always agree, even if it arrives twice at the same moment.
- Picking any one refund should let you find every log line and every stored record that belongs to it.
- The scripts under `tests/` exercise these behaviours once `build.sh` reports the stack is ready. `scripts/` has helpers to send a refund, deliver it again, send a mixed batch, look at the stored data and clear it between experiments.
