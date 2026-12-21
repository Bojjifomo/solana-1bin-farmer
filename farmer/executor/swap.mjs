import { resilientFetch } from "./rpc.mjs";
import { check, settle, WSOL } from "./safety.mjs";

export async function jsonResponse(response) {
  check(response.ok, "Jupiter HTTP " + response.status);
  return response.json();
}

export function exitBps(pct, remainingPct) {
  check(Number.isFinite(pct) && Number.isFinite(remainingPct)
    && pct >= 0 && remainingPct >= 0 && remainingPct < 100, "No valid loss budget");
  return Math.floor(Math.min(pct, remainingPct) * 100);
}

export function verifyQuote(q, mint, amount, minOut, bps) {
  check(q?.inputMint === mint && q.outputMint === WSOL && q.swapMode === "ExactIn"
    && BigInt(q.inAmount) === amount && BigInt(q.outAmount) > 0n
    && q.slippageBps === bps && BigInt(q.otherAmountThreshold) >= minOut
    && BigInt(q.otherAmountThreshold) >= BigInt(q.outAmount) * BigInt(10000 - bps) / 10000n,
    "Exit quote violates loss budget or mint/amount");
}

export async function sellTokenToSol({
  connection, signer, inputMint, amountRaw, slippagePct, remainingPct, minOut,
  priorityFeeSol, record, dryRun = true,
}) {
  const amount = BigInt(amountRaw);
  check(amount > 0n && inputMint !== WSOL, "Invalid exit amount");
  const slippageBps = exitBps(slippagePct, remainingPct);
  const base = "https://lite-api.jup.ag/swap/v1/";
  const params = new URLSearchParams({ inputMint, outputMint: WSOL, amount, slippageBps });
  const quote = await jsonResponse(await resilientFetch(base + "quote?" + params));
  verifyQuote(quote, inputMint, amount, minOut, slippageBps);
  if (dryRun) return { ok: true, dryRun, outSol: Number(quote.outAmount) / 1e9 };
  check(process.env.FARMER_OFFLINE !== "1" && signer && record, "Live swap disabled");
  const build = await jsonResponse(await resilientFetch(base + "swap", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      quoteResponse: quote, userPublicKey: signer.publicKey.toBase58(),
      wrapAndUnwrapSol: true, dynamicComputeUnitLimit: true,
      prioritizationFeeLamports: Math.round(priorityFeeSol * 1e9),
    }),
  }));
  const { VersionedTransaction } = await import("@solana/web3.js");
  const { default: bs58 } = await import("bs58");
  const tx = VersionedTransaction.deserialize(Buffer.from(build.swapTransaction, "base64"));
  const owner = signer.publicKey.toBase58();
  check(tx.message.staticAccountKeys[0].equals(signer.publicKey)
    && tx.message.header.numRequiredSignatures === 1, "Unexpected swap signer");
  const fee = (await connection.getFeeForMessage(tx.message, "confirmed")).value;
  check(Number.isSafeInteger(fee) && fee >= 0, "Missing swap cost");
  const quoteFloor = minOut > 0n ? minOut + BigInt(fee) : 0n;
  verifyQuote(quote, inputMint, amount, quoteFloor, slippageBps);
  // Verify the actual versioned message against the quote before signing it.
  const { PublicKey } = await import("@solana/web3.js");
  const accounts = (await connection.getParsedTokenAccountsByOwner(signer.publicKey,
    { mint: new PublicKey(inputMint) })).value;
  const before = accounts.reduce((sum, a) => sum + BigInt(a.account.data.parsed.info.tokenAmount.amount), 0n);
  const balance = BigInt(await connection.getBalance(signer.publicKey));
  const addresses = [owner, ...accounts.map(a => a.pubkey.toBase58())];
  const simulation = await connection.simulateTransaction(tx, {
    sigVerify: false, commitment: "confirmed", accounts: { addresses, encoding: "base64" },
  });
  check(simulation.value?.err === null, "Swap simulation failed");
  verifySimulation(simulation.value.accounts, accounts.length, balance, before, amount,
    minOut, BigInt(quote.otherAmountThreshold), BigInt(fee));
  tx.sign([signer]);
  const result = await settle({ connection, tx, signature: bs58.encode(tx.signatures[0]),
    expiry: build.lastValidBlockHeight, owner, mint: inputMint, record, leg: "swap" });
  check(result.token === -amount && (minOut > 0n ? result.sol - result.fee >= minOut : result.sol > 0n), "Unexpected swap receipt");
  return { ok: true, outSol: Number(result.sol) / 1e9, sig: result.sig };
}

export function verifySimulation(accounts, count, balance, before, amount, minOut, threshold, fee) {
  check(accounts?.length === count + 1 && count > 0, "Incomplete swap simulation");
  const after = accounts.slice(1).reduce((sum, account) => {
    check(account?.data?.[1] === "base64", "Missing source token account");
    return sum + Buffer.from(account.data[0], "base64").readBigUInt64LE(64);
  }, 0n);
  const proceeds = BigInt(accounts[0].lamports) - balance;
  check(before - after === amount && proceeds >= minOut && proceeds + fee >= threshold,
    "Simulated debit or exit value outside budget");
}
