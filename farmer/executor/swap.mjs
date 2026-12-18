// Jupiter v1 swap helper — ONLY used when closing a Farmer task with `sell_to_sol=true`.
// During active 1-bin farming, rebalances are strictly zero-swap (SOL <-> Token single-sided flips).
import { createRequire } from "node:module";
import { resilientFetch } from "./rpc.mjs";

const require = createRequire(import.meta.url);
const { VersionedTransaction } = require("@solana/web3.js");

export const WSOL = "So11111111111111111111111111111111111111112";

export async function sellTokenToSol({
  connection,
  signer,
  inputMint,
  amountRaw,
  slippagePct = 3,
  priorityFeeSol = 0.00001,
  dryRun = false,
}) {
  const amt = BigInt(amountRaw || "0");
  if (amt <= 0n || inputMint === WSOL) {
    return { ok: true, skipped: true, outSol: 0, sig: null };
  }
  const slippageBps = Math.max(10, Math.round(Number(slippagePct) * 100));
  const qUrl =
    `https://lite-api.jup.ag/swap/v1/quote?inputMint=${inputMint}&outputMint=${WSOL}` +
    `&amount=${amt.toString()}&slippageBps=${slippageBps}`;
  const qRes = await resilientFetch(qUrl);
  const quote = await qRes.json();
  if (!quote || !quote.outAmount) {
    return { ok: false, error: quote?.error || "Jupiter quote returned no route" };
  }
  const outSol = Number(quote.outAmount) / 1e9;
  if (dryRun) {
    return { ok: true, dryRun: true, outSol, sig: null };
  }
  const prioLamports = Math.max(1000, Math.round(Number(priorityFeeSol) * 1e9));
  const sRes = await resilientFetch("https://lite-api.jup.ag/swap/v1/swap", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      quoteResponse: quote,
      userPublicKey: signer.publicKey.toBase58(),
      wrapAndUnwrapSol: true,
      dynamicComputeUnitLimit: true,
      prioritizationFeeLamports: prioLamports,
    }),
  });
  const swapData = await sRes.json();
  if (!swapData?.swapTransaction) {
    return { ok: false, error: swapData?.error || "Jupiter swap build failed" };
  }
  const tx = VersionedTransaction.deserialize(Buffer.from(swapData.swapTransaction, "base64"));
  tx.sign([signer]);
  const sig = await connection.sendRawTransaction(tx.serialize(), { skipPreflight: false, maxRetries: 3 });
  await connection.confirmTransaction(sig, "confirmed");
  return { ok: true, outSol, sig };
}
