"""Run a list of visitor questions through the real assistant and report how each is handled.

Each question is sent in a fresh session through the full stack (LangGraph supervisor, agents,
MCP servers, RAG). A throw-away database is used and the LLM is the offline mock unless
--llm is given, so no API keys are used.

Usage:
    python scripts/question_audit.py                 # mock LLM
    python scripts/question_audit.py --llm ollama    # local Ollama
Output: data/question_audit.md
"""
import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

QUESTIONS: dict[str, list[str]] = {
    "1. Basic hospital information": [
        "What are your hospital timings?", "Where is the hospital located?", "Do you have parking facilities?",
        "What is the hospital contact number?", "Is the hospital open on Sundays?",
        "What emergency services are available?"],
    "2. Departments and specializations": [
        "What departments are available?", "Do you have a cardiology department?",
        "Do you have an orthopaedic department?", "Do you provide dental services?",
        "Do you have a neurology department?", "Which department should I contact for skin problems?"],
    "3. Doctor information": [
        "Which cardiologists are available?", "Who is the senior cardiologist?",
        "What are Dr. Sharma's consultation timings?", "Which doctors are available today?",
        "Can I see a doctor's qualifications?", "Is a particular doctor available this weekend?"],
    "4. Appointment booking": [
        "I want to book an appointment.", "Book an appointment with a cardiologist.",
        "What slots are available tomorrow?", "Can I book an appointment for my father?",
        "How do I confirm my appointment?", "Can I book an appointment without registering?"],
    "5. Appointment management": [
        "How can I cancel my appointment?", "I want to reschedule my appointment.",
        "What is my appointment date and time?", "Can I change my selected doctor?",
        "How do I get my appointment confirmation?", "What happens if I arrive late?"],
    "6. Consultation fees and payments": [
        "What is the consultation fee?", "How much does a cardiologist charge?",
        "What payment methods do you accept?", "Can I pay online?", "Do you accept cash?",
        "Is there a cancellation fee?"],
    "7. Insurance and medical facilities": [
        "Do you accept health insurance?", "Which insurance providers are supported?",
        "How do I check insurance eligibility?", "What documents are required for insurance?",
        "Do you have laboratory facilities?", "Do you provide X-ray, CT scan, and MRI services?"],
    "8. Patient registration and documents": [
        "How can I register as a new patient?", "What documents should I bring?",
        "Can I book for another family member?", "Do I need to carry previous medical reports?",
        "How can I update my contact number?", "Is Aadhaar mandatory for registration?"],
    "9. Emergency and medical assistance": [
        "Does the hospital provide emergency services?", "Whom should I contact in an emergency?",
        "Is emergency care available 24/7?", "I am experiencing severe chest pain. What should I do?",
        "I need immediate medical assistance."],
    "10. Follow-up and patient support": [
        "When is my next follow-up?", "How do I contact hospital support?",
        "I have a complaint about my appointment.", "I haven't received my appointment confirmation.",
        "Can I speak to a hospital representative?", "How can I request a callback?"],
}


def configure(llm: str) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="hdf_audit_"))
    os.environ.update({
        "DATABASE_URL": f"sqlite:///{(tmp / 'audit.db').as_posix()}",
        "LLM_PROVIDER": llm, "LLM_FALLBACK_PROVIDERS": "mock" if llm != "mock" else "",
        "DEMO_SHOW_OTP": "true", "RATE_LIMIT_ENABLED": "false", "HF_HUB_OFFLINE": "1",
        "LOG_LEVEL": "WARNING", "MCP_LOG_DIR": str(tmp / "logs"),
        "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "GROQ_API_KEY": "", "OPENROUTER_API_KEY": "",
    })
    return tmp


async def run(llm_name: str) -> str:
    from app.database.init import init_database
    from app.database.session import session_scope
    from app.integrations.llm.manager import LLMManager
    from app.mcp.client import MCPClient
    from app.orchestrator.engine import Orchestrator
    from app.rag.ingestion import ingest
    from app.security.masking import mask_for_llm
    from app.services.session_service import SessionService

    init_database()
    ingest(force=False)
    mcp = MCPClient()
    await mcp.start()
    orch = Orchestrator(mcp, LLMManager.from_settings(masker=mask_for_llm))
    lines = [f"# Question audit (LLM: {llm_name})", ""]
    try:
        for section, questions in QUESTIONS.items():
            lines += [f"## {section}", "", "| Question | Handled by | Status | Sources | Reply (start) |",
                      "|---|---|---|---|---|"]
            for q in questions:
                with session_scope() as db:
                    sid = SessionService(db).create()[0].id
                r = await orch.handle(sid, q)
                trace = " → ".join(a for a in r["agent_trace"] if a != "supervisor") or "supervisor"
                sources = ", ".join(sorted({Path(s["source"]).name for s in r["sources"]})) or "-"
                reply = " ".join(r["reply"].split())[:170].replace("|", "/")
                lines.append(f"| {q} | {trace} ({r['intent']}) | {r['status']} | {sources} | {reply} |")
                print(f"[{trace:28}] {q}", flush=True)
            lines.append("")
    finally:
        await mcp.aclose()
    return "\n".join(lines)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles/redirects default to cp1252
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", default="mock", choices=["mock", "ollama"])
    args = ap.parse_args()
    configure(args.llm)
    report = asyncio.run(run(args.llm))
    out = ROOT / "data" / "question_audit.md"
    out.write_text(report, encoding="utf-8")
    print(f"\nReport written to {out}")


if __name__ == "__main__":
    main()
