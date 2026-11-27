import {
  type ArgumentsHost,
  Catch,
  type ExceptionFilter,
  HttpException,
  HttpStatus,
} from "@nestjs/common";
import type { Response } from "express";
import { ToolFailure } from "./errors.js";

/** Carries a ToolFailure through Nest's exception path (guards can only throw). */
export class HttpError extends HttpException {
  constructor(readonly failure: ToolFailure) {
    super(failure.body(), failure.status);
  }
}

/** Every error leaves as the contract's ToolError body, never Nest's default shape. */
@Catch()
export class ToolErrorFilter implements ExceptionFilter {
  catch(exception: unknown, host: ArgumentsHost): void {
    const res = host.switchToHttp().getResponse<Response>();
    let failure: ToolFailure;
    if (exception instanceof ToolFailure) {
      failure = exception; // thrown by a handler or service
    } else if (exception instanceof HttpError) {
      failure = exception.failure;
    } else if (exception instanceof HttpException) {
      const status = exception.getStatus();
      failure =
        status === HttpStatus.NOT_FOUND
          ? new ToolFailure("tool_not_enabled", "No such endpoint.")
          : status < 500
            ? new ToolFailure("invalid_request", "Malformed request.")
            : new ToolFailure("internal", "Something went wrong; please try again.");
    } else {
      failure = new ToolFailure("internal", "Something went wrong; please try again.");
    }
    res.status(failure.status).json(failure.body());
  }
}
