import tempfile
import unittest
from pathlib import Path

from codex_agy.errors import BridgeError
from codex_agy.history import handoff,import_items,read,resolve
from codex_agy.store import Store


class DurableStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/"state")
        self.store.register("chat",self.tmp.name)
        self.request={"threadId":"chat","turnId":"turn","model":"agy-gemini-neon","input":[{"type":"text","text":"Continue"}]}

    def tearDown(self):self.store.close();self.tmp.cleanup()

    def test_restart_never_replays_uncertain_work(self):
        self.store.begin(self.request)
        self.store.transition("turn","dispatched")
        self.store.close();self.store=Store(Path(self.tmp.name)/"state")
        self.assertEqual(self.store.recover(),1)
        state,created=self.store.begin(self.request)
        self.assertFalse(created);self.assertEqual(state["status"],"uncertain")
        with self.assertRaises(BridgeError):self.store.begin({**self.request,"turnId":"second"})

    def test_request_identity_is_immutable(self):
        self.store.begin(self.request)
        with self.assertRaises(BridgeError):self.store.begin({**self.request,"model":"agy-gemini-carbon"})

    def test_approval_choices_are_exact_and_idempotent(self):
        self.store.begin(self.request);self.store.transition("turn","running")
        aid=self.store.approval("turn",{"options":[{"optionId":"once","kind":"allow_once"},{"optionId":"no","kind":"reject_once"}]})
        with self.assertRaises(BridgeError):self.store.decide(aid,"always")
        _,first=self.store.decide(aid,"once");_,again=self.store.decide(aid,"once")
        self.assertTrue(first);self.assertFalse(again)
        with self.assertRaises(BridgeError):self.store.decide(aid,"no")

    def test_cancellation_expires_old_approval(self):
        self.store.begin(self.request);self.store.transition("turn","running")
        aid=self.store.approval("turn",{"options":[{"optionId":"yes"}]})
        self.store.finish("turn","interrupted",{})
        with self.assertRaises(BridgeError):self.store.decide(aid,"yes")

    def test_message_handoff_omits_tools_and_privileged_instructions(self):
        import_items(self.store,"chat",[
            {"id":"u","type":"message","role":"user","content":[{"type":"input_text","text":"Fix the bug"}]},
            {"id":"secret","type":"message","role":"developer","content":[{"type":"input_text","text":"internal instructions"}]},
            {"id":"tool","type":"function_call_output","output":"trace"*10000},
            {"id":"a","type":"message","role":"assistant","content":[{"type":"output_text","text":"The test failed"}]}])
        packet=handoff(self.store,"chat")
        self.assertEqual([m["text"] for m in packet["messages"]],["Fix the bug","The test failed"])
        self.assertNotIn("trace",str(packet));self.assertNotIn("internal instructions",str(packet))
        results=read(self.store,"chat",{"reference":packet["reference"],"operation":"search","query":"trace"})
        self.assertEqual(len(results["data"]),1)
        event=read(self.store,"chat",{"reference":packet["reference"],"operation":"event","eventId":results["data"][0]["seq"]})
        self.assertIsNotNone(event["nextOffset"])

    def test_scope_and_snapshot_cutoff(self):
        self.store.register("other",self.tmp.name)
        self.assertEqual(read(self.store,"chat",{"reference":"other"})["data"],[])
        self.store.register("side",self.tmp.name,parent_id="chat",side_chat=True)
        before=handoff(self.store,"chat")["reference"]
        self.store.event("chat",None,"late","message",{"role":"assistant","content":"later"})
        self.assertEqual(read(self.store,"side",{"reference":before})["data"],[])
        self.assertEqual(len(read(self.store,"side",{"reference":"chat"})["data"]),1)

    def test_cross_chat_read_does_not_authorize_actions(self):
        self.store.register("other",self.tmp.name)
        for operation in ["delete", "archive", "resume", "turn.start", "approval.respond"]:
            with self.assertRaises(BridgeError):read(self.store,"chat",{"reference":"other","operation":operation})
        with self.assertRaises(BridgeError):read(self.store,"unknown-owner",{"reference":"chat"})

    def representations(self, text="Continue", turn="turn", suffix="1", image=False):
        from codex_agy.native import normalize
        raw={"id":"msg_"+suffix,"type":"message","role":"user",
             "internal_chat_message_metadata_passthrough":{"turn_id":turn},
             "content":[{"type":"input_text","text":text}]}
        projected={"turnId":turn,"item":{"id":"ui_"+suffix,"type":"userMessage",
                   "content":[{"type":"text","text":text,"text_elements":[]}]}}
        if image:
            raw["content"] += [{"type":"input_text","text":'<image name=[Image #1] path="/tmp/image.png">'},
                               {"type":"input_image","image_url":"data:image/png;base64,YQ=="},
                               {"type":"input_text","text":"</image>"}]
            projected["item"]["content"].append({"type":"localImage","path":"/tmp/image.png"})
        return raw,normalize(projected)

    def test_two_native_representations_are_one_message_in_both_import_orders(self):
        for order in [False,True]:
            chat="reverse" if order else "forward";self.store.register(chat,self.tmp.name)
            raw,projection=self.representations(image=True)
            for item in ([projection,raw] if order else [raw,projection]):import_items(self.store,chat,[item])
            result=read(self.store,chat,{"reference":chat})
            self.assertEqual(len(result["data"]),1)
            self.assertIn("[Image attached",result["data"][0]["text"])
            self.assertEqual(len(handoff(self.store,chat)["messages"]),1)
            search=read(self.store,chat,{"reference":chat,"operation":"search","query":"Continue"})
            self.assertEqual(len(search["data"]),1)

    def test_repeated_messages_remain_distinct_within_and_across_turns(self):
        for turn,suffix in [("one","a"),("one","b"),("two","c")]:
            raw,projection=self.representations(turn=turn,suffix=suffix)
            import_items(self.store,"chat",[raw,projection])
        messages=read(self.store,"chat",{"reference":"chat","limit":2})
        self.assertEqual(len(messages["data"]),2)
        self.assertIsNotNone(messages["nextCursor"])
        second=read(self.store,"chat",{"reference":"chat","after":messages["nextCursor"]})
        self.assertEqual(len(second["data"]),1)
        self.assertEqual(len(handoff(self.store,"chat")["messages"]),3)

    def test_later_representation_does_not_cross_delivery_or_snapshot_cursor(self):
        raw,projection=self.representations()
        import_items(self.store,"chat",[projection])
        first=handoff(self.store,"chat");cursor=first["through"]
        import_items(self.store,"chat",[raw])
        self.assertEqual(handoff(self.store,"chat",after=cursor)["messages"],[])
        self.assertEqual(read(self.store,"chat",{"reference":first["reference"]})["data"],
                         [{"seq":cursor,"role":"user","text":"Continue","truncated":False}])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events").fetchone()[0],2)

    def test_existing_unmarked_cache_duplicates_are_repaired_without_rewriting_records(self):
        raw,projection=self.representations(image=True)
        projection["item"].pop("_codex_agy_source")
        import_items(self.store,"chat",[raw,projection])
        before=[tuple(r) for r in self.store.db.execute("SELECT * FROM events")]
        self.assertEqual(len(read(self.store,"chat",{"reference":"chat"})["data"]),1)
        self.assertEqual(before,[tuple(r) for r in self.store.db.execute("SELECT * FROM events")])

    def test_workspace_cannot_silently_move(self):
        p=Path(self.tmp.name)/"other";p.mkdir()
        with self.assertRaises(BridgeError):self.store.register("chat",p)

    def test_workspace_update_preserves_lineage_and_blocks_uncertain_turns(self):
        p=Path(self.tmp.name)/"other";p.mkdir()
        old=self.store.chat("chat")
        with self.assertRaises(BridgeError):
            self.store.register("chat",p,parent_id="chat",side_chat=True,workspace_update=True)
        self.assertEqual(self.store.chat("chat"),old)
        self.store.begin({"threadId":"chat","turnId":"pending","model":"agy-gemini-neon"})
        self.store.transition("pending","uncertain")
        with self.assertRaises(BridgeError) as error:
            self.store.register("chat",p,workspace_update=True)
        self.assertEqual(error.exception.code,"turn_unsettled")
        self.assertEqual(self.store.chat("chat"),old)

    def test_invalid_reference(self):
        for value in ["file:///etc/passwd","codex://threads/../secrets","codex://threads/chat?through=-1","codex://threads/chat?bad"]:
            with self.assertRaises(BridgeError):resolve(value)

    def test_native_sequence_survives_compaction_and_repeated_text(self):
        item={"type":"message","role":"user","content":"Same question"}
        a={"item":item,"metadata":{"history_sequence":10}}
        b={"item":item,"metadata":{"history_sequence":20}}
        import_items(self.store,"chat",[a,b])
        import_items(self.store,"chat",[b])
        self.assertEqual(len(handoff(self.store,"chat")["messages"]),2)

    def test_native_bridge_answers_are_not_imported_twice(self):
        self.store.event("chat","turn","answer:turn","message",{"type":"message","role":"assistant","content":"Answer"})
        import_items(self.store,"chat",[{"id":"agy-answer-turn","type":"message","role":"assistant","content":"Answer"}])
        self.assertEqual(len(handoff(self.store,"chat")["messages"]),1)

    def test_side_chat_keeps_inherited_agy_messages(self):
        self.store.register("side",self.tmp.name,parent_id="chat",side_chat=True)
        import_items(self.store,"side",[{"id":"agy-answer-parent-turn","type":"message","role":"assistant","content":"Parent answer"}])
        self.assertEqual(handoff(self.store,"side")["messages"][0]["text"],"Parent answer")

    def test_route_guard_survives_unknown_outcome(self):
        self.store.begin(self.request)
        self.store.transition("turn","dispatched")
        guard=self.store.directory/"route-guards"/"chat"
        self.assertTrue(guard.exists())
        self.store.recover()
        self.assertTrue(guard.exists())

    def test_prepared_request_is_safe_to_settle_after_crash(self):
        self.store.begin(self.request)
        self.store.recover()
        self.assertEqual(self.store.turn("turn")["status"],"failed")
        self.assertFalse((self.store.directory/"route-guards"/"chat").exists())

    def test_placeholder_can_acquire_real_workspace_and_lineage(self):
        self.store.register("side",self.tmp.name,placeholder=True)
        actual=Path(self.tmp.name)/"side-workspace";actual.mkdir()
        self.store.register("side",actual,parent_id="chat",side_chat=True)
        self.assertEqual(self.store.chat("side")["cwd"],str(actual.resolve()))
        self.assertEqual(self.store.chat("side")["parent_id"],"chat")
        with self.assertRaises(BridgeError):self.store.register("side",self.tmp.name)

    def test_route_guard_removed_only_after_confirmed_result(self):
        self.store.begin(self.request)
        self.store.finish("turn","completed",{})
        self.assertFalse((self.store.directory/"route-guards"/"chat").exists())


if __name__=="__main__":unittest.main()
