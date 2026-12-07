import { describe, it, expect } from "vitest";
import {
  isSupportedModpackTarget,
  parseLocalModpackPreview,
} from "./parseLocalModpackPreview";

/**
 * Builds a minimal valid Stored (method 0) ZIP archive in memory for testing.
 */
function buildStoredZip(entries: Record<string, string>): Uint8Array<ArrayBuffer> {
  const encoder = new TextEncoder();
  const localParts: Uint8Array[] = [];
  const centralParts: Uint8Array[] = [];
  let offset = 0;

  for (const [name, content] of Object.entries(entries)) {
    const nameBytes = encoder.encode(name);
    const dataBytes = encoder.encode(content);

    // Local File Header (30 bytes + name + data)
    const lfh = new Uint8Array(30 + nameBytes.length + dataBytes.length);
    const lfhView = new DataView(lfh.buffer);
    lfhView.setUint32(0, 0x04034b50, true);
    lfhView.setUint16(4, 20, true);
    lfhView.setUint16(8, 0, true); // stored
    lfhView.setUint32(18, dataBytes.length, true);
    lfhView.setUint32(22, dataBytes.length, true);
    lfhView.setUint16(26, nameBytes.length, true);
    lfh.set(nameBytes, 30);
    lfh.set(dataBytes, 30 + nameBytes.length);
    localParts.push(lfh);

    // Central Directory Header (46 bytes + name)
    const cdh = new Uint8Array(46 + nameBytes.length);
    const cdhView = new DataView(cdh.buffer);
    cdhView.setUint32(0, 0x02014b50, true);
    cdhView.setUint16(4, 20, true);
    cdhView.setUint16(6, 20, true);
    cdhView.setUint16(10, 0, true); // stored
    cdhView.setUint32(20, dataBytes.length, true);
    cdhView.setUint32(24, dataBytes.length, true);
    cdhView.setUint16(28, nameBytes.length, true);
    cdhView.setUint32(42, offset, true);
    cdh.set(nameBytes, 46);
    centralParts.push(cdh);

    offset += lfh.length;
  }

  const cdStart = offset;
  const cdSize = centralParts.reduce((acc, p) => acc + p.length, 0);
  const eocd = new Uint8Array(22);
  const eocdView = new DataView(eocd.buffer);
  eocdView.setUint32(0, 0x06054b50, true);
  eocdView.setUint16(8, centralParts.length, true);
  eocdView.setUint16(10, centralParts.length, true);
  eocdView.setUint32(12, cdSize, true);
  eocdView.setUint32(16, cdStart, true);

  const totalSize = offset + cdSize + eocd.length;
  const out = new Uint8Array(totalSize);
  let pos = 0;
  for (const part of localParts) {
    out.set(part, pos);
    pos += part.length;
  }
  for (const part of centralParts) {
    out.set(part, pos);
    pos += part.length;
  }
  out.set(eocd, pos);
  return out;
}

describe("parseLocalModpackPreview", () => {
  it("extracts name, version, loader, and MC version from a stored .mrpack archive", async () => {
    const zipBytes = buildStoredZip({
      "modrinth.index.json": JSON.stringify({
        formatVersion: 1,
        game: "minecraft",
        versionId: "5.11.0",
        name: "Fabulously Optimized",
        dependencies: {
          minecraft: "1.21.1",
          "fabric-loader": "0.16.5",
        },
        files: [],
      }),
    });
    const file = new File([zipBytes], "fo-5.11.0.mrpack", { type: "application/zip" });

    const preview = await parseLocalModpackPreview(file);
    expect(preview).toEqual({
      name: "Fabulously Optimized",
      version: "5.11.0",
      format: "mrpack",
      loader: "fabric",
      minecraftVersion: "1.21.1",
    });
  });

  it("extracts name, version, loader, and MC version from a CurseForge manifest.json zip", async () => {
    const zipBytes = buildStoredZip({
      "manifest.json": JSON.stringify({
        name: "All the Mods 10",
        version: "2.15",
        minecraft: {
          version: "1.21.1",
          modLoaders: [{ id: "neoforge-21.1.72", primary: true }],
        },
      }),
    });
    const file = new File([zipBytes], "atm10.zip", { type: "application/zip" });

    const preview = await parseLocalModpackPreview(file);
    expect(preview).toEqual({
      name: "All the Mods 10",
      version: "2.15",
      format: "curseforge",
      loader: "neoforge",
      minecraftVersion: "1.21.1",
    });
  });

  it("validates Forge 1.17.1-1.20.1 support and rejects Forge 1.16.5", () => {
    expect(isSupportedModpackTarget("forge", "1.16.5")).toEqual({
      supported: false,
      reason: "Forge 1.17.1–1.20.1 is supported",
    });
    expect(isSupportedModpackTarget("forge", "1.20.4").supported).toBe(false);
    expect(isSupportedModpackTarget("forge", "1.20.1").supported).toBe(true);
    expect(isSupportedModpackTarget("forge", "1.17.1").supported).toBe(true);
    expect(isSupportedModpackTarget("neoforge", "1.21.1").supported).toBe(true);
    expect(isSupportedModpackTarget("fabric", "1.21.4").supported).toBe(true);
  });
});
