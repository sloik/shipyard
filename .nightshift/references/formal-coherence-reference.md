### I6 — Keep invariants coherent across models (added 2026-11-02)

Separately verified models must not contradict each other. A proof checks only
the rules inside its own model, so two flow specs can each pass while their rules
clash on the same state. The owner (2026-11-02) requires invariants to stay the
same across the whole project, using an approach that other repositories can reuse.

1. **One portable core.** Lifecycle meaning is defined once, in lifecycle
   *classes* (Open, Active, Waiting, Delivered, ClosedUndelivered, Replaced) in a
   project-independent core. Each project binds its own status names to those
   classes, and the binding is checked against the runtime's real transitions. A
   flow model MUST NOT define its own status, terminal or verdict sets for a
   concept the core or a registered contract defines. Waiting (`blocked`) is not
   an end state: it either recovers through Open and Active to Delivered, or
   closes as ClosedUndelivered with a recorded blocker and the reason delivery
   will not happen. Closure is distinct from replacement by another spec.
2. **Refine, don't restate.** A flow model that touches a core or contract concept
   maps its states onto it, and TLC checks the mapping as a refinement property.
   A mutant using a wrong mapping must fail. A mapping that is only documented does
   not count. Registered invariants are cited, not reworded.
3. **Check shared state together.** Where two or more flows read or write the same
   concept (lifecycle, ownership, verdict, evidence, integration, retry or repair
   budget), each must refine a small shared contract model, and the contracts are
   checked together. The primary signal of a contradiction is a legitimate
   positive path that is reachable in each flow alone but lost in the combination.
   Every composed check needs a contradicting-rule mutant that must fail.
4. **Families.** Related specs, such as a single lifecycle split into children,
   should map into one family model rather than one model per child.

**Applicability and enforcement.** I6 applies to formal specs authored or changed
from 2026-11-02 onward. Its machine checks are **advisory (warn-only)** until the
coherence gate has its own completed formal decision-function proof. Until then,
an I6 finding alone does not hold promotion or implementation, does not demote an
existing `ready` spec, and does not reopen or rewrite a done proof. I1–I5 continue
to apply in full. SPEC-NS-KIT-301 provides the core and Nightshift binding;
SPEC-NS-KIT-302 provides the warn-only authoring check. Rationale and authoring
checklist: DevKB `formal-verification.md`.

