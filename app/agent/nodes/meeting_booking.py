from langchain_core.messages import AIMessage

from app.agent.state import AgentState
from app.agent.tools.calendar import get_available_slots, verified_booking
from app.config.settings import settings

REQUEST_ONLY = "No appointment has been booked. Would you like a staff member to reply by email?"


def create_meeting_booking_node(model):
    async def meeting_booking_node(state: AgentState) -> dict:
        if verified_booking(state.get("meeting_status"), state.get("provider_event_id")):
            return {"booking_confirmed": True, "current_node": "end", "next_action": "end"}
        text = REQUEST_ONLY
        status = "requested"
        if settings.demo_mode:
            status = "demo_only"
            text = "Demo only. " + text
            if not settings.calendly_api_key:
                slots = await get_available_slots(3)
                if slots:
                    text += " Example only: " + slots[0]["label"]
        return {
            "messages": [AIMessage(content=text)],
            "conversation_history": [{"role": "assistant", "content": text}],
            "booking_confirmed": False,
            "meeting_time": None,
            "meeting_status": status,
            "current_node": "meeting_booking",
            "next_action": "offer_callback",
        }

    return meeting_booking_node
