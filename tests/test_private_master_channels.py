import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


class TestPrivateMasterChannels(unittest.TestCase):
    def test_dual_bot_manager_attaches_adapter_source_on_secondary_private_reply(self):
        """副 Bot 发送私聊/群聊回包时必须附带 adapter_source，且 ContextVar 事后正确复位。"""
        from developTools.adapters.websocket_adapter import WebSocketBot, _secondary_action_source
        from developTools.event.events import PrivateMessageEvent
        from framework_common.framework_util.DualBotManager import DualBotManager

        class DummyPrimary:
            def __init__(self):
                self.id = 999999
                self.logger = SimpleNamespace(
                    info=lambda *a, **k: None,
                    info_msg=lambda *a, **k: None,
                    warning=lambda *a, **k: None,
                    error=lambda *a, **k: None,
                    debug=lambda *a, **k: None,
                )
                self.event_bus = SimpleNamespace(emit=lambda *a, **k: None)
                self.primary_sent = []

            async def send(self, event, components, Quote=False):
                self.primary_sent.append((event, components, Quote))
                return {"status": "ok"}

        primary = DummyPrimary()
        secondary = WebSocketBot(uri="ws://127.0.0.1:5007/api/ws")
        secondary.is_secondary = True

        captured_frames = []

        async def fake_send_ws_text(_target, payload_text: str):
            frame = json.loads(payload_text)
            captured_frames.append(frame)
            echo = frame.get("echo")
            fut = secondary.response_callbacks.get(echo)
            if fut and not fut.done():
                fut.set_result({"status": "ok", "retcode": 0, "data": {"message_id": 123}, "echo": echo})

        secondary._ws_client_socket = object()
        secondary._select_api_ws_target = lambda: secondary._ws_client_socket
        secondary._send_ws_text = fake_send_ws_text

        DualBotManager(primary, secondary, target_group_id=[879886836, 222222])

        ev_android = PrivateMessageEvent(
            post_type="message",
            sub_type="friend",
            message_type="private",
            message_id=101,
            user_id=12345678,
            message=[{"type": "text", "data": {"text": "你好"}}],
            raw_message="你好",
            font=14,
            sender={"user_id": 12345678, "nickname": "主人"},
            adapter_source="android",
        )
        ev_webui = PrivateMessageEvent(
            post_type="message",
            sub_type="friend",
            message_type="private",
            message_id=102,
            user_id=12345678,
            message=[{"type": "text", "data": {"text": "hi"}}],
            raw_message="hi",
            font=14,
            sender={"user_id": 12345678, "nickname": "主人"},
            adapter_source="webui",
        )

        async def _run():
            await primary.send(ev_android, "来自 Android 私聊回复")
            await primary.send(ev_webui, "来自 WebUI 私聊回复")
            self.assertIsNone(_secondary_action_source.get())

        asyncio.run(_run())

        self.assertEqual(len(captured_frames), 2)
        self.assertEqual(captured_frames[0]["action"], "send_private_msg")
        self.assertEqual(captured_frames[0]["params"]["user_id"], 12345678)
        self.assertEqual(captured_frames[0]["adapter_source"], "android")
        self.assertEqual(captured_frames[1]["action"], "send_private_msg")
        self.assertEqual(captured_frames[1]["params"]["user_id"], 12345678)
        self.assertEqual(captured_frames[1]["adapter_source"], "webui")

    def test_telegram_adapter_blocks_webui_and_android_private_replies(self):
        """即使 Telegram 账号绑定了主人 QQ，WebUI / Android 的私聊回包也绝不能误发到 Telegram。"""
        from developTools.adapters.telegram_adapter import TelegramAdapter

        adapter = TelegramAdapter(token="test-token", hub_ws_url="ws://127.0.0.1:5007/api/ws", default_qq_id=12345678)
        adapter.tg_user_bindings = {99887766: 12345678}

        self.assertIsNone(adapter._resolve_target_chat({
            "action": "send_private_msg",
            "adapter_source": "webui",
            "params": {"user_id": 12345678, "message": []},
        }))
        self.assertIsNone(adapter._resolve_target_chat({
            "action": "send_private_msg",
            "adapter_source": "android",
            "params": {"user_id": 12345678, "message": []},
        }))

        self.assertEqual(adapter._resolve_target_chat({
            "action": "send_private_msg",
            "adapter_source": "telegram",
            "params": {"user_id": 99887766, "message": []},
        }), 99887766)
        self.assertEqual(adapter._resolve_target_chat({
            "action": "send_group_msg",
            "adapter_source": "telegram",
            "params": {"group_id": 11111299887766, "message": []},
        }), 99887766)

    def test_server_android_ask_defaults_to_private_and_captures_private_reply(self):
        """验证 /api/android/ask 默认注入 PrivateMessageEvent 且 WebSocket 回包能正确唤醒并过滤群聊噪音。"""
        import web.server_new as server_new
        chatdb_manage = sys.modules["chatdb_manage"]

        with tempfile.TemporaryDirectory() as td:
            test_db = os.path.join(td, "test_webui_chat.db")
            sent_to_bot = []

            class FakeBotWs:
                def send(self, raw: str):
                    payload = json.loads(raw)
                    sent_to_bot.append(payload)
                    if payload.get("post_type") == "message" and payload.get("adapter_source") == "android":
                        uid = payload["user_id"]
                        reply_action = {
                            "action": "send_private_msg",
                            "adapter_source": "android",
                            "params": {
                                "user_id": uid,
                                "message": [{"type": "text", "data": {"text": "收到你的私聊啦~"}}],
                            },
                        }

                        def _deliver():
                            for w_uid, ev in list(server_new.android_pending_events.items()):
                                if w_uid == uid:
                                    txt, imgs = server_new._extract_action_text_and_images(reply_action)
                                    mid = server_new._next_chat_db_id()
                                    server_new.android_pending_responses[w_uid] = {
                                        "reply": txt,
                                        "images": imgs,
                                        "msg_id": mid,
                                    }
                                    asyncio.run(
                                        server_new.update_msg(
                                            mid,
                                            json.dumps({
                                                "role": "start",
                                                "message_id": mid,
                                                "chat_mode": "private",
                                                "source": "android",
                                                "message": reply_action,
                                            }, ensure_ascii=False),
                                        )
                                    )
                                    ev.set()

                        threading.Thread(target=_deliver, daemon=True).start()

            fake_ws = FakeBotWs()
            with (
                patch.object(chatdb_manage, "DATABASE_FILE", test_db),
                patch.object(server_new, "_get_configured_master_id", return_value=88886666),
                patch.object(server_new, "verify_external_request_auth", return_value=(True, "")),
                patch.object(server_new, "websocket_authenticated", return_value=True),
                patch.object(server_new, "clients", {fake_ws}),
                patch.object(server_new.time, "sleep", lambda _s: None),
            ):
                asyncio.run(chatdb_manage.init_db())
                client = server_new.app.test_client()
                resp = client.post("/api/android/ask", json={"text": "今天私聊测试", "timeout": 10})
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(body["chat_mode"], "private")
                self.assertEqual(body["reply"], "收到你的私聊啦~")

                self.assertEqual(len(sent_to_bot), 1)
                ev = sent_to_bot[0]
                self.assertEqual(ev["message_type"], "private")
                self.assertEqual(ev["sub_type"], "friend")
                self.assertEqual(ev["user_id"], 88886666)
                self.assertNotIn("group_id", ev)
                self.assertEqual(ev["adapter_source"], "android")
                self.assertTrue(all(seg.get("type") != "at" for seg in ev["message"]))

                # 写入一条群聊模拟噪音，验证 /api/android/history 默认不混入
                noise_id = server_new._next_chat_db_id()
                asyncio.run(
                    server_new.update_msg(
                        noise_id,
                        json.dumps({
                            "role": "end",
                            "message_id": noise_id,
                            "chat_mode": "group",
                            "source": "webui",
                            "message": [{"type": "text", "data": {"text": "群聊模拟噪音指令"}}],
                        }, ensure_ascii=False),
                    )
                )
                hist_resp = client.get("/api/android/history?limit=20")
                self.assertEqual(hist_resp.status_code, 200)
                hist_texts = [m["text"] for m in hist_resp.get_json()["messages"]]
                self.assertIn("今天私聊测试", hist_texts)
                self.assertIn("收到你的私聊啦~", hist_texts)
                self.assertNotIn("群聊模拟噪音指令", hist_texts)

                # 按模式清理仅删除群聊模拟记录，保留私聊记录
                deleted = asyncio.run(chatdb_manage.delete_msgs_by_mode("group"))
                self.assertEqual(deleted, 1)
                hist_after = client.get("/api/android/history?limit=20").get_json()["messages"]
                self.assertEqual(len(hist_after), 2)

    def test_server_ws_default_private_and_mode_switch(self):
        """验证 /api/ws 收到前端数组消息默认包装为 PrivateMessageEvent，并支持显式切换 group 与 Android 合并转发私聊回包。"""
        import web.server_new as server_new
        chatdb_manage = sys.modules["chatdb_manage"]

        with tempfile.TemporaryDirectory() as td:
            test_db = os.path.join(td, "test_ws_modes.db")
            outbound_to_bot = []

            class FakePeer:
                def send(self, raw: str):
                    outbound_to_bot.append(json.loads(raw))

            class FakeClientWs:
                def __init__(self, frames):
                    self._frames = list(frames)
                    self.sent = []

                def receive(self):
                    return self._frames.pop(0) if self._frames else None

                def send(self, raw: str):
                    self.sent.append(json.loads(raw))

                def close(self, **_kwargs):
                    pass

            peer = FakePeer()
            ev = threading.Event()
            with (
                patch.object(chatdb_manage, "DATABASE_FILE", test_db),
                patch.object(server_new, "_get_configured_master_id", return_value=77775555),
                patch.object(server_new, "websocket_authenticated", return_value=True),
                patch.object(server_new, "clients", {peer}),
            ):
                asyncio.run(chatdb_manage.init_db())
                server_new.android_pending_events[77775555] = ev
                server_new.android_pending_responses[77775555] = {"reply": "", "images": [], "msg_id": 0}
                try:
                    ws_client = FakeClientWs([
                        json.dumps([
                            {"msg_id": 1001},
                            {"type": "at", "data": {"qq": "1000000", "name": "Eridanus"}},
                            {"type": "text", "data": {"text": "默认走私聊"}},
                        ]),
                        json.dumps([
                            {"msg_id": 1002, "chat_mode": "group"},
                            {"type": "at", "data": {"qq": "1000000", "name": "Eridanus"}},
                            {"type": "text", "data": {"text": "群聊模拟测试"}},
                        ]),
                        json.dumps({
                            "action": "send_private_forward_msg",
                            "adapter_source": "android",
                            "params": {
                                "user_id": 77775555,
                                "messages": [
                                    {"type": "node", "data": {"name": "Bot", "content": [{"type": "text", "data": {"text": "合并汇报内容"}}]}}
                                ],
                            },
                        }),
                    ])

                    server_new._handle_websocket_connection(ws_client)

                    self.assertEqual(len(outbound_to_bot), 3)
                    ev_priv = outbound_to_bot[0]
                    self.assertEqual(ev_priv["message_type"], "private")
                    self.assertEqual(ev_priv["user_id"], 77775555)
                    self.assertNotIn("group_id", ev_priv)
                    self.assertEqual(ev_priv["message"], [{"type": "text", "data": {"text": "默认走私聊"}}])

                    ev_grp = outbound_to_bot[1]
                    self.assertEqual(ev_grp["message_type"], "group")
                    self.assertEqual(ev_grp["group_id"], 879886836)
                    self.assertEqual(ev_grp["user_id"], 77775555)
                    self.assertTrue(any(seg.get("type") == "at" for seg in ev_grp["message"]))

                    self.assertTrue(ev.is_set())
                    self.assertEqual(server_new.android_pending_responses[77775555]["reply"], "合并汇报内容")

                    rows = asyncio.run(chatdb_manage.get_msg(0, 50))
                    self.assertEqual(len(rows), 3)
                    parsed_modes = [json.loads(r[0]).get("chat_mode") for r in rows]
                    self.assertEqual(parsed_modes.count("private"), 2)
                    self.assertEqual(parsed_modes.count("group"), 1)
                finally:
                    server_new.android_pending_events.pop(77775555, None)
                    server_new.android_pending_responses.pop(77775555, None)

    def test_rag_and_context_scope_unified_across_qq_webui_live2d_android(self):
        """验证 QQ 私聊、WebUI 私聊、Live2D 私聊、Android 私聊共享完全一致的 RAG scope 与上下文键。"""
        from run.core_reply.service.context_manager import ContextManager
        from run.core_reply.service.rag_memory import RAGMemory

        master_id = 123456789
        cm = ContextManager.__new__(ContextManager)
        self.assertEqual(cm.session_key_for(None, master_id), f"ctx:private:{master_id}")
        self.assertNotEqual(cm.session_key_for(879886836, master_id), f"ctx:private:{master_id}")
        self.assertNotEqual(cm.session_key_for(222222, master_id), f"ctx:private:{master_id}")

        rag = object.__new__(RAGMemory)
        self.assertEqual(rag.scope_for(None, master_id), f"private:{master_id}")
        self.assertEqual(rag.scope_for(879886836, master_id), "group:879886836")
        self.assertEqual(rag.scope_for(222222, master_id), "group:222222")


if __name__ == "__main__":
    unittest.main()
