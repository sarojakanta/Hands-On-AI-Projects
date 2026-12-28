"""One-off live check of agentic mode with a real LLM provider (two short chat turns).

Four chat turns: doctor search, a follow-up that needs the conversation memory, hospital hours (RAG) and an
insurance eligibility check, as the synthetic demo patient Ravi Kumar.

Uses the API key from .env for the provider you name, an isolated database (data/_provider_check.db) and
simulated SMS/e-mail, so no patient is contacted. Cloud providers bill a few cents per run.

    python scripts/check_agentic_provider.py anthropic            # default model of that provider
    python scripts/check_agentic_provider.py groq --model llama-3.3-70b-versatile
    python scripts/check_agentic_provider.py ollama --model qwen3:8b
"""
import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ("ollama", "openai", "anthropic", "groq", "openrouter")
# (conversation, message): turns with the same conversation letter share one chat, so memory is tested.
TURNS = (("A", "I need a heart specialist"),
         ("A", "Is one of them available tomorrow?"),
         ("B", "What are the OPD timings?"),
         ("C", "I'm with Aarogya Health, my member ID is AR-12345678. Am I covered for an OPD visit?"))

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("provider", choices=PROVIDERS)
parser.add_argument("--model", default="", help="model name (default: <PROVIDER>_DEFAULT_MODEL from .env)")
args = parser.parse_args()

DB = ROOT / "data" / "_provider_check.db"
os.environ.update({
    "DATABASE_URL": f"sqlite:///{DB.as_posix()}", "CHROMA_DIR": str(ROOT / "data" / "_provider_check_chroma"),
    "MCP_LOG_DIR": str(ROOT / "data" / "_provider_check_logs"),
    "SECRET_KEY": "provider-check-secret-0123456789-abcdefghij", "DEMO_STAFF_PASSWORD": "Check-Pass-12345",
    "LLM_PROVIDER": args.provider, "LLM_MODEL": args.model, "LLM_FALLBACK_PROVIDERS": "",
    "EMAIL_PROVIDER": "mock", "SMS_PROVIDER": "mock", "NOTIFICATION_DELIVERY": "inline",
    "AGENT_MODE": "agentic", "AGENTIC_AGENTS": "all",
})
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from datetime import timedelta  # noqa: E402

from sqlalchemy import select  # noqa: E402

from app.core.clock import now  # noqa: E402
from app.database.init import init_database  # noqa: E402
from app.database.session import session_scope  # noqa: E402
from app.integrations.llm.manager import LLMManager  # noqa: E402
from app.mcp.client import MCPClient  # noqa: E402
from app.models import Patient  # noqa: E402
from app.models.conversation import UserSession  # noqa: E402
from app.orchestrator.engine import Orchestrator  # noqa: E402
from app.services.session_service import SessionService  # noqa: E402


def verified_session() -> str:
    """A session verified as the synthetic demo patient Ravi Kumar (isolated database only)."""
    with session_scope() as db:
        pid = db.scalar(select(Patient).where(Patient.full_name == "Ravi Kumar")).id
        s, _ = SessionService(db).create()
        row = db.get(UserSession, s.id)
        row.verified_patient_id, row.verified_at = pid, now()
        row.verification_expires_at = now() + timedelta(hours=1)
        db.commit()
        return s.id


async def main() -> int:
    for suffix in ("", "-wal", "-shm"):
        Path(str(DB) + suffix).unlink(missing_ok=True)
    init_database()
    llm = LLMManager.from_settings()
    if not llm.supports_tools:
        print(f"{args.provider}: no tool-capable provider configured (missing API key, or LLM_ALLOW_EXTERNAL=false?)")
        return 2
    mcp = MCPClient()
    await mcp.start()
    failures = 0
    try:
        orch = Orchestrator(mcp, llm)
        print("LLM:", llm.identity)
        chats: dict[str, tuple[str, str | None]] = {}  # letter -> (session, conversation)
        for letter, msg in TURNS:
            sid, conv = chats.get(letter) or (verified_session(), None)
            t0 = time.perf_counter()
            out = await orch.handle(sid, msg, None, conv)
            chats[letter] = (sid, out["conversation_id"])
            steps = [(s.get("agent"), s.get("tool") or s.get("intent") or "answer", s.get("llm_ms"))
                     for s in out.get("agent_steps", [])]
            agentic = any(s[0] != "supervisor" for s in steps)
            failures += not agentic
            print(f"\n> [{letter}] {msg}  [{time.perf_counter() - t0:.1f}s] agent={out['agent']} "
                  f"status={out['status']} {'AGENTIC' if agentic else 'FELL BACK to deterministic'}", flush=True)
            print(f"  steps: {steps}", flush=True)
            print(f"  cards: {[k for k in (out.get('ui') or {}) if k != 'quick_replies']}  "
                  f"sources: {[s['section'] for s in out.get('sources', [])]}", flush=True)
            print("  reply: " + out["reply"][:420].replace("\n", " | "), flush=True)
    finally:
        await mcp.aclose()
    print("\nRESULT:", "OK" if not failures else f"{failures} turn(s) fell back; see the steps above")
    return 1 if failures else 0


sys.exit(asyncio.run(main()))
