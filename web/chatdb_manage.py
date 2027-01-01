import asyncio
import aiosqlite
#抄(x)借鉴自llmDB

DATABASE_FILE = "data/dataBase/webui_chat_database.db"

# --- 异步数据库操作 ---

async def init_db():
    """初始化数据库"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS conversation_history (
                msg_id INTEGER PRIMARY KEY,
                data TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS file_list (
                origin_url TEXT PRIMARY KEY,
                data TEXT
            )
        """)
        await db.commit()

async def get_msg(start = 0,end = 1)->list:
    """获取历史聊天记录"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        #按照msg_id（ms时间戳）降序排序，取第start到第end个
        async with db.execute("SELECT data FROM conversation_history ORDER BY msg_id DESC LIMIT ? OFFSET ?", (end - start + 1, start)) as cursor:
            results = await cursor.fetchall()
            if results:
                return results
            else:
                return []


async def get_msg_since(since_id: int, limit: int = 50) -> list:
    """? msg_id ?? since_id ????????? msg_id ????"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        async with db.execute("SELECT data FROM conversation_history WHERE msg_id > ? ORDER BY msg_id ASC LIMIT ?", (since_id, limit)) as cursor:
            results = await cursor.fetchall()
            return results or []

async def get_android_history_records(since_id: int = 0, limit: int = 50) -> list:
    """? Android ?????????? [(msg_id, data), ...]??????????"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        if since_id and since_id > 0:
            async with db.execute(
                "SELECT msg_id, data FROM conversation_history WHERE msg_id > ? ORDER BY msg_id ASC LIMIT ?",
                (since_id, limit)
            ) as cursor:
                return await cursor.fetchall() or []
        else:
            async with db.execute(
                "SELECT msg_id, data FROM conversation_history ORDER BY msg_id DESC LIMIT ?",
                (limit,)
            ) as cursor:
                rows = await cursor.fetchall() or []
                return list(reversed(rows))

async def update_msg(msg_id, data):
    """更新聊天记录"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO conversation_history (msg_id, data) VALUES (?, ?)",
                         (msg_id, data))
        await db.commit()

async def delete_specified_msg(msg_id):
    """删除指定id的聊天记录"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        await db.execute("DELETE FROM conversation_history WHERE msg_id = ?", (msg_id,))
        await db.commit()

async def delete_all_msg():
    """清理所有聊天记录"""
    async with aiosqlite.connect(DATABASE_FILE) as db:
        await db.execute("DELETE FROM conversation_history")
        await db.execute("DELETE FROM file_list")
        await db.commit()
        print("已清理WebUI的所有对话记录。")


async def delete_msgs_by_mode(chat_mode: str) -> int:
    """按对话模式（private / group）选择性清理聊天记录，返回删除条数"""
    import json as _json

    target_mode = str(chat_mode or "").strip().lower()
    if target_mode not in ("private", "group"):
        await delete_all_msg()
        return -1

    def _infer_mode(raw_str: str) -> str:
        try:
            obj = _json.loads(raw_str)
        except Exception:
            return "group"
        if not isinstance(obj, dict):
            return "group"
        explicit = str(obj.get("chat_mode") or "").strip().lower()
        if explicit in ("private", "group"):
            return explicit
        msg_obj = obj.get("message")
        if isinstance(msg_obj, dict):
            act = str(msg_obj.get("action") or "").strip().lower()
            if act in ("send_private_msg", "send_private_forward_msg", "upload_private_file"):
                return "private"
            if act in ("send_group_msg", "send_group_forward_msg", "upload_group_file"):
                return "group"
        return "group"

    deleted = 0
    async with aiosqlite.connect(DATABASE_FILE) as db:
        async with db.execute("SELECT msg_id, data FROM conversation_history") as cursor:
            rows = await cursor.fetchall() or []
        to_delete = [(mid,) for mid, data_str in rows if _infer_mode(data_str) == target_mode]
        if to_delete:
            await db.executemany("DELETE FROM conversation_history WHERE msg_id = ?", to_delete)
            await db.commit()
            deleted = len(to_delete)
    return deleted

async def get_file_storage(origin_url):
    async with aiosqlite.connect(DATABASE_FILE) as db:
        #按照msg_id（ms时间戳）降序排序，取第start到第end个
        async with db.execute("SELECT data FROM file_list WHERE origin_url = ?", (origin_url,)) as cursor:
            result = await cursor.fetchone()
            if result:
                return result[0]
            else:
                return None

async def update_file_storage(origin_url, file_name):
    async with aiosqlite.connect(DATABASE_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO file_list (origin_url, data) VALUES (?, ?)", (origin_url, file_name))
        await db.commit()

asyncio.run(init_db())
