"""Run with: python examples/embed.py [document-directory-or-pack]"""
import argparse
import asyncio
from pathlib import Path

from wenshu import open_documents


async def chat(directory):
    async with open_documents(directory) as docs:
        session_id = None
        while True:
            try:
                question = input("问题（空行退出）> ").strip()
            except EOFError:
                break
            if not question:
                break
            reply = await docs.ask(question, session_id=session_id)
            session_id = reply.session_id
            print(f"{reply.answer}\n判定 {reply.verification.status} · trace {reply.trace_id}")
            for index, source in enumerate(reply.citations, 1):
                print(f"[{index}] {source.file_name} · {source.section_path}\n{source.snippet}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path(__file__).with_name("service-desk"))
    asyncio.run(chat(parser.parse_args().directory))
