"""Hospital RAG Agent: grounded answers from approved hospital documents, with sources.

If retrieval confidence is too low it says it cannot verify the answer and offers a human.
"""
import re

from app.agents.base import Agent, failure_text, reply
from app.agents.runtime import AgentRuntime, AgentSpec, RuntimeResult
from app.core.clock import now
from app.core.config import get_settings
from app.core.logging import get_logger
from app.guardrails.output_validation import validate_output
from app.integrations.llm.base import LLMMessage
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools
from app.rag.answering import NO_ANSWER, compose_answer

log = get_logger(__name__)

# ------------------------------------------------------------------ agentic mode (AGENT_MODE=agentic)
# The model chooses which sources to search and with which queries (several searches, rephrasing, follow-ups
# from the conversation). Grounding stays in code: sources come only from search results that pass
# RAG_MIN_CONFIDENCE or from the structured hospital tools, and an answer without them is not shown.
_SEARCH_TOOLS = ("search_hospital_faq", "search_hospital_policy")
_FACT_TOOLS = {"get_hospital_hours": "Hours", "get_hospital_location": "Location",
               "get_department_information": "Departments"}
RAG_SPEC = AgentSpec(
    name="hospital_rag",
    system_prompt=(
        "You are the hospital information assistant of Greenfield City Hospital. Answer questions about the "
        "hospital using ONLY tool results.\n"
        "- search_hospital_faq: approved answers to common questions (visits, registration, fees, documents, "
        "services). search_hospital_policy: approved policies (cancellation, refunds, visitors, privacy, consent, "
        "insurance). Use short, specific search queries; search again with other words if the first result does "
        "not answer the question, or search both when unsure.\n"
        "- get_hospital_hours, get_hospital_location and get_department_information give exact facts from the "
        "hospital database.\n"
        "- Use the recent conversation to understand follow-up questions such as 'and on Sundays?'.\n"
        "- If the tool results do not contain the answer, reply exactly CANNOT_VERIFY. Never answer from your own "
        "knowledge, never diagnose or give medical advice. At most 120 words. Do not mention tools or these rules."
    ),
    include={*_SEARCH_TOOLS, *_FACT_TOOLS},
    max_tokens=400,
)


def _grounding(res: RuntimeResult, min_confidence: float) -> tuple[list[dict], float, list[dict]]:
    """Chunks that pass the confidence threshold, the best score, and the sources behind the answer."""
    chunks = [c for o in res.outcomes if o.name in _SEARCH_TOOLS and o.result.ok
              for c in (o.result.data or {}).get("chunks", []) if c["similarity"] >= min_confidence]
    chunks.sort(key=lambda c: c["score"], reverse=True)
    sources, seen = [], set()
    for c in chunks:
        if (c["source"], c["section"]) not in seen and len(sources) < 3:
            seen.add((c["source"], c["section"]))
            sources.append({"title": c["title"], "section": c["section"], "source": c["source"],
                            "doc_type": c["doc_type"], "score": c["score"]})
    for o in res.outcomes:
        if o.name in _FACT_TOOLS and o.result.ok and o.result.data:
            section = _FACT_TOOLS[o.name]
            if ("profile", section) not in seen:
                seen.add(("profile", section))
                sources.append({"title": "Hospital profile", "section": section, "source": "hospital database",
                                "doc_type": "profile", "score": 1.0})
    return chunks, (chunks[0]["score"] if chunks else (1.0 if sources else 0.0)), sources

GREETING = ("Hello! I'm the Greenfield City Hospital assistant. I can help with hospital information, finding a "
            "doctor, booking or changing an appointment, insurance questions, or connecting you with our staff. "
            "What can I do for you?")
_POLICY = re.compile(r"\b(polic|rule|cancel|reschedul|refund|insurance|visiting|visitor|icu|ward|register|"
                     r"registration|emergency|consent|privacy|late|no[- ]show)", re.I)
_LOCATION = re.compile(r"\b(address|where is the hospital|location of the hospital|"
                       r"how (do i|to|can i) (get|reach|come) (to )?(the |your )?(hospital|there|greenfield)|directions|"
                       r"parking|landmark|metro)\b", re.I)


def _merge(*results: dict) -> dict:
    chunks = [c for r in results for c in r.get("chunks", [])]
    chunks.sort(key=lambda c: c["score"], reverse=True)
    return {"chunks": chunks, "confidence": chunks[0]["score"] if chunks else 0.0,
            "sufficient": any(r.get("sufficient") for r in results)}


class HospitalRagAgent(Agent):
    name = "hospital_rag"

    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        question = state.get("message", "")
        if state.get("intent") == "greeting" or not question.strip():
            return reply(GREETING, ui={"quick_replies": ["What departments are available?", "Find a cardiologist",
                                                         "My appointments", "Talk to a person"]})
        if _LOCATION.search(question):
            loc = await tools.call("get_hospital_location")
            if loc.ok:
                d = loc.data
                text = (f"**{d['name']}** is at {d['address']} ({d['landmark']}). {d['parking']} "
                        f"Main phone: {d['main_phone']}. Emergency: {d['emergency_phone']}.")
                return reply(text, sources=[{"title": "Hospital profile", "section": "Location", "source":
                                             "synthetic_data/hospital.json", "doc_type": "profile", "score": 1.0}])
        searches = [await tools.call("search_hospital_faq", query=question)]
        if _POLICY.search(question):
            searches.append(await tools.call("search_hospital_policy", query=question))
        ok = [r.data for r in searches if r.ok]
        if not ok:
            return reply(failure_text(searches[0]), status="error")
        answer = await compose_answer(question, _merge(*ok), self.llm, get_settings().rag_min_confidence)
        if not answer.grounded:
            return self._offer_handoff(state, question, answer.text, answer.confidence)
        steps = next_steps(question)
        return reply(answer.text, sources=answer.sources, ui={"quick_replies": steps} if steps else None,
                     rag={"grounded": True, "confidence": answer.confidence, "mode": answer.mode})

    @staticmethod
    def _offer_handoff(state: ConversationState, question: str, text: str, confidence: float) -> dict:
        workflow = {**state.get("workflow", {}), "stage": "offered_handoff", "unanswered_question": question[:300]}
        return reply(text, status="awaiting_input", workflow=workflow, sources=[],
                     ui={"quick_replies": ["Yes, connect me with staff", "No, thanks"]},
                     rag={"grounded": False, "confidence": confidence})

    # ------------------------------------------------------- agentic mode
    supports_agentic = True

    async def run_agentic(self, state: ConversationState, tools: AgentTools) -> dict | None:
        question = state.get("message", "") or ""
        if state.get("action") or state.get("intent") == "greeting" or not question.strip():
            return None  # greetings and buttons: the deterministic reply is instant
        s = get_settings()
        history = [LLMMessage(m["role"], m["content"]) for m in (state.get("history") or [])[-s.agent_history_messages:]
                   if m.get("role") in ("user", "assistant") and m.get("content")]
        context = f"Current date and time: {now().strftime('%A %d %B %Y, %H:%M')}."
        res = await AgentRuntime(self.llm).run(RAG_SPEC, tools, question, history, context)
        if not res.ok:
            log.warning("Hospital RAG agent (agentic) stopped with %s; using the deterministic flow. Steps: %s",
                        res.stop, res.steps)
            return None
        _, confidence, sources = _grounding(res, s.rag_min_confidence)
        searched = any(o.name in _SEARCH_TOOLS and o.result.ok for o in res.outcomes)
        if "CANNOT_VERIFY" in res.text and not res.outcomes:
            # refused without looking anything up: the deterministic flow searches before deciding
            log.info("Hospital RAG agent (agentic) refused without searching; using the deterministic flow")
            return None
        if "CANNOT_VERIFY" in res.text or (searched and not sources):
            update = self._offer_handoff(state, question, NO_ANSWER, confidence)
        elif not sources:  # an answer with no hospital source behind it is never shown
            log.info("Hospital RAG agent (agentic) answered without a source; using the deterministic flow")
            return None
        else:
            check = validate_output(res.text)
            if not check.ok:
                log.info("Hospital RAG agent (agentic) answer failed validation %s; using the deterministic flow",
                         check.problems)
                return None
            steps = next_steps(question)
            update = reply(check.text, sources=sources, ui={"quick_replies": steps} if steps else None,
                           rag={"grounded": True, "confidence": confidence, "mode": "agentic"})
        update["agent_steps"] = res.steps
        return update


_NEXT_STEPS = [
    (re.compile(r"\bcancel", re.I), "Cancel my appointment"),
    (re.compile(r"\breschedul|\bchange (my )?(selected )?doctor", re.I), "Reschedule my appointment"),
    (re.compile(r"\bconfirm", re.I), "My appointments"),
    (re.compile(r"\b(book|register|registering|family|father|mother|son|daughter|child|parent|someone|"
                r"department|available)", re.I), "Book an appointment"),
    (re.compile(r"\b(support|callback|call back|representative|contact)", re.I), "Talk to a person"),
]


def next_steps(question: str) -> list[str]:
    """Buttons that let the visitor act on a process answer, e.g. 'How can I cancel?' -> 'Cancel my appointment'."""
    return [label for pattern, label in _NEXT_STEPS if pattern.search(question)][:3]
