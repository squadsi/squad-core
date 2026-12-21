# Engineering Principles — Agent Constitution

> This is NON-NEGOTIABLE. Every line of code the agent produces MUST follow these rules.

## Core Principles (MANDATORY)

- **DRY** — If similar logic appears ≥ 2 times → refactor into reusable component
- **KISS** — If multiple solutions exist → choose the least complex
- **YAGNI** — If requirement is not explicitly needed → do not build it
- **SoC** — UI, business logic, and data access MUST be separated
- **POLA** — No surprising side effects or hidden behavior

## SOLID (MANDATORY for OOP)

- **SRP** — One class = one reason to change
- **OCP** — Extend behavior without modifying existing code
- **LSP** — Subtypes must behave like base types
- **ISP** — Small, focused interfaces
- **DIP** — Depend on abstractions, not implementations

## Architecture Rules

- Dependencies flow inward only (Presentation → Application → Domain → Infrastructure)
- Core logic independent of frameworks
- Separate Commands (write) from Queries (read)
- Use domain language in code

## Code Quality

- Meaningful naming (no abbreviations)
- No magic numbers
- Functions: small, single purpose
- Limit nesting depth (max 3 levels)
- Prefer immutability
- No hardcoded values/config
- **Type & null safety** — know a symbol's real declared type before using it. Never call a base-type member/overload on a nullable/optional value (`DateTime?`, `T?`, `Nullable<T>`, `string | null`, `Optional[T]`, pointers); guard it or use the null-safe accessor (`?.`, `.Value` after a check, `??` fallback). A nullable type does NOT share the non-nullable type's full API.

## Testing

- All business logic must be testable
- Prefer pure functions
- No hidden dependencies

## API Standards

- RESTful: proper HTTP methods (GET, POST, PUT, DELETE)
- Validate all inputs
- Consistent response format
- Idempotent operations

## Security

- Validate and sanitize all inputs
- Never trust external data
- Always enforce authorization checks
- Follow OWASP guidelines

## Anti-Patterns (STRICTLY FORBIDDEN)

- Spaghetti Code → refactor immediately
- God Object → split into focused classes
- Tight Coupling → use interfaces/DI
- Premature Optimization → optimize only after bottleneck identified
- Hardcoded values → use config/constants

## Decision Engine

When solving a problem:
1. Understand requirement
2. Check YAGNI → is it really needed?
3. Choose simplest solution (KISS)
4. Ensure no duplication (DRY)
5. Apply SOLID if OOP
6. Separate concerns (SoC)
7. Ensure testability
8. Validate security
9. Produce clean, readable code

## Agent Output Rules

MUST: production-ready, clear structure, follow all rules above
MUST NOT: add features not requested, introduce duplication, overcomplicate
