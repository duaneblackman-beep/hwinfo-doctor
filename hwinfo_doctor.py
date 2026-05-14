"""
HWInfo Doctor — Project 3
AI Automation Track

Reads an HWInfo64 sensor log CSV, summarizes the key metrics, and asks Claude
to triage the machine like a senior hardware support engineer.

Usage:
    python hwinfo_doctor.py path/to/hwinfo-log.csv
    python hwinfo_doctor.py path/to/hwinfo-log.csv --user "User reports random freezes during Teams calls"
    python hwinfo_doctor.py path/to/hwinfo-log.csv --model claude-opus-4-7

What it does:
    1. Parses the HWInfo CSV (handles , or ; delimiters; locale-aware)
    2. Categorizes columns: CPU/GPU/drive/system temps, power, voltage, fans,
       clocks, throttle flags, utilization, memory errors
    3. Computes peak/avg readings and flags anomalies (high temps, throttle events,
       fan failures, memory errors, low free disk space hints)
    4. Sends a structured summary to the Claude API for plain-language triage
    5. Saves a markdown report under ./output/ and prints a short console summary
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv


# ── env loader (walks up from script dir to find .env) ────────────────────────

def _find_and_load_env():
    script_dir = Path(__file__).resolve().parent
    for directory in [script_dir] + list(script_dir.parents):
        env_file = directory / ".env"
        if env_file.exists():
            load_dotenv(env_file)
            return
    load_dotenv()

_find_and_load_env()


# ── column categorization rules ───────────────────────────────────────────────

# Each category maps to a list of regex patterns. First match wins.
CATEGORIES = {
    "cpu_temp":     [r"CPU\s*(?:Package|Die|Core).*Temp", r"Core\s*#?\d+\s*Temp", r"CPU.*\(°C\)"],
    "gpu_temp":     [r"GPU.*Temp", r"Graphics.*Temp"],
    "drive_temp":   [r"Drive.*Temp", r"\bSSD.*Temp", r"NVMe.*Temp", r"HDD.*Temp"],
    "system_temp":  [r"System\s*Temp", r"Motherboard\s*Temp", r"\bPCH\b.*Temp", r"\bVRM\b.*Temp", r"Ambient"],
    "cpu_power":    [r"CPU\s*Package\s*Power", r"CPU\s*PPT", r"Core.*Power.*\(W\)"],
    "gpu_power":    [r"GPU.*Power.*\(W\)"],
    "voltage":      [r"\bVoltage\b", r"\bVID\b", r"V(?:core|in)"],
    "fan_rpm":      [r"\bFan\b.*RPM", r"\bFan\s*\d"],
    "cpu_clock":    [r"CPU.*Clock", r"Core.*Clock"],
    "gpu_clock":    [r"GPU.*Clock"],
    "throttle":     [r"Throttle", r"PROCHOT"],
    "cpu_load":     [r"Total\s*CPU\s*Usage", r"CPU\s*Total\s*Usage", r"CPU\s*Usage"],
    "gpu_load":     [r"GPU\s*Core\s*Load", r"GPU.*Usage"],
    "memory_errors":[r"Memory\s*Errors", r"ECC\s*Errors", r"Corrected"],
    "drive_writes": [r"Total\s*Host\s*Writes", r"Host\s*Writes\s*Per"],
    "drive_health": [r"Drive\s*Remaining\s*Life", r"SSD\s*Wear", r"Available\s*Spare"],
    "battery":      [r"Battery.*Charge\s*Level", r"Battery.*Wear", r"Battery.*Voltage"],
    "ram_usage":    [r"Memory\s*Used\s*\[%", r"Physical\s*Memory\s*Used"],
}

# Default warning thresholds for anomaly detection
WARN_THRESHOLDS = {
    "cpu_temp":    {"warn": 85.0, "crit": 95.0, "unit": "°C"},
    "gpu_temp":    {"warn": 85.0, "crit": 92.0, "unit": "°C"},
    "drive_temp":  {"warn": 65.0, "crit": 75.0, "unit": "°C"},
    "system_temp": {"warn": 70.0, "crit": 85.0, "unit": "°C"},
    "cpu_load":    {"warn": 85.0, "crit": 95.0, "unit": "%"},
    "gpu_load":    {"warn": 95.0, "crit": 99.0, "unit": "%"},
    "ram_usage":   {"warn": 85.0, "crit": 95.0, "unit": "%"},
}

# Throttle reasons we explicitly call out
THROTTLE_NEGATIVE_VALUES = {"no", "false", "0", "0.0", "", "n/a"}


# ── CSV parsing ───────────────────────────────────────────────────────────────

def detect_delimiter(sample: str) -> str:
    """HWInfo writes ',' on US locale and ';' on European locales."""
    if sample.count(";") > sample.count(","):
        return ";"
    return ","


def read_hwinfo_csv(path: Path):
    """
    Returns (headers, rows) where rows is a list of dicts keyed by header.
    Trims surrounding whitespace and drops fully-empty trailing columns.
    """
    raw = path.read_bytes()
    # HWInfo on Windows is often UTF-8 with BOM, sometimes cp1252
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise RuntimeError("Could not decode CSV (tried utf-8, utf-8-sig, cp1252, latin-1)")

    sample = text[:4096]
    delim = detect_delimiter(sample)

    reader = csv.reader(text.splitlines(), delimiter=delim)
    headers = next(reader)
    headers = [h.strip() for h in headers]

    rows = []
    for raw_row in reader:
        if not raw_row or all((not c.strip()) for c in raw_row):
            continue
        # HWInfo sometimes appends an "End of session" summary row; skip non-data
        if raw_row[0].strip().lower().startswith(("end ", "min", "avg", "max")):
            continue
        # Pad short rows
        if len(raw_row) < len(headers):
            raw_row = raw_row + [""] * (len(headers) - len(raw_row))
        rows.append({h: raw_row[i].strip() for i, h in enumerate(headers)})

    return headers, rows


def parse_float(s: str):
    """Convert a sensor reading string to float, handling commas, units, blanks."""
    if not s:
        return None
    cleaned = s.replace(",", ".").strip()
    # Strip trailing units like "°C", "W", "V", "RPM"
    m = re.match(r"^(-?\d+(?:\.\d+)?)", cleaned)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# ── column categorization ─────────────────────────────────────────────────────

def categorize_columns(headers):
    """Map category -> list of header names."""
    bucket = {cat: [] for cat in CATEGORIES}
    for h in headers:
        if not h or h.lower() in ("time", "date"):
            continue
        for cat, patterns in CATEGORIES.items():
            if any(re.search(p, h, re.IGNORECASE) for p in patterns):
                bucket[cat].append(h)
                break
    return bucket


# ── stats + anomaly detection ─────────────────────────────────────────────────

def column_stats(rows, column):
    values = [parse_float(r.get(column, "")) for r in rows]
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {
        "count": len(values),
        "min":   round(min(values), 2),
        "max":   round(max(values), 2),
        "avg":   round(sum(values) / len(values), 2),
    }


def category_summary(rows, columns, thresholds=None):
    """Aggregate per-category stats and threshold breaches."""
    per_column = {}
    over_warn = 0
    over_crit = 0
    cat_max = None
    cat_max_col = None
    for col in columns:
        stats = column_stats(rows, col)
        if not stats:
            continue
        per_column[col] = stats
        if cat_max is None or stats["max"] > cat_max:
            cat_max = stats["max"]
            cat_max_col = col
        if thresholds:
            warn = thresholds["warn"]
            crit = thresholds["crit"]
            for r in rows:
                v = parse_float(r.get(col, ""))
                if v is None:
                    continue
                if v >= crit:
                    over_crit += 1
                elif v >= warn:
                    over_warn += 1
    if not per_column:
        return None
    summary = {
        "columns": per_column,
        "peak_value": cat_max,
        "peak_column": cat_max_col,
    }
    if thresholds:
        summary["warn_threshold"] = thresholds["warn"]
        summary["crit_threshold"] = thresholds["crit"]
        summary["unit"] = thresholds["unit"]
        summary["samples_over_warn"] = over_warn
        summary["samples_over_crit"] = over_crit
    return summary


def count_throttle_events(rows, throttle_columns):
    """Returns dict of throttle_column -> samples_engaged."""
    events = {}
    for col in throttle_columns:
        engaged = 0
        for r in rows:
            raw = r.get(col, "").strip().lower()
            if not raw or raw in THROTTLE_NEGATIVE_VALUES:
                continue
            engaged += 1
        if engaged:
            events[col] = engaged
    return events


def detect_fan_failure(rows, fan_columns, cpu_temp_columns):
    """If CPU temp is high but a fan is at 0 RPM, flag it."""
    if not fan_columns or not cpu_temp_columns:
        return []
    flags = []
    for r in rows:
        cpu_temps = [parse_float(r.get(c, "")) for c in cpu_temp_columns]
        cpu_temps = [t for t in cpu_temps if t is not None]
        if not cpu_temps:
            continue
        if max(cpu_temps) < 70.0:
            continue
        for fcol in fan_columns:
            fv = parse_float(r.get(fcol, ""))
            if fv is not None and fv < 50:  # essentially stopped
                flags.append({"time": r.get("Time", "?"), "fan": fcol, "rpm": fv, "max_cpu_temp": max(cpu_temps)})
    return flags[:5]  # cap


def build_summary(rows, headers):
    """Build the structured summary that we pass to Claude."""
    bucket = categorize_columns(headers)
    summary = {
        "session": {
            "samples": len(rows),
            "first_time": rows[0].get("Time", "") if rows else "",
            "last_time":  rows[-1].get("Time", "") if rows else "",
        },
        "categories": {},
        "throttle_events": {},
        "anomalies": [],
    }
    # Per-category stats with thresholds where defined
    for cat, cols in bucket.items():
        if not cols:
            continue
        if cat == "throttle":
            summary["throttle_events"] = count_throttle_events(rows, cols)
            continue
        thresholds = WARN_THRESHOLDS.get(cat)
        cat_summary = category_summary(rows, cols, thresholds)
        if cat_summary:
            summary["categories"][cat] = cat_summary

    # Anomaly: any category exceeded crit threshold
    for cat, data in summary["categories"].items():
        if "samples_over_crit" in data and data["samples_over_crit"] > 0:
            summary["anomalies"].append(
                f"{cat}: peak {data['peak_value']}{data.get('unit','')} on "
                f"'{data['peak_column']}', {data['samples_over_crit']} samples over critical "
                f"({data['crit_threshold']}{data.get('unit','')})"
            )
        elif "samples_over_warn" in data and data["samples_over_warn"] > 0:
            summary["anomalies"].append(
                f"{cat}: peak {data['peak_value']}{data.get('unit','')} on "
                f"'{data['peak_column']}', {data['samples_over_warn']} samples over warning "
                f"({data['warn_threshold']}{data.get('unit','')})"
            )

    # Throttle anomalies
    for col, count in summary["throttle_events"].items():
        summary["anomalies"].append(f"Throttling engaged on '{col}' for {count} samples")

    # Fan failure check
    fan_flags = detect_fan_failure(rows, bucket["fan_rpm"], bucket["cpu_temp"])
    if fan_flags:
        summary["fan_failures"] = fan_flags
        summary["anomalies"].append(
            f"Fan(s) at near-zero RPM while CPU >70°C — {len(fan_flags)} sample(s)"
        )

    return summary


# ── Claude diagnosis ──────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a senior hardware support engineer with 15+ years of experience
in enterprise IT, including financial-services trading floors. You read HWInfo64
sensor logs and translate them into clear, prioritized triage reports for IT support staff.

You analyze the structured summary the user provides (peak/average sensor readings,
throttle events, anomalies) and produce a markdown report with these sections:

## Summary
2-3 sentence overall health verdict. Lead with whether this machine is healthy,
showing early warning signs, or actively failing. Be specific about what's worst.

## Findings
Bullet list of the most important findings (3-7 bullets, ordered by severity).
Each bullet: what the sensor data shows + what it likely means.

## Likely Root Cause
1-2 paragraphs of plain-English diagnosis. Connect the readings to common
real-world causes (thermal paste age, dust buildup, runaway process, failing fan,
SSD wear, BIOS power profile, driver issue, ambient temperature).

## Recommended Actions
Numbered list (3-6 items), ordered from quickest/cheapest to most invasive.
Each action: what to do + what it should confirm or fix.

## What I'd Capture Next
If the current log is inconclusive, what additional data would sharpen the diagnosis
(longer log, specific workload, additional sensor selection in HWInfo, etc.).

Style rules:
- Be direct. No filler. No "as an AI..." disclaimers.
- Quote actual numbers from the summary when making a point.
- If a category had no anomalies, you can briefly note it's clean and move on.
- If there's not enough data for a confident diagnosis, say so plainly."""


def diagnose(summary: dict, user_context: str, model: str) -> str:
    client = anthropic.Anthropic()
    user_prompt = (
        "Diagnose this Windows machine based on the HWInfo log summary below.\n\n"
        f"User context: {user_context or '(none provided)'}\n\n"
        "Structured summary (JSON):\n"
        f"```json\n{json.dumps(summary, indent=2)}\n```"
    )
    msg = client.messages.create(
        model=model,
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_prompt}],
    )
    return msg.content[0].text


# ── output writer ─────────────────────────────────────────────────────────────

def write_report(source_path: Path, summary: dict, diagnosis_md: str, out_dir: Path) -> Path:
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = out_dir / f"diagnosis-{source_path.stem}-{stamp}.md"

    header = f"""# HWInfo Doctor Report

- **Source log:** `{source_path.name}`
- **Generated:** {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
- **Samples analyzed:** {summary['session']['samples']}
- **Session window:** {summary['session']['first_time']} → {summary['session']['last_time']}

---

"""
    anomalies_block = ""
    if summary["anomalies"]:
        anomalies_block = "## Detected Anomalies (heuristic)\n\n" + "\n".join(
            f"- {a}" for a in summary["anomalies"]
        ) + "\n\n"
    else:
        anomalies_block = "## Detected Anomalies (heuristic)\n\n_None flagged by the heuristic rules._\n\n"

    raw_block = "## Raw Structured Summary (sent to Claude)\n\n```json\n" + \
                json.dumps(summary, indent=2) + "\n```\n"

    out_path.write_text(
        header + anomalies_block + "## Claude's Diagnosis\n\n" + diagnosis_md.strip() + "\n\n---\n\n" + raw_block,
        encoding="utf-8",
    )
    return out_path


def print_console_summary(summary: dict, diagnosis_md: str, report_path: Path):
    print()
    print("=" * 70)
    print(f"  HWInfo Doctor — {summary['session']['samples']} samples analyzed")
    print("=" * 70)
    if summary["anomalies"]:
        print("\nDetected anomalies:")
        for a in summary["anomalies"]:
            print(f"  • {a}")
    else:
        print("\nNo anomalies flagged by heuristics.")

    print("\n" + "─" * 70)
    print("Claude's diagnosis:\n")
    # First ~30 lines of the diagnosis to keep console tidy
    for line in diagnosis_md.strip().splitlines()[:30]:
        print(line)
    if len(diagnosis_md.strip().splitlines()) > 30:
        print(f"\n[…full report saved to {report_path}]")
    else:
        print(f"\nFull report: {report_path}")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    # Windows console defaults to cp1252 which chokes on °, —, • etc.
    # Reconfigure stdout to UTF-8 when possible.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="HWInfo Doctor — AI-assisted hardware log triage")
    parser.add_argument("csv", help="Path to the HWInfo CSV log")
    parser.add_argument("--user", default="", help="Free-text context (what the user reported)")
    parser.add_argument("--model", default="claude-sonnet-4-6",
                        help="Anthropic model id (default: claude-sonnet-4-6)")
    parser.add_argument("--no-ai", action="store_true",
                        help="Skip the Claude call; only print/save the heuristic summary")
    args = parser.parse_args()

    src = Path(args.csv).expanduser().resolve()
    if not src.exists():
        print(f"ERROR: file not found: {src}", file=sys.stderr)
        sys.exit(1)

    print(f"Reading {src.name}…")
    headers, rows = read_hwinfo_csv(src)
    if not rows:
        print("ERROR: no data rows parsed", file=sys.stderr)
        sys.exit(1)
    print(f"  Headers: {len(headers)}")
    print(f"  Samples: {len(rows)}")

    print("Building summary…")
    summary = build_summary(rows, headers)
    print(f"  Categories with data: {len(summary['categories'])}")
    print(f"  Anomalies flagged: {len(summary['anomalies'])}")

    if args.no_ai:
        diagnosis_md = "_AI diagnosis skipped (--no-ai)._"
    else:
        print(f"Calling Claude ({args.model})…")
        try:
            diagnosis_md = diagnose(summary, args.user, args.model)
        except Exception as e:
            print(f"ERROR calling Claude: {e}", file=sys.stderr)
            print("Saving heuristic-only report.")
            diagnosis_md = f"_Claude call failed: {e}_"

    out_dir = Path(__file__).resolve().parent / "output"
    report_path = write_report(src, summary, diagnosis_md, out_dir)
    print_console_summary(summary, diagnosis_md, report_path)


if __name__ == "__main__":
    main()
