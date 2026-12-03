# Frontend Visual Design & Multimodal Acceptance Workflow

## Trigger & Skip Criteria

- Apply this workflow when a task changes visible layout, visual hierarchy, theme or design tokens,
  responsive behavior, or user-visible interaction states.
- Skip the browser and visual pass for headless, backend, or pure logic or data-fetching edits,
  including edits inside `.tsx` or `.js` files. Run the applicable local checks.

## Role Split & Guard Boundary

- **Gemini — Lead Visual/UX Designer and Multimodal Visual Reviewer.** Own the visual thesis,
  design tokens, layout anatomy, state matrix, and browser pixel acceptance. Include concrete CSS
  custom properties or a small semantic HTML skeleton in `spec.md` when they clarify the design.
  Use a standalone mockup only to choose between materially different layouts.
- **Codex — Frontend Implementation Engineer.** Own integrated production UI changes across
  frontend extensions and run local offline build, lint, and test checks from the Spec.
- Keep main-loop micro-fixes within the active Fold-First guard. Route larger production edits
  through the existing implementation workflow.

## Phase 1 — Gemini Visual Blueprint

Embed the following checklist in `/tmp/codex-orchestrator/<task-id>/spec.md`.
For a small change, populate only the affected items.

1. **User Task & Visual Thesis.** Name the primary action or signal and describe how users identify
   it in the first viewport. Tie any use of “modern,” “clean,” or “sleek” to a concrete visual hierarchy.
2. **Theme & Design Tokens.** Inherit host or project CSS variables and font stack first, such as
   the Antigravity sidecar theme variables. Where tokens are missing, give literal values for surface,
   text, muted, border, accent, focus, and error roles. Specify type scale, line-height, and the
   spacing and density grid. Define light and dark behavior. Exclude decorative purple or blue
   gradients, excessive nested cards, and flat, low-contrast grids.
3. **Layout & Component Anatomy.** Specify region order, semantic landmarks, primary controls,
   alignment, and breakpoints. State what stretches, wraps, collapses, or scrolls at each breakpoint.
4. **Interaction & State Matrix.** List affected `default`, `hover`, `focus`, `loading`, `empty`,
   `error`, and `disabled` states, plus long-text overflow. Specify keyboard focus order and where
   focus moves during recovery from errors or state transitions.
5. **Optional Reference & Non-Goals.** Use at most one mockup. Use `image-generator` or
   `generative_ui` only to resolve an open layout or density choice. State which decisions the
   mockup governs and what falls outside scope. The written Spec overrides placeholder copy.
6. **Observable Visual Acceptance Criteria.** For each visual intent, record a `(viewport,
   reproducible state/fixture, observable result)` tuple. List Codex's local offline verification
   commands separately.

## Phase 2 — Codex Implementation

- Implement one cohesive screen in a single `run_codex.sh implement --structured --spec <spec.md>`
  run. Pass `--image <abs-path>` only when the reference conveys information beyond the written Spec.
- When work is promoted to `/dag` or starts there, freeze shared design tokens, breakpoints,
  component interfaces, and visual acceptance criteria in `contract.md` before Stage 1. Reference
  the contract from each affected task Spec and set per-task `images` only where relevant.
- Run browser visual acceptance on the assembled screen after integration.

## Phase 3 — Gemini Multimodal Visual Acceptance & Bounded Repair

1. Inspect `git diff --stat`, key hunks, and host verification (`verification.json` when present).
   Confirm that the preview serves the edited checkout and loads a known fixture.
2. Dispatch Antigravity's native `browser` subagent with the preview URL, fixture, actions, and
   viewports. Default to `1440x900` and `390x844` for responsive pages. For sidecars, use narrow and
   expanded widths and record their pixel dimensions. Check horizontal overflow, clipped controls,
   keyboard focus visibility, and new console errors. Collect DOM measurements where helpful.
3. Open the screenshot files listed in `BROWSER_HOST_FACTS` with multimodal `read_file` and compare
   the rendered screen against the Spec. Require screenshot evidence for visual acceptance.
   Use unit tests and browser text narration as supporting checks.
4. Convert each defect into a deterministic repair ticket with the viewport, fixture and action,
   affected element, observed and expected behavior, allowed scope, and retest condition.
5. For a healthy session that did not time out and used `< 500,000` prior `tokens.uncached_input`, use
   `run_codex.sh resume --id <thread-id> --sandbox workspace-write --image <screenshot>` and include
   the repair ticket.
   Otherwise, use a fresh `run_codex.sh implement --spec <repair-spec> --image <screenshot>` run.
   Preserve all prior acceptance criteria in the repair instructions.

**Example repair ticket**

- **Viewport.** Use `390x844`.
- **Fixture and action.** Open the results screen with the long-title fixture and press Tab until
  the `Retry` button receives focus.
- **Affected element.** Inspect the results toolbar and its `Retry` button.
- **Observed.** The toolbar wraps poorly and clips the right edge of the button and its focus ring.
- **Expected.** The toolbar wraps, the button and focus ring fit within the viewport, and the
  document has no horizontal overflow.
- **Allowed scope.** Edit the results toolbar layout CSS for the narrow breakpoint only.
- **Retest.** Repeat the same fixture and Tab sequence at `390x844`. Read the new screenshot to
  confirm that the button and focus ring are fully visible, and check that the document's
  `scrollWidth` equals its `clientWidth`.

## Cost Bounds, Review Escalation & Final Brief

- **Repair cap.** Run one initial visual inspection and at most two repair rounds per task. Stop
  once the Spec criteria pass. Open a new task for style preferences raised after acceptance.
- **Screenshot budget.** Save at most six browser screenshots total. A suggested allocation is
  three initially, two after the first repair, and one after the second. Use DOM and computed-style
  checks for extra states. Attach only failing screenshots to Codex.
- **Verification disclosure.** Mark affected criteria as unverified if the preview is unavailable
  or a final repair touches views beyond the remaining screenshot budget. Report only evidence
  you actually collected.
- **Structured review.** Retain `/impl` review triggers for edits exceeding 100 lines or spanning
  multiple modules. Escalate smaller changes to structured review when a visual defect exposes a
  state-machine, event-handling, or focus-management bug.
- **Final brief.** Report the inspected checkout, the `(viewport, state)` matrix, screenshot paths,
  and any unverified criteria. Report browser visual observations separately from host
  `verification.json` results.
