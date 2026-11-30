# Pattern: Chrome/CDP Automation

## Context

Dùng khi cần automation browser — crawling, testing, bot.

## Approaches

### 1. Playwright (chromecontroller)
- Dùng Playwright Python cho browser automation
- Multi-profile management
- Headless + headed modes

### 2. Chrome CDP Direct (feedcontrolbot)
- Chrome DevTools Protocol trực tiếp
- Cookie/session management
- Media download pipelines

### 3. Chrome Extension Testing (language-extension, onlydict)
- Plasmo framework cho Chrome extension
- Shadow DOM isolation cho content scripts
- Chrome test profile cho manual testing

## Shared Chrome Profile Pattern

```bash
# Factory centralized profiles
shared/chrome-profiles/
├── default/      # Interactive use — đã login
├── testing/      # Clean for tests
└── automation/   # Headless for bots

# Project links via symlink
sf chrome use automation
```

## Rules

1. **Profiles are credentials** — never commit to git
2. **One profile, one purpose** — don't share between interactive and automated
3. **Headless profiles** — no GPU, no extensions unless needed
4. **Session rotation** — refresh tokens/cookies periodically
5. **Fingerprint awareness** — automation profiles may need fingerprint protection

## Projects Using This

- **chromecontroller**: Multi-profile management system
- **feedcontrolbot**: Social media crawling
- **language-extension**: Extension testing
- **onlydict**: Browser testing

## References

- `knowledge-base/lessons-learned/2026-11_chrome-profile-management.md`
