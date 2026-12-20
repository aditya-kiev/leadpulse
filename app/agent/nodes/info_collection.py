import json
import logging
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from app.agent.prompts.templates import get_prompts
from app.agent.state import AgentState
from app.agent.nodes.helpers import log_fingerprint, parse_budget, safe_text
from app.config.settings import settings as _settings

logger = logging.getLogger("graph.node.info_collection")

_BASE_FIELD_MAP = {
    "Name": "lead_name",
    "Company": "company_name",
    "Industry": "industry",
    "Budget": "budget",
    "Timeline": "timeline",
    "Problem": "problem_statement",
}

_BASE_FIELD_PRIORITY = [
    "lead_name",
    "company_name",
    "industry",
    "problem_statement",
    "budget",
    "timeline",
]


def _field_map_for(lead_type: str | None) -> dict[str, str]:
    if lead_type == "individual":
        return {k: v for k, v in _BASE_FIELD_MAP.items() if v != "company_name"}
    return dict(_BASE_FIELD_MAP)


def _field_priority_for(lead_type: str | None) -> list[str]:
    if lead_type == "individual":
        return [f for f in _BASE_FIELD_PRIORITY if f != "company_name"]
    return list(_BASE_FIELD_PRIORITY)


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    json_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if json_match:
        text = json_match.group(1).strip()
    try:
        result = json.loads(text)
        return result if isinstance(result, dict) else None
    except (json.JSONDecodeError, TypeError):
        return None


def _compute_missing(merged: dict, lead_type: str | None = None) -> list[str]:
    priority = _field_priority_for(lead_type)
    missing = []
    for field in priority:
        val = merged.get(field)
        if field == "budget":
            if val is None:
                missing.append(field)
        elif not val:
            missing.append(field)
    return missing


def _parse_combined_response(text: str) -> tuple[dict, str]:
    """Parse ``EXTRACTED: ...`` and ``REPLY: ...`` from the combined response."""
    extracted: dict = {}
    reply = safe_text(text)

    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.upper().startswith("EXTRACTED:"):
            json_str = stripped.split(":", 1)[1].strip()
            parsed = _extract_json(json_str)
            if parsed is not None:
                extracted = parsed
        elif stripped.upper().startswith("REPLY:"):
            reply = stripped.split(":", 1)[1].strip()

    return extracted, reply


def create_info_collection_node(model: ChatGoogleGenerativeAI):
    async def info_collection_node(state: AgentState) -> dict:
        user_msgs = [m for m in state.get("messages", []) if isinstance(m, HumanMessage)]
        raw_last = user_msgs[-1].content if user_msgs else ""
        user_message = safe_text(raw_last)

        lead_name = state.get("lead_name")
        company_name = state.get("company_name")
        industry = state.get("industry")
        budget = state.get("budget")
        timeline = state.get("timeline")
        problem_statement = state.get("problem_statement")
        lead_type = state.get("lead_type")

        logger.info(
            "NODE info_collection ENTERED: session=%s lead_type=%s user_msg=%s",
            state.get("session_id"),
            lead_type,
            log_fingerprint(user_message),
        )

        conv_text = "\n".join(
            f"{m['role']}: {m['content']}" for m in state.get("conversation_history", [])
        )

        merged = {
            "lead_name": lead_name,
            "company_name": company_name,
            "industry": industry,
            "budget": budget,
            "timeline": timeline,
            "problem_statement": problem_statement,
        }

        missing_fields = _compute_missing(merged, lead_type)
        field_map = _field_map_for(lead_type)

        if not missing_fields:
            logger.info("NODE info_collection: all fields present, routing to qualification")
            return {
                "missing_fields": [],
                "next_action": "qualify",
                "current_node": "info_collection",
                "conversation_stage": "qualifying",
                "current_question": None,
            }

        first_missing = missing_fields[0]
        logger.info(
            "NODE info_collection: LLM call 1/1 (combined extraction + question about '%s')",
            first_missing,
        )

        prompt_kwargs = {
            "lead_name": merged["lead_name"] or "not provided",
            "company_name": merged["company_name"] or "not provided",
            "industry": merged["industry"] or "not provided",
            "budget": merged["budget"] or "not provided",
            "timeline": merged["timeline"] or "not provided",
            "problem_statement": merged["problem_statement"] or "not provided",
            "messages": conv_text,
            "input": user_message,
        }
        if lead_type == "individual":
            # Don't waste a turn asking for company_name
            missing = [f for f in [first_missing] if f != "company_name"] or ["industry"]
            prompt_kwargs["missing_fields"] = missing
        else:
            prompt_kwargs["missing_fields"] = [first_missing]

        vertical = state.get("vertical") or _settings.vertical
        response = await model.ainvoke(
            [
                SystemMessage(
                    content=get_prompts(vertical).COMBINED_INFO_COLLECTION_PROMPT.format(
                        **prompt_kwargs
                    )
                ),
                HumanMessage(content=user_message),
            ]
        )
        text = safe_text(response.content)
        logger.info("NODE info_collection: response=%s", log_fingerprint(text))

        updates, reply = _parse_combined_response(text)

        updates_dict: dict = {}
        if updates:
            for label, state_field in field_map.items():
                val = updates.get(label) or updates.get(state_field)
                if val is not None:
                    if state_field == "budget":
                        val, original = normalize_budget(val, user_message, vertical)
                        if val is not None:
                            updates_dict["budget_original"] = original
                    updates_dict[state_field] = val

        new_merged = {**merged, **updates_dict}
        new_missing = _compute_missing(new_merged, lead_type)
        if (
            vertical == "insurance"
            and new_missing
            and (
                new_missing[0] == "budget"
                or ("budget" in new_missing and re.search(r"budget|premium", reply, re.I))
            )
        ):
            reply = "What monthly premium would you be comfortable with?"

        logger.info(
            "NODE info_collection EXIT: updates_keys=%s missing=%s reply=%s",
            sorted(updates_dict),
            new_missing,
            log_fingerprint(reply),
        )

        return {
            **updates_dict,
            "messages": [AIMessage(content=reply)],
            "conversation_history": [{"role": "assistant", "content": reply}],
            "missing_fields": new_missing,
            "current_node": "info_collection",
            "next_action": "collect_info",
            "conversation_stage": "collecting",
            "current_question": first_missing if new_missing else None,
        }

    return info_collection_node


# Contact turns are consumed before model construction. Never include the raw
# turn in the history or let a generated answer stand in for explicit consent.
_CONTACT_EMAIL = re.compile(r"[^\s<>@]+@[^\s<>@]+")
_CONTACT_PHONE = re.compile(r"(?<!\w)\+?[0-9][0-9 ().-]{6,}[0-9](?!\w)")


def contact_reply(state, text):
    state["conversation_history"] = [
        *state.get("conversation_history", []),
        {"role": "assistant", "content": text},
    ]
    state["messages"] = []
    state["next_action"] = state.get("contact_step")
    return state


def contact_turn(state, message):
    from email_validator import validate_email, EmailNotValidError

    if not state.get("tenant_id"):
        return None
    stage = state.get("contact_step")
    clean = message.strip().lower().rstrip(".!")
    if stage == "done":
        return contact_reply(
            state,
            "Your request is already on file."
            if state.get("contact_permission")
            else "Please use the contact page on our website.",
        )
    email = _CONTACT_EMAIL.search(message)
    phone = _CONTACT_PHONE.search(message)
    offered = state.get("meeting_status") == "requested"
    if not (stage or offered or "@" in message or phone):
        return None
    if clean in {"no", "no thanks", "no thank you", "stop", "unsubscribe", "do not book", "cancel"}:
        state.update(
            contact_permission=False,
            contact_step="done",
            contact_email=None,
            contact_phone=None,
            current_node="end",
        )
        return contact_reply(
            state, "Understood. Please use the contact page on our website if you need help."
        )
    if (
        stage == "permission"
        and clean in {"yes", "yes please", "i agree"}
        and state.get("contact_email")
    ):
        state.update(contact_permission=True, contact_step="done", current_node="end")
        return contact_reply(state, "Thank you for agreeing to an email reply.")
    if phone:
        number = re.sub(r"\D", "", phone.group())
        if len(number) == 10 and not phone.group().startswith("+"):
            number = "1" + number
        if re.fullmatch(r"[1-9]\d{7,14}", number):
            state["contact_phone"] = "+" + number
    if email:
        try:
            state["contact_email"] = validate_email(
                email.group().rstrip(",.;"), check_deliverability=False
            ).normalized
        except EmailNotValidError:
            state["contact_email"] = None
    if stage == "permission" and not email:
        state.update(
            contact_step="done",
            contact_permission=False,
            contact_email=None,
            contact_phone=None,
            current_node="end",
        )
        return contact_reply(
            state,
            "No permission recorded. You can reach us through the contact page on our website.",
        )
    if state.get("contact_email"):
        state.update(contact_step="permission", contact_permission=None)
        business = state.get("business_name") or "the business"
        return contact_reply(state, f"May {business}'s team email you about this? yes/no")
    if stage == "email" or "@" in message:
        state["contact_retries"] = state.get("contact_retries", 0) + 1
        if state["contact_retries"] > 2:
            state.update(
                contact_step="done",
                contact_permission=False,
                contact_phone=None,
                current_node="end",
            )
            return contact_reply(state, "Please use the contact page on our website instead.")
    state["contact_step"] = "email"
    return contact_reply(state, "What email address should the team use? You can also say no.")


_AMOUNT = re.compile(
    r"(?<!\w)\$?\s*\d[\d,]*(?:\.\d+)?(?:\s*[km]\b)?(?:\s*(?:per\s+year|annual(?:ly)?|yearly|monthly|/\s*(?:yr|year|month|mo)))?",
    re.I,
)
_YEAR = re.compile(r"per\s+year|annual(?:ly)?|yearly|/\s*(?:yr|year)", re.I)


def normalize_budget(raw, message, vertical):
    amounts = list(_AMOUNT.finditer(message))
    original = str(raw)
    amount = parse_budget(raw)
    for match in amounts:
        token = match.group().strip().rstrip(",")
        candidate = parse_budget(_YEAR.sub("", token).strip())
        if candidate is not None and (
            amount == candidate or _YEAR.search(token) or len(amounts) == 1 and amount is None
        ):
            amount, original = candidate, token
            break
    if vertical == "insurance" and amount is not None and _YEAR.search(message or original):
        amount = round(amount / 12, 2)
    return amount, original[:100]
