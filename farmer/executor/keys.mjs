// Env-only Solana trading signer loader (never read from HTTP requests).
// Supports SOLANA_PRIVATE_KEY, DLMM_PRIVATE_KEY (base58 or JSON array), or DLMM_KEYPAIR (path).
import fs from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { Keypair } = require("@solana/web3.js");
const bs58m = require("bs58");
const bs58 = bs58m.default ?? bs58m;

export function loadSigner() {
  const raw = (process.env.SOLANA_PRIVATE_KEY || process.env.DLMM_PRIVATE_KEY || "").trim();
  if (raw) {
    const bytes = raw.startsWith("[") ? Uint8Array.from(JSON.parse(raw)) : bs58.decode(raw);
    if (bytes.length !== 64) {
      throw new Error(`Private key decoded to ${bytes.length} bytes, expected 64`);
    }
    return Keypair.fromSecretKey(bytes);
  }
  const keypairPath = (process.env.DLMM_KEYPAIR || "").trim();
  if (keypairPath) {
    return Keypair.fromSecretKey(Uint8Array.from(JSON.parse(fs.readFileSync(keypairPath, "utf8"))));
  }
  return null;
}
