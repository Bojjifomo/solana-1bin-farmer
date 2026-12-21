// Resilient Solana RPC connection with HTTP/1.1 fallback (avoids Node 22 undici HTTP/2 GOAWAY)
// and per-host/per-method call counting so Helius credits are tracked transparently.
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
let _Connection = null;
const getConnectionCtor = () => (_Connection ||= require("@solana/web3.js").Connection);

try {
  const undici = await import("undici");
  if (undici?.Agent && undici?.setGlobalDispatcher) {
    undici.setGlobalDispatcher(new undici.Agent({ allowH2: false }));
  }
} catch {}

export const PUBLIC_RPC = "https://api.mainnet-beta.solana.com";
const stats = { calls: 0, byHost: {}, byMethod: {} };
const sleep = ms => new Promise(r => setTimeout(r, ms));

const TRANSIENT_CODES = new Set([
  "UND_ERR_INFO",
  "UND_ERR_SOCKET",
  "UND_ERR_CLOSED",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
  "ECONNRESET",
  "ETIMEDOUT",
  "EPIPE",
  "EAI_AGAIN",
]);

export function isTransientFetchError(err) {
  if (!err) return false;
  const code = String(err.code || err.cause?.code || "");
  if (TRANSIENT_CODES.has(code)) return true;
  const msg = `${err.message || ""} ${err.cause?.message || ""}`;
  return /GOAWAY|fetch failed|other side closed|socket hang up|ECONNRESET|ETIMEDOUT|UND_ERR_/i.test(msg);
}

export async function resilientFetch(input, init, { maxTries = 4, fetchImpl = fetch, sleepFn = sleep } = {}) {
  let lastErr;
  for (let attempt = 0; attempt < maxTries; attempt++) {
    try {
      let reqInit = init;
      if (attempt > 0) {
        const hdrs = new Headers(init?.headers || {});
        hdrs.set("connection", "close");
        reqInit = { ...(init || {}), headers: hdrs };
      }
      const res = await fetchImpl(input, reqInit);
      if (
        attempt + 1 < maxTries &&
        (res.status === 502 || res.status === 503 || res.status === 504 || (res.status >= 520 && res.status <= 524))
      ) {
        try { await res.body?.cancel?.(); } catch {}
        await sleepFn(250 * (2 ** attempt));
        continue;
      }
      return res;
    } catch (err) {
      lastErr = err;
      if (attempt + 1 >= maxTries || !isTransientFetchError(err)) throw err;
      await sleepFn(250 * (2 ** attempt));
    }
  }
  throw lastErr;
}

const label = url => {
  try {
    const h = new URL(url).hostname;
    return /helius/i.test(h) ? "helius" : h === new URL(PUBLIC_RPC).hostname ? "public" : h;
  } catch {
    return "?";
  }
};

function countingFetch(url) {
  const host = label(url);
  return (input, init) => {
    let methods = [];
    try {
      const body = JSON.parse(init?.body ?? "null");
      methods = (Array.isArray(body) ? body : [body]).map(b => b?.method).filter(Boolean);
    } catch {}
    for (const m of methods.length ? methods : ["?"]) {
      stats.calls++;
      stats.byHost[host] = (stats.byHost[host] || 0) + 1;
      stats.byMethod[m] = (stats.byMethod[m] || 0) + 1;
    }
    // Never apply transport retries to a submission.
    if (methods.includes("sendTransaction")) return fetch(input, init);
    return resilientFetch(input, init);
  };
}

const make = url => new (getConnectionCtor())(url, { commitment: "confirmed", disableRetryOnRateLimit: true, fetch: countingFetch(url) });

export function keyedUrl() {
  if (process.env.SOLANA_RPC_URL) return process.env.SOLANA_RPC_URL.trim();
  if (process.env.HELIUS_API_KEY) {
    return `https://mainnet.helius-rpc.com/?api-key=${process.env.HELIUS_API_KEY.trim()}`;
  }
  return null;
}

export const tradeConnection = () => make(keyedUrl() || PUBLIC_RPC);

export async function withReadConnection(fn) {
  const url = keyedUrl();
  if (url) {
    try {
      return await fn(make(url));
    } catch {}
  }
  return await fn(make(PUBLIC_RPC));
}

export const rpcStats = () => stats;
export const connectionFor = url => make(url);

// One file per operation. Store only public identifiers and accounting data.
// Exclusive creation prevents reusing an intent even after a process crash.
import { openSync, writeSync, fsyncSync, closeSync } from "node:fs";

export function beginIntent(path, intent) {
  const fd = openSync(path, "wx", 0o600);
  const record = event => {
    writeSync(fd, JSON.stringify({ ...event, ts: Date.now() }) + "\n");
    fsyncSync(fd);
  };
  record({ state: "started", ...intent });
  return { record, close: () => closeSync(fd) };
}

export function isDefinitePreflightError(err) {
  if (!err) return false;
  const msg = `${err.message || ""} ${err.cause?.message || ""} ${JSON.stringify(err.logs || "")}`;
  // AlreadyProcessed or transport/timeout errors are ambiguous, never definite pre-send refusals.
  if (/already been processed|alreadyprocessed|timeout|timed out|socket|fetch failed|GOAWAY|ECONNRESET|429|502|503|504/i.test(msg)) {
    return false;
  }
  return /simulation failed|custom program error|insufficient (funds|lamports)|blockhash not found|accountnotfound|invalid account data|slippage|exceededslippage|0x[0-9a-f]+/i.test(msg);
}

export async function reconcile(connection, sig, lastValidBlockHeight, attempts = 40, { raw = null, sleepFn = sleep } = {}) {
  const forwardSteps = attempts > 4 ? new Set([4, 12]) : new Set();
  for (let i = 0; i < attempts; i++) {
    if (i) await sleepFn(attempts > 4 ? 1000 : 600);
    const [status, height] = await Promise.allSettled([
      connection.getSignatureStatuses([sig], { searchTransactionHistory: true }),
      connection.getBlockHeight("confirmed"),
    ]);
    const s = status.value?.value?.[0];
    if (["confirmed", "finalized"].includes(s?.confirmationStatus)) {
      for (let r = 0; r < 3; r++) {
        if (r) await sleepFn(500);
        const tx = await connection.getParsedTransaction(sig, {
          commitment: "confirmed", maxSupportedTransactionVersion: 0,
        }).catch(() => null);
        if (tx?.meta && tx.transaction.signatures[0] === sig) return tx;
      }
    }
    // Expiration alone cannot disprove a landing before expiry.
    if (!s && height.value > lastValidBlockHeight) break;
    // Bounded byte-identical re-forward of the exact same signed transaction on suspected packet drop.
    if (!s && raw && forwardSteps.has(i) && (height.value == null || height.value <= lastValidBlockHeight)) {
      try {
        await connection.sendRawTransaction(raw, { skipPreflight: true, maxRetries: 0 });
      } catch {}
    }
  }
  throw new Error("confirmation_unknown");
}

export async function submitOnce(connection, raw, signed, record, attempts) {
  const { sig, lastValidBlockHeight } = signed;
  if (!sig || !Number.isSafeInteger(lastValidBlockHeight)) throw new Error("Missing signature/expiry");
  record({ ...signed, state: "signed" });
  try {
    await connection.sendRawTransaction(raw, { skipPreflight: false, maxRetries: 0 });
  } catch (err) {
    if (isDefinitePreflightError(err)) {
      const reason = String(err?.message || "Preflight refused").slice(0, 180);
      record({ sig, state: "preflight_refused", reason });
      throw Object.assign(new Error(`Preflight refused: ${reason}`), { preSend: true, sig });
    }
    // Any transport/timeout/ambiguous send error must be resolved using the locally derived signature.
  }
  let tx;
  try {
    tx = await reconcile(connection, sig, lastValidBlockHeight, attempts, { raw });
  } catch {
    record({ sig, state: "confirmation_unknown" });
    throw new Error("confirmation_unknown");
  }
  record({ sig, state: tx.meta.err ? "failed" : "confirmed", feeLamports: tx.meta.fee, slot: tx.slot });
  if (tx.meta.err) throw new Error("Transaction failed");
  return tx;
}
