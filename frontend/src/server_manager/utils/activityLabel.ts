export function activityLabel(eventType: string): string {
  const words = eventType
    .replace(/Event$/, "")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .replace(/([a-z\d])([A-Z])/g, "$1 $2")
    .replace(/[_.:\s-]+/g, " ")
    .trim()
    .replace(/^server (?=exposure )/i, "")
    .toLowerCase();
  return words ? words[0].toUpperCase() + words.slice(1) : "Server updated";
}

export function activitySummary(summary: string, eventType: string): string {
  return summary.replace(/\b(?:[A-Z][a-z0-9]+){2,}\b|\b[A-Z]+(?:_[A-Z]+)+\b/g, (word) =>
    word === eventType || /^(Server|Exposure|Backup|Branch|Plugin|Operation)/.test(word) || word.includes("_")
      ? activityLabel(word) : word,
  );
}
