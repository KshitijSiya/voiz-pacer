"""Health endpoint (GET /health on 127.0.0.1) and the probe the container health check runs.

    python -m pacer.health        # exit 0 = healthy, 1 = not

The old check was `exit 0`, so a pacer with every slot leaked looked green all day.
This one fails when the pod can't do useful work: a worker task died, the DB heartbeat
is stale (other pods are already recovering our rows), or every slot has been busy for
longer than any call can last (= slots leaked).
"""
import asyncio
import json
import os
import sys
import urllib.request
from typing import List, Tuple

DEFAULT_PORT = 8080


def evaluate(dispatcher, pod, tasks: List[asyncio.Task]) -> Tuple[str, List[str]]:
    cfg, now = dispatcher.cfg, dispatcher.clock.now()
    if dispatcher.draining.is_set():
        return "draining", []
    problems = []
    if any(t.done() for t in tasks):
        problems.append("a pacer task exited")
    age = pod.heartbeat_age_s()
    if age is None or age > cfg.pod_dead_after_s:
        problems.append("db heartbeat stale")
    stuck_for = (now - dispatcher.last_slot_release).total_seconds()
    if dispatcher.slots.free == 0 and stuck_for > cfg.dial_timeout_s + 120:
        problems.append(f"all slots busy and none released for {int(stuck_for)}s")
    return ("unhealthy" if problems else "ok"), problems


async def start_server(dispatcher, pod, tasks, port: int) -> asyncio.AbstractServer:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await asyncio.wait_for(reader.readline(), timeout=2)).decode(errors="replace")
            if request_line.split(" ")[1:2] == ["/health"]:
                status, problems = evaluate(dispatcher, pod, tasks)
                code = "503 Service Unavailable" if status == "unhealthy" else "200 OK"
                body = json.dumps({"status": status, "problems": problems, "free_slots": dispatcher.slots.free})
            else:
                code, body = "404 Not Found", "{}"
            writer.write(f"HTTP/1.1 {code}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode())
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    # Loopback only: the ECS health check runs inside the task; nothing else needs to reach it.
    return await asyncio.start_server(handle, "127.0.0.1", port)


def probe(port: int) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
            return 0 if r.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(probe(int(os.getenv("HEALTH_PORT", DEFAULT_PORT))))
