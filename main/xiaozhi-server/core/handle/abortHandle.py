import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
TAG = __name__


async def handleAbortMessage(conn: "ConnectionHandler"):
    conn.logger.bind(tag=TAG).info("Abort message received")
    # 设置成打断状态，会自动打断llm、tts任务
    conn.close_after_chat = False
    conn.client_abort = True
    cancel_fn = getattr(conn, "cancel_active_turn", None)
    if callable(cancel_fn):
        cancel_fn()
    if getattr(conn, "is_playing_music", False):
        conn.is_playing_music = False
        conn.logger.bind(tag=TAG).info("[MEDIA ABORT] ⏹️ Nhận abort -> Hủy cờ is_playing_music (nhạc/đài)")
    conn.clear_queues()
    # 打断客户端说话状态
    await conn.websocket.send(
        json.dumps({"type": "tts", "state": "stop", "session_id": conn.session_id})
    )
    conn.clearSpeakStatus()
    conn.logger.bind(tag=TAG).info("Abort message received-end")
