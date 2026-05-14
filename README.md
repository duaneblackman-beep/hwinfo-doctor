# P3 — HWInfo Doctor

AI-assisted hardware diagnostic tool. Reads an HWInfo64 sensor log CSV and
produces a senior-engineer-style triage report using the Claude API.

The point: HWInfo dumps hundreds of sensors per machine. A junior engineer
scrolls past most of them. This tool digests the log, flags anomalies with
deterministic rules, then asks Claude to do the senior-level interpretation.

Same pattern as P2 Ticket Triage — structured input + LLM judgment.

---

## What it does

1. **Parses** the HWInfo CSV (handles `,` or `;` delimiters, multiple encodings)
2. **Categorizes** columns: CPU/GPU/drive/system temps, power, voltage, fan RPM,
   clocks, throttle flags, utilization, memory errors, drive health
3. **Computes** peak / average / min for each category
4. **Flags anomalies** with heuristic thresholds (e.g., CPU > 85°C = warn, > 95°C = crit;
   throttle events; fan-stopped-while-hot)
5. **Sends** the structured summary to Claude for plain-language triage
6. **Writes** a markdown report under `./output/` and prints a console summary

---

## How to generate the input log in HWInfo64

1. Open **HWInfo64** → choose **Sensors-only** at the startup dialog
2. In the Sensors window, click the **disk/log icon** in the toolbar (or right-click → `Logging`)
3. Pick a CSV destination. Logging interval of **1–2 seconds** is fine
4. Have the user run their typical workload for 5–15 minutes
   (or whatever workload reproduces the issue)
5. Stop logging — you'll get a CSV with one row per sample

---

## Install

```bash
cd C:\Users\panad\AIEngineer\projects\ai-automation-track\projects\p3-hwinfo-doctor
pip install -r requirements.txt
```

The script auto-loads `ANTHROPIC_API_KEY` from `C:\Users\panad\AIEngineer\.env`
(walks up from the script directory).

---

## Usage

### Basic
```bash
python hwinfo_doctor.py path/to/hwinfo-log.csv
```

### With user context (recommended — much better diagnoses)
```bash
python hwinfo_doctor.py path/to/hwinfo-log.csv \
  --user "User reports the laptop slows down and the fan gets loud during Teams calls"
```

### Skip the AI call (heuristics + raw summary only)
```bash
python hwinfo_doctor.py path/to/hwinfo-log.csv --no-ai
```

### Use a different model
```bash
python hwinfo_doctor.py path/to/hwinfo-log.csv --model claude-opus-4-7
```
Defaults to `claude-sonnet-4-6` — good balance of cost and reasoning depth for
this kind of structured analysis.

---

## Output

- **Console** — short triage summary so you can act on the spot
- **`./output/diagnosis-<logname>-<timestamp>.md`** — full markdown report with:
  - Session metadata
  - Detected anomalies (heuristic)
  - Claude's diagnosis (Summary / Findings / Root Cause / Recommended Actions / What to Capture Next)
  - The raw structured summary that was sent to Claude (for auditing)

---

## Interview talking point

> *"I built a Python tool that reads HWInfo sensor logs and uses Claude to
> triage hardware issues — same pattern as my ticket-triage system applied to
> time-series sensor data. The heuristic layer flags the obvious anomalies
> deterministically; the LLM layer does the senior-engineer interpretation that
> a junior would miss. Cost per diagnosis is under a cent."*

---

## What's deliberately simple

- **No live monitoring** — uses logged CSV, not HWInfo Pro Shared Memory
- **No GUI** — CLI only; meant to slot into a triage workflow, not replace HWInfo
- **No streaming** — single API call, full response. Fine for log analysis.
- **No DB** — reports are just markdown files on disk

If any of these become limitations in practice, they're each a v2 upgrade.
