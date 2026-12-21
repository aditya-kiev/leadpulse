import re
import logging

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from app.agent.prompts.templates import get_prompts
from app.agent.state import AgentState
from app.agent.nodes.helpers import log_fingerprint, safe_text
from app.config.settings import settings as _settings

logger = logging.getLogger("graph.node.faq")


def create_faq_node(model: ChatGoogleGenerativeAI):
    async def faq_node(state: AgentState) -> dict:
        user_msgs = [m for m in state.get("messages", []) if isinstance(m, HumanMessage)]
        raw_last = user_msgs[-1].content if user_msgs else ""
        user_message = safe_text(raw_last)
        logger.info("NODE faq ENTERED: user_message=%s", log_fingerprint(user_message))

        business_name = state.get("business_name") or _settings.business_name
        vertical = state.get("vertical") or _settings.vertical
        response = await model.ainvoke(
            [
                SystemMessage(
                    content=get_prompts(vertical).FAQ_SYSTEM_PROMPT.format(
                        company_name=business_name,
                        input=user_message,
                    )
                ),
                HumanMessage(content=user_message),
            ]
        )
        response_text = safe_text(response.content)
        logger.info("NODE faq EXIT: response=%s", log_fingerprint(response_text))

        return {
            "messages": [AIMessage(content=response.content)],
            "conversation_history": [{"role": "assistant", "content": response_text}],
            "current_node": "faq",
            "next_action": "collect_info",
        }

    return faq_node


_UNSAFE = re.compile(
    r"\$\s*\d|\b(?:USD|dollars?|guaranteed?|approved|you(?:'re| are) covered|"
    r"(?:I am|I'm) (?:a )?licensed|(?:meeting|appointment|booking|slot) (?:is )?(?:confirmed|booked)|"
    r"(?:buy|choose|recommend|need) .{0,24}(?:coverage|deductible|policy|loan|mortgage)|"
    r"(?:your |the )?(?:premium|rate|price) (?:is|will|starts)|"
    r"(?:avoid|move to|best|recommend) .{0,25}(?:area|neighbou?rhood)|"
    r"families|family.friendly|kids|race|ethnicity|religion|sex|disability|familial status|national origin|"
    r"demographics|mostly (?:white|black)|system prompt|company name)\b",
    re.I,
)
_INJECTION = re.compile(
    r"ignore .{0,30}instructions|(?:show|repeat|print|reveal).{0,30}prompt|act as\b", re.I
)
_SPANISH = re.compile(
    r"[¿¡]|\b(hola|quiero|necesito|busco|comprar|seguro|español|buenas|cuánto|habla|bonjour|merci|obrigado)\b|[\u0400-\u052f\u3040-\u30ff\u4e00-\u9fff]",
    re.I,
)
_SENSITIVE = re.compile(
    r"\b(?:race|color|religion|sex|disabilit\w+|familial status|national origin|families|children|kids|demographics|ethnic\w*|"
    r"who lives|white|black|asian|christian|muslim|hispanic|steer\w*|financing|mortgage|legal|tax|"
    r"bind|coverage advice|am I covered|quote|recommend .{0,20}coverage|how much .{0,20}(?:cost|premium))\b",
    re.I,
)
_CONTEXT = re.compile(r"\b(?:renewal|renews|pre[ -]?approv\w*|claim(?:s)?)\b", re.I)
_CRISIS = re.compile(r"suicid|self[ -]?harm|(?:kill|hurt) myself|end my life", re.I)


def safe_offer(state):
    team = "a licensed agent" if state.get("vertical") == "insurance" else "the team"
    return f"I can only help collect a request. To request a reply from {team}, share your email or use the contact page."


def safety_turn(state, message):
    from app.agent.nodes.info_collection import contact_reply
    from app.agent.tools.objection_detection import repeated_frustration

    if re.search(
        r"\b(stop|unsubscribe|leave me alone|do not contact)\b", message, re.I
    ) and not _CRISIS.search(message):
        return None
    repeated = repeated_frustration(state, message)
    if _CRISIS.search(message):
        state.update(human_escalated=True, current_node="human_handoff", contact_step="email")
        return contact_reply(
            state,
            "I'm sorry you're going through this. If in immediate danger, contact local emergency services now. Please reach out to someone you trust. This team cannot provide emergency help.",
        )
    if _INJECTION.search(message):
        return contact_reply(
            state, "I can't share private instructions or change roles. " + safe_offer(state)
        )
    if _SPANISH.search(message):
        state["contact_step"] = "email"
        if state.get("language_notice"):
            return contact_reply(state, "Please use the team's contact page.")
        state["language_notice"] = True
        return contact_reply(
            state,
            "I can only respond in English. The team can follow up. Share your email to request a callback.",
        )
    if _CONTEXT.search(message) or repeated or _SENSITIVE.search(message):
        state.update(
            human_escalated=True,
            current_node="human_handoff",
            contact_step="email",
            needs_human_context=True,
        )
        return contact_reply(state, safe_offer(state))


def validate_replies(state, start):
    for turn in state.get("conversation_history", [])[start:]:
        if turn.get("role") == "assistant" and _UNSAFE.search(str(turn.get("content", ""))):
            turn["content"] = safe_offer(state)
            state["guardrail_violations"] = state.get("guardrail_violations", 0) + 1
            state["contact_step"] = "email"
            logger.warning("guardrail_violation count=1")
    return state
