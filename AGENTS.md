# AGENTS.md — `Bojjifomo/solana-1bin-farmer`

## Operating Rules
1. **Zero Secrets in Git / Chat / Logs**: Never commit `.env`, `SOLANA_PRIVATE_KEY`, `DLMM_PRIVATE_KEY`, `DLMM_KEYPAIR`, `HELIUS_API_KEY`, `TELEGRAM_BOT_TOKEN`, or `data/` runtime state.
2. **Offline-Safe Testing**: Always run automated tests with `FARMER_OFFLINE=1`. Never broadcast live mainnet transactions during tests.
3. **Verify Before Shipping**:
   - `FARMER_OFFLINE=1 python3 -m unittest discover -s farmer/tests -v`
   - `node --check farmer/executor/rpc.mjs farmer/executor/keys.mjs farmer/executor/swap.mjs farmer/executor/farmer_tx.mjs`
   - `node --check farmer/web/app.js`
4. **UI Craft & Anti-Slop**: Keep semantic tokens in `farmer/web/tokens.css`, `tabular-nums` on all numeric columns, zero nested cards, and destructive buttons strictly styled with `.btn-danger` (never `.btn-primary`).
