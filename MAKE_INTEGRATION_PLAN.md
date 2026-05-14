# Make.com Integration Plan
## HWInfo Doctor → Self-Service L1 Workflow

**Status:** Not yet built. This doc captures the design so we can ship later in a focused session.

---

## The user story

> An L1 account manager or junior engineer suspects a hardware issue on a user's laptop.
> They have the user run HWInfo for 10 minutes, send them the CSV, and they want a
> diagnosis without escalating to me. They drop the CSV into a Slack channel (or email),
> and a triage report comes back within 60 seconds.

Goal: **remove me from the loop for routine triage**, while still applying the same
deterministic heuristics + AI judgment the local script uses.

---

## Two implementation paths

### Path A — Make-native (quick, no infrastructure)
**Time to build:** ~1 hour
**Reliability:** Medium — depends on Make's text/aggregator modules handling large CSVs
**Cost per run:** Pennies (Claude API call only)

```
[Trigger: Email or Slack with CSV attachment]
     ↓
[Get File → parse as CSV]
     ↓
[Tools → Aggregator: compute basic stats (max temps, throttle count)]
     ↓
[Claude HTTP module: send aggregated summary + system prompt]
     ↓
[Reply: email/Slack with the markdown report]
```

**Trade-off:** Loses the regex-based column categorization the Python script does.
Make's aggregator is fine for "max of column X" but clunky for "find every column
matching `CPU.*Temp` regex." Workaround: send the whole CSV header + a few sample
rows to Claude with a "categorize these columns" pre-step.

**When to use this path:** If MVP-validation of the workflow is the priority and
you want feedback from L1 staff before investing in real infrastructure.

---

### Path B — Vercel-hosted Python (production-grade, matches local script)
**Time to build:** ~3 hours
**Reliability:** High — identical logic to the local script
**Cost per run:** Pennies (Vercel function invocation + Claude API call)

```
[Trigger: Email/Slack with CSV attachment]
     ↓
[Get File → base64 the CSV]
     ↓
[HTTP POST to Vercel function /api/diagnose]
     │   body: { csv: <base64>, user_context: "Teams call slowness" }
     │   Vercel function runs hwinfo_doctor.py logic, returns markdown
     ↓
[Reply with the returned markdown]
```

**What needs to ship:**
1. Wrap `hwinfo_doctor.py` core (`read_hwinfo_csv`, `build_summary`, `diagnose`)
   into a Vercel function under `api/diagnose.py`
2. New repo `hwinfo-doctor-web` (or add `/api` folder to the existing repo)
3. Set `ANTHROPIC_API_KEY` as a Vercel env var
4. Wire the Make.com scenario as above

**When to use this path:** Once the Make-native MVP proves the workflow has demand,
or if you want this to be a portfolio piece showing serverless + AI + Make orchestration
(same pattern as RFE Decoder and ClauseCheck).

---

## Recommendation: Build Path A first

Three reasons:
1. **Validates the workflow** before infrastructure investment — if L1 staff don't
   actually use it, sunk cost is 1 hour, not 3
2. **Gives Claude more leeway to interpret** — sending the structured summary
   plus raw column headers lets the model figure out what matters per machine,
   which is more flexible than the Python regex bucket
3. **Falls back cleanly to Path B** — once Path A is in production and you're
   feeling its limits, the Vercel wrapper is a natural next step

---

## Make.com scenario details (Path A)

### Trigger options (pick one)
- **Email** — Make.com watches an inbox like `hwinfo-triage@yourdomain.com`,
  fires on new mail with .csv attachment
- **Slack** — Make.com watches a channel like `#hwinfo-triage`, fires on
  file_shared event with a .csv
- **Webhook** — Custom Make webhook URL; L1 uploads via a tiny HTML form
  (Vercel can host the form too)

### Module 1: Parse CSV
Use Make's **CSV → Parse CSV** module. Auto-detect delimiter; first row as headers.

### Module 2: Aggregate stats (Tools → Aggregator)
For each row, extract:
- Max value across every column whose name matches "Temp"
- Max value across every column whose name matches "Power"
- Count of rows where any column matching "Throttle|PROCHOT" != "No" / != "0"
- Min fan RPM while max temp > 70

Output: a small JSON blob, e.g.,
```json
{
  "samples": 600,
  "duration_minutes": 10,
  "peak_cpu_temp": 96.9,
  "peak_gpu_temp": 91.5,
  "throttle_samples": 7,
  "min_fan_rpm_while_hot": 0
}
```

### Module 3: Build prompt
A Make text module that constructs the system + user prompts.

System prompt is identical to the one in `hwinfo_doctor.py`:
> *"You are a senior hardware support engineer..."*

User prompt:
```
User context: {{1.user_context}}

Aggregated stats from HWInfo log:
{{2.json_blob}}

Sample of raw CSV (first 20 rows):
{{1.csv_first_20_rows}}

Diagnose the machine following the format in the system prompt.
```

### Module 4: Claude API HTTP call
- URL: `https://api.anthropic.com/v1/messages`
- Method: POST
- Headers:
  - `x-api-key`: `{{ANTHROPIC_API_KEY}}` (Make.com Data Store, never hardcoded)
  - `anthropic-version`: `2023-06-01`
  - `content-type`: `application/json`
- Body:
```json
{
  "model": "claude-sonnet-4-6",
  "max_tokens": 2000,
  "system": "{{system_prompt}}",
  "messages": [{"role": "user", "content": "{{user_prompt}}"}]
}
```

⚠️ **Lesson from prior builds:** Make.com HTTP + Claude API — use **Data Structure**,
not a raw JSON string in the body. The JSON-string approach hits escaping issues with
multi-line prompts.

### Module 5: Reply
- Email back to sender with the markdown response in the body
- OR Slack thread reply with the markdown
- OR ServiceNow ticket update via the SN module

---

## What this unlocks

Once Path A is shipped, you get a **self-service triage workflow** that:
- Cuts your inbox load for L1-class hardware triage
- Gives L1 staff a reusable second opinion without bothering you
- Builds a training corpus over time — every triage report saved to Airtable
  becomes a labeled training example for future fine-tuning

And it's a clean interview talking point:
> *"I shipped a Make.com workflow that lets L1 engineers email an HWInfo log
> and get an AI-generated diagnosis back in 60 seconds — built on the same
> Python triage logic, just exposed through a no-code workflow so I'm not the
> bottleneck."*

---

## When to revisit this doc

- After 1 week of using the local CLI version daily
- After at least one L1 person asks you to help triage a hardware issue
  (validates demand)
- Before the next major HRT/Soros-style interview where Make.com would be
  worth a talking point

---

## Open questions to resolve when building

1. **CSV size limit on Make.com** — large logs (>5MB) may need chunking or
   pre-truncation. Check Make's limits before committing to a parse-in-Make approach.
2. **Multiple machines per ticket** — do we ever get logs from 2+ machines in one
   request? If yes, the prompt and response format need to handle batch.
3. **PII / data sensitivity** — HWInfo logs include hostname, BIOS serial, user
   workload. Confirm what's OK to send through Claude API in your environment.
4. **Auth on the trigger** — if email, anyone can email the inbox. Restrict by
   sender domain or signed token.
