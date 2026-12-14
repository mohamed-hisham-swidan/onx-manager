import { parseGameVersion } from "./compatibility";

export type ModpackLoaderId = "fabric" | "forge" | "neoforge" | "quilt";

export interface LocalModpackPreview {
  name?: string;
  version?: string;
  format: "mrpack" | "curseforge" | "unknown";
  loader?: ModpackLoaderId;
  minecraftVersion?: string;
}

export interface ModpackTargetSupportResult {
  supported: boolean;
  reason?: string;
}

const EOCD_SIGNATURE = 0x06054b50;
const CD_SIGNATURE = 0x02014b50;
const LFH_SIGNATURE = 0x04034b50;
const MAX_EOCD_SEARCH_BYTES = 65557; // 22-byte EOCD + 65535-byte max ZIP comment
const MAX_PREVIEW_ENTRY_BYTES = 4 * 1024 * 1024; // 4 MB safety cap for manifest/index JSON

function compareMcVersions(a: string, b: string): number | null {
  const pa = parseGameVersion(a);
  const pb = parseGameVersion(b);
  if (!pa || !pb) return null;
  if (pa.major !== pb.major) return pa.major - pb.major;
  if (pa.minor !== pb.minor) return pa.minor - pb.minor;
  return pa.patch - pb.patch;
}

/**
 * Validates whether a (loader, mcVersion) pair is supported for modpack creation/installation.
 * Mirrors backend OD-v8.4-9: Forge is strictly supported on Minecraft 1.17.1–1.20.1.
 */
export function isSupportedModpackTarget(
  loader: string | null | undefined,
  mcVersion: string | null | undefined,
): ModpackTargetSupportResult {
  const normLoader = (loader ?? "").trim().toLowerCase();
  const normMc = (mcVersion ?? "").trim();
  if (!normLoader) return { supported: true };
  if (normLoader === "forge" && normMc) {
    const cmpMin = compareMcVersions(normMc, "1.17.1");
    const cmpMax = compareMcVersions(normMc, "1.20.1");
    if (cmpMin === null || cmpMax === null || cmpMin < 0 || cmpMax > 0) {
      return {
        supported: false,
        reason: "Forge 1.17.1–1.20.1 is supported",
      };
    }
  }
  return { supported: true };
}

function normalizeLoaderFromMrpack(dependencies: Record<string, unknown>): ModpackLoaderId | undefined {
  if (typeof dependencies["fabric-loader"] === "string") return "fabric";
  if (typeof dependencies["neoforge"] === "string") return "neoforge";
  if (typeof dependencies["forge"] === "string") return "forge";
  if (typeof dependencies["quilt-loader"] === "string") return "quilt";
  return undefined;
}

function normalizeLoaderFromCurseForge(
  modLoaders: Array<{ id?: unknown; primary?: unknown }>,
): ModpackLoaderId | undefined {
  const sorted = [...modLoaders].sort((a, b) => Number(Boolean(b.primary)) - Number(Boolean(a.primary)));
  for (const item of sorted) {
    const raw = typeof item?.id === "string" ? item.id.trim().toLowerCase() : "";
    if (!raw) continue;
    if (raw.startsWith("neoforge-") || raw === "neoforge") return "neoforge";
    if (raw.startsWith("forge-") || raw === "forge") return "forge";
    if (raw.startsWith("fabric-") || raw === "fabric") return "fabric";
    if (raw.startsWith("quilt-") || raw === "quilt") return "quilt";
  }
  return undefined;
}

async function readFileSliceBytes(file: File, start: number, end: number): Promise<Uint8Array> {
  const slice = file.slice(start, end);
  if (typeof slice.arrayBuffer === "function") {
    return new Uint8Array(await slice.arrayBuffer());
  }
  return new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error ?? new Error("Failed to read archive slice"));
    reader.readAsArrayBuffer(slice);
  });
}

async function inflateRawBytes(compressed: Uint8Array): Promise<Uint8Array | null> {
  if (typeof DecompressionStream === "undefined") {
    return null;
  }
  try {
    const stream = new DecompressionStream("deflate-raw");
    const writer = stream.writable.getWriter();
    const copy = new Uint8Array(compressed.byteLength);
    copy.set(compressed);
    const writePromise = writer.write(copy).then(() => writer.close());
    const reader = stream.readable.getReader();
    const chunks: Uint8Array[] = [];
    let total = 0;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (value) {
        total += value.byteLength;
        if (total > MAX_PREVIEW_ENTRY_BYTES) {
          await reader.cancel();
          return null;
        }
        chunks.push(value);
      }
    }
    await writePromise;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      out.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return out;
  } catch {
    return null;
  }
}

interface ZipEntryMeta {
  name: string;
  compressionMethod: number;
  compressedSize: number;
  uncompressedSize: number;
  localHeaderOffset: number;
}

async function findZipManifestEntry(file: File): Promise<ZipEntryMeta | null> {
  const size = file.size;
  if (size < 22) return null;

  const tailLen = Math.min(size, MAX_EOCD_SEARCH_BYTES);
  const tailStart = size - tailLen;
  const tailBytes = await readFileSliceBytes(file, tailStart, size);
  const tailView = new DataView(tailBytes.buffer, tailBytes.byteOffset, tailBytes.byteLength);

  let eocdPos = -1;
  for (let i = tailBytes.byteLength - 22; i >= 0; i -= 1) {
    if (tailView.getUint32(i, true) === EOCD_SIGNATURE) {
      eocdPos = i;
      break;
    }
  }
  if (eocdPos < 0) return null;

  const cdSize = tailView.getUint32(eocdPos + 12, true);
  const cdOffset = tailView.getUint32(eocdPos + 16, true);
  if (cdSize === 0 || cdOffset + cdSize > size) return null;

  const cdBytes = await readFileSliceBytes(file, cdOffset, cdOffset + cdSize);
  const cdView = new DataView(cdBytes.buffer, cdBytes.byteOffset, cdBytes.byteLength);
  const decoder = new TextDecoder("utf-8");

  let offset = 0;
  let curseForgeCandidate: ZipEntryMeta | null = null;
  while (offset + 46 <= cdBytes.byteLength) {
    if (cdView.getUint32(offset, true) !== CD_SIGNATURE) break;
    const compressionMethod = cdView.getUint16(offset + 10, true);
    const compressedSize = cdView.getUint32(offset + 20, true);
    const uncompressedSize = cdView.getUint32(offset + 24, true);
    const nameLen = cdView.getUint16(offset + 28, true);
    const extraLen = cdView.getUint16(offset + 30, true);
    const commentLen = cdView.getUint16(offset + 32, true);
    const localHeaderOffset = cdView.getUint32(offset + 42, true);

    const nameStart = offset + 46;
    const nameEnd = nameStart + nameLen;
    if (nameEnd > cdBytes.byteLength) break;

    const rawName = decoder.decode(cdBytes.subarray(nameStart, nameEnd));
    const normalizedName = rawName.replace(/^\/+/, "").toLowerCase();

    if (normalizedName === "modrinth.index.json") {
      return {
        name: normalizedName,
        compressionMethod,
        compressedSize,
        uncompressedSize,
        localHeaderOffset,
      };
    }
    if (normalizedName === "manifest.json") {
      curseForgeCandidate = {
        name: normalizedName,
        compressionMethod,
        compressedSize,
        uncompressedSize,
        localHeaderOffset,
      };
    }

    offset = nameEnd + extraLen + commentLen;
  }

  return curseForgeCandidate;
}

async function readZipEntryText(file: File, entry: ZipEntryMeta): Promise<string | null> {
  if (
    entry.compressedSize > MAX_PREVIEW_ENTRY_BYTES ||
    entry.uncompressedSize > MAX_PREVIEW_ENTRY_BYTES
  ) {
    return null;
  }
  const lfhBytes = await readFileSliceBytes(
    file,
    entry.localHeaderOffset,
    Math.min(file.size, entry.localHeaderOffset + 30),
  );
  if (lfhBytes.byteLength < 30) return null;
  const lfhView = new DataView(lfhBytes.buffer, lfhBytes.byteOffset, lfhBytes.byteLength);
  if (lfhView.getUint32(0, true) !== LFH_SIGNATURE) return null;

  const lfhNameLen = lfhView.getUint16(26, true);
  const lfhExtraLen = lfhView.getUint16(28, true);
  const dataStart = entry.localHeaderOffset + 30 + lfhNameLen + lfhExtraLen;
  const dataEnd = dataStart + entry.compressedSize;
  if (dataEnd > file.size) return null;

  const payload = await readFileSliceBytes(file, dataStart, dataEnd);
  let decodedBytes: Uint8Array | null = null;
  if (entry.compressionMethod === 0) {
    decodedBytes = payload;
  } else if (entry.compressionMethod === 8) {
    decodedBytes = await inflateRawBytes(payload);
  }
  if (!decodedBytes) return null;
  return new TextDecoder("utf-8").decode(decodedBytes);
}

/**
 * Peeks `modrinth.index.json` (.mrpack) or `manifest.json` (CurseForge .zip) from a local File
 * using only the ZIP central directory without extracting the archive.
 */
export async function parseLocalModpackPreview(file: File): Promise<LocalModpackPreview> {
  const lowerName = (file.name || "").toLowerCase();
  const fallbackFormat: LocalModpackPreview["format"] = lowerName.endsWith(".mrpack")
    ? "mrpack"
    : lowerName.endsWith(".zip")
      ? "curseforge"
      : "unknown";

  try {
    const entry = await findZipManifestEntry(file);
    if (!entry) {
      return { format: fallbackFormat };
    }
    const text = await readZipEntryText(file, entry);
    if (!text) {
      return {
        format: entry.name === "modrinth.index.json" ? "mrpack" : "curseforge",
      };
    }

    const parsed = JSON.parse(text) as Record<string, unknown>;
    if (entry.name === "modrinth.index.json") {
      const deps =
        parsed.dependencies && typeof parsed.dependencies === "object"
          ? (parsed.dependencies as Record<string, unknown>)
          : {};
      const mc = typeof deps.minecraft === "string" ? deps.minecraft.trim() : undefined;
      return {
        name: typeof parsed.name === "string" ? parsed.name.trim() || undefined : undefined,
        version:
          typeof parsed.versionId === "string" ? parsed.versionId.trim() || undefined : undefined,
        format: "mrpack",
        loader: normalizeLoaderFromMrpack(deps),
        minecraftVersion: mc || undefined,
      };
    }

    const mcObj =
      parsed.minecraft && typeof parsed.minecraft === "object"
        ? (parsed.minecraft as Record<string, unknown>)
        : {};
    const mcVersion =
      typeof mcObj.version === "string" ? mcObj.version.trim() || undefined : undefined;
    const modLoaders = Array.isArray(mcObj.modLoaders)
      ? (mcObj.modLoaders as Array<{ id?: unknown; primary?: unknown }>)
      : [];
    return {
      name: typeof parsed.name === "string" ? parsed.name.trim() || undefined : undefined,
      version: typeof parsed.version === "string" ? parsed.version.trim() || undefined : undefined,
      format: "curseforge",
      loader: normalizeLoaderFromCurseForge(modLoaders),
      minecraftVersion: mcVersion,
    };
  } catch {
    return { format: fallbackFormat };
  }
}
