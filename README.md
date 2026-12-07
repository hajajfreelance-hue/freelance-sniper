# AI Freelance Sniper

An automated monitor for public freelance/project listings. It filters for small, one-off digital tasks that can be completed from the listing itself, uses Gemini Flash for strict eligibility and deliverable generation, and sends a proposal plus a ZIP package to Discord for human review.

## Operating rules

- Only accept a strict 10/10 task when all required inputs and acceptance criteria are already in the public listing.
- Reject jobs that require client files/data/credentials, account access, paid tools, deployment, live system access, meetings, follow-up clarification, ongoing employment, or unfinished templates.
- Generate the actual text-based deliverable files, README, and a QA checklist; attach them as a ZIP in Discord.
- The ZIP is statically validated for safe filenames, allowed extensions, size, obvious placeholders, Python syntax, and JSON syntax.
- Static validation is not proof that a generated program works. A human must run and inspect the package before sending it to a paying client. No proposal is sent and no bid is placed automatically.
- Gemini usage is capped at 5 calls per run and 20 calls per UTC day. Calls are tracked in `gemini_usage.json`, including manual test runs.
- Failed scoring, package generation, or Discord attachment keeps the listing eligible for retry.

## Sources

Mostaql, Khamsat, Nafezly, Reddit project communities, Hacker News, RemoteOK, We Work Remotely, and the public Himalayas RSS. General job feeds must explicitly indicate freelance/project work; full-time employment is filtered out. Source availability and access can change.

## Schedule

GitHub Actions wakes every 15 minutes throughout the day. Sources are polled at different intervals: Mostaql/Khamsat/Nafezly every 15 minutes, Reddit every 30 minutes, Hacker News/RemoteOK/We Work Remotely hourly, and Himalayas daily. This is polling, not instant notifications; source refresh rates and GitHub schedule delays affect discovery time.

## Required GitHub Actions secrets

- `GEMINI_API_KEY`
- `DISCORD_WEBHOOK_GOLD` and/or `DISCORD_WEBHOOK_NORMAL`

## Manual test

Use Actions → AI Freelance Sniper → Run workflow → keep `test_mode=true`. Test alerts are labeled [TEST] and do not consume job IDs, but Gemini API calls are still counted against the daily cap.

## Human handoff checklist

1. Open the original listing and confirm it is still available and its terms allow a proposal.
2. Review the generated proposal and ZIP contents.
3. Run the deliverable in a safe test environment and check the client's acceptance criteria.
4. Only then submit the proposal or send the final deliverable manually.

## Recovery diagnostics
Each run emits SOURCE_HEALTH and FILTER_DIAGNOSTICS JSON summaries. Local rejections are re-evaluated on future polls without Gemini cost; historical seen IDs are preserved because prior delivery and rejection cannot be distinguished safely. The seen ledger still records terminal AI rejections and confirmed deliveries. Source health describes observed fetch results, not guaranteed service availability. No live test is required for unit CI.
