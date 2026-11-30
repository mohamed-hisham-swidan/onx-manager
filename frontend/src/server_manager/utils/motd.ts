const COLOR_CODE_RE = /\u00a7[0-9a-fk-orA-FK-OR]/g;
const AMPERSAND_CODE_RE = /&[0-9a-fk-orA-FK-OR]/g;
const DOLLAR_CODE_RE = /\$[0-9a-fk-orA-FK-OR]/g;
const SECTION_HEX_RE = /(?:\u00a7x)(?:\u00a7[0-9a-fA-F]){6}/g;
const AMPERSAND_HEX_RE = /&x([0-9a-fA-F]{6})/g;
const HASH_HEX_RE = /&#([0-9a-fA-F]{6})/g;
const NEWLINE_RE = /\\n/g;

const DEFAULT_MOTD = "a minecraft server";

export function stripMinecraftFormatting(motd: string): string {
  return motd
    .replace(SECTION_HEX_RE, "")
    .replace(AMPERSAND_HEX_RE, "")
    .replace(HASH_HEX_RE, "")
    .replace(COLOR_CODE_RE, "")
    .replace(AMPERSAND_CODE_RE, "")
    .replace(DOLLAR_CODE_RE, "")
    .replace(NEWLINE_RE, " ")
    .trim();
}

/**
 * Normalize a MOTD for display. Default vanilla boilerplate and formatting-only
 * values collapse to `null` so they do not clutter dashboard rows and cards.
 */
export function formatDisplayMotd(rawMotd?: string | null): string | null {
  if (!rawMotd) return null;
  const clean = stripMinecraftFormatting(rawMotd);
  if (!clean || clean.toLowerCase() === DEFAULT_MOTD) return null;
  return clean;
}
