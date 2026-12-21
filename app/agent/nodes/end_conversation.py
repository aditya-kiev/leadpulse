import logging
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from app.agent.tools.calendar import verified_booking
from app.agent.prompts.templates import get_prompts
from app.agent.state import AgentState
from app.agent.nodes.helpers import log_fingerprint, safe_text
from app.agent.tools.crm import update_crm
from app.services.notifications import notify_tenant

logger = logging.getLogger("graph.node.end_conversation")


def _parse_tenant_id(raw: str | None) -> UUID | None:
    if raw is None:
        return None
    try:
        return UUID(raw)
    except (ValueError, AttributeError):
        return None


def create_end_conversation_node(model: ChatGoogleGenerativeAI):
    async def end_conversation_node(state: AgentState) -> dict:
        user_msgs = [m for m in state.get("messages", []) if isinstance(m, HumanMessage)]
        raw_last = user_msgs[-1].content if user_msgs else ""
        user_message = safe_text(raw_last)
        tenant_id = _parse_tenant_id(state.get("tenant_id"))
        logger.info(
            "NODE end_conversation ENTERED: session=%s tenant=%s lead_status=%s",
            state.get("session_id"),
            tenant_id,
            state.get("lead_status"),
        )

        confirmed = verified_booking(state.get("meeting_status"), state.get("provider_event_id"))
        state = {
            **state,
            "booking_confirmed": confirmed,
            "meeting_time": state.get("meeting_time") if confirmed else None,
        }
        lead_data = {
            k: state.get(k)
            for k in [
                "lead_name",
                "company_name",
                "industry",
                "budget",
                "timeline",
                "problem_statement",
                "qualification_score",
                "lead_status",
                "meeting_status",
                "meeting_time",
                "booking_confirmed",
                "human_escalated",
            ]
        }
        lead_data.update(consented_contact(state))
        await update_crm(state["session_id"], lead_data, tenant_id=tenant_id)
        logger.info("NODE end_conversation: CRM updated")

        # Hot-lead / meeting-booked notifications are fire-and-forget: an
        # email/SMS outage must never break the conversation itself.
        if tenant_id is not None:
            try:
                await notify_tenant(tenant_id, state)
            except Exception as e:
                logger.warning(
                    "notify_tenant failed for session=%s: %s", state.get("session_id"), e
                )

        response = await model.ainvoke(
            [
                SystemMessage(
                    content=get_prompts(state.get("vertical")).END_CONVERSATION_PROMPT.format(
                        lead_name=state.get("lead_name", "there"),
                        company_name=state.get("company_name", "your company"),
                        lead_status=state.get("lead_status", "new"),
                        booking_confirmed=state.get("booking_confirmed", False),
                        human_escalated=state.get("human_escalated", False),
                        input=user_message,
                    )
                ),
                HumanMessage(content=user_message),
            ]
        )
        response_text = safe_text(response.content)
        logger.info(
            "NODE end_conversation EXIT: session=%s response=%s",
            state.get("session_id"),
            log_fingerprint(response_text),
        )

        return {
            "messages": [AIMessage(content=response.content)],
            "conversation_history": [{"role": "assistant", "content": response_text}],
            "current_node": "end",
            "next_action": None,
            "conversation_stage": "qualified",
        }

    return end_conversation_node


def consented_contact(state):
    if state.get("contact_permission") is not True:
        return {}
    return {k: state.get(k) for k in ("contact_email", "contact_phone", "contact_permission")}


async def sync_callback(tenant_id, session_id, state):
    data = {
        k: state.get(k) for k in ("lead_name", "lead_status", "meeting_status", "human_escalated")
    }
    data.update(consented_contact(state))
    try:
        await update_crm(session_id, data, tenant_id=tenant_id)
    except Exception:
        logger.warning("CRM sync failed after durable callback tenant=%s", tenant_id)
