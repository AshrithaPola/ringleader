import { type CanActivate, type ExecutionContext, Inject, Injectable, Logger } from "@nestjs/common";
import { createHash, timingSafeEqual } from "node:crypto";
import type { Request } from "express";
import type { GatewayConfig } from "../config.js";
import { ToolFailure } from "../errors.js";
import { HttpError } from "../http-error.filter.js";
import { CONFIG } from "../tokens.js";
import { requestTraceId } from "../tracing.js";

const digest = (s: string) => createHash("sha256").update(s).digest();

/**
 * The dashboard's API (D30): `Authorization: Bearer <ADMIN_TOKEN>`. Read-only but for
 * staged-rollout decisions (D46). A separate token from every deployment's, so a voice runtime
 * can never read the dashboard's views and the dashboard can never call tools. Without
 * ADMIN_TOKEN the admin routes are off (404).
 */
@Injectable()
export class AdminTokenGuard implements CanActivate {
  private readonly log = new Logger("admin");
  private readonly expected: Buffer | null;

  constructor(@Inject(CONFIG) config: GatewayConfig) {
    this.expected = config.adminToken ? digest(config.adminToken) : null;
  }

  canActivate(context: ExecutionContext): boolean {
    if (!this.expected) {
      throw new HttpError(new ToolFailure("tool_not_enabled", "The admin API is not enabled."));
    }
    const request = context.switchToHttp().getRequest<Request>();
    const header = request.headers.authorization ?? "";
    const token = header.startsWith("Bearer ") ? header.slice(7) : "";
    if (token && timingSafeEqual(digest(token), this.expected)) return true;
    this.log.warn({
      msg: `rejected ${request.method} ${request.path}: bad or missing admin token`,
      trace_id: requestTraceId(request.headers),
    });
    throw new HttpError(new ToolFailure("unauthorized", "Missing or invalid admin token."));
  }
}
