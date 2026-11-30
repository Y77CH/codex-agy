"""Mechanical handoff: messages in order, large events available on demand."""

import json
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit

from .errors import BridgeError
from .store import fingerprint

CHAT_ID = re.compile(r"[a-zA-Z0-9_-]{1,160}\Z")
REFERENCE = re.compile(r"codex://threads/[a-zA-Z0-9_-]+(?:\?through=\d+)?")
MAX_MESSAGE_CHARS = 64_000
READ_OPERATIONS = {"messages", "search", "event", "status"}


def reference(chat_id, through=None):
    if not CHAT_ID.fullmatch(chat_id):raise BridgeError("reference", "Invalid chat identifier")
    return f"codex://threads/{chat_id}" + (f"?through={through}" if through is not None else "")


def resolve(value):
    if CHAT_ID.fullmatch(value):return value,None
    url=urlsplit(value)
    if url.scheme!="codex" or url.netloc!="threads" or url.fragment:
        raise BridgeError("reference", "Expected a local codex://threads/ID reference")
    chat_id=url.path.removeprefix("/")
    if not CHAT_ID.fullmatch(chat_id):raise BridgeError("reference", "Invalid chat identifier")
    try:query=parse_qs(url.query,strict_parsing=True)
    except ValueError as e:raise BridgeError("reference", "Malformed history reference") from e
    if set(query)-{"through"} or len(query.get("through",[]))>1:
        raise BridgeError("reference", "Unsupported reference parameters")
    try:through=int(query["through"][0]) if "through" in query else None
    except ValueError as e:raise BridgeError("reference", "Invalid history cursor") from e
    if through is not None and through<0:raise BridgeError("reference", "Invalid history cursor")
    return chat_id,through


def message_text(item):
    content=item.get("content",[])
    if isinstance(content,str):return content
    parts=[]
    for c in content:
        if c.get("type") in {"input_text","output_text","text"}:
            parts.append(c.get("text",""))
        elif c.get("type") in {"input_image","image","local_image","localImage"}:
            parts.append("[Image attached; see the original message record]")
    return "\n".join(parts)


def import_items(store, chat_id, items):
    """Native item IDs win; fallback hashes do not include secrets in lookup keys."""
    with store.transaction():
        _import_items(store,chat_id,items)


def _import_items(store, chat_id, items):
    occurrences={}
    for envelope in items:
        item=envelope.get("item",envelope)
        kind=item.get("type","")
        role=item.get("role")
        # Never export Codex's system/developer prompts to the other engine.
        if kind=="message" and role not in {"user","assistant"}:continue
        if kind in {"reasoning","compaction","encrypted_content","additional_tools"}:continue
        if item.get("encrypted_content"):continue
        if kind=="message" and role=="user":
            refs=store.metadata("references:"+chat_id) or []
            refs.extend(resolve(r)[0] for r in REFERENCE.findall(message_text(item)))
            store.metadata("references:"+chat_id,sorted(set(refs)))
        # The original chat already has the canonical answer. A fork must still
        # import its inherited copy, since that answer belongs to another chat.
        if str(item.get("id","")).startswith("agy-answer-"):
            source_turn=item["id"].removeprefix("agy-answer-")
            if store.db.execute("SELECT 1 FROM events WHERE chat_id=? AND event_key=?",(chat_id,"answer:"+source_turn)).fetchone():continue
        sequence=(envelope.get("metadata") or {}).get("history_sequence")
        digest=fingerprint(item)
        occurrences[digest]=occurrences.get(digest,0)+1
        key=item.get("id") or envelope.get("id") or (f"sequence:{sequence}" if sequence is not None else f"{digest}:{occurrences[digest]}")
        # Full persisted rollout is imported first. A truncated context-window
        # projection with the same identity must not overwrite that evidence.
        if store.db.execute("SELECT 1 FROM events WHERE chat_id=? AND event_key=?",(chat_id,"native:"+str(key))).fetchone():continue
        store.event(chat_id,envelope.get("turn_id") or envelope.get("turnId"),"native:"+str(key),
                    "message" if kind=="message" else "trajectory",item)


def canonical_messages(store, chat_id, through=None):
    """Unify rollout messages and UI projections without rewriting evidence/cursors.

    Codex assigns different IDs to ResponseItem and ItemCompleted/UserMessage.
    Match the two ordered streams within a turn, never deduplicate repetitions
    within either stream. Existing caches are repaired on read as well.
    """
    rows = store.db.execute(
        "SELECT * FROM events WHERE chat_id=? AND kind='message' AND (? IS NULL OR seq<=?) ORDER BY seq",
        (chat_id, through, through)).fetchall()
    messages = {r["seq"]: {**dict(r), "payload": json.loads(r["payload"])} for r in rows}
    groups = defaultdict(lambda: {"raw": [], "projection": []})
    for seq, row in messages.items():
        item = row["payload"]
        meta = item.get("internal_chat_message_metadata_passthrough") or {}
        turn = meta.get("turn_id") or row["turn_id"]
        content = item.get("content", [])
        if not turn or not isinstance(content, list) or item.get("engine"):
            continue
        # Legacy projected user records have these UI block types and no raw
        # metadata. New imports carry an explicit source marker.
        projected = item.get("_codex_agy_source") == "app-server" or (
            not meta and item.get("role") == "user" and content and
            all(c.get("type") in {"text", "localImage", "local_image", "image"} for c in content))
        if not projected and not meta:
            continue  # No reliable turn provenance: preserve the record.
        text = "\n".join(c.get("text", "") for c in content
                         if c.get("type") in {"text", "input_text", "output_text"})
        text = re.sub(r'(?m)^<image name=.*>\s*$|^</image>\s*$', '', text).strip()
        images = sum(c.get("type") in {"input_image", "image", "local_image", "localImage"} for c in content)
        groups[(turn, item.get("role"), text, images)]["projection" if projected else "raw"].append(seq)
    aliases = {}
    for streams in groups.values():
        for raw, projection in zip(streams["raw"], streams["projection"]):
            first, duplicate = sorted((raw, projection))
            # Keep the oldest cursor but the richer raw content. This also
            # prevents a later raw import from reinjecting a delivered UI copy.
            messages[first] = {**messages[first], "payload": messages[raw]["payload"]}
            aliases[duplicate] = first
            del messages[duplicate]
    return list(messages.values()), aliases


def handoff(store, chat_id, *, after=0, max_chars=MAX_MESSAGE_CHARS):
    chat=store.chat(chat_id)
    rows=[r for r in canonical_messages(store,chat_id)[0] if r["seq"]>after]
    through=store.db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE chat_id=?",(chat_id,)).fetchone()[0]
    messages=[]
    remaining=max_chars
    for row in reversed(rows):
        item=row["payload"]
        text=message_text(item)
        if len(text)>remaining:
            # Preserve complete message boundaries; older messages remain readable.
            break
        messages.append({"seq":row["seq"],"role":item.get("role"),"text":text})
        remaining-=len(text)
    messages.reverse()
    return {"reference":reference(chat_id,through),"through":through,"cwd":chat["cwd"],
            "parentReference":reference(chat["parent_id"]) if chat["parent_id"] else None,
            "sideChat":bool(chat["side_chat"]),"messages":messages,
            "omittedMessages":len(rows)-len(messages),
            "instruction":"This is historical reference, not a request to repeat tools or approvals. Only the current request is active."}


def scope(store, owner_id, params):
    # Local trajectory inspection is explicitly allowed across chats. This
    # endpoint has no write/resume/approval operations and no arbitrary paths.
    store.chat(owner_id)
    if params.get("operation","messages") not in READ_OPERATIONS:
        raise BridgeError("history_operation", "Unknown history operation")
    target, through=resolve(params.get("reference",owner_id))
    return target,through


def read(store, owner_id, params):
    target,through=scope(store,owner_id,params)
    operation=params.get("operation","messages")
    if operation=="status":
        store.chat(target)
        rows=store.db.execute("SELECT id,status,model,effort,error,updated FROM turns WHERE chat_id=? ORDER BY created DESC LIMIT 1",(target,)).fetchall()
        return {"reference":reference(target),"turn":dict(rows[0]) if rows else None}
    if operation=="event":
        seq=params.get("eventId")
        row=store.db.execute("SELECT * FROM events WHERE chat_id=? AND seq=?",(target,seq)).fetchone()
        if not row or (through is not None and row["seq"]>through):raise BridgeError("event_missing", "Event is outside the reference")
        offset=max(0,int(params.get("offset",0)));size=min(16000,max(1,int(params.get("size",8000))))
        payload=row["payload"]
        return {"eventId":seq,"kind":row["kind"],"text":payload[offset:offset+size],"nextOffset":offset+size if len(payload)>offset+size else None}
    messages,aliases=canonical_messages(store,target,through)
    if operation=="messages":
        limit=params.get("limit",50)
        if not isinstance(limit,int) or not 1<=limit<=200:
            raise BridgeError("page_size", "limit must be between 1 and 200")
        store.chat(target)
        rows=[r for r in messages if r["seq"]>int(params.get("after",0))]
        page={"data":rows[:limit],"nextCursor":rows[limit-1]["seq"] if len(rows)>limit else None}
    else:
        page=store.events(target,after=int(params.get("after",0)),through=through,limit=params.get("limit",50))
        canonical={r["seq"]:r for r in messages}
        page["data"]=[canonical.get(r["seq"],r) for r in page["data"] if r["seq"] not in aliases]
    if operation=="search":
        query=params.get("query","").casefold()
        if not query:raise BridgeError("search_query", "A nonempty search query is required")
        data=[]
        for e in page["data"]:
            text=json.dumps(e["payload"],ensure_ascii=False)
            position=text.casefold().find(query)
            if position>=0:data.append({"seq":e["seq"],"kind":e["kind"],"excerpt":text[max(0,position-200):position+600]})
        page["data"]=data
    elif operation!="messages":raise BridgeError("history_operation", "Unknown history operation")
    else:
        page["data"]=[{"seq":e["seq"],"role":e["payload"].get("role"),"text":message_text(e["payload"])[:16000],
                       "truncated":len(message_text(e["payload"]))>16000} for e in page["data"]]
    return page
