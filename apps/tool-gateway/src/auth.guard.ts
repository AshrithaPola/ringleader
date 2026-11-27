import { type CanActivate, type ExecutionContext, Inject, Injectable, Logger } from "@nestjs/common";
import { Reflector } from "@nestjs/core";
import { createHash, timingSafeEqual } from "node:crypto";
import type { Request } from "express";
import type { GatewayConfig } from "./config.js";
import { ToolFailure } from "./errors.js";
import { CONFIG } from "./tokens.js";
import { HttpError } from "./http-error.filter.js";

export const Public = Reflector.createDecorator<boolean>();

const digest = (s: string) => createHash("sha256").update(s).digest();

/** Service-to-service auth: `Authorization: Bearer <TOOL_GATEWAY_TOKEN>` on every route but /healthz. */
@Injectable()
export class ServiceTokenGuard implements CanActivate {
  private readonly log = new Logger("auth");
  private readonly expected: Buffer;

  constructor(
    @Inject(CONFIG) config: GatewayConfig,
    @Inject(Reflector) private readonly reflector: Reflector,
  ) {
    this.expected = digest(config.token);
  }

  canActivate(context: ExecutionContext): boolean {
    if (this.reflector.get(Public, context.getHandler())) return true;
    const request = context.switchToHttp().getRequest<Request>();
    const header = request.headers.authorization ?? "";
    const token = header.startsWith("Bearer ") ? header.slice(7) : "";
    // Compare fixed-length digests, so neither length nor content leaks through timing.
    if (token && timingSafeEqual(digest(token), this.expected)) return true;
    this.log.warn(`rejected ${request.method} ${request.path}: bad or missing service token`);
    throw new HttpError(new ToolFailure("unauthorized", "Missing or invalid service token."));
  }
}
