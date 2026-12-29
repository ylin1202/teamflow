"""Local SMTP server that waits BENCH_DELAY_MS before accepting each message.

It speaks enough SMTP for smtplib, discards every message and relays nothing.
The non-standard XCOUNT command returns how many messages were accepted.
"""
import asyncio
import os

DELAY = int(os.environ["BENCH_DELAY_MS"]) / 1000
accepted = 0


async def handle(reader, writer):
    global accepted

    async def reply(line):
        writer.write(line.encode() + b"\r\n")
        await writer.drain()

    try:
        await reply("220 bench ESMTP")
        while line := await reader.readline():
            command = line.strip().upper()
            if command == b"DATA":
                await reply("354 go ahead")
                while (await reader.readline()).rstrip(b"\r\n") != b".":
                    pass
                await asyncio.sleep(DELAY)
                accepted += 1
                await reply("250 accepted")
            elif command == b"XCOUNT":
                await reply(f"250 {accepted}")
            elif command == b"QUIT":
                await reply("221 bye")
                break
            else:
                await reply("250 ok")
    except ConnectionError:
        pass
    finally:
        writer.close()


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 1025, backlog=1024)
    async with server:
        await server.serve_forever()


asyncio.run(main())
