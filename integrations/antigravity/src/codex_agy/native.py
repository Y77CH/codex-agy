"""Codex's public app-server protocol, used only for explicitly scoped history reads."""
import asyncio
import contextlib
import json
import os
import time

from .acp import MAX_FRAME
from .errors import BridgeError
from .history import import_items


class AppServer:
    def __init__(self, command, *, env=None, human_approval=False):
        self.command=command
        self.env=env
        self.human_approval=human_approval
        self.process=None
        self.pending={}
        self.events=asyncio.Queue()
        self.sequence=0
        self.reader=None
        self.stderr=None

    async def start(self):
        self.process=await asyncio.create_subprocess_exec(*self.command,env=self.env,
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,limit=MAX_FRAME)
        self.reader=asyncio.create_task(self._read())
        self.stderr=asyncio.create_task(self._discard_stderr())
        await self.call("initialize",{"clientInfo":{"name":"codex_agy_history","version":"1.0.0"},"capabilities":{"experimentalApi":True,"requiredHumanApproval":self.human_approval}})
        await self.send({"method":"initialized"})

    async def _discard_stderr(self):
        while await self.process.stderr.read(4096):pass

    async def _read(self):
        try:
            while line:=await self.process.stdout.readline():
                value=json.loads(line)
                if "method" in value:await self.events.put(value)
                elif (future:=self.pending.get(value.get("id"))) and not future.done():
                    if "error" in value:future.set_exception(BridgeError("native_rpc",str(value["error"].get("message","Native history read failed"))))
                    else:future.set_result(value.get("result"))
        except (ValueError,ConnectionError):pass
        finally:
            for future in self.pending.values():
                if not future.done():future.set_exception(BridgeError("native_disconnected","Codex history service disconnected"))

    async def send(self,value):
        self.process.stdin.write((json.dumps(value)+"\n").encode());await self.process.stdin.drain()

    async def call(self,method,params=None,timeout=40):
        self.sequence+=1;rid=self.sequence
        future=asyncio.get_running_loop().create_future();self.pending[rid]=future
        try:
            await self.send({"id":rid,"method":method,"params":params or {}})
            return await asyncio.wait_for(future,timeout)
        finally:self.pending.pop(rid,None)

    async def close(self):
        if self.process and self.process.returncode is None:
            self.process.stdin.close()
            try:await asyncio.wait_for(self.process.wait(),5)
            except TimeoutError:
                self.process.terminate()
                try:await asyncio.wait_for(self.process.wait(),3)
                except TimeoutError:self.process.kill();await self.process.wait()
        for task in [self.reader,self.stderr]:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):await task


def normalize(entry):
    item=entry["item"]
    kind=item.get("type")
    if kind in {"reasoning","contextCompaction"}:return None
    if kind=="agentMessage":
        value={"type":"message","id":item["id"],"role":"assistant","content":[{"type":"output_text","text":item.get("text","")}]}
    elif kind=="userMessage":
        value={"type":"message","id":item["id"],"role":"user","content":item.get("content",[])}
    else:value=item
    if value.get("type")=="message":value["_codex_agy_source"]="app-server"
    return {"item":value,"turnId":entry.get("turnId")}


class NativeHistory:
    """No thread creation, resume, turn start, inference, or automatic approvals."""
    def __init__(self, binary, store, *, env=None):
        self.binary=binary
        self.store=store
        self.env=env
        self.fetched={}
        self.locks={}

    async def refresh(self, target, owner):
        if not self.binary:return
        async with self.locks.setdefault(target,asyncio.Lock()):
            if time.monotonic()-self.fetched.get(target,-1e12)<30:return
            env=dict(os.environ if self.env is None else self.env)
            for key in ["CODEX_AGY_SOCKET","CODEX_AGY_CATALOG"]:env.pop(key,None)
            client=AppServer([str(self.binary),"app-server"],env=env)
            try:
                await client.start()
                thread=(await client.call("thread/read",{"threadId":target}))["thread"]
                existing=self.store.db.execute("SELECT 1 FROM chats WHERE id=?",(target,)).fetchone()
                if not existing:self.store.register(target,self.store.chat(owner)["cwd"],placeholder=True)
                self.store.metadata("native-reference:"+target,{"cwd":thread.get("cwd"),"forkedFromId":thread.get("forkedFromId")})
                cursor=None
                while True:
                    page=await client.call("thread/items/list",{"threadId":target,"limit":100,"cursor":cursor,"sortDirection":"asc"})
                    records=[record for entry in page["data"] if (record:=normalize(entry)) is not None]
                    import_items(self.store,target,records)
                    cursor=page.get("nextCursor")
                    if not cursor:break
                self.fetched[target]=time.monotonic()
            finally:await client.close()
