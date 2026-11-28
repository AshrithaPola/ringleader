import { createHash } from "node:crypto";
import { ToolFailure } from "../errors.js";

/**
 * An opaque reference to a record, unique to one call (D41). Verification returns it on success
 * and lookup_caller returns it for the record the calling number matched, so the runtime can
 * tell whether they are the same person without ever learning a record id. A different call
 * gets a different reference for the same record.
 */
export const subjectRef = (callId: string, subjectId: string): string =>
  createHash("sha256").update(`${callId}:${subjectId}`).digest("hex").slice(0, 16);

/**
 * A call that has verified someone stays with that person (D43). Verifying again as the same
 * person is harmless; anyone else (a match or not) is refused and the session is left as it was,
 * so a caller can't reach a second person's records by verifying again mid-call, nor clear the
 * first verification with a deliberate miss and then verify as someone else.
 */
export function lockToVerified(current: string | null, matched: string | null): void {
  if (current !== null && matched !== current) {
    throw new ToolFailure(
      "already_verified",
      "This call is already verified for one person. Someone else's records need their own call.",
    );
  }
}
