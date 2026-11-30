"""Stub. In the full app this calls the WhatsApp Cloud API; here the dashboard
can be run on demo data without ever messaging a real person."""


async def send_text(phone: str, text: str) -> str | None:
    return None      # the dashboard shows "WhatsApp did not accept the message"
