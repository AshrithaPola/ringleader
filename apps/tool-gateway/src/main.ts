import "reflect-metadata";
import { NestFactory } from "@nestjs/core";
import type { NestExpressApplication } from "@nestjs/platform-express";
import { ConfigError, loadConfig } from "./config.js";
import { AppModule } from "./app.module.js";
import { JsonLogger } from "./logging.js";
import { setupTracing } from "./tracing.js";

async function bootstrap(): Promise<void> {
  let config;
  try {
    config = loadConfig(process.env);
  } catch (e) {
    if (e instanceof ConfigError) {
      console.error(`tool-gateway: ${e.message}`);
      process.exit(1);
    }
    throw e;
  }
  setupTracing(process.env);
  const app = await NestFactory.create<NestExpressApplication>(AppModule.forRoot(config), {
    bodyParser: false,
    logger: new JsonLogger(),
  });
  app.useBodyParser("json", { limit: "16kb" });
  app.disable("x-powered-by");
  app.enableShutdownHooks();
  await app.listen(config.port, config.host);
  const ids = config.deployments.map((d) => d.customerId).join(", ");
  console.log(`tool-gateway: ${ids} on ${config.host}:${config.port}`);
}

await bootstrap();
