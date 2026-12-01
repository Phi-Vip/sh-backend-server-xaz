import os
import sys
import copy
import json
import re
import uuid
import time
from datetime import datetime
import queue
import asyncio
import threading
import traceback
import subprocess
import websockets
import opuslib_next
import numpy as np

from core.utils.util import (
    extract_json_from_string,
    check_vad_update,
    check_asr_update,
    filter_sensitive_info,
)
from typing import Dict, Any
from collections import deque
from core.utils.modules_initialize import (
    initialize_modules,
    initialize_tts,
    initialize_asr,
)
from core.handle.reportHandle import report, enqueue_tool_report
from core.providers.tts.default import DefaultTTS
from concurrent.futures import ThreadPoolExecutor
from core.utils.dialogue import Message, Dialogue
from core.providers.asr.dto.dto import InterfaceType
from core.handle.textHandle import handleTextMessage
from core.providers.tools.unified_tool_handler import UnifiedToolHandler
from plugins_func.loadplugins import auto_import_modules
from plugins_func.register import Action, ActionResponse, all_function_registry, module_func_map
from core.auth import AuthenticationError
from config.config_loader import get_private_config_from_api
from core.providers.tts.dto.dto import ContentType, TTSMessageDTO, SentenceType
from config.logger import setup_logging, build_module_string, create_connection_logger
from config.manage_api_client import DeviceNotFoundException, DeviceBindException, generate_and_save_chat_title
from core.utils.prompt_manager import PromptManager
from core.utils.voiceprint_provider import VoiceprintProvider
from core.utils.util import get_system_error_response
from core.utils import textUtils


TAG = __name__

auto_import_modules("plugins_func.functions")


class TTSException(RuntimeError):
    pass

# direct_answer 虚拟工具定义
# 不是真实工具，是路由机制：将"调不调工具"的二选一变为"调哪个"的多选，防止小模型误触发真实工具
DIRECT_ANSWER_TOOL = {
    "type": "function",
    "function": {
        "name": "direct_answer",
        "description": "Sử dụng tùy chọn này để trả lời trực tiếp người dùng bằng Tiếng Việt khi yêu cầu không cần gọi công cụ ngoại vi nào khác. Viết toàn bộ câu trả lời bằng Tiếng Việt vào tham số response.",
        "parameters": {
            "type": "object",
            "properties": {
                "response": {
                    "type": "string",
                    "description": "Nội dung phản hồi hoàn chỉnh bằng Tiếng Việt gửi đến người dùng.",
                },
            },
            "required": ["response"],
        },
    },
}


_device_status_cache = {}  # In-memory fast fallback cache {clean_mac: (is_active, expire_at)}
_redis_async_conn = None

async def _get_shared_redis_client():
    global _redis_async_conn
    if _redis_async_conn is None:
        redis_url = os.getenv("REDIS_URL")
        if redis_url:
            try:
                import redis.asyncio as aioredis
                _redis_async_conn = aioredis.from_url(redis_url, encoding="utf-8", decode_responses=True)
            except Exception:
                pass
    return _redis_async_conn

class ConnectionHandler:
    def __init__(
            self,
            config: Dict[str, Any],
            _vad,
            _asr,
            _llm,
            _memory,
            _intent,
            server=None,
    ):
        self.common_config = config
        self.config = copy.deepcopy(config)
        self.session_id = str(uuid.uuid4())
        self.logger = setup_logging()
        self.server = server  # 保存server实例的引用

        self.need_bind = False  # 是否需要绑定设备
        self.bind_completed_event = asyncio.Event()
        self.bind_code = None  # 绑定设备的验证码
        self.last_bind_prompt_time = 0  # 上次播放绑定提示的时间戳(秒)
        self.bind_prompt_interval = 60  # 绑定提示播放间隔(秒)

        self.read_config_from_api = self.config.get("read_config_from_api", False)

        self.websocket: websockets.ServerConnection | None = None
        self.headers = None
        self.device_id = None
        self.user_id = None
        self.client_ip = None
        self.prompt = None
        self.welcome_msg = None
        self.max_output_size = 0
        self.chat_history_conf = 0
        self.audio_format = "opus"
        self.sample_rate = 24000  # 默认采样率，从客户端 hello 消息中动态更新

        # 客户端状态相关
        self.client_abort = False
        self.client_is_speaking = False
        self.client_is_listening = False  # Cờ kiểm soát: Chỉ nạp âm thanh vào ASR khi đã nhận state 'start'
        self.listen_start_time = 0.0       # Thời điểm (monotonic) bắt đầu lắng nghe câu lệnh
        self.client_listen_mode = "auto"
        self.client_aec = False  # 是否启用了服务端AEC
        self.is_playing_music = False  # Cờ đánh dấu thiết bị đang phát nhạc trực tuyến (đóng băng silence timeout)
        self.music_start_time = 0.0    # Thời điểm bắt đầu phát nhạc để làm safeguard

        # 线程任务相关
        self.loop = None  # 在 handle_connection 中获取运行中的事件循环
        self.stop_event = threading.Event()
        self.executor = ThreadPoolExecutor(max_workers=5)

        # 添加上报线程池
        self.report_queue = queue.Queue()
        self.report_thread = None
        # 未来可以通过修改此处，调节asr的上报和tts的上报，目前默认都开启
        self.report_asr_enable = self.read_config_from_api
        self.report_tts_enable = self.read_config_from_api

        # 依赖的组件
        self.vad = None
        self.asr = None
        self.tts = None
        self._asr = _asr
        self._vad = _vad
        self.llm = _llm
        self.memory = _memory
        self.intent = _intent

        # 为每个连接单独管理声纹识别
        self.voiceprint_provider = None

        # vad相关变量
        self.client_audio_buffer = bytearray()
        self.client_have_voice = False
        self.client_voice_window = deque(maxlen=5)
        self.first_activity_time = 0.0  # 记录首次活动的时间（毫秒）
        self.last_activity_time = 0.0  # 统一的活动时间戳（毫秒）
        self.vad_last_voice_time = 0.0  # 记录用户最后一次说话的时间（毫秒）
        self.client_voice_stop = False
        self.last_is_voice = False
        self.speech_frames_count = 0  # Số frame thực tế đạt Prob >= 0.3 trong phiên nói

        # asr相关变量
        # 因为实际部署时可能会用到公共的本地ASR，不能把变量暴露给公共ASR
        # 所以涉及到ASR的变量，需要在这里定义，属于connection的私有变量
        self.asr_audio = []  # 存储PCM帧列表，供VAD和ASR共享
        self.asr_audio_queue = queue.Queue()
        self.recent_opus_packets = deque(maxlen=60)  # Lưu các gói Opus gần nhất cho Dataset Pipeline
        self.dialogue_sniff_packets = []  # Bộ đệm riêng cho Dialogue Audio Sniffer (debug ESP vs STT)
        self.current_speaker = None  # 存储当前说话人
        self.introduced_speakers = set()  # 已"首次引入"的说话人，控制只在首轮带名字
        self.system_introduced_speakers = set()  # 已在 system 注入过身份的说话人，控制 system 身份只首轮出现

        # llm相关变量
        self.dialogue = Dialogue()

        # tts相关变量
        self.sentence_id = None
        # Đồng bộ vòng đời Turn hội thoại & bảo vệ ghi Dialogue / TTS queue
        self._turn_lock = threading.RLock()
        self._dialogue_lock = threading.RLock()
        self._turn_generation = 0
        self._active_turn_cancel_event = None
        # 处理TTS响应没有文本返回
        self.tts_MessageText = ""

        # iot相关变量
        self.iot_descriptors = {}
        self.func_handler = None

        self.cmd_exit = self.config["exit_commands"]

        # 是否在聊天结束后关闭连接
        self.close_after_chat = False
        self.load_function_plugin = False
        self.intent_type = "nointent"

        self.timeout_seconds = (
                int(self.config.get("close_connection_no_voice_time", 40)) + 60
        )  # 在原来第一道关闭的基础上加60秒，进行二道关闭
        self.timeout_task = None

        # {"mcp":true} 表示启用MCP功能
        self.features = None

        # 标记连接是否来自MQTT
        self.conn_from_mqtt_gateway = False

        # 初始化提示词管理器
        self.prompt_manager = PromptManager(self.config, self.logger)

        # 初始化通话状态
        self.calling = False
        # 标记当前是否为来电接听模式
        self.incoming_call = None

    async def handle_connection(self, ws: websockets.ServerConnection):
        try:
            # 获取运行中的事件循环（必须在异步上下文中）
            self.loop = asyncio.get_running_loop()

            # 获取并验证headers
            self.headers = dict(ws.request.headers)
            real_ip = self.headers.get("x-real-ip") or self.headers.get(
                "x-forwarded-for"
            )
            if real_ip:
                self.client_ip = real_ip.split(",")[0].strip()
            else:
                self.client_ip = ws.remote_address[0]
            # Lọc mask thông tin nhạy cảm trước khi ghi log (Task 2.3)
            sanitized_headers = dict(self.headers)
            for k in ("authorization", "Authorization", "api_key", "secret", "cookie", "Cookie"):
                if k in sanitized_headers:
                    val = str(sanitized_headers[k])
                    if val.lower().startswith("bearer "):
                        sanitized_headers[k] = "Bearer ***"
                    else:
                        sanitized_headers[k] = "***"
            self.logger.bind(tag=TAG).info(
                f"{self.client_ip} conn - Headers: {sanitized_headers}"
            )

            self.device_id = self.headers.get("device-id", None)
            if not self.user_id and hasattr(ws, "authenticated_user_id"):
                self.user_id = ws.authenticated_user_id

            # 认证通过,继续处理
            self.websocket = ws

            # 检查是否来自MQTT连接
            request_path = ws.request.path
            self.conn_from_mqtt_gateway = request_path.endswith("?from=mqtt_gateway")
            if self.conn_from_mqtt_gateway:
                self.logger.bind(tag=TAG).info("连接来自:MQTT网关")

            # 初始化活动时间戳
            self.first_activity_time = time.time() * 1000
            self.last_activity_time = time.time() * 1000

            # 启动超时检查任务
            self.timeout_task = asyncio.create_task(self._check_timeout())

            # 启动AEC缓存清理任务
            self._aec_cache_cleanup_task = asyncio.create_task(self._check_aec_cache_expiry())

            self.welcome_msg = self.config["xiaozhi"]
            self.welcome_msg["session_id"] = self.session_id

            # 从配置中读取采样率
            self.sample_rate = self.welcome_msg["audio_params"]["sample_rate"]
            self.logger.bind(tag=TAG).info(f"配置输出音频采样率为: {self.sample_rate}")

            # 在后台初始化配置和组件（完全不阻塞主循环）
            asyncio.create_task(self._background_initialize())

            try:
                async for message in self.websocket:
                    await self._route_message(message)
            except websockets.exceptions.ConnectionClosed:
                self.logger.bind(tag=TAG).info("客户端断开连接")

        except AuthenticationError as e:
            self.logger.bind(tag=TAG).error(f"Authentication failed: {str(e)}")
            return
        except Exception as e:
            stack_trace = traceback.format_exc()
            self.logger.bind(tag=TAG).error(f"Connection error: {str(e)}-{stack_trace}")
            return
        finally:
            try:
                await self._save_and_close(ws)
            except Exception as final_error:
                self.logger.bind(tag=TAG).error(f"最终清理时出错: {final_error}")
                # 确保即使保存记忆失败，也要关闭连接
                try:
                    await self.close(ws)
                except Exception as close_error:
                    self.logger.bind(tag=TAG).error(
                        f"强制关闭连接时出错: {close_error}"
                    )

    async def _save_and_close(self, ws):
        """保存记忆并关闭连接"""
        try:
            # 守护线程1：独立生成标题（不依赖记忆模型）
            # 仅在服务端开启 chat_history 上报时才触发标题生成，
            # 否则服务端无法按 session_id 反查到对应的 agent/chat_history，
            # 会抛出"智能体未找到"错误
            if self.session_id and self.chat_history_conf != 0:
                def generate_title_task():
                    try:
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        loop.run_until_complete(
                            generate_and_save_chat_title(self.session_id)
                        )
                    except Exception as e:
                        self.logger.bind(tag=TAG).error(f"生成标题失败: {e}")
                    finally:
                        try:
                            loop.close()
                        except Exception:
                            pass

                threading.Thread(target=generate_title_task, daemon=True).start()

            # 守护线程2：走老流程记忆保存（仅记忆，不含标题）
            if self.memory:
                # 使用线程池异步保存记忆
                def save_memory_task():
                    try:
                        # 创建新事件循环（避免与主循环冲突）
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        loop.run_until_complete(
                            self.memory.save_memory(
                                self.dialogue.dialogue, self.session_id
                            )
                        )
                    except Exception as e:
                        self.logger.bind(tag=TAG).error(f"保存记忆失败: {e}")
                    finally:
                        try:
                            loop.close()
                        except Exception:
                            pass

                # 启动线程保存记忆，不等待完成
                threading.Thread(target=save_memory_task, daemon=True).start()
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"保存记忆失败: {e}")
        finally:
            # 立即关闭连接，不等待记忆保存完成
            try:
                await self.close(ws)
            except Exception as close_error:
                self.logger.bind(tag=TAG).error(
                    f"保存记忆后关闭连接失败: {close_error}"
                )

    async def _discard_message_with_bind_prompt(self):
        """丢弃消息并检查是否需要播放绑定提示"""
        current_time = time.time()
        # 检查是否需要播放绑定提示
        if current_time - self.last_bind_prompt_time >= self.bind_prompt_interval:
            self.last_bind_prompt_time = current_time
            # 复用现有的绑定提示逻辑
            from core.handle.receiveAudioHandle import check_bind_device

            asyncio.create_task(check_bind_device(self))

    async def _route_message(self, message):
        """消息路由"""
        # 检查是否已经获取到真实的绑定状态
        if not self.bind_completed_event.is_set():
            # 还没有获取到真实状态，等待直到获取到真实状态或超时
            try:
                await asyncio.wait_for(self.bind_completed_event.wait(), timeout=1)
            except asyncio.TimeoutError:
                # 超时仍未获取到真实状态，丢弃消息
                await self._discard_message_with_bind_prompt()
                return

        # Kiểm tra nhanh trạng thái CSDL nếu thiết bị bị xóa trong lúc đang kết nối (Safety Net Fallback)
        if not self.need_bind:
            now_time = time.time()
            if now_time - getattr(self, "_last_db_auth_check", 0) > 3.0:
                self._last_db_auth_check = now_time
                if not self._is_speaker_active_in_db(self.device_id):
                    self.logger.bind(tag=TAG).warning(f"⚠️ [SAFETY NET] Phát hiện Loa {self.device_id} vừa bị hủy liên kết khỏi CSDL!")
                    self.need_bind = True

        # 已经获取到真实状态，检查是否需要绑定
        if self.need_bind:
            # Gửi gói tin system unlink cho firmware để OLED hiển thị màn hình Unlinked và phát cảnh báo
            target_ws = getattr(self, "websocket", None)
            if target_ws and hasattr(target_ws, "send"):
                import json
                try:
                    unlink_pkt = json.dumps({
                        "type": "system",
                        "command": "unlink",
                        "message": "Thiết bị chưa được kích hoạt hoặc đã bị hủy liên kết."
                    })
                    res = target_ws.send(unlink_pkt)
                    if asyncio.iscoroutine(res):
                        await res
                    await asyncio.sleep(0.15)
                except Exception:
                    pass
            # 需要绑定，丢弃消息
            await self._discard_message_with_bind_prompt()
            # Tự động ngắt kết nối WebSocket sau 2 giây để Loa quay về bái danh nhận PIN
            asyncio.create_task(self._close_after_delay(2.0, code=4001, reason="Device Unlinked"))
            return

        # 不需要绑定，继续处理消息

        if isinstance(message, str):
            await handleTextMessage(self, message)
        elif isinstance(message, bytes):
            self.recent_opus_packets.append(message)
            if self.vad is None or self.asr is None:
                return

            now_mono = time.monotonic()
            self._audio_packet_count = getattr(self, "_audio_packet_count", 0) + 1
            if now_mono - getattr(self, "_last_audio_meter_time", 0.0) >= 2.0:
                dt = now_mono - getattr(self, "_last_audio_meter_time", now_mono)
                rate = self._audio_packet_count / dt if dt > 0 else 0
                self.logger.bind(tag=TAG).info(
                    f"[NET AUDIO] 📦 Nhận từ client: {rate:.1f} pkt/s | listening={getattr(self, 'client_is_listening', False)} | queue_size={self.asr_audio_queue.qsize()} | client_speaking={self.client_is_speaking}"
                )
                self._audio_packet_count = 0
                self._last_audio_meter_time = now_mono

            # Nếu thiết bị chưa ở trạng thái nghe câu lệnh (state: "start"),
            # hoàn toàn loại bỏ âm thanh này khỏi ASR/VAD (chỉ lưu trong recent_opus_packets cho Dataset).
            if not getattr(self, "client_is_listening", False):
                if now_mono - getattr(self, "_last_audio_gated_log", 0.0) >= 2.0:
                    self._last_audio_gated_log = now_mono
                    self.logger.bind(tag=TAG).warning(
                        f"[AUDIO GATED] 🚫 Gói âm thanh ({len(message)}B Opus) bị chặn vì client_is_listening=False (Server chưa nhận lệnh 'listen start' từ thiết bị)"
                    )
                return

            # 处理来自MQTT网关的音频包
            if self.conn_from_mqtt_gateway and len(message) >= 16:
                handled = await self._process_mqtt_audio_message(message)
                if handled:
                    return

            # [HOOK SNIFFER]: Hứng gói Opus song song phục vụ debug nếu cờ bật
            if hasattr(self, "dialogue_sniff_packets"):
                from core.utils.dialogue_recorder import get_dialogue_recorder
                if get_dialogue_recorder(self.config).is_enabled():
                    self.dialogue_sniff_packets.append(message)

            # 入口处直接解码PCM，避免VAD和ASR重复解码
            pcm_frame = self._decode_opus_packet(message)
            if pcm_frame:
                self.asr_audio_queue.put(pcm_frame)
            else:
                if now_mono - getattr(self, "_last_decode_err_log", 0.0) >= 2.0:
                    self._last_decode_err_log = now_mono
                    self.logger.bind(tag=TAG).error(
                        f"[AUDIO DECODE] ❌ Giải mã Opus sang PCM thất bại cho gói tin {len(message)} bytes!"
                    )

    async def _process_mqtt_audio_message(self, message):
        """
        处理来自MQTT网关的音频消息，解析16字节头部并提取音频数据，在入队前进行AEC处理

        Args:
            message: 包含头部的音频消息

        Returns:
            bool: 是否成功处理了消息
        """
        try:
            # 解析timestamp
            timestamp = int.from_bytes(message[8:12], "big")

            audio_data = message[16:]
            # 入口直接解码PCM
            pcm_frame = self._decode_opus_packet(audio_data)
            if not pcm_frame:
                return True

            # AEC处理：如果timestamp>0且启用了AEC
            if timestamp > 0 and self.client_aec:
                pcm_frame = self._apply_aec(timestamp, pcm_frame)

            self.asr_audio_queue.put(pcm_frame)
            return True
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"解析WebSocket音频包失败: {e}")

        # 处理失败，返回False表示需要继续处理
        return False

    def _apply_aec(self, timestamp: int, pcm_frame: bytes) -> bytes:
        """应用AEC处理 - 综合算法：互相关延迟估计 + Wiener滤波 + 频谱减法"""
        try:
            if not pcm_frame or len(pcm_frame) == 0:
                return pcm_frame

            if not hasattr(self, "aec_audio_cache") or not self.aec_audio_cache:
                return pcm_frame

            mic_audio = np.frombuffer(pcm_frame, dtype=np.int16).astype(np.float32)
            mic_rms = np.sqrt(np.mean(mic_audio ** 2))

            if mic_rms < 100:
                return pcm_frame

            sorted_timestamps = sorted(self.aec_audio_cache.keys())
            if len(sorted_timestamps) < 2:
                return pcm_frame

            # ========== 匹配参考帧（对数功率谱匹配） ==========
            n = len(mic_audio)

            # 找最接近的timestamp作为起点
            closest_idx = min(range(len(sorted_timestamps)), key=lambda i: abs(sorted_timestamps[i] - timestamp))

            # 预计算 mic_audio 的对数功率谱（循环内共用，避免重复FFT）
            mic_window = np.hanning(n)
            mic_fft = np.fft.rfft(mic_audio * mic_window)
            mic_psd = np.abs(mic_fft) ** 2
            mic_log_psd = 10 * np.log10(mic_psd + 1e-8)
            mic_P_xx = np.dot(mic_log_psd, mic_log_psd)

            # 用对数功率谱匹配找最佳帧：前后各找2帧
            best_corr = -1
            best_ref_idx = closest_idx
            best_ref_rms = 0.0

            for offset in range(-2, 3):  # T-2, T-1, T, T+1, T+2
                test_idx = closest_idx + offset
                if test_idx < 0 or test_idx >= len(sorted_timestamps):
                    continue
                test_ts = sorted_timestamps[test_idx]
                test_ref = np.frombuffer(self.aec_audio_cache[test_ts], dtype=np.int16).astype(np.float32)
                test_ref_rms = np.sqrt(np.mean(test_ref ** 2))
                if test_ref_rms < 50:
                    continue

                # 对数功率谱相关性
                test_window = np.hanning(len(test_ref))
                test_fft = np.fft.rfft(test_ref * test_window)
                test_psd = np.abs(test_fft) ** 2
                test_log_psd = 10 * np.log10(test_psd + 1e-8)
                P_xy = np.dot(mic_log_psd, test_log_psd)
                P_yy = np.dot(test_log_psd, test_log_psd)
                corr = abs(P_xy) / (np.sqrt(mic_P_xx) * np.sqrt(P_yy) + 1e-8)

                if corr > best_corr:
                    best_corr = corr
                    best_ref_idx = test_idx
                    best_ref_rms = test_ref_rms

            best_ts = sorted_timestamps[best_ref_idx]
            best_ref = np.frombuffer(self.aec_audio_cache[best_ts], dtype=np.int16).astype(np.float32)
            ref_rms = best_ref_rms

            if ref_rms < 50:
                return pcm_frame

            # 对齐参考信号（直接截取相同长度）
            aligned_ref = best_ref[:n]
            if len(aligned_ref) < n:
                aligned_ref = np.pad(aligned_ref, (0, n - len(aligned_ref)))

            # ========== 频域 AEC 处理（谱减法） ==========
            # 时域信号经过声学路径后相位失真，导致时域相关性低且P_xy正负不定
            # 频域幅度谱不受相位影响，对数功率谱相关性稳定在0.97+
            # 公式：result_mag = max(|mic_fft| - |ref_fft| * scale * coef, 0)

            mic_mag = np.abs(mic_fft)
            mic_phase = np.angle(mic_fft)
            ref_fft = np.fft.rfft(aligned_ref * np.hanning(n))
            ref_mag = np.abs(ref_fft)

            # 频域计算回声比例 scale
            scale = np.sum(mic_mag * ref_mag) / (np.dot(ref_mag, ref_mag) + 1e-8)

            # 自适应系数：根据scale和coh动态调整
            # scale大（回声强）-> coef大；coh高（匹配准）-> coef大
            raw_coef = 1.0 + scale * 3 + (best_corr - 0.97) * 30
            coef = max(0.5, min(3.0, raw_coef))

            # 谱减法（过减 + 半波整流）
            echo_mag = ref_mag * scale * coef
            result_mag = np.maximum(mic_mag - echo_mag * 1.5, mic_mag * 0.1)

            # 保留相位重建信号
            result_fft = result_mag * np.exp(1j * mic_phase)
            output = np.fft.irfft(result_fft, n)

            # 高置信度是纯回声时，再压一下确保VAD检测不到
            if best_corr >= 0.97 and ref_rms > 500:
                output = output * 0.3

            # 后处理：限幅
            output = np.clip(output, -32768, 32767)

            # 转换为bytes
            result = output.astype(np.int16).tobytes()

            return result

        except Exception as e:
            self.logger.bind(tag=TAG).warning(f"[AEC] 处理失败: {e}")
            return pcm_frame

    def _decode_opus_packet(self, opus_packet: bytes) -> bytes:
        """
        解码Opus数据包为PCM数据

        Args:
            opus_packet: Opus编码的音频数据

        Returns:
            bytes: 解码后的PCM数据，失败返回None
        """
        try:
            if not opus_packet or len(opus_packet) == 0:
                return None

            self._init_connection_state(self)
            pcm_frame = self._connection_opus_decoder.decode(opus_packet, 960)
            return pcm_frame
        except Exception as e:
            self.logger.bind(tag=TAG).debug(f"Opus解码失败: {e}")
            return None

    def _init_connection_state(self, conn):
        """为连接初始化独立的Opus解码器"""
        if not hasattr(conn, "_connection_opus_decoder"):
            conn._connection_opus_decoder = opuslib_next.Decoder(16000, 1)

    async def handle_restart(self, message):
        """处理服务器重启请求"""
        try:

            self.logger.bind(tag=TAG).info("收到服务器重启指令，准备执行...")

            # 发送确认响应
            await self.websocket.send(
                json.dumps(
                    {
                        "type": "server",
                        "status": "success",
                        "message": "服务器重启中...",
                        "content": {"action": "restart"},
                    }
                )
            )

            # 异步执行重启操作
            def restart_server():
                """实际执行重启的方法"""
                time.sleep(1)
                self.logger.bind(tag=TAG).info("执行服务器重启...")
                subprocess.Popen(
                    [sys.executable, "app.py"],
                    stdin=sys.stdin,
                    stdout=sys.stdout,
                    stderr=sys.stderr,
                    start_new_session=True,
                )
                os._exit(0)

            # 使用线程执行重启避免阻塞事件循环
            threading.Thread(target=restart_server, daemon=True).start()

        except Exception as e:
            self.logger.bind(tag=TAG).error(f"重启失败: {str(e)}")
            await self.websocket.send(
                json.dumps(
                    {
                        "type": "server",
                        "status": "error",
                        "message": f"Restart failed: {str(e)}",
                        "content": {"action": "restart"},
                    }
                )
            )

    def _initialize_components(self):
        # 1. Khởi tạo TTS
        try:
            if self.tts is None:
                self.tts = self._initialize_tts()
            # 打开语音合成通道
            if self.tts is not None:
                asyncio.run_coroutine_threadsafe(
                    self.tts.open_audio_channels(self), self.loop
                )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Khởi tạo TTS thất bại: {e}")

        if self.need_bind:
            self.bind_completed_event.set()
            return
        self.selected_module_str = build_module_string(
            self.config.get("selected_module", {})
        )
        self.logger = create_connection_logger(self.selected_module_str)

        # 2. Khởi tạo Prompt
        try:
            if self.config.get("prompt") is not None:
                user_prompt = self.config["prompt"]
                prompt = self.prompt_manager.get_quick_prompt(user_prompt)
                self.change_system_prompt(prompt)
                self.logger.bind(tag=TAG).info(
                    f"快速初始化组件: prompt成功 {prompt[:50]}..."
                )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Khởi tạo Prompt thất bại: {e}")

        # 3. Khởi tạo VAD & ASR (TUYỆT ĐỐI BẢO VỆ, KHÔNG ĐỂ SERVER BỊ ĐIẾC)
        try:
            if self.vad is None:
                self.vad = self._vad
            if self.asr is None:
                self.asr = self._initialize_asr()

            # 初始化声纹识别
            self._initialize_voiceprint()
            # 打开语音识别通道
            if self.asr is not None:
                asyncio.run_coroutine_threadsafe(
                    self.asr.open_audio_channels(self), self.loop
                )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Khởi tạo VAD/ASR thất bại: {e}")

        # 4. Memory & Intent & Helpers
        try:
            self._initialize_memory()
            self._initialize_intent()
            self._init_report_threads()
            self._init_prompt_enhancement()
            self._inject_tool_call_fewshot()
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Khởi tạo Memory/Intent/Tools thất bại: {e}")

    def _init_prompt_enhancement(self):

        # 更新上下文信息
        self.prompt_manager.update_context_info(self, self.client_ip)
        enhanced_prompt = self.prompt_manager.build_enhanced_prompt(
            self.config["prompt"],
            self.device_id,
            self.client_ip,
            emoji_enabled=(self.features or {}).get("emoji", True),
        )
        if enhanced_prompt:
            self.change_system_prompt(enhanced_prompt)
            self.logger.bind(tag=TAG).debug("系统提示词已增强更新")

    def _inject_tool_call_fewshot(self):
        """注入工具调用 few-shot 示例到对话历史。
        结构：正样本（工具调用示例）放在动态 system 之前，可命中前缀缓存；
        负样本（直接回答示例）放在动态 system 之后、紧挨真实用户消息，
        确保模型在处理用户消息前最后看到的是"不调工具"的行为模式。
        """
        if self.intent_type != "function_call":
            return
        if not hasattr(self, "func_handler") or self.func_handler is None:
            return

        tools = self.func_handler.get_functions()
        if not tools:
            return

        tool_names = {t.get("function", {}).get("name") for t in tools}

        # === few-shot 示例（is_temporary）===
        # 展示 direct_answer 携带 response 参数的用法，一次调用完成回复

        # 示例1：direct_answer（回复内容写在 response 参数里，无需递归）
        da_tc_id = "fewshot_da_001"
        self.dialogue.put(Message(role="user", content="Kể cho mình một câu chuyện đi", is_temporary=True))
        self.dialogue.put(Message(
            role="assistant",
            tool_calls=[{
                "id": da_tc_id,
                "function": {"arguments": '{"response": "Được chứ, bạn muốn nghe chuyện cổ tích, phiêu lưu hay hài hước nào? Chọn một chủ đề nhé!"}', "name": "direct_answer"},
                "type": "function", "index": 0,
            }],
            is_temporary=True,
        ))
        self.dialogue.put(Message(
            role="tool", tool_call_id=da_tc_id,
            content="Đã phản hồi trực tiếp", is_temporary=True,
        ))

        # 示例2：真实工具调用（handle_exit_intent）
        if "handle_exit_intent" in tool_names:
            tc_id = "fewshot_exit_001"
            self.dialogue.put(Message(role="user", content="Tạm biệt nhé", is_temporary=True))
            self.dialogue.put(Message(
                role="assistant",
                tool_calls=[{
                    "id": tc_id,
                    "function": {"arguments": '{"say_goodbye": "Tạm biệt bạn nhé, khi nào cần cứ gọi mình nha!"}', "name": "handle_exit_intent"},
                    "type": "function", "index": 0,
                }],
                is_temporary=True,
            ))
            self.dialogue.put(Message(
                role="tool", tool_call_id=tc_id,
                content="Ý định thoát đã được xử lý", is_temporary=True,
            ))
            self.dialogue.put(Message(
                role="assistant", content="Tạm biệt bạn nhé, khi nào cần cứ gọi mình nha!", is_temporary=True,
            ))

        self.logger.bind(tag=TAG).debug("已注入工具调用 few-shot 示例")

    def _init_report_threads(self):
        """初始化ASR和TTS上报线程"""
        if not self.read_config_from_api or self.need_bind:
            return
        if self.chat_history_conf == 0:
            return
        if self.report_thread is None or not self.report_thread.is_alive():
            self.report_thread = threading.Thread(
                target=self._report_worker, daemon=True
            )
            self.report_thread.start()
            self.logger.bind(tag=TAG).info("TTS上报线程已启动")

    def _initialize_tts(self):
        """初始化TTS"""
        tts = None
        if not self.need_bind:
            tts = initialize_tts(self.config)

        if tts is None:
            tts = DefaultTTS(self.config, delete_audio_file=True)

        return tts

    def _initialize_asr(self):
        """初始化ASR"""
        if (
                self._asr is not None
                and hasattr(self._asr, "interface_type")
                and self._asr.interface_type == InterfaceType.LOCAL
        ):
            # 如果公共ASR是本地服务，则直接返回
            # 因为本地一个实例ASR，可以被多个连接共享
            asr = self._asr
        else:
            # 如果公共ASR是远程服务，则初始化一个新实例
            # 因为远程ASR，涉及到websocket连接和接收线程，需要每个连接一个实例
            asr = initialize_asr(self.config)

        return asr

    def _initialize_voiceprint(self):
        """为当前连接初始化声纹识别"""
        try:
            voiceprint_config = self.config.get("voiceprint", {})
            if voiceprint_config:
                voiceprint_provider = VoiceprintProvider(voiceprint_config)
                if voiceprint_provider is not None and voiceprint_provider.enabled:
                    self.voiceprint_provider = voiceprint_provider
                    self.logger.bind(tag=TAG).info("声纹识别功能已在连接时动态启用")
                else:
                    self.logger.bind(tag=TAG).warning("声纹识别功能启用但配置不完整")
            else:
                self.logger.bind(tag=TAG).info("声纹识别功能未启用")
        except Exception as e:
            self.logger.bind(tag=TAG).warning(f"声纹识别初始化失败: {str(e)}")

    async def _background_initialize(self):
        """在后台初始化配置和组件（完全不阻塞主循环）"""
        try:
            # 异步获取差异化配置
            await self._initialize_private_config_async()
            # 在线程池中初始化组件
            self.executor.submit(self._initialize_components)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"后台初始化失败: {e}")

    def _is_speaker_active_in_db(self, device_id: str) -> bool:
        """Kiểm tra quyền sở hữu thiết bị trong CSDL smarthome.db (Giai đoạn 4)."""
        if not device_id:
            return False
        clean_mac = device_id.replace("-", ":").lower().strip()
        core_dir = os.path.dirname(os.path.abspath(__file__))
        candidates = [
            os.getenv("SMART_HOME_DB_PATH", ""),
            os.path.abspath(os.path.join(core_dir, "..", "..", "..", "..", "..", "data", "smarthome.db")),
            os.path.abspath(os.path.join(core_dir, "..", "..", "..", "..", "data", "smarthome.db")),
            os.path.abspath(os.path.join(core_dir, "..", "..", "..", "data", "smarthome.db")),
            os.path.abspath(os.path.join(core_dir, "..", "..", "data", "smarthome.db")),
            os.path.abspath(os.path.join(core_dir, "..", "data", "smarthome.db")),
        ]
        for db_path in candidates:
            if db_path and os.path.exists(db_path) and os.path.getsize(db_path) > 0:
                try:
                    import sqlite3
                    conn = sqlite3.connect(db_path, timeout=1.0)
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT is_active FROM speakers WHERE LOWER(speaker_mac) = ? OR LOWER(device_id) = ? LIMIT 1",
                        (clean_mac, clean_mac),
                    )
                    row = cur.fetchone()
                    conn.close()
                    if row is not None:
                        return bool(row[0])
                except Exception as e:
                    self.logger.bind(tag=TAG).debug(f"Lỗi truy vấn smarthome.db: {e}")
        return False

    async def _is_speaker_active_async(self, device_id: str) -> bool:
        """Kiểm tra quyền sở hữu thiết bị bất đồng bộ + Redis Cache < 2ms (Task 1.3)."""
        if not device_id:
            return False
        clean_mac = device_id.replace("-", ":").lower().strip()
        cache_key = f"xiaozhi:device:status:{clean_mac}"
        now = time.time()

        # 1. Đọc nhanh từ in-memory short-cache (TTL 5s)
        if clean_mac in _device_status_cache:
            val, expire_at = _device_status_cache[clean_mac]
            if now < expire_at:
                return val

        # 2. Đọc từ Redis Cache (độ trễ < 2ms, TTL 120s)
        redis_client = await _get_shared_redis_client()
        if redis_client:
            try:
                cached_status = await asyncio.wait_for(redis_client.get(cache_key), timeout=0.1)
                if cached_status is not None:
                    is_active = (cached_status == "1")
                    _device_status_cache[clean_mac] = (is_active, now + 5)
                    return is_active
            except Exception as e:
                self.logger.bind(tag=TAG).debug(f"Redis cache miss/error: {e}")

        # 3. Cache Miss: Truy vấn DB trên worker thread (không block event loop)
        is_active = await asyncio.to_thread(self._is_speaker_active_in_db, clean_mac)

        # 4. Nạp lại vào Redis Cache và In-memory cache
        _device_status_cache[clean_mac] = (is_active, now + 5)
        if redis_client:
            try:
                await redis_client.set(cache_key, "1" if is_active else "0", ex=120)
            except Exception:
                pass

        return is_active

    async def _close_after_delay(self, delay: float = 2.0, code: int = 1000, reason: str = ""):
        """Đợi một khoảng ngắn rồi đóng WebSocket để giải phóng tài nguyên và kích hoạt Loa về OTA."""
        try:
            await asyncio.sleep(delay)
            if hasattr(self, "websocket") and self.websocket:
                if hasattr(self.websocket, "closed") and not self.websocket.closed:
                    await self.websocket.close(code=code, reason=reason)
                elif hasattr(self.websocket, "state") and self.websocket.state.name != "CLOSED":
                    await self.websocket.close(code=code, reason=reason)
        except Exception:
            pass

    async def _initialize_private_config_async(self):
        """从接口异步获取差异化配置（异步版本，不阻塞主循环）"""
        if not self.read_config_from_api:
            # KIỂM TRA AN NINH VÒNG NGOÀI (GIAI ĐOẠN 4):
            # Thiết bị bắt buộc phải có mặt trong CSDL smarthome.db và is_active == 1
            device_id = self.headers.get("device-id") or self.device_id
            is_active = await self._is_speaker_active_async(device_id)
            if not is_active:
                self.need_bind = True
                self.bind_completed_event.set()
                self.logger.bind(tag=TAG).warning(
                    f"⚠️ [SAFETY NET] Loa {device_id} chưa được kích hoạt hoặc đã bị xóa trong CSDL -> Bật need_bind = True"
                )
                return

            self.need_bind = False
            self.bind_completed_event.set()
            return
        try:
            begin_time = time.time()
            private_config = await get_private_config_from_api(
                self.config,
                self.headers.get("device-id"),
                self.headers.get("client-id", self.headers.get("device-id")),
            )
            private_config["delete_audio"] = bool(self.config.get("delete_audio", True))
            private_config["tts_timeout"] = self.config.get("tts_timeout", 15)
            self.logger.bind(tag=TAG).info(
                f"{time.time() - begin_time} 秒，异步获取差异化配置成功: {json.dumps(filter_sensitive_info(private_config), ensure_ascii=False)}"
            )
            self.need_bind = False
            self.bind_completed_event.set()
        except DeviceNotFoundException as e:
            self.need_bind = True
            private_config = {}
        except DeviceBindException as e:
            self.need_bind = True
            self.bind_code = e.bind_code
            private_config = {}
        except Exception as e:
            self.need_bind = True
            self.logger.bind(tag=TAG).error(f"异步获取差异化配置失败: {e}")
            private_config = {}

        init_llm, init_tts, init_memory, init_intent = (
            False,
            False,
            False,
            False,
        )

        init_vad = check_vad_update(self.common_config, private_config)
        init_asr = check_asr_update(self.common_config, private_config)

        if init_vad:
            self.config["VAD"] = private_config["VAD"]
            self.config["selected_module"]["VAD"] = private_config["selected_module"][
                "VAD"
            ]
        if init_asr:
            self.config["ASR"] = private_config["ASR"]
            self.config["selected_module"]["ASR"] = private_config["selected_module"][
                "ASR"
            ]
        if private_config.get("TTS", None) is not None:
            init_tts = True
            self.config["TTS"] = private_config["TTS"]
            self.config["selected_module"]["TTS"] = private_config["selected_module"][
                "TTS"
            ]
        if private_config.get("LLM", None) is not None:
            init_llm = True
            self.config["LLM"] = private_config["LLM"]
            self.config["selected_module"]["LLM"] = private_config["selected_module"][
                "LLM"
            ]
        if private_config.get("VLLM", None) is not None:
            self.config["VLLM"] = private_config["VLLM"]
            self.config["selected_module"]["VLLM"] = private_config["selected_module"][
                "VLLM"
            ]
        if private_config.get("Memory", None) is not None:
            init_memory = True
            self.config["Memory"] = private_config["Memory"]
            self.config["selected_module"]["Memory"] = private_config[
                "selected_module"
            ]["Memory"]
        if private_config.get("Intent", None) is not None:
            init_intent = True
            self.config["Intent"] = private_config["Intent"]
            model_intent = private_config.get("selected_module", {}).get("Intent", {})
            self.config["selected_module"]["Intent"] = model_intent
            # 加载插件配置
            if model_intent != "Intent_nointent":
                plugin_from_server = private_config.get("plugins", {})
                for plugin, config_str in plugin_from_server.items():
                    plugin_from_server[plugin] = json.loads(config_str)
                # 将模块级别的插件配置复制到各具体函数名，
                # 方便后续 per-function 查找描述、news_sources 等配置
                for module_name, func_names in module_func_map.items():
                    if module_name in plugin_from_server:
                        module_config = plugin_from_server[module_name]
                        for func_name in func_names:
                            if func_name not in plugin_from_server:
                                plugin_from_server[func_name] = module_config
                self.config["plugins"] = plugin_from_server
                # 将模块级别的插件名展开为具体函数名
                expanded_functions = []
                for plugin_key in plugin_from_server.keys():
                    if plugin_key in all_function_registry:
                        expanded_functions.append(plugin_key)
                    elif plugin_key in module_func_map:
                        expanded_functions.extend(module_func_map[plugin_key])
                    else:
                        expanded_functions.append(plugin_key)
                self.config["Intent"][self.config["selected_module"]["Intent"]][
                    "functions"
                ] = expanded_functions
        if private_config.get("prompt", None) is not None:
            self.config["prompt"] = private_config["prompt"]
        # 获取声纹信息
        if private_config.get("voiceprint", None) is not None:
            self.config["voiceprint"] = private_config["voiceprint"]
        if private_config.get("summaryMemory", None) is not None:
            self.config["summaryMemory"] = private_config["summaryMemory"]
        if private_config.get("device_max_output_size", None) is not None:
            self.max_output_size = int(private_config["device_max_output_size"])
        if private_config.get("chat_history_conf", None) is not None:
            self.chat_history_conf = int(private_config["chat_history_conf"])
        if private_config.get("mcp_endpoint", None) is not None:
            self.config["mcp_endpoint"] = private_config["mcp_endpoint"]
        if private_config.get("context_providers", None) is not None:
            self.config["context_providers"] = private_config["context_providers"]

        # 注入替换词到 TTS 模块配置
        if private_config.get("correct_words", None) is not None:
            select_tts_module = self.config["selected_module"]["TTS"]
            self.config["TTS"][select_tts_module]["correct_words"] = private_config[
                "correct_words"
            ]

        # 使用 run_in_executor 在线程池中执行 initialize_modules，避免阻塞主循环
        try:
            modules = await self.loop.run_in_executor(
                None,  # 使用默认线程池
                initialize_modules,
                self.logger,
                private_config,
                init_vad,
                init_asr,
                init_llm,
                init_tts,
                init_memory,
                init_intent,
            )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"初始化组件失败: {e}")
            modules = {}
        if modules.get("tts", None) is not None:
            self.tts = modules["tts"]
        if modules.get("vad", None) is not None:
            self.vad = modules["vad"]
        if modules.get("asr", None) is not None:
            self.asr = modules["asr"]
        if modules.get("llm", None) is not None:
            self.llm = modules["llm"]
        if modules.get("intent", None) is not None:
            self.intent = modules["intent"]
        if modules.get("memory", None) is not None:
            self.memory = modules["memory"]

    def _initialize_memory(self):
        if self.memory is None:
            return
        """初始化记忆模块"""
        self.memory.init_memory(
            role_id=self.device_id,
            llm=self.llm,
            summary_memory=self.config.get("summaryMemory", None),
            save_to_file=not self.read_config_from_api,
        )

        # 获取记忆总结配置
        memory_config = self.config["Memory"]
        memory_type = self.config["Memory"][self.config["selected_module"]["Memory"]][
            "type"
        ]
        # 如果使用 nomen 或 mem_report_only，直接返回
        if memory_type == "nomem" or memory_type == "mem_report_only":
            return
        # 使用 mem_local_short hoặc mem_redis (Task 1.2)
        elif memory_type in ["mem_local_short", "mem_redis"]:
            memory_llm_name = memory_config[self.config["selected_module"]["Memory"]][
                "llm"
            ]
            if memory_llm_name and memory_llm_name in self.config["LLM"]:
                # 如果配置了专用LLM，则创建独立的LLM实例
                from core.utils import llm as llm_utils

                memory_llm_config = self.config["LLM"][memory_llm_name]
                memory_llm_type = memory_llm_config.get("type", memory_llm_name)
                memory_llm = llm_utils.create_instance(
                    memory_llm_type, memory_llm_config
                )
                self.logger.bind(tag=TAG).info(
                    f"为记忆总结创建了专用LLM: {memory_llm_name}, 类型: {memory_llm_type}"
                )
                self.memory.set_llm(memory_llm)
            else:
                # 否则使用主LLM
                self.memory.set_llm(self.llm)
                self.logger.bind(tag=TAG).info("使用主LLM作为意图识别模型")

    def _initialize_intent(self):
        if self.intent is None:
            return
        self.intent_type = self.config["Intent"][
            self.config["selected_module"]["Intent"]
        ]["type"]
        if self.intent_type == "function_call" or self.intent_type == "intent_llm":
            self.load_function_plugin = True
        """初始化意图识别模块"""
        # 获取意图识别配置
        intent_config = self.config["Intent"]
        intent_type = self.config["Intent"][self.config["selected_module"]["Intent"]][
            "type"
        ]

        # 如果使用 nointent，直接返回
        if intent_type == "nointent":
            return
        # 使用 intent_llm 模式
        elif intent_type == "intent_llm":
            intent_llm_name = intent_config[self.config["selected_module"]["Intent"]][
                "llm"
            ]

            if intent_llm_name and intent_llm_name in self.config["LLM"]:
                # 如果配置了专用LLM，则创建独立的LLM实例
                from core.utils import llm as llm_utils

                intent_llm_config = self.config["LLM"][intent_llm_name]
                intent_llm_type = intent_llm_config.get("type", intent_llm_name)
                intent_llm = llm_utils.create_instance(
                    intent_llm_type, intent_llm_config
                )
                self.logger.bind(tag=TAG).info(
                    f"为意图识别创建了专用LLM: {intent_llm_name}, 类型: {intent_llm_type}"
                )
                self.intent.set_llm(intent_llm)
            else:
                # 否则使用主LLM
                self.intent.set_llm(self.llm)
                self.logger.bind(tag=TAG).info("使用主LLM作为意图识别模型")

        """加载统一工具处理器"""
        self.func_handler = UnifiedToolHandler(self)

        # 异步初始化工具处理器
        if hasattr(self, "loop") and self.loop:
            asyncio.run_coroutine_threadsafe(self.func_handler._initialize(), self.loop)

    def change_system_prompt(self, prompt):
        self.prompt = prompt
        # 更新系统prompt至上下文
        self.dialogue.update_system_message(self.prompt)

    def _ensure_turn_sync_primitives(self):
        """Khởi tạo an toàn các lock/event cho vòng đời Turn (hỗ trợ cả object tạo qua __new__)."""
        if getattr(self, "_turn_lock", None) is None:
            self._turn_lock = threading.RLock()
        if getattr(self, "_dialogue_lock", None) is None:
            self._dialogue_lock = threading.RLock()
        if not hasattr(self, "_turn_generation"):
            self._turn_generation = 0
        if not hasattr(self, "_active_turn_cancel_event"):
            self._active_turn_cancel_event = None

    def begin_new_turn(self, sentence_id=None):
        """Bắt đầu Turn mới, đồng thời vô hiệu hóa Turn cũ nếu còn chạy nền."""
        self._ensure_turn_sync_primitives()
        with self._turn_lock:
            if self._active_turn_cancel_event is not None:
                self._active_turn_cancel_event.set()
            self._turn_generation += 1
            turn_sentence_id = sentence_id or str(uuid.uuid4().hex)
            cancel_event = threading.Event()
            self.sentence_id = turn_sentence_id
            self._active_turn_cancel_event = cancel_event
            return turn_sentence_id, cancel_event

    def cancel_active_turn(self):
        """Hủy triệt để Turn đang chạy và xóa sentence_id hiện hành."""
        self._ensure_turn_sync_primitives()
        with self._turn_lock:
            self._turn_generation += 1
            if self._active_turn_cancel_event is not None:
                self._active_turn_cancel_event.set()
            self.sentence_id = None

    def is_turn_cancelled(self, turn_sentence_id=None, cancel_event=None):
        """Kiểm tra Turn hiện tại đã bị hủy hoặc bị thay thế bởi Turn mới hay chưa."""
        if getattr(self, "stop_event", None) is not None and self.stop_event.is_set():
            return True
        if getattr(self, "client_abort", False) is True:
            return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        if turn_sentence_id is not None and self.sentence_id != turn_sentence_id:
            return True
        return False

    def _emit_tts_dto(self, dto, turn_sentence_id=None, cancel_event=None):
        """Đẩy gói TTS vào hàng đợi nguyên tử dưới khóa Turn nếu Turn chưa bị hủy."""
        self._ensure_turn_sync_primitives()
        with self._turn_lock:
            if self.is_turn_cancelled(turn_sentence_id, cancel_event):
                return False
            if self.tts and getattr(self.tts, "tts_text_queue", None) is not None:
                self.tts.tts_text_queue.put(dto)
            return True

    def _append_dialogue(self, message, turn_sentence_id=None, cancel_event=None):
        """Ghi lịch sử hội thoại nguyên tử nếu Turn chưa bị hủy."""
        self._ensure_turn_sync_primitives()
        with self._turn_lock:
            if self.is_turn_cancelled(turn_sentence_id, cancel_event):
                return False
            with self._dialogue_lock:
                self.dialogue.put(message)
                return True

    def chat(self, query, depth=0, sentence_id=None, cancel_event=None):
        # Lưu sentence_id & cancel_event bất biến cho toàn bộ vòng đời Turn (kể cả khi đệ quy depth > 0)
        current_sentence_id = sentence_id

        if query is not None:
            self.logger.bind(tag=TAG).info(f"大模型收到用户消息: {query}")

        # 为最顶层时新建会话ID和发送FIRST请求
        if depth == 0:
            current_sentence_id, cancel_event = self.begin_new_turn(sentence_id=sentence_id)
            # Kỹ thuật User Tail Injection: Đưa timestamp [HH:MM] vào đuôi payload để bảo toàn Prompt Cache
            time_prefix = datetime.now().strftime("[%H:%M] ")
            user_content = f"{time_prefix}{query}" if query else query
            if not self._append_dialogue(
                Message(role="user", content=user_content),
                turn_sentence_id=current_sentence_id,
                cancel_event=cancel_event,
            ):
                return False
            if not self._emit_tts_dto(
                TTSMessageDTO(
                    sentence_id=current_sentence_id,
                    sentence_type=SentenceType.FIRST,
                    content_type=ContentType.ACTION,
                ),
                turn_sentence_id=current_sentence_id,
                cancel_event=cancel_event,
            ):
                return False
        else:
            # Khi đệ quy từ tool call, giữ nguyên sentence_id & cancel_event đã truyền xuống
            if current_sentence_id is None:
                current_sentence_id = self.sentence_id
            if cancel_event is None:
                cancel_event = getattr(self, "_active_turn_cancel_event", None)
            if self.is_turn_cancelled(current_sentence_id, cancel_event):
                return False

        # 设置最大递归深度，避免无限循环，可根据实际需求调整
        MAX_DEPTH = 5
        force_final_answer = False  # 标记是否强制最终回答

        if depth >= MAX_DEPTH:
            self.logger.bind(tag=TAG).debug(
                f"已达到最大工具调用深度 {MAX_DEPTH}，将强制基于现有信息回答"
            )
            force_final_answer = True
            # 添加系统指令，要求 LLM 基于现有信息回答
            if not self._append_dialogue(
                Message(
                    role="user",
                    content="[系统提示] 已达到最大工具调用次数限制，请你基于目前已经获取的所有信息，直接给出最终答案。不要再尝试调用任何工具。",
                ),
                turn_sentence_id=current_sentence_id,
                cancel_event=cancel_event,
            ):
                return False

        # Define intent functions
        functions = None
        # Khởi tạo functions khi intent_type là function_call
        if (
                self.intent_type == "function_call"
                and hasattr(self, "func_handler")
        ):
            if depth == 0:
                # 1. Chờ UnifiedToolHandler khởi tạo xong (tối đa 2.5s) để toàn bộ
                # Server MCP, MCP Endpoint (Sunhouse) và Plugins đã đăng ký đầy đủ
                if hasattr(self.func_handler, "init_event"):
                    self.func_handler.init_event.wait(timeout=2.5)
                elif hasattr(self.func_handler, "finish_init") and not self.func_handler.finish_init:
                    wait_start = time.time()
                    while not getattr(self.func_handler, "finish_init", False) and (time.time() - wait_start < 1.0):
                        time.sleep(0.05)

                # 2. Chờ ESP32 Device MCP nếu client thiết bị đang kết nối và nạp tools
                if hasattr(self, "mcp_client") and self.mcp_client and not getattr(self.mcp_client, "ready", False):
                    if hasattr(self.mcp_client, "ready_event"):
                        self.mcp_client.ready_event.wait(timeout=1.0)
                    else:
                        wait_start = time.time()
                        while not getattr(self.mcp_client, "ready", False) and (time.time() - wait_start < 0.5):
                            time.sleep(0.05)

                # 3. Chờ MCP Endpoint Client (Sunhouse MCP Hub) nếu có
                if hasattr(self, "mcp_endpoint_client") and self.mcp_endpoint_client and not getattr(self.mcp_endpoint_client, "ready", False):
                    if hasattr(self.mcp_endpoint_client, "ready_event"):
                        self.mcp_endpoint_client.ready_event.wait(timeout=1.0)
                    if hasattr(self.func_handler, "upload_functions_desc"):
                        self.func_handler.upload_functions_desc()

                functions = list(self.func_handler.get_functions())
                # Luôn tiêm direct_answer ở MỌI depth để đảm bảo 100% Tools Schema bất biến,
                # bảo toàn nguyên vẹn KV-Cache của DeepSeek (không bị rách schema từ token 4.480)
                if functions is not None:
                    functions.append(DIRECT_ANSWER_TOOL)

                # Sắp xếp tất định danh sách công cụ theo tên để bảo toàn Prompt Cache
                if functions:
                    functions = sorted(
                        functions,
                        key=lambda x: x.get("function", {}).get("name", "") if isinstance(x, dict) else ""
                    )

                # Ghim chặt schema của lượt này, bảo đảm tất cả các depth đệ quy (depth >= 1)
                # dùng chính xác 100% byte-for-byte schema này, không bị lệch KV-Cache
                self._current_turn_functions = functions
            else:
                # Ở recursive depth > 0, tái sử dụng 100% snapshot đã chụp tại depth = 0
                functions = getattr(self, "_current_turn_functions", None)
                if functions is None:
                    functions = list(self.func_handler.get_functions())
                    if functions is not None:
                        functions.append(DIRECT_ANSWER_TOOL)
                    if functions:
                        functions = sorted(
                            functions,
                            key=lambda x: x.get("function", {}).get("name", "") if isinstance(x, dict) else ""
                        )

        response_message = []

        try:
            # Sử dụng bộ nhớ hội thoại & nhận diện người nói có ghim snapshot theo turn để bảo toàn Prompt Cache
            memory_str = None
            speaker_for_system = None

            if depth == 0:
                # 1. Truy vấn memory ở lượt đầu tiên của turn khi có query
                if self.memory is not None and query:
                    future = asyncio.run_coroutine_threadsafe(
                        self.memory.query_memory(query), self.loop
                    )
                    memory_str = future.result()
                self._current_turn_memory_str = memory_str

                # 2. Xử lý nhận diện người nói (chỉ inject ở lượt đầu tiên của turn)
                cs = (self.current_speaker or "").strip()
                if cs and cs != "未知说话人" and cs not in self.system_introduced_speakers:
                    self.system_introduced_speakers.add(cs)
                    speaker_for_system = cs
                self._current_turn_speaker_for_system = speaker_for_system
            else:
                # Ở recursive depth >= 1 (đọc kết quả tool), tái sử dụng 100% snapshot đã chụp tại depth = 0
                memory_str = getattr(self, "_current_turn_memory_str", None)
                speaker_for_system = getattr(self, "_current_turn_speaker_for_system", None)

            if self.is_turn_cancelled(current_sentence_id, cancel_event):
                return False

            self._ensure_turn_sync_primitives()
            with self._dialogue_lock:
                dialogue_snapshot = self.dialogue.get_llm_dialogue_with_memory(
                    memory_str, self.config.get("voiceprint", {}), speaker_for_system
                )

            extra_kwargs = {}
            if force_final_answer:
                extra_kwargs["tool_choice"] = "none"

            if self.intent_type == "function_call" and functions is not None:
                # 使用支持functions的streaming接口
                try:
                    llm_responses = self.llm.response_with_functions(
                        self.session_id,
                        dialogue_snapshot,
                        functions=functions,
                        **extra_kwargs,
                    )
                except TypeError:
                    llm_responses = self.llm.response_with_functions(
                        self.session_id,
                        dialogue_snapshot,
                        functions=functions,
                    )
            else:
                llm_responses = self.llm.response(
                    self.session_id,
                    dialogue_snapshot,
                )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"LLM 处理出错 {query}: {e}")
            return None

        # 处理流式响应
        tool_call_flag = False
        # 支持多个并行工具调用 - 使用列表存储
        tool_calls_list = []  # 格式: [{"id": "", "name": "", "arguments": ""}]
        content_arguments = ""
        emotion_flag = True
        turn_cancelled = False
        try:
            for response in llm_responses:
                if self.is_turn_cancelled(current_sentence_id, cancel_event):
                    turn_cancelled = True
                    break
                if self.intent_type == "function_call" and functions is not None:
                    content, tools_call = response
                    if "content" in response:
                        content = response["content"]
                        tools_call = None
                    if content is not None and len(content) > 0:
                        content_arguments += content

                    if not tool_call_flag and content_arguments.startswith("<tool_call>"):
                        # print("content_arguments", content_arguments)
                        tool_call_flag = True

                    if tools_call is not None and len(tools_call) > 0:
                        tool_call_flag = True
                        self._merge_tool_calls(tool_calls_list, tools_call)

                    # 流式提取 direct_answer 的 response 参数，实时送 TTS
                    # 使用安全缓冲区，防止 JSON 闭合符号泄漏到 TTS
                    _DA_STREAM_BUFFER = 5
                    for tc in tool_calls_list:
                        if tc["name"] == "direct_answer" and tc.get("arguments"):
                            da_text = self._extract_direct_answer_response(tc["arguments"])
                            sent_len = tc.get("_da_sent", 0)
                            if da_text and len(da_text) > sent_len:
                                safe_end = max(sent_len, len(da_text) - _DA_STREAM_BUFFER)
                                if safe_end > sent_len:
                                    new_part = da_text[sent_len:safe_end]
                                    # 清理 delta 中可能泄漏的 JSON 闭合垃圾 (giữ nguyên khoảng trắng cuối chunk khi đang stream)
                                    new_part = self._clean_response_garbage(
                                        new_part, strip_trailing_whitespace=False
                                    )
                                    if new_part:
                                        tc["_da_sent"] = safe_end
                                        if not self._emit_tts_dto(
                                            TTSMessageDTO(
                                                sentence_id=current_sentence_id,
                                                sentence_type=SentenceType.MIDDLE,
                                                content_type=ContentType.TEXT,
                                                content_detail=new_part,
                                            ),
                                            turn_sentence_id=current_sentence_id,
                                            cancel_event=cancel_event,
                                        ):
                                            turn_cancelled = True
                                            break
                    if turn_cancelled:
                        break
                else:
                    content = response

                # 在llm回复中获取情绪表情，一轮对话只在开头获取一次
                if emotion_flag and content is not None and content.strip():
                    if (self.features or {}).get("emoji", True):
                        asyncio.run_coroutine_threadsafe(
                            textUtils.get_emotion(self, content),
                            self.loop,
                        )
                    emotion_flag = False

                if content is not None and len(content) > 0:
                    if not tool_call_flag:
                        response_message.append(content)
                        if not self._emit_tts_dto(
                            TTSMessageDTO(
                                sentence_id=current_sentence_id,
                                sentence_type=SentenceType.MIDDLE,
                                content_type=ContentType.TEXT,
                                content_detail=content,
                            ),
                            turn_sentence_id=current_sentence_id,
                            cancel_event=cancel_event,
                        ):
                            turn_cancelled = True
                            break
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"LLM stream processing error: {e}")
            if not self.is_turn_cancelled(current_sentence_id, cancel_event):
                self._emit_tts_dto(
                    TTSMessageDTO(
                        sentence_id=current_sentence_id,
                        sentence_type=SentenceType.MIDDLE,
                        content_type=ContentType.TEXT,
                        content_detail=get_system_error_response(self.config),
                    ),
                    turn_sentence_id=current_sentence_id,
                    cancel_event=cancel_event,
                )
                if depth == 0:
                    self._emit_tts_dto(
                        TTSMessageDTO(
                            sentence_id=current_sentence_id,
                            sentence_type=SentenceType.LAST,
                            content_type=ContentType.ACTION,
                        ),
                        turn_sentence_id=current_sentence_id,
                        cancel_event=cancel_event,
                    )
            return False

        if turn_cancelled or self.is_turn_cancelled(current_sentence_id, cancel_event):
            self.logger.bind(tag=TAG).info(
                f"[TURN CANCELLED] 🛑 Dừng luồng LLM cũ trước khi xử lý tool/dialogue (sentence_id={current_sentence_id})"
            )
            return False
        # 处理function call
        if tool_call_flag:
            bHasError = False
            # 处理基于文本的工具调用格式
            if len(tool_calls_list) == 0 and content_arguments:
                a = extract_json_from_string(content_arguments)
                if a is not None:
                    try:
                        content_arguments_json = json.loads(a)
                        tool_calls_list.append(
                            {
                                "id": str(uuid.uuid4().hex),
                                "name": content_arguments_json["name"],
                                "arguments": json.dumps(
                                    content_arguments_json["arguments"],
                                    ensure_ascii=False,
                                ),
                            }
                        )
                    except Exception as e:
                        bHasError = True
                        response_message.append(a)
                else:
                    bHasError = True
                    response_message.append(content_arguments)
                if bHasError:
                    self.logger.bind(tag=TAG).error(
                        f"function call error: {content_arguments}"
                    )

            if not bHasError and len(tool_calls_list) > 0:
                # 处理 direct_answer 虚拟工具
                direct_answer_calls = [tc for tc in tool_calls_list if tc["name"] == "direct_answer"]
                real_tool_calls = [tc for tc in tool_calls_list if tc["name"] != "direct_answer"]

                if direct_answer_calls:
                    self.logger.bind(tag=TAG).debug(
                        f"模型选择 direct_answer，流式已播报，写入对话历史"
                    )
                    for tc in direct_answer_calls:
                        da_response = self._extract_direct_answer_response(tc.get("arguments", "{}"))
                        if da_response:
                            # 刷新流式缓冲区中未发送的部分
                            sent_len = tc.get("_da_sent", 0)
                            remaining = da_response[sent_len:]
                            if remaining:
                                remaining = self._clean_response_garbage(remaining)
                                if remaining:
                                    if not self._emit_tts_dto(
                                        TTSMessageDTO(
                                            sentence_id=current_sentence_id,
                                            sentence_type=SentenceType.MIDDLE,
                                            content_type=ContentType.TEXT,
                                            content_detail=remaining,
                                        ),
                                        turn_sentence_id=current_sentence_id,
                                        cancel_event=cancel_event,
                                    ):
                                        return False
                            # 写入对话历史
                            da_response = self._clean_response_garbage(da_response)
                            self.tts.store_tts_text(current_sentence_id, da_response)
                            if not self._append_dialogue(
                                Message(role="assistant", content=self._sanitize_dialogue_text(da_response)),
                                turn_sentence_id=current_sentence_id,
                                cancel_event=cancel_event,
                            ):
                                return False

                    if not real_tool_calls:
                        if depth == 0:
                            self._emit_tts_dto(
                                TTSMessageDTO(
                                    sentence_id=current_sentence_id,
                                    sentence_type=SentenceType.LAST,
                                    content_type=ContentType.ACTION,
                                ),
                                turn_sentence_id=current_sentence_id,
                                cancel_event=cancel_event,
                            )
                        return

                    tool_calls_list = real_tool_calls

            if not bHasError and len(tool_calls_list) > 0:
                self.logger.bind(tag=TAG).debug(
                    f"检测到 {len(tool_calls_list)} 个工具调用"
                )

                # LLM 流式阶段已播报过的文本
                streamed_text = ""
                if len(response_message) > 0:
                    streamed_text = "".join(response_message)
                    self.tts.store_tts_text(current_sentence_id, streamed_text)
                    if not self._append_dialogue(
                        Message(role="assistant", content=self._sanitize_dialogue_text(streamed_text)),
                        turn_sentence_id=current_sentence_id,
                        cancel_event=cancel_event,
                    ):
                        return False
                response_message.clear()

                if self.is_turn_cancelled(current_sentence_id, cancel_event):
                    return False

                # 收集所有工具调用的 Future
                futures_with_data = []
                for tool_call_data in tool_calls_list:
                    self.logger.bind(tag=TAG).debug(
                        f"function_name={tool_call_data['name']}, function_id={tool_call_data['id']}, function_arguments={tool_call_data['arguments']}"
                    )

                    # 使用公共方法上报工具调用
                    tool_input = json.loads(tool_call_data.get("arguments") or "{}")
                    enqueue_tool_report(self, tool_call_data['name'], tool_input)

                    future = asyncio.run_coroutine_threadsafe(
                        self.func_handler.handle_llm_function_call(
                            self, tool_call_data
                        ),
                        self.loop,
                    )
                    futures_with_data.append((future, tool_call_data, tool_input))

                # 工具调用超时时间，可配置，默认30秒
                tool_call_timeout = int(self.config.get("tool_call_timeout", 30))
                # 等待协程结束（实际等待时长为最慢的那个）
                tool_results = []

                for future, tool_call_data, tool_input in futures_with_data:
                    if self.is_turn_cancelled(current_sentence_id, cancel_event):
                        for pending_future, _, _ in futures_with_data:
                            if not pending_future.done():
                                pending_future.cancel()
                        self.logger.bind(tag=TAG).info(
                            f"[TURN CANCELLED] 🛑 Hủy chờ kết quả tool {tool_call_data['name']} vì turn đã bị thay thế (sentence_id={current_sentence_id})"
                        )
                        return False
                    try:
                        result = future.result(timeout=tool_call_timeout)
                        if self.is_turn_cancelled(current_sentence_id, cancel_event):
                            self.logger.bind(tag=TAG).info(
                                f"[TURN CANCELLED] 🛑 Bỏ qua kết quả tool {tool_call_data['name']} do turn cũ đã hết hiệu lực (sentence_id={current_sentence_id})"
                            )
                            return False
                        tool_results.append((result, tool_call_data))
                        # 使用公共方法上报工具调用结果
                        enqueue_tool_report(self, tool_call_data['name'], tool_input, str(result.result) if result.result else None, report_tool_call=False)

                    except Exception as e:
                        if self.is_turn_cancelled(current_sentence_id, cancel_event):
                            return False
                        self.logger.bind(tag=TAG).error(
                            f"工具调用超时或异常: {tool_call_data['name']}, 错误: {e}"
                        )
                        # 超时时返回错误响应，避免整个流程卡死
                        tool_results.append((
                            ActionResponse(action=Action.ERROR, result="哎呀，网络遇到点问题，请稍后再试下！"),
                            tool_call_data
                        ))
                        # 上报工具调用错误
                        enqueue_tool_report(self, tool_call_data['name'], tool_input, str(e), report_tool_call=False)

                if self.is_turn_cancelled(current_sentence_id, cancel_event):
                    return False

                # 统一处理工具调用结果
                if tool_results:
                    self._handle_function_result(
                        tool_results,
                        depth=depth,
                        streamed_text=streamed_text,
                        sentence_id=current_sentence_id,
                        cancel_event=cancel_event,
                    )

        if self.is_turn_cancelled(current_sentence_id, cancel_event):
            return False

        # 存储对话内容
        if len(response_message) > 0:
            text_buff = "".join(response_message)
            self.tts.store_tts_text(current_sentence_id, text_buff)
            if not self._append_dialogue(
                Message(role="assistant", content=self._sanitize_dialogue_text(text_buff)),
                turn_sentence_id=current_sentence_id,
                cancel_event=cancel_event,
            ):
                return False

        if depth == 0:
            self._emit_tts_dto(
                TTSMessageDTO(
                    sentence_id=current_sentence_id,
                    sentence_type=SentenceType.LAST,
                    content_type=ContentType.ACTION,
                ),
                turn_sentence_id=current_sentence_id,
                cancel_event=cancel_event,
            )
            # 使用lambda延迟计算，只有在DEBUG级别时才执行get_llm_dialogue()
            self.logger.bind(tag=TAG).debug(
                lambda: json.dumps(
                    self.dialogue.get_llm_dialogue(), indent=4, ensure_ascii=False
                )
            )

        return True

    def _handle_function_result(
        self,
        tool_results,
        depth,
        streamed_text="",
        sentence_id=None,
        cancel_event=None,
    ):
        if self.is_turn_cancelled(sentence_id, cancel_event):
            return
        need_llm_tools = []
        record_tools = []

        for result, tool_call_data in tool_results:
            if result.action in [
                Action.RESPONSE,
                Action.NOTFOUND,
                Action.ERROR,
            ]:
                text = result.response if result.response else result.result
                if streamed_text and text in streamed_text:
                    self.logger.bind(tag=TAG).debug(
                        f"Skipping duplicate TTS for tool {tool_call_data['name']}, already streamed"
                    )
                else:
                    if self.is_turn_cancelled(sentence_id, cancel_event):
                        return
                    self.tts.tts_one_sentence(
                        self,
                        ContentType.TEXT,
                        content_detail=text,
                        sentence_id=sentence_id,
                    )
                    self.tts.store_tts_text(sentence_id or self.sentence_id, text)
                if not self._append_dialogue(
                    Message(role="assistant", content=self._sanitize_dialogue_text(text)),
                    turn_sentence_id=sentence_id,
                    cancel_event=cancel_event,
                ):
                    return
            elif result.action == Action.REQLLM:
                need_llm_tools.append((result, tool_call_data))
            elif result.action == Action.RECORD:
                record_tools.append((result, tool_call_data))
            else:
                pass

        # Action.RECORD：写入完整工具调用链（assistant(tool_calls) → tool(result) → assistant(response)）
        # 模型从历史中学到工具调用模式，不额外调用LLM
        if record_tools:
            # 构造 assistant 消息（含 tool_calls），记录"模型调用了哪些工具"
            all_tool_calls = [
                {
                    "id": tool_call_data["id"],
                    "function": {
                        "arguments": (
                            "{}"
                            if tool_call_data["arguments"] == ""
                            else tool_call_data["arguments"]
                        ),
                        "name": tool_call_data["name"],
                    },
                    "type": "function",
                    "index": idx,
                }
                for idx, (_, tool_call_data) in enumerate(record_tools)
            ]
            if not self._append_dialogue(
                Message(role="assistant", tool_calls=all_tool_calls),
                turn_sentence_id=sentence_id,
                cancel_event=cancel_event,
            ):
                return

            # 写入每条工具的执行结果，记录"工具返回了什么"
            for result, tool_call_data in record_tools:
                text = result.result or ""
                if not self._append_dialogue(
                    Message(
                        role="tool",
                        tool_call_id=(
                            str(uuid.uuid4())
                            if tool_call_data["id"] is None
                            else tool_call_data["id"]
                        ),
                        content=text,
                    ),
                    turn_sentence_id=sentence_id,
                    cancel_event=cancel_event,
                ):
                    return

            # 用固定文本作为最终回复，补全标准三段式，保证下一条消息是 user 而非接 tool
            response_parts = []
            for result, _ in record_tools:
                resp = result.response or result.result
                if resp:
                    response_parts.append(resp)
            if response_parts:
                if not self._append_dialogue(
                    Message(role="assistant", content=self._sanitize_dialogue_text(", ".join(response_parts))),
                    turn_sentence_id=sentence_id,
                    cancel_event=cancel_event,
                ):
                    return

        if need_llm_tools:
            all_tool_calls = [
                {
                    "id": tool_call_data["id"],
                    "function": {
                        "arguments": (
                            "{}"
                            if tool_call_data["arguments"] == ""
                            else tool_call_data["arguments"]
                        ),
                        "name": tool_call_data["name"],
                    },
                    "type": "function",
                    "index": idx,
                }
                for idx, (_, tool_call_data) in enumerate(need_llm_tools)
            ]
            if not self._append_dialogue(
                Message(role="assistant", tool_calls=all_tool_calls),
                turn_sentence_id=sentence_id,
                cancel_event=cancel_event,
            ):
                return

            for result, tool_call_data in need_llm_tools:
                text = result.result
                if text is not None and len(text) > 0:
                    if not self._append_dialogue(
                        Message(
                            role="tool",
                            tool_call_id=(
                                str(uuid.uuid4())
                                if tool_call_data["id"] is None
                                else tool_call_data["id"]
                            ),
                            content=text,
                        ),
                        turn_sentence_id=sentence_id,
                        cancel_event=cancel_event,
                    ):
                        return

            self.chat(None, depth=depth + 1, sentence_id=sentence_id, cancel_event=cancel_event)

    def _report_worker(self):
        """聊天记录上报工作线程"""
        while not self.stop_event.is_set():
            try:
                # 从队列获取数据，设置超时以便定期检查停止事件
                item = self.report_queue.get(timeout=1)
                if item is None:  # 检测毒丸对象
                    break
                try:
                    # 检查线程池状态
                    if self.executor is None:
                        continue
                    # 提交任务到线程池
                    self.executor.submit(self._process_report, *item)
                except Exception as e:
                    self.logger.bind(tag=TAG).error(f"聊天记录上报线程异常: {e}")
            except queue.Empty:
                continue
            except Exception as e:
                self.logger.bind(tag=TAG).error(f"聊天记录上报工作线程异常: {e}")

        self.logger.bind(tag=TAG).info("聊天记录上报线程已退出")

    def _process_report(self, type, text, audio_data, report_time):
        """处理上报任务"""
        try:
            # 执行异步上报（在事件循环中运行）
            asyncio.run(report(self, type, text, audio_data, report_time))
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"上报处理异常: {e}")
        finally:
            # 标记任务完成
            self.report_queue.task_done()

    def clearSpeakStatus(self):
        self.client_is_speaking = False
        self.logger.bind(tag=TAG).debug(f"清除服务端讲话状态")

    async def close(self, ws=None, code: int = 1000, reason: str = ""):
        """资源清理方法 (Đóng kết nối WebSocket và thu hồi toàn bộ tài nguyên)."""
        try:
            target_ws = ws or getattr(self, "websocket", None)
            # 清理 VAD 连接资源
            if (
                    hasattr(self, "vad")
                    and self.vad
                    and hasattr(self.vad, "release_conn_resources")
            ):
                self.vad.release_conn_resources(self)

            # 清理opus解码器
            if hasattr(self, "_connection_opus_decoder"):
                try:
                    delattr(self, "_connection_opus_decoder")
                except Exception:
                    pass

            # 清理音频缓冲区
            if hasattr(self, "audio_buffer"):
                self.audio_buffer.clear()

            # 取消超时任务
            if self.timeout_task and not self.timeout_task.done():
                self.timeout_task.cancel()
                try:
                    await self.timeout_task
                except asyncio.CancelledError:
                    pass
                self.timeout_task = None

            # 取消AEC缓存清理任务
            if hasattr(self, "_aec_cache_cleanup_task") and self._aec_cache_cleanup_task and not self._aec_cache_cleanup_task.done():
                self._aec_cache_cleanup_task.cancel()
                try:
                    await self._aec_cache_cleanup_task
                except asyncio.CancelledError:
                    pass
                self._aec_cache_cleanup_task = None

            # 清理AEC缓存
            if hasattr(self, "aec_audio_cache"):
                self.aec_audio_cache.clear()
                self.aec_audio_cache_time.clear()

            # 清理工具处理器资源
            if hasattr(self, "func_handler") and self.func_handler:
                try:
                    await self.func_handler.cleanup()
                except Exception as cleanup_error:
                    self.logger.bind(tag=TAG).error(
                        f"清理工具处理器时出错: {cleanup_error}"
                    )

            # 触发停止事件
            if self.stop_event:
                self.stop_event.set()

            # 清空任务队列
            self.clear_queues()

            # 关闭WebSocket连接
            try:
                if target_ws:
                    try:
                        if hasattr(target_ws, "closed") and not target_ws.closed:
                            await target_ws.close(code=code, reason=reason)
                        elif hasattr(target_ws, "state") and target_ws.state.name != "CLOSED":
                            await target_ws.close(code=code, reason=reason)
                        else:
                            await target_ws.close(code=code, reason=reason)
                    except Exception:
                        pass
            except Exception as ws_error:
                self.logger.bind(tag=TAG).error(f"关闭WebSocket连接时出错: {ws_error}")

            if self.tts:
                await self.tts.close()
            if self.asr:
                await self.asr.close()

            # 最后关闭线程池（避免阻塞）
            if self.executor:
                try:
                    self.executor.shutdown(wait=False)
                except Exception as executor_error:
                    self.logger.bind(tag=TAG).error(
                        f"关闭线程池时出错: {executor_error}"
                    )
                self.executor = None
            self.logger.bind(tag=TAG).info("连接资源已释放")
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"关闭连接时出错: {e}")
        finally:
            # 确保停止事件被设置
            if self.stop_event:
                self.stop_event.set()

    def clear_queues(self):
        """清空所有任务队列"""
        if self.tts:
            self.logger.bind(tag=TAG).debug(
                f"开始清理: TTS队列大小={self.tts.tts_text_queue.qsize()}, 音频队列大小={self.tts.tts_audio_queue.qsize()}"
            )

            # 使用非阻塞方式清空队列
            for q in [
                self.tts.tts_text_queue,
                self.tts.tts_audio_queue,
                self.report_queue,
            ]:
                if not q:
                    continue
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break

            # 重置音频流控器（取消后台任务并清空队列）
            if hasattr(self, "audio_rate_controller") and self.audio_rate_controller:
                self.audio_rate_controller.reset()
                self.logger.bind(tag=TAG).debug("已重置音频流控器")

            self.logger.bind(tag=TAG).debug(
                f"清理结束: TTS队列大小={self.tts.tts_text_queue.qsize()}, 音频队列大小={self.tts.tts_audio_queue.qsize()}"
            )

    def reset_audio_states(self):
        """
        重置所有音频相关状态(VAD + ASR)
        """
        # Reset VAD states
        self.client_audio_buffer.clear()
        self.client_have_voice = False
        self.client_voice_stop = False
        self.client_voice_window.clear()
        self.last_is_voice = False
        self.speech_frames_count = 0
        self.vad_last_voice_time = 0.0

        # Reset Silero VAD hidden states
        if hasattr(self, "_vad_state"):
            try:
                delattr(self, "_vad_state")
            except Exception:
                pass
        if hasattr(self, "_vad_context"):
            try:
                delattr(self, "_vad_context")
            except Exception:
                pass

        # Clear ASR buffers
        self.asr_audio.clear()
        self.just_woken_up = False

        self.logger.bind(tag=TAG).debug("All audio states reset.")

    def drain_asr_audio_queue(self) -> int:
        """Xả sạch các gói PCM tồn đọng trong asr_audio_queue và trả về số gói đã xả."""
        q = getattr(self, "asr_audio_queue", None)
        if not isinstance(q, queue.Queue):
            return 0
        drained = 0
        while True:
            try:
                q.get_nowait()
                drained += 1
            except queue.Empty:
                break
        return drained

    def chat_and_close(self, text):
        """Chat with the user and then close the connection"""
        try:
            # Use the existing chat method
            self.chat(text)

            # After chat is complete, close the connection
            self.close_after_chat = True
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Chat and close error: {str(e)}")

    async def _check_timeout(self):
        """检查连接超时"""
        try:
            while not self.stop_event.is_set():
                last_activity_time = self.last_activity_time
                if self.need_bind:
                    last_activity_time = self.first_activity_time

                # Nếu thiết bị đang phát nhạc trực tuyến, đóng băng timeout kiểm tra ngắt kết nối
                if getattr(self, "is_playing_music", False):
                    self.last_activity_time = time.time() * 1000
                    await asyncio.sleep(10)
                    continue

                # 检查是否超时（只有在时间戳已初始化的情况下）
                if last_activity_time > 0.0:
                    current_time = time.time() * 1000
                    if current_time - last_activity_time > self.timeout_seconds * 1000:
                        if not self.stop_event.is_set():
                            self.logger.bind(tag=TAG).info("连接超时，准备关闭")
                            # 设置停止事件，防止重复处理
                            self.stop_event.set()
                            # 使用 try-except 包装关闭操作，确保不会因为异常而阻塞
                            try:
                                await self.close(self.websocket)
                            except Exception as close_error:
                                self.logger.bind(tag=TAG).error(
                                    f"超时关闭连接时出错: {close_error}"
                                )
                        break
                # 每10秒检查一次，避免过于频繁
                await asyncio.sleep(10)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"超时检查任务出错: {e}")
        finally:
            self.logger.bind(tag=TAG).info("超时检查任务已退出")

    async def _check_aec_cache_expiry(self):
        """定期清理过期的AEC缓存"""
        try:
            while not self.stop_event.is_set():
                if hasattr(self, "aec_audio_cache") and self.aec_audio_cache:
                    current_time = time.time()
                    expired_keys = [
                        ts for ts, cache_time in list(self.aec_audio_cache_time.items())
                        if current_time - cache_time > 120  # 2分钟过期
                    ]
                    for ts in expired_keys:
                        self.aec_audio_cache.pop(ts, None)
                        self.aec_audio_cache_time.pop(ts, None)
                    if expired_keys:
                        self.logger.bind(tag=TAG).debug(f"[AEC] 清理过期缓存 {len(expired_keys)} 条")
                # 每30秒检查一次
                await asyncio.sleep(30)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"AEC缓存清理任务出错: {e}")

    @staticmethod
    def _extract_direct_answer_response(arguments_str):
        """从 direct_answer 的参数中提取 response 值。
        优先使用 json.loads 标准解析，流式阶段 fallback 到字符串提取。
        """
        if not arguments_str:
            return ""
        # 优先尝试标准 JSON 解析（适用于完整且格式正确的 JSON）
        try:
            data = json.loads(arguments_str)
            if isinstance(data, dict) and "response" in data:
                return data["response"]
        except (json.JSONDecodeError, TypeError):
            pass
        # Fallback：流式阶段 JSON 可能不完整，使用字符串提取
        marker = '"response": "'
        idx = arguments_str.find(marker)
        if idx < 0:
            marker = '"response":"'
            idx = arguments_str.find(marker)
        if idx < 0:
            return ""
        start = idx + len(marker)
        raw = arguments_str[start:]
        # 去掉末尾的 JSON 闭合符号（如果已完整）
        if raw.endswith('"}'):
            raw = raw[:-2]
        elif raw.endswith('"'):
            raw = raw[:-1]
        # 处理 JSON 转义
        raw = raw.replace('\\"', '"').replace('\\n', '\n').replace('\\\\', '\\')
        return raw

    @staticmethod
    def _clean_response_garbage(text, strip_trailing_whitespace: bool = True):
        """清理 response 中可能泄漏的 JSON 闭合符号。
        模型有时会在 response 内容中生成 JSON 闭合字符（如 ）"}} 或 '})，
        这些不是故事内容的一部分，需要去除。
        Khi đang stream giữa chừng (strip_trailing_whitespace=False), phải giữ nguyên dấu cách cuối chunk
        để tránh làm dính hai từ liền kề nhau.
        """
        if not text:
            return text
        # 清理独立一行的 JSON 闭合垃圾（如 ）"}}  '}}  "}}  }}  } ）
        _garbage_chars = frozenset('")\'}）')
        lines = text.split('\n')
        cleaned = []
        for line in lines:
            stripped = line.strip()
            if stripped and len(stripped) <= 8 and all(c in _garbage_chars for c in stripped):
                continue
            cleaned.append(line)
        result = '\n'.join(cleaned)
        if strip_trailing_whitespace:
            # 清理末尾残留的 JSON 闭合符号
            return re.sub(r'["\'}\]]+$', '', result.rstrip()).rstrip()
        return re.sub(r'["\'}\]]+$', '', result)

    @staticmethod
    def _sanitize_dialogue_text(text: str) -> str:
        """Đảm bảo text đưa vào lịch sử hội thoại (dialogue) không chứa tiếng Trung gây ô nhiễm context."""
        if not text:
            return text
        import re
        cjk_pattern = r'[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]'
        if re.search(cjk_pattern, text):
            cleaned = re.sub(cjk_pattern, ' ', text).strip()
            words_only = re.sub(r'[^\w\s\d]', ' ', cleaned).strip()
            if len(words_only.split()) < 2:
                return "Dạ câu vừa rồi mình chưa nghe rõ, bạn nói lại giúp mình nhé!"
            return re.sub(r'\s+', ' ', cleaned).strip()
        return text

    def _merge_tool_calls(self, tool_calls_list, tools_call):
        """合并工具调用列表

        Args:
            tool_calls_list: 已收集的工具调用列表
            tools_call: 新的工具调用
        """
        for tool_call in tools_call:
            tool_index = getattr(tool_call, "index", None)
            if tool_index is None:
                if tool_call.function.name:
                    # 有 function_name，说明是新的工具调用
                    tool_index = len(tool_calls_list)
                else:
                    tool_index = len(tool_calls_list) - 1 if tool_calls_list else 0

            # 确保列表有足够的位置
            if tool_index >= len(tool_calls_list):
                tool_calls_list.append({"id": "", "name": "", "arguments": ""})

            # 更新工具调用信息
            if tool_call.id:
                tool_calls_list[tool_index]["id"] = tool_call.id
            if tool_call.function.name:
                tool_calls_list[tool_index]["name"] = tool_call.function.name
            if tool_call.function.arguments:
                tool_calls_list[tool_index]["arguments"] += tool_call.function.arguments
