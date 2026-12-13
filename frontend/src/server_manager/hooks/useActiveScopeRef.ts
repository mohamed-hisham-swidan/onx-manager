import { useLayoutEffect, useRef } from "react";

/** Async completions may update local UI only while their scope is mounted. */
export function useActiveScopeRef(scopeKey: string) {
  const active = useRef<string | null>(scopeKey);
  useLayoutEffect(() => {
    active.current = scopeKey;
    return () => { active.current = null; };
  }, [scopeKey]);
  return active;
}
