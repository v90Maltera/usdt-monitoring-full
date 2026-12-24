# Original bot → Mini App feature parity audit

Source of truth: `bot/botTTT_ux_update.py` in the same repository. This document is an implementation checklist, not a claim that every item is already complete.

## Existing bot commands and their Mini App equivalents

| Original bot command / flow | Mini App/API equivalent | Audit |
|---|---|---|
| `/start`, `/app` | Telegram Mini App launch and authenticated session | Present |
| `/registergroup`, `my_chat_member` | Group registry in `bot_groups`; admin Groups screen | Present |
| `/help` | Mini App navigation and README/Telegram setup docs | Review copy and in-app help |
| Admin menu / `/menu` | Admin navigation: overview, wallets, groups, transactions, expenses, reports, requests | Present |
| `/addwallet` | Admin wallet create modal + POST wallets | Present |
| `/wallets` | Admin Wallets screen | Present |
| `/delwallet` | Admin delete wallet with history protection | Present |
| `/setgroup` | Wallet group assignment API/UI | Present |
| `/pinwallet` | Publish/pin wallet address API/UI | Present |
| `/balance` and refresh-all | Admin manual TRONGrid balance refresh | Present |
| `/transactions` | Admin transactions screen with group/wallet filters | Present |
| Wallet history in group menu | Member group detail has a wallet selector that filters the recent transaction history | Implemented in this branch |
| `/expense` | Admin manual expense form | Present |
| `/expenses` | Admin expense list, reports, filters and CSV | Present |
| Group expense browser (group → wallet → period → pages) | Admin expense journal now filters by group, wallet and period; reports retain aggregate breakdowns. Pagination is still a follow-up | Partially implemented |
| `/deleteexpense` | Admin delete expense with confirmation | Present |
| Member expense request + optional photo | Member form, private receipt storage, admin approve/reject | Present |
| Expense request status and notifications | Admin decisions, requester/group notifications | Present |
| Payout request flow / `/request` | Member payout form, admin request queue | Present |
| Payout cancel / start payment / TXID confirmation | Admin payout state machine and confirmed USDT TRC20 TXID validation | Present |\n| Payout screenshot confirmation | Admin can upload a private screenshot after starting confirmation; request is marked paid as manual proof, clearly distinguished from on-chain TXID verification; requester/admin can view it | Restored with explicit manual-proof warning |
| Admin payout history and balance shortcuts | Admin transactions, wallets and reports screens | Review navigation parity |
| `/cancel` | Form cancellation in Mini App | Review UX parity |

## Cross-cutting requirements

- Members see only groups where Telegram confirms current membership.
- A member sees group-level wallet balances, group transactions and group expenses; never other groups.
- Members see only their own payout and expense requests.
- Admin-only operations remain protected by backend role checks.
- Telegram `initData` is verified server-side; local development auth is loopback-only.
- TRON addresses are Base58Check validated. A payout is marked chain-verified only after checking the confirmed USDT TRC20 transfer, recipient and exact amount.
- SQLite data is preserved. API writes make online backups; missing database must fail closed rather than create an empty database.
- Real Telegram and TRONGrid integrations require live credentials and deployment smoke tests.

## Work items

1. Add dedicated member per-wallet transaction history in a selected group.
2. Add admin group expense drill-down (group → wallet/all wallets → 24h/7d/30d/all → paginated records and safe delete).
3. Review original bot's payout screenshot-only confirmation. If restored, label it explicitly as manual/unverified proof and keep it separate from verified TXID payments.
4. Run and expand integration tests for each parity item, access boundary and state transition.
5. Validate the real legacy SQLite database on a copy before production migration or deployment.

## Recent branch changes

- Member request history exposes the requester's own stored expense receipt.
- Admin group API/UI exposes per-group wallet balance and expense totals.
- Group expense totals use Python `Decimal` arithmetic rather than SQLite `REAL`, avoiding binary floating-point rounding.\n- Member group transaction history can be filtered by wallet.\n- Admin expense journal filters by group, wallet and 24h/7d/30d/all period.\n- Legacy payout screenshot confirmation is restored as manual/unverified proof, stored privately and visible only to the requester/admin; TXID-based payment verification remains separate.\n- GitHub Actions CI checks Python compilation, frontend JavaScript syntax and pytest integration tests.
