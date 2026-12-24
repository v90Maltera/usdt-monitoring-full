# Original bot → Mini App feature parity audit

Source of truth: `bot/botTTT_ux_update.py` in this repository. This is an implementation checklist, not a claim that every item is already complete.

## Existing bot commands and their Mini App equivalents

| Original bot command / flow | Mini App/API equivalent | Audit |
|---|---|---|
| `/start`, `/app` | Telegram Mini App launch and authenticated session | Present |
| `/registergroup`, `my_chat_member` | Group registry in `bot_groups`; admin Groups screen | Present |
| `/help` | Role-specific in-app help screen with original bot command reference | Present |
| Admin menu / `/menu` | Admin navigation: overview, wallets, groups, paginated transactions, expenses, reports and paginated request queues | Present |
| `/addwallet` | Admin wallet create modal + API | Present |
| `/wallets` | Admin Wallets screen | Present |
| `/delwallet` | Admin delete wallet with history protection | Present |
| `/setgroup` | Wallet group assignment API/UI | Present |
| `/pinwallet` | Publish/pin wallet address API/UI | Present |
| `/balance` and refresh-all | Admin manual TRONGrid balance refresh | Present |
| `/transactions` | Admin transactions screen with group/wallet filters | Present |
| Wallet balance/history in group menu | Member group detail supports per-wallet balance refresh and server-filtered, paginated transfer history | Present |
| `/expense` | Admin manual expense form | Present |
| `/expenses` | Admin expense journal, reports, filters and CSV | Present |
| Group expense browser (group → wallet → period → pages) | Admin group → wallet drill-down and period filters; member group expense journal is paginated | Present |
| `/deleteexpense` | Admin delete expense with confirmation | Present |
| Member expense request + optional photo | Member form, private receipt storage, admin approve/reject | Present |
| Expense request status and notifications | Admin decisions, requester/group notifications; members can view paginated group request history | Present |
| Payout request flow / `/request` | Member payout form, admin request queue | Present |
| Payout cancel / start payment / TXID confirmation | Admin payout state machine and confirmed USDT TRC20 TXID validation | Present |
| Payout screenshot confirmation | Admin uploads private screenshot after starting confirmation; it is published into the Telegram group and remains available to requester/admin in Mini App; marked as manual proof, separate from on-chain TXID verification | Restored |
| Admin payout history and balance shortcuts | Paginated payout queue, wallet balance refresh and reports screens | Present |
| `/cancel` | Explicit cancellation navigation on member request forms; modal forms provide close/cancel controls | Present |

## Cross-cutting requirements

- Members see only groups where Telegram confirms current membership.
- A member sees group-level wallet balances, group transactions and group expenses; never other groups.
- Members see only their own payout and expense requests.
- Admin-only operations remain protected by backend role checks.
- Telegram `initData` is verified server-side; local development auth is loopback-only.
- TRON addresses are Base58Check validated. TXID-confirmed payouts are checked for a confirmed USDT TRC20 transfer, recipient and exact amount.
- Manual screenshot payout proof is explicitly unverified and must never be described as blockchain-verified.
- SQLite data is preserved. API writes make online backups; a missing database fails closed rather than creating an empty database.
- Real Telegram and TRONGrid integrations require live credentials and deployment smoke tests.

## Remaining work

1. Run end-to-end smoke tests in a real Telegram Mini App for both admin and member accounts.
2. Verify real Telegram `getChatMember`, admin notifications, group photo publication and TRONGrid refresh/confirmed-TXID checks using deployment credentials.
3. Validate the production `majestic_usdt.sqlite3` on a separate copy. The production database is not stored in this repository; current automated tests build a temporary database from the original bot's schema.
4. Expand regression coverage for remaining edge cases and failure/retry paths.
## Changes in this branch

- Member request history exposes the requester's own stored expense receipt.
- Admin group API/UI exposes per-group wallet balance and expense totals.
- Group expense totals use Python `Decimal` arithmetic rather than SQLite `REAL`, avoiding binary floating-point rounding.
- Member group balance can be refreshed per wallet; transaction history is filtered server-side by wallet and paginated; group expenses and group expense requests have pagination.
- Admin expense journal filters by group, wallet and 24h/7d/30d/all period, with 50-row pagination, filtered counts and a group → wallet drill-down.
- Admin transaction history and payout/expense request queues now use 50-row pages with server-side totals.
- Added member group expense-request history, per-wallet balance refresh with membership enforcement, and role-specific in-app help plus form cancellation.
- Legacy payout screenshot confirmation is restored: the private proof is stored, published to the Telegram group as a photo, and available to the requester/admin in Mini App; it is explicitly manual/unverified, separate from TXID verification.
- Both manual-proof and TXID payout confirmation are restricted to the administrator who started that payout's confirmation; orphaned proof files are removed if the database update fails.
- Manual payout proofs use unique per-upload filenames, so a failed concurrent upload cannot remove a proof already committed by another request.
- Member request history returns only user-facing fields; internal admin IDs, Telegram message IDs and Telegram file IDs are not exposed to ordinary members.
- SQLite deployment now has a backup-first offline additive migration command and a read-only schema/integrity preflight; neither starts Telegram polling.
- Admin expense and request queue pagination clamps back to the last valid page after records are removed or processed.
- GitHub Actions CI checks Python compilation, frontend JavaScript syntax and pytest integration tests.
