import { createHash } from "node:crypto";

/**
 * An opaque reference to a record, unique to one call (D41). Verification returns it on success
 * and lookup_caller returns it for the record the calling number matched, so the runtime can
 * tell whether they are the same person without ever learning a record id. A different call
 * gets a different reference for the same record.
 */
export const subjectRef = (callId: string, subjectId: string): string =>
  createHash("sha256").update(`${callId}:${subjectId}`).digest("hex").slice(0, 16);
