import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from videobot.process import run
from videobot.progress import Progress, UploadFile, bar, download_line, encode_line


class Measurements(unittest.IsolatedAsyncioTestCase):
    def test_sizes_estimates_split_streams_and_missing_total(self):
        history = []
        for line in [
            b"dl|4500000|10000000|NA|NA|NA|avc1|none|downloading",
            b"dl|100|NA|200|NA|NA|none|aac|downloading",
            b"dl|100|NA|NA|5|20|avc1|aac|downloading",
            b"dl|1500000|NA|NA|NA|NA|avc1|aac|downloading",
            b"dl|1|1|NA|NA|NA|avc1|aac|downloading",
            b"dl|1|1|NA|NA|NA|avc1|aac|finished",
            b"warning: https://example.invalid/private",
        ]:
            download_line(line, history.append)
        self.assertEqual(len(history), 6)
        self.assertIn("Видео", history[0])
        self.assertIn("45%", history[0])
        self.assertIn("Звук", history[1])
        self.assertIn("≈", history[1])
        self.assertIn("50%", history[1])
        self.assertIn("25%", history[2])
        self.assertEqual(history[3], "1,5 МБ")
        self.assertIn("99%", history[4])
        self.assertIn("100%", history[5])
        encode_line(b"out_time_us=4200000", 10, history.append)
        self.assertEqual(history[-1], bar(42))

    async def test_real_time_child_pipe_and_cancellation(self):
        got = asyncio.Event()
        with TemporaryDirectory() as td:
            proc = asyncio.create_task(
                run(
                    [sys.executable, "-c", "import time; print('sample',flush=True); time.sleep(20)"],
                    Path(td),
                    8,
                    on_line=lambda line: got.set(),
                )
            )
            try:
                await asyncio.wait_for(got.wait(), 2)
                self.assertFalse(proc.done())
            finally:
                proc.cancel()
                await asyncio.gather(proc, return_exceptions=True)
            self.assertTrue(proc.cancelled())

    async def test_file_writer_reports_bytes_before_confirmation(self):
        history = []
        with TemporaryDirectory() as td:
            path = Path(td) / "test.bin"
            path.write_bytes(b"x" * 131072)
            upload = UploadFile(path, "test.bin", history.append)
            blocks = [chunk async for chunk in upload.read(None)]
            self.assertEqual(sum(map(len, blocks)), 131072)
        self.assertTrue(history[0].startswith(bar(50)))
        self.assertTrue(history[-1].startswith(bar(99)))

    async def test_edits_are_coalesced_and_stop_on_exit(self):
        progress = Progress()
        edit = AsyncMock()
        async with progress.live(edit, interval=0.01):
            for i in range(60):
                progress.report(bar(i))
            await asyncio.sleep(0.05)
            edit.assert_awaited_once_with(bar(59))
            progress.report(bar(75))
            await asyncio.sleep(0.03)
        self.assertEqual(edit.await_count, 2)
        progress.report(bar(80))
        await asyncio.sleep(0.03)
        self.assertEqual(edit.await_count, 2)

    async def test_failed_edit_does_not_break_transfer(self):
        progress = Progress()
        edit = AsyncMock(
            side_effect=TelegramBadRequest(method=EditMessageText(text="x"), message="deleted")
        )
        async with progress.live(edit, interval=0.01):
            progress.report(bar(33))
            await asyncio.sleep(0.04)
        edit.assert_awaited_once()
