import { type DynamicModule, Inject, Module, type OnApplicationShutdown } from "@nestjs/common";
import { APP_FILTER, APP_GUARD } from "@nestjs/core";
import pg from "pg";
import type { GatewayConfig } from "./config.js";
import { ServiceTokenGuard } from "./auth.guard.js";
import { ToolErrorFilter } from "./http-error.filter.js";
import { CLOCK, CONFIG, POOL, type Clock } from "./tokens.js";
import { AdminController } from "./admin/admin.controller.js";
import { AdminTokenGuard } from "./admin/admin.guard.js";
import { AdminService } from "./admin/admin.service.js";
import { ToolsController } from "./tools/tools.controller.js";
import { ToolsService } from "./tools/tools.service.js";

class PoolCloser implements OnApplicationShutdown {
  constructor(@Inject(POOL) private readonly pool: pg.Pool) {}
  async onApplicationShutdown(): Promise<void> {
    await this.pool.end();
  }
}

@Module({})
export class AppModule {
  static forRoot(config: GatewayConfig, clock: Clock = () => new Date()): DynamicModule {
    return {
      module: AppModule,
      controllers: [ToolsController, AdminController],
      providers: [
        { provide: CONFIG, useValue: config },
        { provide: CLOCK, useValue: clock },
        {
          provide: POOL,
          useFactory: () =>
            new pg.Pool({ connectionString: config.databaseUrl, max: 10, statement_timeout: 5000 }),
        },
        PoolCloser,
        ToolsService,
        AdminService,
        AdminTokenGuard,
        { provide: APP_GUARD, useClass: ServiceTokenGuard },
        { provide: APP_FILTER, useClass: ToolErrorFilter },
      ],
    };
  }
}
