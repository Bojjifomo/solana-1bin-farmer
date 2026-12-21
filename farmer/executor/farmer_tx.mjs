// Zero-Swap 1-Bin (or N-Bin, 1..15) Meteora DLMM Farmer Executor.
// Actions:
//   --action wallet
//   --action inspect_active_bin --pool P [--radius 3]
//   --action position_state     --pool P --position POS --owner PK
//   --action open_bid           --pool P --sol 1.0 --bins 1 [--slippage 0] [--priority 0.00001] [--dry-run --owner PK]
//   --action rebalance_to_ask   --pool P --position POS --bins 1 [--slippage 0] [--priority 0.00001] [--dry-run --owner PK]
//   --action rebalance_to_bid   --pool P --position POS --bins 1 [--extra-sol 0] [--slippage 0] [--priority 0.00001] [--dry-run --owner PK]
//   --action close_task         --pool P --position POS [--sell-to-sol] [--jupiter-slippage 3] [--priority 0.00001] [--dry-run --owner PK]
//
// Prints exactly one JSON object on stdout.
import { createRequire } from "node:module";
import { loadSigner } from "./keys.mjs";
import { tradeConnection, withReadConnection, rpcStats } from "./rpc.mjs";
import { sellTokenToSol } from "./swap.mjs";
import { check, checkLive, reconcileClose, settle, verifyMint, WSOL } from "./safety.mjs";
import { beginIntent } from "./rpc.mjs";
import bs58 from "bs58";

const require = createRequire(import.meta.url);
const DLMMmod = require("@meteora-ag/dlmm");
const { Keypair, PublicKey, ComputeBudgetProgram } = require("@solana/web3.js");
const BN = require("bn.js");

const DLMM = DLMMmod.default ?? DLMMmod;
const { StrategyType } = DLMMmod;

const argv = process.argv.slice(2);
const arg = (k, d = null) => {
  const i = argv.indexOf("--" + k);
  return i >= 0 && argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[i + 1] : d;
};
const flag = k => argv.includes("--" + k);
const out = obj => {
  process.stdout.write(
    JSON.stringify({ ...obj, rpc: rpcStats() }, (_, v) => (typeof v === "bigint" ? v.toString() : v)) + "\n"
  );
};
const fail = (msg, extra = {}) => {
  out({ ok: false, error: String(msg), ...extra });
  process.exit(1);
};
let intent;
let mint;
let feeLamports = 0;
let rentLamports = 0;
function record(event) {
  intent.record(event);
  if (event.state === "settled") {
    feeLamports += event.feeLamports;
    rentLamports += event.rentLamports;
  }
}

const POSITION_RENT_SOL = 0.0419;
const MIN_GAS_RESERVE_SOL = 0.02;

function priorityMicroLamports(priorityFeeSol) {
  // ~200k CU default -> microLamports = lamports * 1e6 / 200_000 = lamports * 5
  const lamports = Math.max(1000, Math.round(Number(priorityFeeSol || 0.00001) * 1e9));
  return Math.max(5000, Math.round((lamports * 1_000_000) / 200_000));
}

function needsPosSigner(tx, posKp) {
  const k = posKp.publicKey.toBase58();
  return tx.instructions.some(ix => ix.keys.some(m => m.isSigner && m.pubkey.toBase58() === k));
}

async function sendLeg(connection, tx, signersFn, { dryRun, owner, position, leg }) {
  tx.feePayer = owner;
  const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
  tx.recentBlockhash = blockhash;
  const simulation = await connection.simulateTransaction(tx);
  check(simulation.value?.err === null, "DLMM simulation failed");
  if (dryRun) return { sig: "dry-run-sim-ok" };
  tx.recentBlockhash = blockhash;
  tx.sign(...(typeof signersFn === "function" ? signersFn(tx) : signersFn));
  return settle({ connection, tx, signature: bs58.encode(tx.signature), expiry: lastValidBlockHeight,
    owner: owner.toBase58(), mint, position, record, leg });
}

async function getTokenBalanceRaw(connection, owner, mintStr) {
  check(mintStr !== WSOL, "Expected token mint");
  const resp = await connection.getParsedTokenAccountsByOwner(owner, { mint: new PublicKey(mintStr) });
  let total = 0n;
  for (const acc of resp.value || []) {
    total += BigInt(acc.account.data.parsed.info.tokenAmount.amount);
  }
  return total;
}

async function openSingleSided({
  connection,
  dlmm,
  owner,
  signer,
  side, // "bid" (SOL below price) | "ask" (Token above price)
  bins,
  amountRaw,
  slippagePct,
  priorityFeeSol,
  dryRun,
}) {
  const lb = dlmm.lbPair;
  const solIsX = lb.tokenXMint.toBase58() === WSOL;
  const tokenIsX = !solIsX;
  const depositIsX = side === "ask" ? tokenIsX : solIsX;
  const active = await dlmm.getActiveBin();
  check(active.binId === dlmm.lbPair.activeId, "Active bin changed during preparation");

  // In Meteora DLMM: bins ABOVE activeBinId hold Token X; bins BELOW activeBinId hold Token Y.
  const n = Math.max(1, Math.min(15, Number(bins || 1)));
  const minBinId = depositIsX ? active.binId + 1 : active.binId - n;
  const maxBinId = depositIsX ? active.binId + n : active.binId - 1;

  const posKp = Keypair.generate();
  const params = {
    positionPubKey: posKp.publicKey,
    user: owner,
    totalXAmount: new BN(depositIsX ? amountRaw.toString() : "0"),
    totalYAmount: new BN(depositIsX ? "0" : amountRaw.toString()),
    strategy: {
      minBinId,
      maxBinId,
      strategyType: StrategyType.Spot,
      ...(depositIsX ? { singleSidedX: true } : {}),
    },
    slippage: Math.max(0, Number(slippagePct ?? 0)),
  };

  const tx = await dlmm.initializePositionAndAddLiquidityByStrategy(params);
  tx.instructions.unshift(
    ComputeBudgetProgram.setComputeUnitPrice({ microLamports: priorityMicroLamports(priorityFeeSol) })
  );
  const res = await sendLeg(
    connection,
    tx,
    t => (needsPosSigner(t, posKp) ? [signer, posKp] : [signer]),
    { dryRun, owner, position: posKp.publicKey.toBase58(), leg: "open" }
  );
  if (!dryRun) check(side === "ask" ? res.token === -amountRaw : res.sol === -amountRaw,
    "Unexpected deposit receipt");

  return {
    position: posKp.publicKey.toBase58(),
    side,
    activeBinId: solIsX ? -active.binId : active.binId,
    activePrice: solIsX ? 1 / Number(active.pricePerToken) : Number(active.pricePerToken),
    minBinId: solIsX ? -maxBinId : minBinId,
    maxBinId: solIsX ? -minBinId : maxBinId,
    bins: n,
    signature: res.sig,
    feeLamports, rentLamports,
  };
}

async function closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun }) {
  const posPk = new PublicKey(positionAddr);
  const pos = await dlmm.getPosition(posPk);
  if (!pos?.publicKey) throw new Error("Position not found: " + positionAddr);
  const pd = pos.positionData;
  const account = await connection.getAccountInfo(posPk, "confirmed");
  check(account?.owner.equals(dlmm.program.programId) && pd.owner.equals(owner)
    && new PublicKey(account.data.subarray(8, 40)).equals(dlmm.pubkey), "Position owner/pool mismatch");
  const startLamports = BigInt(await connection.getBalance(owner));
  const before = await getTokenBalanceRaw(connection, owner, mint);
  const carried = BigInt(arg("carried-token-raw", "0"));
  check(carried >= 0n && carried <= before, "Prior receipt no longer available");
  if (!dryRun) record({ state: "snapshot", tokenRaw: String(before),
    nativeRaw: String(startLamports), carriedRaw: String(carried) });
  const txs = await dlmm.removeLiquidity({
    user: owner,
    position: posPk,
    fromBinId: Number(pd.lowerBinId),
    toBinId: Number(pd.upperBinId),
    bps: new BN(10_000),
    shouldClaimAndClose: true,
  });
  const legs = [];
  for (const tx of txs) {
    tx.instructions.unshift(ComputeBudgetProgram.setComputeUnitPrice({
      microLamports: priorityMicroLamports(priorityFeeSol)
    }));
    legs.push(await sendLeg(connection, tx, [signer],
      { dryRun, owner, position: positionAddr, leg: "close" }));
  }
  const x = BigInt(pd.totalXAmount) + BigInt(pd.feeX.toString());
  const y = BigInt(pd.totalYAmount) + BigInt(pd.feeY.toString());
  const solIsX = dlmm.lbPair.tokenXMint.toBase58() === WSOL;
  const proceeds = dryRun ? { sol: solIsX ? x : y, token: solIsX ? y : x }
    : reconcileClose(before, await getTokenBalanceRaw(connection, owner, mint), legs);
  if (!dryRun) {
    const change = BigInt(await connection.getBalance(owner)) - startLamports;
    check(change === proceeds.sol - BigInt(feeLamports) - BigInt(rentLamports), "SOL balance discrepancy");
    check(await connection.getAccountInfo(posPk, "confirmed") === null, "Incomplete close");
  }
  return { signatures: legs.map(l => l.sig), ...proceeds, available: proceeds.token + carried };
}

async function main() {
  const action = String(arg("action", "")).trim();
  const pool = arg("pool");
  const dryRun = flag("dry-run");
  check(process.env.FARMER_OFFLINE !== "1", "Offline executor disabled");
  const slippagePct = Number(arg("slippage", "0"));
  const priorityFeeSol = Number(arg("priority", "0.00001"));
  const bins = Math.max(1, Math.min(15, Number(arg("bins", "1"))));

  if (action === "wallet") {
    try {
      const signer = loadSigner();
      if (!signer) {
        out({ ok: true, configured: false, pubkey: null, balanceSol: 0 });
        return;
      }
      const conn = tradeConnection();
      const lamports = await conn.getBalance(signer.publicKey);
      out({ ok: true, configured: true, pubkey: signer.publicKey.toBase58(), balanceSol: lamports / 1e9 });
      return;
    } catch (e) {
      fail("Wallet unavailable");
    }
  }

  if (!pool) fail("--pool is required");

  if (action === "inspect_active_bin") {
    const radius = Math.max(1, Math.min(8, Number(arg("radius", "5"))));
    const data = await withReadConnection(async conn => {
      const dlmm = await DLMM.create(conn, new PublicKey(pool));
      const lb = dlmm.lbPair;
      const solIsX = lb.tokenXMint.toBase58() === WSOL;
      const observedAt = Date.now() / 1000;
      const slot = await conn.getSlot("confirmed");
      const active = await dlmm.getActiveBin();
      check(active.binId === lb.activeId, "Stale active bin");
      const around = await dlmm.getBinsAroundActiveBin(radius, radius);
      const xDec = Number(dlmm.tokenX.mint.decimals ?? 9);
      const yDec = Number(dlmm.tokenY.mint.decimals ?? 9);
      const activeId = Number(active.binId);
      const binsOut = (around?.bins || []).map(b => {
        const bid = Number(b.binId);
        const xUi = Number(b.xAmount?.toString?.() || "0") / (10 ** xDec);
        const yUi = Number(b.yAmount?.toString?.() || "0") / (10 ** yDec);
        const price = Number(b.pricePerToken || b.price || 0);
        const solAmt = solIsX ? xUi : yUi;
        const tokAmt = solIsX ? yUi : xUi;
        const tokInSol = solIsX ? (price > 0 ? tokAmt / price : 0) : tokAmt * price;
        return {
          binId: bid,
          offset: bid - activeId,
          supplyRaw: b.supply?.toString(),
          isActive: bid === activeId,
          solAmt,
          tokAmt,
          totalSolEq: solAmt + tokInSol,
          price,
        };
      });
      const activeRow = binsOut.find(b => b.isActive);
      check(activeRow, "Missing active bin");
      const fees = dlmm.getFeeInfo();
      const neighbors = binsOut.filter(b => !b.isActive);
      const avgNeighborSol = neighbors.length
        ? neighbors.reduce((a, b) => a + b.totalSolEq, 0) / neighbors.length
        : 0;
      const nearBin3SolEq = binsOut
        .filter(b => Math.abs(b.offset) <= 3)
        .reduce((a, b) => a + b.totalSolEq, 0);
      const nearBin5SolEq = binsOut
        .filter(b => Math.abs(b.offset) <= 5)
        .reduce((a, b) => a + b.totalSolEq, 0);
      return {
        pool,
        slot, observedAt,
        slotEnd: await conn.getSlot("confirmed"),
        volatilityAccumulator: lb.vParameters.volatilityAccumulator,
        variableFeeControl: lb.parameters.variableFeeControl,
        decayPeriod: lb.parameters.decayPeriod,
        filterPeriod: lb.parameters.filterPeriod,
        baseFeePct: Number(fees.baseFeeRatePercentage),
        protocolFeePct: Number(fees.protocolFeePercentage),
        effectiveFeePct: Number(dlmm.getDynamicFee()),
        binStep: Number(lb.binStep),
        activeBinId: activeId,
        activePrice: Number(active.pricePerToken || active.price || 0),
        solIsX,
        tokenMint: (solIsX ? lb.tokenYMint : lb.tokenXMint).toBase58(),
        activeBinSolEq: activeRow ? activeRow.totalSolEq : 0,
        activeBinSol: activeRow ? activeRow.solAmt : 0,
        activeBinTok: activeRow ? activeRow.tokAmt : 0,
        nearBin3SolEq,
        nearBin5SolEq,
        avgNeighborSolEq: avgNeighborSol,
        crowdingRatio: avgNeighborSol > 0 && activeRow ? activeRow.totalSolEq / avgNeighborSol : 1.0,
        bins: binsOut,
      };
    });
    out({ ok: true, ...data });
    return;
  }

  const writing = ["open_bid", "rebalance_to_bid", "rebalance_to_ask", "close_task"].includes(action);
  if (writing && !dryRun) {
    checkLive(flag("live") && process.env.FARMER_LIVE === "1", process.env.FARMER_OFFLINE);
    check(arg("intent") && arg("mint") && !flag("owner"), "Missing live intent");
  }
  const signer = dryRun ? null : loadSigner();
  const owner = signer
    ? signer.publicKey
    : arg("owner")
      ? new PublicKey(arg("owner"))
      : null;
  if (!owner) fail("SOLANA_PRIVATE_KEY/DLMM_PRIVATE_KEY required (or --owner with --dry-run)");

  const connection = tradeConnection();
  const dlmm = await DLMM.create(connection, new PublicKey(pool));
  const lb = dlmm.lbPair;
  const solIsX = lb.tokenXMint.toBase58() === WSOL;
  if (!solIsX && lb.tokenYMint.toBase58() !== WSOL) fail("Pool is not SOL-quoted");
  const tokenMint = (solIsX ? lb.tokenYMint : lb.tokenXMint).toBase58();
  const xDec = Number(dlmm.tokenX.mint.decimals ?? 9);
  const yDec = Number(dlmm.tokenY.mint.decimals ?? 9);

  if (action === "position_state") {
    const positionAddr = arg("position");
    if (!positionAddr) fail("--position required");
    const active = await dlmm.getActiveBin();
    const pos = await dlmm.getPosition(new PublicKey(positionAddr));
    if (!pos?.publicKey) fail("Position not found");
    const pd = pos.positionData;
    const xUi = Number(pd.totalXAmount || "0") / (10 ** xDec);
    const yUi = Number(pd.totalYAmount || "0") / (10 ** yDec);
    const feeXUi = Number(pd.feeX?.toString?.() || "0") / (10 ** xDec);
    const feeYUi = Number(pd.feeY?.toString?.() || "0") / (10 ** yDec);
    const price = Number(active.pricePerToken || active.price || 0);
    const solAmt = solIsX ? xUi : yUi;
    const tokAmt = solIsX ? yUi : xUi;
    const feeSol = solIsX ? feeXUi : feeYUi;
    const feeTok = solIsX ? feeYUi : feeXUi;
    const tokToSol = amt => (solIsX ? (price > 0 ? amt / price : 0) : amt * price);
    out({
      ok: true,
      position: positionAddr,
      activeBinId: solIsX ? -Number(active.binId) : Number(active.binId),
      activePrice: solIsX ? 1 / price : price,
      lowerBinId: Number(pd.lowerBinId),
      upperBinId: Number(pd.upperBinId),
      solAmt,
      tokAmt,
      feeSol,
      feeTok,
      liquiditySolEq: solAmt + tokToSol(tokAmt),
      feesSolEq: feeSol + tokToSol(feeTok),
    });
    return;
  }

  check(writing && Number.isInteger(bins) && Number.isFinite(slippagePct) && slippagePct >= 0
    && slippagePct < 100 && Number.isFinite(priorityFeeSol) && priorityFeeSol >= 0
    && priorityFeeSol <= MIN_GAS_RESERVE_SOL, "Invalid live parameters");
  mint = tokenMint;
  const decimals = solIsX ? yDec : xDec;
  if (!dryRun) {
    check(signer && tokenMint === arg("mint"), "Unexpected live mint");
    verifyMint((await connection.getParsedAccountInfo(new PublicKey(mint))).value);
    const wrapped = await connection.getParsedTokenAccountsByOwner(owner, { mint: new PublicKey(WSOL) });
    check(!wrapped.value.length, "Existing WSOL account must be isolated");
    intent = beginIntent(arg("intent"), { action, pool, mint, position: arg("position") });
  }
  if (action === "open_bid") {
    const solAmt = Number(arg("sol", "0"));
    if (!(solAmt >= 0.01 && Number.isSafeInteger(Math.round(solAmt * 1e9)))) fail("--sol must be >= 0.01");
    const lamports = BigInt(Math.round(solAmt * 1e9));
    if (!dryRun) {
      const bal = await connection.getBalance(owner);
      const need = Number(lamports) + Math.round((POSITION_RENT_SOL + MIN_GAS_RESERVE_SOL) * 1e9);
      if (bal < need) {
        fail(`Wallet has ${(bal / 1e9).toFixed(4)} SOL; needs ${(need / 1e9).toFixed(4)} SOL (incl. rent + gas)`);
      }
    }
    const opened = await openSingleSided({
      connection,
      dlmm,
      owner,
      signer,
      side: "bid",
      bins,
      amountRaw: lamports,
      slippagePct,
      priorityFeeSol,
      dryRun,
    });
    out({ ok: true, action, ...opened, depositedSol: solAmt });
    return;
  }

  const positionAddr = arg("position");
  check(positionAddr, "Missing position");
  const remainingPct = Number(arg("remaining-pct", "-1"));
  const floor = BigInt(arg("floor-lamports", "-1"));
  const sell = action === "close_task" && flag("sell-to-sol");
  const jupSlip = Number(arg("jupiter-slippage", "3"));
  if (sell && !dryRun) check(floor >= 0n && remainingPct >= 0 && remainingPct < 100
    && Number.isFinite(jupSlip) && jupSlip >= 0, "Invalid exit budget");
  const extra = Number(arg("extra-sol", "0"));
  check(Number.isSafeInteger(Math.round(extra * 1e9)) && extra >= 0, "Invalid top-up");
  const closed = await closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun });
  const result = { ok: true, action, closedPosition: positionAddr, closeSignatures: closed.signatures,
    receivedTokenRaw: String(closed.token), receivedSolRaw: String(closed.sol), tokenDecimals: decimals };
  if (action === "close_task") {
    let swap = { ok: true, skipped: true, outSol: 0, sig: null };
    if (sell && closed.available > 0n) {
      const required = floor + BigInt(feeLamports) - closed.sol;
      swap = await sellTokenToSol({ connection, signer, inputMint: mint, amountRaw: closed.available,
        slippagePct: jupSlip, priorityFeeSol, dryRun, record, remainingPct: dryRun ? jupSlip : remainingPct,
        minOut: required > 0n ? required : 0n });
    }
    out({ ...result, swap, feeLamports, rentLamports });
    return;
  }
  const side = action === "rebalance_to_ask" ? "ask" : "bid";
  const amountRaw = side === "ask" ? closed.available : closed.sol + BigInt(Math.round(extra * 1e9));
  check(amountRaw > 0n, "No attributable proceeds");
  const opened = await openSingleSided({ connection, dlmm, owner, signer, side, bins, amountRaw,
    slippagePct, priorityFeeSol, dryRun });
  out({ ...result, ...opened, feeLamports, rentLamports,
    ...(side === "ask" ? { compoundedTokenRaw: String(amountRaw) } : { compoundedSol: Number(amountRaw) / 1e9 }) });
}

main().catch(e => fail(e?.message === "confirmation_unknown" ? "confirmation_unknown"
  : "Executor refused or requires reconciliation")).finally(() => intent?.close());
