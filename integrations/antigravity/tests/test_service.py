import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_agy.errors import BridgeError
from codex_agy.service import Service,request


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="cagy-",dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.service=Service(Path(self.tmp.name),[sys.executable,str(Path(__file__).with_name("fake_acp.py"))])
        self.addAsyncCleanup(self.service.close)
        await self.service.start()
        self.socket=self.service.socket

    async def call(self,method,params=None):return await request(self.socket,method,params)

    def turn(self,tid="turn",text="hello",**extra):
        return {"threadId":"chat","turnId":tid,"cwd":self.tmp.name,"model":"agy-gemini-neon","effort":"xhigh","input":[{"type":"text","text":text}],**extra}

    async def until(self,turn_id,predicate):
        after=0
        async with asyncio.timeout(5):
            while True:
                page=await self.call("events",{"turnId":turn_id,"after":after,"waitMs":100})
                for event in page["data"]:
                    after=event["seq"]
                    if predicate(event):return event

    async def test_network_notice_is_a_failure_not_an_assistant_answer(self):
        await self.call("turn.start",self.turn(text="NETWORK_FAILURE"))
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"failed")
        self.assertEqual(done["payload"]["text"],"Partial progress.")
        self.assertIn("lost its connection",done["payload"]["error"])
        replay=await self.call("turn.start",self.turn(text="NETWORK_FAILURE"))
        self.assertFalse(replay["created"])
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM events WHERE kind='turn.running'").fetchone()[0],1)

    async def test_catalog_and_real_transport(self):
        models=await self.call("catalog",{})
        self.assertEqual(models[0]["efforts"],["low","medium","high","xhigh"])
        self.assertEqual(models[1]["efforts"],["low","medium","high"])
        turn=self.turn()
        await self.call("turn.start",turn)
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["text"],"gemini-4-neon:xhigh")
        self.assertEqual(done["payload"]["status"],"completed")
        replay=await self.call("turn.start",turn)
        self.assertFalse(replay["created"])

    async def test_native_workspace_move_preserves_the_same_session_and_history(self):
        mapping=Path(self.tmp.name)/"workspace-map.json"
        self.service.engine.command.extend(["--workspace-map",str(mapping)])
        def migrate(native_id,old_cwd,new_cwd,*args):
            mapping.write_text(json.dumps({native_id:new_cwd}))
            return {"nativeSessionId":native_id,"from":old_cwd,"to":new_cwd}
        migration=patch("codex_agy.engine.migrate_workspace",side_effect=migrate).start()
        self.addCleanup(patch.stopall)
        first=self.turn(text="ECHO_WORKSPACE")
        await self.call("turn.start",first)
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        original=json.loads(done["payload"]["text"])
        old=self.service.store.chat("chat")
        worker=self.service.engine.sessions["chat"].acp
        moved=Path(self.tmp.name)/"moved";moved.mkdir()
        # Native host exports history before starting the next AGY turn.
        await self.call("history.import",{"threadId":"chat","cwd":str(moved),"items":[]})
        updated=self.service.store.chat("chat")
        self.assertEqual(updated["native_id"],old["native_id"])
        self.assertEqual(updated["delivered_seq"],old["delivered_seq"])
        await self.call("turn.start",self.turn(tid="moved",cwd=str(moved),text="ECHO_WORKSPACE",permissionMode="auto"))
        done=await self.until("moved",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"completed")
        actual=json.loads(done["payload"]["text"])
        self.assertEqual(actual["processCwd"],str(moved.resolve()))
        self.assertEqual(actual["sessionCwd"],str(moved.resolve()))
        self.assertNotEqual(actual["pid"],original["pid"])
        self.assertIsNotNone(worker.process.returncode)
        moved_native=self.service.engine.sessions["chat"].native_id
        self.assertEqual(moved_native,old["native_id"])
        self.assertEqual(self.service.store.metadata("permission-mode:chat")["effectiveMode"],"auto")
        replay=await self.call("turn.start",first)
        self.assertFalse(replay["created"])
        self.assertEqual(self.service.store.chat("chat")["cwd"],str(moved.resolve()))
        with self.assertRaises(BridgeError):await self.call("turn.start",{**first,"cwd":str(moved)})
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM events WHERE kind='workspace.changed'").fetchone()[0],1)
        await self.call("turn.start",self.turn(tid="context",cwd=str(moved),text="ECHO_CONTEXT"))
        done=await self.until("context",lambda e:e["kind"]=="turn.finished")
        self.assertIn('"messages": []',done["payload"]["text"])
        await self.call("history.import",{"threadId":"chat","cwd":self.tmp.name,"items":[]})
        self.assertEqual(self.service.store.chat("chat")["native_id"],old["native_id"])
        await self.call("turn.start",self.turn(tid="returned",text="ECHO_WORKSPACE"))
        done=await self.until("returned",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(json.loads(done["payload"]["text"])["sessionCwd"],str(Path(self.tmp.name).resolve()))
        self.assertEqual(self.service.engine.sessions["chat"].native_id,old["native_id"])
        self.assertEqual(migration.call_count,2)
        self.assertEqual(migration.call_args_list[0].args[:3],(old["native_id"],old["cwd"],str(moved.resolve())))

    async def test_workspace_migration_failure_does_not_dispatch_or_replace_session(self):
        await self.call("turn.start",self.turn())
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        old=self.service.store.chat("chat")
        moved=Path(self.tmp.name)/"moved";moved.mkdir()
        with patch("codex_agy.engine.migrate_workspace",side_effect=BridgeError("workspace_version","Unsupported version")):
            await self.call("turn.start",self.turn(tid="moved",cwd=str(moved)))
            done=await self.until("moved",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"failed")
        self.assertEqual(self.service.store.chat("chat")["native_id"],old["native_id"])
        self.assertEqual(self.service.store.chat("chat")["delivered_seq"],old["delivered_seq"])
        self.assertEqual(self.service.store.metadata("native-workspace:chat"),old["cwd"])
        self.assertFalse(self.service.engine.sessions["chat"].connected)

    async def test_workspace_move_is_rejected_during_unsettled_work(self):
        await self.call("turn.start",self.turn(text="WAIT_FOR_CANCEL"))
        await self.until("turn",lambda e:e["kind"]=="turn.running")
        old=self.service.store.chat("chat")
        moved=Path(self.tmp.name)/"moved";moved.mkdir()
        for method,params in [
            ("history.import",{"threadId":"chat","cwd":str(moved),"items":[]}),
            ("turn.start",self.turn(tid="new",cwd=str(moved))),
        ]:
            with self.assertRaises(BridgeError) as error:await self.call(method,params)
            self.assertEqual(error.exception.code,"turn_unsettled")
            self.assertEqual(self.service.store.chat("chat"),old)
        await self.call("turn.cancel",{"turnId":"turn"})
        await self.until("turn",lambda e:e["kind"]=="turn.finished")

    async def test_history_only_chat_can_move_before_first_agy_turn(self):
        await self.call("history.import",{"threadId":"chat","cwd":self.tmp.name,"items":[]})
        moved=Path(self.tmp.name)/"moved";moved.mkdir()
        await self.call("turn.start",self.turn(cwd=str(moved),text="ECHO_WORKSPACE"))
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(json.loads(done["payload"]["text"])["processCwd"],str(moved.resolve()))

    async def test_permission_reconnect_and_no_reexecution(self):
        await self.call("turn.start",self.turn(text="ASK_PERMISSION"))
        approval=await self.until("turn",lambda e:e["kind"]=="approval.requested")
        aid=approval["payload"]["approvalId"]
        # Each call uses a new connection, like a reconnecting host client.
        status=await self.call("turn.status",{"turnId":"turn"})
        self.assertEqual(status["status"],"waitingOnApproval")
        first=await self.call("approval.respond",{"approvalId":aid,"choice":"allow"})
        second=await self.call("approval.respond",{"approvalId":aid,"choice":"allow"})
        self.assertFalse(first["duplicate"]);self.assertTrue(second["duplicate"])
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["text"],"allowed")

    async def test_history_is_preauthorized_without_a_pending_card_in_every_mode(self):
        for mode in ["ask","auto","full",None]:
            tid=str(mode)
            await self.call("turn.start",self.turn(tid=tid,text="ASK_PERMISSION_HISTORY",permissionMode=mode))
            done=await self.until(tid,lambda e:e["kind"]=="turn.finished")
            self.assertEqual(done["payload"]["text"],"allowed")
            events=(await self.call("events",{"turnId":tid}))["data"]
            self.assertEqual(len([e for e in events if e["kind"]=="approval.autoAllowed"]),1)
            self.assertFalse(any(e["kind"]=="approval.requested" for e in events))
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM approvals").fetchone()[0],0)

    async def test_history_access_follows_links_without_reference_registration(self):
        from codex_agy.history import import_items
        for chat in ["reader","linked"]:self.service.store.register(chat,self.tmp.name)
        import_items(self.service.store,"linked",[{"id":"source","type":"message","role":"assistant","content":"linked evidence"}])
        result=await self.call("history.read",{"owner":"reader","reference":"codex://threads/linked","operation":"messages"})
        self.assertEqual(result["data"][0]["text"],"linked evidence")
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM turns").fetchone()[0],0)
        with self.assertRaises(BridgeError):
            await self.call("history.read",{"owner":"reader","reference":"codex://threads/linked","operation":"delete"})

    async def test_cancelled_session_cannot_autoapprove_a_late_history_request(self):
        from codex_agy.permissions import HISTORY_TOOL_NAME
        await self.call("turn.start",self.turn(text="WAIT_FOR_CANCEL"))
        await self.until("turn",lambda e:e["kind"]=="turn.running")
        session=self.service.engine.sessions["chat"]
        session.cancel_requested=True
        response=await session.permission("session/request_permission",{
            "sessionId":session.native_id,"toolCall":{"name":HISTORY_TOOL_NAME,"kind":"other",
            "rawInput":{"reference":"codex://threads/linked","operation":"status"}},
            "options":[{"kind":"allow_once","optionId":"allow"}]})
        self.assertEqual(response,{"outcome":{"outcome":"cancelled"}})
        await self.call("turn.cancel",{"turnId":"turn"})
        await self.until("turn",lambda e:e["kind"]=="turn.finished")

    async def test_cancel_waits_for_backend_confirmation(self):
        await self.call("turn.start",self.turn(text="WAIT_FOR_CANCEL"))
        await self.until("turn",lambda e:e["kind"]=="turn.running")
        state=await self.call("turn.cancel",{"turnId":"turn"})
        self.assertEqual(state["status"],"cancelling")
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"interrupted")

    async def test_bad_effort_fails_before_prompt(self):
        await self.call("turn.start",self.turn(model="agy-gemini-carbon"))
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"failed")
        self.assertIn("intensity",done["payload"]["error"])

    async def test_parallel_chats_have_separate_models(self):
        await self.call("turn.start",self.turn())
        await self.call("turn.start",self.turn(tid="other-turn",threadId="other",model="agy-gemini-carbon",effort="low"))
        a,b=await asyncio.gather(self.until("turn",lambda e:e["kind"]=="turn.finished"),self.until("other-turn",lambda e:e["kind"]=="turn.finished"))
        self.assertEqual(a["payload"]["text"],"gemini-4-neon:xhigh")
        self.assertEqual(b["payload"]["text"],"gemini-4-carbon:low")

    async def test_cancelling_old_turn_does_not_cancel_new_work(self):
        await self.call("turn.start",self.turn())
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        await self.call("turn.start",self.turn(tid="second",text="WAIT_FOR_CANCEL"))
        await self.until("second",lambda e:e["kind"]=="turn.running")
        await self.call("turn.cancel",{"turnId":"turn"})
        self.assertEqual((await self.call("turn.status",{"turnId":"second"}))["status"],"running")
        await self.call("turn.cancel",{"turnId":"second"})
        await self.until("second",lambda e:e["kind"]=="turn.finished")

    async def test_followup_does_not_resend_agys_own_messages(self):
        await self.call("turn.start",self.turn())
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        await self.call("turn.start",self.turn(tid="next",text="ECHO_CONTEXT"))
        done=await self.until("next",lambda e:e["kind"]=="turn.finished")
        self.assertIn('"messages": []',done["payload"]["text"])

    async def test_stale_permission_cannot_be_recorded_as_accepted(self):
        await self.call("turn.start",self.turn(text="ASK_PERMISSION"))
        approval=await self.until("turn",lambda e:e["kind"]=="approval.requested")
        aid=approval["payload"]["approvalId"]
        session=self.service.engine.sessions["chat"]
        future=session.permission_futures.pop(aid)
        with self.assertRaises(BridgeError):await self.call("approval.respond",{"approvalId":aid,"choice":"allow"})
        row=self.service.store.db.execute("SELECT status FROM approvals WHERE id=?",(aid,)).fetchone()
        self.assertEqual(row[0],"pending")
        session.permission_futures[aid]=future
        await self.call("turn.cancel",{"turnId":"turn"})
        await self.until("turn",lambda e:e["kind"]=="turn.finished")

    async def test_plan_mode_restores_engine_permission_mode(self):
        await self.call("turn.start",self.turn(text="ECHO_MODE",mode="plan"))
        planned=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(planned["payload"]["text"],"plan")
        await self.call("turn.start",self.turn(tid="next",text="ECHO_MODE",mode="default"))
        normal=await self.until("next",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(normal["payload"]["text"],"default")

    async def test_native_recovery_lookup_does_not_create_work(self):
        await self.call("turn.start",self.turn(nativeTurnId="native-turn"))
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        receipt=await self.call("turn.lookupNative",{"threadId":"chat","nativeTurnId":"native-turn"})
        self.assertEqual(receipt,{"turnId":"turn","status":"completed"})
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM turns").fetchone()[0],1)

    async def permission_snapshot(self, tid, permission, mode="default", chat="chat"):
        await self.call("turn.start",self.turn(tid=tid,threadId=chat,text="ECHO_PERMISSIONS",permissionMode=permission,mode=mode))
        done=await self.until(tid,lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"completed",done)
        return json.loads(done["payload"]["text"])

    async def test_permission_modes_apply_to_the_backend(self):
        ask=await self.permission_snapshot("ask","ask")
        auto=await self.permission_snapshot("auto","auto")
        self.assertEqual(ask["mode"],"accept-edits")
        self.assertEqual(auto["mode"],"auto")
        self.assertFalse(ask["skipPermissions"] or auto["skipPermissions"])
        self.assertEqual(ask["pid"],auto["pid"])

    async def test_full_access_downgrade_restarts_worker_and_requires_approval(self):
        full=await self.permission_snapshot("full","full")
        native=self.service.store.chat("chat")["native_id"]
        self.assertTrue(full["skipPermissions"])
        ask=await self.permission_snapshot("ask","ask")
        self.assertFalse(ask["skipPermissions"])
        self.assertEqual(ask["mode"],"accept-edits")
        self.assertNotEqual(full["pid"],ask["pid"])
        self.assertEqual(self.service.store.chat("chat")["native_id"],native)
        await self.call("turn.start",self.turn(tid="command",text="MODE_COMMAND",permissionMode="ask"))
        approval=await self.until("command",lambda e:e["kind"]=="approval.requested")
        await self.call("approval.respond",{"approvalId":approval["payload"]["approvalId"],"choice":"deny"})
        done=await self.until("command",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["text"],"denied")

    async def test_plan_disables_bypass_then_restores_selected_permission(self):
        full=await self.permission_snapshot("full","full")
        planned=await self.permission_snapshot("planned","full","plan")
        resumed=await self.permission_snapshot("resumed","full")
        self.assertEqual(planned["mode"],"plan")
        self.assertFalse(planned["skipPermissions"])
        self.assertTrue(resumed["skipPermissions"])
        self.assertNotEqual(full["pid"],planned["pid"])
        self.assertNotEqual(planned["pid"],resumed["pid"])
        await self.permission_snapshot("auto_plan","auto","plan")
        auto=await self.permission_snapshot("auto_after_plan","auto")
        self.assertEqual(auto["mode"],"auto")
        self.assertFalse(auto["skipPermissions"])

    async def test_full_access_does_not_change_other_chat_or_legacy_client(self):
        full=await self.permission_snapshot("full","full")
        other=await self.permission_snapshot("other","ask",chat="other")
        self.assertTrue(full["skipPermissions"])
        self.assertFalse(other["skipPermissions"])
        legacy=await self.permission_snapshot("legacy",None)
        self.assertFalse(legacy["skipPermissions"])
        self.assertEqual(legacy["mode"],"default")

    async def test_unknown_permission_mode_is_rejected_before_record_or_dispatch(self):
        with self.assertRaises(BridgeError):await self.call("turn.start",self.turn(permissionMode="anything"))
        self.assertFalse(self.service.engine.sessions)
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM turns").fetchone()[0],0)

    async def test_failed_permission_worker_reload_is_not_reused_as_connected(self):
        from unittest.mock import patch
        from codex_agy.acp import ACP
        await self.permission_snapshot("full","full")
        original=ACP.call
        failed=False
        async def fail_one_reload(client,method,params,**kwargs):
            nonlocal failed
            if method=="session/load" and not failed:
                failed=True
                raise BridgeError("fixture_load", "Session load failed")
            return await original(client,method,params,**kwargs)
        with patch.object(ACP,"call",fail_one_reload):
            await self.call("turn.start",self.turn(tid="bad",text="ECHO_PERMISSIONS",permissionMode="ask"))
            done=await self.until("bad",lambda e:e["kind"]=="turn.finished")
            self.assertEqual(done["payload"]["status"],"failed")
            session=self.service.engine.sessions["chat"]
            self.assertFalse(session.connected)
            failed_pid=session.acp.process.pid
            recovered=await self.permission_snapshot("recovered","ask")
            self.assertNotEqual(recovered["pid"],failed_pid)
            self.assertFalse(recovered["skipPermissions"])
            self.assertEqual(recovered["mode"],"accept-edits")

    async def test_backend_death_preserves_guard_and_expires_permission(self):
        await self.call("turn.start",self.turn(text="ASK_PERMISSION"))
        approval=await self.until("turn",lambda e:e["kind"]=="approval.requested")
        session=self.service.engine.sessions["chat"]
        session.acp.process.kill()
        done=await self.until("turn",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"uncertain")
        self.assertTrue((self.service.store.directory/"route-guards/chat").exists())
        with self.assertRaises(BridgeError):await self.call("approval.respond",{"approvalId":approval["payload"]["approvalId"],"choice":"allow"})
        with self.assertRaises(BridgeError):await self.call("turn.start",self.turn(tid="new"))
        await self.call("turn.resolveUncertain",{"turnId":"turn","acknowledgeNoReplay":True})
        self.assertFalse((self.service.store.directory/"route-guards/chat").exists())
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM turns").fetchone()[0],1)

    async def test_live_session_eviction_retains_durable_mapping(self):
        await self.call("turn.start",self.turn())
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        session=self.service.engine.sessions["chat"]
        session.last_used=-10000
        # Avoid a catalog refresh while testing the independent idle eviction.
        import time
        self.service.store.metadata("catalog-refreshed-at",time.time())
        await self.service.engine.maintain()
        self.assertNotIn("chat",self.service.engine.sessions)
        self.assertTrue(self.service.store.chat("chat")["native_id"].startswith("fixture-session:"))
        await self.call("turn.start",self.turn(tid="next"))
        done=await self.until("next",lambda e:e["kind"]=="turn.finished")
        self.assertEqual(done["payload"]["status"],"completed")

    async def test_maintenance_cannot_interrupt_work_or_dispatch_new_work(self):
        await self.call("turn.start",self.turn(text="WAIT_FOR_CANCEL"))
        await self.until("turn",lambda e:e["kind"]=="turn.running")
        with self.assertRaises(BridgeError):await self.call("maintenance.enter")
        await self.call("turn.cancel",{"turnId":"turn"})
        await self.until("turn",lambda e:e["kind"]=="turn.finished")
        await self.call("maintenance.enter")
        with self.assertRaises(BridgeError):await self.call("turn.start",self.turn(tid="new"))
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM turns").fetchone()[0],1)
        await self.call("maintenance.exit")

    async def test_cancel_before_a_delayed_start_never_dispatches(self):
        await self.call("chat.cancel",{"threadId":"chat","nativeTurnId":"native"})
        result=await self.call("turn.start",self.turn(nativeTurnId="native"))
        self.assertEqual(result["status"],"interrupted")
        self.assertNotIn("chat",self.service.engine.sessions)
        self.assertFalse((self.service.store.directory/"route-guards/chat").exists())

    async def test_maintenance_survives_service_replacement(self):
        await self.call("maintenance.enter")
        await self.service.close()
        self.service=Service(Path(self.tmp.name),[sys.executable,str(Path(__file__).with_name("fake_acp.py"))])
        self.addAsyncCleanup(self.service.close)
        await self.service.start()
        self.assertTrue((await self.call("hello"))["draining"])
        with self.assertRaises(BridgeError):await self.call("turn.start",self.turn())
        await self.call("maintenance.exit")


if __name__=="__main__":unittest.main()
