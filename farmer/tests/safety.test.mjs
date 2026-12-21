import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { beginIntent, submitOnce } from "../executor/rpc.mjs";
import { checkLive, priorityPaid, receipt, reconcileClose, verifyMint, WSOL } from "../executor/safety.mjs";
import { exitBps, jsonResponse, verifyQuote, verifySimulation } from "../executor/swap.mjs";

const signed = { sig: "known", lastValidBlockHeight: 12 };
const token = amount => [{ accountIndex: 2, mint: "m", owner: "u", uiTokenAmount: { amount } }];
function transaction() {
  return {
    transaction: { signatures: ["known"], message: {
      accountKeys: ["u", "pos", "ata"].map(pubkey => ({ pubkey })),
    } },
    meta: { fee: 7, err: null, preBalances: [100, 40, 2], postBalances: [153, 0, 2],
      preTokenBalances: token("9007199254740995"), postTokenBalances: token("9007199254741000") },
  };
}

function rpc(status, height = 11) {
  return {
    sends: 0,
    async sendRawTransaction(_, opts) {
      this.sends++;
      this.options = opts;
      throw Error("lost response");
    },
    getBlockHeight: async () => height,
    getSignatureStatuses: async () => ({ value: [status] }),
    getParsedTransaction: async () => transaction(),
  };
}

test("persist before send, recover landed signature after lost response", async () => {
  const dir = mkdtempSync(join(tmpdir(), "farmer-"));
  const file = join(dir, "operation");
  const log = beginIntent(file, { action: "close" });
  try {
    const c = rpc({ confirmationStatus: "confirmed" });
    const result = await submitOnce(c, [], signed, log.record, 1);
    assert.equal(result.meta.fee, 7);
    assert.equal(c.sends, 1);
    assert.equal(c.options.maxRetries, 0);
    assert.deepEqual(readFileSync(file, "utf8").trim().split("\n").map(l => JSON.parse(l).state),
      ["started", "signed", "confirmed"]);
    assert.throws(() => beginIntent(file, {}), /EEXIST/);
  } finally { log.close(); rmSync(dir, { recursive: true }); }
});

for (const height of [11, 13]) {
  test("missing status never causes fresh send at height " + height, async () => {
    const c = rpc(null, height);
    const events = [];
    await assert.rejects(submitOnce(c, [], signed, e => events.push(e), 1), /confirmation_unknown/);
    assert.equal(events.at(-1).state, "confirmation_unknown");
    assert.equal(c.sends, 1);
  });
}
test("intent write failure prevents submission", async () => {
  const c = rpc(null);
  await assert.rejects(submitOnce(c, [], signed, () => { throw Error("disk"); }), /disk/);
  assert.equal(c.sends, 0);
});
test("failed receipt halts subsequent legs", async () => {
  const c = rpc({ confirmationStatus: "finalized" });
  const tx = transaction();
  tx.meta.err = { InstructionError: 1 };
  c.getParsedTransaction = async () => tx;
  await assert.rejects(submitOnce(c, [], signed, () => {}, 1), /failed/);
  assert.equal(c.sends, 1);
});
test("isolates exact mint, SOL, fee and rent even above Number precision", () => {
  const leg = receipt(transaction(), "u", "m", "pos");
  assert.deepEqual(leg, { token: 5n, sol: 20n, rent: -40n, fee: 7n });
  assert.deepEqual(reconcileClose(500n, 505n, [leg]), { token: 5n, sol: 20n });
  assert.throws(() => reconcileClose(500n, 810n, [leg]));
  assert.throws(() => reconcileClose(0n, 0n, []));
  assert.throws(() => receipt(transaction(), "other", "m", "pos"));
});
test("live opt-in, offline veto and mint program guards", () => {
  assert.throws(() => checkLive(false));
  assert.throws(() => checkLive(true, "1"));
  assert.throws(() => verifyMint(null));
  assert.throws(() => verifyMint({ owner: "Token2022" }));
});
test("Jupiter rejects HTTP errors before decoding", async () => {
  let decoded = false;
  await assert.rejects(jsonResponse({ ok: false, status: 429, json() { decoded = true; } }), /429/);
  assert.equal(decoded, false);
});
test("Jupiter enforces both remaining slippage and net SOL floor", () => {
  assert.equal(exitBps(3, 0.17), 17);
  assert.equal(exitBps(3, 0), 0);
  assert.throws(() => exitBps(3, NaN));
  const q = { inputMint: "m", outputMint: WSOL, swapMode: "ExactIn", inAmount: "5",
    outAmount: "10000", otherAmountThreshold: "9983", slippageBps: 17 };
  verifyQuote(q, "m", 5n, 9983n, 17);
  assert.throws(() => verifyQuote(q, "m", 5n, 9984n, 17));
  assert.throws(() => verifyQuote(q, "m", 500n, 0n, 17));
});

test("simulation rejects excess token debit and a short exit before signing", () => {
  const tokenData = Buffer.alloc(165);
  tokenData.writeBigUInt64LE(500n, 64);
  const simulated = [{ lamports: 120 }, { data: [tokenData.toString("base64"), "base64"] }];
  verifySimulation(simulated, 1, 100n, 505n, 5n, 20n, 22n, 2n);
  assert.throws(() => verifySimulation(simulated, 1, 100n, 510n, 5n, 20n, 22n, 2n));
  assert.throws(() => verifySimulation(simulated, 1, 100n, 505n, 5n, 21n, 22n, 2n));
});

test("priority fee uses the landed compute limit and rounds up", () => {
  const price = Buffer.alloc(9);
  price[0] = 3;
  price.writeBigUInt64LE(50001n, 1);
  const limit = Buffer.alloc(5);
  limit[0] = 2;
  limit.writeUInt32LE(200000, 1);
  assert.equal(priorityPaid([price, limit], 15001n), 10001);
  assert.equal(priorityPaid([price], 15001n), null);
});

test("definite preflight refusal returns preSend=true without locking or polling", async () => {
  const { isDefinitePreflightError } = await import("../executor/rpc.mjs");
  assert.equal(isDefinitePreflightError(new Error("Simulation failed: insufficient lamports")), true);
  assert.equal(isDefinitePreflightError(new Error("Transaction already been processed")), false);
  assert.equal(isDefinitePreflightError(new Error("fetch failed ETIMEDOUT")), false);

  const c = {
    sends: 0,
    async sendRawTransaction() {
      this.sends++;
      throw new Error("Simulation failed: custom program error: 0x1771");
    },
    getBlockHeight: async () => 10,
    getSignatureStatuses: async () => { throw new Error("should not poll after definite preflight refusal"); },
  };
  const events = [];
  await assert.rejects(
    submitOnce(c, Buffer.from([1, 2, 3]), signed, e => events.push(e), 3),
    err => err.preSend === true && /Preflight refused/.test(err.message)
  );
  assert.equal(c.sends, 1);
  assert.deepEqual(events.map(e => e.state), ["signed", "preflight_refused"]);
});

test("bounded byte-identical forwarding recovers dropped packet using same signature", async () => {
  const { reconcile } = await import("../executor/rpc.mjs");
  let polls = 0;
  const forwarded = [];
  const rawBytes = Buffer.from([9, 8, 7]);
  const c = {
    async sendRawTransaction(raw, opts) {
      forwarded.push({ raw, skipPreflight: opts.skipPreflight });
      return "known";
    },
    getBlockHeight: async () => 10,
    async getSignatureStatuses() {
      polls++;
      return { value: [polls >= 6 ? { confirmationStatus: "confirmed" } : null] };
    },
    getParsedTransaction: async () => transaction(),
  };
  const tx = await reconcile(c, "known", 20, 8, { raw: rawBytes, sleepFn: async () => {} });
  assert.equal(tx.meta.fee, 7);
  assert.equal(forwarded.length, 1);
  assert.equal(forwarded[0].raw, rawBytes);
  assert.equal(forwarded[0].skipPreflight, true);
});

test("toBigIntFloor handles decimal SDK strings and sanitizeError redacts keys", async () => {
  const { toBigIntFloor, sanitizeError } = await import("../executor/safety.mjs");
  assert.equal(toBigIntFloor("123456.789"), 123456n);
  assert.equal(toBigIntFloor("9007199254740995"), 9007199254740995n);
  const redacted = sanitizeError(new Error("GET https://mainnet.helius-rpc.com/?api-key=secret123 failed"));
  assert.ok(!redacted.includes("secret123"));
  assert.ok(redacted.includes("api-key=REDACTED"));
});
