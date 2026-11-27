import { Body, Controller, Get, Headers, HttpCode, Inject, Param, Post, Res } from "@nestjs/common";
import type { Response } from "express";
import type { GatewayConfig } from "../config.js";
import { Public } from "../auth.guard.js";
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
    return { status: "ok", deployment: this.config.deployment.customer.id };
  }

  @Post("tools/:name")
  @HttpCode(200)
  async call(
    @Param("name") name: string,
    @Headers("x-call-id") callId: string | undefined,
    @Body() body: unknown,
    @Res({ passthrough: true }) res: Response,
  ): Promise<unknown> {
    const result = await this.tools.run(name, callId, body);
    res.status(result.status);
    return result.body;
  }
}
