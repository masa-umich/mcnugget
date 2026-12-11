"""Run writer.py through a localhost TCP proxy paced at 100 Mbit/s."""

import asyncio
import os
import sys


async def main(folder):
    loop = asyncio.get_running_loop()
    deadline = 0
    sent = 0

    async def copy(reader, writer, throttle):
        nonlocal deadline, sent
        try:
            while block := await reader.read(65536):
                if throttle:
                    sent += len(block)
                    deadline = (
                        max(deadline, loop.time() - 0.02) + len(block) / 12_500_000
                    )
                    await asyncio.sleep(max(0, deadline - loop.time()))
                writer.write(block)
                await writer.drain()
        except ConnectionResetError:
            # Short-lived client connections can reset after a completed request.
            # Closing the other socket also propagates premature disconnects.
            pass
        finally:
            writer.close()

    async def forward(reader, writer):
        remote, upstream = await asyncio.open_connection("127.0.0.1", 19620)
        await asyncio.gather(copy(reader, upstream, True), copy(remote, writer, False))

    async with await asyncio.start_server(forward, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        env = dict(os.environ, DESTINATION_HOST="127.0.0.1", DESTINATION_PORT=str(port))
        start = loop.time()
        process = await asyncio.create_subprocess_exec(
            "uv", "run", "writer.py", folder, env=env
        )
        status = await process.wait()
        print(f"{sent:,} bytes upstream in {loop.time() - start:.2f}s")
        return status


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
