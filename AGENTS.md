# Repository Development Instructions

## Task scope and context

- Read only context relevant to the current task. Start with the applicable code, tests, and current project reference.
- Do not read historical reports unless necessary to answer the task or resolve a specific implementation question.
- Keep exploration, implementation, and reports concise. Avoid unrelated repository exploration and repeated checks.
- Update `PROJECT_CONTEXT.md` only for significant durable changes. Replace outdated information instead of appending reports.
- Never record routine test executions, temporary runtime states, or repeated integrity checks in active context.
- No Git commands without explicit approval.

## Safety boundaries

- Treat production database rows, generated videos, and the shared audio library as user data. Do not mutate them unless the user explicitly requests that operation.
- Keep external discovery disabled unless explicitly authorized. Never enable it globally as a side effect of a test or verification.
- Isolate network discovery and acquisition tests in temporary catalogs. Preserve provider licensing, checksum, SSRF, deadline, media-inspection, and canonical-resolver safeguards.
- Do not bypass license checks, suitability scoring, or normal queue and resolver entry points to force a positive result.
- Do not make paid API calls, send messages externally, or trigger LLM, image, TTS, rendering, or other costly operations unless the user explicitly authorizes them.
- Do not add dependencies, migrations, broad refactors, or unrelated artifacts without task authorization.
- Ask before destructive or irreversible actions. Prefer read-only inspection and reversible, scoped changes.

## Implementation practices

- Preserve behavior relied on by existing callers and support existing stored data.
- Reuse established project models, helpers, and service boundaries.
- Keep changes focused and readable. Avoid unnecessary abstractions, branches, and formatting churn.
- Add or run tests when the user requests verification, the repository requires it, or a change needs targeted regression coverage. Do not run tests merely as routine narration.
- For external integrations, honor configured timeouts, budgets, rate limits, cancellation, and security boundaries. Fail closed when provenance, validation, or authorization is ambiguous.
- Keep canonical local resolution first. New acquisition flows must register atomically and resolve again through the canonical path.

## Verification and reporting

- Before completion, verify requested deliverables and state what was and was not verified.
- Report material blockers, assumptions, failures, and any changes to persistent data.
- Keep reports concise and distinguish current facts from historical evidence.
- Update active context only when architecture, security decisions, supported behavior, provider configuration, test baseline, or unresolved project direction changes materially.

## Data and integration details

- Follow established API authentication, ownership checks, schema validation, and queue authorization. Do not call internal step functions as a shortcut for a user-facing generation flow.
- Keep secrets, local credentials, private prompts, and user media out of checked-in documentation and command output.
- Treat third-party metadata as untrusted input. Validate provenance, licensing, URLs, payload sizes, file paths, and media contents independently.
- Preserve deterministic reuse and idempotency where the project already provides them. For retried or concurrent operations, inspect atomicity and cleanup behavior.
- When a task concerns a specific subsystem, inspect the narrow entry points and their callers. Expand scope only when dependencies or evidence require it.
- Prefer focused edits over rewriting neighboring material. Preserve useful author wording when editing existing prose unless the user requests restructuring.
- For docs, keep active references factual, concise, and current. Move detailed chronological evidence to history only when requested or needed to preserve context.
- If a required verification depends on unavailable infrastructure, state the exact service and failed check. Continue independent read-only checks and do not claim unverified readiness.
- Before documenting provider or production readiness, distinguish configured settings from services that are running and credentials that have actually been exercised.
- Respect project-local instructions and user directions. If they conflict, follow the user's explicit task unless a higher-priority safety boundary applies.
