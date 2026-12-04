import {
  Body,
  Controller,
  Get,
  Headers,
  HttpCode,
  Inject,
  Param,
  ParseUUIDPipe,
  Post,
  Query,
  UseGuards,
} from "@nestjs/common";
import { Public } from "../auth.guard.js";
import { AdminTokenGuard } from "./admin.guard.js";
import { AdminService } from "./admin.service.js";

/**
 * Views for the dashboard (D30). Not behind the deployment tokens: its own token. The only
 * writes are decisions on staged-rollout writes (D46): approve, reject, mark done. Those also
 * need the deciding person's own operator token in X-Operator-Token (D50).
 */
@Controller("admin")
@UseGuards(AdminTokenGuard)
export class AdminController {
  constructor(@Inject(AdminService) private readonly admin: AdminService) {}

  @Public(true)
  @Get("deployments")
  deployments() {
    return this.admin.deployments();
  }

  @Public(true)
  @Get("deployments/:id")
  deployment(@Param("id") id: string) {
    return this.admin.deployment(id);
  }

  @Public(true)
  @Get("calls")
  calls(@Query("customer") customer?: string, @Query("limit") limit?: string) {
    return this.admin.calls(customer || undefined, Number(limit ?? 50) || 50);
  }

  @Public(true)
  @Get("calls/:id")
  call(@Param("id", new ParseUUIDPipe()) id: string) {
    return this.admin.call(id);
  }

  @Public(true)
  @Get("approvals")
  approvals(@Query("customer") customer?: string, @Query("status") status?: string) {
    return this.admin.approvals(customer || undefined, status === "all" ? "all" : "open");
  }

  @Public(true)
  @Post("approvals/:id/:decision")
  @HttpCode(200)
  decide(
    @Param("id", new ParseUUIDPipe()) id: string,
    @Param("decision") decision: string,
    @Body() body: unknown,
    @Headers("x-operator-token") operatorToken?: string,
  ) {
    return this.admin.decide(id, decision, body, this.admin.operator(operatorToken));
  }
}
