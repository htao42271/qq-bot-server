import asyncio
import base64
import hashlib
import logging
import math
import os
import re
import time
from pathlib import Path
from threading import Thread
from typing import Any, Callable, TypeVar

import aiohttp
import botpy
import pikepdf
from botpy.http import Route
from botpy.message import GroupMessage
from dotenv import load_dotenv
from jmcomic import Feature, JmOption, download_album

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = PROJECT_ROOT / "output"
BUFFER_DIR = PROJECT_ROOT / "buffer"
ENV_FILE = Path(__file__).with_name(".env")

DIRECT_FILE_LIMIT = 5 * 1000 * 1000
MAX_FILE_SIZE = 200 * 1024 * 1024
SPLIT_TARGET_SIZE = int(MAX_FILE_SIZE * 0.9)
MAX_SPLIT_PARTS = 4
MAX_PASSIVE_REPLIES = 5
MD5_10M_SIZE = 10_002_432
UPLOAD_RETRIES = 3
MAX_QUEUE_SIZE = int(os.getenv("MAX_QUEUE_SIZE", "5"))
USER_COOLDOWN_SECONDS = int(os.getenv("USER_COOLDOWN_SECONDS", "60"))

T = TypeVar("T")

load_dotenv(ENV_FILE)
APPID = os.getenv("QQ_BOT_APPID")
SECRET = os.getenv("QQ_BOT_SECRET")

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger("jmcomic-bot")
logger.setLevel(logging.INFO)

# 业务日志同时写入 botpy.log，避免控制台关闭后无法追溯上传失败原因。
file_handler = logging.FileHandler(PROJECT_ROOT / "botpy.log", encoding="utf-8")
file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
logger.addHandler(file_handler)

# jmcomic 自带日志默认只输出到隐藏的控制台，这里也接一份到 botpy.log。
jm_logger = logging.getLogger("jmcomic")
jm_logger.setLevel(logging.INFO)
jm_file_handler = logging.FileHandler(PROJECT_ROOT / "botpy.log", encoding="utf-8")
jm_file_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] jmcomic [%(threadName)s]:【%(topic)s】%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
jm_logger.addHandler(jm_file_handler)


def extract_album_id(content: str) -> str | None:
    """从“JM123456”或“123456其他文字”中提取车牌号。"""
    match = re.search(r"(?:JM\s*)?(\d{3,})", content, flags=re.IGNORECASE)
    return match.group(1) if match else None


def download_once(album_id: str, impl: str) -> None:
    """用指定客户端下载一次，导出文件名固定为请求时的数字 ID。"""
    option = JmOption.construct(
        {
            "dir_rule": {"base_dir": str(BUFFER_DIR)},
            "client": {"impl": impl},
        }
    )
    download_album(
        album_id,
        option=option,
        extra=Feature.export_pdf(
            pdf_dir=str(OUTPUT_DIR),
            filename_rule=album_id,
            delete_original_file=True,
        ),
    )


def download_jm(album_id: str) -> Path:
    """下载本子、导出 PDF，并返回 PDF 路径。"""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    BUFFER_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = OUTPUT_DIR / f"{album_id}.pdf"

    if pdf_path.is_file() and pdf_path.stat().st_size > 0:
        logger.info("复用已有 PDF：%s", pdf_path.name)
        return pdf_path

    last_error: Exception | None = None
    for impl in ("api", "html"):
        try:
            download_once(album_id, impl)
        except Exception as exc:
            last_error = exc
            logger.warning("%s 客户端下载失败：%s", impl, exc)
        if pdf_path.is_file() and pdf_path.stat().st_size > 0:
            logger.info("使用 %s 客户端下载成功：%s", impl, pdf_path.name)
            return pdf_path
        logger.warning("%s 客户端未生成有效 PDF，尝试下一个客户端", impl)

    detail = f"；最后错误：{str(last_error)[:60]}" if last_error else ""
    raise ValueError(f"JM{album_id} 下载失败：上游返回 0 张图片{detail}")


def split_pdf_into_parts(pdf_path: Path) -> list[Path]:
    """把超过单文件上限的 PDF 拆成多个可发送的分卷。"""
    file_size = pdf_path.stat().st_size
    if file_size <= MAX_FILE_SIZE:
        return [pdf_path]

    with pikepdf.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        if total_pages == 0:
            raise ValueError(f"{pdf_path.name} 没有可拆分的页面")

        estimated_parts = math.ceil(file_size / SPLIT_TARGET_SIZE)
        if estimated_parts > MAX_SPLIT_PARTS:
            raise ValueError(
                f"PDF 大小 {file_size / 1024 / 1024:.1f} MiB，拆分后仍需超过 "
                f"{MAX_SPLIT_PARTS} 个文件，请先压缩"
            )

        pages_per_part = math.ceil(total_pages / estimated_parts)
        page_starts = list(range(0, total_pages, pages_per_part))
        parts_needed = len(page_starts)

        part_paths = [
            pdf_path.with_name(f"{pdf_path.stem}_part{i}.pdf")
            for i in range(1, parts_needed + 1)
        ]
        if all(
            part.is_file() and 0 < part.stat().st_size <= MAX_FILE_SIZE
            for part in part_paths
        ):
            logger.info("复用已拆分的 PDF：%s", ", ".join(p.name for p in part_paths))
            return part_paths

        temp_paths = [part.with_suffix(".pdf.tmp") for part in part_paths]
        try:
            for temp_path, start in zip(temp_paths, page_starts):
                chunk = pikepdf.Pdf.new()
                for page in pdf.pages[start : start + pages_per_part]:
                    chunk.pages.append(page)
                chunk.save(str(temp_path))
                chunk.close()

            for temp_path, part_path in zip(temp_paths, part_paths):
                size = temp_path.stat().st_size
                if size == 0 or size > MAX_FILE_SIZE:
                    raise ValueError(
                        f"分卷 {temp_path.name} 大小为 {size} 字节，超过可发送上限"
                    )
                temp_path.replace(part_path)
        finally:
            for temp_path in temp_paths:
                if temp_path.exists():
                    temp_path.unlink()

    logger.info("PDF 已拆分为 %s 个分卷，每份约 %s 页", parts_needed, pages_per_part)
    return part_paths


def compute_file_hashes(path: Path) -> dict[str, str]:
    """计算 QQ 分片上传要求的 MD5、SHA1 和文件前 10002432 字节 MD5。"""
    md5_hash = hashlib.md5()
    sha1_hash = hashlib.sha1()
    md5_10m_hash = hashlib.md5()
    first_bytes_remaining = MD5_10M_SIZE

    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            md5_hash.update(chunk)
            sha1_hash.update(chunk)
            if first_bytes_remaining > 0:
                first_chunk = chunk[:first_bytes_remaining]
                md5_10m_hash.update(first_chunk)
                first_bytes_remaining -= len(first_chunk)

    md5 = md5_hash.hexdigest()
    return {
        "md5": md5,
        "sha1": sha1_hash.hexdigest(),
        "md5_10m": md5 if path.stat().st_size <= MD5_10M_SIZE else md5_10m_hash.hexdigest(),
    }


def read_file_chunk(path: Path, offset: int, length: int) -> bytes:
    with path.open("rb") as file:
        file.seek(offset)
        return file.read(length)


def iter_part_ranges(
    parts: list[dict[str, Any]], block_size: int, file_size: int
) -> list[tuple[int, int, int]]:
    """计算每个分片的 (index, offset, length)。

    官方 parts[].index 从 0 开始，但这里用累计偏移而不是 index * block_size，
    因此也兼容从 1 开始的返回格式。
    """
    ordered = sorted(parts, key=lambda part: int(part["index"]))
    ranges: list[tuple[int, int, int]] = []
    offset = 0

    for part in ordered:
        index = int(part["index"])
        part_size = int(part.get("block_size") or block_size)
        length = min(part_size, file_size - offset)
        if length <= 0:
            break
        ranges.append((index, offset, length))
        offset += length

    if offset != file_size:
        raise ValueError(f"分片大小合计 {offset} 与文件大小 {file_size} 不一致")
    return ranges


async def run_in_daemon_thread(function: Callable[..., T], *args: Any) -> T:
    """在线程中执行阻塞下载，但不让线程阻止进程退出。"""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def runner() -> None:
        try:
            result = function(*args)
        except BaseException as exc:
            if not loop.is_closed():
                loop.call_soon_threadsafe(future.set_exception, exc)
        else:
            if not loop.is_closed():
                loop.call_soon_threadsafe(future.set_result, result)

    worker = Thread(target=runner, name="jmcomic-download", daemon=True)
    worker.start()
    return await future


async def put_part(session: aiohttp.ClientSession, url: str, data: bytes, index: int) -> None:
    """将单个分片 PUT 到 QQ 返回的预签名地址。"""
    last_error: Exception | None = None
    for attempt in range(UPLOAD_RETRIES):
        try:
            async with session.put(
                url,
                data=data,
                headers={"Content-Length": str(len(data))},
            ) as response:
                if 200 <= response.status < 300:
                    return
                body = await response.text()
                raise RuntimeError(f"分片 {index} PUT 失败：HTTP {response.status} {body[:200]}")
        except Exception as exc:
            last_error = exc
            if attempt < UPLOAD_RETRIES - 1:
                await asyncio.sleep(2**attempt)

    raise RuntimeError(f"分片 {index} 上传重试耗尽") from last_error


async def post_with_retry(
    message: GroupMessage,
    route: Route,
    payload: dict[str, Any],
    action: str,
) -> Any:
    """重试 QQ 大文件协议中的确认和完成请求。"""
    last_error: Exception | None = None
    for attempt in range(UPLOAD_RETRIES):
        try:
            return await message._api._http.request(route, json=payload)
        except Exception as exc:
            last_error = exc
            if attempt < UPLOAD_RETRIES - 1:
                await asyncio.sleep(2**attempt)

    raise RuntimeError(f"{action}重试耗尽") from last_error


async def chunked_upload_group_pdf(message: GroupMessage, pdf_path: Path) -> dict[str, Any]:
    """按照 QQ 官方大文件协议分片上传 PDF。"""
    file_size = pdf_path.stat().st_size
    if file_size > MAX_FILE_SIZE:
        raise ValueError(
            f"PDF 大小 {file_size / 1024 / 1024:.1f} MiB，超过 QQ 附件 200 MiB 上限"
        )

    hashes = await asyncio.to_thread(compute_file_hashes, pdf_path)
    prepare_route = Route(
        "POST",
        "/v2/groups/{group_openid}/upload_prepare",
        group_openid=message.group_openid,
    )
    prepared = await message._api._http.request(
        prepare_route,
        json={
            "file_type": 4,
            "file_name": pdf_path.name,
            "file_size": str(file_size),
            **hashes,
        },
    )

    upload_id = prepared["upload_id"]
    block_size = int(prepared["block_size"])
    parts = prepared["parts"]
    part_ranges = iter_part_ranges(parts, block_size, file_size)
    parts_by_index = {int(part["index"]): part for part in parts}
    finish_route = Route(
        "POST",
        "/v2/groups/{group_openid}/upload_part_finish",
        group_openid=message.group_openid,
    )

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for index, offset, length in part_ranges:
            data = await asyncio.to_thread(read_file_chunk, pdf_path, offset, length)
            part_md5 = hashlib.md5(data).hexdigest()

            logger.info(
                "上传 PDF 分片 index=%s（%s/%s 字节）", index, offset + length, file_size
            )
            await put_part(session, parts_by_index[index]["presigned_url"], data, index)
            await post_with_retry(
                message,
                finish_route,
                {
                    "upload_id": upload_id,
                    "part_index": index,
                    "block_size": str(len(data)),
                    "md5": part_md5,
                },
                f"确认分片 {index}",
            )

    complete_route = Route(
        "POST",
        "/v2/groups/{group_openid}/files",
        group_openid=message.group_openid,
    )
    return await post_with_retry(
        message,
        complete_route,
        {"upload_id": upload_id},
        "完成文件上传",
    )


async def upload_group_pdf(message: GroupMessage, pdf_path: Path) -> dict[str, Any]:
    file_size = pdf_path.stat().st_size
    if file_size > MAX_FILE_SIZE:
        raise ValueError(
            f"PDF 大小 {file_size / 1024 / 1024:.1f} MiB，超过 QQ 附件 200 MiB 上限"
        )
    if file_size > DIRECT_FILE_LIMIT:
        return await chunked_upload_group_pdf(message, pdf_path)

    file_data = await asyncio.to_thread(
        lambda: base64.b64encode(pdf_path.read_bytes()).decode("ascii")
    )
    route = Route(
        "POST",
        "/v2/groups/{group_openid}/files",
        group_openid=message.group_openid,
    )
    return await message._api._http.request(
        route,
        json={
            "file_type": 4,
            "file_data": file_data,
            "file_name": pdf_path.name,
            "srv_send_msg": False,
        },
    )


class MyClient(botpy.Client):
    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self._request_queue: asyncio.Queue[tuple[GroupMessage, str, str]] = asyncio.Queue(
            maxsize=MAX_QUEUE_SIZE
        )
        self._pending_requests: set[tuple[str, str]] = set()
        self._request_last_seen: dict[tuple[str, str], float] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._busy_notice_at = 0.0

    def ensure_worker_started(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._request_worker(),
                name="jmcomic-request-worker",
            )

    async def _request_worker(self) -> None:
        logger.info("请求队列工作器已启动，最大等待数：%s", MAX_QUEUE_SIZE)
        while True:
            message, album_id, member_openid = await self._request_queue.get()
            request_key = (member_openid, album_id)
            try:
                await self._process_request(message, album_id, member_openid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("处理 JM%s 失败", album_id)
                try:
                    reason = str(exc).strip() or exc.__class__.__name__
                    await message.reply(
                        content=f"JM{album_id} 处理失败：{reason[:80]}",
                        msg_seq=9,
                    )
                except Exception:
                    logger.exception("向群聊发送失败通知时发生异常")
            finally:
                self._pending_requests.discard(request_key)
                self._request_queue.task_done()

    async def _process_request(
        self,
        message: GroupMessage,
        album_id: str,
        member_openid: str,
    ) -> None:
        pdf_path = await run_in_daemon_thread(download_jm, album_id)
        parts = await asyncio.to_thread(split_pdf_into_parts, pdf_path)

        for index, part_path in enumerate(parts, start=1):
            logger.info("发送分卷 %s/%s：%s", index, len(parts), part_path.name)
            media = await upload_group_pdf(message, part_path)
            await message.reply(
                msg_type=7,
                content="",
                media={"file_info": media["file_info"]},
                msg_seq=1 + index,
            )

        # 群被动回复每条消息最多 5 次：1 次入队提示 + N 次文件 + 可选 1 次 @提示。
        if len(parts) + 2 <= MAX_PASSIVE_REPLIES:
            mention = f"<@{member_openid}>" if member_openid else ""
            await message.reply(
                content=f"{mention} 你的文件已下载好".strip(),
                msg_seq=2 + len(parts),
            )
        else:
            logger.info("分卷数为 %s，跳过 @ 提示以避免超过被动回复次数限制", len(parts))

    async def on_group_at_message_create(self, message: GroupMessage):
        content = message.content.strip()

        if "你好" in content:
            await message.reply(
                content=(
                    "你好，我是 JM 猕猴桃。将 JM 车牌号发给我，我可以下载对应内容。\n"
                    "例如：JM123456 或 123456"
                )
            )
            return

        album_id = extract_album_id(content)
        if not album_id:
            await message.reply(content="没有识别到 JM 号，请发送例如：JM123456")
            return

        self.ensure_worker_started()
        member_openid = message.author.member_openid or "unknown"
        request_key = (member_openid, album_id)
        now = time.monotonic()

        if request_key in self._pending_requests:
            return

        last_request = self._request_last_seen.get(request_key, 0.0)
        remaining = USER_COOLDOWN_SECONDS - (now - last_request)
        if remaining > 0:
            # 只限制同一用户重复请求同一个 JM 号，不影响不同 JM 号排队。
            logger.info(
                "忽略重复请求：user=%s, album=%s, remaining=%.1fs",
                member_openid,
                album_id,
                remaining,
            )
            return

        if self._request_queue.full():
            # 全群最多每 15 秒提示一次繁忙，其余请求静默拒绝。
            if now - self._busy_notice_at >= 15:
                self._busy_notice_at = now
                await message.reply(content="当前请求过多，队列已满，请稍后再试。")
            return

        self._request_last_seen[request_key] = now
        self._pending_requests.add(request_key)
        self._request_queue.put_nowait((message, album_id, member_openid))
        position = self._request_queue.qsize()
        await message.reply(
            content=f"JM{album_id} 已加入队列，当前排队位置：{position}/{MAX_QUEUE_SIZE}"
        )

def main() -> None:
    missing = [name for name, value in {"QQ_BOT_APPID": APPID, "QQ_BOT_SECRET": SECRET}.items() if not value]
    if missing:
        raise RuntimeError(f"缺少配置：{', '.join(missing)}。请复制 jmcomic/.env.example 为 jmcomic/.env 后填写。")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    BUFFER_DIR.mkdir(parents=True, exist_ok=True)
    intents = botpy.Intents(public_messages=True)
    client = MyClient(intents=intents)
    client.run(appid=APPID, secret=SECRET)


if __name__ == "__main__":
    main()




