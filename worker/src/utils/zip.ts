/**
 * Zero-decompression ZIP Central Directory scanner (supports standard + ZIP64).
 * Parses EOCD + Central Directory headers directly from an ArrayBuffer in <1 ms CPU,
 * staying far below Cloudflare Workers Free Tier's 10 ms CPU ceiling.
 */
const EOCD_SIG = 0x06054b50;
const EOCD64_LOC_SIG = 0x07064b50;
const EOCD64_SIG = 0x06064b50;
const CD_SIG = 0x02014b50;
const decoder = new TextDecoder("utf-8");

export function listZipCsvEntries(buffer: ArrayBuffer): string[] {
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  const len = bytes.byteLength;
  if (len < 22) return [];

  // Search backwards for End of Central Directory (max comment 65535 + 22 bytes)
  const minPos = Math.max(0, len - 65557);
  let eocdOffset = -1;
  for (let pos = len - 22; pos >= minPos; pos--) {
    if (view.getUint32(pos, true) === EOCD_SIG) {
      eocdOffset = pos;
      break;
    }
  }
  if (eocdOffset < 0) return [];

  let totalEntries = view.getUint16(eocdOffset + 10, true);
  let cdSize = view.getUint32(eocdOffset + 12, true);
  let cdOffset = view.getUint32(eocdOffset + 16, true);

  // Check for ZIP64 EOCD Locator immediately preceding standard EOCD
  if (
    (totalEntries === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) &&
    eocdOffset >= 20
  ) {
    const locOffset = eocdOffset - 20;
    if (view.getUint32(locOffset, true) === EOCD64_LOC_SIG) {
      const eocd64Offset = Number(view.getBigUint64(locOffset + 8, true));
      if (
        Number.isSafeInteger(eocd64Offset) &&
        eocd64Offset >= 0 &&
        eocd64Offset + 56 <= len &&
        view.getUint32(eocd64Offset, true) === EOCD64_SIG
      ) {
        totalEntries = Number(view.getBigUint64(eocd64Offset + 32, true));
        cdSize = Number(view.getBigUint64(eocd64Offset + 40, true));
        cdOffset = Number(view.getBigUint64(eocd64Offset + 48, true));
      }
    }
  }

  if (
    !Number.isSafeInteger(totalEntries) ||
    !Number.isSafeInteger(cdSize) ||
    !Number.isSafeInteger(cdOffset) ||
    cdOffset < 0 ||
    cdSize < 0 ||
    cdOffset + cdSize > len
  ) {
    return [];
  }

  const results: string[] = [];
  const seen = new Set<string>();
  const cdEnd = cdOffset + cdSize;
  let ptr = cdOffset;

  for (let i = 0; i < totalEntries && ptr + 46 <= cdEnd; i++) {
    if (view.getUint32(ptr, true) !== CD_SIG) break;
    const nameLen = view.getUint16(ptr + 28, true);
    const extraLen = view.getUint16(ptr + 30, true);
    const commentLen = view.getUint16(ptr + 32, true);

    const nameStart = ptr + 46;
    const nameEnd = nameStart + nameLen;
    if (nameEnd > cdEnd) break;

    const rawName = decoder.decode(bytes.subarray(nameStart, nameEnd)).replace(/\\/g, "/");
    ptr = nameEnd + extraLen + commentLen;

    // Strip macOS metadata, directories, dotfiles, and non-CSV files
    if (!rawName || rawName.endsWith("/")) continue;
    if (rawName.includes("__MACOSX/")) continue;
    const base = rawName.split("/").pop() ?? "";
    if (!base || base.startsWith(".")) continue;
    if (!base.toLowerCase().endsWith(".csv")) continue;

    const lower = base.toLowerCase();
    if (!seen.has(lower)) {
      seen.add(lower);
      results.push(base);
    }
  }

  return results.sort((a, b) => a.localeCompare(b));
}

export function slugToDisplayName(filename: string): string {
  const stem = filename.replace(/\.csv$/i, "").replace(/[_-]+/g, " ").trim();
  if (!stem) return "Untitled Playlist";
  return stem.replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function matchesWildcard(filename: string, pattern: string): boolean {
  const escaped = pattern
    .toLowerCase()
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  return new RegExp(`^${escaped}$`, "i").test(filename.toLowerCase());
}
