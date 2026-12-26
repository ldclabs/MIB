/**
 * Zero-dependency deterministic o200k_base reference token counter and budget clipper.
 * Returns the same counts as `mib_runner.tokenizer._reference_o200k_count` (`o200k_base@mib-ref-v1`).
 */
import type { MemoryItem } from "./types.js";

export const DEFAULT_TOKENIZER = "o200k_base";
export const REFERENCE_TOKENIZER_ID = "o200k_base@mib-ref-v1";

// Python's `\s`, spelled out: ECMAScript's class adds U+FEFF and lacks
// U+001C-U+001F and U+0085, which would make the two SDKs count differently.
const WS = "\\t-\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const CJK = "\\u3400-\\u4dbf\\u4e00-\\u9fff\\uf900-\\ufaff\\u3040-\\u30ff\\uac00-\\ud7af";
const O200K_REF_PATTERN = new RegExp(
  `(?:'(?:[sSdDmMtT]|ll|ve|re))| ?[A-Za-z]+|[0-9]{1,3}|[${CJK}]| ?[^${WS}A-Za-z0-9${CJK}]+|[${WS}]+(?![^${WS}])|[${WS}]+`,
  "gu"
);
const WHITESPACE_RUN = new RegExp(`^[${WS}]+$`, "u");

function isAsciiAlpha(s: string): boolean {
  if (!s) return false;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (!((c >= 65 && c <= 90) || (c >= 97 && c <= 122))) return false;
  }
  return true;
}

function isAsciiDigits(s: string): boolean {
  if (!s) return false;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c < 48 || c > 57) return false;
  }
  return true;
}

function isAscii(s: string): boolean {
  for (let i = 0; i < s.length; i++) {
    if (s.charCodeAt(i) > 0x7f) return false;
  }
  return true;
}

export function countTokens(text: string, tokenizer: string = DEFAULT_TOKENIZER): number {
  if (tokenizer && tokenizer !== DEFAULT_TOKENIZER) {
    throw new Error(`Unsupported budget tokenizer: ${tokenizer}`);
  }
  if (!text) return 0;
  let total = 0;
  for (const match of text.matchAll(O200K_REF_PATTERN)) {
    const piece = match[0];
    if (!piece) continue;
    const codePoints = Array.from(piece);
    if (codePoints.length === 1 && (codePoints[0].codePointAt(0) ?? 0) >= 0x3000) {
      total += 1;
      continue;
    }
    const stripped = piece.replace(/^ +/, "");
    if (isAsciiAlpha(stripped)) {
      const n = stripped.length;
      total += n <= 6 ? 1 : 1 + Math.ceil((n - 6) / 4);
      continue;
    }
    if (isAsciiDigits(piece)) {
      total += 1;
      continue;
    }
    if (WHITESPACE_RUN.test(piece)) {
      total += Math.max(1, Math.ceil(piece.length / 4));
      continue;
    }
    if (isAscii(piece)) {
      total += Math.max(1, Math.ceil(piece.length / 2));
    } else {
      const byteLen = Buffer.byteLength(piece, "utf8");
      total += Math.max(1, Math.ceil(byteLen / 2));
    }
  }
  return total;
}

export function clipItemsToBudget(
  items: MemoryItem[],
  opts: {
    limitChars: number;
    limitTokens?: number | null;
    tokenizer?: string;
  }
): { items: MemoryItem[]; truncated: boolean } {
  const out: MemoryItem[] = [];
  const seen = new Set<string>();
  let usedChars = 0;
  let usedTokens = 0;
  let truncated = false;
  const tokName = opts.tokenizer ?? DEFAULT_TOKENIZER;
  const limitTokens = opts.limitTokens !== undefined && opts.limitTokens !== null ? opts.limitTokens : null;

  for (const raw of items ?? []) {
    const id = String(raw?.id ?? "");
    const content = String(raw?.content ?? "");
    if (!id || seen.has(id)) continue;
    const toks = limitTokens !== null ? countTokens(content, tokName) : 0;
    if (usedChars + content.length > opts.limitChars) {
      truncated = true;
      continue;
    }
    if (limitTokens !== null && usedTokens + toks > limitTokens) {
      truncated = true;
      continue;
    }
    seen.add(id);
    out.push({ id, content });
    usedChars += content.length;
    usedTokens += toks;
  }
  return { items: out, truncated };
}
