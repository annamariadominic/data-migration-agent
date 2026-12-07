# 0015. Batch registration and synthetic fixtures

Accepted · 2026-12-07

**Decision.** Uploads are copied; picked files are referenced and fully hashed at registration (size+mtime later, full re-hash by flag). Registration is idempotent. Two committed synthetic fixtures (Yelp-like with a planted-case sidecar; generic nested). The Yelp sample is a seeded reservoir sample in `data_dir`.

**Why.** Immutability without copying multi-GB files; dataset-agnostic tested from day one.
