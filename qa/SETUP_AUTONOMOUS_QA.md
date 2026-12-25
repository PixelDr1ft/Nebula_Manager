# Nebula Manager — Autonomous GitHub QA & AI Repair Setup

## 1. Branch & Safety Model
- **`main`:** Protected working branch. Never modified automatically by the AI repair workflow.
- **`qa`:** Autonomous QA & repair branch. All automated QA runs, repair commits (`[ai-repair]`), and artifacts happen here while your PC is closed.
- **Strict Command Approval Policy (`qa/check_approval_policy.py`):** Compares `Nebula_manager.py` against `qa/baseline_inventory.json` (236 command entries, aliases, params, permissions, 69 SQLite tables). Any unapproved command or schema modification immediately fails CI and blocks AI repair commits.

## 2. Configure GitHub Actions Secrets
In GitHub -> **PixelDr1ft/Nebula-Manager-test** -> **Settings -> Secrets and variables -> Actions -> New repository secret**:

1. **`GEMINI_API_KEY`** *(Required for Phase 10 AI Repair)*: Your Google Gemini API key. Never paste into code or commits.
2. **`DISCORD_TEST_TOKEN`** *(Optional, for live Phase 6 test-server integration)*: Dedicated test bot token (**never** your production bot token).
3. **`DISCORD_TEST_GUILD_ID`** *(Optional)*: Dedicated private Discord QA server ID with test roles, test channels, and test ticket categories.

## 3. Workflow Behavior
1. Push any bot update to `qa` (or `main` to run QA checks).
2. **Nebula QA** (`.github/workflows/nebula-qa.yml`) validates syntax, runs `qa/check_approval_policy.py`, executes `pytest`, generates `qa_reports/qa_report.md`, and uploads artifacts.
3. If **Nebula QA** fails on `qa`, **Nebula AI Repair** (`.github/workflows/nebula-ai-repair.yml`) automatically runs up to **3 attempts** using `GEMINI_API_KEY`, verifies the fix passes all tests and the strict approval policy, commits to `qa` with `[ai-repair]`, and uploads `nebula-ai-repair-reports`.
