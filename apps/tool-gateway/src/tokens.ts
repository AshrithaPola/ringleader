/** Dependency-injection tokens. Explicit tokens, so nothing relies on emitted type metadata. */
export const CONFIG = Symbol("GatewayConfig");
export const POOL = Symbol("pg.Pool");
export const CLOCK = Symbol("Clock");
export type Clock = () => Date;
