# Lesson: Next.js Performance — Chat Latency Optimization

**Date:** 2026-11
**Source projects:** onlydict
**Category:** Performance / Frontend

## Context

OnlyDict chat feature went through 7 optimization releases in 1 week (Nov 20-25, 2026), improving chat latency significantly.

## Evolution (from release manifest)

| Release | Focus | Approach |
|---------|-------|----------|
| chat-prompt-compact | Prompt size | Compact system prompts |
| chat-prompt-compact-v2 | Prompt refinement | Further trimming |
| chat-prompt-compact-v3 | Context efficiency | Smarter context selection |
| chat-prompt-compact-v4 | Final prompt | Optimal prompt template |
| chat-bilingual-perf | Bilingual mode | Optimize bilingual rendering |
| chat-latency-opt | First token | Reduce TTFT |
| chat-latency-opt-v2 | Stream | Better streaming pipeline |
| chat-payload-opt | Payload size | Smaller request payloads |
| chat-live-stream | Streaming | NDJSON live streaming |
| chat-translation-resilience | Error handling | Graceful translation failures |

## Key Learnings

### 1. Prompt Engineering = Performance
- Compact prompts reduce tokens → lower latency + cost
- Iterative optimization (v1→v4) is normal, not over-engineering

### 2. NDJSON Streaming
- Streaming responses significantly improve perceived latency
- Event contract: `{ type, data }` per line
- Client parses incrementally

### 3. Payload Optimization
- Send only necessary context (not full history)
- Trim attachments metadata
- Use learning context queries selectively

### 4. Resilience Patterns
- Translation failures should not break the whole chat
- Graceful degradation over hard errors
- Usage accounting should fail closed for quotas but not crash

## Impact
- 7 releases in 5 days — rapid iteration cycle
- Each release targeted a specific bottleneck
- Pattern: measure → identify bottleneck → fix narrowly → ship → repeat
