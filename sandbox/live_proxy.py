"""Egress gate of WEAVE's live-test lane. The live container sits on an internal Docker network with no route out; this
proxy is its only way to the internet, and it opens HTTPS tunnels (CONNECT host:443) to the hosts named on its command
line and nothing else. Plain HTTP, other ports and other hosts get 403. Standard library only.

    python live_proxy.py api.github.com uploads.github.com
"""
import asyncio
import sys

ALLOWED = {h.lower() for h in sys.argv[1:]}


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def handle(reader, writer):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or port != "443" or host.lower() not in ALLOWED:
            print(f"denied {method} {target}", flush=True)
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, 443), 30)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        print(f"tunnel {host}:443", flush=True)
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
    except (ValueError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        writer.close()


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 3128)
    print(f"live proxy on :3128, allowed: {sorted(ALLOWED)}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
