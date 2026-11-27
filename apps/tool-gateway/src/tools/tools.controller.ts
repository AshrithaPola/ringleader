import { Body, Controller, Get, Headers, HttpCode, Inject, Param, Post, Req, Res } from "@nestjs/common";
import type { Response } from "express";
import type { GatewayConfig } from "../config.js";
import { Public, type ScopedRequest } from "../auth.guard.js";
import { CONFIG } from "../tokens.js";
import { ToolsService } from "./tools.service.js";

@Controller()
export class ToolsController {
  constructor(
    @Inject(ToolsService) private readonly tools: ToolsService,
    @Inject(CONFIG) private readonly config: GatewayConfig,
  ) {}

  @Public(true)
  @Get("healthz")
  healthz() {
    return { status: "ok", deployments: this.config.deployments.map((d) => d.customerId) };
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
    const result = await this.tools.run(req.deployment!, name, callId, body);
    res.status(result.status);
    return result.body;
  }
}
