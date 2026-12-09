# -*- encoding: utf-8 -*-

"""
Author: Hmily
GitHub: https://github.com/ihmily
Date: 2023-07-17 23:52:05
Update: 2025-10-23 19:48:05
Copyright (c) 2023-2025 by Hmily, All Rights Reserved.
Function: Record live stream video.
"""
import asyncio
import os
import sys
import builtins
import subprocess
import signal
import threading
import time
import datetime
import re
import shutil
import random
import uuid
import csv
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import urllib.request
from urllib.error import URLError, HTTPError
from typing import Any, Optional
import configparser
import httpx
from src import spider, stream
from src.output_pipeline import (
    get_working_output_path,
    get_working_output_files,
    publish_completed_segments,
    publish_output_files,
)
from src.ffmpeg_diagnostics import (
    copy_ffmpeg_output,
    describe_return_code,
    get_ffmpeg_input_url,
    get_ffmpeg_log_path,
    write_ffmpeg_log_header,
)
from src.recording_config import (
    RecordFormat,
    RecordingConfig,
    formats_prefer_hls,
    normalize_audio_bitrate,
)
from src.bili_uploader import (
    extract_bili_metadata,
    extract_session_bili_metadata,
    upload_video_biliup,
    handle_post_upload_cleanup,
    build_parts_index,
    build_parts_index_chunks,
    build_parts_timeline_markdown,
    compute_part_start_times,
    chunk_session_meta,
    pick_live_batch,
    list_session_videos,
    session_date_label,
    format_timestamp,
    release_small_placeholders,
    SESSION_MIN_BYTES,
    load_live_ledger,
    mark_segments_uploaded,
    uploaded_segment_names,
    probe_duration_seconds,
    merge_queue_job,
    build_part_links,
    cleanup_part_links,
    get_video_status,
)
from src.stream_selection import is_flv_preferred_platform, select_source_url
from src.proxy import ProxyDetector
from src.utils import logger
from src import utils
from msg_push import (
    dingtalk, xizhi, tg_bot, send_email, bark, ntfy, pushplus
)
import brief
import notify_route
from src import content_filter, highlights
from ffmpeg_install import (
    check_ffmpeg, ffmpeg_path, current_env_path
)

version = "v4.0.7"
platforms = ("\n国内站点：抖音|快手|虎牙|斗鱼|YY|B站|小红书|bigo|blued|网易CC|千度热播|猫耳FM|Look|TwitCasting|百度|微博|"
             "酷狗|花椒|流星|Acfun|畅聊|映客|音播|知乎|嗨秀|VV星球|17Live|浪Live|漂漂|六间房|乐嗨|花猫|淘宝|京东|咪咕|连接|来秀"
             "\n海外站点：TikTok|SOOP|PandaTV|WinkTV|FlexTV|PopkonTV|TwitchTV|LiveMe|ShowRoom|CHZZK|Shopee|"
             "Youtube|Faceit|Picarto")

recording = set()
error_count = 0
pre_max_request = 10
max_request_lock = threading.Lock()
error_window = []
error_window_size = 10
error_threshold = 5
monitoring = 0
running_list = []
recording_tasks = {}
recording_tasks_lock = threading.Lock()
postprocess_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="postprocess")
# 转写专用单线程池：避免与 mp4 转换争抢线程，且防止并发两个 SenseVoice 撑爆 2G 内存
transcribe_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcribe")
# 需要转写为 md 的直播 URL 集合，由 URL_config.ini 第4列"转MD"在配置加载时登记
transcribe_urls: set[str] = set()
# B站投稿专用单线程池：单并发投稿，避免频繁 API 请求触发 B 站 601 限制
bili_upload_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bili_upload")
# 需要上传 B 站的直播 URL 集合，由 URL_config.ini 中 "传B站" 登记
bili_upload_urls: set[str] = set()

# 逐段转码压缩：录制中把已完成的 TS 转成低码率 MP4 并删除 TS，体积约剩 1/5。
# 好处是磁盘占用大幅下降、单场体积缩到 1.5GB 门槛以内（拆稿份数与投稿次数随之减少）。
# 代价是每个 15 分钟分段约 1 分钟 CPU；用单线程池 + -threads 1，避免抢占录制与转写。
LIVE_TRANSCODE_CRF = 30
live_transcode_enabled = False
live_transcode_exclude: set[str] = set()
transcode_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcode")
_transcoding_inflight: set[str] = set()
_transcoding_lock = threading.Lock()
# 仅自己可见的 B 站投稿 URL 集合，由 URL_config.ini 中 "仅自己可见" 登记
bili_self_only_urls: set[str] = set()
url_tuples_list = []
url_comments = []
text_no_repeat_url = []
create_var = locals()
first_start = True
exit_recording = False
need_update_line_list = []
# need_update_line_list 中 "旧行|新行" 的内部字段分隔符,使用 ASCII Unit Separator
# 避免与 TS|MP3 多格式的 | 分隔符冲突导致 URL_config 被错误替换
_CONFIG_UPDATE_SEP = "\x1f"
first_run = True
not_record_list = []
start_display_time = datetime.datetime.now()
global_proxy = False
record_finished_flag = None
recording_time_list = {}
batch_start_times = {}
batch_end_times = {}

# ------------------- 断流续接：同一场次内沿用文件系列 -------------------
# 抖音等平台的直播源地址失效会让 ffmpeg 退出；若每次都生成新的时间戳文件名，
# 一场直播会被切成若干互不相干的小系列，多P合集的分P标题与简介也随之错乱。
# 这里在复用窗口内沿用上一次的 base_name 并接续分段编号。
record_serial_lock = threading.Lock()
record_serial: dict[str, dict] = {}
RECORD_SERIAL_REUSE_WINDOW = 1800  # 秒；断流后在此时间内视为同一场次


def _next_segment_index(full_path: str, base_name: str) -> int:
    """扫描目录里已有的分段文件，返回下一个可用的分段编号。"""
    max_idx = -1
    try:
        for name in os.listdir(full_path):
            if not name.startswith(f"{base_name}_"):
                continue
            m = re.search(r'_(\d{3,})\.[A-Za-z0-9]+$', name)
            if m:
                max_idx = max(max_idx, int(m.group(1)))
    except OSError:
        pass
    return max_idx + 1


def resolve_record_series(record_name: str, full_path: str, anchor_name: str,
                          title_in_name: str, reuse: bool = True) -> tuple:
    """返回 (base_name, 起始分段编号)。断流重启时沿用同一文件系列。

    reuse=False（未开启分段录制）时不复用，避免单文件模式下互相覆盖。
    """
    if not reuse:
        base = f"{anchor_name}_{title_in_name}{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime())}"
        return base, 0

    now_ts = time.time()
    with record_serial_lock:
        entry = record_serial.get(record_name)
        if entry and (now_ts - entry.get("last_start", 0)) <= RECORD_SERIAL_REUSE_WINDOW:
            entry["last_start"] = now_ts
            base = entry["base"]
            start_index = _next_segment_index(full_path, base)
            if start_index > 0:
                logger.info(
                    f"{anchor_name} 断流续接：沿用文件系列 {base}，从分段 {start_index:03d} 继续录制"
                )
            return base, start_index

    base = f"{anchor_name}_{title_in_name}{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime())}"
    with record_serial_lock:
        record_serial[record_name] = {"base": base, "last_start": now_ts}
    return base, 0


def segment_start_number_opt(start_index: int) -> list:
    """分段续接时让 segment muxer 从指定编号开始，避免覆盖已有分段。"""
    return ["-segment_start_number", str(start_index)] if start_index > 0 else []

script_path = os.path.split(os.path.realpath(sys.argv[0]))[0]
config_file = f'{script_path}/config/config.ini'
url_config_file = f'{script_path}/config/URL_config.ini'
backup_dir = f'{script_path}/backup_config'
text_encoding = 'utf-8-sig'
rstr = r"[\/\\\:\*\？?\"\<\>\|&#.。,， ~！· ]"
default_path = f'{script_path}/downloads'
os.makedirs(default_path, exist_ok=True)
file_update_lock = threading.Lock()
os_type = os.name
clear_command = "cls" if os_type == 'nt' else "clear"
color_obj = utils.Color()
os.environ['PATH'] = ffmpeg_path + os.pathsep + current_env_path


def signal_handler(_signal, _frame):
    sys.exit(0)


signal.signal(signal.SIGTERM, signal_handler)


def display_info() -> None:
    global start_display_time
    time.sleep(5)
    while True:
        try:
            sys.stdout.flush()
            time.sleep(5)
            if Path(sys.executable).name != 'pythonw.exe':
                os.system(clear_command)
            print(f"\r共监测{monitoring}个直播中", end=" | ")
            print(f"同一时间访问网络的线程数: {max_request}", end=" | ")
            print(f"是否开启代理录制: {'是' if use_proxy else '否'}", end=" | ")
            if split_video_by_time:
                print(f"录制分段开启: {split_time}秒", end=" | ")
            else:
                print("录制分段开启: 否", end=" | ")
            if create_time_file:
                print("是否生成时间文件: 是", end=" | ")
            print(f"录制视频质量为: {video_record_quality}", end=" | ")
            print(f"默认录制格式: {video_save_type}", end=" | ")
            print(f"目前瞬时错误数为: {error_count}", end=" | ")
            now = time.strftime("%H:%M:%S", time.localtime())
            print(f"当前时间: {now}")

            if len(recording) == 0:
                time.sleep(5)
                if monitoring == 0:
                    print("\r没有正在监测和录制的直播")
                else:
                    print(f"\r没有正在录制的直播 循环监测间隔时间：{delay_default}秒")
            else:
                now_time = datetime.datetime.now()
                print("x" * 60)
                no_repeat_recording = list(set(recording))
                print(f"正在录制{len(no_repeat_recording)}个直播: ")
                for recording_live in no_repeat_recording:
                    record_info = recording_time_list[recording_live]
                    rt, qa = record_info[:2]
                    actual_format = record_info[2] if len(record_info) > 2 else "准备中"
                    have_record_time = now_time - rt
                    print(
                        f"{recording_live}[{qa}/{actual_format}] "
                        f"正在录制中 {str(have_record_time).split('.')[0]}"
                    )

                # print('\n本软件已运行：'+str(now_time - start_display_time).split('.')[0])
                print("x" * 60)
                start_display_time = now_time
        except Exception as e:
            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")


def update_file(file_path: str, old_str: str, new_str: str, start_str: str = None) -> str | None:
    if old_str == new_str and start_str is None:
        return old_str
    with file_update_lock:
        file_data = []
        with open(file_path, "r", encoding=text_encoding) as f:
            try:
                for text_line in f:
                    if old_str in text_line:
                        text_line = text_line.replace(old_str, new_str)
                        if start_str:
                            text_line = f'{start_str}{text_line}'
                    if text_line not in file_data:
                        file_data.append(text_line)
            except RuntimeError as e:
                logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                if ini_URL_content:
                    with open(file_path, "w", encoding=text_encoding) as f2:
                        f2.write(ini_URL_content)
                    return old_str
        if file_data:
            with open(file_path, "w", encoding=text_encoding) as f:
                f.write(''.join(file_data))
        return new_str


def delete_line(file_path: str, del_line: str, delete_all: bool = False) -> None:
    with file_update_lock:
        with open(file_path, 'r+', encoding=text_encoding) as f:
            lines = f.readlines()
            f.seek(0)
            f.truncate()
            skip_line = False
            for txt_line in lines:
                if del_line in txt_line:
                    if delete_all or not skip_line:
                        skip_line = True
                        continue
                else:
                    skip_line = False
                f.write(txt_line)


def get_startup_info(system_type: str):
    if system_type == 'nt':
        startup_info = subprocess.STARTUPINFO()
        startup_info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    else:
        startup_info = None
    return startup_info


def segment_video(converts_file_path: str, segment_save_file_path: str, segment_format: str, segment_time: str,
                  is_original_delete: bool = True) -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            working_segment_path = get_working_output_path(segment_save_file_path)
            ffmpeg_command = [
                "ffmpeg",
                "-i", converts_file_path,
                "-c:v", "copy",
                "-c:a", "copy",
                "-map", "0",
                "-f", "segment",
                "-segment_time", segment_time,
                "-segment_format", segment_format,
                "-reset_timestamps", "1",
                "-movflags", "+frag_keyframe+empty_moov",
                working_segment_path,
            ]
            _output = subprocess.check_output(
                ffmpeg_command, stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type)
            )
            publish_output_files(working_segment_path)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def converts_mp4(converts_file_path: str, is_original_delete: bool = True,
                 final_path: str | None = None) -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            final_path = final_path or converts_file_path.rsplit('.', maxsplit=1)[0] + ".mp4"
            working_path = get_working_output_path(final_path)
            if converts_to_h264:
                color_obj.print_colored("正在转码为MP4格式并重新编码为h264\n", color_obj.YELLOW)
                ffmpeg_command = [
                    "ffmpeg", "-i", converts_file_path,
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-vf", "format=yuv420p",
                    "-c:a", "copy",
                    "-f", "mp4", working_path,
                ]
            else:
                color_obj.print_colored("正在转码为MP4格式\n", color_obj.YELLOW)
                ffmpeg_command = [
                    "ffmpeg", "-i", converts_file_path,
                    "-c:v", "copy",
                    "-c:a", "copy",
                    "-f", "mp4", working_path,
                ]
            _output = subprocess.check_output(
                ffmpeg_command, stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type)
            )
            publish_output_files(working_path)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def converts_m4a(converts_file_path: str, is_original_delete: bool = True) -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            final_path = converts_file_path.rsplit('.', maxsplit=1)[0] + ".m4a"
            working_path = get_working_output_path(final_path)
            _output = subprocess.check_output([
                "ffmpeg", "-i", converts_file_path,
                "-n", "-vn",
                "-c:a", "aac", "-bsf:a", "aac_adtstoasc", "-b:a", audio_bitrate,
                "-f", "mp4", working_path,
            ], stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type))
            publish_output_files(working_path)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def generate_subtitles(record_name: str, ass_filename: str, sub_format: str = 'srt') -> None:
    index_time = 0
    today = datetime.datetime.now()
    re_datatime = today.strftime('%Y-%m-%d %H:%M:%S')

    def transform_int_to_time(seconds: int) -> str:
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    while True:
        index_time += 1
        txt = str(index_time) + "\n" + transform_int_to_time(index_time) + ',000 --> ' + transform_int_to_time(
            index_time + 1) + ',000' + "\n" + str(re_datatime) + "\n\n"

        with open(f"{ass_filename}.{sub_format.lower()}", 'a', encoding=text_encoding) as f:
            f.write(txt)

        if record_name not in recording:
            return
        time.sleep(1)
        today = datetime.datetime.now()
        re_datatime = today.strftime('%Y-%m-%d %H:%M:%S')


def adjust_max_request() -> None:
    global max_request, error_count, pre_max_request, error_window
    preset = max_request

    while True:
        time.sleep(5)
        with max_request_lock:
            if error_window:
                error_rate = sum(error_window) / len(error_window)
            else:
                error_rate = 0

            if error_rate > error_threshold:
                max_request = max(1, max_request - 1)
            elif error_rate < error_threshold / 2 and max_request < preset:
                max_request += 1
            else:
                pass

            if pre_max_request != max_request:
                pre_max_request = max_request
                print(f"\r同一时间访问网络的线程数动态改为 {max_request}")

        error_window.append(error_count)
        if len(error_window) > error_window_size:
            error_window.pop(0)
        error_count = 0


def _ensure_bracket_keyword(text: str) -> str:
    """釘釘群機器人多把「【」設為自定義關鍵詞，缺了就整條被拒。

    在發送邊界統一補，避免逐條模板各改一次、日後新增模板又漏：
      1. 已含「【」→ 不動
      2. 開頭是 [xxx] → 換成 【xxx】
      3. 開頭有「xxx：」→ 前綴包成 【xxx】
      4. 都沒有 → 前面補一個通用標記
    """
    if "【" in text:
        return text
    if text.startswith("[") and "]" in text:
        end = text.index("]")
        return "【" + text[1:end] + "】" + text[end + 1:]
    head = text.split(chr(10), 1)[0]
    if "：" in head and head.index("：") <= 20:
        idx = head.index("：")
        return "【" + head[:idx] + "】" + text[idx + 1:]
    return "【通知】" + text


def _dingtalk_webhook(category: str) -> str:
    """依通知性質選釘釘群；未設定就回退通用通道。

    alert   ：需要人處理（登入過期、風控熔斷），低頻高優先
    content ：產出的乾貨（作品轉寫、直播時間軸、B站投稿成功）
    pipeline：背景流水（開播關播、排隊等待）
    """
    # pick() 內部已回退到通用通道，不必再 or 一次
    return notify_route.pick(globals().get("dingtalk_routes") or {}, category)


def push_message(record_name: str, live_url: str, content: str,
                 category: str = "pipeline") -> None:
    msg_title = push_message_title.strip() or "直播间状态更新通知"
    dingtalk_content = _ensure_bracket_keyword(content)
    push_functions = {
        '微信': lambda: xizhi(xizhi_api_url, msg_title, content),
        '钉钉': lambda: dingtalk(_dingtalk_webhook(category), dingtalk_content,
                                 dingtalk_phone_num, dingtalk_is_atall),
        '邮箱': lambda: send_email(
            email_host, login_email, email_password, sender_email, sender_name,
            to_email, msg_title, content, smtp_port, open_smtp_ssl
        ),
        'TG': lambda: tg_bot(tg_chat_id, tg_token, content),
        'BARK': lambda: bark(
            bark_msg_api, title=msg_title, content=content, level=bark_msg_level, sound=bark_msg_ring
        ),
        'NTFY': lambda: ntfy(
            ntfy_api, title=msg_title, content=content, tags=ntfy_tags, action_url=live_url, email=ntfy_email
        ),
        'PUSHPLUS': lambda: pushplus(pushplus_token, msg_title, content),
    }

    for platform, func in push_functions.items():
        if platform in live_status_push.upper():
            try:
                result = func()
                print(f'提示信息：已经将[{record_name}]直播状态消息推送至你的{platform},'
                      f' 成功{len(result["success"])}, 失败{len(result["error"])}')
            except Exception as e:
                color_obj.print_colored(f"直播消息推送到{platform}失败: {e}", color_obj.RED)


def run_script(command: str) -> None:
    try:
        process = subprocess.Popen(
            command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, startupinfo=get_startup_info(os_type)
        )
        stdout, stderr = process.communicate()
        stdout_decoded = stdout.decode('utf-8')
        stderr_decoded = stderr.decode('utf-8')
        if stdout_decoded.strip():
            print(stdout_decoded)
        if stderr_decoded.strip():
            print(stderr_decoded)
    except PermissionError as e:
        logger.error(e)
        logger.error('脚本无执行权限!, 若是Linux环境, 请先执行:chmod +x your_script.sh 授予脚本可执行权限')
    except OSError as e:
        logger.error(e)
        logger.error('Please add `#!/bin/bash` at the beginning of your bash script file.')


# 转写封装脚本路径（从 config.ini [录制设置] mp3转写md脚本路径 读取）：mp3→txt→md 一体化
transcribe_script = ""
# 飞书云文档配置项（从 config.ini [飞书文档配置] 读取）
feishu_doc_enabled = False
feishu_app_id = ""
feishu_app_secret = ""
feishu_folder_token = ""
feishu_wiki_space_id = ""
feishu_wiki_root_node = ""
feishu_wiki_domain = "my.feishu.cn"
# B站投稿全局配置项（从 config.ini [B站投稿] 读取）
bili_upload_enabled = False
bili_upload_mode = "整场多P投稿"
bili_min_interval_seconds = 360 * 60
bili_cooldown_minutes = 360
bili_cooldown_until = 0.0
bili_last_submit_time = 0.0
# B 站對新號的限制是「滾動 24 小時最多 5 篇」，不是單純的間隔。
# 只看間隔會剛好卡在邊界（288×5 = 24h），一點抖動就變成 6 篇而被 21566 擋。
bili_submit_history: list[float] = []
BILI_DAILY_LIMIT = 5
BILI_DAILY_WINDOW = 24 * 3600
bili_submit_lock = threading.Lock()
# B站看点时间轴：投稿成功后生成飞书文档归档（不再发 B 站评论）
# 飞书知识库中「直播时间轴」页面的 node_token（从 config.ini 读取）
bili_timeline_node = ""
bili_timeline_enabled = False
bili_timeline_domain = "my.feishu.cn"
# 拆稿保护：单稿件体积超过上限时切成多份独立稿件（标题加 1/2/3 后缀），
# 否则整包体积超出上行带宽在 biliup 超时窗口内能传完的量，上传会被掐断、整场丢失。
# 按体积而非分P数判断：瓶颈是「带宽 × 2 小时」，改画质后分段数阈值会失准。
bili_max_chunk_bytes = 0
bili_split_interval_seconds = 90 * 60
# 非风控失败（网络抖动、B 站暂时异常）自动重投一次的等待秒数
bili_upload_retry_wait = 60
# B站待投稿队列：满足最小间隔后由后台线程依次提交，避免阻塞录制主流程
bili_pending_queue: list[dict] = []
bili_queue_lock = threading.Lock()
bili_queue_worker_started = False
bili_queue_file = f"{script_path}/bili_pending_queue.json"
# 录制中的场次：session_dir -> {record_name, record_url}。
# 队列空闲且投稿时段可用时，提前把已完成的分段传上去，吃掉长直播期间被浪费的空档。
bili_live_upload_enabled = True
live_sessions: dict[str, dict] = {}
live_sessions_lock = threading.Lock()
# 序列化所有投稿（佇列任務、錄製結束的直接投稿、直播中提前上傳）。
# 每次投稿之間有 200 分鐘的最小間隔，若兩條路徑同時通過 bili_slot_status 檢查，
# 就會在幾秒內連投兩次，所以真正的「檢查 + 開始投稿」必須互斥。
bili_submit_gate = threading.Lock()
# 某場提前上傳失敗後，至少隔這麼久再試同一場，避免永久失敗的分批佔滿每個時段
LIVE_BATCH_BACKOFF_SECONDS = 1800
live_batch_backoff: dict[str, float] = {}


def _save_bili_queue() -> None:
    """持久化待投稿队列到磁盘，避免主程序重启导致排队任务丢失。"""
    try:
        data = {
            "queue": bili_pending_queue,
            "last_submit_time": bili_last_submit_time,
            "cooldown_until": bili_cooldown_until,
            "submit_history": bili_submit_history[-20:],
        }
        with open(bili_queue_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存B站队列状态失败: {e}")


def _load_bili_queue() -> None:
    """启动时从磁盘加载未完成的待投稿队列。"""
    global bili_last_submit_time, bili_cooldown_until
    if not os.path.exists(bili_queue_file):
        return
    try:
        with open(bili_queue_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        bili_last_submit_time = data.get("last_submit_time", 0.0)
        bili_cooldown_until = data.get("cooldown_until", 0.0)
        history = data.get("submit_history") or []
        with bili_submit_lock:
            bili_submit_history.clear()
            bili_submit_history.extend(float(x) for x in history if x)
        loaded = data.get("queue", [])
        with bili_queue_lock:
            bili_pending_queue.clear()
            bili_pending_queue.extend(loaded)
        if loaded:
            logger.info(f"成功从磁盘恢复 {len(loaded)} 个B站待投稿任务")
    except Exception as e:
        logger.warning(f"恢复B站队列状态失败: {e}")
bili_post_policy = "仅百度云上传md(删除ts)"
bili_cookie_path = "cookies.json"
bili_default_tid = 138
bili_default_tags = "搞笑,名场面,主播日常,搞笑日常"
bili_llm_api_key = ""
bili_llm_api_base = "https://api.deepseek.com"
bili_llm_model = "deepseek-chat"
biliup_bin = "biliup"
streamer_types = {}
default_streamer_type = "娱乐搞笑"
streamer_visibility = {}
default_streamer_visibility = "公开"


_VIDEO_EXTS = (".ts", ".mp4", ".flv", ".mkv")


def is_video_file(file_path: str) -> bool:
    """判断文件是否为视频格式。"""
    return Path(file_path).suffix.lower() in _VIDEO_EXTS


def hold_videos_for_bili(files: list) -> None:
    """对已发布的视频文件创建 .bili_uploading 占位，防止百度云定时脚本在转写和传B站完成前抢先上传删除。"""
    for f in files:
        if is_video_file(f):
            marker = f + ".bili_uploading"
            if not os.path.exists(marker):
                try:
                    Path(marker).touch()
                except OSError as e:
                    logger.warning(f"创建B站占位失败 {marker}: {e}")


def _transcode_segment_to_mp4(seg_path: str) -> Optional[str]:
    """把一個已完成的 TS 分段轉成低碼率 MP4，成功後刪除原 TS。

    回傳輸出路徑（成功）或 None（失敗；失敗時保留原 TS，不影響後續投稿）。
    音軌是 -c:a copy 直接搬過去的，所以轉出來的 MP4 也適合當轉寫來源。
    """
    src = Path(seg_path)
    if src.suffix.lower() != ".ts" or not src.exists():
        return None
    dst = src.with_suffix(".mp4")
    tmp = str(dst) + ".part"
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", str(src),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(LIVE_TRANSCODE_CRF),
        "-threads", "1",              # 只吃一個核心，留給錄製與轉寫
        "-vf", "format=yuv420p",
        "-c:a", "copy",
        "-f", "mp4", tmp,
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=1800)
        if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            raise RuntimeError("輸出為空")
        os.replace(tmp, dst)
    except Exception as e:
        logger.warning(f"分段转码失败，保留原 TS: {src.name}: {e}")
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        return None

    # 佔位從 TS 移到 MP4，讓百度雲繼續跳過它。
    # 先建新的再刪舊的：反過來的話，新建失敗時檔案會在刪掉 TS 前出現無保護的空窗。
    protected = True
    old_marker = str(src) + ".bili_uploading"
    if os.path.exists(old_marker):
        try:
            Path(str(dst) + ".bili_uploading").touch()
        except OSError as e:
            protected = False
            logger.warning(f"创建MP4占位失败，保留原 TS 不删: {e}")
        else:
            try:
                os.remove(old_marker)
            except OSError:
                pass

    if protected:
        # 檔案可能已被其他路徑刪掉（例如精選流程的原片清理），不是錯誤
        if os.path.exists(src):
            try:
                os.remove(src)
            except OSError as e:
                logger.warning(f"删除已转码的 TS 失败 {src}: {e}")

    before = os.path.getsize(dst)
    logger.info(f"分段转码完成: {dst.name} ({before / 1024 / 1024:.0f}MB, CRF{LIVE_TRANSCODE_CRF})")
    if before < SESSION_MIN_BYTES:
        # 转码后掉到碎片门槛以下，永远不会投稿；留着占位只会让百度云一直跳过它
        small_marker = str(dst) + ".bili_uploading"
        try:
            if os.path.exists(small_marker):
                os.remove(small_marker)
        except OSError as e:
            logger.warning(f"解除碎片占位失败 {small_marker}: {e}")
    return str(dst)


def _needs_transcribe_after_transcode(seg_path: str, want: bool) -> bool:
    """转码完成后是否还要拿 mp4 去转写。

    - want 由提交转码时（主线程、配置最新）算好传进来，避免 worker 去读
      主迴圈每轮 clear() 的 transcribe_urls，撞上清空瞬间就会漏转。
    - 同名 .md 已存在说明这场已经拿到过转写（TS|MP3 由 mp3 触发），
      不再重复打一次 ASR；没有 md（TS-only 或上次转写失败）才补。
    """
    if not want:
        return False
    return not Path(seg_path).with_suffix(".md").exists()


def _transcode_worker(seg_path: str, record_name: str = "", record_url: str = "",
                      want_transcribe: bool = False) -> None:
    out = None
    try:
        out = _transcode_segment_to_mp4(seg_path)
    finally:
        with _transcoding_lock:
            _transcoding_inflight.discard(seg_path)
    # 音轨是 -c:a copy 过去的，用转码后的 mp4 转写与用原始音轨等价
    if out and _needs_transcribe_after_transcode(seg_path, want_transcribe):
        submit_transcribe([out], record_name, record_url, allow_video=True)


def submit_live_transcode(files: list, record_name: str = "", record_url: str = "") -> None:
    """把剛完成的 TS 分段排進逐段轉碼佇列（單執行緒，避免與錄製爭 CPU）。"""
    if not live_transcode_enabled:
        return
    # 在這裡（主執行緒）就把「要不要補轉寫」決定好，worker 不再讀共享集合
    want_transcribe = bool(record_url and record_url in transcribe_urls)
    for f in files:
        if not f.lower().endswith(".ts"):
            continue
        if Path(f).with_suffix(".mp4").exists():
            continue
        with _transcoding_lock:
            if f in _transcoding_inflight:
                continue
            _transcoding_inflight.add(f)
        try:
            transcode_executor.submit(_transcode_worker, f, record_name, record_url, want_transcribe)
        except RuntimeError:
            with _transcoding_lock:
                _transcoding_inflight.discard(f)


def should_live_transcode(record_name: str) -> bool:
    if not live_transcode_enabled:
        return False
    name = record_name or ""
    return not any(x and x in name for x in live_transcode_exclude)


def sweep_orphan_segments() -> None:
    """開機補轉：有 TS 卻沒有同名 MP4 的分段。

    兩種情況會留下這種孤兒——程式退出時跳過了待提交的轉碼（重啟打斷錄製），
    或轉碼本身失敗而保留原 TS。隊列裡的場次在開機時補提交，其餘只記錄。
    """
    try:
        queued = {os.path.realpath(j["session_dir"]): j
                  for j in bili_pending_queue if j.get("session_dir")}
    except Exception as e:
        logger.warning(f"開機掃描：隊列讀取失敗 {type(e).__name__}: {e}")
        return

    by_dir: dict[str, list] = {}
    leftover = 0
    for ts in Path(default_path).rglob("*.ts"):
        try:
            if ts.stat().st_size < 1024 * 1024:
                continue
        except OSError:
            continue
        if ts.with_suffix(".mp4").exists():
            continue
        d = os.path.realpath(str(ts.parent))
        if d in queued:
            by_dir.setdefault(d, []).append(str(ts))
        else:
            leftover += 1

    for d, files in by_dir.items():
        job = queued[d]
        logger.info(f"開機補轉：{len(files)} 個孤兒分段 ({job.get('record_name', '')})")
        submit_live_transcode(files, job.get("record_name", ""), job.get("record_url", ""))
    if leftover:
        logger.info(f"開機掃描：另有 {leftover} 個孤兒分段屬於已結束場次，未自動處理")


def _inflight_transcodes(session_dir: str) -> list:
    """回傳這個場次還在轉碼中的分段路徑。"""
    prefix = str(Path(session_dir))
    with _transcoding_lock:
        return [p for p in _transcoding_inflight if p.startswith(prefix)]


def _wait_transcode_drain(session_dir: str, timeout: float = 900.0) -> None:
    """等這場次的逐段轉碼做完再開始投稿。

    轉碼完成會刪掉原 TS；若 biliup 正在讀同一個檔案，會中途讀不到而整批
    投稿失敗，還要多吃一次 288 分鐘冷卻。等幾分鐘比失敗划算。
    呼叫端已持有投稿閘門，所以不會和「直播中提前上傳」互相插隊。
    """
    deadline = time.time() + timeout
    pending = _inflight_transcodes(session_dir)
    while pending and time.time() < deadline:
        time.sleep(5)
        pending = _inflight_transcodes(session_dir)
    if pending:
        logger.warning(
            f"等待转码超时（{timeout:.0f} 秒），仍有 {len(pending)} 段在转码: {session_dir}"
        )


def bili_slot_status() -> tuple[bool, str, int]:
    """非阻塞检查当前是否允许投稿。返回 (是否可投, 原因, 还需等待秒数)。"""
    now = time.time()
    if now < bili_cooldown_until:
        return False, "风控冷却", int(bili_cooldown_until - now)
    if bili_min_interval_seconds > 0 and bili_last_submit_time > 0:
        elapsed = now - bili_last_submit_time
        if elapsed < bili_min_interval_seconds:
            return False, "最小投稿间隔", int(bili_min_interval_seconds - elapsed)

    # 滾動 24 小時最多 BILI_DAILY_LIMIT 篇：滿了就等最早那篇滑出窗口
    with bili_submit_lock:
        recent = [t for t in bili_submit_history if now - t < BILI_DAILY_WINDOW]
    if len(recent) >= BILI_DAILY_LIMIT:
        wait = int(min(recent) + BILI_DAILY_WINDOW - now)
        return False, f"今日配额已满({len(recent)}/{BILI_DAILY_LIMIT}篇)", max(1, wait)
    return True, "", 0


def mark_bili_submitted() -> None:
    """记录一次投稿「尝试」时间，只用于计算最小间隔。

    刻意不计入滚动 24 小时配额：B 站那边失败的上传不算次数，我们记了反而会
    自己把自己锁死（2026-11-24 就出现过只成功 1 篇却显示 6/5 被挡）。
    """
    global bili_last_submit_time
    now = time.time()
    with bili_submit_lock:
        bili_last_submit_time = now
    _save_bili_queue()


def record_bili_success() -> None:
    """记一次「真正投出去」的稿件，用于滚动 24 小时配额。"""
    now = time.time()
    with bili_submit_lock:
        bili_submit_history.append(now)
        cutoff = now - 2 * BILI_DAILY_WINDOW
        bili_submit_history[:] = [t for t in bili_submit_history if t >= cutoff]
    _save_bili_queue()


def enqueue_bili_job(job: dict) -> None:
    """将待投稿任务加入队列，由后台线程按最小间隔依次提交。

    按 session_dir 去重：断流会让录制在同一 base_name 下反复结束又续接，导致同一
    个场次被重复入队。若不去重，每多出的一笔都会白占一个「最小投稿间隔」时段，
    而先跑成功的那笔已把本地 TS 删掉，后续几笔只能空跑。
    """
    with bili_queue_lock:
        position, deduped = merge_queue_job(bili_pending_queue, job)
    _save_bili_queue()
    action = "已更新队列中的同场次任务" if deduped else "已进入待投稿队列"
    logger.info(f"B站投稿{action}（队列第 {position} 位）: {job.get('record_name')}")
    try:
        raw_name = job.get("record_name", "B站投稿")
        clean_name = raw_name.split(" ", 1)[-1].strip()
        clean_name = re.sub(r'^(主播|anchor)[:：]\s*', '', clean_name).strip()
        session_time = job.get('session_dir', '').split('/')[-1]
        part_count = len(job.get('ts_paths', []))
        part_info = f"（共 {part_count}P）" if part_count > 0 else ""
        # 從實際設定取值，避免文案與 config 的「最小投稿间隔」再次漂移
        if bili_min_interval_seconds <= 0:
            interval_desc = "当前未限制投稿间隔"
        else:
            interval_desc = f"当前投稿间隔 {int(bili_min_interval_seconds) // 60} 分钟（新号风控限制）"
        push_message(
            raw_name,
            "",
            f"[B站投稿排队] 【{clean_name}】场次《{session_time}》{part_info}{action}"
            f"（第 {position} 位）。{interval_desc}，"
            f"视频全程加锁保护，不会被删除或上传网盘。",
        )
    except Exception as e:
        logger.error(f"B站排队通知发送失败: {e}")


def bili_queue_worker() -> None:
    """后台投稿线程：每 3 分钟检查一次，满足间隔限制时取出队首任务提交。"""
    while True:
        time.sleep(180)
        if not bili_upload_enabled:
            continue
        with bili_queue_lock:
            job = bili_pending_queue[0] if bili_pending_queue else None
        if job is None:
            # 佇列空了：用空檔提前上傳正在錄製的場次，縮短「錄完 → 上線」的延遲
            try:
                _try_upload_live_batch()
            except Exception as e:
                logger.error(f"直播中提前上传异常: {type(e).__name__}: {e}")
            continue
        ready, reason, wait_seconds = bili_slot_status()
        if not ready:
            logger.debug(f"B站队列等待中（{reason}，剩 {wait_seconds // 60} 分钟）")
            continue
        # 與其他投稿路徑互斥：拿不到就下一輪再試，避免同一個時段連投兩次
        if not bili_submit_gate.acquire(blocking=False):
            continue
        try:
            # 取得閘門後重新確認，避免剛才被另一條路徑搶先投稿
            ready, reason, wait_seconds = bili_slot_status()
            if not ready:
                continue
            with bili_queue_lock:
                if bili_pending_queue:
                    bili_pending_queue.pop(0)
            _save_bili_queue()
            logger.info(f"B站队列开始提交: {job.get('record_name')}")
            run_bili_job(job)
        except Exception as e:
            logger.error(f"B站队列任务执行异常: {type(e).__name__}: {e}")
        finally:
            bili_submit_gate.release()


def ensure_bili_queue_worker() -> None:
    """确保投稿后台线程已启动（只启动一次），并从磁盘恢复未完成的任务。"""
    global bili_queue_worker_started
    if bili_queue_worker_started:
        return
    bili_queue_worker_started = True
    _load_bili_queue()
    try:
        sweep_orphan_segments()
    except Exception as e:
        logger.warning(f"開機補轉掃描失敗: {type(e).__name__}: {e}")
    threading.Thread(target=bili_queue_worker, name="bili-queue", daemon=True).start()
    logger.info("B站投稿队列后台线程已启动")


def wait_for_bili_slot() -> bool:
    """兼容旧调用：非阻塞检查，不满足条件直接返回 False。"""
    ready, reason, wait_seconds = bili_slot_status()
    if not ready:
        logger.info(f"B站投稿受限（{reason}），需等待约 {wait_seconds // 60} 分钟")
    return ready


def process_bili_upload_task(video_path: str, md_path: str, record_name: str, record_url: str) -> None:
    """单分段投稿：满足间隔限制时直接提交，否则入队由后台线程稍后处理。"""
    if not os.path.exists(video_path):
        return
    job = {
        "kind": "single",
        "video_path": video_path,
        "md_path": md_path,
        "record_name": record_name,
        "record_url": record_url,
    }
    ready, reason, wait_seconds = bili_slot_status()
    submitted = False
    if ready and bili_submit_gate.acquire(blocking=False):
        try:
            # 取得閘門後重新確認，避免剛才被另一條路徑搶先投稿
            ready, reason, wait_seconds = bili_slot_status()
            if ready:
                run_bili_job(job)
                submitted = True
        finally:
            bili_submit_gate.release()
    if not submitted:
        job["reason"] = reason if not ready else "另一个投稿正在进行"
        job["wait_seconds"] = wait_seconds
        enqueue_bili_job(job)


def run_bili_job(job: dict) -> None:
    """执行实际的 B 站投稿任务（由直接调用或队列后台线程触发）。"""
    if job.get("kind") == "single":
        run_bili_single_job(job)
    else:
        run_bili_session_job(job)


def _resolve_streamer_type(record_name: str) -> tuple[str, str]:
    """从房间标识中解析主播名与主播类型。"""
    clean_name = record_name.split(" ", maxsplit=1)[-1].strip()
    clean_name = re.sub(r'^(主播|anchor)[:：]\s*', '', clean_name).strip()
    streamer_type = default_streamer_type
    for k, v in streamer_types.items():
        if k in clean_name.lower() or clean_name.lower() in k:
            streamer_type = v
            break
    return clean_name, streamer_type


def _is_only_self(record_name: str, record_url: str, clean_name: str) -> bool:
    """判断该投稿是否应设为仅自己可见。"""
    if record_url and record_url in bili_self_only_urls:
        return True
    if streamer_visibility.get(clean_name.lower()) == '仅自己可见':
        return True
    return default_streamer_visibility == '仅自己可见'


def _handle_bili_failure(output: str, record_name: str, extra: str, vis_label: str) -> str | None:
    """处理投稿失败输出；若为风控限制返回 None，交由调用方设置冷却。"""
    if "RATE_LIMITED_21566" in output:
        # 把 B 站原始回覆留下來：只有看得到它，才能分辨是「投稿過於頻繁」
        # 還是「帳號受限」或別的原因，不然永遠只能猜
        logger.warning(f"B站风控原始回覆: {output.strip()[-400:]}")
        return None
    lines = [l.strip() for l in output.strip().splitlines() if l.strip()]
    err_lines = [l for l in lines if any(k in l.lower() for k in ("error", "fail", "exception", "code", "warn", "panicked"))]
    err = ("\n".join(err_lines[-3:]) if err_lines else output.strip()[-300:])[:300]
    return f"[B站投稿失败{vis_label}] {record_name}\n{extra}\n错误: {err}"


def _rate_limit_notice(record_name: str) -> str:
    return (f"[B站投稿触发风控冷却] {record_name}\n"
            f"原因: 检测到平台频繁投稿限制(code 21566/601)\n"
            f"措施: 已自动开启 {bili_cooldown_minutes} 分钟冷却保护，视频已安全锁定不会被删除，冷却后将自动恢复！")


def build_bili_timeline_doc(meta: dict, record_name: str, clean_name: str,
                            start_times: Optional[list] = None,
                            session_dir: str = ""
                            ) -> tuple[Optional[str], Optional[str], str]:
    """把直播分P看点整理成「直播时间轴」飞书文档。

    归档到「直播时间轴」节点下、以主播命名的子节点中（与其他主播并排）。
    start_times 必须由调用方在**清理本地 TS 之前**算好并传入：上传成功后主流程
    会立刻删除 TS（策略「仅百度云上传md(删除ts)」），若此处才去 ffprobe，
    檔案已不存在，所有时间戳都会退化成 00:00。
    返回 (飞书文档链接, doc_token, 说明文字)；失败时前两者为 None。
    """
    parts = meta.get("parts") or []
    if not parts:
        return None, None, "无可用的分P看点内容"
    if not (feishu_doc_enabled and feishu_app_id and feishu_app_secret and bili_timeline_node):
        return None, None, "未配置飞书时间轴知识库"

    date_label = session_date_label(session_dir)
    md = build_parts_timeline_markdown(
        parts, record_name=record_name, upload_date=date_label, start_times=start_times
    )

    tmp_path = os.path.join("/tmp", f"bili_timeline_{os.getpid()}_{int(time.time() * 1000)}.md")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(md)
        mgr = _feishu_doc_manager()
        doc_title = f"{date_label}【{clean_name}】直播时间轴"
        url, doc_token = mgr.create_article_docx(tmp_path, author=clean_name, doc_title=doc_title)
        return url, doc_token, ""
    except Exception as e:
        logger.warning(f"生成直播时间轴飞书文档异常 ({record_name}): {e}")
        return None, None, f"异常: {e}"
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _feishu_doc_manager():
    """建一個指向「直播時間軸」知識庫節點的 FeishuDocManager。

    時間軸建立、追加新增分段、回填 BV 號三條路徑都要同一組參數，
    之前各抄一份，改設定時容易漏改其中一條。
    """
    from src.feishu_uploader import FeishuDocManager
    return FeishuDocManager(
        feishu_app_id, feishu_app_secret,
        folder_token=feishu_folder_token,
        wiki_space_id=feishu_wiki_space_id,
        wiki_root_node=bili_timeline_node,
        wiki_domain=bili_timeline_domain,
    )


TIMELINE_DOC_MAP = os.path.join(script_path, "downloads", "bili_timeline_docs.json")
_timeline_map_lock = threading.Lock()


def _load_timeline_map() -> dict:
    try:
        if os.path.exists(TIMELINE_DOC_MAP):
            with open(TIMELINE_DOC_MAP, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"读取时间轴文档记录失败: {e}")
    return {}


def _save_timeline_map(data: dict) -> None:
    """先用临时文件再原子替换，避免并发读到写了一半的 JSON。"""
    try:
        tmp = TIMELINE_DOC_MAP + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TIMELINE_DOC_MAP)
    except Exception as e:
        logger.warning(f"保存时间轴文档记录失败: {e}")


def _peek_timeline_doc(session_dir: str) -> Optional[dict]:
    """讀取但不定刪——用來判斷這場是否已經建過文檔。"""
    if not session_dir:
        return None
    with _timeline_map_lock:
        return _load_timeline_map().get(session_dir)


def _remember_timeline_doc(session_dir: str, doc_token: str, url: str,
                           meta: Optional[dict] = None) -> None:
    """記下這場的時間軸文檔；meta 一併存，投稿時可重用不必重打大模型。"""
    if not session_dir or not doc_token:
        return
    with _timeline_map_lock:
        data = _load_timeline_map()
        entry = data.get(session_dir) or {}
        entry.update({"doc_token": doc_token, "url": url, "at": time.time()})
        if meta is not None:
            entry["meta"] = meta
        entry.setdefault("published", [])
        data[session_dir] = entry
        _save_timeline_map(data)


def _unpublished_bvids(session_dir: str, chunks: list) -> tuple:
    """回傳 (尚未補寫的分稿, 映射條目)；只讀，不落盤。

    先算後寫：append 成功才呼叫 _mark_published 記帳，否則一次飛書逾時
    就會把這些 BV 永久標成「已補寫」，之後再也不會重試。
    """
    if not session_dir or not chunks:
        return [], None
    with _timeline_map_lock:
        entry = _load_timeline_map().get(session_dir)
    if not entry:
        return [], None
    done = set(entry.get("published") or [])
    fresh = [c for c in chunks if c.get("bvid") and c["bvid"] not in done]
    return fresh, entry


def _mark_published(session_dir: str, bvids: list) -> None:
    """把已成功寫進文檔的 BV 號記下來，避免重複補寫。"""
    bvids = [b for b in bvids if b]
    if not session_dir or not bvids:
        return
    with _timeline_map_lock:
        data = _load_timeline_map()
        entry = data.get(session_dir)
        if not entry:
            return
        done = entry.setdefault("published", [])
        new = [b for b in bvids if b not in done]
        if new:
            done.extend(new)
            _save_timeline_map(data)


def _drop_timeline_doc(session_dir: str) -> None:
    """整場投稿完成後移除記錄（還有未投完的分稿時不要呼叫）。"""
    if not session_dir:
        return
    with _timeline_map_lock:
        data = _load_timeline_map()
        if data.pop(session_dir, None) is not None:
            _save_timeline_map(data)


def schedule_bili_timeline(meta: dict, record_name: str, clean_name: str,
                           start_times: Optional[list] = None,
                           session_dir: str = "") -> None:
    """后台线程：生成直播时间轴飞书文档并推送钉钉通知。

    start_times 需由调用方在清理本地 TS 之前算好（见 build_bili_timeline_doc 说明）。
    注意：本流程完全不涉及 B 站评论（帳號權限受限，評論會被靜默丟棄）。
    """
    def _worker():
        try:
            url, doc_token, err = build_bili_timeline_doc(
                meta, record_name, clean_name, start_times, session_dir=session_dir)
            if url:
                logger.info(f"直播时间轴飞书文档已生成: {url}")
                # 記下來，投稿成功後把 BV 號補進同一篇文檔
                _remember_timeline_doc(session_dir, doc_token, url)
                try:
                    push_message(
                        record_name, "",
                        f"[直播时间轴已生成] 【{clean_name}】\n{url}",
                        category="content",
                    )
                    brief.push("直播", clean_name, "全场时间轴已生成")
                except Exception as e:
                    logger.warning(f"推送直播时间轴通知失败: {e}")
            else:
                logger.info(f"直播时间轴文档跳过 ({record_name}): {err}")
        except Exception as e:
            logger.error(f"直播时间轴线程异常 ({record_name}): {e}")

    t = threading.Thread(target=_worker, daemon=True, name="bili-timeline")
    t.start()


def schedule_session_timeline(session_dir: str, record_name: str, clean_name: str,
                              ts_paths: list, fallback_seconds: int) -> None:
    """收播後在背景生成時間軸，不等投稿排隊。

    要等轉寫跑完才有分P看點，所以整段丟到背景（最多等 20 分鐘），
    不能卡住入隊流程。同一場次斷流重連會再進來一次：已建過文檔就只把
    新增段落追加進去，不重建第二篇——否則同目錄多段錄製會產生同名文檔。
    """
    if not bili_timeline_enabled:
        return

    def _worker():
        try:
            deadline = time.time() + 1200
            while time.time() < deadline and list(Path(session_dir).glob("*.transcribing")):
                time.sleep(10)

            meta = extract_session_bili_metadata(
                session_dir=session_dir,
                record_name=record_name,
                streamer_type=_resolve_streamer_type(record_name)[1],
                default_tags=bili_default_tags,
                llm_api_key=bili_llm_api_key or None,
                llm_api_base=bili_llm_api_base or None,
                llm_model=bili_llm_model or "deepseek-chat",
                ts_paths=ts_paths,
            )
            parts = meta.get("parts") or []
            if not parts:
                logger.info(f"时间轴跳过：没有分P看点 ({session_dir})")
                return

            ledger = load_live_ledger(session_dir)
            elapsed = float(ledger.get("elapsed", 0) or 0)
            prefix = sorted(
                (v for v in (ledger.get("uploaded") or {}).values() if isinstance(v, dict)),
                key=lambda v: v.get("start", 0),
            )
            seg_starts = [elapsed + s for s in compute_part_start_times(
                ts_paths, fallback_seconds=fallback_seconds)]

            entry = _peek_timeline_doc(session_dir)
            if entry and entry.get("doc_token"):
                # 同一場次又錄了一段：追加到既有文檔，不再建第二篇
                lines = [f"本场新增 {len(parts)} 段（{format_timestamp(seg_starts[0]) if seg_starts else '--'} 起）："]
                for part, start in zip(parts, seg_starts):
                    lines.append(f"· {format_timestamp(start)} {part.get('title', '')}")
                if _feishu_doc_manager().append_text_block(entry["doc_token"],
                                                           chr(10).join(lines)):
                    logger.info(f"已把新增分段追加到既有时间轴 ({session_dir})")
                return

            all_parts = [
                {"label": v.get("label", ""), "title": v.get("title", ""),
                 "lines": v.get("lines") or []}
                for v in prefix
            ] + list(parts)
            starts = [v.get("start", 0) for v in prefix] + seg_starts
            url, doc_token, err = build_bili_timeline_doc(
                {"parts": all_parts}, record_name, clean_name, starts,
                session_dir=session_dir)
            if not url:
                logger.info(f"直播时间轴文档跳过 ({record_name}): {err}")
                return
            logger.info(f"直播时间轴飞书文档已生成: {url}")
            _remember_timeline_doc(session_dir, doc_token, url, meta=meta)
            try:
                push_message(record_name, "",
                             f"[直播时间轴已生成] 【{clean_name}】" + chr(10) + url,
                             category="content")
                brief.push("直播", clean_name, "全场时间轴已生成")
            except Exception as e:
                logger.warning(f"推送直播时间轴通知失败: {e}")
        except Exception as e:
            logger.error(f"收播生成时间轴异常 ({record_name}): {e}")

    threading.Thread(target=_worker, daemon=True, name="bili-timeline").start()


def run_bili_single_job(job: dict) -> None:
    """单分段投稿（兼容模式）。"""
    global bili_cooldown_until
    video_path = job["video_path"]
    md_path = job["md_path"]
    record_name = job["record_name"]
    record_url = job.get("record_url", "")

    if not os.path.exists(video_path):
        logger.warning(f"B站投稿跳过，文件已不存在: {video_path}")
        return
    try:
        file_size = os.path.getsize(video_path)
        if file_size < 2 * 1024 * 1024:
            logger.info(f"视频文件过小 ({file_size} 字节)，跳过B站投稿: {video_path}")
            handle_post_upload_cleanup(video_path, policy=bili_post_policy)
            return
    except OSError:
        pass

    clean_name, streamer_type = _resolve_streamer_type(record_name)
    meta = extract_bili_metadata(
        md_path=md_path,
        record_name=record_name,
        streamer_type=streamer_type,
        default_tags=bili_default_tags,
        llm_api_key=bili_llm_api_key or None,
        llm_api_base=bili_llm_api_base or None,
        llm_model=bili_llm_model or "deepseek-chat"
    )
    is_only_self = _is_only_self(record_name, record_url, clean_name)
    vis_label = " (仅自己可见)" if is_only_self else ""

    mark_bili_submitted()
    success, output = upload_video_biliup(
        video_path=video_path,
        title=meta["title"],
        desc=meta["desc"],
        tags=meta["tags"],
        tid=bili_default_tid,
        cookie_path=bili_cookie_path,
        copyright_type=1,
        source="",
        biliup_bin=biliup_bin,
        is_only_self=is_only_self
    )
    if success:
        record_bili_success()

    video_name = Path(video_path).name
    if success:
        bvid_match = re.search(r'BV[a-zA-Z0-9]+', output)
        bvid = bvid_match.group(0) if bvid_match else "已提交"
        content = (f"[B站投稿成功{vis_label}] {record_name}\n"
                   f"标题: {meta['title']}\n"
                   f"BV号: {bvid}\n"
                   f"文件: {video_name}")
        brief.push("B站", clean_name, f"《{meta['title']}》{bvid}")
        handle_post_upload_cleanup(video_path, policy=bili_post_policy)
    else:
        content = _handle_bili_failure(output, record_name, f"文件: {video_name}", vis_label)
        if content is None:
            bili_cooldown_until = time.time() + bili_cooldown_minutes * 60
            _save_bili_queue()
            content = _rate_limit_notice(record_name)
        placeholder = video_path + ".bili_uploading"
        if os.path.exists(placeholder):
            try:
                os.remove(placeholder)
            except OSError:
                pass
    try:
        push_message(record_name, "", content, category="content")
    except Exception as e:
        logger.error(f"B站投稿通知发送失败 {video_name}: {e}")


def _upload_one_chunk(chunk: dict, is_only_self: bool) -> tuple[bool, str]:
    """提交单个稿件分片（分P标题用带看点的硬链接，biliup 以文件名作分P标题）。"""
    link_paths, link_dir = build_part_links(chunk["ts_paths"], chunk["parts"])
    upload_targets = link_paths or chunk["ts_paths"]
    mark_bili_submitted()
    try:
        success, output = upload_video_biliup(
            video_path=upload_targets,
            title=chunk["title"],
            desc=chunk["desc"],
            tags=chunk["tags"],
            tid=bili_default_tid,
            cookie_path=bili_cookie_path,
            copyright_type=1,
            source="",
            biliup_bin=biliup_bin,
            is_only_self=is_only_self
        )
        if success:
            # 只有真的投出去才占用 24 小时配额
            record_bili_success()
        return success, output
    finally:
        cleanup_part_links(link_dir)


# 這些失敗重投也不會成功，或已在 B 站端留下稿件（重投只會產生重複稿件）
_NON_RETRYABLE_UPLOAD_MARKERS = (
    "RATE_LIMITED_21566",
    "上传超时",
    "视频文件不存在",
    "Cookie 文件不存在",
)


def _bili_upload_retryable(output: str) -> bool:
    """只有真正的暫時性失敗才值得重投一次。"""
    return not any(m in (output or "") for m in _NON_RETRYABLE_UPLOAD_MARKERS)


def _push_bili_notice(record_name: str, content: str) -> None:
    try:
        push_message(record_name, "", content, category="content")
    except Exception as e:
        logger.error(f"B站投稿通知发送失败: {e}")


def _wait_for_split_slot(record_name: str, chunk: dict) -> None:
    """拆稿分片也是真實投稿，必須遵守冷卻與最小投稿間隔。

    原本只 sleep「拆稿投稿间隔」，會繞過佇列用的最小投稿間隔（例如 200 分鐘），
    在幾小時內對同一帳號連投 3~4 次而觸發風控。這裡取「拆稿間隔」與
    bili_slot_status() 剩餘等待的較大者。

    等待期間唯一的投稿者就是本執行緒，slot 狀態不會中途改變，因此算一次即可，
    不必每隔一分鐘醒來重算。
    """
    _, reason, wait_seconds = bili_slot_status()
    wait = max(0, bili_split_interval_seconds, wait_seconds)
    if wait <= 0:
        return
    logger.info(
        f"拆稿投稿：等待 {int(wait) // 60} 分鐘後提交第 "
        f"{chunk['index']}/{chunk['total']} 份（{reason or '拆稿间隔'}） ({record_name})"
    )
    time.sleep(wait)


def _resolve_session_video_paths(job: dict) -> list:
    """取得這場要投稿的影片檔。

    以入隊時記下的清單為準，不能改用整場重新掃描：風控重投時清單只含
    未投完的分片，擴回整場會讓已發佈的那幾份被重投一次。
    逐項檢查，TS 已被逐段轉碼換掉的就改指向同名 MP4。
    清單整個失效（檔案都被搬走）時才退回掃描目錄，並用帳本濾掉
    「直播中提前上傳」已處理過的分段。
    """
    resolved = []
    for p in job.get("ts_paths") or []:
        f = Path(p)
        if f.exists():
            resolved.append(str(f))
            continue
        mp4 = f.with_suffix(".mp4")
        if mp4.exists():
            resolved.append(str(mp4))
    if resolved:
        return resolved

    session_dir = job.get("session_dir") or ""
    uploaded = {Path(n).stem for n in uploaded_segment_names(session_dir)}
    return sorted(str(f) for f in list_session_videos(session_dir) if f.stem not in uploaded)


def run_bili_session_job(job: dict) -> None:
    """整场多 P 合集投稿；分P过多会自动拆成多份独立稿件，避免整包上传超时丢场。"""
    global bili_cooldown_until
    session_dir = job["session_dir"]
    record_name = job["record_name"]
    record_url = job.get("record_url", "")
    # 先等轉碼收尾：轉碼完成會刪原 TS，撞上正在上傳的檔案會讓整批投稿失敗
    _wait_transcode_drain(session_dir)
    valid_ts_paths = _resolve_session_video_paths(job)

    if not valid_ts_paths:
        logger.info(f"整场多P投稿：视频文件已不存在，跳过 ({session_dir})")
        return

    # 内容闸门：带货直播整场不投，直接清掉（只对 [内容过滤] 名单内的主播）。
    # 判定失败一律当作「不是带货」，宁可多传一场也不误丢。
    try:
        content_cfg = content_filter.load_config(config)
        if content_cfg.allows(record_name):
            selling, reason = content_filter.judge(
                session_dir, valid_ts_paths, record_name, content_cfg,
                api_key=bili_llm_api_key or None,
                api_base=bili_llm_api_base or None,
                model=bili_llm_model or "deepseek-chat",
            )
            if selling:
                dropped = content_filter.discard_media(session_dir, valid_ts_paths, content_cfg)
                logger.info(
                    f"内容过滤：跳過帶貨場 {record_name}（{reason}），已刪 {dropped} 個檔案")
                _push_bili_notice(
                    record_name,
                    f"[跳過帶貨直播] {record_name}\n判定: {reason}\n"
                    f"已刪除本地影片與音檔，不上傳 B 站")
                _drop_timeline_doc(session_dir)
                return
    except Exception as e:
        logger.warning(f"内容过滤异常，照常上传: {type(e).__name__}: {e}")

    # 精彩片段筛选（按 [精彩片段] 的主播名单启用，默认关闭）。
    # 筛选失败一律沿用全量路径，不能因为挑片段把整场投稿搞丢。
    # 这里必须整段包起来：任务已经被队列 pop 掉，任何异常冒出去都会让它永久消失。
    try:
        highlight_cfg = highlights.load_config(config)
    except Exception as e:  # 配置读不出来就当作停用，不影响投稿
        logger.warning(f"精彩片段设定读取失败，按停用处理: {type(e).__name__}: {e}")
        highlight_cfg = highlights.HighlightConfig()

    # 重投时复用上次为剪辑片段生成的 meta：收播那份时间轴 meta 是按整场原始分段
    # 生成的，跟剩下的片段对不上，会把分P标题和简介错配到别的段
    highlight_meta = job.get("highlight_meta") or None
    highlight_applied = bool(job.get("highlighted"))
    # 重投时沿用上次记下的原片清单，否则整场投完后永远删不掉
    highlight_originals: list[str] = list(job.get("highlight_originals") or [])
    if not highlight_applied:
        try:
            picked = highlights.maybe_apply(
                session_dir, valid_ts_paths, record_name, highlight_cfg,
                api_key=bili_llm_api_key or None,
                api_base=bili_llm_api_base or None,
                model=bili_llm_model or "deepseek-chat",
            )
            if picked:
                valid_ts_paths = picked["ts_paths"]
                highlight_meta = picked["meta"]
                highlight_originals = picked.get("originals") or []
                highlight_applied = True
        except Exception as e:
            logger.warning(f"精彩片段筛选异常，按全量上传继续: {type(e).__name__}: {e}")

    # 片段太多時合併成單檔：B 站對「一次提交 10+ 個檔案」會回 601 上傳過快，
    # 12 個分P連續上傳實測必掛；合併後就只是一次上傳。
    if (highlight_applied and highlight_cfg.merge_clips
            and len(valid_ts_paths) > highlight_cfg.merge_threshold):
        merged = highlights.merge_session_clips(session_dir, valid_ts_paths)
        if merged:
            base = highlight_meta or {}
            valid_ts_paths = [merged]
            highlight_meta = highlights.build_meta(
                {"title": base.get("title", ""), "desc": base.get("desc", "")},
                [base.get("title") or "精彩合集"], record_name)

    clean_name, streamer_type = _resolve_streamer_type(record_name)
    # 收播生成时间轴时已算过 meta，优先重用，不再重打大模型；
    # 精彩片段筛选给的是剪辑后的分P，必须优先于收播时那份（那次还没剪）。
    # 但两份都得对得上实际要传的档案数：风控重投时 ts_paths 只是剩余子集，
    # 直接套用会把分P标题错配到别的段，宁可按现存档案重新生成。
    meta = None
    for cached in (highlight_meta, (_peek_timeline_doc(session_dir) or {}).get("meta")):
        if cached and len(cached.get("parts") or []) == len(valid_ts_paths):
            meta = cached
            break
    if meta is None:
        meta = extract_session_bili_metadata(
            session_dir=session_dir,
            record_name=record_name,
            streamer_type=streamer_type,
            default_tags=bili_default_tags,
            llm_api_key=bili_llm_api_key or None,
            llm_api_base=bili_llm_api_base or None,
            llm_model=bili_llm_model or "deepseek-chat",
            ts_paths=valid_ts_paths
        )
    is_only_self = _is_only_self(record_name, record_url, clean_name)
    vis_label = " (仅自己可见)" if is_only_self else ""

    chunks = chunk_session_meta(meta, valid_ts_paths, bili_max_chunk_bytes)
    multi = len(chunks) > 1
    if multi:
        total_gb = sum(os.path.getsize(p) for p in valid_ts_paths if os.path.exists(p)) / 1024 ** 3
        logger.info(
            f"整场多P投稿：{len(valid_ts_paths)}P / {total_gb:.2f}GB 超过单稿上限 "
            f"{bili_max_chunk_bytes / 1024 ** 3:.1f}GB，拆成 {len(chunks)} 份稿件 ({record_name})"
        )

    for chunk in chunks:
        if chunk["index"] > 1:
            _wait_for_split_slot(record_name, chunk)

        success, output = _upload_one_chunk(chunk, is_only_self)
        if not success and _bili_upload_retryable(output):
            # 只有暫時性失敗才重投：超時（可能已在 B 站端建稿）與風控重投只會更糟。
            logger.warning(
                f"投稿失败，{bili_upload_retry_wait} 秒后重投一次 (第 "
                f"{chunk['index']}/{chunk['total']} 份) {record_name}: {output[:200]}"
            )
            time.sleep(bili_upload_retry_wait)
            success, output = _upload_one_chunk(chunk, is_only_self)

        chunk["uploaded"] = bool(success)
        part_note = f"\n集数: {len(chunk['ts_paths'])}P" + (
            f" (第 {chunk['index']}/{chunk['total']} 份)" if multi else " (全场自动合集)"
        )
        if success:
            bvid_match = re.search(r'BV[a-zA-Z0-9]+', output)
            bvid = bvid_match.group(0) if bvid_match else "已提交"
            chunk["bvid"] = bvid
            # 立即推送：拆稿之間要 sleep 90 分鐘以上，累積到最後才推會因重啟而全數丟失
            _push_bili_notice(
                record_name,
                f"[B站投稿成功{vis_label}] {record_name}\n"
                f"标题: {chunk['title']}\n"
                f"BV号: {bvid}{part_note}",
            )
            brief.push("B站", clean_name, f"《{chunk['title']}》{bvid}{part_note}")
            handle_post_upload_cleanup(chunk["ts_paths"], policy=bili_post_policy)
        else:
            content = _handle_bili_failure(
                output, record_name, f"集数: {len(chunk['ts_paths'])}P", vis_label
            )
            if content is None:
                # 风控：冷卻並把剩餘分片重新入隊。job 已被佇列 pop 掉，
                # 不重新入隊的話剩下的 TS 會永遠留在磁碟（且被百度雲腳本跳過）。
                bili_cooldown_until = time.time() + bili_cooldown_minutes * 60
                remaining = [
                    p for c in chunks[chunk["index"] - 1:]
                    for p in c["ts_paths"] if os.path.exists(p)
                ]
                if remaining:
                    enqueue_bili_job({
                        "kind": "session",
                        "session_dir": session_dir,
                        "ts_paths": remaining,
                        "record_name": record_name,
                        "record_url": record_url,
                        # 已經剪過的片段不能再篩一次：那會用更少的段再挑一次，
                        # 並把這次沒挑中的片段連同原片一起刪掉
                        "highlighted": highlight_applied,
                        # 原片清單也要帶著，否則整場投完後永遠刪不掉
                        "highlight_originals": highlight_originals,
                        # 剪輯版的 meta 也要帶著，否則重投會錯用整場的 meta
                        "highlight_meta": highlight_meta,
                    })
                _save_bili_queue()
                _push_bili_notice(
                    record_name,
                    _rate_limit_notice(record_name)
                    + (f"\n剩余 {len(remaining)}P 已重新排队，冷却结束后自动续投" if remaining else ""),
                )
                break
            _push_bili_notice(record_name, content)
            # 一般失敗（非風控）以前只發通知就繼續下一份，但任務早已被佇列 pop 掉，
            # 剩下的分片就永遠留在磁碟、不會再被投——實測會累積成孤兒場次
            # （2026-11-24：初戀小娜 11-22_01-40 失敗兩次後 1.4GB 卡在磁碟）。
            # 改成跟風控一樣重新入隊，只是不冷卻，等下一個 288 分鐘窗口再試。
            remaining = [
                p for c in chunks[chunk["index"] - 1:]
                for p in c["ts_paths"] if os.path.exists(p)
            ]
            if remaining:
                enqueue_bili_job({
                    "kind": "session",
                    "session_dir": session_dir,
                    "ts_paths": remaining,
                    "record_name": record_name,
                    "record_url": record_url,
                    "highlighted": highlight_applied,
                    "highlight_originals": highlight_originals,
                    "highlight_meta": highlight_meta,
                })
                logger.info(
                    f"投稿失败（非风控），剩余 {len(remaining)}P 已重新排队 ({record_name})")
            else:
                logger.info(f"投稿失败（非风控），无剩余分片，跳过 ({record_name})")
            break

    # 精彩片段：整场都投成功才删原片。中途吃风控会重投剩下的分片，
    # 那時还得从原片重新剪辑，先删就找不回来了。
    if (highlight_originals and highlight_cfg.delete_originals
            and all(c.get("uploaded") for c in chunks)):
        removed = highlights.delete_originals(highlight_originals)
        logger.info(f"精彩片段：已删除 {removed} 个原片文件 ({record_name})")

    # 把 BV 號補回收播時建好的時間軸文檔，讓文檔自帶發布資訊
    uploaded_chunks = [c for c in chunks if c.get("uploaded") and c.get("bvid")]
    if uploaded_chunks:
        # 只補「還沒補過」的分稿：拆稿遇風控重投時，後續成功的分稿才不会被漏掉
        fresh, entry = _unpublished_bvids(session_dir, uploaded_chunks)
        if fresh and entry and entry.get("doc_token"):
            try:
                mgr = _feishu_doc_manager()
                lines = [f"已发布到 B 站（{record_name}）："]
                for c in fresh:
                    tag = (f"第 {c['index']}/{c['total']} 份"
                           if c.get("total", 1) > 1 else "全集")
                    lines.append(f"· {tag} {c['bvid']}（{len(c['ts_paths'])}P）"
                                 f"{c.get('title', '')}")
                # 先寫成功才記帳：append 失敗要留著下次重試，否則永久漏補
                if mgr.append_text_block(entry["doc_token"], chr(10).join(lines)):
                    _mark_published(session_dir, [c["bvid"] for c in fresh])
                    logger.info(f"已把 BV 号补进时间轴文档 ({session_dir})")
            except Exception as e:
                logger.warning(f"回填时间轴文档失败（不影响投稿）: {e}")
        # 只有整場都投完才移除記錄；還有分稿在佇列裡時要留著下次補
        if all(c.get("uploaded") for c in chunks):
            _drop_timeline_doc(session_dir)


def upload_live_batch(session_dir: str, info: dict, ts_paths: list) -> bool:
    """把錄製中已完成的一批分段當成一份獨立稿件提前上傳。"""
    global bili_cooldown_until
    record_name = info.get("record_name", "")
    record_url = info.get("record_url", "")
    clean_name, streamer_type = _resolve_streamer_type(record_name)

    # 帳本：已上傳的分段數就是這批之前的分P 數，讓標題的 P 範圍與稿件內編號一致
    ledger = load_live_ledger(session_dir)
    part_offset = len(ledger.get("uploaded") or {})
    base_seconds = float(ledger.get("elapsed", 0) or 0)

    meta = extract_session_bili_metadata(
        session_dir=session_dir,
        record_name=record_name,
        streamer_type=streamer_type,
        default_tags=bili_default_tags,
        llm_api_key=bili_llm_api_key or None,
        llm_api_base=bili_llm_api_base or None,
        llm_model=bili_llm_model or "deepseek-chat",
        ts_paths=ts_paths,
        part_index_offset=part_offset,
    )

    first_no = part_offset + 1
    last_no = part_offset + len(ts_paths)
    part_range = f"P{first_no}" if last_no <= first_no else f"P{first_no}-{last_no}"
    suffix = f" [直播中 {part_range}]"
    title = meta["title"][:80 - len(suffix)] + suffix

    # 這批分段在整場中的起始秒數，供錄製結束時把時間軸接續上去
    durations = [probe_duration_seconds(p) for p in ts_paths]
    start_times, cumulative = [], base_seconds
    for dur in durations:
        start_times.append(cumulative)
        cumulative += dur

    is_only_self = _is_only_self(record_name, record_url, clean_name)
    vis_label = " (仅自己可见)" if is_only_self else ""
    chunk = {
        "title": title,
        "desc": meta["desc"],
        "tags": meta["tags"],
        "parts": meta.get("parts") or [],
        "ts_paths": ts_paths,
    }
    # 復用一般投稿的上傳路徑（含重投、打卡、清理）以保持行為一致
    success, output = _upload_one_chunk(chunk, is_only_self)
    if not success and _bili_upload_retryable(output):
        logger.warning(
            f"直播中投稿失败，{bili_upload_retry_wait} 秒后重投一次 {record_name}: {output[:200]}"
        )
        time.sleep(bili_upload_retry_wait)
        success, output = _upload_one_chunk(chunk, is_only_self)

    if success:
        bvid_match = re.search(r'BV[a-zA-Z0-9]+', output)
        bvid = bvid_match.group(0) if bvid_match else "已提交"
        _push_bili_notice(
            record_name,
            f"[B站直播中投稿成功{vis_label}] {record_name}\n标题: {title}\nBV号: {bvid}\n"
            f"集数: {len(ts_paths)}P（录制中提前上传）",
        )
        brief.push("B站", clean_name, f"《{title}》{bvid}（录播中提前上传）")
        # 先寫帳本再清理：清理策略若保留 TS，也不會被重複上傳
        segments = {}
        for path, start, dur, part in zip(
            ts_paths, start_times, durations, meta.get("parts") or []
        ):
            segments[os.path.basename(path)] = {
                "start": int(start),
                "dur": round(float(dur), 3),
                "label": part.get("label", ""),
                "title": part.get("title", ""),
                "lines": part.get("lines") or [],
            }
        mark_segments_uploaded(session_dir, segments, elapsed=cumulative)
        handle_post_upload_cleanup(ts_paths, policy=bili_post_policy)
        return True

    content = _handle_bili_failure(
        output, record_name, f"集数: {len(ts_paths)}P（直播中）", vis_label
    )
    if content is None:
        bili_cooldown_until = time.time() + bili_cooldown_minutes * 60
        _save_bili_queue()
        _push_bili_notice(record_name, _rate_limit_notice(record_name))
    else:
        _push_bili_notice(record_name, content)
    return False


def _try_upload_live_batch() -> None:
    """佇列空閒時，若投稿時段可用，就提前上傳一段錄製中的內容。"""
    if not bili_live_upload_enabled or bili_max_chunk_bytes <= 0:
        return
    ready, _, _ = bili_slot_status()
    if not ready:
        return
    with bili_queue_lock:
        if bili_pending_queue:
            return          # 已錄完的場次優先
    # 先佔住投稿閘門：元數據生成可能花幾分鐘，不先佔住的話另一條路徑
    # 會在同一個時段發起投稿，兩次投稿相隔幾秒，破壞最小間隔。
    if not bili_submit_gate.acquire(blocking=False):
        return
    try:
        # 取得閘門後重新確認：剛才可能有另一條路徑剛投完，時段已不可用
        ready, _, _ = bili_slot_status()
        if not ready:
            return
        with live_sessions_lock:
            sessions = list(live_sessions.items())
        now = time.time()
        # 启用精彩片段筛选的主播不进「录制中提前上传」：那條路徑整段直傳，
        # 等於繞過篩選，收播後只剩殘段可篩，配額照樣被完整場次吃掉。
        try:
            highlight_cfg = highlights.load_config(config)
        except Exception:
            highlight_cfg = highlights.HighlightConfig()
        for session_dir, info in sessions:
            if live_batch_backoff.get(session_dir, 0) > now:
                continue
            if highlight_cfg.allows(info.get("record_name", "")):
                continue
            batch = pick_live_batch(
                session_dir,
                bili_max_chunk_bytes,
                exclude=uploaded_segment_names(session_dir),
                skip=_inflight_transcodes(session_dir),
            )
            if not batch:
                continue
            logger.info(
                f"直播中上传：{info.get('record_name')} 已完成 {len(batch)} 段，"
                f"開始提前投稿 ({Path(session_dir).name})"
            )
            if not upload_live_batch(session_dir, info, batch):
                # 換下一場，不要讓一場的失敗餓死其他正在錄製的場次
                live_batch_backoff[session_dir] = time.time() + LIVE_BATCH_BACKOFF_SECONDS
                continue
            return
    finally:
        bili_submit_gate.release()


def schedule_session_prepare(session_dir: str, record_name: str, record_url: str,
                               valid_ts_paths: list) -> None:
    """收播後在背景先做精彩片段篩選與合併，讓隊列裡只剩小檔。

    為什麼提前做：隊列裡躺著整場 1.5GB，磁碟一直被佔；投稿時才篩選還要佔用
    投稿閘門 1~3 分鐘。提前到收播後，隊列裡的檔案先變成幾十 MB 的合併檔。

    要等轉寫跑完才有摘要與時間軸可用（最多等 20 分鐘），等不到就照常全量入隊。
    """
    def _worker():
        try:
            cfg = highlights.load_config(config)
            deadline = time.time() + 1200
            while time.time() < deadline and list(Path(session_dir).glob("*.transcribing")):
                time.sleep(10)
            # 场次结束时才 flush 的最后一段走不到录制循环的转码提交点，这里补上
            if should_live_transcode(record_name):
                submit_live_transcode(valid_ts_paths, record_name, record_url)
            _wait_transcode_drain(session_dir)

            paths = [p for p in valid_ts_paths if os.path.exists(p)]
            if not paths:
                paths = [str(f) for f in list_session_videos(session_dir)]
            if not paths:
                logger.info(f"收播篩選：檔案已不存在，跳過 ({session_dir})")
                return

            # 內容閘門：帶貨直播整場不投，檔案直接清掉（只對名單內主播）
            try:
                content_cfg = content_filter.load_config(config)
                if content_cfg.allows(record_name):
                    selling, reason = content_filter.judge(
                        session_dir, paths, record_name, content_cfg,
                        api_key=bili_llm_api_key or None,
                        api_base=bili_llm_api_base or None,
                        model=bili_llm_model or "deepseek-chat",
                    )
                    if selling:
                        dropped = content_filter.discard_media(session_dir, paths, content_cfg)
                        logger.info(
                            f"内容过滤：跳過帶貨場 {record_name}（{reason}），已刪 {dropped} 個檔案")
                        _push_bili_notice(
                            record_name,
                            f"[跳過帶貨直播] {record_name}\n判定: {reason}\n"
                            f"已刪除本地影片與音檔，不上傳 B 站")
                        _drop_timeline_doc(session_dir)
                        return
            except Exception as e:
                logger.warning(f"内容过滤异常，照常处理: {type(e).__name__}: {e}")

            picked = None
            if cfg.allows(record_name):
                picked = highlights.maybe_apply(
                    session_dir, paths, record_name, cfg,
                    api_key=bili_llm_api_key or None,
                    api_base=bili_llm_api_base or None,
                    model=bili_llm_model or "deepseek-chat",
                )

            job = {
                "kind": "session",
                "session_dir": session_dir,
                "ts_paths": paths,
                "record_name": record_name,
                "record_url": record_url,
            }
            if picked:
                clips = picked["ts_paths"]
                meta = picked["meta"]
                if len(clips) > cfg.merge_threshold:
                    merged = highlights.merge_session_clips(session_dir, clips)
                    if merged:
                        meta = highlights.build_meta(
                            {"title": meta.get("title", ""), "desc": meta.get("desc", "")},
                            [meta.get("title") or "精彩合集"], record_name)
                        clips = [merged]
                job.update({"ts_paths": clips, "highlighted": True,
                            "highlight_meta": meta, "highlight_originals": []})
                if cfg.delete_originals:
                    dropped = highlights.delete_originals(picked.get("originals") or [])
                    logger.info(f"收播篩選：已刪 {dropped} 個原片 ({record_name})")
            enqueue_bili_job(job)
            logger.info(
                f"收播篩選完成：{len(job['ts_paths'])} 檔已入隊 ({record_name})")
        except Exception as e:
            logger.warning(f"收播篩選異常，按全量入隊: {type(e).__name__}: {e}")
            try:
                enqueue_bili_job({
                    "kind": "session", "session_dir": session_dir,
                    "ts_paths": [p for p in valid_ts_paths if os.path.exists(p)],
                    "record_name": record_name, "record_url": record_url,
                })
            except Exception as e2:
                logger.error(f"收播篩選失敗後仍無法入隊: {e2}")

    threading.Thread(target=_worker, name="hl-prepare", daemon=True).start()


def process_session_multi_p_upload(save_file_path: str, record_name: str, record_url: str) -> None:
    """录制结束：收集整场 TS，满足间隔限制则立即投稿，否则入队由后台线程稍后提交。"""
    session_dir = str(Path(save_file_path).parent)
    p = Path(session_dir)

    # 等待正在转写的占位符完成（最多等 120 秒），确保简介素材齐全
    wait_start = time.time()
    while time.time() - wait_start < 120:
        if not list(p.glob("*.transcribing")):
            break
        time.sleep(2)

    # 碎片分段不会进投稿队列，先解除占位让百度云接手。
    # 转码后才缩到门檻以下的那些，由 _transcode_segment_to_mp4 自己解除。
    release_small_placeholders(session_dir)

    valid_ts_paths = []
    # 帳本鍵是檔名；逐段轉碼會把 TS 換成同名 MP4，用 stem 比對才不會漏掉
    uploaded = {Path(n).stem for n in uploaded_segment_names(session_dir)}
    for f in list_session_videos(session_dir):
        if f.stem in uploaded:
            continue        # 已由「直播中提前上傳」處理過
        valid_ts_paths.append(str(f))

    if not valid_ts_paths:
        # 兼容：如果 TS 文件曾被移动到 converted 目录，从 converted 目录检索
        rel_parts = p.parts
        if "downloads" in rel_parts:
            idx = rel_parts.index("downloads")
            conv_dir = Path(*rel_parts[:idx+1]) / "converted" / Path(*rel_parts[idx+1:])
            if conv_dir.exists():
                for f in list_session_videos(str(conv_dir)):
                    if f.stem in uploaded:
                        continue
                    valid_ts_paths.append(str(f))
                if valid_ts_paths:
                    logger.info(f"整场多P投稿：从 converted 目录检索到 {len(valid_ts_paths)} 个视频")

    if not valid_ts_paths:
        # 整場都已由「直播中提前上傳」處理完：仍要補上時間軸，否則這場完全沒有索引
        ledger = load_live_ledger(session_dir)
        uploaded = ledger.get("uploaded") or {}
        if bili_timeline_enabled and uploaded:
            items = sorted(
                (v for v in uploaded.values() if isinstance(v, dict)),
                key=lambda v: v.get("start", 0),
            )
            parts = [
                {"label": v.get("label", ""), "title": v.get("title", ""),
                 "lines": v.get("lines") or []}
                for v in items
            ]
            clean_name, _ = _resolve_streamer_type(record_name)
            schedule_bili_timeline({"parts": parts}, record_name, clean_name,
                                   [v.get("start", 0) for v in items],
                                   session_dir=session_dir)
            logger.info(f"直播中提前上传已涵蓋全場，補生成時間軸 ({session_dir})")
        logger.info(f"整场多P投稿：未找到有效视频文件 ({session_dir})")
        return

    # 時間軸在收播時就生成，不等投稿排隊（B 站 288 分鐘間隔會讓文檔延遲數天）。
    # 放到背景執行：要等轉寫跑完才有看點，不能卡住入隊流程。
    clean_name, _streamer_type = _resolve_streamer_type(record_name)
    try:
        _seg_fallback = int(str(split_time).strip())
    except Exception:
        _seg_fallback = 0
    schedule_session_timeline(session_dir, record_name, clean_name,
                              list(valid_ts_paths), _seg_fallback)

    # 精選名單內的主播：先在背景篩選＋合併＋刪原片，再入隊。
    # 這樣隊列裡不會躺著整場 1.5GB，投稿時也不必再花 1~3 分鐘篩選。
    try:
        _hl_cfg = highlights.load_config(config)
        _ct_cfg = content_filter.load_config(config)
    except Exception:
        _hl_cfg = highlights.HighlightConfig()
        _ct_cfg = content_filter.ContentFilterConfig()
    if _hl_cfg.allows(record_name) or _ct_cfg.allows(record_name):
        schedule_session_prepare(session_dir, record_name, record_url, valid_ts_paths)
        return

    job = {
        "kind": "session",
        "session_dir": session_dir,
        "ts_paths": valid_ts_paths,
        "record_name": record_name,
        "record_url": record_url,
    }
    ready, reason, wait_seconds = bili_slot_status()
    # 用共用的投稿閘門序列化：拿不到就入隊，由佇列執行緒接續，
    # 避免和正在進行的投稿（例如直播中提前上傳）在同一個時段連投兩次。
    submitted = False
    if ready and bili_submit_gate.acquire(blocking=False):
        try:
            # 取得閘門後重新確認，避免剛才被另一條路徑搶先投稿
            ready, reason, wait_seconds = bili_slot_status()
            if ready:
                run_bili_job(job)
                submitted = True
        finally:
            bili_submit_gate.release()
    if not submitted:
        job["reason"] = reason if not ready else "另一个投稿正在进行"
        job["wait_seconds"] = wait_seconds
        enqueue_bili_job(job)
        # 场次结束时才 flush 的最后一段走不到录制循环里的转码提交点，这里补上。
        # 只对「已入队」的情况做：立即投稿那条路径上传完就删档，没必要再花几分钟
        # 转码；而队列里的任务要等几十分钟以上，转码后由
        # _resolve_session_video_paths 重新解析路径，不会失效。
        if should_live_transcode(record_name):
            submit_live_transcode(valid_ts_paths, record_name, record_url)


def transcribe_and_notify(mp3_path: str, record_name: str, record_url: str = "") -> None:
    """异步转写 mp3→md 并发通知。调用方需在 submit 前同步创建占位文件
    xxx.mp3.transcribing 防止 cron 抢先上传删除 mp3；本函数结束时（成败都）删除占位。"""
    placeholder = mp3_path + ".transcribing"
    mp3_name = Path(mp3_path).name
    if not transcribe_script:
        logger.error(f"转写跳过 {mp3_name}：未配置 config.ini [录制设置] mp3转写md脚本路径")
        try:
            if os.path.exists(placeholder):
                os.remove(placeholder)
        except OSError:
            pass
        return
    try:
        result = subprocess.run(
            ["bash", transcribe_script, mp3_path],
            capture_output=True, text=True, timeout=3600,
        )
        if result.returncode == 0:
            md_candidate = Path(mp3_path).with_suffix('.md')
            sensitive_candidate = Path(mp3_path).with_name(f"{Path(mp3_path).stem}-敏感.md")
            md_path = str(sensitive_candidate if not md_candidate.exists() and sensitive_candidate.exists() else md_candidate)
            if "SENSITIVE_RAW" in result.stdout:
                content = (f"[直播转写] {record_name} 转写完成（审核拦截，已用原始文本生成"
                           f" -敏感.md）：{mp3_name}，md 已生成待上传")
            else:
                summary_display = ""
                try:
                    if os.path.exists(md_path):
                        md_content = Path(md_path).read_text(encoding="utf-8")
                        summary_match = re.search(r'<!--SUMMARY_START-->\s*(.*?)\s*<!--SUMMARY_END-->',
                                                  md_content, re.DOTALL)
                        if summary_match:
                            summary_text = summary_match.group(1).strip()
                            clean_lines = []
                            for line in summary_text.splitlines():
                                clean_lines.append(line.lstrip('> ').strip())
                            summary_display = "\n".join(clean_lines).strip()
                except Exception as e:
                    logger.warning(f"读取摘要失败 {mp3_name}: {e}")

                feishu_doc_line = ""
                if feishu_doc_enabled and feishu_app_id and feishu_app_secret and os.path.exists(md_path):
                    try:
                        from src.feishu_uploader import FeishuDocManager
                        # 直播轉寫歸入「直播時間軸」，與抖音/小紅書作品的「主播文檔庫」分開歸檔
                        feishu_mgr = FeishuDocManager(
                            feishu_app_id, feishu_app_secret,
                            folder_token=feishu_folder_token,
                            wiki_space_id=feishu_wiki_space_id,
                            wiki_root_node=bili_timeline_node or feishu_wiki_root_node,
                            wiki_domain=feishu_wiki_domain,
                        )
                        # 去掉 URL_config.ini 的「序号N」前綴，避免節點名變成「序号3 袁大帥哥布林族長」
                        display_name, _ = _resolve_streamer_type(record_name)
                        # 標題優先採用轉寫 Markdown 的 H1（AI 提煉的標題）；
                        # 用原始檔名（朱主名_日期_時間_NNN）當標題會毫無辨識度。
                        stem = Path(md_path).stem
                        ai_title = ""
                        try:
                            from src.md_to_html import extract_article_title
                            ai_title = extract_article_title(md_path)
                        except Exception as e:
                            logger.warning(f"讀取轉寫標題失敗，改用檔名: {e}")
                        date_m = re.search(r'(\d{4}-\d{2}-\d{2})', stem)
                        date_str = date_m.group(1) if date_m else time.strftime('%Y-%m-%d')
                        doc_title = f"{date_str}【{display_name}】{(ai_title or stem)[:50]}"
                        doc_url, _ = feishu_mgr.create_article_docx(
                            md_path, author=display_name, doc_title=doc_title
                        )
                        if doc_url:
                            feishu_doc_line = f"\n📄 飞书云文档（划线与收藏）：\n{doc_url}\n"
                    except Exception as e:
                        logger.warning(f"生成飞书云文档异常: {e}")

                if summary_display:
                    content = (f"{summary_display}\n\n"
                               f"{feishu_doc_line}"
                               f"--------------------\n"
                               f"[直播转写] {record_name} 录制转写完成：{mp3_name}，md 已生成待上传")
                else:
                    content = (f"{feishu_doc_line}"
                               f"[直播转写] {record_name} 录制转写完成：{mp3_name}，md 已生成待上传")

            # 触发B站投稿：转写完成后，如果该URL配置了传B站
            if record_url in bili_upload_urls and bili_upload_enabled:
                if bili_upload_mode != "整场多P投稿":
                    ts_candidate = str(Path(mp3_path).with_suffix('.ts'))
                    mp4_candidate = str(Path(mp3_path).with_suffix('.mp4'))
                    video_target = ts_candidate if os.path.exists(ts_candidate) else (
                        mp4_candidate if os.path.exists(mp4_candidate) else ""
                    )
                    if video_target:
                        try:
                            bili_upload_executor.submit(
                                process_bili_upload_task,
                                video_target,
                                md_path,
                                record_name,
                                record_url
                            )
                        except RuntimeError as e:
                            if "shutdown" in str(e).lower():
                                logger.info(f"主程序退出中，跳过B站投稿提交: {video_target}")
                            else:
                                raise
                    else:
                        logger.warning(f"B站投稿跳过 {mp3_name}：未找到同名视频文件 ({ts_candidate})")
                        # 未找到同名视频，清理占位符，避免残留
                        for ext in ('.ts', '.mp4'):
                            v_hold = str(Path(mp3_path).with_suffix(ext)) + ".bili_uploading"
                            if os.path.exists(v_hold):
                                try:
                                    os.remove(v_hold)
                                except OSError:
                                    pass
        else:
            err = (result.stderr or result.stdout or f"退出码 {result.returncode}").strip()[:200]
            content = f"[直播转写] {record_name} 转写失败：{mp3_name} 错误：{err}"
            # 转写失败时清理对应视频占位符，避免视频被永久跳过上传
            for ext in ('.ts', '.mp4'):
                v_hold = str(Path(mp3_path).with_suffix(ext)) + ".bili_uploading"
                if os.path.exists(v_hold):
                    try:
                        os.remove(v_hold)
                    except OSError:
                        pass
    except Exception as e:
        content = f"[直播转写] {record_name} 转写异常：{mp3_name} {type(e).__name__}: {e}"
        for ext in ('.ts', '.mp4'):
            v_hold = str(Path(mp3_path).with_suffix(ext)) + ".bili_uploading"
            if os.path.exists(v_hold):
                try:
                    os.remove(v_hold)
                except OSError:
                    pass
    finally:
        try:
            if os.path.exists(placeholder):
                os.remove(placeholder)
        except OSError:
            pass
    try:
        push_message(record_name, "", content, category="content")
    except Exception as e:
        logger.error(f"转写通知发送失败 {mp3_name}: {e}")


_TRANSCRIBE_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus")
# 只保存视频的场次（MP4/MKV/FLV）没有独立音轨文件，直接用视频档送转写：
# transcribe_one.sh 交给 sherpa-onnx 前是 `ffmpeg -i <输入>` 流式解码，
# 任何容器都能播，所以视频档可原样传入，不必先抽一遍 mp3。
# TS 不在此列——TS 场次会逐段转码成 MP4 并删掉 TS，两个都送会重复转写。
_TRANSCRIBE_VIDEO_EXTS = (".mp4", ".mkv", ".flv")


def is_transcribable_audio(file_path: str, allow_video: bool = False) -> bool:
    """判断文件是否为可转写音频（mp3/wav/m4a 等纯音频格式）。

    allow_video=True 时也接受 MP4/MKV/FLV，供只保存视频的场次使用。
    """
    suffix = Path(file_path).suffix.lower()
    if allow_video and suffix in _TRANSCRIBE_VIDEO_EXTS:
        return True
    return suffix in _TRANSCRIBE_AUDIO_EXTS


def save_type_produces_audio(save_type: str) -> bool:
    """保存格式是否包含纯音频输出（MP3/M4A 等），用于决定是否触发转写。"""
    return any(record_format.audio_only for record_format in RecordFormat.parse_multiple(save_type))


def transcribe_media_kind(save_type: str) -> str:
    """该保存格式该用哪类文件触发转写：audio / video / ''（不转写）。

    TS|MP3 这类双输出必须走 audio：转码出来的 MP4 和 MP3 是同一段内容，
    两个都送会重复转写、重复占用 LLM 额度。
    """
    formats = RecordFormat.parse_multiple(save_type)
    if any(record_format.audio_only for record_format in formats):
        return "audio"
    if formats and all(record_format.name in ("MP4", "MKV", "FLV") for record_format in formats):
        return "video"
    return ""


def submit_transcribe(published_files: list, record_name: str, record_url: str = "",
                      allow_video: bool = False) -> None:
    """将已发布的音频文件逐个提交转写。submit 前同步创建 .transcribing 占位，
    防止 upload_baidu.sh 在转写排队时抢先上传删除音频。"""
    for published in published_files:
        if not is_transcribable_audio(published, allow_video):
            continue
        try:
            if os.path.exists(published) and os.path.getsize(published) < 500 * 1024:
                logger.info(f"音频文件过短 ({os.path.getsize(published)} 字节)，跳过转写: {published}")
                continue
        except OSError:
            pass
        placeholder = published + ".transcribing"
        if os.path.exists(placeholder):
            continue
        try:
            Path(placeholder).touch()
            transcribe_executor.submit(transcribe_and_notify, published, record_name, record_url)
        except RuntimeError as e:
            if "shutdown" in str(e).lower():
                logger.info(f"主程序退出中，跳过转写提交: {published}")
                if os.path.exists(placeholder):
                    try:
                        os.remove(placeholder)
                    except OSError:
                        pass
            else:
                logger.warning(f"提交转写任务失败 {placeholder}: {e}")
        except OSError as e:
            logger.warning(f"创建转写占位失败 {placeholder}: {e}")


def cleanup_stale_transcribe_placeholders(save_root: str) -> None:
    """启动时仅清理残留的 *.transcribing 占位文件，避免程序崩溃后对应音频被永久跳过上传。
    注意：绝不清理 *.bili_uploading，因为在等最小投稿间隔排队的视频需要靠它阻止百度云抢先上传。"""
    removed = 0
    try:
        for root, _dirs, files in os.walk(save_root):
            for name in files:
                if name.endswith(".transcribing"):
                    placeholder = os.path.join(root, name)
                    try:
                        os.remove(placeholder)
                        removed += 1
                        logger.info(f"清理残留转写占位文件: {placeholder}")
                    except OSError as e:
                        logger.warning(f"清理占位失败 {placeholder}: {e}")
    except Exception as e:
        logger.error(f"清理残留占位文件异常: {e}")
    if removed:
        logger.info(f"共清理 {removed} 个残留转写占位文件")


def clear_record_info(record_name: str, record_url: str) -> None:
    global monitoring
    recording.discard(record_name)
    if record_url in url_comments and record_url in running_list:
        running_list.remove(record_url)
        monitoring -= 1
        color_obj.print_colored(f"[{record_name}]已经从录制列表中移除\n", color_obj.YELLOW)


def direct_download_stream(source_url: str, save_path: str, record_name: str, live_url: str, platform: str,
                           stop_event: threading.Event | None = None,
                           segment_time: str | None = None) -> bool:
    working_path = get_working_output_path(save_path)
    ffmpeg_process = None
    output_file = None
    try:
        with httpx.Client(timeout=None) as client:
            headers = {}
            header_params = get_record_headers(platform, live_url)
            if header_params:
                key, value = header_params.split(":", 1)
                headers[key] = value

            with client.stream('GET', source_url, headers=headers, follow_redirects=True) as response:
                if response.status_code != 200:
                    logger.error(f"请求直播流失败，状态码: {response.status_code}")
                    return False

                if segment_time:
                    ffmpeg_process = subprocess.Popen(
                        [
                            "ffmpeg", "-y",
                            "-hide_banner", "-loglevel", "error",
                            "-f", "flv", "-i", "pipe:0",
                            "-map", "0",
                            "-c:v", "copy",
                            "-c:a", "copy",
                            "-f", "segment",
                            "-segment_time", segment_time,
                            "-segment_format", "flv",
                            "-reset_timestamps", "1",
                            working_path,
                        ],
                        stdin=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        startupinfo=get_startup_info(os_type),
                    )
                    if ffmpeg_process.stdin is None:
                        raise RuntimeError("无法打开 FFmpeg 标准输入")
                    output_stream = ffmpeg_process.stdin
                else:
                    output_file = open(working_path, 'wb')
                    output_stream = output_file

                downloaded = 0
                interrupted = False
                chunk_size = 1024 * 16
                last_publish_time = time.monotonic()

                for chunk in response.iter_bytes(chunk_size):
                    if live_url in url_comments or exit_recording or (stop_event and stop_event.is_set()):
                        color_obj.print_colored(f"[{record_name}]录制时已被注释或请求停止,下载中断", color_obj.YELLOW)
                        clear_record_info(record_name, live_url)
                        interrupted = True
                        break

                    if chunk:
                        output_stream.write(chunk)
                        downloaded += len(chunk)
                        if segment_time and time.monotonic() - last_publish_time >= 1:
                            publish_completed_segments(working_path)
                            last_publish_time = time.monotonic()

                output_stream.flush()
                if ffmpeg_process:
                    output_stream.close()
                    return_code = ffmpeg_process.wait()
                    if return_code != 0:
                        logger.error(f"FLV分段失败，FFmpeg返回码: {return_code}")
                        return False
                else:
                    os.fsync(output_file.fileno())
                    output_file.close()
                    output_file = None

                if downloaded:
                    publish_output_files(working_path)
                print()
                return not interrupted
    except Exception as e:
        logger.error(f"FLV下载错误: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
        return False
    finally:
        if output_file and not output_file.closed:
            output_file.close()
        if ffmpeg_process:
            if ffmpeg_process.stdin and not ffmpeg_process.stdin.closed:
                try:
                    ffmpeg_process.stdin.close()
                except BrokenPipeError:
                    pass
            if ffmpeg_process.poll() is None:
                ffmpeg_process.wait()


def check_subprocess(record_name: str, record_url: str, ffmpeg_command: list, save_type: str,
                     script_command: str | None = None, stop_event: threading.Event | None = None,
                     final_save_file_path: str | None = None,
                     extra_working_paths: list[str] | None = None) -> bool:
    working_file_path = ffmpeg_command[-1]
    save_file_path = final_save_file_path or working_file_path
    actual_input_url = get_ffmpeg_input_url(ffmpeg_command)
    ffmpeg_log_path = get_ffmpeg_log_path(save_file_path)
    ffmpeg_log_file = open(ffmpeg_log_path, "w", encoding="utf-8", buffering=1)
    write_ffmpeg_log_header(
        ffmpeg_log_file,
        record_name,
        ffmpeg_command,
    )
    logger.debug(f"FFmpeg输入源: {actual_input_url}")
    logger.debug(f"FFmpeg完整日志: {ffmpeg_log_path}")
    # 收播時要報本場時長，從 ffmpeg 真正開跑算起（等待開播的时间不算）
    record_started_at = time.time()
    process = subprocess.Popen(
        ffmpeg_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        startupinfo=get_startup_info(os_type),
    )
    if process.stdout is None:
        ffmpeg_log_file.close()
        raise RuntimeError("无法读取FFmpeg输出")
    ffmpeg_output_thread = threading.Thread(
        target=copy_ffmpeg_output,
        args=(process.stdout, ffmpeg_log_file),
        name=f"ffmpeg-log-{Path(save_file_path).stem}",
        daemon=True,
    )
    ffmpeg_output_thread.start()
    should_convert_to_mp4 = converts_to_mp4 and save_type in {"TS", "FLV"}
    # 该 URL 登记了"转MD"时的触发依据：双输出取 mp3，只存视频的场次取 mp4
    transcribe_kind = transcribe_media_kind(save_type) if record_url in transcribe_urls else ""
    should_transcribe = bool(transcribe_kind)
    transcribe_allow_video = transcribe_kind == "video"

    subs_file_path = save_file_path.rsplit('.', maxsplit=1)[0]
    subs_thread_name = f'subs_{Path(subs_file_path).name}'
    if create_time_file and not split_video_by_time and not RecordFormat.parse(save_type).audio_only:
        create_var[subs_thread_name] = threading.Thread(
            target=generate_subtitles, args=(record_name, subs_file_path)
        )
        create_var[subs_thread_name].daemon = True
        create_var[subs_thread_name].start()

    stop_requested = False
    # 登記為「錄製中場次」，讓佇列在空檔時可以提前上傳已完成的分段
    live_key = None
    if (not should_convert_to_mp4 and record_url in bili_upload_urls
            and bili_upload_enabled and bili_upload_mode == "整场多P投稿"):
        live_key = str(Path(working_file_path).parent)
        with live_sessions_lock:
            live_sessions[live_key] = {"record_name": record_name, "record_url": record_url}
    try:
        while process.poll() is None:
            if not should_convert_to_mp4:
                completed_segments = publish_completed_segments(working_file_path)
                for extra_working in (extra_working_paths or []):
                    completed_segments.extend(publish_completed_segments(extra_working))
                if record_url in bili_upload_urls and bili_upload_enabled:
                    hold_videos_for_bili(completed_segments)
                # 逐段转码压缩：先把佔位建好，轉碼成功後換成 MP4 並刪掉 TS
                if should_live_transcode(record_name):
                    submit_live_transcode(completed_segments, record_name, record_url)
                if should_transcribe:
                    submit_transcribe(completed_segments, record_name, record_url,
                                      allow_video=transcribe_allow_video)
            if record_url in url_comments or exit_recording or (stop_event and stop_event.is_set()):
                color_obj.print_colored(f"[{record_name}]录制时已被注释,本条线程将会退出", color_obj.YELLOW)
                clear_record_info(record_name, record_url)
                # process.terminate()
                if os.name == 'nt':
                    if process.stdin:
                        process.stdin.write(b'q')
                        process.stdin.close()
                else:
                    process.send_signal(signal.SIGINT)
                process.wait()
                stop_requested = True
                break
            time.sleep(1)
    finally:
        if live_key:
            with live_sessions_lock:
                live_sessions.pop(live_key, None)
            live_batch_backoff.pop(live_key, None)

    return_code = process.returncode
    ffmpeg_output_thread.join(timeout=5)
    ffmpeg_log_file.write(
        f"\nreturn_code: {describe_return_code(return_code)}\n"
    )
    ffmpeg_log_file.close()
    stop_time = time.strftime('%Y-%m-%d %H:%M:%S')
    if return_code == 0 or stop_requested:
        published_files = []
        if should_convert_to_mp4:
            conversion_futures = []
            for source_path in get_working_output_files(working_file_path):
                source_final_path = source_path.with_suffix("")
                target_path = source_final_path.with_suffix(".mp4")
                conversion_futures.append(
                    (
                        target_path,
                        postprocess_executor.submit(
                            converts_mp4,
                            str(source_path),
                            True,
                            str(target_path),
                        ),
                    )
                )
            for target_path, future in conversion_futures:
                future.result()
                if target_path.exists():
                    published_files.append(str(target_path))
        else:
            published_files = publish_output_files(working_file_path)
            for extra_working in (extra_working_paths or []):
                published_files.extend(publish_output_files(extra_working))
        script_output_path = save_file_path
        script_save_type = "MP4" if should_convert_to_mp4 else save_type
        if published_files:
            script_output_path = (
                published_files[0]
                if len(published_files) == 1
                else os.path.dirname(published_files[0])
            )
        status_text = "录制已安全停止" if stop_requested else "直播录制完成"
        print(f"\n{record_name} {stop_time} {status_text}\n")
        # 收播摘要進「一句」群：一眼看到幾點開播、播了多久
        duration_sec = max(0, time.time() - record_started_at)
        if duration_sec >= 60:
            start_hm = datetime.datetime.fromtimestamp(record_started_at).strftime("%H:%M")
            brief.push(
                "直播", _resolve_streamer_type(record_name)[0],
                # 這是「開始錄製」時間，不是主播真正開播時間（監測可能晚到），
                # 措辭不要寫成開播，免得看起來像主播很晚才開
                f"{status_text}，{start_hm} 开始录制，共 "
                f"{brief.format_duration(duration_sec)}，{len(published_files)} 段",
            )
        if record_url in bili_upload_urls and bili_upload_enabled:
            hold_videos_for_bili(published_files)
            if bili_upload_mode == "整场多P投稿":
                try:
                    bili_upload_executor.submit(
                        process_session_multi_p_upload,
                        save_file_path,
                        record_name,
                        record_url
                    )
                except RuntimeError as e:
                    if "shutdown" in str(e).lower():
                        logger.info(f"主程序退出中，跳过整场多P投稿: {save_file_path}")
                    else:
                        raise
        # 转写触发：录制结束时最后一段(.part)发布后统一提交转写
        if should_transcribe:
            submit_transcribe(published_files, record_name, record_url,
                              allow_video=transcribe_allow_video)
# 原自带是否执行脚本命令
        if script_command:
            logger.debug("开始执行脚本命令!")
            if "python" in script_command:
                params = [
                    f'--record_name "{record_name}"',
                    f'--save_file_path "{script_output_path}"',
                    f'--save_type {script_save_type}',
                    f'--split_video_by_time {split_video_by_time}',
                    f'--converts_to_mp4 {converts_to_mp4}',
                ]
            else:
                params = [
                    f'"{record_name.split(" ", maxsplit=1)[-1]}"',
                    f'"{script_output_path}"',
                    script_save_type,
                    f'split_video_by_time:{split_video_by_time}',
                    f'converts_to_mp4:{converts_to_mp4}'
                ]
            script_command = script_command.strip() + ' ' + ' '.join(params)
            run_script(script_command)
            logger.debug("脚本命令执行结束!")

    else:
        return_code_text = describe_return_code(return_code)
        logger.error(
            f"{record_name} FFmpeg录制失败，返回码: {return_code_text}，"
            f"完整日志: {ffmpeg_log_path}"
        )
        color_obj.print_colored(
            f"\n{record_name} {stop_time} 直播录制出错,"
            f"返回码: {return_code_text}\n完整日志: {ffmpeg_log_path}\n",
            color_obj.RED,
        )

    recording.discard(record_name)
    return stop_requested


def run_recording_subprocess(record_name: str, record_url: str, ffmpeg_command: list, save_type: str,
                             script_command: str | None, stop_event: threading.Event | None,
                             extra_output_paths: list[str] | None = None) -> bool:
    final_save_file_path = ffmpeg_command[-1]
    ffmpeg_command[-1] = get_working_output_path(final_save_file_path)
    # 额外输出路径(双输出场景)也需替换为 .part 临时文件,录制结束后由 check_subprocess 统一 publish
    extra_working_paths: list[str] = []
    for extra in (extra_output_paths or []):
        working_extra = get_working_output_path(extra)
        for i, arg in enumerate(ffmpeg_command):
            if arg == extra:
                ffmpeg_command[i] = working_extra
                break
        extra_working_paths.append(working_extra)
    return check_subprocess(
        record_name,
        record_url,
        ffmpeg_command,
        save_type,
        script_command,
        stop_event=stop_event,
        final_save_file_path=final_save_file_path,
        extra_working_paths=extra_working_paths or None,
    )


def clean_name(input_text):
    cleaned_name = re.sub(rstr, "_", input_text.strip()).strip('_')
    cleaned_name = cleaned_name.replace("（", "(").replace("）", ")")
    if clean_emoji:
        cleaned_name = utils.remove_emojis(cleaned_name, '_').strip('_')
    return cleaned_name or '空白昵称'


def get_quality_code(qn):
    QUALITY_MAPPING = {
        "原画": "OD",
        "蓝光": "BD",
        "超清": "UHD",
        "高清": "HD",
        "标清": "SD",
        "流畅": "LD"
    }
    return QUALITY_MAPPING.get(qn)


def normalize_video_save_type(save_type):
    """标准化录制格式字段,支持 | 分隔的多格式。

    单格式时退化为原行为(返回 "TS"/"MP3" 等);
    多格式时返回 "TS|MP3" 形式的字符串;空值或全部无效返回空串。
    """
    if not save_type:
        return ""
    parts: list[str] = []
    for s in save_type.split("|"):
        n = RecordFormat.normalize_optional(s)
        if n and n not in parts:
            parts.append(n)
    return "|".join(parts)


def contains_url(string):
    pattern = r"(https?://)?(www\.)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?"
    return re.search(pattern, string) is not None


def parse_url_config_line(line, default_quality):
    if ',' in line:
        split_line = next(csv.reader([line], skipinitialspace=True))
    elif '，' in line:
        split_line = [i.strip() for i in line.split('，')]
    else:
        split_line = [line, '']

    split_line = [i.strip() for i in split_line]
    extra_flags = []

    if len(split_line) == 1:
        url = split_line[0]
        quality, name, save_type = default_quality, '', ''
    elif len(split_line) == 2:
        if contains_url(split_line[0]):
            quality = default_quality
            url = split_line[0]
            if normalize_video_save_type(split_line[1]):
                name, save_type = '', split_line[1]
            else:
                name, save_type = split_line[1], ''
        else:
            quality, url = split_line
            name, save_type = '', ''
    else:
        if contains_url(split_line[0]):
            quality = default_quality
            url, name, save_type = split_line[0], split_line[1], split_line[2]
            extra_flags = split_line[3:]
        else:
            quality, url, name = split_line[:3]
            save_type = split_line[3] if len(split_line) > 3 else ''
            extra_flags = split_line[4:]

    normalized_save_type = normalize_video_save_type(save_type)
    if save_type and not normalized_save_type:
        logger.warning(f"URL配置中的录制格式无效，将使用全局默认值: {save_type}")
    return quality, url, name, normalized_save_type, extra_flags


def get_record_headers(platform, live_url):
    live_domain = '/'.join(live_url.split('/')[0:3])
    record_headers = {
        'PandaTV': 'origin:https://www.pandalive.co.kr',
        'WinkTV': 'origin:https://www.winktv.co.kr',
        'PopkonTV': 'origin:https://www.popkontv.com',
        'FlexTV': 'origin:https://www.flextv.co.kr',
        '千度热播': 'referer:https://qiandurebo.com',
        '17Live': 'referer:https://17.live/en/live/6302408',
        '浪Live': 'referer:https://www.lang.live',
        'shopee': f'origin:{live_domain}',
        'Blued直播': 'referer:https://app.blued.cn'
    }
    return record_headers.get(platform)


def start_record(url_data: tuple, count_variable: int = -1,
                 stop_event: threading.Event | None = None) -> None:
    global error_count
    stop_event = stop_event or threading.Event()

    while not stop_event.is_set():
        try:
            record_finished = False
            run_once = False
            start_pushed = False
            new_record_url = ''
            count_time = time.time()
            retry = 0
            record_quality_zh, record_url, anchor_name = url_data[:3]
            configured_anchor_name = anchor_name
            url_video_save_type = url_data[3] if len(url_data) > 3 else ''
            config_line = url_data[4] if len(url_data) > 4 else record_url
            record_quality = get_quality_code(record_quality_zh)
            proxy_address = proxy_addr
            platform = '未知平台'
            live_domain = '/'.join(record_url.split('/')[0:3])

            if proxy_addr:
                proxy_address = None
                for platform in enable_proxy_platform_list:
                    if platform and platform.strip() in record_url:
                        proxy_address = proxy_addr
                        break

            if not proxy_address:
                if extra_enable_proxy_platform_list:
                    for pt in extra_enable_proxy_platform_list:
                        if pt and pt.strip() in record_url:
                            proxy_address = proxy_addr_bak or None

            # print(f'\r代理地址:{proxy_address}')
            # print(f'\r全局代理:{global_proxy}')
            while not stop_event.is_set():
                try:
                    port_info = []
                    if record_url.find("douyin.com/") > -1:
                        platform = '抖音直播'
                        with semaphore:
                            if 'v.douyin.com' not in record_url and '/user/' not in record_url:
                                json_data = asyncio.run(spider.get_douyin_web_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=dy_cookie))
                            else:
                                json_data = asyncio.run(spider.get_douyin_app_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=dy_cookie))
                            port_info = asyncio.run(
                                stream.get_douyin_stream_url(json_data, record_quality, proxy_address))

                    elif record_url.find("https://www.tiktok.com/") > -1:
                        platform = 'TikTok直播'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_tiktok_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=tiktok_cookie))
                                port_info = asyncio.run(
                                    stream.get_tiktok_stream_url(json_data, record_quality, proxy_address))
                            else:
                                logger.error("错误信息: 网络异常，请检查网络是否能正常访问TikTok平台")

                    elif record_url.find("https://live.kuaishou.com/") > -1:
                        platform = '快手直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_kuaishou_stream_data(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=ks_cookie))
                            port_info = asyncio.run(stream.get_kuaishou_stream_url(json_data, record_quality))

                    elif record_url.find("https://www.huya.com/") > -1:
                        platform = '虎牙直播'
                        with semaphore:
                            if record_quality not in ['OD', 'BD', 'UHD']:
                                json_data = asyncio.run(spider.get_huya_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=hy_cookie))
                                port_info = asyncio.run(stream.get_huya_stream_url(json_data, record_quality))
                            else:
                                port_info = asyncio.run(spider.get_huya_app_stream_url(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=hy_cookie
                                ))

                    elif record_url.find("https://www.douyu.com/") > -1:
                        platform = '斗鱼直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_douyu_info_data(
                                url=record_url, proxy_addr=proxy_address, cookies=douyu_cookie))
                            port_info = asyncio.run(stream.get_douyu_stream_url(
                                json_data, video_quality=record_quality, cookies=douyu_cookie, proxy_addr=proxy_address
                            ))

                    elif record_url.find("https://www.yy.com/") > -1:
                        platform = 'YY直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_yy_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=yy_cookie))
                            port_info = asyncio.run(stream.get_yy_stream_url(json_data))

                    elif record_url.find("https://live.bilibili.com/") > -1:
                        platform = 'B站直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_bilibili_room_info(
                                url=record_url, proxy_addr=proxy_address, cookies=bili_cookie))
                            port_info = asyncio.run(stream.get_bilibili_stream_url(
                                json_data, video_quality=record_quality, cookies=bili_cookie, proxy_addr=proxy_address))

                    elif record_url.find("http://xhslink.com/") > -1 or \
                            record_url.find("https://www.xiaohongshu.com/") > -1:
                        platform = '小红书直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_xhs_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=xhs_cookie))
                            retry += 1

                    elif record_url.find("www.bigo.tv/") > -1 or record_url.find("slink.bigovideo.tv/") > -1:
                        platform = 'Bigo直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_bigo_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=bigo_cookie))

                    elif record_url.find("https://app.blued.cn/") > -1:
                        platform = 'Blued直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_blued_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=blued_cookie))

                    elif record_url.find("sooplive.co.kr/") > -1 or record_url.find("sooplive.com/") > -1:
                        platform = 'SOOP'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_sooplive_stream_data(
                                    url=record_url, proxy_addr=proxy_address,
                                    cookies=sooplive_cookie,
                                    username=sooplive_username,
                                    password=sooplive_password
                                ))
                                if json_data and json_data.get('new_cookies'):
                                    utils.update_config(
                                        config_file, 'Cookie', 'sooplive_cookie', json_data['new_cookies']
                                    )
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问SOOP平台")

                    elif record_url.find("cc.163.com/") > -1:
                        platform = '网易CC直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_netease_stream_data(
                                url=record_url, cookies=netease_cookie))
                            port_info = asyncio.run(stream.get_netease_stream_url(json_data, record_quality))

                    elif record_url.find("qiandurebo.com/") > -1:
                        platform = '千度热播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_qiandurebo_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=qiandurebo_cookie))

                    elif record_url.find("www.pandalive.co.kr/") > -1:
                        platform = 'PandaTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_pandatv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=pandatv_cookie
                                ))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问PandaTV直播平台")

                    elif record_url.find("fm.missevan.com/") > -1:
                        platform = '猫耳FM直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_maoerfm_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=maoerfm_cookie))

                    elif record_url.find("www.winktv.co.kr/") > -1:
                        platform = 'WinkTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_winktv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=winktv_cookie))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问WinkTV直播平台")

                    elif record_url.find("www.flextv.co.kr/") > -1 or record_url.find("www.ttinglive.com/") > -1:
                        platform = 'FlexTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_flextv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=flextv_cookie,
                                    username=flextv_username,
                                    password=flextv_password
                                ))
                                if json_data and json_data.get('new_cookies'):
                                    utils.update_config(
                                        config_file, 'Cookie', 'flextv_cookie', json_data['new_cookies']
                                    )
                                if 'play_url_list' in json_data:
                                    port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                                else:
                                    port_info = json_data
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问FlexTV直播平台")

                    elif record_url.find("look.163.com/") > -1:
                        platform = 'Look直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_looklive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=look_cookie
                            ))

                    elif record_url.find("www.popkontv.com/") > -1:
                        platform = 'PopkonTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                port_info = asyncio.run(spider.get_popkontv_stream_url(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    access_token=popkontv_access_token,
                                    username=popkontv_username,
                                    password=popkontv_password,
                                    partner_code=popkontv_partner_code
                                ))
                                if port_info and port_info.get('new_token'):
                                    utils.update_config(
                                        file_path=config_file, section='Authorization', key='popkontv_token',
                                        new_value=port_info['new_token']
                                    )

                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问PopkonTV直播平台")

                    elif record_url.find("twitcasting.tv/") > -1:
                        platform = 'TwitCasting'
                        with semaphore:
                            json_data = asyncio.run(spider.get_twitcasting_stream_url(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=twitcasting_cookie,
                                account_type=twitcasting_account_type,
                                username=twitcasting_username,
                                password=twitcasting_password
                            ))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=False))

                            if port_info and port_info.get('new_cookies'):
                                utils.update_config(
                                    file_path=config_file, section='Cookie', key='twitcasting_cookie',
                                    new_value=port_info['new_cookies']
                                )

                    elif record_url.find("live.baidu.com/") > -1:
                        platform = '百度直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_baidu_stream_data(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=baidu_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality))

                    elif record_url.find("weibo.com/") > -1:
                        platform = '微博直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_weibo_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=weibo_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality, hls_extra_key='m3u8_url'))

                    elif record_url.find("kugou.com/") > -1:
                        platform = '酷狗直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_kugou_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=kugou_cookie))

                    elif record_url.find("www.twitch.tv/") > -1:
                        platform = 'TwitchTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_twitchtv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=twitch_cookie
                                ))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问TwitchTV直播平台")

                    elif record_url.find("www.liveme.com/") > -1:
                        if global_proxy or proxy_address:
                            platform = 'LiveMe'
                            with semaphore:
                                port_info = asyncio.run(spider.get_liveme_stream_url(
                                    url=record_url, proxy_addr=proxy_address, cookies=liveme_cookie))
                        else:
                            logger.error("错误信息: 网络异常，请检查本网络是否能正常访问LiveMe直播平台")

                    elif record_url.find("www.huajiao.com/") > -1:
                        platform = '花椒直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_huajiao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=huajiao_cookie))

                    elif record_url.find("7u66.com/") > -1:
                        platform = '流星直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_liuxing_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=liuxing_cookie))

                    elif record_url.find("showroom-live.com/") > -1:
                        platform = 'ShowRoom'
                        with semaphore:
                            json_data = asyncio.run(spider.get_showroom_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=showroom_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("live.acfun.cn/") > -1 or record_url.find("m.acfun.cn/") > -1:
                        platform = 'Acfun'
                        with semaphore:
                            json_data = asyncio.run(spider.get_acfun_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=acfun_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality, url_type='flv', flv_extra_key='url'))

                    elif record_url.find("live.tlclw.com/") > -1:
                        platform = '畅聊直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_changliao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=changliao_cookie))

                    elif record_url.find("ybw1666.com/") > -1:
                        platform = '音播直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_yinbo_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yinbo_cookie))

                    elif record_url.find("www.inke.cn/") > -1:
                        platform = '映客直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_yingke_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yingke_cookie))

                    elif record_url.find("www.zhihu.com/") > -1:
                        platform = '知乎直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_zhihu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=zhihu_cookie))

                    elif record_url.find("chzzk.naver.com/") > -1:
                        platform = 'CHZZK'
                        with semaphore:
                            json_data = asyncio.run(spider.get_chzzk_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=chzzk_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("www.haixiutv.com/") > -1:
                        platform = '嗨秀直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_haixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=haixiu_cookie))

                    elif record_url.find("vvxqiu.com/") > -1:
                        platform = 'VV星球'
                        with semaphore:
                            port_info = asyncio.run(spider.get_vvxqiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=vvxqiu_cookie))

                    elif record_url.find("17.live/") > -1:
                        platform = '17Live'
                        with semaphore:
                            port_info = asyncio.run(spider.get_17live_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yiqilive_cookie))

                    elif record_url.find("www.lang.live/") > -1:
                        platform = '浪Live'
                        with semaphore:
                            port_info = asyncio.run(spider.get_langlive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=langlive_cookie))

                    elif record_url.find("m.pp.weimipopo.com/") > -1:
                        platform = '漂漂直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_pplive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=pplive_cookie))

                    elif record_url.find(".6.cn/") > -1:
                        platform = '六间房直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_6room_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=six_room_cookie))

                    elif record_url.find("lehaitv.com/") > -1:
                        platform = '乐嗨直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_haixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=lehaitv_cookie))

                    elif record_url.find("h.catshow168.com/") > -1:
                        platform = '花猫直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_pplive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=huamao_cookie))

                    elif record_url.find("live.shopee") > -1 or record_url.find("shp.ee/") > -1:
                        platform = 'shopee'
                        with semaphore:
                            port_info = asyncio.run(spider.get_shopee_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=shopee_cookie))
                            if port_info.get('uid'):
                                new_record_url = record_url.split('?')[0] + '?' + str(port_info['uid'])

                    elif record_url.find("www.youtube.com/") > -1 or record_url.find("youtu.be/") > -1:
                        platform = 'Youtube'
                        with semaphore:
                            json_data = asyncio.run(spider.get_youtube_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=youtube_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("tb.cn") > -1:
                        platform = '淘宝直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_taobao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=taobao_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality,
                                url_type='all', hls_extra_key='hlsUrl', flv_extra_key='flvUrl'
                            ))

                    elif record_url.find("3.cn") > -1 or record_url.find("m.jd.com") > -1:
                        platform = '京东直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_jd_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=jd_cookie))

                    elif record_url.find("faceit.com/") > -1:
                        platform = 'faceit'
                        with semaphore:
                            if global_proxy or proxy_address:
                                with semaphore:
                                    json_data = asyncio.run(spider.get_faceit_stream_data(
                                        url=record_url, proxy_addr=proxy_address, cookies=faceit_cookie))
                                    port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问faceit直播平台")

                    elif record_url.find("www.miguvideo.com") > -1 or record_url.find("m.miguvideo.com") > -1:
                        platform = '咪咕直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_migu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=migu_cookie))

                    elif record_url.find("show.lailianjie.com") > -1:
                        platform = '连接直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_lianjie_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=lianjie_cookie))

                    elif record_url.find("www.imkktv.com") > -1:
                        platform = '来秀直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_laixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=laixiu_cookie))

                    elif record_url.find("www.picarto.tv") > -1:
                        platform = 'Picarto'
                        with semaphore:
                            port_info = asyncio.run(spider.get_picarto_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=picarto_cookie))

                    elif record_url.find(".m3u8") > -1 or record_url.find(".flv") > -1:
                        platform = '自定义录制直播'
                        port_info = {
                            "anchor_name": platform + '_' + str(uuid.uuid4())[:8],
                            "is_live": True,
                            "record_url": record_url,
                        }
                        if '.flv' in record_url:
                            port_info['flv_url'] = record_url
                        else:
                            port_info['m3u8_url'] = record_url

                    else:
                        logger.error(f'{record_url} {platform}直播地址')
                        return

                    if anchor_name:
                        if '主播:' in anchor_name:
                            anchor_split: list = anchor_name.split('主播:')
                            if len(anchor_split) > 1 and anchor_split[1].strip():
                                anchor_name = anchor_split[1].strip()
                            else:
                                anchor_name = port_info.get("anchor_name", '')
                    else:
                        anchor_name = port_info.get("anchor_name", '')

                    if not port_info.get("anchor_name", ''):
                        print(f'序号{count_variable} 网址内容获取失败,进行重试中...获取失败的地址是:{url_data}')
                        with max_request_lock:
                            error_count += 1
                            error_window.append(1)
                    else:
                        anchor_name = clean_name(anchor_name)
                        record_name = f'序号{count_variable} {anchor_name}'

                        if record_url in url_comments:
                            print(f"[{anchor_name}]已被注释,本条线程将会退出")
                            clear_record_info(record_name, record_url)
                            return

                        if not configured_anchor_name and run_once is False:
                            save_type_suffix = f',{url_video_save_type}' if url_video_save_type else ''
                            if new_record_url:
                                need_update_line_list.append(
                                    f'{config_line}{_CONFIG_UPDATE_SEP}{new_record_url},主播: {anchor_name.strip()}{save_type_suffix}')
                                not_record_list.append(new_record_url)
                            else:
                                need_update_line_list.append(
                                    f'{config_line}{_CONFIG_UPDATE_SEP}{record_url},主播: {anchor_name.strip()}{save_type_suffix}')
                            run_once = True

                        push_at = datetime.datetime.today().strftime('%Y-%m-%d %H:%M:%S')
                        if port_info['is_live'] is False:
                            print(f"\r{record_name} 等待直播... ")

                            if start_pushed:
                                if over_show_push:
                                    push_content = "直播间状态更新：[直播间名称] 直播已结束！时间：[时间]"
                                    if over_push_message_text:
                                        push_content = over_push_message_text

                                    push_content = (push_content.replace('[直播间名称]', record_name).
                                                    replace('[时间]', push_at))
                                    threading.Thread(
                                        target=push_message,
                                        args=(record_name, record_url, push_content.replace(r'\n', '\n')),
                                        daemon=True
                                    ).start()
                                start_pushed = False
                                batch_end_times[record_name] = datetime.datetime.now()

                        else:
                            content = f"\r{record_name} 正在直播中..."
                            print(content)

                            if live_status_push and not start_pushed:
                                if begin_show_push:
                                    push_content = "直播间状态更新：[直播间名称] 正在直播中，时间：[时间]"
                                    if begin_push_message_text:
                                        push_content = begin_push_message_text

                                    push_content = (push_content.replace('[直播间名称]', record_name).
                                                    replace('[时间]', push_at))
                                    threading.Thread(
                                        target=push_message,
                                        args=(record_name, record_url, push_content.replace(r'\n', '\n')),
                                        daemon=True
                                    ).start()
                                start_pushed = True

                            if disable_record:
                                time.sleep(push_check_seconds)
                                continue

                            requested_save_type = url_video_save_type or video_save_type
                            record_formats = RecordFormat.parse_multiple(
                                requested_save_type,
                                video_save_type,
                            )
                            format_names = {record_format.name for record_format in record_formats}
                            prefer_hls = formats_prefer_hls(record_formats)
                            real_url = select_source_url(
                                record_url,
                                port_info,
                                prefer_hls=prefer_hls,
                            )
                            if prefer_hls and real_url == port_info.get("m3u8_url"):
                                logger.debug(
                                    f"{platform}使用HLS源录制"
                                    f"{'|'.join(record_format.name for record_format in record_formats)}，"
                                    "避免FLV输入兼容性问题"
                                )
                            full_path = f'{default_path}/{platform}'
                            if real_url:
                                now = datetime.datetime.today().strftime("%Y-%m-%d_%H-%M-%S")
                                live_title = port_info.get('title')
                                title_in_name = ''
                                if live_title:
                                    live_title = clean_name(live_title)
                                    title_in_name = live_title + '_' if filename_by_title else ''

                                try:
                                    if len(video_save_path) > 0:
                                        if not video_save_path.endswith(('/', '\\')):
                                            full_path = f'{video_save_path}/{platform}'
                                        else:
                                            full_path = f'{video_save_path}{platform}'

                                    full_path = full_path.replace("\\", '/')
                                    if folder_by_author:
                                        full_path = f'{full_path}/{anchor_name}'

                                    now_dt = datetime.datetime.now()
                                    last_end = batch_end_times.pop(record_name, None)
                                    if last_end and (now_dt - last_end).total_seconds() >= 1800:
                                        batch_start_times[record_name] = now_dt.strftime("%Y-%m-%d_%H-%M")
                                    elif record_name not in batch_start_times:
                                        batch_start_times[record_name] = now_dt.strftime("%Y-%m-%d_%H-%M")
                                    batch_time = batch_start_times[record_name]
                                    full_path = f'{full_path}/{batch_time}'

                                    if folder_by_time:
                                        full_path = f'{full_path}/{now[:10]}'
                                    if folder_by_title and port_info.get('title'):
                                        if folder_by_time:
                                            full_path = f'{full_path}/{live_title}_{anchor_name}'
                                        else:
                                            full_path = f'{full_path}/{now[:10]}_{live_title}'
                                    if not os.path.exists(full_path):
                                        os.makedirs(full_path)
                                except Exception as e:
                                    logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")

                                if platform != '自定义录制直播':
                                    if enable_https_recording and real_url.startswith("http://"):
                                        real_url = real_url.replace("http://", "https://")

                                    http_record_list = ['shopee', "migu"]
                                    if platform in http_record_list:
                                        real_url = real_url.replace("https://", "http://")

                                user_agent = ("Mozilla/5.0 (Linux; Android 11; SAMSUNG SM-G973U) AppleWebKit/537.36 ("
                                              "KHTML, like Gecko) SamsungBrowser/14.2 Chrome/87.0.4280.141 Mobile "
                                              "Safari/537.36")

                                rw_timeout = "15000000"
                                analyzeduration = "20000000"
                                probesize = "10000000"
                                bufsize = "8000k"
                                max_muxing_queue_size = "1024"
                                for pt_host in overseas_platform_host:
                                    if pt_host in record_url:
                                        rw_timeout = "50000000"
                                        analyzeduration = "40000000"
                                        probesize = "20000000"
                                        bufsize = "15000k"
                                        max_muxing_queue_size = "2048"
                                        break

                                ffmpeg_command = [
                                    'ffmpeg', "-y",
                                    "-rw_timeout", rw_timeout,
                                    "-loglevel", "verbose",
                                    "-hide_banner",
                                    "-user_agent", user_agent,
                                    "-protocol_whitelist", "rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy",
                                    "-thread_queue_size", "1024",
                                    "-analyzeduration", analyzeduration,
                                    "-probesize", probesize,
                                    "-fflags", "+discardcorrupt",
                                    "-reconnect", "1",
                                    "-reconnect_streamed", "1",
                                    "-reconnect_delay_max", "60",
                                    "-re", "-i", real_url,
                                    "-bufsize", bufsize,
                                    "-sn", "-dn",
                                    "-max_muxing_queue_size", max_muxing_queue_size,
                                    "-avoid_negative_ts", "1"
                                ]

                                headers = get_record_headers(platform, record_url)
                                if headers:
                                    ffmpeg_command.insert(11, "-headers")
                                    ffmpeg_command.insert(12, headers)

                                if proxy_address:
                                    ffmpeg_command.insert(1, "-http_proxy")
                                    ffmpeg_command.insert(2, proxy_address)

                                recording.add(record_name)
                                start_record_time = datetime.datetime.now()
                                recording_time_list[record_name] = [start_record_time, record_quality_zh]
                                rec_info = f"\r{anchor_name} 准备开始录制视频: {full_path}"
                                if show_url:
                                    re_plat = ('WinkTV', 'PandaTV', 'ShowRoom', 'CHZZK', 'Youtube')
                                    if platform in re_plat:
                                        logger.info(
                                            f"{platform} | {anchor_name} | 直播源地址: {port_info.get('m3u8_url')}")
                                    else:
                                        logger.info(
                                            f"{platform} | {anchor_name} | 直播源地址: {real_url}")

                                only_flv_record = False
                                only_flv_platform_list = ['shopee', '花椒直播']
                                if platform in only_flv_platform_list:
                                    logger.debug(f"提示: {platform} 将强制使用FLV格式录制")
                                    only_flv_record = True

                                only_audio_record = False
                                only_audio_platform_list = ['猫耳FM直播', 'Look直播']
                                if platform in only_audio_platform_list:
                                    only_audio_record = True

                                # 复用直播源选择前的解析结果；目前仅支持 {TS, MP3} 组合为双输出
                                is_ts_mp3_dual = format_names == {"TS", "MP3"}
                                record_format = record_formats[0]

                                # 平台回退(A 方案):强制走平台原生格式,忽略 TS+MP3 配置
                                if only_audio_record:
                                    if is_ts_mp3_dual or not record_format.audio_only:
                                        requested_label = (
                                            "|".join(format_names)
                                            if is_ts_mp3_dual
                                            else record_format.name
                                        )
                                        logger.warning(
                                            f"{platform}仅支持音频录制，已将请求格式"
                                            f"{requested_label}回退为M4A"
                                        )
                                        record_format = RecordFormat.parse("M4A")
                                    is_ts_mp3_dual = False

                                if (is_flv_preferred_platform(record_url)
                                        and port_info.get('flv_url')
                                        and not record_format.audio_only):
                                    codec = utils.get_query_params(port_info['flv_url'], "codec")
                                    if codec and codec[0] == 'h265':
                                        logger.warning(
                                            "FLV is not supported for h265 codec, use TS format instead"
                                        )
                                        is_ts_mp3_dual = False
                                        record_format = RecordFormat.parse("TS")

                                record_save_type = (
                                    "TS|MP3" if is_ts_mp3_dual else record_format.name
                                )
                                recording_time_list[record_name] = [
                                    start_record_time,
                                    record_quality_zh,
                                    record_save_type,
                                ]

                                if record_format.audio_only and not is_ts_mp3_dual:
                                    try:
                                        extension = record_format.extension
                                        base_name, seg_start = resolve_record_series(
                                            record_name, full_path, anchor_name, title_in_name,
                                            reuse=split_video_by_time,
                                        )
                                        name_format = "_%03d" if split_video_by_time else ""
                                        save_file_path = f"{full_path}/{base_name}{name_format}.{extension}"
                                        resume_opt = segment_start_number_opt(seg_start)

                                        if split_video_by_time:
                                            print(f'\r{anchor_name} 准备开始录制音频: {save_file_path}')

                                            if record_format.name == "MP3":
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "libmp3lame",
                                                    "-b:a", audio_bitrate,
                                                    "-f", "segment",
                                                    "-segment_time", split_time,
                                                    "-segment_format", "mp3",
                                                    "-reset_timestamps", "1",
                                                ] + resume_opt + [
                                                    save_file_path,
                                                ]
                                            else:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "aac",
                                                    "-bsf:a", "aac_adtstoasc",
                                                    "-b:a", audio_bitrate,
                                                    "-f", "segment",
                                                    "-segment_time", split_time,
                                                    "-segment_format", "mp4",
                                                    "-segment_format_options",
                                                    "movflags=+frag_keyframe+empty_moov",
                                                    "-reset_timestamps", "1",
                                                ] + resume_opt + [
                                                    save_file_path,
                                                ]

                                        else:
                                            if record_format.name == "MP3":
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "libmp3lame",
                                                    "-b:a", audio_bitrate,
                                                    "-f", "mp3",
                                                    save_file_path,
                                                ]

                                            else:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "aac",
                                                    "-bsf:a", "aac_adtstoasc",
                                                    "-b:a", audio_bitrate,
                                                    "-movflags", "+faststart",
                                                    "-f", "mp4",
                                                    save_file_path,
                                                ]

                                        ffmpeg_command.extend(command)
                                        comment_end = run_recording_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script,
                                            stop_event,
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                    record_finished = True

                                if is_ts_mp3_dual and not only_flv_record:
                                    # TS + MP3 单进程双输出:源只拉一次,TS 流拷贝,MP3 重编码音频
                                    base_name, seg_start = resolve_record_series(
                                        record_name, full_path, anchor_name, title_in_name,
                                        reuse=split_video_by_time,
                                    )
                                    if split_video_by_time:
                                        ts_path = f"{full_path}/{base_name}_%03d.ts"
                                        mp3_path = f"{full_path}/{base_name}_%03d.mp3"
                                        resume_opt = segment_start_number_opt(seg_start)
                                        ts_seg_opt = [
                                            "-f", "segment",
                                            "-segment_time", split_time,
                                            "-segment_format", "mpegts",
                                            "-reset_timestamps", "1",
                                        ] + resume_opt
                                        mp3_seg_opt = [
                                            "-f", "segment",
                                            "-segment_time", split_time,
                                            "-segment_format", "mp3",
                                            "-reset_timestamps", "1",
                                        ] + resume_opt
                                    else:
                                        ts_path = f"{full_path}/{base_name}.ts"
                                        mp3_path = f"{full_path}/{base_name}.mp3"
                                        ts_seg_opt = ["-f", "mpegts"]
                                        mp3_seg_opt = ["-f", "mp3"]

                                    print(f'{rec_info}/{base_name}.ts + {base_name}.mp3')
                                    # mp3 在前(额外输出),ts 在后(主输出,作为命令最后一个参数)
                                    command = (
                                        ["-map", "0:a",
                                         "-c:a", "libmp3lame",
                                         "-b:a", audio_bitrate]
                                        + mp3_seg_opt + [mp3_path]
                                        + ["-map", "0",
                                           "-c:v", "copy",
                                           "-c:a", "copy"]
                                        + ts_seg_opt + [ts_path]
                                    )
                                    ffmpeg_command.extend(command)
                                    try:
                                        comment_end = run_recording_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script,
                                            stop_event,
                                            extra_output_paths=[mp3_path],
                                        )
                                        if comment_end:
                                            return
                                    except subprocess.CalledProcessError as e:
                                        logger.error(
                                            f"错误信息: {e} 发生错误的行数: "
                                            f"{e.__traceback__.tb_lineno}"
                                        )
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)
                                    record_finished = True

                                elif only_flv_record:
                                    logger.info(f"Use Direct Downloader to Download FLV Stream: {record_url}")
                                    segment_suffix = "_%03d" if split_video_by_time else ""
                                    filename = anchor_name + f'_{title_in_name}' + now + segment_suffix + '.flv'
                                    save_file_path = f'{full_path}/{filename}'
                                    print(f'{rec_info}/{filename}')

                                    subs_file_path = save_file_path.rsplit('.', maxsplit=1)[0]
                                    subs_thread_name = f'subs_{Path(subs_file_path).name}'
                                    if create_time_file and not split_video_by_time:
                                        create_var[subs_thread_name] = threading.Thread(
                                            target=generate_subtitles, args=(record_name, subs_file_path)
                                        )
                                        create_var[subs_thread_name].daemon = True
                                        create_var[subs_thread_name].start()

                                    try:
                                        flv_url = port_info.get('flv_url')
                                        if flv_url:
                                            recording.add(record_name)
                                            start_record_time = datetime.datetime.now()
                                            recording_time_list[record_name] = [
                                                start_record_time,
                                                record_quality_zh,
                                                "FLV",
                                            ]

                                            download_success = direct_download_stream(
                                                flv_url, save_file_path, record_name, record_url, platform,
                                                stop_event,
                                                split_time if split_video_by_time else None,
                                            )

                                            if download_success:
                                                record_finished = True
                                                print(
                                                    f"\n{anchor_name} {time.strftime('%Y-%m-%d %H:%M:%S')} 直播录制完成\n")

                                            recording.discard(record_name)
                                        else:
                                            logger.debug("未找到FLV直播流，跳过录制")
                                    except Exception as e:
                                        clear_record_info(record_name, record_url)
                                        color_obj.print_colored(
                                            f"\n{anchor_name} {time.strftime('%Y-%m-%d %H:%M:%S')} 直播录制出错,请检查网络\n",
                                            color_obj.RED)
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                elif record_save_type == "FLV":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".flv"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.flv"
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-bsf:a", "aac_adtstoasc",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "flv",
                                                "-reset_timestamps", "1",
                                                save_file_path
                                            ]

                                        else:
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-bsf:a", "aac_adtstoasc",
                                                "-f", "flv",
                                                "{path}".format(path=save_file_path),
                                            ]
                                        ffmpeg_command.extend(command)

                                        comment_end = run_recording_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script,
                                            stop_event,
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                elif record_save_type == "MKV":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".mkv"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.mkv"
                                            command = [
                                                "-flags", "global_header",
                                                "-c:v", "copy",
                                                "-c:a", "aac",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "matroska",
                                                "-reset_timestamps", "1",
                                                save_file_path,
                                            ]

                                        else:
                                            command = [
                                                "-flags", "global_header",
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-f", "matroska",
                                                "{path}".format(path=save_file_path),
                                            ]
                                        ffmpeg_command.extend(command)

                                        comment_end = run_recording_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script,
                                            stop_event,
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                elif record_save_type == "MP4":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".mp4"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.mp4"
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "aac",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "mp4",
                                                "-reset_timestamps", "1",
                                                "-movflags", "+frag_keyframe+empty_moov",
                                                save_file_path,
                                            ]

                                        else:
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-f", "mp4",
                                                save_file_path,
                                            ]

                                        ffmpeg_command.extend(command)
                                        comment_end = run_recording_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script,
                                            stop_event,
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                else:
                                    if split_video_by_time:
                                        base_name, seg_start = resolve_record_series(
                                            record_name, full_path, anchor_name, title_in_name,
                                            reuse=split_video_by_time,
                                        )
                                        filename = base_name + ".ts"
                                        print(f'{rec_info}/{filename}')

                                        try:
                                            save_file_path = f"{full_path}/{base_name}_%03d.ts"
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", 'mpegts',
                                                "-reset_timestamps", "1",
                                            ] + segment_start_number_opt(seg_start) + [
                                                save_file_path,
                                            ]

                                            ffmpeg_command.extend(command)
                                            comment_end = run_recording_subprocess(
                                                record_name,
                                                record_url,
                                                ffmpeg_command,
                                                record_save_type,
                                                custom_script,
                                                stop_event,
                                            )
                                            if comment_end:
                                                return

                                        except subprocess.CalledProcessError as e:
                                            logger.error(
                                                f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                            with max_request_lock:
                                                error_count += 1
                                                error_window.append(1)

                                    else:
                                        filename = anchor_name + f'_{title_in_name}' + now + ".ts"
                                        print(f'{rec_info}/{filename}')
                                        save_file_path = full_path + '/' + filename

                                        try:
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-map", "0",
                                                "-f", "mpegts",
                                                save_file_path,
                                            ]

                                            ffmpeg_command.extend(command)
                                            comment_end = run_recording_subprocess(
                                                record_name,
                                                record_url,
                                                ffmpeg_command,
                                                record_save_type,
                                                custom_script,
                                                stop_event,
                                            )
                                            if comment_end:
                                                return

                                        except subprocess.CalledProcessError as e:
                                            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                            with max_request_lock:
                                                error_count += 1
                                                error_window.append(1)

                                count_time = time.time()

                except Exception as e:
                    recording.discard(record_name)
                    recording_time_list.pop(record_name, None)
                    logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                    with max_request_lock:
                        error_count += 1
                        error_window.append(1)

                num = random.randint(-5, 5) + delay_default
                if num < 0:
                    num = 0
                x = num

                if error_count > 20:
                    x = x + 60
                    color_obj.print_colored("\r瞬时错误太多,延迟加60秒", color_obj.YELLOW)

                # 这里是.如果录制结束后,循环时间会暂时变成30s后检测一遍. 这样一定程度上防止主播卡顿造成少录
                # 当30秒过后检测一遍后. 会回归正常设置的循环秒数
                if record_finished:
                    count_time_end = time.time() - count_time
                    if count_time_end < 60:
                        x = 30
                    record_finished = False

                else:
                    x = num

                # 这里是正常循环
                while x and not stop_event.is_set():
                    x = x - 1
                    if loop_time:
                        print(f'\r{anchor_name}循环等待{x}秒 ', end="")
                    stop_event.wait(1)
                if loop_time:
                    print('\r检测直播间中...', end="")
        except Exception as e:
            recording.discard(record_name)
            recording_time_list.pop(record_name, None)
            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
            with max_request_lock:
                error_count += 1
                error_window.append(1)
            time.sleep(2)


class RecordingTask:
    def __init__(self, config_value: RecordingConfig, sequence: int):
        self.config = config_value
        self.sequence = sequence
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._run,
            name=f"record-{sequence}",
            daemon=True,
        )

    def _run(self) -> None:
        global monitoring
        try:
            start_record(
                (
                    self.config.quality,
                    self.config.url,
                    self.config.anchor_name,
                    self.config.requested_format,
                    self.config.source_line,
                ),
                self.sequence,
                self.stop_event,
            )
        finally:
            with recording_tasks_lock:
                if recording_tasks.get(self.config.url) is self:
                    recording_tasks.pop(self.config.url, None)
                if self.config.url in running_list:
                    running_list.remove(self.config.url)
                monitoring = len(recording_tasks)

    def start(self) -> None:
        self.thread.start()

    def request_stop(self) -> None:
        self.stop_event.set()


def reconcile_recording_tasks(config_values: list[RecordingConfig]) -> None:
    global monitoring
    desired = {item.url: item for item in config_values}
    tasks_to_start = []

    with recording_tasks_lock:
        for url, task in list(recording_tasks.items()):
            new_config = desired.get(url)
            if new_config is None or new_config.fingerprint != task.config.fingerprint:
                task.request_stop()

        for config_value in config_values:
            existing = recording_tasks.get(config_value.url)
            if existing is not None:
                continue

            sequence = len(recording_tasks) + 1
            task = RecordingTask(config_value, sequence)
            recording_tasks[config_value.url] = task
            if config_value.url not in running_list:
                running_list.append(config_value.url)
            tasks_to_start.append(task)

        monitoring = len(recording_tasks)

    for task in tasks_to_start:
        print(f"\r{'新增' if not first_start else '传入'}地址: {task.config.url}")
        task.start()
        if local_delay_default:
            time.sleep(local_delay_default)


def backup_file(file_path: str, backup_dir_path: str, limit_counts: int = 6) -> None:
    try:
        if not os.path.exists(backup_dir_path):
            os.makedirs(backup_dir_path)

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        backup_file_name = os.path.basename(file_path) + '_' + timestamp
        backup_file_path = os.path.join(backup_dir_path, backup_file_name).replace("\\", "/")
        shutil.copy2(file_path, backup_file_path)

        files = os.listdir(backup_dir_path)
        _files = [f for f in files if f.startswith(os.path.basename(file_path))]
        _files.sort(key=lambda x: os.path.getmtime(os.path.join(backup_dir_path, x)))

        while len(_files) > limit_counts:
            oldest_file = _files[0]
            os.remove(os.path.join(backup_dir_path, oldest_file))
            _files = _files[1:]

    except Exception as e:
        logger.error(f'\r备份配置文件 {file_path} 失败：{str(e)}')


def backup_file_start() -> None:
    config_md5 = ''
    url_config_md5 = ''

    while True:
        try:
            if os.path.exists(config_file):
                new_config_md5 = utils.check_md5(config_file)
                if new_config_md5 != config_md5:
                    backup_file(config_file, backup_dir)
                    config_md5 = new_config_md5

            if os.path.exists(url_config_file):
                new_url_config_md5 = utils.check_md5(url_config_file)
                if new_url_config_md5 != url_config_md5:
                    backup_file(url_config_file, backup_dir)
                    url_config_md5 = new_url_config_md5
            time.sleep(600)
        except Exception as e:
            logger.error(f"备份配置文件失败, 错误信息: {e}")


def check_ffmpeg_existence() -> bool:
    try:
        result = subprocess.run(['ffmpeg', '-version'], check=True, capture_output=True, text=True)
        if result.returncode == 0:
            lines = result.stdout.splitlines()
            version_line = lines[0]
            built_line = lines[1]
            print(version_line)
            print(built_line)
    except subprocess.CalledProcessError as e:
        logger.error(e)
    except FileNotFoundError:
        pass
    if check_ffmpeg():
        time.sleep(1)
        return True
    return False


# --------------------------初始化程序-------------------------------------
print("-----------------------------------------------------")
print("|                DouyinLiveRecorder                 |")
print("-----------------------------------------------------")

print(f"版本号: {version}")
print("GitHub: https://github.com/ihmily/DouyinLiveRecorder")
print(f'支持平台: {platforms}')
print('.....................................................')
if not check_ffmpeg_existence():
    logger.error("缺少ffmpeg无法进行录制，程序退出")
    sys.exit(1)
os.makedirs(os.path.dirname(config_file), exist_ok=True)
t3 = threading.Thread(target=backup_file_start, args=(), daemon=True)
t3.start()
utils.remove_duplicate_lines(url_config_file)


def read_config_value(config_parser: configparser.RawConfigParser, section: str, option: str, default_value: Any) \
        -> Any:
    try:

        config_parser.read(config_file, encoding=text_encoding)
        if '录制设置' not in config_parser.sections():
            config_parser.add_section('录制设置')
        if '推送配置' not in config_parser.sections():
            config_parser.add_section('推送配置')
        if 'Cookie' not in config_parser.sections():
            config_parser.add_section('Cookie')
        if 'Authorization' not in config_parser.sections():
            config_parser.add_section('Authorization')
        if '账号密码' not in config_parser.sections():
            config_parser.add_section('账号密码')
        if 'B站投稿' not in config_parser.sections():
            config_parser.add_section('B站投稿')
        if '主播类型配置' not in config_parser.sections():
            config_parser.add_section('主播类型配置')
        if '主播可见性配置' not in config_parser.sections():
            config_parser.add_section('主播可见性配置')
        # 本地私密/環境專屬覆蓋檔優先（已被 .gitignore 忽略），用於存放 API Key、Cookie、
        # 知識庫節點等不進版本庫的設定。
        # 注意：必須用獨立 parser 讀取，不可合併進 config_parser，
        # 否則下方「補默認值並寫回」會把這些密鑰寫進 config/config.ini。
        for _extra_config in (f'{script_path}/config/local_secrets.ini',
                              f'{script_path}/local_secrets.ini'):
            if os.path.exists(_extra_config):
                _override = configparser.RawConfigParser()
                _override.read(_extra_config, encoding=text_encoding)
                if _override.has_option(section, option):
                    return _override.get(section, option)
                break
        return config_parser.get(section, option)
    except (configparser.NoSectionError, configparser.NoOptionError):
        config_parser.set(section, option, str(default_value))
        with open(config_file, 'w', encoding=text_encoding) as f:
            config_parser.write(f)
        return default_value


def read_config_float(config_parser, section: str, option: str, default: float) -> float:
    """讀取浮點設定；留空或非數字時退回預設值並告警。

    read_config_value 只在選項「缺失」時才套用預設值——寫成 `key =`（留空）會回傳
    空字串，直接 float() 會拋 ValueError。而這些讀取位在主迴圈內，例外被捕捉後
    每 3 秒重試同一段解析，會讓錄製與投稿永久停擺。
    """
    raw = read_config_value(config_parser, section, option, default)
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning(f"設定 {section}.{option} 值無效（{raw!r}），改用預設 {default}")
        return float(default)


options = {"是": True, "否": False}
config = configparser.RawConfigParser()
language = read_config_value(config, '录制设置', 'language(zh_cn/en)', "zh_cn")
skip_proxy_check = options.get(read_config_value(config, '录制设置', '是否跳过代理检测(是/否)', "否"), False)
if language and 'en' not in language.lower():
    from i18n import translated_print

    builtins.print = translated_print

try:
    if skip_proxy_check:
        global_proxy = True
    else:
        print('系统代理检测中，请耐心等待...')
        response_g = urllib.request.urlopen("https://www.google.com/", timeout=15)
        global_proxy = True
        print('\r全局/规则网络代理已开启√')
        pd = ProxyDetector()
        if pd.is_proxy_enabled():
            proxy_info = pd.get_proxy_info()
            print("System Proxy: http://{}:{}".format(proxy_info.ip, proxy_info.port))
except HTTPError as err:
    print(f"HTTP error occurred: {err.code} - {err.reason}")
except URLError:
    color_obj.print_colored("INFO：未检测到全局/规则网络代理，请检查代理配置（若无需录制海外直播请忽略此条提示）",
                            color_obj.YELLOW)
except Exception as err:
    print("An unexpected error occurred:", err)

while True:

    try:
        if not os.path.isfile(config_file):
            with open(config_file, 'w', encoding=text_encoding) as file:
                pass

        ini_URL_content = ''
        if os.path.isfile(url_config_file):
            with open(url_config_file, 'r', encoding=text_encoding) as file:
                ini_URL_content = file.read().strip()

        if not ini_URL_content.strip():
            input_url = input('请输入要录制的主播直播间网址（尽量使用PC网页端的直播间地址）:\n')
            with open(url_config_file, 'w', encoding=text_encoding) as file:
                file.write(input_url)
    except OSError as err:
        logger.error(f"发生 I/O 错误: {err}")

    video_save_path = read_config_value(config, '录制设置', '直播保存路径(不填则默认)', "")
    folder_by_author = options.get(read_config_value(config, '录制设置', '保存文件夹是否以作者区分', "是"), False)
    folder_by_time = options.get(read_config_value(config, '录制设置', '保存文件夹是否以时间区分', "否"), False)
    folder_by_title = options.get(read_config_value(config, '录制设置', '保存文件夹是否以标题区分', "否"), False)
    filename_by_title = options.get(read_config_value(config, '录制设置', '保存文件名是否包含标题', "否"), False)
    clean_emoji = options.get(read_config_value(config, '录制设置', '是否去除名称中的表情符号', "是"), True)
    video_save_type = read_config_value(config, '录制设置', '视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频', "ts")
    audio_bitrate = normalize_audio_bitrate(
        read_config_value(config, '录制设置', '音频录制码率(kbps)', 96)
    )
    video_record_quality = read_config_value(config, '录制设置', '原画|超清|高清|标清|流畅', "原画")
    use_proxy = options.get(read_config_value(config, '录制设置', '是否使用代理ip(是/否)', "是"), False)
    proxy_addr_bak = read_config_value(config, '录制设置', '代理地址', "")
    proxy_addr = None if not use_proxy else proxy_addr_bak
    max_request = int(read_config_value(config, '录制设置', '同一时间访问网络的线程数', 3))
    semaphore = threading.Semaphore(max_request)
    delay_default = int(read_config_value(config, '录制设置', '循环时间(秒)', 120))
    local_delay_default = int(read_config_value(config, '录制设置', '排队读取网址时间(秒)', 0))
    loop_time = options.get(read_config_value(config, '录制设置', '是否显示循环秒数', "否"), False)
    show_url = options.get(read_config_value(config, '录制设置', '是否显示直播源地址', "否"), False)
    split_video_by_time = options.get(read_config_value(config, '录制设置', '分段录制是否开启', "否"), False)
    enable_https_recording = options.get(read_config_value(config, '录制设置', '是否强制启用https录制', "否"), False)
    disk_space_limit = read_config_float(config, '录制设置', '录制空间剩余阈值(gb)', 1.0)
    split_time = str(read_config_value(config, '录制设置', '视频分段时间(秒)', 1800))
    converts_to_mp4 = options.get(read_config_value(config, '录制设置', '录制完成后自动转为mp4格式', "否"), False)
    converts_to_h264 = options.get(read_config_value(config, '录制设置', 'mp4格式重新编码为h264', "否"), False)
    # 逐段转码压缩：录制中把已完成 TS 转成低码率 MP4，体积约剩 1/5
    live_transcode_enabled = options.get(
        read_config_value(config, '录制设置', '逐段转码压缩(是/否)', "否"), False
    ) and not converts_to_mp4
    try:
        LIVE_TRANSCODE_CRF = int(read_config_float(config, '录制设置', '转码CRF值', 30))
    except Exception:
        LIVE_TRANSCODE_CRF = 30
    live_transcode_exclude = {
        s.strip() for s in
        re.split(r"[,，]", read_config_value(config, '录制设置', '转码排除主播', ""))
        if s.strip()
    }
    delete_origin_file = options.get(read_config_value(config, '录制设置', '追加格式后删除原文件', "否"), False)
    create_time_file = options.get(read_config_value(config, '录制设置', '生成时间字幕文件', "否"), False)
    is_run_script = options.get(read_config_value(config, '录制设置', '是否录制完成后执行自定义脚本', "否"), False)
    custom_script = read_config_value(config, '录制设置', '自定义脚本执行命令', "") if is_run_script else None
    transcribe_script = read_config_value(config, '录制设置', 'mp3转写md脚本路径', "").strip()
    enable_proxy_platform = read_config_value(
        config, '录制设置', '使用代理录制的平台(逗号分隔)',
        'tiktok, soop, pandalive, winktv, flextv, popkontv, twitch, liveme, showroom, chzzk, shopee, shp, youtu, faceit'
    )
    enable_proxy_platform_list = enable_proxy_platform.replace('，', ',').split(',') if enable_proxy_platform else None
    extra_enable_proxy = read_config_value(config, '录制设置', '额外使用代理录制的平台(逗号分隔)', '')
    extra_enable_proxy_platform_list = extra_enable_proxy.replace('，', ',').split(',') if extra_enable_proxy else None
    live_status_push = read_config_value(config, '推送配置', '直播状态推送渠道', "")
    dingtalk_api_url = read_config_value(config, '推送配置', '钉钉推送接口链接', "")
    # 分群鍵寫在 local_secrets.ini，而 config 只讀了 config.ini，
    # 必須合併讀取，否則四個路由都為空、全部靜默回退到通用群。
    dingtalk_routes = notify_route.load(notify_route.merge_config_files(
        config_file, os.path.join(script_path, "config", "local_secrets.ini")))
    xizhi_api_url = read_config_value(config, '推送配置', '微信推送接口链接', "")
    bark_msg_api = read_config_value(config, '推送配置', 'bark推送接口链接', "")
    bark_msg_level = read_config_value(config, '推送配置', 'bark推送中断级别', "active")
    bark_msg_ring = read_config_value(config, '推送配置', 'bark推送铃声', "bell")
    dingtalk_phone_num = read_config_value(config, '推送配置', '钉钉通知@对象(填手机号)', "")
    dingtalk_is_atall = options.get(read_config_value(config, '推送配置', '钉钉通知@全体(是/否)', "否"), False)
    tg_token = read_config_value(config, '推送配置', 'tgapi令牌', "")
    tg_chat_id = read_config_value(config, '推送配置', 'tg聊天id(个人或者群组id)', "")
    email_host = read_config_value(config, '推送配置', 'SMTP邮件服务器', "")
    open_smtp_ssl = options.get(read_config_value(config, '推送配置', '是否使用SMTP服务SSL加密(是/否)', "是"), True)
    smtp_port = read_config_value(config, '推送配置', 'SMTP邮件服务器端口', "")
    login_email = read_config_value(config, '推送配置', '邮箱登录账号', "")
    email_password = read_config_value(config, '推送配置', '发件人密码(授权码)', "")
    sender_email = read_config_value(config, '推送配置', '发件人邮箱', "")
    sender_name = read_config_value(config, '推送配置', '发件人显示昵称', "")
    to_email = read_config_value(config, '推送配置', '收件人邮箱', "")
    ntfy_api = read_config_value(config, '推送配置', 'ntfy推送地址', "")
    ntfy_tags = read_config_value(config, '推送配置', 'ntfy推送标签', "tada")
    ntfy_email = read_config_value(config, '推送配置', 'ntfy推送邮箱', "")
    pushplus_token = read_config_value(config, '推送配置', 'pushplus推送token', "")
    push_message_title = read_config_value(config, '推送配置', '自定义推送标题', "直播间状态更新通知")
    begin_push_message_text = read_config_value(config, '推送配置', '自定义开播推送内容', "")
    over_push_message_text = read_config_value(config, '推送配置', '自定义关播推送内容', "")
    disable_record = options.get(read_config_value(config, '推送配置', '只推送通知不录制(是/否)', "否"), False)
    push_check_seconds = int(read_config_value(config, '推送配置', '直播推送检测频率(秒)', 1800))
    begin_show_push = options.get(read_config_value(config, '推送配置', '开播推送开启(是/否)', "是"), True)
    over_show_push = options.get(read_config_value(config, '推送配置', '关播推送开启(是/否)', "否"), False)
    sooplive_username = read_config_value(config, '账号密码', 'sooplive账号', '')
    sooplive_password = read_config_value(config, '账号密码', 'sooplive密码', '')
    flextv_username = read_config_value(config, '账号密码', 'flextv账号', '')
    flextv_password = read_config_value(config, '账号密码', 'flextv密码', '')
    popkontv_username = read_config_value(config, '账号密码', 'popkontv账号', '')
    popkontv_partner_code = read_config_value(config, '账号密码', 'partner_code', 'P-00001')
    popkontv_password = read_config_value(config, '账号密码', 'popkontv密码', '')
    twitcasting_account_type = read_config_value(config, '账号密码', 'twitcasting账号类型', 'normal')
    twitcasting_username = read_config_value(config, '账号密码', 'twitcasting账号', '')
    twitcasting_password = read_config_value(config, '账号密码', 'twitcasting密码', '')
    popkontv_access_token = read_config_value(config, 'Authorization', 'popkontv_token', '')
    dy_cookie = read_config_value(config, 'Cookie', '抖音cookie', '')
    ks_cookie = read_config_value(config, 'Cookie', '快手cookie', '')
    tiktok_cookie = read_config_value(config, 'Cookie', 'tiktok_cookie', '')
    hy_cookie = read_config_value(config, 'Cookie', '虎牙cookie', '')
    douyu_cookie = read_config_value(config, 'Cookie', '斗鱼cookie', '')
    yy_cookie = read_config_value(config, 'Cookie', 'yy_cookie', '')
    bili_cookie = read_config_value(config, 'Cookie', 'B站cookie', '')
    xhs_cookie = read_config_value(config, 'Cookie', '小红书cookie', '')
    bigo_cookie = read_config_value(config, 'Cookie', 'bigo_cookie', '')
    blued_cookie = read_config_value(config, 'Cookie', 'blued_cookie', '')
    sooplive_cookie = read_config_value(config, 'Cookie', 'sooplive_cookie', '')
    netease_cookie = read_config_value(config, 'Cookie', 'netease_cookie', '')
    qiandurebo_cookie = read_config_value(config, 'Cookie', '千度热播_cookie', '')
    pandatv_cookie = read_config_value(config, 'Cookie', 'pandatv_cookie', '')
    maoerfm_cookie = read_config_value(config, 'Cookie', '猫耳fm_cookie', '')
    winktv_cookie = read_config_value(config, 'Cookie', 'winktv_cookie', '')
    flextv_cookie = read_config_value(config, 'Cookie', 'flextv_cookie', '')
    look_cookie = read_config_value(config, 'Cookie', 'look_cookie', '')
    twitcasting_cookie = read_config_value(config, 'Cookie', 'twitcasting_cookie', '')
    baidu_cookie = read_config_value(config, 'Cookie', 'baidu_cookie', '')
    weibo_cookie = read_config_value(config, 'Cookie', 'weibo_cookie', '')
    kugou_cookie = read_config_value(config, 'Cookie', 'kugou_cookie', '')
    twitch_cookie = read_config_value(config, 'Cookie', 'twitch_cookie', '')
    liveme_cookie = read_config_value(config, 'Cookie', 'liveme_cookie', '')
    huajiao_cookie = read_config_value(config, 'Cookie', 'huajiao_cookie', '')
    liuxing_cookie = read_config_value(config, 'Cookie', 'liuxing_cookie', '')
    showroom_cookie = read_config_value(config, 'Cookie', 'showroom_cookie', '')
    acfun_cookie = read_config_value(config, 'Cookie', 'acfun_cookie', '')
    changliao_cookie = read_config_value(config, 'Cookie', 'changliao_cookie', '')
    yinbo_cookie = read_config_value(config, 'Cookie', 'yinbo_cookie', '')
    yingke_cookie = read_config_value(config, 'Cookie', 'yingke_cookie', '')
    zhihu_cookie = read_config_value(config, 'Cookie', 'zhihu_cookie', '')
    chzzk_cookie = read_config_value(config, 'Cookie', 'chzzk_cookie', '')
    haixiu_cookie = read_config_value(config, 'Cookie', 'haixiu_cookie', '')
    vvxqiu_cookie = read_config_value(config, 'Cookie', 'vvxqiu_cookie', '')
    yiqilive_cookie = read_config_value(config, 'Cookie', '17live_cookie', '')
    langlive_cookie = read_config_value(config, 'Cookie', 'langlive_cookie', '')
    pplive_cookie = read_config_value(config, 'Cookie', 'pplive_cookie', '')
    six_room_cookie = read_config_value(config, 'Cookie', '6room_cookie', '')
    lehaitv_cookie = read_config_value(config, 'Cookie', 'lehaitv_cookie', '')
    huamao_cookie = read_config_value(config, 'Cookie', 'huamao_cookie', '')
    shopee_cookie = read_config_value(config, 'Cookie', 'shopee_cookie', '')
    youtube_cookie = read_config_value(config, 'Cookie', 'youtube_cookie', '')
    taobao_cookie = read_config_value(config, 'Cookie', 'taobao_cookie', '')
    jd_cookie = read_config_value(config, 'Cookie', 'jd_cookie', '')
    faceit_cookie = read_config_value(config, 'Cookie', 'faceit_cookie', '')
    migu_cookie = read_config_value(config, 'Cookie', 'migu_cookie', '')
    lianjie_cookie = read_config_value(config, 'Cookie', 'lianjie_cookie', '')
    laixiu_cookie = read_config_value(config, 'Cookie', 'laixiu_cookie', '')
    picarto_cookie = read_config_value(config, 'Cookie', 'picarto_cookie', '')

    bili_upload_enabled = options.get(read_config_value(config, 'B站投稿', '是否开启B站自动投稿', "否"), False)
    bili_upload_mode = read_config_value(config, 'B站投稿', '投稿模式', "整场多P投稿").strip()
    bili_min_interval_seconds = int(read_config_float(config, 'B站投稿', '最小投稿间隔(分钟)', 200)) * 60
    bili_cooldown_minutes = int(read_config_float(config, 'B站投稿', '风控冷却时间(分钟)', 360))
    bili_post_policy = read_config_value(config, 'B站投稿', 'B站成功后策略', "仅百度云上传md(删除ts)").strip()
    bili_cookie_path = read_config_value(config, 'B站投稿', 'B站cookies文件路径', "cookies.json").strip()
    bili_default_tid = int(read_config_value(config, 'B站投稿', '默认分区', 138))
    bili_default_tags = read_config_value(config, 'B站投稿', '默认标签', "搞笑,名场面,主播日常,搞笑日常").strip()
    bili_llm_api_key = read_config_value(config, 'B站投稿', '大模型api_key', "").strip()
    bili_llm_api_base = read_config_value(config, 'B站投稿', '大模型api_base', "https://api.deepseek.com").strip()
    bili_llm_model = read_config_value(config, 'B站投稿', '大模型model', "deepseek-chat").strip()
    biliup_bin = read_config_value(config, 'B站投稿', 'biliup可执行文件路径', "biliup").strip()
    feishu_doc_enabled = options.get(read_config_value(config, '飞书文档配置', '启用飞书文档', "否"), False)
    feishu_app_id = read_config_value(config, '飞书文档配置', '飞书app_id', "").strip()
    feishu_app_secret = read_config_value(config, '飞书文档配置', '飞书app_secret', "").strip()
    feishu_folder_token = read_config_value(config, '飞书文档配置', '飞书文件夹_token', "").strip()
    feishu_wiki_space_id = read_config_value(config, '飞书文档配置', '飞书知识库space_id', "").strip()
    feishu_wiki_root_node = read_config_value(config, '飞书文档配置', '飞书知识库根节点', "").strip()
    feishu_wiki_domain = read_config_value(config, '飞书文档配置', '飞书域名', "my.feishu.cn").strip()
    # B站看点时间轴：投稿成功后生成飞书文档归档（不再发 B 站评论）
    # 节点指向飞书知识库中的「直播时间轴」页面，其下按主播建立子节点
    # 注意：必须在 feishu_app_id / feishu_app_secret 读取之后才能判定是否启用
    bili_timeline_node = read_config_value(config, 'B站投稿', '直播时间轴节点', "").strip()
    bili_timeline_domain = read_config_value(config, 'B站投稿', '直播时间轴域名', "").strip() or feishu_wiki_domain or "my.feishu.cn"
    bili_timeline_enabled = bool(bili_timeline_node and feishu_app_id and feishu_app_secret)
    # 拆稿保护：单稿体积上限与拆稿之间的投稿间隔（0 = 不拆稿 / 不额外等待）
    bili_max_chunk_bytes = int(
        read_config_float(config, 'B站投稿', '单稿最大体积(GB)', 1.5) * 1024 ** 3
    )
    bili_split_interval_seconds = int(read_config_float(config, 'B站投稿', '拆稿投稿间隔(分钟)', 90)) * 60
    bili_live_upload_enabled = options.get(
        read_config_value(config, 'B站投稿', '直播中上传(是/否)', "是"), True
    )
    streamer_types = {}
    if '主播类型配置' in config.sections():
        for k, v in config.items('主播类型配置'):
            streamer_types[k.strip().lower()] = v.strip()
    default_streamer_type = streamer_types.get('默认类型', '娱乐搞笑')

    streamer_visibility = {}
    if '主播可见性配置' in config.sections():
        for k, v in config.items('主播可见性配置'):
            streamer_visibility[k.strip().lower()] = v.strip()
    default_streamer_visibility = streamer_visibility.get('默认可见性', '公开')

    # 启动 B 站待投稿队列后台线程（仅启动一次）
    if bili_upload_enabled:
        ensure_bili_queue_worker()

    video_save_type_list = ("FLV", "MKV", "TS", "MP4", "MP3音频", "M4A音频", "MP3", "M4A")
    # 支持 | 分隔的多格式(如 ts|MP3);单格式时退化为原白名单校验
    normalized_multi = normalize_video_save_type(video_save_type)
    if normalized_multi and ("|" in normalized_multi or normalized_multi in video_save_type_list):
        video_save_type = normalized_multi
    else:
        video_save_type = "TS"

    check_path = video_save_path or default_path
    if utils.check_disk_capacity(check_path, show=first_run) < disk_space_limit:
        exit_recording = True
        if not recording:
            logger.warning(f"Disk space remaining is below {disk_space_limit} GB. "
                           f"Exiting program due to the disk space limit being reached.")
            sys.exit(-1)


    def contains_url(string: str) -> bool:
        pattern = r"(https?://)?(www\.)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?"
        return re.search(pattern, string) is not None


    try:
        url_comments, line_list, url_line_list = [[] for _ in range(3)]
        transcribe_urls.clear()
        bili_upload_urls.clear()
        bili_self_only_urls.clear()
        with open(url_config_file, "r", encoding=text_encoding, errors='ignore') as file:
            for origin_line in file:
                if origin_line in line_list:
                    delete_line(url_config_file, origin_line)
                line_list.append(origin_line)
                line = origin_line.strip()
                if len(line) < 18:
                    continue

                line_spilt = line.split('主播: ')
                if len(line_spilt) > 2:
                    line = update_file(url_config_file, line, f'{line_spilt[0]}主播: {line_spilt[-1]}')

                is_comment_line = line.startswith("#")
                if is_comment_line:
                    line = line.lstrip('#')

                quality, url, name, save_type, extra_flags = parse_url_config_line(line, video_record_quality)
                if isinstance(extra_flags, str):
                    extra_flags = [extra_flags]
                if '转MD' in extra_flags and url:
                    transcribe_urls.add(url)
                if any(f in extra_flags for f in ('仅自己可见', '私密')) and url:
                    bili_self_only_urls.add(url)
                if '传B站' in extra_flags and url:
                    bili_upload_urls.add(url)
                    # 传B站依赖转MD产出标题与简介，自动关联转MD
                    if '转MD' not in extra_flags:
                        logger.info(f"URL配置检测到 '传B站'，自动关联启用 '转MD': {url}")
                        transcribe_urls.add(url)

                if quality not in ("原画", "蓝光", "超清", "高清", "标清", "流畅"):
                    quality = '原画'

                if url not in url_line_list:
                    url_line_list.append(url)
                else:
                    delete_line(url_config_file, origin_line)

                url = 'https://' + url if '://' not in url else url
                url_host = url.split('/')[2]

                platform_host = [
                    'live.douyin.com',
                    'v.douyin.com',
                    'www.douyin.com',
                    'live.kuaishou.com',
                    'www.huya.com',
                    'www.douyu.com',
                    'www.yy.com',
                    'live.bilibili.com',
                    'www.redelight.cn',
                    'www.xiaohongshu.com',
                    'xhslink.com',
                    'www.bigo.tv',
                    'slink.bigovideo.tv',
                    'app.blued.cn',
                    'cc.163.com',
                    'qiandurebo.com',
                    'fm.missevan.com',
                    'look.163.com',
                    'twitcasting.tv',
                    'live.baidu.com',
                    'weibo.com',
                    'fanxing.kugou.com',
                    'fanxing2.kugou.com',
                    'mfanxing.kugou.com',
                    'www.huajiao.com',
                    'www.7u66.com',
                    'wap.7u66.com',
                    'live.acfun.cn',
                    'm.acfun.cn',
                    'live.tlclw.com',
                    'wap.tlclw.com',
                    'live.ybw1666.com',
                    'wap.ybw1666.com',
                    'www.inke.cn',
                    'www.zhihu.com',
                    'www.haixiutv.com',
                    "h5webcdnp.vvxqiu.com",
                    "17.live",
                    'www.lang.live',
                    "m.pp.weimipopo.com",
                    "v.6.cn",
                    "m.6.cn",
                    'www.lehaitv.com',
                    'h.catshow168.com',
                    'e.tb.cn',
                    'huodong.m.taobao.com',
                    '3.cn',
                    'eco.m.jd.com',
                    'www.miguvideo.com',
                    'm.miguvideo.com',
                    'show.lailianjie.com',
                    'www.imkktv.com',
                    'www.picarto.tv'
                ]
                overseas_platform_host = [
                    'www.tiktok.com',
                    'play.sooplive.co.kr',
                    'm.sooplive.co.kr',
                    'www.sooplive.com',
                    'm.sooplive.com',
                    'www.pandalive.co.kr',
                    'www.winktv.co.kr',
                    'www.flextv.co.kr',
                    'www.ttinglive.com',
                    'www.popkontv.com',
                    'www.twitch.tv',
                    'www.liveme.com',
                    'www.showroom-live.com',
                    'chzzk.naver.com',
                    'm.chzzk.naver.com',
                    'live.shopee.',
                    '.shp.ee',
                    'www.youtube.com',
                    'youtu.be',
                    'www.faceit.com'
                ]

                platform_host.extend(overseas_platform_host)
                clean_url_host_list = (
                    "live.douyin.com",
                    "live.bilibili.com",
                    "www.huajiao.com",
                    "www.zhihu.com",
                    "www.huya.com",
                    "chzzk.naver.com",
                    "www.liveme.com",
                    "www.haixiutv.com",
                    "v.6.cn",
                    "m.6.cn",
                    'www.lehaitv.com'
                )

                if 'live.shopee.' in url_host or '.shp.ee' in url_host:
                    url_host = 'live.shopee.' if 'live.shopee.' in url_host else '.shp.ee'

                if url_host in platform_host or any(ext in url for ext in (".flv", ".m3u8")):
                    if url_host in clean_url_host_list:
                        url = update_file(url_config_file, old_str=url, new_str=url.split('?')[0])

                    if 'xiaohongshu' in url:
                        host_id = re.search('&host_id=(.*?)(?=&|$)', url)
                        if host_id:
                            new_url = url.split('?')[0] + f'?host_id={host_id.group(1)}'
                            url = update_file(url_config_file, old_str=url, new_str=new_url)

                    url_comments = [i for i in url_comments if url not in i]
                    if is_comment_line:
                        url_comments.append(url)
                    else:
                        new_line = (quality, url, name, save_type, line)
                        url_tuples_list.append(new_line)
                else:
                    if not origin_line.startswith('#'):
                        color_obj.print_colored(f"\r{origin_line.strip()} 本行包含未知链接.此条跳过", color_obj.YELLOW)
                        update_file(url_config_file, old_str=origin_line, new_str=origin_line, start_str='#')

        while len(need_update_line_list):
            a = need_update_line_list.pop()
            replace_words = a.split(_CONFIG_UPDATE_SEP, maxsplit=1)
            if len(replace_words) != 2:
                logger.warning(
                    f"URL_config 更新条目格式异常,已跳过: {a!r}")
                continue
            if replace_words[0] != replace_words[1]:
                if replace_words[1].startswith("#"):
                    start_with = '#'
                    new_word = replace_words[1][1:]
                else:
                    start_with = None
                    new_word = replace_words[1]
                update_file(url_config_file, old_str=replace_words[0], new_str=new_word, start_str=start_with)

        text_no_repeat_url = list(dict.fromkeys(url_tuples_list))
        desired_recording_configs = [
            RecordingConfig.from_tuple(url_tuple)
            for url_tuple in text_no_repeat_url
            if url_tuple[1] not in not_record_list
        ]
        reconcile_recording_tasks(desired_recording_configs)
        url_tuples_list = []
        first_start = False

    except Exception as err:
        logger.error(f"错误信息: {err} 发生错误的行数: {err.__traceback__.tb_lineno}")

    if first_run:
        cleanup_stale_transcribe_placeholders(video_save_path or default_path)
        t = threading.Thread(target=display_info, args=(), daemon=True)
        t.start()
        t2 = threading.Thread(target=adjust_max_request, args=(), daemon=True)
        t2.start()
        first_run = False

    time.sleep(3)
