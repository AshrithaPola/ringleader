import { useEffect, useState } from "react";

export type Async<T> = { state: "loading" } | { state: "error"; message: string } | { state: "ok"; data: T };

/** Load once per key; no cache, no retries: a small read-only operator tool. */
export function useAsync<T>(load: () => Promise<T>, key: string): Async<T> {
  const [result, setResult] = useState<Async<T>>({ state: "loading" });
  useEffect(() => {
    let live = true;
    setResult({ state: "loading" });
    load().then(
      (data) => live && setResult({ state: "ok", data }),
      (e: unknown) => live && setResult({ state: "error", message: e instanceof Error ? e.message : String(e) }),
    );
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return result;
}
