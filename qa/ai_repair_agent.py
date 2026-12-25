"""Phase 8 & 10 Autonomous AI Repair Agent (runs in GitHub Actions on qa branch only)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import py_compile
import re
import subprocess
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)

sys.path.insert(0, str(REPO_ROOT / "qa"))
from check_approval_policy import verify_against_baseline  # noqa: E402

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-2.5-flash-lite"]
MAX_ATTEMPTS = 3


def _candidate_models() -> list[str]:
    env_model = (os.getenv("AI_REPAIR_MODEL") or "").strip()
    if env_model:
        return [env_model] + [m for m in DEFAULT_MODELS if m != env_model]
    return list(DEFAULT_MODELS)


def _sanitize(text: str) -> str:
    cleaned = str(text or "")
    cleaned = re.sub(r"AIza[0-9A-Za-z_\-]{8,}", "[REDACTED_GEMINI_KEY]", cleaned)
    cleaned = re.sub(r"sk-[0-9A-Za-z_\-]{8,}", "[REDACTED_API_KEY]", cleaned)
    cleaned = re.sub(r"(?i)Bearer\s+[0-9A-Za-z._\-]{10,}", "Bearer [REDACTED]", cleaned)
    return cleaned


def _run_pytest() -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-v", "--tb=short"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr)[-8000:]


def _extract_relevant_snippets(pytest_log: str) -> str:
    line_nums = [int(m) for m in re.findall(r"(?:Nebula_manager|bot)\.py:(\d+)", pytest_log)]
    lines = BOT_PY.read_text(encoding="utf-8").splitlines()
    if not line_nums:
        return "\n".join(f"{i+1}: {l}" for i, l in enumerate(lines[:120]))
    chunks = []
    for ln in line_nums[:4]:
        start = max(0, ln - 40)
        end = min(len(lines), ln + 40)
        chunks.append(f"--- Nebula_manager.py lines {start+1}-{end} ---\n" + "\n".join(f"{i+1}: {lines[i]}" for i in range(start, end)))
    return "\n\n".join(chunks)


def check_gemini_api_connectivity() -> int:
    """Safely verify Nebula_manager.py's Gemini config & GEMINI_API_KEY without modifying Nebula_manager.py or printing secrets."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    bot_text = BOT_PY.read_text(encoding="utf-8")
    m_model = re.search(r'^PREFERRED_GEMINI_MODEL\s*=\s*"([^"]+)"', bot_text, flags=re.M)
    m_url = re.search(r'^GEMINI_OPENAI_BASE_URL\s*=\s*"([^"]+)"', bot_text, flags=re.M)
    bot_model = m_model.group(1) if m_model else _candidate_models()[0]
    bot_base_url = m_url.group(1) if m_url else GEMINI_BASE_URL
    models = [bot_model] + [m for m in _candidate_models() if m != bot_model]
    if not api_key:
        msg = "GEMINI_API_KEY secret is missing or empty."
        (REPORT_DIR / "gemini_api_check.md").write_text(
            f"# Gemini API Check\n\n- **Status:** failed\n- **Reason:** {msg}\n",
            encoding="utf-8",
        )
        print(msg)
        return 1

    from openai import APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError, NotFoundError, OpenAI, RateLimitError

    client = OpenAI(api_key=api_key, base_url=bot_base_url)
    list_status = "ok"
    try:
        listed = client.models.list(timeout=15.0)
        listed_count = len(getattr(listed, "data", listed) or [])
        list_status = f"ok ({listed_count} models)"
    except Exception as exc:
        list_status = _sanitize(f"{type(exc).__name__}: {exc}")[:120]

    last_err = ""
    for model in models:
        started = time.perf_counter()
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply with exactly: OK"}],
                max_tokens=16,
                temperature=0.0,
                timeout=20.0,
            )
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            reply = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            (REPORT_DIR / "gemini_api_check.md").write_text(
                f"# Gemini API Check\n\n- **Status:** passed\n- **Bot Model Config:** `{bot_model}`\n- **Bot Base URL:** `{bot_base_url}`\n- **Models List:** `{list_status}`\n- **Model Used:** `{model}`\n- **Latency:** `{elapsed_ms} ms`\n- **Response Preview:** `{_sanitize(reply[:40])}`\n",
                encoding="utf-8",
            )
            print(f"GEMINI_API_CHECK_OK bot_model={bot_model} model={model} list={list_status} latency_ms={elapsed_ms}")
            return 0
        except NotFoundError as exc:
            last_err = _sanitize(f"{type(exc).__name__} ({model}): {exc}")[:240]
            continue
        except (APITimeoutError, AuthenticationError, RateLimitError, APIStatusError, APIConnectionError, Exception) as exc:
            last_err = _sanitize(f"{type(exc).__name__} ({model}): {exc}")[:240]
            break

    (REPORT_DIR / "gemini_api_check.md").write_text(
        f"# Gemini API Check\n\n- **Status:** failed\n- **Models Tried:** `{', '.join(models)}`\n- **Error:** `{last_err}`\n",
        encoding="utf-8",
    )
    print(f"GEMINI_API_CHECK_FAILED: {last_err}")
    return 1


def run_repair() -> int:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        msg = "GEMINI_API_KEY secret is not configured in GitHub Actions Secrets."
        (REPORT_DIR / "repair_report.md").write_text(f"# AI Repair Report\n\n- **Status:** skipped\n- **Reason:** {msg}\n", encoding="utf-8")
        print(msg)
        return 1

    from openai import APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError, NotFoundError, OpenAI, RateLimitError

    model = _candidate_models()[0]
    client = OpenAI(api_key=api_key, base_url=GEMINI_BASE_URL)
    original_bot = BOT_PY.read_text(encoding="utf-8")
    tried_hashes: set[str] = set()
    attempts_log: list[dict] = []

    for attempt in range(1, MAX_ATTEMPTS + 1):
        rc, log_tail = _run_pytest()
        if rc == 0:
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Report\n\n- **Status:** repaired\n- **Attempts:** {attempt - 1}\n- **Approval Policy:** PASSED\n",
                encoding="utf-8",
            )
            return 0

        snippets = _extract_relevant_snippets(log_tail)
        prompt = (
            "You are Nebula Manager's strict QA repair agent.\n"
            "Analyze the pytest failure and propose a minimal bug fix in Nebula_manager.py.\n"
            "STRICT RULES:\n"
            "1. NEVER add, remove, rename commands, aliases, parameters, or change permissions/schemas.\n"
            "2. If fixing requires changing intended behavior or is unclear, return status='needs_approval' or 'unclear'.\n"
            "3. Return ONLY valid JSON with keys: status ('fix'|'needs_approval'|'unclear'), reason, target, replacement.\n\n"
            f"PYTEST OUTPUT:\n{log_tail[-4000:]}\n\n"
            f"RELEVANT CODE:\n{snippets}\n"
        )
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=1500,
                timeout=30.0,
            )
        except (APITimeoutError, AuthenticationError, RateLimitError, APIStatusError, APIConnectionError, Exception) as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")[:240]
            attempts_log.append({"attempt": attempt, "outcome": f"api_error: {err}"})
            if isinstance(exc, AuthenticationError):
                break
            continue

        raw = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S)
        try:
            proposal = json.loads(raw)
        except json.JSONDecodeError as exc:
            attempts_log.append({"attempt": attempt, "outcome": f"invalid_json: {exc}"})
            continue

        status = proposal.get("status", "unclear")
        if status != "fix":
            BOT_PY.write_text(original_bot, encoding="utf-8")
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Stopped\n\n- **Status:** {status}\n- **Reason:** {_sanitize(proposal.get('reason', ''))}\n",
                encoding="utf-8",
            )
            return 1

        target = proposal.get("target", "")
        replacement = proposal.get("replacement", "")
        patch_hash = hashlib.sha256(f"{target}\n=>\n{replacement}".encode("utf-8")).hexdigest()
        if not target or target not in original_bot or patch_hash in tried_hashes:
            attempts_log.append({"attempt": attempt, "outcome": "target_not_found_or_duplicate_patch"})
            continue
        tried_hashes.add(patch_hash)

        patched = original_bot.replace(target, replacement, 1)
        BOT_PY.write_text(patched, encoding="utf-8")

        try:
            py_compile.compile(str(BOT_PY), doraise=True)
        except py_compile.PyCompileError as exc:
            BOT_PY.write_text(original_bot, encoding="utf-8")
            attempts_log.append({"attempt": attempt, "outcome": f"syntax_error: {exc}"})
            continue

        violations = verify_against_baseline()
        if violations:
            BOT_PY.write_text(original_bot, encoding="utf-8")
            (REPORT_DIR / "repair_report.md").write_text(
                "# AI Repair Blocked by Approval Policy\n\n" + "\n".join(f"- {v}" for v in violations),
                encoding="utf-8",
            )
            return 1

        rc_after, _ = _run_pytest()
        if rc_after == 0:
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Succeeded\n\n- **Attempt:** {attempt}\n- **Reason:** {_sanitize(proposal.get('reason', ''))}\n- **Approval Policy:** PASSED\n",
                encoding="utf-8",
            )
            return 0

        BOT_PY.write_text(original_bot, encoding="utf-8")
        attempts_log.append({"attempt": attempt, "outcome": "pytest_still_failing"})

    BOT_PY.write_text(original_bot, encoding="utf-8")
    (REPORT_DIR / "repair_report.md").write_text(
        f"# AI Repair Failed After {MAX_ATTEMPTS} Attempts\n\n```json\n{json.dumps(attempts_log, indent=2)}\n```\n",
        encoding="utf-8",
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-api", action="store_true", help="Verify Gemini API connectivity without modifying Nebula_manager.py")
    args = parser.parse_args()
    if args.check_api:
        return check_gemini_api_connectivity()
    return run_repair()


if __name__ == "__main__":
    sys.exit(main())
