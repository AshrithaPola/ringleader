import { Body, Controller, Get, Headers, HttpCode, Inject, Param, Post, Req, Res } from "@nestjs/common";
import type { Response } from "express";
import type { Pool } from "pg";
import type { GatewayConfig } from "../config.js";
import { Public, type ScopedRequest } from "../auth.guard.js";
import { CONFIG, POOL } from "../tokens.js";
import { contextFrom, SpanStatusCode, withToolSpan } from "../tracing.js";
import { ToolsService } from "./tools.service.js";

@Controller()
export class ToolsController {
  constructor(
    @Inject(ToolsService) private readonly tools: ToolsService,
    @Inject(CONFIG) private readonly config: GatewayConfig,
    @Inject(POOL) private readonly pool: Pool,
  ) {}

  @Public(true)
  @Get("healthz")
  healthz() {
    return { status: "ok", deployments: this.config.deployments.map((d) => d.customerId) };
  }

  /** Readiness (Kubernetes): the database answers. /healthz stays a liveness check. */
  @Public(true)
  @Get("readyz")
  async readyz(@Res({ passthrough: true }) res: Response) {
    try {
      await this.pool.query("select 1");
      return { status: "ready" };
    } catch {
      res.status(503);
      return { status: "unavailable", message: "The database isn't answering." };
    }
  }

  @Post("tools/:name")
  @HttpCode(200)
  async call(
    @Param("name") name: string,
    @Headers("x-call-id") callId: string | undefined,
    @Body() body: unknown,
    @Req() req: ScopedRequest,
    @Res({ passthrough: true }) res: Response,
  ): Promise<unknown> {
    const dep = req.deployment!;
    const parent = contextFrom(req.headers);
    // The runtime gone before the answer (the caller hung up, its tool call was cancelled):
    // an assisted hold stops waiting instead of letting a later approval write (D50).
    const gone = new AbortController();
    res.on("close", () => {
      if (!res.writableFinished) gone.abort();
    });
    const result = await withToolSpan(
      parent,
      name.slice(0, 64),
      { "customer.id": dep.customerId, "call.id": typeof callId === "string" ? callId : "" },
      async (span) => {
        const r = await this.tools.run(dep, name, callId, body, gone.signal);
        const outcome = r.status === 200 ? "ok" : String((r.body as { error?: string }).error);
        span.setAttribute("tool.outcome", outcome);
        span.setAttribute("http.response.status_code", r.status);
        if (r.status >= 500) span.setStatus({ code: SpanStatusCode.ERROR });
        return r;
      },
    );
    res.status(result.status);
    return result.body;
  }
}
