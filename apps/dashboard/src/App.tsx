import { useEffect, useState } from "react";
import { api } from "./api";
import { Approvals } from "./pages/Approvals";
import { CallDetail } from "./pages/CallDetail";
import { Calls } from "./pages/Calls";
import { Config } from "./pages/Config";
import { Qa } from "./pages/Qa";
import { useAsync } from "./useAsync";

/** #/calls[?customer=id], #/calls/<id>, #/qa, #/approvals, #/config[/<id>]: a hash router, no dependency. */
export function route(hash: string): {
  page: "calls" | "call" | "qa" | "approvals" | "config";
  id?: string;
  customer?: string;
} {
  const [path = "", query = ""] = hash.replace(/^#/, "").split("?");
  const parts = path.split("/").filter(Boolean);
  const customer = new URLSearchParams(query).get("customer") ?? undefined;
  if (parts[0] === "config") return { page: "config", id: parts[1] };
  if (parts[0] === "qa") return { page: "qa" };
  if (parts[0] === "approvals") return { page: "approvals" };
  if (parts[0] === "calls" && parts[1]) return { page: "call", id: parts[1] };
  return { page: "calls", customer };
}

export function App() {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const onChange = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  const deployments = useAsync(api.deployments, "deployments");
  const r = route(hash);
  return (
    <>
      <header>
        <strong>Ring Leader</strong>
        <nav>
          <a href="#/calls" aria-current={r.page === "calls" || r.page === "call" ? "page" : undefined}>Calls</a>
          <a href="#/qa" aria-current={r.page === "qa" ? "page" : undefined}>QA</a>
          <a href="#/approvals" aria-current={r.page === "approvals" ? "page" : undefined}>Approvals</a>
          <a href="#/config" aria-current={r.page === "config" ? "page" : undefined}>Configuration</a>
        </nav>
      </header>
      <main>
        {deployments.state === "loading" && <p>Loading…</p>}
        {deployments.state === "error" && (
          <p role="alert">Couldn't reach the gateway's admin API: {deployments.message}. Is ADMIN_TOKEN set for both?</p>
        )}
        {deployments.state === "ok" && r.page === "calls" && <Calls customer={r.customer} deployments={deployments.data} />}
        {deployments.state === "ok" && r.page === "call" && r.id && <CallDetail id={r.id} />}
        {deployments.state === "ok" && r.page === "qa" && <Qa />}
        {deployments.state === "ok" && r.page === "approvals" && <Approvals deployments={deployments.data} />}
        {deployments.state === "ok" && r.page === "config" && <Config deployments={deployments.data} selected={r.id} />}
      </main>
    </>
  );
}
