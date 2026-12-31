"""
actions/contacts.py — Manage owner contacts and profile details in long-term memory.
"""
from __future__ import annotations

from memory.memory_manager import (
    save_contact,
    lookup_contact,
    get_owner_profile,
    forget,
    update_memory,
)


def manage_contacts(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = (params.get("action") or "find").lower().strip()
    name = (params.get("name") or "").strip()
    email = (params.get("email") or "").strip()
    phone = (params.get("phone") or "").strip()
    relationship = (params.get("relationship") or "").strip()
    notes = (params.get("notes") or "").strip()

    if action in ("add", "save", "update"):
        if not name:
            return "Please specify the contact's name."
        res = save_contact(name, email=email, phone=phone, relationship=relationship, notes=notes)
        if player:
            player.write_log(f"[Contacts] {res}")
        return res

    if action == "delete":
        if not name:
            return "Please specify which contact to remove."
        import re
        key = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
        return forget(key, category="contacts")

    if action == "owner":
        # Update or read owner's own identity fields (name, email, phone, city)
        updates = {}
        if name:
            updates["name"] = name
        if email:
            updates["email"] = email
        if phone:
            updates["phone"] = phone
        if notes:
            updates["notes"] = notes
        if updates:
            update_memory({"identity": updates})
            return f"Updated owner profile: {', '.join(f'{k}={v}' for k, v in updates.items())}."
        prof = get_owner_profile()
        if not prof:
            return "No owner profile details saved yet."
        return "Owner profile:\n" + "\n".join(f"- {k}: {v}" for k, v in prof.items())

    # find / list
    matches = lookup_contact("" if action == "list" else name)
    if not matches:
        return f"No contact found matching '{name}'." if name else "Your contacts list is empty."
    lines = [f"- {m.get('name')}: {m.get('raw')}" for m in matches[:10]]
    return "Contacts:\n" + "\n".join(lines)


TOOL = {
    "name": "contacts",
    "description": (
        "Save, update, look up, or list the owner's contacts (email addresses, phone numbers, "
        "relationships) and owner profile (owner's own name/email/phone). Call this when the "
        "user gives someone's email/phone, asks to send an email/message by contact name, or "
        "tells you their own name/email."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "add | update | find | list | delete | owner",
            },
            "name": {
                "type": "STRING",
                "description": "Contact name or search query (e.g. 'Mom', 'Rahul', or owner's name for action='owner')",
            },
            "email": {
                "type": "STRING",
                "description": "Email address",
            },
            "phone": {
                "type": "STRING",
                "description": "Phone number",
            },
            "relationship": {
                "type": "STRING",
                "description": "Relationship or role (e.g. 'mother', 'manager', 'friend')",
            },
            "notes": {
                "type": "STRING",
                "description": "Optional notes or social handle",
            },
        },
        "required": ["action"],
    },
    "handler": manage_contacts,
}
