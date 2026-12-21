// All settlement arithmetic stays in integer token units until presentation.
import { submitOnce } from "./rpc.mjs";

export const WSOL = "So11111111111111111111111111111111111111112";
const TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";

export function check(ok, reason) {
  if (!ok) throw new Error(reason);
}

export function verifyMint(info) {
  // Refuse unsupported extensions, including mutable transfer fee schedules.
  check(info?.owner?.toString() === TOKEN && info.data?.parsed?.type === "mint"
    && info.data.parsed.info?.isInitialized === true, "Unsupported or unknown mint program");
}

function exact(n) {
  check(Number.isSafeInteger(n) && n >= 0, "Invalid receipt amount");
  return BigInt(n);
}

export function receipt(tx, owner, mint, position) {
  const { meta, transaction } = tx;
  const keys = transaction.message.accountKeys.map(k => k.pubkey.toString());
  check(meta && meta.err === null && keys[0] === owner && keys.length === meta.preBalances.length
    && keys.length === meta.postBalances.length, "Invalid payer or transaction metadata");
  const rentAccounts = new Set();
  if (position) {
    const index = keys.indexOf(position);
    if (index > 0) rentAccounts.add(index);
  }
  function balance(rows) {
    check(Array.isArray(rows), "Missing token balances");
    let amount = 0n;
    for (const row of rows) {
      if (row.mint === mint) check(row.owner, "Missing mint owner");
      if (row.owner !== owner) continue;
      check(row.accountIndex > 0 && row.accountIndex < keys.length, "Invalid account");
      rentAccounts.add(row.accountIndex);
      if (row.mint === mint) amount += BigInt(row.uiTokenAmount.amount);
      if (row.mint === WSOL) check(row.uiTokenAmount.amount === "0", "Existing wrapped SOL");
    }
    return amount;
  }
  const token = balance(meta.postTokenBalances) - balance(meta.preTokenBalances);
  const change = i => exact(meta.postBalances[i]) - exact(meta.preBalances[i]);
  const rent = [...rentAccounts].reduce((sum, i) => sum + change(i), 0n);
  const fee = exact(meta.fee); // includes compute priority fee, never add it twice
  return { token, sol: change(0) + fee + rent, rent, fee };
}

export function reconcileClose(before, after, legs) {
  check(legs.length, "Empty close");
  const token = legs.reduce((sum, leg) => sum + leg.token, 0n);
  const sol = legs.reduce((sum, leg) => sum + leg.sol, 0n);
  check(legs.every(l => l.token >= 0n && l.sol >= 0n) && after - before === token,
    "Unreconciled close proceeds");
  return { token, sol };
}

export function checkLive(live, offline) {
  check(live && offline !== "1", "Explicit live mode required, offline execution blocked");
}

export function toBigIntFloor(value) {
  if (typeof value === "bigint") return value;
  const s = String(value ?? "0").trim();
  if (!s) return 0n;
  if (/^-?\d+$/.test(s)) return BigInt(s);
  const m = s.match(/^(-?\d+)\.\d+$/);
  if (m) return BigInt(m[1]);
  const n = Number(s);
  check(Number.isFinite(n), "Invalid numeric amount");
  return BigInt(Math.floor(n));
}

export function sanitizeError(err) {
  const raw = String(err?.message || err || "Executor failed");
  return raw
    .replace(/api-key=[^&\s]+/gi, "api-key=REDACTED")
    .replace(/\b[1-9A-HJ-NP-Za-km-z]{64,}\b/g, "[REDACTED]")
    .replace(/\b0x[0-9a-fA-F]{64}\b/g, "[REDACTED]")
    .slice(0, 240);
}

export async function settle({ connection, tx, signature, expiry, owner, mint, position, record, leg }) {
  const raw = tx.serialize();
  const result = await submitOnce(connection, raw, {
    sig: signature, lastValidBlockHeight: expiry, position, leg,
  }, record);
  const amounts = receipt(result, owner, mint, position);
  const { default: bs58 } = await import("bs58");
  const budget = (result.transaction.message.instructions || [])
    .filter(ix => ix.programId?.toString() === "ComputeBudget111111111111111111111111111111" && typeof ix.data === "string" && ix.data.length > 0)
    .map(ix => Buffer.from(bs58.decode(ix.data)));
  record({ state: "settled", sig: signature, leg, priorityLamports: priorityPaid(budget, amounts.fee),
    tokenRaw: String(amounts.token), solRaw: String(amounts.sol),
    feeLamports: Number(amounts.fee), rentLamports: Number(amounts.rent) });
  return { sig: signature, ...amounts };
}

// Parsed metadata includes the full fee. Split priority only for an explicit CU limit.
export function priorityPaid(budget, total) {
  const limit = budget.find(data => data[0] === 2);
  const price = budget.find(data => data[0] === 3);
  if (!price) return 0;
  if (!limit) return null;
  const units = BigInt(Math.min(1400000, limit.readUInt32LE(1)));
  const priority = (units * price.readBigUInt64LE(1) + 999999n) / 1000000n;
  return priority <= total ? Number(priority) : null;
}
