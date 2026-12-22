---
name: backend
description: Review hexagonal architecture, DDD and backend best practices conventions before writing or modifying PHP code.
allowed-tools: Read Glob Grep
---

Before writing or modifying backend code, read and apply the project conventions.

## Documentation to review

Read these convention files:

2. [Tactical DDD](../../../docs/backend/ddd.md)
3. [Backend Best Practices](../../../docs/backend/best-practices.md)

## Your task

Read the documentation above and then apply these conventions to the requested work. If the user passes arguments, use them as additional context: $ARGUMENTS

Always verify:
- The class is in the correct layer (Domain / Application / Infrastructure).
- Dependencies point inward (Domain never depends on Infrastructure).
- Entities validate their invariants.
- Value objects are immutable and readonly.
- Use cases are implemented as Messenger handlers (`#[AsMessageHandler]`) with a Query or Command message class.
- Handlers receive Query/Command messages and return DTOs, not entities.
- Repositories are interfaces in Domain, implementations in Infrastructure.
- `declare(strict_types=1)` is used in all files.
- Classes are `final` by default.
- Percentages are stored as floats in the `Percentage` value object.
- JSON persistence follows the format defined in best practices (one file per year in `data/yearly/`).
- Service wiring is configured in `config/services.yaml` (repository aliases and constructor arguments).
