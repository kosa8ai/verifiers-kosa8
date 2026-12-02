"""A scripted OpenAI-compatible chat model for a no-cost verifiers run: it answers the
code_golf prompts with fixed Python programs. No LLM is called.

    python scripted_model.py 18766
"""

import json
import sys
import time
import uuid

from aiohttp import web

PROGRAMS = {
    "sum of the integers 1 to 100": "print(sum(range(101)))",
    "Fibonacci": "a,b=0,1\nr=[]\nfor _ in range(10):\n    r.append(a);a,b=b,a+b\nprint(*r)",
    "HELLO reversed": "print('HELLO'[::-1])",
}


def answer_for(messages):
    text = " ".join(m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content")) for m in messages)
    for key, prog in PROGRAMS.items():
        if key in text:
            return f"```python\n{prog}\n```"
    return "```python\nprint('?')\n```"


async def chat(request):
    body = await request.json()
    content = answer_for(body.get("messages", []))
    print("chat request", body.get("model"), "stream" if body.get("stream") else "", flush=True)
    cid, now = f"chatcmpl-{uuid.uuid4().hex[:12]}", int(time.time())
    usage = {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}
    if body.get("stream"):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for delta, fin in (({"role": "assistant", "content": content}, None), ({}, "stop")):
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": now,
                "model": body.get("model"),
                "choices": [{"index": 0, "delta": delta, "finish_reason": fin}],
            }
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        tail = {"id": cid, "object": "chat.completion.chunk", "created": now, "model": body.get("model"), "choices": [], "usage": usage}
        await resp.write(f"data: {json.dumps(tail)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp
    return web.json_response(
        {
            "id": cid,
            "object": "chat.completion",
            "created": now,
            "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": usage,
        }
    )


async def models(request):
    return web.json_response({"object": "list", "data": [{"id": "scripted", "object": "model"}]})


app = web.Application()
app.router.add_post("/v1/chat/completions", chat)
app.router.add_get("/v1/models", models)
web.run_app(app, host="127.0.0.1", port=int(sys.argv[1]), print=None)
