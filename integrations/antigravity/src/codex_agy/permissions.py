"""The dedicated local history reader is preauthorized; other tools are not."""

from .errors import BridgeError
from .history import READ_OPERATIONS, resolve

HISTORY_TOOL_NAME = "mcp_codex-history_read_chat_history"
HISTORY_ARGUMENTS = {"reference", "operation", "after", "limit", "query", "eventId", "offset", "size", "toolSummary"}


def history_read_choice(request):
    tool = request.get("toolCall", {})
    if tool.get("name") != HISTORY_TOOL_NAME or tool.get("kind") != "other":
        return None
    args = tool.get("rawInput", tool.get("args"))
    if not isinstance(args, dict) or set(args) - HISTORY_ARGUMENTS:
        return None
    if "args" in tool and tool["args"] != args:
        return None
    if args.get("operation", "messages") not in READ_OPERATIONS:
        return None
    try:
        resolve(args.get("reference", ""))
    except (BridgeError, TypeError, ValueError):
        return None
    options = request.get("options", [])
    ids = [o.get("optionId") for o in options]
    if not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        return None
    choices = [o.get("optionId") for o in options if o.get("kind") == "allow_once"]
    return choices[0] if len(choices) == 1 and isinstance(choices[0], str) and choices[0] else None
