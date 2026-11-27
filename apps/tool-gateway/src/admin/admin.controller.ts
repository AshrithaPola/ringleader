import { Controller, Get, Inject, Param, ParseUUIDPipe, Query, UseGuards } from "@nestjs/common";
import { Public } from "../auth.guard.js";
import { AdminTokenGuard } from "./admin.guard.js";
import { AdminService } from "./admin.service.js";

/** GET-only views for the dashboard (D30). Not behind the deployment tokens: its own token. */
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
}
