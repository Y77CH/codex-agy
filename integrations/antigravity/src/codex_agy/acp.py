"""Bounded, multiplexed ACP transport. AGY owns execution and credentials."""

import asyncio
import contextlib
import json
import os

from .errors import BridgeError

MAX_FRAME = 16 * 1024 * 1024


class ACP:
    def __init__(self, command, cwd, on_notification, on_request):
        self.command,self.cwd=command,cwd
        self.on_notification,self.on_request=on_notification,on_request
        self.process=None
        self.pending={}
        self.requests=set()
        self.sequence=0
        self.write_lock=asyncio.Lock()
        self.reader=None
        self.stderr=None
        self.capabilities={}

    async def start(self):
        env=dict(os.environ)
        # Do not give the AGY process Codex API credentials from the caller's environment.
        for key in ["OPENAI_API_KEY","CODEX_API_KEY","CHATGPT_ACCESS_TOKEN"]:env.pop(key,None)
        self.process=await asyncio.create_subprocess_exec(*self.command,cwd=self.cwd,env=env,
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,limit=MAX_FRAME)
        self.reader=asyncio.create_task(self._read())
        self.stderr=asyncio.create_task(self._drain_stderr())
        self.capabilities=await self.call("initialize",{"protocolVersion":1,"clientInfo":{"name":"codex-agy","version":"1.0.0"},
            "clientCapabilities":{"fs":{"readTextFile":False,"writeTextFile":False},"terminal":False}},timeout=30)
        if self.capabilities.get("protocolVersion")!=1:
            raise BridgeError("acp_version", "AGY did not negotiate the supported ACP protocol version")
        return self.capabilities

    async def send(self, message):
        encoded=(json.dumps(message,ensure_ascii=False)+"\n").encode()
        if len(encoded)>MAX_FRAME:raise BridgeError("message_size", "ACP message exceeds the transport limit")
        async with self.write_lock:
            if not self.process or self.process.returncode is not None:raise BridgeError("acp_disconnected", "AGY process is not connected")
            self.process.stdin.write(encoded)
            await self.process.stdin.drain()

    async def notify(self, method, params):
        await self.send({"jsonrpc":"2.0","method":method,"params":params})

    async def call(self, method, params, timeout=30):
        self.sequence+=1
        request_id=self.sequence
        future=asyncio.get_running_loop().create_future()
        self.pending[request_id]=future
        try:
            await self.send({"jsonrpc":"2.0","id":request_id,"method":method,"params":params})
            return await asyncio.wait_for(asyncio.shield(future),timeout) if timeout else await future
        finally:
            self.pending.pop(request_id,None)
            if not future.done():future.cancel()

    async def _drain_stderr(self):
        # AGY can log user content. Never relay its stderr to a shared service log.
        while await self.process.stderr.read(4096):pass

    async def _answer(self, value):
        try:
            result=await self.on_request(value["method"],value.get("params",{}))
            await self.send({"jsonrpc":"2.0","id":value["id"],"result":result})
        except asyncio.CancelledError:
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await self.send({"jsonrpc":"2.0","id":value["id"],"error":{"code":-32603,"message":"Host could not resolve this request"}})

    async def _read(self):
        try:
            while line:=await self.process.stdout.readline():
                value=json.loads(line)
                if "method" in value:
                    if "id" in value:
                        task=asyncio.create_task(self._answer(value));self.requests.add(task);task.add_done_callback(self.requests.discard)
                    else:await self.on_notification(value["method"],value.get("params",{}))
                elif (future:=self.pending.get(value.get("id"))) and not future.done():
                    if "error" in value:
                        future.set_exception(BridgeError("acp_error",str(value["error"].get("message","AGY request failed"))))
                    else:future.set_result(value.get("result",{}))
        except (ValueError,ConnectionError,asyncio.LimitOverrunError,BridgeError,KeyError,TypeError):
            pass
        finally:
            for f in list(self.pending.values()):
                if not f.done():f.set_exception(BridgeError("acp_disconnected", "AGY disconnected before confirming the operation"))

    async def close(self):
        for task in list(self.requests):task.cancel()
        await asyncio.gather(*self.requests,return_exceptions=True)
        if self.process and self.process.returncode is None:
            self.process.stdin.close()
            try:await asyncio.wait_for(self.process.wait(),3)
            except TimeoutError:
                self.process.terminate()
                try:await asyncio.wait_for(self.process.wait(),3)
                except TimeoutError:self.process.kill();await self.process.wait()
        for task in [self.reader,self.stderr]:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):await task
