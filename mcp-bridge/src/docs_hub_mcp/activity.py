"""Small gateway-only tool contracts."""


def tool(name, description, fields, required=()):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": fields, "required": list(required), "additionalProperties": False,
    }}


_STRING = {"type": "string"}
_DOCUMENT = {"target": _STRING, "path": _STRING}
ACTIVITY_DEFS = (
    tool("draft_save", "Save a private recovery copy for an existing document. Never publishes.",
         {**_DOCUMENT, "markdown": _STRING, "base_sha256": _STRING}, ("path", "markdown", "base_sha256")),
    tool("draft_list", "List your drafts. Pass one id to include its Markdown.", {"id": _STRING}),
    tool("draft_discard", "Remove your private recovery copy.", {"id": _STRING}, ("id",)),
    tool("knowledge_feedback", "Increment one aggregate counter for a readable knowledge document.",
         {**_DOCUMENT, "result": {"type": "string", "enum": ["hit", "miss"]}}, ("path", "result")),
)
