"""Bound request bodies independently of Content-Length and multipart parsing."""
from starlette.responses import JSONResponse

class RequestLimit:
    def __init__(self,app,max_bytes=6_000_000):
        self.app=app;self.max_bytes=max_bytes
    async def __call__(self,scope,receive,send):
        if scope["type"]!="http" or scope["method"] in {"GET","HEAD","OPTIONS"}:
            return await self.app(scope,receive,send)
        size=0;chunks=[]
        while True:
            message=await receive()
            if message["type"]=="http.disconnect":return
            chunk=message.get("body",b"");size+=len(chunk)
            if size>self.max_bytes:
                return await JSONResponse({"detail":"Request too large"},413,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})(scope,receive,send)
            chunks.append(chunk)
            if not message.get("more_body",False):break
        body=b"".join(chunks);sent=False
        async def replay():
            nonlocal sent
            if not sent:
                sent=True;return {"type":"http.request","body":body,"more_body":False}
            return await receive()
        return await self.app(scope,replay,send)
