# Pattern: Repository & Data Ownership Pattern

## Context

Dùng khi dự án có user data, multi-tenant, hoặc cần authorization ở DB level.

## Pattern (from onlydict)

### Core Idea
Every database query is scoped to a validated user ID. Authorization happens at the repository layer, enforced by DB constraints.

### Implementation

```
API Route Handler
  → authenticate(request)         // Resolve user from cookie/bearer
  → UserRepository(userId)        // Scoped to this user
  → repo.getNotebooks()           // SQL: WHERE user_id = $userId
  → DB: composite FK (notebook_id, user_id)  // Cross-tenant impossible
```

### Layers of Defense

| Layer | What it does |
|-------|-------------|
| **1. Auth middleware** | Resolve user from session/token |
| **2. Repository constructor** | Bind validated userId |
| **3. SQL queries** | All include `WHERE user_id = $userId` |
| **4. DB constraints** | Composite FKs prevent cross-tenant references |
| **5. DB roles** | Runtime role has limited privileges |
| **6. Audit logs** | Privileged actions logged transactionally |

### Example SQL

```sql
-- Composite FK ensures notebook belongs to user
ALTER TABLE vocabulary_items
ADD CONSTRAINT fk_vocab_notebook_user
FOREIGN KEY (notebook_id, user_id)
REFERENCES notebooks(id, user_id);
```

### Key Benefits
- Cross-tenant data access is **structurally impossible** (not just logically prevented)
- SQL injection + auth bypass still can't access other users' data
- Simple to reason about — every query is user-scoped

## Anti-Patterns

- ❌ Check ownership in application code only (not in DB)
- ❌ Use admin/superuser role for runtime queries
- ❌ Trust client-submitted user IDs
- ❌ Share database connections across tenants without scoping

## Projects Using This

- **onlydict**: Full implementation with PostgreSQL
- Potential: Any future multi-user project

## Maturity

⭐⭐⭐⭐⭐ — Ready to extract as shared template

## References

- `assessments/2026-11-26_onlydict_assessment-v1.md` — Database section rated 8.5/10
- `knowledge-base/patterns/auth-flow.md` — Related auth patterns
