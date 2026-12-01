# -*- coding: utf-8 -*-
"""
Unit test suite cho Giai đoạn 6:
Kiểm chứng sửa triệt để Race Condition trộn luồng LLM/TTS & Backlog ASR khi gọi Tool.
"""

import asyncio
import os
import queue
import sys
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

SERVER_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVER_ROOT not in sys.path:
    sys.path.insert(0, SERVER_ROOT)

from config.logger import setup_logging

# Khởi tạo logging trước khi asyncio event loop chạy (tránh lỗi asyncio.run trong async test)
_TEST_LOGGER = setup_logging()

from core.connection import ConnectionHandler
from core.handle.abortHandle import handleAbortMessage
from core.handle.receiveAudioHandle import handleAudioMessage, startToChat
from core.handle.sendAudioHandle import send_stt_message
from core.providers.tts.base import TTSProviderBase
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from plugins_func.register import Action, ActionResponse


class _DummyStreamTTS(TTSProviderBase):
    def __init__(self, conn):
        super().__init__({"output_dir": "tmp/"}, delete_audio_file=True)
        self.conn = conn
        self.spoken_segments = []

    def generate_filename(self, extension=".wav"):
        return "tmp/dummy.wav"

    async def text_to_speak(self, text, output_file):
        return b""

    def to_tts_stream(self, text, opus_handler=None):
        self.spoken_segments.append((self.current_sentence_id, text))


def _drain_text_queue(q: queue.Queue):
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            break
    return items


class TestTurnRaceCondition(unittest.TestCase):
    def _build_handler(self):
        cfg = {
            "intent_type": "function_call",
            "voiceprint": {},
            "exit_commands": ["bye"],
            "read_config_from_api": False,
            "features": {"emoji": False},
            "tool_call_timeout": 5,
        }
        handler = ConnectionHandler(
            cfg,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            None,
            MagicMock(),
        )
        handler.intent_type = "function_call"
        handler.session_id = "sess-race-01"
        handler.features = {"emoji": False}
        handler.tts = MagicMock()
        handler.tts.tts_text_queue = queue.Queue()
        handler.tts.tts_audio_queue = queue.Queue()
        handler.websocket = MagicMock()
        handler.websocket.send = AsyncMock()
        handler.func_handler = MagicMock()
        handler.func_handler.finish_init = True
        handler.func_handler.init_event = threading.Event()
        handler.func_handler.init_event.set()
        handler.func_handler.get_functions.return_value = [
            {
                "type": "function",
                "function": {
                    "name": "vn_market_lookup",
                    "description": "Tra cứu giá vàng",
                },
            }
        ]
        return handler

    def test_overlapping_turn_during_slow_tool_call_never_interleaves(self):
        """
        Tái hiện đúng kịch bản 01/12/2026:
        - Turn 1 gọi tool MCP chậm.
        - Giữa lúc Turn 1 chờ tool, handleAbortMessage + Turn 2 bắt đầu và reset client_abort=False.
        - Turn 1 tỉnh dậy KHÔNG được ghi dialogue, KHÔNG được cướp sentence_id Turn 2,
          và TTS queue chỉ chứa duy nhất câu trả lời sạch của Turn 2.
        """
        handler = self._build_handler()
        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        handler.loop = loop

        turn1_tool_started = threading.Event()
        turn1_tool_release = threading.Event()

        async def fake_tool_call(conn, tool_call_data):
            call_id = tool_call_data["id"]
            if call_id == "tc_turn1":
                turn1_tool_started.set()
                await asyncio.to_thread(turn1_tool_release.wait, 2.0)
                return ActionResponse(action=Action.REQLLM, result="Vang SJC 134.9")
            return ActionResponse(action=Action.REQLLM, result="Vang SJC 134.9")

        handler.func_handler.handle_llm_function_call = fake_tool_call

        def fake_llm_response(session_id, dialogue, functions=None, **kwargs):
            last_msg = dialogue[-1]
            role = last_msg.get("role")
            content = last_msg.get("content", "")
            if role == "user" and "SGC" in content:
                tc1 = MagicMock()
                tc1.index = 0
                tc1.id = "tc_turn1"
                tc1.function.name = "vn_market_lookup"
                tc1.function.arguments = '{"asset_type":"gold"}'
                return [("", [tc1])]
            if role == "user" and "Đó là đúng rồi" in content:
                tc2 = MagicMock()
                tc2.index = 0
                tc2.id = "tc_turn2"
                tc2.function.name = "vn_market_lookup"
                tc2.function.arguments = '{"asset_type":"gold"}'
                return [("", [tc2])]
            if role == "tool":
                tid = last_msg.get("tool_call_id")
                if tid == "tc_turn1":
                    return [("LỖI_NẾU_LỌT_TURN1_ĐÂY ", None), ("ĐÁP_ÁN_CŨ", None)]
                return [("Vàng SJC hiện mua vào ", None), ("130,40 triệu.", None)]
            return []

        handler.llm.response_with_functions = fake_llm_response

        try:
            t1 = threading.Thread(
                target=handler.chat,
                args=("giá vàng SGC hiện tại đang là bao nhiêu",),
                daemon=True,
            )
            t1.start()
            self.assertTrue(turn1_tool_started.wait(timeout=2.0))

            # Turn 2 chen ngang đúng lúc Turn 1 kẹt chờ tool: abort -> reset client_abort=False -> start Turn 2
            asyncio.run_coroutine_threadsafe(handleAbortMessage(handler), loop).result(timeout=2.0)
            handler.client_abort = False

            t2 = threading.Thread(
                target=handler.chat,
                args=("Đó là đúng rồi",),
                daemon=True,
            )
            t2.start()
            t2.join(timeout=3.0)
            turn2_sentence_id = handler.sentence_id

            # Cho phép Turn 1 thoát future.result() sau khi Turn 2 đã chạy
            turn1_tool_release.set()
            t1.join(timeout=3.0)

            queued = _drain_text_queue(handler.tts.tts_text_queue)
            text_chunks = [
                m.content_detail for m in queued if m.content_type == ContentType.TEXT
            ]
            combined = "".join(text_chunks)
            self.assertIn("Vàng SJC hiện mua vào 130,40 triệu.", combined)
            self.assertNotIn("LỖI_NẾU_LỌT_TURN1_ĐÂY", combined)
            self.assertNotIn("ĐÁP_ÁN_CŨ", combined)
            self.assertTrue(all(m.sentence_id == turn2_sentence_id for m in queued))

            roles = [m.role for m in handler.dialogue.dialogue]
            self.assertNotIn("tc_turn1", str([m.tool_call_id for m in handler.dialogue.dialogue]))
            self.assertEqual(roles.count("assistant"), 2)  # 1 tool_call + 1 final text
        finally:
            turn1_tool_release.set()
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=1.0)

    def test_recursive_handle_function_result_never_adopts_new_sentence_id(self):
        """
        Khi _handle_function_result được gọi với sentence_id cũ (turn1_id) nhưng conn.sentence_id
        đã bị ghi đè sang turn2_id, nhánh đệ quy depth=1 phải hủy ngay, tuyệt đối không lấy turn2_id.
        """
        handler = self._build_handler()
        handler.sentence_id = "turn2_id"
        cancel_evt = threading.Event()
        cancel_evt.set()

        with patch.object(handler, "chat", wraps=handler.chat) as spy_chat:
            handler._handle_function_result(
                [
                    (
                        ActionResponse(action=Action.REQLLM, result="ok"),
                        {"id": "tc1", "name": "vn_market_lookup", "arguments": "{}"},
                    )
                ],
                depth=0,
                sentence_id="turn1_id",
                cancel_event=cancel_evt,
            )
            spy_chat.assert_not_called()
            self.assertEqual(handler.dialogue.dialogue, [])


class TestASRBacklogAndTTSIsolation(unittest.IsolatedAsyncioTestCase):
    def _build_audio_handler(self):
        cfg = {"end_prompt": {}, "exit_commands": [], "read_config_from_api": False}
        with patch("core.connection.setup_logging", return_value=_TEST_LOGGER):
            handler = ConnectionHandler(cfg, MagicMock(), MagicMock(), MagicMock(), None, MagicMock())
        handler.vad = MagicMock()
        handler.asr = MagicMock()
        handler.websocket = MagicMock()
        handler.websocket.send = AsyncMock()
        return handler

    async def test_send_stt_drains_asr_backlog_and_blocks_late_frames_in_half_duplex(self):
        """
        Chế độ nửa song công (client_aec=False, auto):
        - send_stt_message phải xả sạch audio tồn trong asr_audio_queue, tắt client_is_listening, reset_audio_states.
        - handleAudioMessage sau đó nếu nhận gói trễ không được nạp vào conn.asr.receive_audio.
        """
        handler = self._build_audio_handler()
        handler.client_aec = False
        handler.client_listen_mode = "auto"
        handler.client_is_listening = True
        handler.client_have_voice = True
        handler.asr_audio = [b"old_pcm"] * 10
        for i in range(60):
            handler.asr_audio_queue.put(b"stale_frame_" + bytes([i % 256]))

        handler.vad.is_vad = MagicMock(return_value=True)
        handler.asr.receive_audio = AsyncMock()

        await send_stt_message(handler, "giá vàng SJC")

        self.assertTrue(handler.client_is_speaking)
        self.assertFalse(handler.client_is_listening)
        self.assertEqual(handler.asr_audio_queue.qsize(), 0)
        self.assertEqual(handler.asr_audio, [])

        await handleAudioMessage(handler, b"\x01" * 640)
        handler.asr.receive_audio.assert_not_awaited()

    async def test_barge_in_preserved_when_client_aec_enabled(self):
        """Khi client_aec=True: KHÔNG xóa quyền nghe liên tục, barge-in khi speaking vẫn hoạt động."""
        handler = self._build_audio_handler()
        handler.client_aec = True
        handler.client_listen_mode = "auto"
        handler.client_is_listening = True
        handler.vad.is_vad = MagicMock(return_value=True)
        handler.asr.receive_audio = AsyncMock()

        await send_stt_message(handler, "xin chào")
        self.assertTrue(handler.client_is_speaking)
        self.assertTrue(handler.client_is_listening)

        with patch("core.handle.receiveAudioHandle.handleAbortMessage", new_callable=AsyncMock) as mock_abort:
            await handleAudioMessage(handler, b"\x02" * 640)
            mock_abort.assert_awaited_once()
            handler.asr.receive_audio.assert_awaited_once()

    async def test_tts_provider_isolates_tts_text_buff_by_sentence_id(self):
        """TTSProviderBase phải cô lập tts_text_buff theo sentence_id và loại bỏ chunk mồ côi."""
        conn = MagicMock()
        conn.stop_event = threading.Event()
        conn.client_abort = False
        conn.sentence_id = "turn2"

        tts = _DummyStreamTTS(conn)
        worker = threading.Thread(target=tts.tts_text_priority_thread, daemon=True)
        worker.start()

        try:
            # 1. Chunk mồ côi mang sentence_id='turn2' nhưng chưa có FIRST mở câu -> phải bỏ qua
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn2",
                    sentence_type=SentenceType.MIDDLE,
                    content_type=ContentType.TEXT,
                    content_detail="Rác chưa mở FIRST. ",
                )
            )
            # 2. Mở FIRST ở turn1 rồi đổi sang turn2 trước khi kết thúc -> buffer turn1 phải bị reset sạch
            conn.sentence_id = "turn1"
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn1",
                    sentence_type=SentenceType.FIRST,
                    content_type=ContentType.ACTION,
                )
            )
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn1",
                    sentence_type=SentenceType.MIDDLE,
                    content_type=ContentType.TEXT,
                    content_detail="Câu một chưa dứt ",
                )
            )
            time.sleep(0.05)

            conn.sentence_id = "turn2"
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn2",
                    sentence_type=SentenceType.FIRST,
                    content_type=ContentType.ACTION,
                )
            )
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn1",
                    sentence_type=SentenceType.MIDDLE,
                    content_type=ContentType.TEXT,
                    content_detail="Rác từ turn1. ",
                )
            )
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn2",
                    sentence_type=SentenceType.MIDDLE,
                    content_type=ContentType.TEXT,
                    content_detail="Câu hai sạch sẽ.",
                )
            )
            tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id="turn2",
                    sentence_type=SentenceType.LAST,
                    content_type=ContentType.ACTION,
                )
            )

            deadline = time.monotonic() + 2.0
            while not tts.spoken_segments and time.monotonic() < deadline:
                time.sleep(0.02)

            self.assertEqual(tts.spoken_segments, [("turn2", "Câu hai sạch sẽ")])
        finally:
            conn.stop_event.set()
            worker.join(timeout=2.0)

    async def test_start_to_chat_cancels_previous_active_turn(self):
        """startToChat phải gọi cancel_active_turn trước khi reset client_abort=False và submit turn mới."""
        conn = MagicMock()
        conn.need_bind = False
        conn.max_output_size = 0
        conn.client_is_speaking = True
        conn.client_listen_mode = "manual"
        conn.introduced_speakers = set()
        conn.cancel_active_turn = MagicMock()
        conn.executor = MagicMock()

        with patch("core.handle.receiveAudioHandle.handle_user_intent", new_callable=AsyncMock, return_value=False), \
             patch("core.handle.receiveAudioHandle.send_stt_message", new_callable=AsyncMock):
            await startToChat(conn, "Xin chào")

        conn.cancel_active_turn.assert_called_once()
        self.assertFalse(conn.client_abort)
        conn.executor.submit.assert_called_once_with(conn.chat, "Xin chào")


class TestDirectAnswerStreamingSpacing(unittest.TestCase):
    def test_direct_answer_streaming_preserves_inter_chunk_spaces(self):
        """Stream direct_answer qua _clean_response_garbage không được nuốt dấu cách giữa 2 chunk."""
        cfg = {
            "intent_type": "function_call",
            "voiceprint": {},
            "exit_commands": ["bye"],
            "read_config_from_api": False,
            "features": {"emoji": False},
        }
        handler = ConnectionHandler(cfg, MagicMock(), MagicMock(), MagicMock(), None, MagicMock())
        handler.intent_type = "function_call"
        handler.session_id = "sess-spacing"
        handler.features = {"emoji": False}
        handler.tts = MagicMock()
        handler.tts.tts_text_queue = queue.Queue()
        handler.func_handler = MagicMock()
        handler.func_handler.finish_init = True
        handler.func_handler.init_event = threading.Event()
        handler.func_handler.init_event.set()
        handler.func_handler.get_functions.return_value = []

        # Các delta cắt ngay sau khoảng trắng ("một ", "chừng ") + _DA_STREAM_BUFFER=5
        arg_chunks = [
            '{"response": "Vàng thế giới quy đổi một ',
            'lượng, tức chừng ',
            '4.427 đô la một lượng.',
            '"}',
        ]
        stream_items = []
        for idx, part in enumerate(arg_chunks):
            tc = MagicMock()
            tc.index = 0
            tc.id = "da_1" if idx == 0 else None
            tc.function.name = "direct_answer" if idx == 0 else ""
            tc.function.arguments = part
            stream_items.append(("", [tc]))

        handler.llm.response_with_functions = MagicMock(return_value=stream_items)
        handler.chat("so sánh giá vàng")

        queued = _drain_text_queue(handler.tts.tts_text_queue)
        text = "".join(m.content_detail for m in queued if m.content_type == ContentType.TEXT)
        self.assertEqual(text, "Vàng thế giới quy đổi một lượng, tức chừng 4.427 đô la một lượng.")
        self.assertNotIn("mộtlượng", text)
        self.assertNotIn("tứcchừng", text)
