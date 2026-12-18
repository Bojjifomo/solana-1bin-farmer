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
import { sellTokenToSol, WSOL } from "./swap.mjs";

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
const sleep = ms => new Promise(r => setTimeout(r, ms));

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

async function sendWithRetry(connection, tx, signersFn, { dryRun = false, owner = null, tries = 3 } = {}) {
  if (dryRun) {
    tx.feePayer = owner;
    tx.recentBlockhash = (await connection.getLatestBlockhash("confirmed")).blockhash;
    const sim = await connection.simulateTransaction(tx);
    if (sim.value?.err) {
      throw new Error("Simulation failed: " + JSON.stringify(sim.value.err));
    }
    return { sig: "dry-run-sim-ok", feeLamports: 5000 };
  }
  let lastErr = null;
  for (let i = 0; i < tries; i++) {
    try {
      const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
      tx.recentBlockhash = blockhash;
      tx.lastValidBlockHeight = lastValidBlockHeight;
      const signers = typeof signersFn === "function" ? signersFn(tx) : signersFn;
      tx.feePayer = signers[0].publicKey;
      tx.sign(...signers);
      const sig = await connection.sendRawTransaction(tx.serialize(), { skipPreflight: false, maxRetries: 3 });
      const conf = await connection.confirmTransaction({ signature: sig, blockhash, lastValidBlockHeight }, "confirmed");
      if (conf.value?.err) throw new Error(JSON.stringify(conf.value.err));
      return { sig, feeLamports: 15000 };
    } catch (e) {
      lastErr = e;
      if (i < tries - 1) await sleep(1200 * (i + 1));
    }
  }
  throw lastErr;
}

async function getTokenBalanceRaw(connection, owner, mintStr) {
  if (mintStr === WSOL) return BigInt(await connection.getBalance(owner));
  const resp = await connection.getParsedTokenAccountsByOwner(owner, { mint: new PublicKey(mintStr) });
  let total = 0n;
  for (const acc of resp.value || []) {
    total += BigInt(acc.account.data.parsed?.info?.tokenAmount?.amount || "0");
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
  const res = await sendWithRetry(
    connection,
    tx,
    t => (needsPosSigner(t, posKp) ? [signer, posKp] : [signer]),
    { dryRun, owner }
  );

  return {
    position: posKp.publicKey.toBase58(),
    side,
    activeBinId: active.binId,
    activePrice: Number(active.pricePerToken || active.price || 0),
    minBinId,
    maxBinId,
    bins: n,
    signature: res.sig,
    feeLamports: res.feeLamports,
  };
}

async function closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun }) {
  const posPk = new PublicKey(positionAddr);
  const pos = await dlmm.getPosition(posPk);
  if (!pos?.publicKey) throw new Error("Position not found: " + positionAddr);
  const pd = pos.positionData;
  const txs = await dlmm.removeLiquidity({
    user: owner,
    position: posPk,
    fromBinId: Number(pd.lowerBinId),
    toBinId: Number(pd.upperBinId),
    bps: new BN(10_000),
    shouldClaimAndClose: true,
  });
  const sigs = [];
  let feeLamports = 0;
  for (const tx of txs) {
    tx.instructions.unshift(
      ComputeBudgetProgram.setComputeUnitPrice({ microLamports: priorityMicroLamports(priorityFeeSol) })
    );
    const res = await sendWithRetry(connection, tx, [signer], { dryRun, owner });
    sigs.push(res.sig);
    feeLamports += res.feeLamports;
  }
  return {
    signatures: sigs,
    feeLamports,
    removedX: String(pd.totalXAmount || "0"),
    removedY: String(pd.totalYAmount || "0"),
    feeX: String(pd.feeX?.toString?.() || "0"),
    feeY: String(pd.feeY?.toString?.() || "0"),
  };
}

async function main() {
  const action = String(arg("action", "")).trim();
  const pool = arg("pool");
  const dryRun = flag("dry-run");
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
      fail(e.message || e);
    }
  }

  if (!pool) fail("--pool is required");

  if (action === "inspect_active_bin") {
    const radius = Math.max(1, Math.min(8, Number(arg("radius", "5"))));
    const data = await withReadConnection(async conn => {
      const dlmm = await DLMM.create(conn, new PublicKey(pool));
      const lb = dlmm.lbPair;
      const solIsX = lb.tokenXMint.toBase58() === WSOL;
      const active = await dlmm.getActiveBin();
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
          isActive: bid === activeId,
          solAmt,
          tokAmt,
          totalSolEq: solAmt + tokInSol,
          price,
        };
      });
      const activeRow = binsOut.find(b => b.isActive) || binsOut[Math.floor(binsOut.length / 2)] || null;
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
      activeBinId: Number(active.binId),
      activePrice: price,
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

  if (action === "open_bid") {
    const solAmt = Number(arg("sol", "0"));
    if (!(solAmt >= 0.01)) fail("--sol must be >= 0.01");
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

  if (action === "rebalance_to_ask") {
    const positionAddr = arg("position");
    if (!positionAddr) fail("--position required");
    const closed = await closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun });
    const closedTokRaw = BigInt(solIsX ? closed.removedY : closed.removedX) + BigInt(solIsX ? closed.feeY : closed.feeX);
    const liveTokBal = dryRun ? closedTokRaw : await getTokenBalanceRaw(connection, owner, tokenMint);
    const depositRaw = liveTokBal > 0n ? liveTokBal : closedTokRaw;
    if (depositRaw <= 0n) fail("No token balance available to open ASK side");
    const opened = await openSingleSided({
      connection,
      dlmm,
      owner,
      signer,
      side: "ask",
      bins,
      amountRaw: depositRaw,
      slippagePct,
      priorityFeeSol,
      dryRun,
    });
    out({
      ok: true,
      action,
      closedPosition: positionAddr,
      closeSignatures: closed.signatures,
      feeLamports: closed.feeLamports + opened.feeLamports,
      ...opened,
      compoundedTokenRaw: depositRaw.toString(),
    });
    return;
  }

  if (action === "rebalance_to_bid") {
    const positionAddr = arg("position");
    if (!positionAddr) fail("--position required");
    const extraSol = Number(arg("extra-sol", "0"));
    const closed = await closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun });
    const returnedSolRaw =
      BigInt(solIsX ? closed.removedX : closed.removedY) +
      BigInt(solIsX ? closed.feeX : closed.feeY) +
      BigInt(Math.round(Math.max(0, extraSol) * 1e9));
    if (returnedSolRaw <= 0n) fail("No SOL available to open BID side");
    const opened = await openSingleSided({
      connection,
      dlmm,
      owner,
      signer,
      side: "bid",
      bins,
      amountRaw: returnedSolRaw,
      slippagePct,
      priorityFeeSol,
      dryRun,
    });
    out({
      ok: true,
      action,
      closedPosition: positionAddr,
      closeSignatures: closed.signatures,
      feeLamports: closed.feeLamports + opened.feeLamports,
      ...opened,
      compoundedSol: Number(returnedSolRaw) / 1e9,
    });
    return;
  }

  if (action === "close_task") {
    const positionAddr = arg("position");
    if (!positionAddr) fail("--position required");
    const sellToSol = flag("sell-to-sol");
    const jupSlip = Number(arg("jupiter-slippage", "3"));
    const closed = await closeAndClaim({ connection, dlmm, owner, signer, positionAddr, priorityFeeSol, dryRun });
    let swapResult = { ok: true, skipped: true, outSol: 0, sig: null };
    if (sellToSol) {
      const tokBal = dryRun
        ? BigInt(solIsX ? closed.removedY : closed.removedX)
        : await getTokenBalanceRaw(connection, owner, tokenMint);
      if (tokBal > 0n) {
        swapResult = await sellTokenToSol({
          connection,
          signer,
          inputMint: tokenMint,
          amountRaw: tokBal,
          slippagePct: jupSlip,
          priorityFeeSol,
          dryRun,
        });
      }
    }
    out({
      ok: true,
      action,
      closedPosition: positionAddr,
      closeSignatures: closed.signatures,
      feeLamports: closed.feeLamports,
      swap: swapResult,
    });
    return;
  }

  fail(`Unknown action: ${action}`);
}

main().catch(e => fail(e?.message || e));
