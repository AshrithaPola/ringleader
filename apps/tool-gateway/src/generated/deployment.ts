/* Generated from packages/deployment-schema/deployment.schema.json by scripts/codegen.mjs. Do not edit. */

/**
 * Open ranges for the day in local time; empty list means closed.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "DayHours".
 */
export type DayHours = TimeRange[];
/**
 * snake_case tool id; must exist in the tool gateway registry (checked at startup, not here).
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "ToolName".
 */
export type ToolName = string;
/**
 * Phone number in E.164 format.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "E164".
 */
export type E164 = string;
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "NodeName".
 */
export type NodeName = string;

/**
 * Per-customer Ring Leader deployment. One file configures one phone line end to end; no code changes per customer.
 */
export interface Deployment {
  schema_version: 1;
  customer: Customer;
  agent: Agent;
  compliance: Compliance;
  /**
   * Staged rollout (D46). shadow: Ava talks, but every write (a tool that changes records) is routed to a person instead of happening. assisted: each write waits for an operator to approve it in the dashboard, then happens. full: writes happen as soon as Ava decides them. Enforced by the tool gateway.
   */
  rollout_mode?: "shadow" | "assisted" | "full";
  /**
   * assisted: how long a write waits for approval while the caller holds. Past it, the write is not done and the caller is told someone will follow up.
   */
  rollout_approval_timeout_s?: number;
  providers: Providers;
  business_hours: BusinessHours;
  tools: Tools;
  verification: Verification;
  confirmation: Confirmation;
  turn_taking: TurnTaking;
  escalation: Escalation;
  pii_redaction: PiiRedaction;
  latency_budget: LatencyBudget;
  knowledge?: Knowledge;
  guardrail?: Guardrail;
  flow: Flow;
  post_call: PostCall;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Customer".
 */
export interface Customer {
  /**
   * Stable slug; used as tenant key in logs, metrics and storage.
   */
  id: string;
  name: string;
  vertical: "healthcare" | "it_helpdesk" | "retail" | "other";
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Agent".
 */
export interface Agent {
  persona_name: string;
  system_prompt: string;
  /**
   * Spoken verbatim by TTS when the call connects (no LLM round-trip).
   */
  greeting: string;
  /**
   * BCP-47 tag, e.g. en-US.
   */
  language: string;
}
/**
 * What every caller must hear at the start of a call (D45). Both lines are spoken right after the greeting, as one opening the caller can't interrupt, and the call record keeps the exact text and whether it was delivered.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Compliance".
 */
export interface Compliance {
  /**
   * Tells the caller they are talking to an AI, e.g. "I'm an automated assistant."
   */
  ai_disclosure: string;
  /**
   * Tells the caller the call is recorded or transcribed, and what continuing means, e.g. "This call is recorded and transcribed to help us assist you."
   */
  recording_consent: string;
  /**
   * Mute the caller until the opening has been spoken once, so the disclosures can't be talked over. Off only where a deployment has another way to guarantee they are heard.
   */
  uninterruptible_opening?: boolean;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Providers".
 */
export interface Providers {
  stt: SttProvider;
  llm: LlmProvider;
  tts: TtsProvider;
  llm_fallback?: LlmProvider1;
  llm_circuit_breaker?: CircuitBreaker;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "SttProvider".
 */
export interface SttProvider {
  provider: "deepgram" | "assemblyai" | "openai";
  model: string;
  /**
   * Domain terms to boost recognition of (provider names, product names).
   */
  keywords?: string[];
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "LlmProvider".
 */
export interface LlmProvider {
  provider: "anthropic" | "openai" | "groq" | "google";
  model: string;
  /**
   * How much the model thinks before answering; lower is faster. Omit for the provider default. "none" (no reasoning at all) only on Groq models that allow it, such as qwen/qwen3.8-27b; gpt-oss always reasons.
   */
  effort?: "none" | "low" | "medium" | "high";
  /**
   * Kept small: spoken replies should be short, and long generations delay end of turn. On a reasoning model (Groq's gpt-oss) the reasoning may count against it too, so leave room (D53).
   */
  max_output_tokens?: number;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "TtsProvider".
 */
export interface TtsProvider {
  provider: "cartesia" | "elevenlabs" | "deepgram" | "openai";
  model?: string;
  voice_id: string;
  speed?: number;
}
/**
 * A second hosted LLM, used when the primary times out, returns a 5xx or is rate-limited (429), and while the primary's circuit breaker is open (D42, D53). Must differ from providers.llm in provider or model: a different model at the same provider covers per-model rate limits and incidents, a different provider also covers a provider-wide outage.
 */
export interface LlmProvider1 {
  provider: "anthropic" | "openai" | "groq" | "google";
  model: string;
  /**
   * How much the model thinks before answering; lower is faster. Omit for the provider default. "none" (no reasoning at all) only on Groq models that allow it, such as qwen/qwen3.8-27b; gpt-oss always reasons.
   */
  effort?: "none" | "low" | "medium" | "high";
  /**
   * Kept small: spoken replies should be short, and long generations delay end of turn. On a reasoning model (Groq's gpt-oss) the reasoning may count against it too, so leave room (D53).
   */
  max_output_tokens?: number;
}
/**
 * Per provider and model, shared by every call in the process: after `failures` timeouts or 5xx within `window_s`, the provider is skipped for `open_s`; then one trial request decides (D42).
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "CircuitBreaker".
 */
export interface CircuitBreaker {
  failures?: number;
  window_s?: number;
  open_s?: number;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "BusinessHours".
 */
export interface BusinessHours {
  /**
   * IANA zone, e.g. America/New_York. Existence is checked by the loader.
   */
  timezone: string;
  weekly: {
    mon: DayHours;
    tue: DayHours;
    wed: DayHours;
    thu: DayHours;
    fri: DayHours;
    sat: DayHours;
    sun: DayHours;
  };
  holidays?: string[];
  /**
   * agent_with_notice: agent still answers but says staff are unavailable for handoff.
   */
  after_hours: "agent_with_notice" | "voicemail_message" | "escalate";
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "TimeRange".
 */
export interface TimeRange {
  open: string;
  close: string;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Tools".
 */
export interface Tools {
  enabled: ToolName[];
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Verification".
 */
export interface Verification {
  /**
   * Identity facts the caller must state; all must match a single record.
   *
   * @minItems 1
   */
  required_fields: [
    "full_name" | "date_of_birth" | "phone_number" | "member_id" | "employee_id" | "email" | "phone_last4",
    ...("full_name" | "date_of_birth" | "phone_number" | "member_id" | "employee_id" | "email" | "phone_last4")[]
  ];
  /**
   * Tools that are refused until the caller is verified. Read-only tools may be left out.
   */
  required_for_tools: ToolName[];
  max_attempts: number;
}
/**
 * How the agent double-checks details before acting, since speech-to-text mishears names and numbers.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Confirmation".
 */
export interface Confirmation {
  /**
   * Fields the caller is asked to spell letter by letter. Empty disables spelling.
   */
  spell_fields: ("full_name" | "email")[];
  /**
   * Fields read back for a yes before any tool that changes something is called. Empty disables read-back.
   */
  read_back_fields: (
    "full_name" | "date_of_birth" | "phone_number" | "email" | "requested_time" | "employee_id" | "ticket_details"
  )[];
}
/**
 * While the agent speaks, a caller needs two or more words to interrupt, so backchannels like "mm-hmm" don't cut it off.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "TurnTaking".
 */
export interface TurnTaking {
  /**
   * Single words that interrupt the agent on their own (lowercase).
   */
  interrupt_words: string[];
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Escalation".
 */
export interface Escalation {
  handoff_number: E164;
  handoff_message: string;
  triggers: {
    caller_requests_human?: boolean;
    verification_failed?: boolean;
    provider_failure?: boolean;
    max_turns_without_progress?: number;
    /**
     * Phrases that escalate immediately (e.g. emergencies).
     */
    keywords?: string[];
  };
  /**
   * Said word for word by the runtime the moment a caller turn names an escalation keyword, before anything else: before verification, booking or the transfer, and even when a transfer is already under way. That turn's LLM run is dropped (D75). Unset: the keyword only starts the transfer.
   */
  emergency_line?: string;
  /**
   * What to tell a caller who reports an emergency when nobody can take the call (after hours). Default: hang up and call 911.
   */
  emergency_instruction?: string;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "PiiRedaction".
 */
export interface PiiRedaction {
  enabled: boolean;
  entities: (
    | "person_name"
    | "date_of_birth"
    | "phone_number"
    | "email"
    | "address"
    | "ssn"
    | "medical_record_number"
    | "insurance_id"
    | "credit_card"
    | "employee_id"
  )[];
  /**
   * mask: typed placeholder such as [NAME], [DOB], [PHONE]; hash: salted hash so joins still work (not supported by the voice runtime yet); remove: drop the span.
   */
  strategy: "mask" | "hash" | "remove";
  /**
   * Identifiers this business issues that are not about a person (helpdesk ticket numbers, appointment confirmation codes). Both redaction passes keep a match instead of treating it as a record id or a phone number. Each pattern must match all its examples and none of the built-in probes (phone numbers, SSNs, cards, emails, bare digit runs), so a pattern too broad to be safe fails validation.
   */
  safe_id_patterns?: SafeIdPattern[];
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "SafeIdPattern".
 */
export interface SafeIdPattern {
  /**
   * What the id is, e.g. ticket_number.
   */
  name: string;
  /**
   * A Python regular expression for the whole id, matched without case and only as a whole word (not inside a longer token).
   */
  pattern: string;
  /**
   * Ids the pattern must match in full; checked when the deployment loads.
   *
   * @minItems 1
   */
  examples: [string, ...string[]];
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "LatencyBudget".
 */
export interface LatencyBudget {
  time_to_first_audio_p50_ms: number;
  time_to_first_audio_p95_ms: number;
  llm_first_token_ms?: number;
  tts_first_byte_ms?: number;
  /**
   * After this, the agent apologises and escalates instead of leaving dead air.
   */
  provider_timeout_ms: number;
  /**
   * The output guardrail's allocation: the most its check of one clause may add before the clause goes to speech. Measured on every check (span `guardrail.check`, histogram stage `guardrail`).
   */
  guardrail_ms?: number;
  /**
   * Knowledge retrieval's allocation: embedding the question plus the gateway's vector search. Measured on every search (span `knowledge.retrieve`, histogram stage `retrieval`).
   */
  retrieval_ms?: number;
}
/**
 * What the agent may tell callers about the business. `faqs` are short facts always in the prompt; `docs` are versioned knowledge documents, indexed into pgvector and retrieved per question with the search_knowledge tool (D40).
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Knowledge".
 */
export interface Knowledge {
  /**
   * Short facts placed in every prompt. Prefer docs for anything longer.
   */
  faqs?: Faq[];
  /**
   * Knowledge documents (Markdown with front matter: doc_id, title, version, effective), relative to this file. Index with `make knowledge-index`.
   *
   * @minItems 1
   */
  docs?: [string, ...string[]];
  /**
   * Retrieval accuracy set: caller questions and the chunk that answers each (<doc_id>#<slug>), relative to this file.
   */
  labeled_set?: string;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Faq".
 */
export interface Faq {
  question: string;
  answer: string;
}
/**
 * The output guardrail (always on): any commitment in a reply (done, booked, cancelled, a ticket, a policy, hours, a price) must be backed by a tool result or approved knowledge in this call, or it is replaced before speech. These are the replacement lines.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Guardrail".
 */
export interface Guardrail {
  /**
   * Said instead of a claim that something was done with no tool result to back it.
   */
  action_line?: string;
  /**
   * Said instead of a policy, hours or price claim the deployment's approved knowledge doesn't back.
   */
  knowledge_line?: string;
  /**
   * Said instead of a reply that repeats the agent's own instructions (its system prompt or a node's task) word for word, D43.
   */
  instructions_line?: string;
  /**
   * Said instead of a reply naming a date or time that wasn't offered in this call, in a node with offered_times_only (D63).
   */
  time_line?: string;
}
/**
 * The conversation graph (D26, D31). Required: the runtime has no built-in graph. Escalation to a person is available from every node; tools a node lists must be enabled, and a node that lists a tool needing a verified caller must set requires_verified.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "Flow".
 */
export interface Flow {
  start: NodeName;
  nodes: {
    [k: string]: FlowNode | undefined;
  };
  /**
   * Lists of items the system offered in this call (e.g. open slots, the caller's appointments), remembered from tool results. A choice's pick can only take an id from one of these (D31).
   */
  offers?: {
    [k: string]: FlowOffer | undefined;
  };
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "FlowNode".
 */
export interface FlowNode {
  /**
   * What the agent does in this node (developer instruction).
   */
  task: string;
  /**
   * Say agent.greeting on entry and wait for the caller (the start node).
   */
  speak_greeting?: boolean;
  /**
   * The node can only be entered once the caller is verified (enforced in code).
   */
  requires_verified?: boolean;
  /**
   * Gateway tools the node exposes.
   */
  tools?: ToolName[];
  /**
   * Where to go after a tool succeeds; a tool not listed stays in the node.
   */
  next?: {
    [k: string]: NodeName | undefined;
  };
  /**
   * For a verification tool: where to go once the caller is verified.
   */
  on_verified?: string;
  /**
   * Transitions the agent picks from; a choice takes arguments only through pick.
   */
  choices?: FlowChoice[];
  /**
   * Say goodbye and end the call on entry.
   */
  end_call?: boolean;
  /**
   * Tool request fields the code fills from earlier picks ({tool: {field: pick}}); the LLM never sees or sets them.
   */
  fill?: {
    [k: string]:
      | {
          [k: string]: string | undefined;
        }
      | undefined;
  };
  /**
   * Optional tool request fields filled from a choice's `notes` ({tool: {field: note}}) when the call leaves them out: the LLM's own value wins, and when the runtime makes the call itself (D67) the note is all there is (D69).
   */
  noted?: {
    [k: string]:
      | {
          [k: string]: string | undefined;
        }
      | undefined;
  };
  /**
   * Where to go when one of this node's tools fails with this error code; any other error stays in the node.
   */
  on_error?: {
    [k: string]: FlowErrorRoute | undefined;
  };
  /**
   * Said by the runtime on entering the node, never by the LLM: filled from the items the caller chose ({list.field}, {list.field:date}, {list.field:time}, where list is a flow.offers list). The node then waits for the caller.
   */
  readback?: string;
  /**
   * Tools that only run once this node's readback has been said and the caller's latest reply since is a clear yes (enforced in code).
   */
  confirm?: ToolName[];
  /**
   * When the caller names a day ("Tuesday", "tomorrow", "March 5th"), in this node or in the reply that led here, the runtime calls this search tool itself, adds the results to the offers list and says the first times found, before the LLM runs. A reply that also names one of the found times makes the node's by_time choice. The LLM never has to ask for a more exact time before a search exists.
   */
  day_search?: {
    tool: ToolName;
    /**
     * The flow.offers list the results land in (it needs `when`).
     */
    offers: string;
    /**
     * The tool's request fields and what the code fills them with: the named day (ISO date), the start and end of the searched range (day_from, day_to: both the named day, except in the nearest_days search), or the part of the day the caller named (morning, afternoon, evening; left out if none).
     */
    args: {
      [k: string]: "day" | "day_from" | "day_to" | "part_of_day" | undefined;
    };
    /**
     * When the named day has nothing open, the runtime searches this many days either side of it (from today on; needs day_from and day_to in args) and says the nearest days that have openings, instead of leaving the caller to guess another day (D74).
     */
    nearest_days?: number;
    /**
     * How many of the found times are said.
     */
    max_offered?: number;
  };
  /**
   * In this node every date or time the agent says must belong to an item offered in this call (an offers list with `when`) or a day searched in it; anything else is replaced with guardrail.time_line before speech (D63).
   */
  offered_times_only?: boolean;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "FlowChoice".
 */
export interface FlowChoice {
  name: ToolName;
  /**
   * What the choice means, for the LLM.
   */
  description: string;
  to: NodeName;
  /**
   * What the caller wants, in a few words, for the transfer briefing (e.g. "report a problem").
   */
  label?: string;
  /**
   * Arguments the choice takes, each an id that must come from the named offers list ({argument: offers}); anything else is refused (D31).
   */
  pick?: {
    [k: string]: NodeName | undefined;
  };
  /**
   * A date-time field of the picked items. When the caller's reply names a time (and weekday, if any) that fits exactly one offered item, the runtime makes this choice itself, before the LLM runs (D60). Needs exactly one pick.
   */
  by_time?: string;
  /**
   * Free text the LLM may give when it takes the choice ({argument: what to give}), e.g. the visit reason in the caller's words. Optional; the latest one given is kept for the call and used by a node's `noted` (D69).
   */
  notes?: {
    [k: string]: string | undefined;
  };
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "FlowErrorRoute".
 */
export interface FlowErrorRoute {
  to: NodeName;
  /**
   * Put before the target node's task, e.g. "That time was just taken."
   */
  note?: string;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "FlowOffer".
 */
export interface FlowOffer {
  /**
   * The field that identifies an item (e.g. slot_id).
   */
  id: string;
  /**
   * Tool results the items come from.
   *
   * @minItems 1
   */
  from: [FlowOfferSource, ...FlowOfferSource[]];
  /**
   * The items' date-time field (e.g. starts_at): what day_search says and what offered_times_only allows.
   */
  when?: string;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "FlowOfferSource".
 */
export interface FlowOfferSource {
  tool: ToolName;
  /**
   * The list in the tool's result (success or error) that holds the items.
   */
  field: string;
  /**
   * These items replace what was offered before instead of adding to it (e.g. alternatives after a slot was taken).
   */
  replace?: boolean;
}
/**
 * The post-call plane (D34): what the crew audits each finished call against, and with which model. Runs after the caller hangs up, on redacted text only.
 *
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "PostCall".
 */
export interface PostCall {
  llm: {
    provider: "groq" | "anthropic";
    model: string;
    /**
     * Per crew step. Larger than the phone agent's: these are written reports, not spoken replies.
     */
    max_output_tokens?: number;
  };
  /**
   * Each finished call is scored pass / fail / n/a on every item, independently of its summary.
   *
   * @minItems 1
   * @maxItems 20
   */
  qa_checklist:
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ]
    | [
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        },
        {
          id: string;
          /**
           * What a passing call did, in one sentence.
           */
          check: string;
          /**
           * Scored only if the call's tool log shows a tool that changes records (changes_attempted) or one that needs a verified caller (verified_tools_used) was called, whatever its outcome; otherwise n/a, set in code (e.g. an emergency call that changed nothing).
           */
          applies_when?: "changes_attempted" | "verified_tools_used";
        }
      ];
  /**
   * A draft confirmation message per call. Stored for staff to review; never sent.
   */
  followup: {
    channel: "sms" | "email";
    instructions: string;
  };
  /**
   * Where finished calls and their crew results are loaded (D36). Secrets (account, user, private key) come from the environment, never from this file.
   */
  warehouse: LocalWarehouseConfig | SnowflakeWarehouseConfig;
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "LocalWarehouseConfig".
 */
export interface LocalWarehouseConfig {
  /**
   * A DuckDB file (WAREHOUSE_PATH, default data/warehouse.duckdb): dev and CI.
   */
  sink: "local";
}
/**
 * This interface was referenced by `Deployment`'s JSON-Schema
 * via the `definition` "SnowflakeWarehouseConfig".
 */
export interface SnowflakeWarehouseConfig {
  sink: "snowflake";
  database: string;
  warehouse: string;
  role: string;
}
