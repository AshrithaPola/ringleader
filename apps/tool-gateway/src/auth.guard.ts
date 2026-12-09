import { type CanActivate, type ExecutionContext, Inject, Injectable, Logger } from "@nestjs/common";
import { Reflector } from "@nestjs/core";
import { createHash, timingSafeEqual } from "node:crypto";
import type { Request } from "express";
import type { DeploymentContext, GatewayConfig } from "./config.js";
import { ToolFailure } from "./errors.js";
import { CONFIG } from "./tokens.js";
import { HttpError } from "./http-error.filter.js";
import { requestTraceId } from "./tracing.js";

export const Public = Reflector.createDecorator<boolean>();

const digest = (s: string) => createHash("sha256").update(s).digest();

/** The deployment the request's token belongs to, set by ServiceTokenGuard. */
export type ScopedRequest = Request & { deployment?: DeploymentContext };

/**
 * Service-to-service auth: `Authorization: Bearer <token>` on every route but /healthz. Each
 * deployment has its own token, and the token decides which deployment the request acts for.
 */
@Injectable()
export class ServiceTokenGuard implements CanActivate {
  private readonly log = new Logger("auth");
  private readonly expected: { digest: Buffer; ctx: DeploymentContext }[];

  constructor(
    @Inject(CONFIG) config: GatewayConfig,
    @Inject(Reflector) private readonly reflector: Reflector,
  ) {
    this.expected = config.deployments.map((ctx) => ({ digest: digest(ctx.token), ctx }));
  }

  canActivate(context: ExecutionContext): boolean {
    if (this.reflector.get(Public, context.getHandler())) return true;
    const request = context.switchToHttp().getRequest<ScopedRequest>();
    const header = request.headers.authorization ?? "";
    const token = header.startsWith("Bearer ") ? header.slice(7) : "";
    // Compare fixed-length digests against every deployment (no early exit), so neither which
    // one matched nor the token's length or content leaks through timing.
    const given = digest(token);
    let match: DeploymentContext | undefined;
    for (const e of this.expected) {
      if (timingSafeEqual(given, e.digest) && token) match = e.ctx;
    }
    if (match) {
      request.deployment = match;
      return true;
    }
    this.log.warn({
      msg: `rejected ${request.method} ${request.path}: bad or missing service token`,
      trace_id: requestTraceId(request.headers),
    });
    throw new HttpError(new ToolFailure("unauthorized", "Missing or invalid service token."));
  }
}
