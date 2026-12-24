# AGENTS.md — `Bojjifomo/solana-1bin-farmer`

## Operating Rules
1. **Zero Secrets in Git / Chat / Logs**: Never commit `.env`, `SOLANA_PRIVATE_KEY`, `DLMM_PRIVATE_KEY`, `DLMM_KEYPAIR`, `HELIUS_API_KEY`, `TELEGRAM_BOT_TOKEN`, or `data/` runtime state.
2. **Offline-Safe Testing**: Always run automated tests with `FARMER_OFFLINE=1`. Never broadcast live mainnet transactions during tests.
3. **Verify Before Shipping**:
   - `FARMER_OFFLINE=1 python3 -m unittest discover -s farmer/tests -v`
   - `node --check farmer/executor/rpc.mjs farmer/executor/keys.mjs farmer/executor/swap.mjs farmer/executor/farmer_tx.mjs`
   - `for f in farmer/web/*.js; do node --check "$f"; done`
   - `FARMER_OFFLINE=1 python3 scripts/check_layout.py` and `scripts/check_arena_layout.py` for UI changes. Install `scripts/requirements-dev.txt` first, it adds the axe-core accessibility check
4. **UI Craft & Anti-Slop**: Keep semantic tokens in `farmer/web/tokens.css`, `tabular-nums` on all numeric columns, zero nested cards, and destructive buttons strictly styled with `.btn-danger` (never `.btn-primary`).
5. **Paper Is Not Live**: Arena and Coin Lab code must never call a signing action, create a `FarmerEngine` task or change `dry_run`. Unknown fee, depth or tax data earns nothing and never passes a gate. See `CODEBASE_MAP.md`.
6. **`GET /api/tasks`** stays in-memory, lock-free and RPC-free. AGY Office polls it.
