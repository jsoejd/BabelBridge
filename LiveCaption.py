'''LiveCaption 5.1 — 实时同传（Windows 单文件版）

AssemblyAI / X-ASR 本地识别 → 断句 → 翻译（本地 Ollama / DeepSeek / Groq / 任意 OpenAI 兼容端点）→ 中英对照字幕。

主要特性（历版累积）：
  1) 断句按「已提交文本」对齐（前缀 → 末尾锚点 → difflib），partial 被修订不会重复/漏译
  2) 翻译队列有界（JOB_MAX），满了丢最旧并标记，端到端延迟有上界
  3) 识别断线自动重连（指数退避）；连续失败会停采集并提示，已转写内容保留
  4) 输入支持「系统声音（WASAPI 环回）」，线上通话对方的声音也能进字幕；可指定设备
  5) 音频统一按设备原生采样率采集再降到 16k 单声道；限长 20 秒，丢最旧
  6) 翻译带上下文 + 术语表；清理「译文：」等噪声
  7) Groq 真接入（Key DPAPI 加密、保存、一键测试、模型可选）；云端失败可回落本地
  8) 导出 SRT/TXT/MD：字幕时长按语速估算、占位文案不入稿、TXT 用 utf-8-sig
  9) 界面：DPI 感知、深色主题（可选 sv-ttk）、按钮悬停、F11 专注模式、增量渲染
 10) 停止不清空记录；连续时间轴；配置持久化；轮转日志；--diagnose 一键诊断
 11) 采集优先 WASAPI、多格式回退；界面显示输入电平；无回调自动重启；诊断实测 1 秒电平

运行：python LiveCaption.py        诊断：python LiveCaption.py --diagnose
'''

from __future__ import annotations
import array
import ctypes
import atexit
import difflib
import importlib.util
import io
import json
import logging
import os
import wave

# AssemblyAI 是直连服务：即使 V 开了 SOCKS，也不要把它塞进 socks4 代理。
# 否则 SDK 会报 Unknown scheme for proxy URL，识别线程直接退出。
def _extend_asr_no_proxy():
    current = [x.strip() for x in (os.environ.get('NO_PROXY') or os.environ.get('no_proxy') or '').split(',') if x.strip()]
    if '*' in current:
        return
    for domain in ('api.assemblyai.com', 'streaming.assemblyai.com', '127.0.0.1', 'localhost'):
        if domain not in current:
            current.append(domain)
    value = ','.join(current)
    os.environ['NO_PROXY'] = value
    os.environ['no_proxy'] = value

_extend_asr_no_proxy()

# AssemblyAI 的临时 token 用 httpx，而 httpx 对 socks4 的 NO_PROXY 处理不完整。
# 只把 httpx 客户端改成 trust_env=False，让 ASR 直连；Groq 仍用 requests + 代理。
try:
    import httpx as _httpx
    _HttpxClient = _httpx.Client
    _HttpxAsyncClient = _httpx.AsyncClient

    class _NoProxyHttpxClient(_HttpxClient):
        def __init__(self, *args, **kwargs):
            kwargs['trust_env'] = False
            super().__init__(*args, **kwargs)

    class _NoProxyHttpxAsyncClient(_HttpxAsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs['trust_env'] = False
            super().__init__(*args, **kwargs)

    _httpx.Client = _NoProxyHttpxClient
    _httpx.AsyncClient = _NoProxyHttpxAsyncClient
except Exception:
    pass

import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
import tkinter as tk
from tkinter import (filedialog, messagebox, ttk)
try:
    import numpy as np
except Exception:
    np = None
try:
    import requests
except Exception:
    requests = None
try:
    import sounddevice as sd
except Exception:
    sd = None
try:
    import pyaudiowpatch as pyaudio_lb
except Exception:
    pyaudio_lb = None
try:
    from assemblyai.streaming.v3 import (RealTimeTranscriber, RealTimeTranscriberOptions, RealTimeEvents, RealTimeParameters, RealTimeErrorCodes)
except Exception:
    RealTimeTranscriber = None
    RealTimeTranscriberOptions = None
    RealTimeEvents = None
    RealTimeParameters = None
    RealTimeErrorCodes = {}
APP_DIR = Path(os.environ.get('LIVECAPTION_HOME') or (Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent) / 'Data')
CONFIG_FILE = APP_DIR / 'config.json'
GLOSSARY_FILE = APP_DIR / 'glossary.txt'
ASR_GLOSSARY_FILE = APP_DIR / 'glossary.json'  # 5.1：X-ASR 术语表（单一数据源）
ASR_KEY_FILE = APP_DIR / 'assemblyai.key'
CLOUD_KEY_FILE = APP_DIR / 'cloud.key'
DEEPSEEK_KEY_FILE = APP_DIR / 'deepseek.key'
LOG_DIR = APP_DIR / 'logs'
SESSION_DIR = APP_DIR / 'sessions'
TARGET_RATE = 16000
ASR_MODELS = {'Universal 3.5 Pro': 'universal-3-5-pro', 'Universal 3.6 Pro': 'universal-3-6-pro', 'Universal Streaming（英文 $0.15/h）': 'universal-streaming-english'}
DEEPSEEK_ASR_LABEL = 'DeepSeek ASR（备用 · 10 秒分片）'
XASR_ASR_LABEL = 'X-ASR 本地识别（离线 · 免费）'
LOCAL_MODE_PREVIEW_LABEL = '边出边译（先出预览 · 快）'
LOCAL_MODE_FINAL_LABEL = '定稿后译（等定稿 · 稳）'
LOCAL_TRANSLATE_MODE_OPTIONS = [LOCAL_MODE_PREVIEW_LABEL, LOCAL_MODE_FINAL_LABEL]


def _local_mode_label(mode):
    return LOCAL_MODE_FINAL_LABEL if mode == 'final' else LOCAL_MODE_PREVIEW_LABEL


def _local_mode_value(label):
    return 'final' if label == LOCAL_MODE_FINAL_LABEL else 'preview'
DEEPSEEK_ASR_URL = 'https://api.deepseek.com/v1/tools/asr'
DEEPSEEK_ASR_CHUNK_SECONDS = 10.0
DIRECTION_OPTIONS = ['自动检测（中英互译）', '英文 → 中文', '中文 → 英文']
ASR_MODEL_OPTIONS = list(ASR_MODELS.keys()) + [XASR_ASR_LABEL, DEEPSEEK_ASR_LABEL]
ENGINES = ['本地 Ollama', 'DeepSeek', 'Groq', 'OpenAI 兼容（自定义）']
GROQ_BASE_URL = 'https://api.groq.com/openai/v1'
GROQ_MODELS = ['openai/gpt-oss-20b', 'openai/gpt-oss-120b', 'llama-3.3-70b-versatile']
DEEPSEEK_BASE_URL = 'https://api.deepseek.com'
DEEPSEEK_MODELS = ['deepseek-flash', 'deepseek-v4-pro']
CLOUD_BASE_URLS = {'Groq': GROQ_BASE_URL, 'DeepSeek': DEEPSEEK_BASE_URL}
CLOUD_MODELS = {'Groq': GROQ_MODELS, 'DeepSeek': DEEPSEEK_MODELS}
CLOUD_KEY_FILES = {'Groq': CLOUD_KEY_FILE, 'DeepSeek': DEEPSEEK_KEY_FILE}
def cloud_key_file(engine):
    return CLOUD_KEY_FILES.get(engine, CLOUD_KEY_FILE)
OLLAMA_MODELS = ['hy-mt3:1.8b', 'qwen3.5:2b', 'gemma3:4b']
JOB_MAX = 30
TRANSLATE_WORKERS = 2
JOB_DEADLINE = 18.0     # 单条翻译最多等这么久，到点先用已有半成品收尾（长句给足时间）
JOB_STALE = 45.0        # 4.7：在队列里等超过这么久的旧条目才跳过。原值 15 秒比单条时限
                        # （JOB_DEADLINE 18 秒、含设置可达 26 秒）还短，前面长句正常翻译时
                        # 后面排队的句子会被误判积压漏译，故提高到 45 秒。
INPUT_BG = '#F4F0E6'
INPUT_FG = '#17212B'
INPUT_MUTED = '#777266'
INPUT_BORDER = '#C9B78E'
INPUT_FOCUS = '#5BD6C4'
INPUT_SELECT = '#BFDCD5'
INPUT_DISABLED = '#DDD7CB'
PAPER_BG = '#F2ECDF'
PAPER_CARD = '#FFFDF8'
PAPER_FG = '#1A242E'
PAPER_MUTED = '#6E7169'
PAPER_LINE = '#D8CBB0'
PAPER_FOCUS = '#2D7F68'
PAPER_BUTTON = '#E8DFCE'

def style_input_entry(widget, bg=INPUT_BG, fg=INPUT_FG, border=INPUT_BORDER, focus=INPUT_FOCUS):
    '''tk.Entry 不能走 ttk 主题，单独给它一套暖白输入框样式。'''

    try:
        widget.configure(bg=bg, fg=fg, insertbackground=fg, disabledbackground=INPUT_DISABLED, disabledforeground=INPUT_MUTED, relief='flat', bd=0, highlightthickness=1, highlightbackground=border, highlightcolor=focus, selectbackground=INPUT_SELECT, selectforeground=fg, font=('Segoe UI', 10))
    except Exception:
        pass

def style_option_menu(widget, bg=PAPER_CARD, fg=PAPER_FG, border=PAPER_LINE, focus=PAPER_FOCUS, active_bg='#C9E0D8'):
    '''经典 tk.OptionMenu 不走 ttk 主题图片，能把纸面颜色真正画出来。'''

    try:
        widget.configure(bg=bg, fg=fg, activebackground=active_bg, activeforeground=fg, relief='flat', bd=0, highlightthickness=1, highlightbackground=border, highlightcolor=focus, font=('Segoe UI', 10), anchor='w')
        widget['menu'].configure(bg=bg, fg=fg, activebackground=active_bg, activeforeground=fg, font=('Segoe UI', 9))
    except Exception:
        pass

def set_option_menu_values(widget, variable, values):
    '''OptionMenu 不能像 ttk.Combobox 那样 config(values=)，需要重建 menu。'''

    try:
        menu = widget['menu']
        menu.delete(0, 'end')
        for value in values:
            menu.add_command(label=value, command=(lambda v=value: variable.set(v)))
    except Exception:
        pass

PLACEHOLDER_ZH = ('翻译中…', '（积压跳过，未翻译）', '（已并入上一条）', '（上次未译完）', '（连接中断，未译完）',
                 '（模型未返回译文）', '（翻译超时）', '（网络断开，未译完）', '…')
SENT_END_RE = re.compile('[.!?…。！？][\\"\')\\]]?$')
ZH_LABEL_RE = re.compile('(译文|翻译)\\s*[:：]\\s*')
DEFAULT_GLOSSARY = '# 术语表：英文 = 中文（一行一条，# 开头为注释）\n# 命中的术语会随原文一起送进模型，译文优先采用右侧说法\n# 下面只是格式示例，按自己的需要增删\ndeadline = 截止时间\nsubtitle = 字幕\nmicrophone = 麦克风\nheadphones = 耳机\nkeyboard = 键盘\nsoftware update = 软件更新\n'
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]

def _blob(data):
    buffer = ctypes.create_string_buffer(data)
    return _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer

def _protect(data):
    if sys.platform != 'win32':
        raise RuntimeError('加密保存 Key 需要 Windows')
    source, _buf = _blob(data)
    encrypted = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(ctypes.byref(source), 'LiveCaption', None, None, None, 0, ctypes.byref(encrypted))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(encrypted.pbData, encrypted.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(encrypted.pbData)

def _unprotect(raw):
    if sys.platform != 'win32':
        raise RuntimeError('解密需要 Windows')
    source, _buf = _blob(raw)
    decrypted = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(decrypted))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(decrypted.pbData, decrypted.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(decrypted.pbData)

def save_secret(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if value:
        path.write_bytes(_protect(value.encode('utf-8')))
        return
    if path.exists():
        path.unlink()

def load_secret(path):
    if not path.exists():
        return ''
    try:
        return _unprotect(path.read_bytes()).decode('utf-8')
    except Exception:
        return ''

class Config:
    def __init__(self, **kw):
        self.engine = '本地 Ollama'
        self.ollama_model = 'hy-mt3:1.8b'
        self.cloud_base_url = GROQ_BASE_URL
        self.cloud_model = 'openai/gpt-oss-20b'
        self.asr_model = 'Universal 3.6 Pro'
        self.speaker_labels = False
        self.input_source = '麦克风'
        self.input_device = ''
        self.segmentation = '整句优先'
        self.translate_timeout = 20.0
        self.context_sentences = 2
        self.cloud_fallback_local = True
        self.auto_export = True
        self.always_on_top = False
        self.font_size = 16
        self.min_words = 5
        self.max_words = 45
        self.pause_seconds = 3.0
        self.translate_min_words = 2
        self.live_refresh_ms = 120
        self.direction = '自动检测（中英互译）'
        self.vad_endpoint = True   # 5.0：本地 VAD 判定说完就催服务端切句
        self.denoise = True        # 5.0：麦克风频谱门降噪（稳态噪声）
        self.prefix_commit = True  # 5.0：前缀提交——只翻新增尾巴
        self.asr_engine = 'local'  # 5.1：识别引擎 local(X-ASR 本地) | assemblyai | deepseek
        self.local_translate_mode = 'preview'  # 5.1 修订：本地翻译时机 preview 边出边译 | final 定稿后译
        self.smart_turn = True  # 5.1 语义断句：Smart Turn 判断没说完时持有切句（仅本地引擎）
        for key, value in kw.items():
            if hasattr(self, key):
                setattr(self, key, value)


def load_config():
    cfg = Config()
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text('utf-8'))
            for key, value in data.items():
                if hasattr(cfg, key) and value is not None:
                    setattr(cfg, key, value)
        except Exception:
            pass
    if cfg.engine == 'OpenAI 兼容云端':
        cfg.engine = 'OpenAI 兼容（自定义）'
    if cfg.engine not in ENGINES:
        cfg.engine = '本地 Ollama'
    if cfg.engine in CLOUD_MODELS and cfg.cloud_model not in CLOUD_MODELS[cfg.engine]:
        cfg.cloud_model = CLOUD_MODELS[cfg.engine][0]
    if cfg.engine in CLOUD_BASE_URLS:
        cfg.cloud_base_url = CLOUD_BASE_URLS[cfg.engine]
    elif not (cfg.cloud_base_url or '').strip():
        cfg.cloud_base_url = GROQ_BASE_URL
    return cfg

def save_config(cfg):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg.__dict__, ensure_ascii=False, indent=2), 'utf-8')

def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('livecaption')
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    handler = RotatingFileHandler(LOG_DIR / 'livecaption.log', maxBytes=2000000, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(threadName)s] %(message)s'))
    logger.addHandler(handler)
    return logger


def log_optional_deps(logger):
    '''启动时把可选依赖的缺失情况写进日志（只记录，不改变任何降级行为）。

    以前这些库缺了是静默降级：功能悄悄没了，日志里也查不到原因。
    现在启动日志一行说清缺什么、影响什么，排查时不用猜。
    '''

    try:
        checks = [
            ('numpy', np is not None, '降噪与本地识别的音频处理不可用'),
            ('requests', requests is not None, '云端翻译与 Ollama 探测不可用'),
            ('sounddevice', sd is not None, '麦克风采集不可用'),
            ('pyaudiowpatch', pyaudio_lb is not None, '系统声音环回不可用'),
            ('assemblyai', RealTimeTranscriber is not None, 'AssemblyAI 云端识别不可用'),
            ('sherpa-onnx', importlib.util.find_spec('sherpa_onnx') is not None,
             '本地 X-ASR 识别与 VAD 断句不可用'),
            ('onnxruntime', importlib.util.find_spec('onnxruntime') is not None,
             '语义断句（Smart Turn）不可用，回退普通断句'),
            ('sv-ttk', importlib.util.find_spec('sv_ttk') is not None, '深色主题回落内置样式'),
        ]
        missing = [f'{name}（{effect}）' for name, ok, effect in checks if not ok]
        if missing:
            logger.warning('缺少可选依赖：%s', '；'.join(missing))
        else:
            logger.info('可选依赖齐全：%s', '、'.join(name for name, _ok, _effect in checks))
    except Exception:
        pass


class Glossary:
    def __init__(self, path=GLOSSARY_FILE):
        self.path = path
        self.items = []
        self._patterns = []
        self.load()

    def load(self):
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(DEFAULT_GLOSSARY, 'utf-8')
        items = []
        try:
            for line in self.path.read_text('utf-8').splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' in line:
                    left, right = line.split('=', 1)
                elif '\t' in line:
                    left, right = line.split('\t', 1)
                else:
                    continue
                left, right = left.strip(), right.strip()
                if left and right:
                    items.append((left, right))
        except Exception:
            pass
        self.items = items
        self._patterns = [(re.compile('(?<![A-Za-z])' + re.escape(en) + '(?![A-Za-z])', re.IGNORECASE), zh) for en, zh in items]

    def hits_text(self, text, direction='自动检测（中英互译）'):
        '''按当前翻译方向匹配术语：英→中匹配英文列，中→英匹配中文列（中文子串即可）。'''

        mode = detect_direction(text, direction)
        result = []
        if mode == 'zh2en':
            for en, zh in self.items:
                if zh and zh in (text or ''):
                    result.append((en, zh))
            return result
        for (pat, _zh), (en, zh) in zip(self._patterns, self.items):
            if pat.search(text or ''):
                result.append((en, zh))
        return result


class Segment:
    __slots__ = ('text', 'speaker', 't_commit', 'order')
    def __init__(self, text, speaker='', t_commit=0.0, order=0):
        self.text = text
        self.speaker = speaker
        self.t_commit = t_commit
        self.order = order

    def __repr__(self):
        return f'Segment({self.text!r})'


def _norm_src(text):
    '''只比较"说了什么"：忽略标点/大小写/空白差异（4.4）。'''
    s = (text or '').lower()
    for ch in ',.!?;:\"\'()[]{}…，。！？；：、“”‘’（）【】—–-':
        s = s.replace(ch, ' ')
    return ' '.join(s.split())


def clean_text(text):
    return re.sub('\\s+', ' ', text or '').strip()

def is_placeholder_zh(zh):
    zh = (zh or '').strip()
    if not zh:
        return True
    if zh in PLACEHOLDER_ZH:
        return True
    return zh.startswith('（翻译失败')

def push_job(jobs, item, on_skip):
    '''有界队列：满了丢最旧一条（更晚的语音更值得译），并回调标记。'''

    if jobs.full():
        dropped = None
        try:
            dropped = jobs.get_nowait()
        except queue.Empty:
            dropped = None
        if dropped is not None:
            on_skip(dropped[0])
    try:
        jobs.put_nowait(item)
    except queue.Full:
        on_skip(item[0])

def elapsed_at(offset, started, now):
    '''连续时间轴：停止不计时，重开不回零（否则 SRT 时间重叠）。'''

    if started is None:
        return offset
    return offset + (now - started)

# 半句尾/半句头判定：ASR 经常把一句话按停顿切成两个 final，
# 如果前一段没有句末标点、且后一段明显是同一句的延续，就先合并再翻译。
CONTINUATION_END_WORDS = {
    "a", "an", "the", "and", "or", "but", "nor", "so", "yet", "for", "to", "of",
    "in", "on", "at", "by", "with", "from", "into", "onto", "about", "as", "than",
    "that", "which", "who", "whom", "whose", "where", "when", "while", "if",
    "because", "although", "though", "since", "until", "unless", "whether",
    "is", "are", "was", "were", "be", "been", "being", "am", "do", "does", "did",
    "have", "has", "had", "can", "could", "will", "would", "shall", "should",
    "may", "might", "must", "not", "no", "very", "too", "also", "just", "only",
    "my", "your", "his", "her", "its", "our", "their", "this", "that", "these",
    "those", "there", "here", "like", "such", "more", "most", "less", "least",
}
CONTINUATION_START_WORDS = {
    "and", "or", "but", "nor", "so", "yet", "for", "to", "of", "in", "on", "at",
    "by", "with", "from", "into", "onto", "about", "as", "than", "that", "which",
    "who", "whom", "whose", "where", "when", "while", "if", "because", "although",
    "though", "since", "until", "unless", "whether", "is", "are", "was", "were",
    "be", "been", "being", "am", "do", "does", "did", "have", "has", "had",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "not", "no", "very", "too", "also", "just", "only",
}
TAIL_HOLD_SECONDS = 4.0
MERGE_GAP_SECONDS = 3.0


class Chunker:
    '''把 STT 的 partial / turn 事件切成可翻译片段。

    提交边界不按「已提交了多少词」记，而按「已提交的具体文本」对齐：partial 是整句替换，
    会回头改词/补标点，只数词数会重复上屏或漏译。三级定位：前缀全等 → 末尾 6 词锚点最右匹配 → difflib。

    3.1.1 起 partial 不再直接产出片段（否则说话一快就碎成几十条、翻译永远追不上）：
      · partial → observe() 只记账，英文实时显示由界面负责
      · 停滞超过 pause_seconds → tick() 整段提交（“停顿即断句”）
      · turn 结束 → feed(final=True) 提交剩余
      · 连续不停顿超过 max_words → observe() 强行切一段，避免几十秒不出译文
    '''

    ''
    ''
    def __init__(self, mode='整句优先', min_words=5, max_words=45, hold_seconds=3.0):
        self.mode = mode
        self.min_words = max(2, int(min_words))
        self.max_words = max(self.min_words + 2, int(max_words))
        self.hold_seconds = max(0.5, float(hold_seconds))
        self._lock = threading.Lock()
        self.reset(0.0, '')

    @property
    def pause_seconds(self):
        '''整句优先等得久一点；快速出字把停顿阈值减半。'''

        if self.mode == '快速出字':
            return max(0.8, self.hold_seconds / 2.0)
        return self.hold_seconds

    def reset(self, now, speaker=''):
        self.turn_text = ''
        self.speaker = speaker
        self.committed_words = []
        self.start_index = 0
        self.emitted = []
        self.started = now
        self.last_commit = now
        self.pending_tail = ''
        self.pending_since = 0.0
        self.pending_speaker = ''

    @staticmethod
    def _norm(words):
        '''去掉标点、转小写再对齐：STT 的 final 往往只是给 partial 补了个句号。'''

        return [re.sub("[^\\w']+", '', w).lower() for w in words]

    def _locate(self, words):
        prev = self._norm(self.committed_words)
        cur = self._norm(words)
        n = len(prev)
        if not n:
            return 0
        if len(cur) >= n and cur[:n] == prev:
            return n
        anchor = prev[-min(6, n):]
        k = len(anchor)
        if k and len(cur) >= k:
            for i in range(len(cur) - k, -1, -1):
                if cur[i:i + k] == anchor:
                    return i + k
        matcher = difflib.SequenceMatcher(a=prev, b=cur, autojunk=False)
        blocks = matcher.get_matching_blocks()
        matched = sum((block.size for block in blocks))
        if matched < 0.5 * min(len(prev), len(cur)):
            self.start_index = 0
            return 0
        best = max((block.b + block.size for block in blocks if block.size), default=0)
        return min(best, len(words))

    def _is_duplicate(self, out):
        norm = ' '.join(self._norm(out.split()))
        if not norm:
            return True
        for prev in self.emitted[-3:]:
            prev_norm = ' '.join(self._norm(prev.split()))
            if norm == prev_norm or prev_norm.endswith(norm) or norm.endswith(prev_norm):
                return True
        return False

    def _emit(self, words, start, cut, now, speaker):
        out = ' '.join(words[start:cut]).strip()
        if not out or self._is_duplicate(out):
            self.committed_words = words[:cut]
            self.start_index = max(self.start_index, cut)
            self.last_commit = now
            return []
        self.emitted.append(out)
        self.committed_words = words[:cut]
        self.start_index = cut
        self.last_commit = now
        return [Segment(out, speaker or self.speaker, now)]

    def _cut_at_sentence(self, words, start, limit):
        limit = min(limit, len(words))
        for j in range(limit, start + self.min_words - 1, -1):
            if SENT_END_RE.search(words[j - 1]):
                return j
        return limit

    def _should_hold_tail(self, text):
        """没有句末标点的半句先别急着送翻译，等下一段 final 判断是否同句。"""
        text = (text or '').strip()
        if not text:
            return False
        return not SENT_END_RE.search(text)

    def _is_continuation(self, prev, nxt, gap=None):
        """判断下一段是不是上一段未完句子的延续。

        Universal Streaming 有时会在一句话中间先发一个 final，再在很短时间内发
        下一段 final。只看上一段的最后一个词/下一段的第一个词，会把 “...before
        Friday” + “Okay.” 这种同一句的尾巴拆成两条，界面上就只剩最后那句短的。
        因此同一说话人、间隔很短的 final 默认按同一句合并；真正停顿超过
        MERGE_GAP_SECONDS 才允许分开。
        """
        prev = (prev or '').strip()
        nxt = (nxt or '').strip()
        if not prev or not nxt:
            return False
        if SENT_END_RE.search(prev):
            return False
        # 短间隔内的下一段 final，优先当作同句续写，避免长句被 ASR 的 final 边界切碎。
        if gap is not None and gap <= MERGE_GAP_SECONDS:
            return True
        prev_last = self._norm(prev.split()[-1:])[0] if prev.split() else ''
        next_first = self._norm(nxt.split()[:1])[0] if nxt.split() else ''
        if prev_last in CONTINUATION_END_WORDS:
            return True
        if next_first in CONTINUATION_START_WORDS:
            return True
        # ASR 常常把续句首字母大写；这里不靠大小写判断，避免误合并两个完整句子。
        return False

    def _hold_tail(self, text, now, speaker):
        self.pending_tail = (text or '').strip()
        self.pending_since = now
        self.pending_speaker = speaker or self.speaker
        self.last_commit = now
        return []

    def _take_pending(self, now):
        if not self.pending_tail:
            return None
        pending = self.pending_tail
        speaker = self.pending_speaker or self.speaker
        self.pending_tail = ''
        self.pending_since = 0.0
        self.pending_speaker = ''
        return Segment(pending, speaker, now)

    def pending_text(self):
        """当前挂起、还没送翻译的尾部文本。"""
        with self._lock:
            return self.pending_tail

    def flush_pending(self, now):
        """用户停止/关闭时，把挂起的半句交给翻译队列，不吞字。"""
        with self._lock:
            seg = self._take_pending(now)
            return [seg] if seg is not None else []

    def _start_of_remaining(self, words):
        start = max(self._locate(words), self.start_index)
        return max(0, min(start, len(words)))

    def observe(self, text, speaker, now, translate_min=3):
        '''partial 只记账；只有连续不停顿超过 max_words 才强行切一段。'''

        with self._lock:
            text = clean_text(text)
            if not text:
                return []
            if not self.turn_text:
                self.started = now
                self.last_commit = now
            if speaker and not self.speaker:
                self.speaker = speaker
            self.turn_text = text
            words = text.split()
            start = self._start_of_remaining(words)
            self.start_index = start
            pending = len(words) - start
            if pending >= self.min_words and SENT_END_RE.search(text.strip()):
                return self._emit(words, start, len(words), now, speaker)
            if pending < max(self.max_words, translate_min):
                return []
            cut = self._cut_at_sentence(words, start, start + self.max_words)
            return self._emit(words, start, cut, now, speaker)

    def remaining(self, text=None):
        '''还没提交的部分：界面上实时显示的英文就用它，避免已提交内容重复上屏。'''

        with self._lock:
            text = self.turn_text if text is None else clean_text(text)
            if not text:
                return ''
            words = text.split()
            start = self._start_of_remaining(words)
            return ' '.join(words[start:])

    def feed(self, text, speaker, now, final=False):
        if not final:
            return self.observe(text, speaker, now)
        with self._lock:
            text = clean_text(text)
            if not text and not self.turn_text:
                return []
            words = (text or self.turn_text).split()
            pending = self.pending_tail
            pending_speaker = self.pending_speaker or (speaker or self.speaker)
            pending_gap = max(0.0, now - self.pending_since) if pending else None
            if pending:
                # 新 turn 的 final：从整段新文本算，不要再套用上一 turn 的 start_index，
                # 否则 “For the …” 会被旧锚点对掉前两个词。
                rest = ' '.join(words).strip()
                pending_norm = self._norm(pending.split())
                new_norm = self._norm(words)
                if pending_norm and len(new_norm) >= len(pending_norm) \
                        and new_norm[:len(pending_norm)] == pending_norm:
                    rest = ' '.join(words[len(pending_norm):]).strip()
            else:
                start = self._start_of_remaining(words)
                rest = ' '.join(words[start:]).strip()
            if rest and self._is_duplicate(rest):
                rest = ''
            who = speaker or self.speaker
            self.committed_words = list(words)
            self.start_index = len(words)
            self.reset(now, speaker)
            if pending:
                if not rest:
                    return [Segment(pending, pending_speaker, now)]
                # 不同说话人不要跨人合并；同一说话人短间隔的 final 视为同句续写。
                same_speaker = not (pending_speaker and who and pending_speaker != who)
                if same_speaker and self._is_continuation(pending, rest, pending_gap):
                    rest = (pending + ' ' + rest).strip()
                else:
                    pending_seg = Segment(pending, pending_speaker, now)
                    if self._should_hold_tail(rest):
                        self._hold_tail(rest, now, who)
                        return [pending_seg]
                    return [pending_seg, Segment(rest, who, now)]
            if not rest:
                return []
            if self._should_hold_tail(rest):
                return self._hold_tail(rest, now, who)
            return [Segment(rest, who, now)]

    def tick(self, now, translate_min=3):
        '''停顿提交：静默超过 pause_seconds，把剩余整段交出去翻译。'''

        with self._lock:
            # 上一段没有句末标点，先挂起等续句；超过 TAIL_HOLD_SECONDS 没等到才单独出。
            if self.pending_tail and not self.turn_text:
                if now - self.pending_since >= TAIL_HOLD_SECONDS:
                    seg = self._take_pending(now)
                    return [seg] if seg is not None else []
                return []
            if not self.turn_text:
                return []
            if now - self.last_commit < self.pause_seconds:
                return []
            words = self.turn_text.split()
            start = self._start_of_remaining(words)
            if len(words) - start < max(1, int(translate_min)):
                return []
            out = ' '.join(words[start:]).strip()
            if out and self._should_hold_tail(out):
                # 先挂起，清掉本 turn 的对齐状态；下一段 final 从新文本开头算，
                # 否则 start_index 会停在旧句末尾，把新句当成空串吞掉。
                self.committed_words = words[:len(words)]
                self.start_index = 0
                self.turn_text = ''
                return self._hold_tail(out, now, self.speaker)
            return self._emit(words, start, len(words), now, self.speaker)

    def force_commit(self, now):
        '''云端迟迟不给 final 时，把当前 partial 先落成一行（本地兜底出字）。

        提交后 start_index 推到句尾，云端随后的 final 只会补上新增部分，
        不会把同一句重复上屏。
        '''

        with self._lock:
            text = (self.turn_text or '').strip()
            if not text:
                return []
            words = text.split()
            start = self._start_of_remaining(words)
            out = ' '.join(words[start:]).strip()
            self.committed_words = list(words)
            self.start_index = len(words)
            self.turn_text = ''
            if not out or self._is_duplicate(out) or len(out.split()) < 2:
                return []
            self.emitted.append(out)
            self.last_commit = now
            return [Segment(out, self.speaker, now)]



def _find_model_file(name):
    """模型文件查找顺序：环境变量目录、程序同级 Data\\models 与 models。"""

    bases = []
    env = os.environ.get('LIVECAPTION_MODEL_DIR')
    if env:
        bases.append(Path(env))
    try:
        if getattr(sys, 'frozen', False):
            base = Path(sys.executable).resolve().parent
        else:
            base = Path(__file__).resolve().parent
        bases.append(base / 'Data' / 'models')
        bases.append(base / 'models')
    except Exception:
        pass
    for folder in bases:
        path = folder / name
        if path.exists():
            return path
    return None


def _join_zh(head, tail):
    """前缀提交的译文拼接：中文/标点直接相连，英文词之间补一个空格。"""

    head = head or ''
    tail = tail or ''
    if not head:
        return tail
    if not tail:
        return head
    if head[-1] in ' \t' or tail[0] in ' ,.!?;:，。！？；：、':
        return head + tail
    if '一' <= head[-1] <= '鿿' or '一' <= tail[0] <= '鿿':
        return head + tail
    return head + ' ' + tail


class VadTracker:
    """本地 VAD（Silero，sherpa-onnx 驱动）：只产出“一段话说完了”事件。

    语音段一关闭，就说明说话人已经停了 min_silence 秒——比等服务端
    min_turn_silence + partial 停更 3 秒的旧兜底快得多。模型文件或 sherpa
    库缺失时 available=False，界面层自动回退 4.7 的能量兜底，绝不更差。
    """

    def __init__(self, logger):
        self.log = logger
        self.available = False
        self.last_end_at = 0.0
        self.segments = 0
        self._vad = None
        self._lock = threading.Lock()
        self._errors = 0
        try:
            import sherpa_onnx
            path = _find_model_file('silero_vad.onnx')
            if path is None:
                self.log.info('本地 VAD 未启用：找不到 silero_vad.onnx 模型文件')
                return
            config = sherpa_onnx.VadModelConfig()
            config.silero_vad.model = str(path)
            config.silero_vad.threshold = 0.5
            config.silero_vad.min_silence_duration = 0.35
            config.silero_vad.min_speech_duration = 0.2
            config.silero_vad.window_size = 512
            config.silero_vad.max_speech_duration = 60.0
            config.sample_rate = TARGET_RATE
            config.num_threads = 1
            config.provider = 'cpu'
            if not config.validate():
                self.log.warning('本地 VAD 配置校验未通过，回退能量兜底')
                return
            self._vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)
            self.available = True
            self.log.info('本地 VAD 已启用（Silero）：%s', path)
        except Exception as exc:
            self.log.info('本地 VAD 不可用，回退能量兜底：%s', exc)

    def feed(self, pcm_bytes):
        if not self.available or np is None:
            return
        try:
            samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if samples.size == 0:
                return
            with self._lock:
                self._vad.accept_waveform(samples)
                ended = False
                while not self._vad.empty():
                    self._vad.pop()
                    ended = True
            if ended:
                self.segments += 1
                self.last_end_at = time.time()
        except Exception:
            self._errors += 1
            if self._errors >= 3:
                self.available = False
                self.log.warning('本地 VAD 连续出错，已停用并回退能量兜底')


def _smart_turn_mel_filter_bank(sr=16000, n_fft=400, n_mels=80, fmin=0.0, fmax=8000.0):
    """Whisper 的 slaney mel 滤波器组（纯 numpy 复刻，与官方特征提取逐值一致）。"""

    def hz_to_mel(f):
        f = np.asarray(f, dtype=np.float64)
        return np.where(f < 1000.0, f / (200.0 / 3.0),
                        15.0 + np.log(np.maximum(f, 1e-10) / 1000.0) / (np.log(6.4) / 27.0))

    def mel_to_hz(m):
        m = np.asarray(m, dtype=np.float64)
        return np.where(m < 15.0, m * (200.0 / 3.0),
                        1000.0 * np.exp((np.log(6.4) / 27.0) * (m - 15.0)))

    mel_points = np.linspace(hz_to_mel(fmin), hz_to_mel(fmax), n_mels + 2)
    hz_points = mel_to_hz(mel_points)
    fft_freqs = np.linspace(0, sr / 2, n_fft // 2 + 1)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float64)
    for i in range(n_mels):
        left, center, right = hz_points[i], hz_points[i + 1], hz_points[i + 2]
        up = (fft_freqs - left) / max(center - left, 1e-10)
        down = (right - fft_freqs) / max(right - center, 1e-10)
        fb[i] = np.maximum(0.0, np.minimum(up, down))
    enorm = 2.0 / (hz_points[2:n_mels + 2] - hz_points[:n_mels])
    fb *= enorm[:, None]
    return fb.astype(np.float32)


class SmartTurnDetector:
    """语义断句检测器（Pipecat Smart Turn v3.2，BSD-2-Clause，8MB INT8 ONNX）。

    输入段尾往前最多 8 秒 16k 单声道音频，输出 P(说话人已说完)。只看声学
    韵律，不看文本。预处理复刻官方 WhisperFeatureExtractor(chunk_length=8,
    do_normalize=True)：零均值单位方差归一化 + log-mel[80,800]，已与
    transformers 参考实现逐值核对（最大差 1e-6）。模型文件或 onnxruntime
    缺失、连续出错时 available=False，调用方回退普通断句，绝不更差。
    probability 由后台预判线程调用（同一时刻至多一个），ORT session
    并发 Run 安全；内部状态仅错误计数，竞态无害。
    """

    WINDOW_SAMPLES = 8 * TARGET_RATE

    def __init__(self, logger):
        self.log = logger
        self.available = False
        self._session = None
        self._mel_fb = None
        self._window = None
        self._errors = 0
        try:
            if np is None:
                self.log.info('语义断句未启用：缺少 numpy')
                return
            import onnxruntime as ort
            path = _find_model_file(SMART_TURN_MODEL_FILE)
            if path is None:
                self.log.info('语义断句未启用：找不到 %s 模型文件', SMART_TURN_MODEL_FILE)
                return
            so = ort.SessionOptions()
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.inter_op_num_threads = 1
            so.intra_op_num_threads = 4
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._session = ort.InferenceSession(
                str(path), sess_options=so, providers=['CPUExecutionProvider'])
            self._mel_fb = _smart_turn_mel_filter_bank()
            self._window = np.hanning(401)[:-1].astype(np.float32)
            self.available = True
            self.log.info('语义断句已启用（Smart Turn v3.2）：%s', path)
        except Exception as exc:
            self.log.info('语义断句不可用，回退普通断句：%s', exc)

    def _log_mel(self, audio):
        a = audio.astype(np.float32)
        a = (a - a.mean()) / np.sqrt(a.var() + 1e-7)
        n_fft, hop = 400, 160
        padded = np.pad(a, n_fft // 2, mode='reflect')
        n_frames = 1 + (len(padded) - n_fft) // hop
        strides = (padded.strides[0] * hop, padded.strides[0])
        frames = np.lib.stride_tricks.as_strided(
            padded, shape=(n_frames, n_fft), strides=strides)
        frames = np.ascontiguousarray(frames) * self._window
        spec = np.fft.rfft(frames, n=n_fft, axis=1)
        power = (spec.real ** 2 + spec.imag ** 2).T[:, :-1]
        mel = self._mel_fb @ np.ascontiguousarray(power)
        log_spec = np.log10(np.maximum(mel, 1e-10))
        log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
        return ((log_spec + 4.0) / 4.0).astype(np.float32)

    def probability(self, samples):
        """P(已说完)；不可用或出错返回 None（调用方按普通断句走）。"""

        if not self.available:
            return None
        try:
            a = np.asarray(samples, dtype=np.float32).ravel()
            if len(a) > self.WINDOW_SAMPLES:
                a = a[-self.WINDOW_SAMPLES:]
            elif len(a) < self.WINDOW_SAMPLES:
                a = np.pad(a, (self.WINDOW_SAMPLES - len(a), 0))
            feats = self._log_mel(a)[None]
            out = self._session.run(None, {'input_features': feats})[0]
            self._errors = 0
            return float(out.ravel()[0])
        except Exception:
            self._errors += 1
            if self._errors >= 3:
                self.available = False
                self.log.warning('语义断句连续出错，已停用并回退普通断句')
            return None


class SpectralDenoiser:
    """轻量频谱门降噪（纯 numpy）：专压空调/风扇/电流声这类稳态噪声。

    512 点 STFT、50% 重叠；噪声谱只在非语音帧更新（能量门判断），
    增益 = max(1 - 1.3 * 噪声谱/信号谱, 0.22)，再做跨帧平滑防“音乐噪声”。
    代价是约 16ms 延迟。任何异常都直通原音频，绝不让降噪拖垮采集链路。
    """

    FRAME = 512
    HOP = 256

    def __init__(self, logger):
        self.log = logger
        self.enabled = np is not None
        self._in = np.zeros(0, dtype=np.float32) if np is not None else None
        self._ola = np.zeros(self.FRAME, dtype=np.float32) if np is not None else None
        self._win = np.hanning(self.FRAME).astype(np.float32) if np is not None else None
        self._noise = None
        self._gain = None
        self._noise_rms = 0.004
        self._errors = 0

    def process(self, pcm_bytes):
        if not self.enabled:
            return pcm_bytes
        try:
            x = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if x.size == 0:
                return pcm_bytes
            self._in = np.concatenate([self._in, x])
            out = []
            while len(self._in) >= self.FRAME:
                frame = self._in[:self.FRAME]
                self._in = self._in[self.HOP:]
                out.append(self._process_frame(frame))
            if not out:
                return b''
            y = np.concatenate(out)
            return (np.clip(y, -0.99, 0.99) * 32767.0).astype(np.int16).tobytes()
        except Exception:
            self._errors += 1
            if self._errors >= 3:
                self.enabled = False
                self.log.warning('降噪连续出错，已自动关闭（音频直通）')
            return pcm_bytes

    def _process_frame(self, frame):
        spec = np.fft.rfft(frame * self._win)
        power = spec.real ** 2 + spec.imag ** 2 + 1e-12
        rms = float(np.sqrt(np.mean(frame ** 2)))
        if self._noise is None:
            self._noise = power.copy()
        else:
            # 噪声底跟踪：比当前帧明显安静才算“底”，慢涨快跌。
            if rms < self._noise_rms:
                self._noise_rms = max(0.0005, rms)
            elif rms < self._noise_rms * 1.02:
                self._noise_rms = self._noise_rms * 0.999 + rms * 0.001
            # 只在非语音帧更新噪声谱：语音帧的能量不能学进噪声里。
            if rms < max(self._noise_rms * 2.2, 0.004):
                self._noise = 0.92 * self._noise + 0.08 * power
        gain = np.clip(1.0 - 1.3 * (self._noise / power), 0.22, 1.0)
        if self._gain is None:
            self._gain = gain
        else:
            self._gain = 0.65 * self._gain + 0.35 * gain
        y = np.fft.irfft(spec * self._gain, n=self.FRAME) * self._win
        self._ola = self._ola + y.astype(np.float32)
        result = self._ola[:self.HOP].copy()
        self._ola = np.concatenate([self._ola[self.HOP:], np.zeros(self.HOP, dtype=np.float32)])
        return result


class AudioRing:
    '''限长环形缓冲：超限丢最旧帧，保证延迟不随时间增长。'''

    def __init__(self, max_seconds=20.0, rate=TARGET_RATE):
        self.rate = rate
        self.max_bytes = int(max_seconds * rate * 2)
        self._items = deque()
        self._bytes = 0
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self.dropped = 0

    def put(self, data):
        if not data:
            return
        with self._cv:
            self._items.append(data)
            self._bytes += len(data)
            while self._bytes > self.max_bytes and self._items:
                old = self._items.popleft()
                self._bytes -= len(old)
                self.dropped += 1
            self._cv.notify()

    def get(self, timeout=0.2):
        with self._cv:
            if not self._items:
                self._cv.wait(timeout)
            if not self._items:
                return
            data = self._items.popleft()
            self._bytes -= len(data)
            return data

    def clear(self):
        with self._cv:
            self._items.clear()
            self._bytes = 0
            self.dropped = 0

    def buffered_seconds(self):
        '''4.7：当前积压的音频秒数（重连时判断要不要丢弃旧音频用）。'''

        with self._lock:
            return self._bytes / float(self.rate * 2)


_RESAMPLE_CACHE = {}


def _resample_grid(n_in, n_out):
    '''4.7：缓存 np.interp 的索引网格。音频回调每 50ms 一帧、长度基本固定，
    原来每帧都新建 linspace/arange 两条数组；缓存后回调里只剩真正的插值计算。'''

    key = (n_in, n_out)
    hit = _RESAMPLE_CACHE.get(key)
    if hit is None:
        if len(_RESAMPLE_CACHE) > 8:
            _RESAMPLE_CACHE.clear()
        hit = (np.linspace(0, n_in - 1, n_out), np.arange(n_in, dtype=np.float64))
        _RESAMPLE_CACHE[key] = hit
    return hit


def to_pcm16_mono(raw, src_rate, channels, target=TARGET_RATE):
    '''任意采样率/声道数的 int16 原始流 → 16k 单声道 int16 字节流。'''

    if not raw:
        return b''
    if src_rate == target and channels == 1:
        return raw
    if np is not None:
        arr = np.frombuffer(raw, dtype=np.int16)
        if channels > 1:
            usable = arr.size - arr.size % channels
            arr = arr[:usable].reshape(-1, channels).mean(axis=1)
        if src_rate != target and arr.size:
            n = int(round(arr.size * target / src_rate))
            if n <= 0:
                return b''
            idx, xp = _resample_grid(arr.size, n)
            arr = np.interp(idx, xp, arr)
        return arr.astype(np.int16).tobytes()
    step = max(1, int(round(src_rate / target)))
    arr = memoryview(raw).cast('h')
    if channels > 1:
        frames = arr[::channels]
    else:
        frames = arr
    return frames[::step].tobytes()

def cjk_chars(text):
    '''数一段文本里有多少汉字——中文没有空格，这是它唯一的"长度"。'''

    return len(re.findall('[一-鿿]', text or ''))

def text_overlap(a, b):
    '''两段文本的词集重合度（0~1）。用来判断是不是“同一句话的另一个版本”。

    AssemblyAI 对同一段音频经常先给一版、再给修订版（“…I worked my ass off…”
    后面又来 “…You're not a real lawyer…”），两边词序对不上，前缀比较会失灵。
    '''

    words_a = re.findall(r'[a-z0-9]+', (a or '').lower())
    words_b = re.findall(r'[a-z0-9]+', (b or '').lower())
    if not words_a or not words_b:
        chars_a = set(re.findall(r'[\u4e00-\u9fff]', (a or '')))
        chars_b = set(re.findall(r'[\u4e00-\u9fff]', (b or '')))
        if not chars_a or not chars_b:
            return 0.0
        return len(chars_a & chars_b) / min(len(chars_a), len(chars_b))
    sa, sb = set(words_a), set(words_b)
    return len(sa & sb) / min(len(sa), len(sb))


def pcm_peak(raw):
    '''int16 PCM 的峰值（0–1），用于判断麦克风到底有没有声音。'''

    if not raw or np is None:
        return 0.0
    try:
        arr = np.frombuffer(raw, dtype=np.int16)
        if arr.size == 0:
            return 0.0
    except Exception:
        return 0.0
    return float(np.abs(arr).max()) / 32768.0

MIC_NAME_HINTS = ('麦克风', 'microphone', 'mic', '阵列', 'array')
MIC_NAME_EXCLUDE = ('cable', 'vb-audio', 'virtual', 'stereo', '立体声', 'line in', 'wave out',
                    'sound mapper', '声音映射器', 'microsoft', 'primary sound', '主声音捕获')
MIC_HINT_RE = re.compile(r'(麦克风|microphone|\bmic\b|阵列|array)', re.I)


def measure_input_signal(device_index, seconds=0.55, exclusive=False):
    '''短采样测一路输入的 RMS；打不开或全静音返回 0.0。

    用 RawInputStream（回调模式），WASAPI 不支持阻塞式 read，会报 -9999。
    exclusive=True 时走 WASAPI 独占模式：本机这台阵列在共享模式下被音频引擎
    “处理”到只剩 0.0002（独占是 0.0245，差约 120 倍），扫描必须两种模式都测。
    '''

    if sd is None or np is None:
        return 0.0
    try:
        info = sd.query_devices(device_index)
        rate = int(info.get('default_samplerate') or 48000)
        levels = []

        def _cb(indata, frames, time_info, status):
            try:
                x = np.frombuffer(bytes(indata), dtype=np.int16).astype(np.float32) / 32768.0
                if x.size:
                    levels.append(float(np.sqrt((x ** 2).mean())))
            except Exception:
                pass

        extra = sd.WasapiSettings(exclusive=True) if exclusive else None
        with sd.RawInputStream(samplerate=rate, channels=1, dtype='int16',
                               blocksize=max(64, int(rate * 0.1)), device=device_index,
                               callback=_cb, extra_settings=extra):
            time.sleep(seconds)
        if not levels:
            return 0.0
        # 取偏高部分的中位数：避开开头/结尾静音，又不被单个爆音带偏。
        part = levels[max(0, len(levels) // 3):]
        part = sorted(part or levels)
        return float(part[len(part) // 2])
    except Exception:
        return 0.0


def find_working_microphone(exclude_pairs=(), seconds=0.5, min_rms=0.0006):
    '''把系统里的输入端点逐个测一遍，返回信号最强的一路 (name, host, rms)。

    同一个麦克风在不同 host API 下拿到的信号可能差 20 倍（WASAPI 拿到的是未处理声道、
    MME 才是系统混音后的信号），所以按 (名字, host) 组合逐个测，不能只测一次名字。
    '''

    if sd is None or np is None:
        return None
    seen = set()
    best = None
    try:
        devices = list(sd.query_devices())
    except Exception:
        return None
    skip = {(str(n or ''), str(h or '')) for n, h in (exclude_pairs or ())}
    for idx, d in enumerate(devices):
        if int(d.get('max_input_channels') or 0) <= 0:
            continue
        name = str(d.get('name') or '')
        low = name.lower()
        if not name or any(k in low for k in MIC_NAME_EXCLUDE):
            continue
        if not MIC_HINT_RE.search(name):
            continue
        try:
            host = str(sd.query_hostapis(d['hostapi'])['name'])
        except Exception:
            host = ''
        if host == 'Windows WDM-KS':
            continue
        if (name, host) in seen:
            continue
        seen.add((name, host))
        if (name, host) in skip:
            continue
        rms = measure_input_signal(idx, seconds)
        if host == 'Windows WASAPI':
            # 独占模式绕开 Windows 音频引擎；本机共享模式只剩 0.0002，独占有 0.0245。
            rms = max(rms, measure_input_signal(idx, seconds, exclusive=True))
        if rms < min_rms:
            # 低于约 -64 dBFS 视为没有真实信号（虚拟映射器、被拔掉的插孔都是这种）
            continue
        if best is None or rms > best[2]:
            best = (name, host, rms)
    return best


class MicCapture:
    '''麦克风采集：按设备原生采样率打开，再降到 16k 单声道。

    3.1.4 起做了三件事，针对“有时完全没声音”：
    - 同名设备优先 WASAPI（MME 在设备切换/休眠后容易假死，流还 active 但不再回调）；
    - int16 打不开时自动试单声道 / 48k / float32，并把实际设备写进日志；
    - 回调里记电平、帧数和最后一次有声时间，界面据此显示“电平 / 无信号”。
    '''

    HOST_PRIORITY = {'Windows WASAPI': 0, 'Windows DirectSound': 1, 'MME': 2, 'Windows WDM-KS': 3}
    def __init__(self, device_name, on_bytes, logger, prefer_host=''):
        self.device_name = device_name
        self.prefer_host = prefer_host
        self.on_bytes = on_bytes
        self.log = logger
        self.stream = None
        self.rate = TARGET_RATE
        self.channels = 1
        self.dtype = 'int16'
        self.level = 0.0
        self.last_frame_at = 0.0
        self.last_loud_at = 0.0
        self.frames = 0
        self.errors = 0
        self.status_notes = 0
        self.used_device_name = ''
        self.used_host = ''
        self.exclusive = False
        self.probe_peak = 0.0
        self.fallback_used = False
        # 软件自适应增益：本机麦克风增益很低（大声说话峰值只有 0.007），
        # 直接送云端等于送静音，识别器什么都听不到。
        self.gain = 1.0
        self.noise_floor = 0.0

    def _host_name(self, device_index):
        try:
            info = sd.query_devices(device_index)
            return str(sd.query_hostapis(info['hostapi'])['name'])
        except Exception:
            return ''

    def _candidates(self):
        devices = list(sd.query_devices())
        chosen = []
        wanted = (self.device_name or '').strip()
        if wanted:
            exact = [(i, d) for i, d in enumerate(devices) if d['max_input_channels'] > 0 if d['name'] == wanted]
            if not exact:
                exact = [(i, d) for i, d in enumerate(devices) if d['max_input_channels'] > 0 if d['name'].startswith(wanted) or wanted.startswith(d['name'])]
            exact.sort(key=(lambda p: self.HOST_PRIORITY.get(self._host_name(p[0]), 9)))
            if self.prefer_host:
                # 自检选出来的 host 排最前：同一麦克风不同 host 的信号可能差一个数量级。
                exact.sort(key=(lambda p: 0 if self._host_name(p[0]) == self.prefer_host else 1))
            chosen.extend(exact[:4])
        try:
            default_info = sd.query_devices(kind='input')
            default_index = int(default_info.get('index', -1))
            if default_info.get('name'):
                same = [(i, d) for i, d in enumerate(devices)
                     if d['max_input_channels'] > 0
                     if d['name'] == default_info['name']]
                same.sort(key=(lambda p: self.HOST_PRIORITY.get(self._host_name(p[0]), 9)))
                chosen.extend(same[:2])
            if default_index >= 0:
                chosen.append((default_index, default_info))
        except Exception as exc:
            self.log.debug('取默认输入设备失败：%s', exc)
        seen = set()
        unique = []
        for idx, info in chosen:
            if idx in seen:
                continue
            seen.add(idx)
            unique.append((idx, info))
        return unique

    def _formats(self, info):
        rate = int(info.get('default_samplerate') or TARGET_RATE)
        max_ch = max(1, int(info.get('max_input_channels') or 1))
        ch = min(2, max_ch)
        formats = [(rate, ch, 'int16'), (rate, 1, 'int16')]
        if rate != 48000:
            formats.append((48000, 1, 'int16'))
        if np is not None:
            formats.append((rate, ch, 'float32'))
        return formats

    def _probe(self, seconds=0.5):
        '''开流后静听一小段，返回这段时间内的峰值电平。'''

        self.probe_peak = 0.0
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(0.05)
        return float(getattr(self, 'probe_peak', 0.0) or 0.0)

    def start(self):
        if sd is None:
            raise RuntimeError('缺少 sounddevice，请先 pip install sounddevice')
        candidates = self._candidates()
        if not candidates:
            raise RuntimeError('没有找到任何可用的麦克风输入设备')
        wanted = (self.device_name or '').strip()
        last_error = None
        opener = None
        best_peak = -1.0
        for index, info in candidates:
            host = self._host_name(index)
            modes = [False]
            if host == 'Windows WASAPI':
                # 独占优先：这台机器的阵列在共享模式下被音频引擎处理到只剩 0.00003，
                # 独占能拿到 0.034（差约一千倍）。独占打不开（被通话软件占用）才退回共享。
                modes = [True, False]
            for rate, channels, dtype in self._formats(info):
                for exclusive in modes:
                    try:
                        self._open(index, info, rate, channels, dtype, exclusive)
                    except Exception as exc:
                        last_error = exc
                        self.stop()
                        continue
                    peak = self._probe()
                    if peak >= 0.0015:
                        self.fallback_used = bool(wanted) and info.get('name') != wanted
                        self.used_device_name = str(info.get('name') or '')
                        self.used_host = host
                        self.log.info('麦克风采集：%s [%s]%s @ %s Hz / %s ch / %s（试听峰值 %.4f）',
                                      self.used_device_name, self.used_host, '·独占' if exclusive else '',
                                      self.rate, self.channels, self.dtype, peak)
                        if self.fallback_used:
                            self.log.warning('选定设备「%s」未找到，已回退到「%s」', wanted, self.used_device_name)
                        return
                    self.log.info('试听峰值 %.5f 偏低：%s [%s]%s', peak, info.get('name'), host,
                                  '·独占' if exclusive else '')
                    if peak > best_peak:
                        best_peak = peak
                        opener = (index, info, rate, channels, dtype, exclusive, host)
                    self.stop()
        if opener is not None:
            index, info, rate, channels, dtype, exclusive, host = opener
            self._open(index, info, rate, channels, dtype, exclusive)
            self.fallback_used = bool(wanted) and info.get('name') != wanted
            self.used_device_name = str(info.get('name') or '')
            self.used_host = host
            self.log.warning('麦克风全部组合电平都偏低，暂用 %s [%s]%s（峰值 %.5f）',
                             self.used_device_name, self.used_host, '·独占' if exclusive else '', best_peak)
            return
        raise RuntimeError(f'无法打开麦克风：{last_error}')

    def _apply_agc(self, pcm_bytes):
        '''自适应增益 + 噪声门：低增益麦克风拉到可用电平，静音段保持安静。

        实测这类笔记本阵列大声播放 1kHz 峰值只有 0.007（正常麦克风 0.3+），
        云端等于收到静音。这里按“语音块峰值”把增益拉到 0.45 目标，
        噪声块（低于噪声底 4 倍）不放大，避免把底噪灌给识别器造成幻听。
        '''

        if np is None:
            return pcm_bytes
        try:
            x = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if x.size == 0:
                return pcm_bytes
            peak = float(np.abs(x).max())
            rms = float(np.sqrt((x ** 2).mean()))
            if not self.noise_floor:
                self.noise_floor = max(rms, 1e-7)
            else:
                self.noise_floor = min(rms, self.noise_floor * 0.97 + rms * 0.03)
                self.noise_floor = max(self.noise_floor, 1e-7)
            gate = max(self.noise_floor * 3.0, 0.00015)
            if peak < gate:
                # 纯噪声/静音：轻压一下，别把底噪放大成“说话”
                y = np.clip(x * 0.5, -0.96, 0.96)
                return (y * 32767.0).astype(np.int16).tobytes()
            want = 0.35 / peak
            want = max(1.0, min(60.0, want))
            rate_up, rate_down = 0.30, 0.06
            self.gain += (want - self.gain) * (rate_up if want > self.gain else rate_down)
            if self.gain <= 1.02:
                self.gain = 1.0
                return pcm_bytes
            y = np.clip(x * self.gain, -0.96, 0.96)
            return (y * 32767.0).astype(np.int16).tobytes()
        except Exception:
            return pcm_bytes

    def _open(self, index, info, rate, channels, dtype, exclusive=False):
        self.rate = rate
        self.channels = channels
        self.dtype = dtype
        self.exclusive = bool(exclusive)
        blocksize = max(64, int(rate * 0.05))
        self.last_frame_at = time.time()
        self.last_loud_at = time.time()
        self.probe_peak = 0.0
        def _cb(indata, frames, time_info, status):
            now = time.time()
            self.last_frame_at = now
            self.frames += frames
            if status:
                self.status_notes += 1
                if self.status_notes <= 8:
                    self.log.debug('音频状态：%s', status)
            try:
                data = bytes(indata)
                if self.dtype == 'float32' and np is not None:
                    arr = np.frombuffer(data, dtype=np.float32)
                    data = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
                pcm = to_pcm16_mono(data, self.rate, self.channels)
                pcm = self._apply_agc(pcm)
                self.level = max(pcm_peak(pcm), self.level * 0.7)
                if self.level > self.probe_peak:
                    self.probe_peak = self.level
                if self.level >= 0.02:
                    self.last_loud_at = now
                self.on_bytes(pcm)
            except Exception as exc:
                self.errors += 1
                if self.errors <= 8:
                    self.log.warning('音频回调异常（第 %s 次）：%s', self.errors, exc)
                    return
                return

        extra = sd.WasapiSettings(exclusive=True) if self.exclusive else None
        self.stream = sd.RawInputStream(samplerate=rate, channels=channels, dtype=dtype, blocksize=blocksize,
                                       device=index, callback=_cb, extra_settings=extra)
        self.stream.start()
        if not getattr(self.stream, 'active', True):
            raise RuntimeError('音频流没有进入 active 状态')

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    @property
    def stream_active(self):
        return self.stream is not None and bool(getattr(self.stream, 'active', False))


class LoopbackCapture:
    '''系统声音（WASAPI 环回）：线上通话里对方的声音也能进字幕。'''

    def __init__(self, on_bytes, logger):
        self.on_bytes = on_bytes
        self.log = logger
        self.pa = None
        self.stream = None
        self.rate = 48000
        self.channels = 2
        self.level = 0.0
        self.last_frame_at = 0.0
        self.last_loud_at = 0.0
        self.frames = 0
        self.errors = 0
        self.used_device_name = '系统声音'
        self.used_host = 'WASAPI 环回'
        self.fallback_used = False

    def start(self):
        if pyaudio_lb is None:
            raise RuntimeError('系统声音采集需要 pyaudiowpatch：pip install pyaudiowpatch\n（也可以改用「立体声混音 / Stereo Mix」设备，在输入源里选麦克风）')
        self.pa = pyaudio_lb.PyAudio()
        try:
            wasapi = self.pa.get_host_api_info_by_type(pyaudio_lb.paWASAPI)
            device = self.pa.get_device_info_by_index(wasapi['defaultOutputDevice'])
            if not device.get('isLoopbackDevice'):
                for candidate in self.pa.get_loopback_device_info_generator():
                    if device['name'] in candidate['name']:
                        device = candidate
                        break
            self.rate = int(device['defaultSampleRate'])
            self.channels = max(1, int(device['maxInputChannels']))
            frames = max(256, int(self.rate * 0.05))
            self.stream = self.pa.open(format=pyaudio_lb.paInt16, channels=self.channels, rate=self.rate, input=True, frames_per_buffer=frames, input_device_index=device['index'], stream_callback=self._cb)
            self.used_device_name = str(device.get('name') or '系统声音')
            self.last_frame_at = time.time()
            self.last_loud_at = time.time()
            self.log.info('环回采集：%s @ %s Hz / %s ch', device.get('name'), self.rate, self.channels)
        except Exception:
            self.stop()
            raise

    def _cb(self, in_data, frame_count, time_info, status):
        self.last_frame_at = time.time()
        self.frames += frame_count
        try:
            self.level = max(pcm_peak(in_data), self.level * 0.7)
            if self.level >= 0.01:
                self.last_loud_at = time.time()
            self.on_bytes(to_pcm16_mono(in_data, self.rate, self.channels))
        except Exception as exc:
            self.errors += 1
            if self.errors <= 8:
                self.log.debug('环回回调异常：%s', exc)
        return None, pyaudio_lb.paContinue

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.pa is not None:
            try:
                self.pa.terminate()
            except Exception:
                pass
            self.pa = None


def list_input_devices():
    names = ['（系统默认）']
    if sd is None:
        return names
    try:
        for dev in sd.query_devices():
            if dev['max_input_channels'] > 0 and dev['name'] not in names:
                names.append(dev['name'])
    except Exception:
        pass
    return names

SYSTEM_PROMPT = '你是实时同传翻译。把用户给出的英文口语译成简体中文，要求：\n1) 只输出译文本身，不要解释、不要加「译文：」、不要加引号或代码块；\n2) 保持原意与语气，口语可以顺一点，但不得增删信息；\n3) 术语按「术语对照」翻译，专有名词、编号、型号保持原样；\n4) 原文是片段、没有主语时，按上下文补全省略成分，不要臆造新的内容。'
SYSTEM_PROMPT_ZH2EN = 'You are a live conference interpreter. Translate the Chinese speech into natural, professional spoken English. Rules:\n1) Output the translation only — no explanations, no "Translation:" prefix, no quotes, no code blocks;\n2) Preserve the original meaning and tone; smooth conversational phrasing is fine, but never add or drop information;\n3) Use the provided terminology glossary when given; keep codes, model numbers and proper nouns unchanged;\n4) If the source is a fragment or omits the subject, reconstruct it from context without inventing new content.'


def detect_direction(text, direction='自动检测（中英互译）'):
    '''返回 'en2zh' 或 'zh2en'。自动检测按中文字符占比，中文多就译成英文。'''

    if direction == '英文 → 中文':
        return 'en2zh'
    if direction == '中文 → 英文':
        return 'zh2en'
    text = text or ''
    zh = len(re.findall('[一-鿿]', text))
    latin = len(re.findall('[A-Za-z]', text))
    if zh == 0 and latin == 0:
        return 'en2zh'
    return 'zh2en' if zh * 2 >= latin else 'en2zh'


def build_messages(text, context, hits, direction='自动检测（中英互译）'):
    mode = detect_direction(text, direction)
    reverse = mode == 'zh2en'
    lines = []
    if hits:
        lines.append('术语对照（必须优先采用）：' if not reverse else 'Terminology glossary (must follow):')
        lines.extend((f'{zh} → {en}' if reverse else f'{en} → {zh}') for en, zh in hits)
    if context:
        lines.append('上文参考（原文 / 译文，仅供理解，不要翻译它们）：' if not reverse else 'Context (source / translation, for understanding only — do NOT translate these):')
        for en, zh in context:  # 4.7：上下文长度只由 _context() 按配置切，这里不再硬砍 3 对
            lines.append(f'- {en} / {zh}')
    lines.append('待翻译（只译这一段）：' if not reverse else 'Translate this segment only:')
    lines.append(text.strip())
    prompt = SYSTEM_PROMPT_ZH2EN if reverse else SYSTEM_PROMPT
    return [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': '\n'.join(lines)}]

MT_TASK_ZH = '把下面这段英文翻译成中文，只输出译文，不要解释。'
MT_TASK_EN = ('Translate the following Chinese into natural spoken English. '
              'Output the translation only, no explanation.')


def is_mt_model(name):
    '''腾讯混元翻译模型（hy-mt* / hunyuan-mt）判定（4.5）。

    它的 GGUF 模板是裸模板（只有 prompt，没有 chat 角色标记）：把 system+user 发给它，
    会被拼成一大段带角色字样的文本，实测首字从 0.06 秒掉到 4.96 秒、译文也变差。
    所以这类模型必须压成"一条 user 指令"。
    '''

    n = (name or '').lower()
    return n.startswith('hy-mt') or 'hunyuan-mt' in n


def build_flat_prompt(text, context, hits, direction='自动检测（中英互译）'):
    '''专用翻译模型的单段 prompt：只有一句指令 + 正文。

    这个模型的裸模板会把 prompt 里任何"说明性内容"当成待译文本：
      - 带「上文参考」→ 3/3 次把上文连正文一起复述（单行/多行/中英文都试过）；
      - 带「术语（必须采用）：deadline → 截止时间」→ 实机字幕里真的出现了
        "术语（必须采用）：deadline → 截止时间 哦，好的……" 与
        "Glossary (must follow): deadline → deadline Uh, yes……"。
    所以上下文和术语表都不发，只发"指令 + 正文"。术语准确度交给模型本身
    （它是翻译专用模型，常见术语不给表也能译对）。
    '''

    reverse = detect_direction(text, direction) == 'zh2en'
    head = MT_TASK_EN if reverse else MT_TASK_ZH
    return [{'role': 'user', 'content': head + '\n\n' + text.strip()}]


MT_ECHO_HEADS = ('术语', '术语对照', 'Glossary', 'Terminology',
                 '把下面这段英文', 'Translate the following Chinese')
_MT_ECHO_HEAD_RE = re.compile(
    r'^(?:术语[^：:\n]{0,16}[：:]|术语对照[^：:\n]{0,16}[：:]|Glossary[^：:\n]{0,24}[：:]|Terminology[^：:\n]{0,24}[：:])',
    re.I)
_MT_ECHO_TASK_RE = re.compile(
    r'^(?:把下面这段英文翻译成中文|Translate the following Chinese)[^\n]*\n*', re.I)
_MT_TERM_PAIR_RE = re.compile(r'[^\s；;，,→]+ *→ *[^\s；;，,→]+[；;]? *')


def _mt_echo_pending(s):
    '''还在吐 prompt 前缀吗（"术" / "术语（必" / "Glossary (must"）：是就先不上屏。'''

    if len(s) > 20 or '：' in s or ':' in s or '→' in s:
        return False
    return any(s.startswith(h) or h.startswith(s) for h in MT_ECHO_HEADS)


def strip_mt_echo(text, streaming=False):
    '''剥掉混元模型复述出来的 prompt 前缀（任务指令行 / 术语行 / 术语对），只留译文。

    即使 4.5 已经不给它发术语表，模型偶尔仍会自己编出 "术语（必须采用）：…" 开头；
    这里做一道兜底。streaming=True 时对"还没吐完的前缀"返回空串，
    免得字幕上闪一下 "术语（必" 这种半截 prompt。
    '''

    t = text or ''
    s = t.lstrip()
    if not s:
        return '' if streaming else t
    if streaming and _mt_echo_pending(s):
        return ''
    for _ in range(3):
        m = _MT_ECHO_TASK_RE.match(s)
        if m:
            s = s[m.end():].lstrip()
            continue
        m = _MT_ECHO_HEAD_RE.match(s)
        if m:
            rest = s[m.end():]
            while True:
                pm = _MT_TERM_PAIR_RE.match(rest.lstrip())
                if not pm:
                    break
                rest = rest.lstrip()[pm.end():]
            s = rest.lstrip()
            continue
        break
    if streaming and _mt_echo_pending(s):
        return ''
    return s


def clean_translation(output):
    text = (output or '').strip()
    if not text:
        return ''
    if text.startswith('```'):
        text = re.sub('```[a-zA-Z]*', '', text).replace('```', '').strip()
    text = text.strip('`').strip()
    text = ZH_LABEL_RE.sub('', text).strip()
    text = text.strip().strip('"“”').strip()
    text = re.sub('[ \\t]+', ' ', text)
    return text.strip()

class Translator:
    '''本地 Ollama（/api/chat）与任意 OpenAI 兼容端点共用一套调用逻辑。'''

    def __init__(self, cfg, glossary, logger):
        self.cfg = cfg
        self.glossary = glossary
        self.log = logger
        self.session = requests.Session() if requests else None
        self.local_session = requests.Session() if requests else None
        if self.local_session is not None:
            self.local_session.trust_env = False
        self.direct_session = requests.Session() if requests else None
        if self.direct_session is not None:
            self.direct_session.trust_env = False
        self._warmed = False
        self._warmed_model = ''
        self._sess_tls = threading.local()
        self._local_gpu_lock = threading.Lock()
        self._cloud_fails = 0
        self._cloud_down_until = 0.0
        self.temp_key = ''
        self.last_headers = {}

    def _local_session(self):
        '''每个线程独立的本地 Ollama 直连 Session，绕过系统代理且避免多线程池串扰。'''

        if requests is None:
            raise RuntimeError('缺少 requests')
        sess = getattr(self._sess_tls, 'local', None)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
            self._sess_tls.local = sess
        return sess

    def _cloud_session(self):
        if requests is None:
            raise RuntimeError('缺少 requests')
        key = 'deepseek' if self.cfg.engine == 'DeepSeek' else 'cloud'
        sess = getattr(self._sess_tls, key, None)
        if sess is None:
            sess = requests.Session()
            if self.cfg.engine == 'DeepSeek':
                sess.trust_env = False
            self._sess_tls.__dict__[key] = sess
        return sess

    def _reset_cloud_session(self):
        '''请求失败后丢掉本线程的云端连接，下一次重连，别继续用脏连接。'''

        key = 'deepseek' if self.cfg.engine == 'DeepSeek' else 'cloud'
        sess = getattr(self._sess_tls, key, None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        self._sess_tls.__dict__[key] = None

    def _cloud_base(self):
        return CLOUD_BASE_URLS.get(self.cfg.engine, self.cfg.cloud_base_url)

    def _cloud_key(self):
        return self.temp_key or load_secret(cloud_key_file(self.cfg.engine))

    def _cloud_payload(self, messages, model, stream):
        payload = {'model': model, 'messages': messages, 'temperature': 0.0, 'max_tokens': 400, 'stream': stream}
        # DeepSeek 默认开启思考模式；实时翻译必须关掉，否则会多出大段 reasoning 和延迟。
        if self.cfg.engine == 'DeepSeek':
            payload['thinking'] = {'type': 'disabled'}
        return payload

    def _local_messages(self, text, messages, context, hits):
        '''本地 Ollama 用哪套 messages：混元翻译模型压成单段 prompt（4.5）。'''

        if not is_mt_model(getattr(self.cfg, 'ollama_model', '')):
            return messages
        return build_flat_prompt(text, context, hits, getattr(self.cfg, 'direction', '自动检测（中英互译）'))

    def translate(self, text, context, allow_fallback=True):
        hits = self.glossary.hits_text(text, getattr(self.cfg, 'direction', '自动检测（中英互译）'))
        messages = build_messages(text, context, hits, getattr(self.cfg, 'direction', '自动检测（中英互译）'))
        if self.cfg.engine in ('DeepSeek', 'Groq', 'OpenAI 兼容（自定义）'):
            base = self._cloud_base()
            try:
                return self._openai(messages, base, self.cfg.cloud_model), self.cfg.engine
            except Exception as exc:
                self.log.warning('%s 翻译失败：%s', self.cfg.engine, exc)
                if not allow_fallback or not self.cfg.cloud_fallback_local:
                    raise
                return self._ollama(self._local_messages(text, messages, context, hits)), 'ollama-fallback'
        return self._ollama(self._local_messages(text, messages, context, hits)), 'ollama'

    def test(self):
        '''测试必须走用户选中的引擎本身：不许悄悄回落到本地，否则测了等于没测。'''

        started = time.perf_counter()
        zh, used = self.translate('Please confirm the schedule before Friday.', [], allow_fallback=False)
        return zh, used, time.perf_counter() - started

    def _ollama_alive(self):
        '''本地模型在不在：用于云端断网时的自动降级判断。'''

        if requests is None:
            return False
        try:
            return self._local_session().get('http://127.0.0.1:11434/api/tags', timeout=1.2).status_code == 200
        except Exception:
            return False

    OLLAMA_URL = 'http://127.0.0.1:11434/api/chat'
    # 4.6：单句同传无需 2K 上下文，固定 512 显著减小 KV Cache 显存占用（4GB 显存友好）并加快 Prefill。
    # 4.7：提到 768。通用模型的 prompt 是「系统指令 + 术语 + 上下文 + 正文」，长句时
    # 512 会被正文挤爆、指令被截断；768 的 KV 增量对 1.8B/4B 模型都很小。
    # 实际占用由 _ollama_lines 在每次生成结束时检查 prompt_eval_count 并打日志验证。
    OLLAMA_CTX = 768
    OLLAMA_NUM_GPU = 99
    # 4.6.1：整句译文上限从 96 提到 160。96 token 约 70 个汉字，40~55 词的长句
    # 经常正好被截在句尾之前（用户看到的是“中文只翻了一半”）；一次截断还等于白烧一次生成。
    OLLAMA_NUM_PREDICT = 160
    # 实时行上限与整句一致（160）：48 时长句中文会被截在句尾前，而实时译文
    # 现在可能被直接定稿（_live_zh_complete），截断就成了最终译文不完整
    # （2026-12-13 实测）。final 一排队实时流立刻断开让 GPU 锁，上限抬高
    # 不拖慢整句翻译。
    OLLAMA_NUM_PREDICT_LIVE = 160

    def _ollama_payload(self, messages, stream, num_predict=None):
        # think=False 必给：qwen3.x 默认打开思考链，翻译会先吐上千字推理。
        # num_predict 按调用方给：整句 160，实时行 48；未传就按整句上限。
        npred = int(self.OLLAMA_NUM_PREDICT if num_predict is None else num_predict)
        return {'model': self.cfg.ollama_model, 'messages': messages, 'stream': stream, 'keep_alive': -1,
                'think': False,
                'options': {'temperature': 0.0, 'top_p': 0.9, 'num_predict': npred, 'num_ctx': self.OLLAMA_CTX, 'num_gpu': self.OLLAMA_NUM_GPU}}

    def warmup(self):
        '''把本地模型提前拉进显存。冷启动要 6~8 秒，预热后热态首字 0.15 秒。'''

        if getattr(self.cfg, 'engine', '') != '本地 Ollama' or requests is None:
            return
        model = self.cfg.ollama_model
        try:
            warm_msgs = ([{'role': 'user', 'content': MT_TASK_ZH + '\n\nPlease confirm the schedule before Friday.'}]
                         if is_mt_model(model) else [{'role': 'user', 'content': 'hi'}])
            payload = {'model': model, 'messages': warm_msgs,
                       'stream': False, 'keep_alive': -1,
                       'options': {'temperature': 0.0, 'num_predict': 1, 'num_ctx': self.OLLAMA_CTX, 'num_gpu': self.OLLAMA_NUM_GPU}}
            with self._local_gpu_lock:
                self._local_session().post(self.OLLAMA_URL, json=payload, timeout=(5.0, 120.0))
            self._warmed = True
            self._warmed_model = model
            self.log.info('本地模型预热完成：%s', model)
        except Exception as exc:
            self.log.warning('本地模型预热失败（不影响使用）：%s', exc)

    def _is_warmed(self):
        return self._warmed and self._warmed_model == getattr(self.cfg, 'ollama_model', '')

    def _ollama_lines(self, resp, mt, num_predict=None):
        '''4.7：消费一次 Ollama 流式响应，逐段 yield 累积译文。

        以前这段解析在 _ollama_stream 里写了两份（正常路径 + 冷启动重试），
        改一处漏一处；现在两条路径共用这一份。'''

        acc = ''
        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode('utf-8', 'replace')
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            piece = (obj.get('message') or {}).get('content') or ''
            if piece:
                acc += piece
                yield (strip_mt_echo(acc, True) if mt else acc)
            if obj.get('done'):
                # done_reason=length 就是被 num_predict 截断：中文会停在半句上，
                # 而且这次生成白烧。记一条日志，方便回头判断上限够不够。
                if obj.get('done_reason') == 'length':
                    self.log.warning('本地译文被 num_predict=%s 截断（源文 %d 字）',
                                     num_predict or self.OLLAMA_NUM_PREDICT, len(acc))
                # 4.7：记录本次 prompt 的 token 数，验证 num_ctx 是否够用（P2-4）。
                pec = obj.get('prompt_eval_count')
                if pec and pec > self.OLLAMA_CTX * 0.85:
                    self.log.warning('本地 prompt 已用 %s token，接近 num_ctx=%s，长句可能被截断',
                                     pec, self.OLLAMA_CTX)
                break

    def _ollama_stream(self, messages, num_predict=None):
        '''本地 Ollama 流式：首字 0.1~0.2 秒就上屏；单 GPU 串行加锁避免多路争抢排队。'''

        sess = self._local_session()
        payload = self._ollama_payload(messages, True, num_predict)
        model = getattr(self.cfg, 'ollama_model', '')
        mt = is_mt_model(model)
        timeout = max(self.cfg.translate_timeout, 60.0) if not self._is_warmed() else self.cfg.translate_timeout
        resp = None
        with self._local_gpu_lock:
            try:
                resp = sess.post(self.OLLAMA_URL, json=payload, stream=True, timeout=(5.0, timeout))
                if resp.status_code >= 400:
                    body = ' '.join((resp.text or '').split())[:200]
                    raise RuntimeError(f'Ollama HTTP {resp.status_code}：{body}')
                yield from self._ollama_lines(resp, mt, num_predict)
                self._warmed = True
                self._warmed_model = model
            except Exception:
                if not self._is_warmed():
                    self.log.warning('首次本地流式翻译未完成，按模型冷启动重试一次（120 秒）')
                    if resp is not None:
                        try:
                            resp.close()
                        except Exception:
                            pass
                    resp = sess.post(self.OLLAMA_URL, json=self._ollama_payload(messages, True, num_predict),
                                     stream=True, timeout=(5.0, 120.0))
                    yield from self._ollama_lines(resp, mt, num_predict)
                    self._warmed = True
                    self._warmed_model = model
                else:
                    raise
            finally:
                try:
                    if resp is not None:
                        resp.close()
                except Exception:
                    pass

    def _ollama(self, messages, num_predict=None):
        sess = self._local_session()
        payload = self._ollama_payload(messages, False, num_predict)
        model = getattr(self.cfg, 'ollama_model', '')
        timeout = max(self.cfg.translate_timeout, 60.0) if not self._is_warmed() else self.cfg.translate_timeout
        with self._local_gpu_lock:
            try:
                data = self._post(self.OLLAMA_URL, payload, timeout, session=sess)
            except Exception:
                if self._is_warmed():
                    raise
                self.log.warning('首次本地翻译未完成，按模型冷启动重试一次（120 秒）')
                data = self._post(self.OLLAMA_URL, payload, 120.0, attempts=1, session=sess)
            self._warmed = True
            self._warmed_model = model
        out = clean_translation(data.get('message', {}).get('content', ''))
        return strip_mt_echo(out) if is_mt_model(model) else out

    def _openai(self, messages, base, model):
        if self.session is None:
            raise RuntimeError('缺少 requests')
        key = self._cloud_key()
        if not key:
            raise RuntimeError('未设置云端 API Key（DeepSeek / Groq / 自定义端点分开保存）')
        base = (base or self._cloud_base() or GROQ_BASE_URL).rstrip('/')
        payload = self._cloud_payload(messages, model, False)
        headers = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}
        data = self._post(f'{base}/chat/completions', payload, self.cfg.translate_timeout, headers, session=self._cloud_session())
        choices = data.get('choices') or []
        if not choices:
            raise RuntimeError('云端返回为空')
        return clean_translation(choices[0].get('message', {}).get('content', ''))

    def translate_stream(self, text, context, allow_fallback=True, num_predict=None):
        '''流式翻译：云端先吐多少字就显示多少，首字延迟比等整句快一截。

        Groq / 任意 OpenAI 兼容端点支持 SSE；不支持时自动回落到普通请求。
        本地 Ollama 仍走一次完整返回，避免额外复杂度。
        '''

        hits = self.glossary.hits_text(text, getattr(self.cfg, 'direction', '自动检测（中英互译）'))
        messages = build_messages(text, context, hits, getattr(self.cfg, 'direction', '自动检测（中英互译）'))
        if self.cfg.engine in ('DeepSeek', 'Groq', 'OpenAI 兼容（自定义）'):
            base = self._cloud_base()
            last_exc = None
            # 熔断：云端刚失败过就先让短句走本地，别每条都先等 4 秒连接超时；
            # 长句交本地只会更慢，宁可再试一次云端。
            if time.time() < self._cloud_down_until:
                if len((text or '').split()) <= 12 and self._ollama_alive():
                    yield (self._ollama(self._local_messages(text, messages, context, hits), num_predict), 'ollama-fallback')
                    return
                self._cloud_down_until = 0.0
            for attempt in (1, 2):
                attempt_started = time.perf_counter()
                try:
                    got = False
                    for accumulated in self._openai_stream(messages, base, self.cfg.cloud_model):
                        got = True
                        self._cloud_fails = 0
                        self._cloud_down_until = 0.0
                        yield (clean_translation(accumulated), self.cfg.engine)
                    if not got:
                        raise RuntimeError('云端流式返回为空')
                    return
                except Exception as exc:
                    last_exc = exc
                    self._cloud_fails += 1
                    self._cloud_down_until = time.time() + 45.0
                    self._reset_cloud_session()
                    self.log.warning('%s 流式翻译失败（第 %d 次 · 连续 %d · 用时 %.1fs）：%s',
                                     self.cfg.engine, attempt, self._cloud_fails,
                                     time.perf_counter() - attempt_started, exc)
                    retryable = isinstance(exc, (requests.ConnectionError, requests.Timeout)) or 'timed out' in str(exc).lower()
                    # 读超时压到 8 秒后，重试一次的代价可控（最多再 8 秒），
                    # 而且异常分支已经重建了连接，重试会走新的连接/新的边缘节点。
                    if attempt == 1 and retryable:
                        time.sleep(0.4)
                        continue
                    if not allow_fallback:
                        raise
                    # 云端失败后用本地模型顶上，但只限短句：这台机器的 gemma3:4b
                    # 翻一句要十秒，长句交给它只会让中文更晚到（用户看到的是“长英文不显示”）。
                    short = len((text or '').split()) <= 12
                    if short and (self.cfg.cloud_fallback_local or self._ollama_alive()):
                        if not self.cfg.cloud_fallback_local:
                            self.log.warning('云端失败，短句降级到本地 %s', self.cfg.ollama_model)
                        yield (self._ollama(self._local_messages(text, messages, context, hits), num_predict), 'ollama-fallback')
                        return
                    raise
        # 本地 Ollama 也走流式：首字 0.1~0.2 秒就上屏，不用等整句两秒生成完。
        local_msgs = self._local_messages(text, messages, context, hits)
        try:
            got = False
            for acc in self._ollama_stream(local_msgs, num_predict):
                got = True
                yield (clean_translation(acc), 'ollama')
            if got:
                return
        except Exception as exc:
            self.log.warning('本地流式翻译失败，退回整句请求：%s', exc)
        yield (self._ollama(local_msgs, num_predict), 'ollama')

    def _openai_stream(self, messages, base, model):
        '''解析 OpenAI 兼容的 SSE 流；只拼接 delta.content，忽略 reasoning。'''

        if self.session is None:
            raise RuntimeError('缺少 requests')
        key = self._cloud_key()
        if not key:
            raise RuntimeError('未设置云端 API Key（DeepSeek / Groq / 自定义端点分开保存）')
        base = (base or self._cloud_base() or GROQ_BASE_URL).rstrip('/')
        payload = self._cloud_payload(messages, model, True)
        headers = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json', 'Accept': 'text/event-stream'}
        # 读超时跟随高级设置的“翻译超时”（默认 20 秒）：写死 10 秒对长句太紧，
        # 网络一慢就整条 ReadTimeout，长句的译文永远出不来。
        cfg_read = float(getattr(self.cfg, 'translate_timeout', 20.0) or 20.0)
        # 首字节正常只要 0.5~1 秒。读超时不再跟着设置里的 20 秒走：一条挂死的
        # 请求会白占 20 秒，用户看到的就是“转圈很久然后翻译超时”。压到 8 秒，
        # 挂了立刻失败、换新连接重试，比死等一条更快出译文。
        read_timeout = 8.0 if cfg_read >= 15 else max(6.0, cfg_read)
        timeout = (3.0, read_timeout)
        sess = self._cloud_session()
        resp = sess.post(f'{base}/chat/completions', json=payload, headers=headers, stream=True, timeout=timeout)
        if resp.status_code in (429, 500, 502, 503, 504):
            wait = 1.0
            try:
                wait = max(0.5, min(float(resp.headers.get('Retry-After', '1.0')), 5.0))
            except Exception:
                pass
            self.log.warning('流式 HTTP %s，%.1fs 后重试一次', resp.status_code, wait)
            try:
                resp.close()
            except Exception:
                pass
            time.sleep(wait)
            resp = sess.post(f'{base}/chat/completions', json=payload, headers=headers, stream=True, timeout=timeout)
        if resp.status_code >= 400:
            body = ''
            try:
                body = ' '.join((resp.text or '').split())[:400]
            except Exception:
                pass
            try:
                resp.close()
            except Exception:
                pass
            self._raise_http_error(resp.status_code, body)
        resp.raise_for_status()
        try:
            self.last_headers = dict(resp.headers)
            chunks = []
            finished = False
            # SSE 常常不带 charset；requests 会按 ISO-8859-1 解码，中文会变成乱码。
            # 这里显式按 UTF-8 解码字节行。
            for raw in resp.iter_lines(decode_unicode=False):
                if isinstance(raw, bytes):
                    raw = raw.decode('utf-8', 'replace')
                if not raw:
                    continue
                line = raw.strip()
                if line.startswith('data:'):
                    line = line[5:].strip()
                if not line:
                    continue
                if line == '[DONE]':
                    finished = True
                    break
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                choices = obj.get('choices') or []
                if not choices:
                    continue
                delta = choices[0].get('delta') or {}
                content = delta.get('content') or ''
                if content:
                    chunks.append(content)
                    yield ''.join(chunks)
                if choices[0].get('finish_reason'):
                    finished = True
        except Exception as exc:
            # 4.7：以前这里是 except: pass——SSE 中途断线会被当成正常结束，
            # 半截译文直接定稿、还会被存进上下文，全程没有任何日志。
            # 现在明确抛错，交给 translate_stream 现成的重试/降级逻辑处理。
            raise RuntimeError(f'云端流式连接中断：{exc}') from exc
        finally:
            try:
                resp.close()
            except Exception:
                pass
        if not finished:
            raise RuntimeError('云端流式连接中断（未收到结束标志）')

    def _raise_http_error(self, status, body):
        '''把 401/402/403/404 翻成用户能直接照做的提示，不再一律当成 Groq 网络问题。'''

        detail = f' 原始响应：{body}' if body else ''
        name = self.cfg.engine
        if status == 401:
            raise RuntimeError(f'HTTP 401：{name} API Key 无效、过期或没有权限。请重新粘贴 Key。{detail}')
        if status == 402:
            raise RuntimeError(f'HTTP 402：{name} 账户余额不足，请先充值再测试。{detail}')
        if status == 403:
            if name == 'Groq':
                raise RuntimeError(
                    'HTTP 403：Groq 拒绝了当前网络/IP（常见于中国大陆或机房 IP）。'
                    '请改用支持地区的全局 VPN 后重启软件；这不是 API Key 的问题。' + detail
                )
            raise RuntimeError(f'HTTP 403：{name} 拒绝了当前请求，检查账户权限、Key 或网络/地区。{detail}')
        if status == 404:
            raise RuntimeError(f'HTTP 404：{name} 模型不存在或当前账户无权限。{detail}')
        raise RuntimeError(f'HTTP {status}：{body or "请求被拒绝"}')

    def _post(self, url, payload, timeout, headers=None, attempts=2, session=None):
        last = None
        sess = session or self.session
        if sess is None:
            raise RuntimeError('缺少 requests')
        for attempt in range(attempts):
            resp = None
            try:
                resp = sess.post(url, json=payload, timeout=timeout, headers=headers or {})
            except Exception as exc:
                last = exc
                if attempt < attempts - 1:
                    time.sleep(0.5)
                    continue
                break
            status = resp.status_code
            if status in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                wait = 1.2
                try:
                    wait = max(0.5, min(float(resp.headers.get('Retry-After', '1.2')), 5.0))
                except Exception:
                    pass
                try:
                    resp.close()
                except Exception:
                    pass
                self.log.warning('HTTP %s，%.1fs 后重试', status, wait)
                time.sleep(wait)
                continue
            if status >= 400:
                body = ''
                try:
                    body = ' '.join((resp.text or '').split())[:400]
                except Exception:
                    pass
                try:
                    resp.close()
                except Exception:
                    pass
                self._raise_http_error(status, body)
            try:
                self.last_headers = dict(resp.headers)
            except Exception:
                pass
            try:
                return resp.json()
            except Exception as exc:
                raise RuntimeError('云端返回不是 JSON') from exc
        raise last if last else RuntimeError('请求失败')


class SttSession(threading.Thread):
    def __init__(self, api_key, params, audio, callbacks, logger, max_reconnect=8):
        super().__init__(daemon=True, name='stt')
        self.api_key = api_key
        self.params = params
        self.audio = audio
        self.callbacks = callbacks
        self.log = logger
        self.max_reconnect = max_reconnect
        self.stop_event = threading.Event()
        self.client = None
        self._client_lock = threading.Lock()
        self.reconnects = 0

    def stop(self, hard=True):
        '''停止识别。默认顺手断开 WebSocket，别让会话在后台继续计费。'''

        self.stop_event.set()
        if hard:
            self._disconnect()

    def run(self):
        attempts = 0
        while not self.stop_event.is_set():
            try:
                self.callbacks['state']('connecting', '')
                self._connect()
                if self.stop_event.is_set():
                    break
                attempts = 0
                if self.reconnects:
                    # 4.7：断线期间攒下的音频别整段灌进新连接——重连后先涌一波
                    # 旧话、字幕时间轴还会错位。积压超过 3 秒就丢掉，只保实时性；
                    # 3 秒内保留，短抖动不丢词。
                    try:
                        backlog = self.audio.buffered_seconds()
                    except Exception:
                        backlog = 0.0
                    if backlog > 3.0:
                        self.audio.clear()
                        self.log.warning('重连时丢弃积压音频 %.1f 秒，避免旧话涌入', backlog)
                self.callbacks['state']('connected', '')
                with self._client_lock:
                    client = self.client
                if client is None:
                    break
                client.stream(self._audio_chunks())
                if self.stop_event.is_set():
                    break
                self.log.warning('识别流意外结束，准备重连')
                raise RuntimeError('stream ended')
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                attempts += 1
                self.reconnects += 1
                self.log.warning('识别异常(%s/%s)：%s', attempts, self.max_reconnect, exc)
                self._disconnect()
                if attempts > self.max_reconnect:
                    self.callbacks['state']('failed', str(exc))
                    break
                wait = min(0.7 * (2 ** attempts), 6.0)
                self.callbacks['state']('reconnecting', f'{attempts}/{self.max_reconnect} · {wait}s')
                self.stop_event.wait(wait)
        self._disconnect()
        self.callbacks['state']('stopped', '')

    def _connect(self):
        if RealTimeTranscriber is None:
            raise RuntimeError('缺少 assemblyai，请先 pip install assemblyai')
        client = RealTimeTranscriber(RealTimeTranscriberOptions(
            api_key=self.api_key,
            connect_timeout=30.0,
            max_connection_retries=2,
        ))
        with self._client_lock:
            self.client = client
        client.on(RealTimeEvents.Begin, (lambda _c, _e: None))
        client.on(RealTimeEvents.Turn, (lambda _c, event: self._on_turn(event)))
        client.on(RealTimeEvents.Error, (lambda _c, error: self._on_error(error)))
        try:
            client.connect(RealTimeParameters(**self.params))
        except TypeError:
            self.log.warning('识别参数不被当前 SDK 接受，改用最小参数集')
            client.connect(RealTimeParameters(sample_rate=TARGET_RATE, speech_model=self.params['speech_model']))

    def _disconnect(self):
        with self._client_lock:
            client, self.client = self.client, None
        if client is not None:
            try:
                client.disconnect(terminate=True)
                return
            except Exception:
                return

    def _audio_chunks(self):
        while not self.stop_event.is_set():
            data = self.audio.get(0.2)
            if data:
                yield data

    def _on_turn(self, event):
        transcript = clean_text(getattr(event, 'transcript', '') or '')
        if not transcript:
            return
        speaker = getattr(event, 'speaker_label', None) or ''
        if getattr(event, 'end_of_turn', False):
            self.callbacks['final'](transcript, speaker)
            return
        self.callbacks['partial'](transcript, speaker)

    def _on_error(self, error):
        try:
            detail = RealTimeErrorCodes.get(error.code, str(error))
        except Exception:
            detail = str(error)
        self.log.error('识别服务错误：%s', detail)
        # 参数被服务端拒掉（3006）时必须留痕，否则只会看到 1006 断线，查不出原因。
        if '3006' in str(detail) or 'Validation' in str(detail):
            self.log.error('识别参数被服务端拒绝，请检查断句参数取值（max_turn_duration ≥ 16000ms）')
        self.callbacks['error'](detail)

    def force_endpoint(self):
        '''让服务端立刻把当前这一段切句（用户停顿但没有 final 时用）。'''

        if self.stop_event.is_set():
            return
        with self._client_lock:
            client = self.client
        if client is None:
            return
        try:
            client.force_endpoint()
            return
        except Exception as exc:
            self.log.debug('强制切句失败：%s', exc)


class DeepSeekAsrSession(threading.Thread):
    '''DeepSeek 的文件式 ASR 适配层。

    DeepSeek 的 /v1/tools/asr 不是流式接口：一次只能传一个 ≤120 秒的 WAV，返回整段
    文本。这里把麦克风 PCM 按 10 秒左右切片，逐片 POST，再把文本按顺序交给字幕
    队列。它只作为 AssemblyAI 不可用时的备用，延迟明显高于实时 WebSocket。
    '''

    def __init__(self, api_key, audio, callbacks, logger, chunk_seconds=10.0):
        super().__init__(daemon=True, name='deepseek-asr')
        self.api_key = api_key
        self.audio = audio
        self.callbacks = callbacks
        self.log = logger
        self.chunk_seconds = max(4.0, min(30.0, float(chunk_seconds)))
        self.stop_event = threading.Event()
        self.reconnects = 0
        self.last_error = ''

    def stop(self, hard=True):
        self.stop_event.set()

    @staticmethod
    def _peak(pcm):
        try:
            samples = array.array('h')
            samples.frombytes(pcm[:len(pcm) - (len(pcm) % 2)])
            return max((abs(v) for v in samples), default=0)
        except Exception:
            return 0

    @classmethod
    def _has_voice(cls, pcm, threshold=180):
        return cls._peak(pcm) >= threshold

    @classmethod
    def _tail_is_silent(cls, pcm, seconds=0.35, threshold=220):
        tail = pcm[-int(TARGET_RATE * 2 * seconds):]
        return bool(tail) and cls._peak(tail) < threshold

    @staticmethod
    def _wav_bytes(pcm):
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(TARGET_RATE)
            wav.writeframes(pcm)
        return buffer.getvalue()

    def _fail(self, detail):
        self.last_error = detail
        self.log.error('DeepSeek ASR：%s', detail)
        self.callbacks['state']('failed', detail)
        self.stop_event.set()

    def _transcribe(self, session, pcm):
        if not self._has_voice(pcm):
            self.log.debug('DeepSeek ASR 跳过静音片段 %.1fs', len(pcm) / (TARGET_RATE * 2))
            return ''
        try:
            response = session.post(
                DEEPSEEK_ASR_URL,
                files={'file': ('chunk.wav', self._wav_bytes(pcm), 'audio/wav')},
                timeout=(10, 90),
            )
        except Exception as exc:
            # 网络抖动不立刻判死，下一片继续试。
            self.log.warning('DeepSeek ASR 请求失败：%s', exc)
            return ''
        if response.status_code == 200:
            try:
                payload = response.json()
            except Exception:
                self.log.warning('DeepSeek ASR 返回非 JSON：%s', response.text[:200])
                return ''
            text = clean_text(payload.get('text', '') or '')
            if text:
                self.log.info('DeepSeek ASR 片段 %.1fs → %d 字', len(pcm) / (TARGET_RATE * 2), len(text))
            return text
        detail = response.text[:240]
        if response.status_code == 401:
            self._fail('DeepSeek API Key 无效或已过期。')
        elif response.status_code == 402:
            self._fail('DeepSeek 账户余额不足：ASR 与翻译共用余额，请先充值。')
        elif response.status_code == 400:
            self._fail(f'音频格式被 DeepSeek 拒绝（HTTP 400）：{detail}')
        elif response.status_code == 413:
            self._fail('音频片段超过 DeepSeek 8 MiB 限制。')
        elif response.status_code == 429:
            self.log.warning('DeepSeek ASR 并发已满（HTTP 429），本片跳过')
        elif response.status_code in (503, 504):
            self.log.warning('DeepSeek ASR 暂时不可用（HTTP %s），本片跳过', response.status_code)
        else:
            self.log.warning('DeepSeek ASR HTTP %s：%s', response.status_code, detail)
        return ''

    def run(self):
        if requests is None:
            self._fail('缺少 requests，无法调用 DeepSeek ASR。')
            return
        if not self.api_key:
            self._fail('未设置 DeepSeek API Key。')
            return
        self.callbacks['state']('connecting', 'DeepSeek ASR')
        session = requests.Session()
        # 与翻译相同：DeepSeek 走直连，不继承系统里的 socks 代理。
        session.trust_env = False
        session.headers.update({'Authorization': f'Bearer {self.api_key}'})
        self.callbacks['state']('connected', 'DeepSeek ASR')
        max_bytes = int(TARGET_RATE * 2 * self.chunk_seconds)
        min_bytes = int(TARGET_RATE * 2 * 3.0)
        buffer = bytearray()
        try:
            while not self.stop_event.is_set():
                data = self.audio.get(0.2)
                if data:
                    buffer.extend(data)
                # 到 3 秒后如果句尾已经静音，就提前切；否则最多等 10 秒。
                ready = len(buffer) >= max_bytes or (
                    len(buffer) >= min_bytes and self._tail_is_silent(bytes(buffer))
                )
                if not ready:
                    continue
                pcm = bytes(buffer)
                buffer.clear()
                text = self._transcribe(session, pcm)
                if text:
                    self.callbacks['final'](text, '')
        except Exception as exc:
            self.log.exception('DeepSeek ASR 线程异常')
            self._fail(f'{type(exc).__name__}: {exc}')
        finally:
            try:
                session.close()
            except Exception:
                pass
            self.callbacks['state']('stopped', '')


# ================= 5.1：X-ASR 本地识别引擎 =================
XASR_HOTWORD_BOOST = 2.0   # 热词力度：2026-12-09 扫描结论——2.0 唯一零附带损伤
XASR_NUM_THREADS = 4
XASR_VAD_MIN_SILENCE = 0.35  # 本地切段静音窗（秒）；5.1 修订由 0.5 收紧到 0.35，段尾延迟主要由它决定
XASR_MAX_DECODE_SECONDS = 30.0  # 离线单次解码上限（秒）：实测 40s OK / 45s 必崩（self_attn Reshape），留足余量
XASR_MAX_SEGMENT_SECONDS = 35.0  # 段缓冲兜底强切（秒）：连续语音无停顿时最迟每 35s 强制定稿一次
XASR_MIN_PAUSE_SECONDS = 0.15  # 验证式切分认定的最小真实停顿（秒）；更短的低能量多是词内间隙，不作句界候选
# 语义断句（Pipecat Smart Turn v3.2，BSD-2-Clause）：只做否决/延迟，绝不提前切。
# 段尾静音攒到约 150ms 时在后台线程预判「说完了吗」（VAD 要等满 0.35s 静音
# 才切段，推理藏进这段等待里，典型情形新增延迟约 0）；VAD 切段时取预判
# 结果，P(说完) 低于门限才持有。持有上限自段尾（语音结束点）起算
# SMART_TURN_HOLD_SECONDS：VAD 本来已等 0.35s，故较原切点多等至多约
# 0.4s，仍无新语音就按原切点定稿；持有期间语音恢复则等下一段结束合并
# 定稿，合并等待另有上限。预判没赶上时同步推理兜底一次；模型或库
# 缺失/出错时行为与加入前
# 完全一致。2026-12-12 离线校准：测试录音真句尾 P≥0.49，句中停顿多
# ≤0.35，门限取 0.35；窗口含段尾后约 0.2s 静音时真句尾 P 更高、撕句
# 段仍低；推理 4 线程中位约 53ms（i7-12700H 实测，同步跑会与流式解码
# 抢 CPU 实测中位 140ms，故必须预判并行）。
SMART_TURN_MODEL_FILE = 'smart-turn-v3.2-cpu.onnx'
SMART_TURN_VETO_THRESHOLD = 0.35
SMART_TURN_HOLD_SECONDS = 0.75  # 自段尾起算；扣除 VAD 已等的 0.35s，新增延迟上限约 0.4s
SMART_TURN_SPEC_SILENCE_SECONDS = 0.15  # 段尾静音攒到这么多就启动后台预判
SMART_TURN_SPEC_JOIN_SECONDS = 0.04  # 切段时最多等预判结果这么久，超时照常切
SMART_TURN_MIN_SEGMENT_SECONDS = 0.8
SMART_TURN_MAX_SEGMENT_SECONDS = 15.0
SMART_TURN_MERGE_MAX_SECONDS = 20.0


def _initial_asr_choice(cfg):
    """按 cfg.asr_engine 决定识别下拉框初值（5.1 默认本地引擎）。"""

    eng = getattr(cfg, 'asr_engine', 'local')
    if eng == 'local':
        return XASR_ASR_LABEL
    if eng == 'deepseek':
        return DEEPSEEK_ASR_LABEL
    return cfg.asr_model if cfg.asr_model in ASR_MODELS else 'Universal 3.6 Pro'


def _xasr_models_available():
    return (_find_model_file('xasr_stream') is not None
            and _find_model_file('xasr_offline') is not None)


def _load_asr_glossary(path):
    """读取术语表 glossary.json（唯一数据源）→ (热词[(form, score)], 替换表, 已知型号)。

    文件缺失/损坏时返回空表：引擎照常工作，只是没有术语加成，绝不因此崩溃。
    """

    hotwords, replacements, models = [], [], []
    try:
        data = json.loads(Path(path).read_text('utf-8'))
        for term in data.get('terms', []):
            for hw in term.get('hotwords', []):
                hotwords.append((hw['form'], float(hw.get('score', 2.0))))
            for item in term.get('replacements', []):
                replacements.append({'wrong': item['wrong'], 'right': item['right'],
                                       'context': item.get('context')})
            if term.get('model'):
                models.append(term['model'])
    except Exception:
        return [], [], []
    return hotwords, replacements, models


_PP_CN_DIGITS = {'零': 0, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
                 '六': 6, '七': 7, '八': 8, '九': 9}
_PP_CN_UNITS = {'十': 10, '百': 100, '千': 1000}
_PP_CN_CHARS = ''.join(_PP_CN_DIGITS) + ''.join(_PP_CN_UNITS)
_PP_EN_ONES = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6,
               'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11,
               'twelve': 12, 'thirteen': 13, 'fourteen': 14, 'fifteen': 15,
               'sixteen': 16, 'seventeen': 17, 'eighteen': 18, 'nineteen': 19}
_PP_EN_TENS = {'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50,
              'sixty': 60, 'seventy': 70, 'eighty': 80, 'ninety': 90}


def _pp_cn2int(text):
    if not text or any(c not in _PP_CN_DIGITS and c not in _PP_CN_UNITS for c in text):
        return None
    result, num = 0, 0
    for c in text:
        if c in _PP_CN_DIGITS:
            num = _PP_CN_DIGITS[c]
        else:
            if num == 0:
                num = 1
            result += num * _PP_CN_UNITS[c]
            num = 0
    return result + num


def _pp_en2int(text):
    parts = text.lower().replace('-', ' ').split()
    if len(parts) == 1:
        return _PP_EN_ONES.get(parts[0], _PP_EN_TENS.get(parts[0]))
    if len(parts) == 2 and parts[0] in _PP_EN_TENS and parts[1] in _PP_EN_ONES:
        return _PP_EN_TENS[parts[0]] + _PP_EN_ONES[parts[1]]
    return None


def _pp_num_value(token):
    if token.isdigit():
        return int(token)
    value = _pp_cn2int(token)
    return value if value is not None else _pp_en2int(token)


def _pp_join_model_numbers(text):
    """型号拼合：ASR 常把型号拆开（A B 十五 C、三 X L、E Plus 二），拼回规范形式。"""

    text = re.sub(r'\b(?:[A-Z] ){1,}[A-Z]\b',
                  lambda m: m.group(0).replace(' ', ''), text)
    pat = re.compile(r'\b([A-Za-z]) ([A-Z][a-z]+) ([%s]+|\d+)' % _PP_CN_CHARS)

    def brand(m):
        n = _pp_num_value(m.group(3))
        if n is None:
            return m.group(0)
        return '%s%s %d' % (m.group(1).upper(), m.group(2).lower(), n)

    text = pat.sub(brand, text)
    pat = re.compile(r'\b([A-Z]{1,4}) ([%s]+|[A-Za-z]+(?:-[A-Za-z]+)?) ([A-Z]{1,2})\b'
                     % _PP_CN_CHARS)

    def letter_num_letter(m):
        n = _pp_num_value(m.group(2))
        if n is None:
            return m.group(0)
        return '%s%d%s' % (m.group(1), n, m.group(3))

    text = pat.sub(letter_num_letter, text)
    pat = re.compile(r'([%s]|\d) ([A-Z]{2,4})\b' % _PP_CN_CHARS)

    def num_letters(m):
        n = _pp_num_value(m.group(1))
        if n is None:
            return m.group(0)
        return '%d%s' % (n, m.group(2))

    return pat.sub(num_letters, text)


class AsrPostprocessor:
    """确定性后处理层（零模型、微秒级）：型号拼合 + 术语替换表。

    替换表来自 glossary.json；带上下文约束的条目（near_any / preceded_by）
    只在语境命中时才替换，避免无脑误伤。
    """

    def __init__(self, replacements):
        self.replacements = replacements or []

    def process(self, text):
        if not text:
            return text
        text = _pp_join_model_numbers(text)
        for rep_item in self.replacements:
            text = self._apply(text, rep_item)
        return text

    @staticmethod
    def _replace_plain(text, wrong, right):
        if wrong.isascii():
            pat = re.compile(re.escape(wrong), re.IGNORECASE)

            def repl(m):
                if m.group(0)[:1].isupper() and right[:1].islower():
                    return right[:1].upper() + right[1:]
                return right

            return pat.sub(repl, text)
        return text.replace(wrong, right)

    @classmethod
    def _apply(cls, text, rep_item):
        wrong, right = rep_item['wrong'], rep_item['right']
        ctx = rep_item.get('context')
        if not ctx:
            return cls._replace_plain(text, wrong, right)
        if ctx.get('type') == 'preceded_by':
            anchor = ctx['text']
            return text.replace(anchor + wrong, anchor + right)
        if ctx.get('type') == 'near_any':
            window = int(ctx.get('window', 15))
            words = ctx.get('words', [])
            out, i = [], 0
            while True:
                j = text.find(wrong, i)
                if j < 0:
                    out.append(text[i:])
                    break
                lo = max(0, j - window)
                hi = min(len(text), j + len(wrong) + window)
                if any(w in text[lo:hi] for w in words):
                    out.append(text[i:j] + right)
                else:
                    out.append(text[i:j + len(wrong)])
                i = j + len(wrong)
            return ''.join(out)
        return text


class LocalAsrSession(threading.Thread):
    """本地识别会话（X-ASR）：接口与 SttSession 对齐，可直接互换。

    流式 partial 只供显示；final 一律来自 VAD 切段后的离线重算 + 后处理，
    绝不把 partial 提升为 final（架构纪律，见 ARCHITECTURE.md）。
    """

    def __init__(self, audio, callbacks, logger, smart_turn=True):
        super().__init__(daemon=True, name='xasr-local')
        self.audio = audio
        self.callbacks = callbacks
        self.log = logger
        self.stop_event = threading.Event()
        self.reconnects = 0
        self.final_latencies = []
        self._flush_requested = False
        self.early_finals = 0
        self._iter_prev = ''
        self._rejected_cuts = set()  # 验证失败的切点（绝对送音位置）；同段内前缀音频不变，结论不会翻案
        self._online = None
        self._offline = None
        self._vad = None
        self._vad_config = None
        self._post = None
        self._smart_turn_enabled = bool(smart_turn)
        self._smart_turn = None
        self._smart_turn_stats = {'checked': 0, 'vetoed': 0, 'merged': 0,
                                  'expired': 0, 'missed': 0, 'fallback': 0, 'spec_launched': 0,
                                  'spec_block': {}}

    def stop(self, hard=True):
        self.stop_event.set()

    def force_endpoint(self):
        """催切：把当前未闭合的语音段立即定稿（内部 VAD 一般已先切好，此时为空操作）。"""

        self._flush_requested = True

    # ---------- 初始化 ----------
    def _init_engine(self):
        import sherpa_onnx
        if np is None:
            raise RuntimeError('缺少 numpy，本地引擎无法工作')
        stream_dir = _find_model_file('xasr_stream')
        offline_dir = _find_model_file('xasr_offline')
        if stream_dir is None or offline_dir is None:
            raise RuntimeError('找不到 X-ASR 模型目录（Data\\models\\xasr_stream / xasr_offline）')
        hotwords, replacements, _models = _load_asr_glossary(ASR_GLOSSARY_FILE)
        self._post = AsrPostprocessor(replacements)
        hw_file = None
        if hotwords:
            try:
                hw_path = offline_dir / 'hotwords.generated.txt'
                hw_path.write_text(''.join('%s :%.3g\n' % (f, sc) for f, sc in hotwords), 'utf-8')
                hw_file = str(hw_path)
            except Exception as exc:
                self.log.warning('X-ASR 热词文件生成失败，本次无热词：%s', exc)
        self._online = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(stream_dir / 'tokens.txt'),
            encoder=str(stream_dir / 'encoder-epoch-99-avg-1.int8.onnx'),
            decoder=str(stream_dir / 'decoder-epoch-99-avg-1.onnx'),
            joiner=str(stream_dir / 'joiner-epoch-99-avg-1.int8.onnx'),
            num_threads=XASR_NUM_THREADS, sample_rate=TARGET_RATE, feature_dim=80,
            decoding_method='greedy_search', provider='cpu', model_type='zipformer2')
        kw = dict(
            tokens=str(offline_dir / 'tokens.txt'),
            encoder=str(offline_dir / 'encoder-epoch-99-avg-1.int8.onnx'),
            decoder=str(offline_dir / 'decoder-epoch-99-avg-1.onnx'),
            joiner=str(offline_dir / 'joiner-epoch-99-avg-1.int8.onnx'),
            num_threads=XASR_NUM_THREADS, sample_rate=TARGET_RATE, feature_dim=80,
            decoding_method='modified_beam_search', provider='cpu')
        if hw_file:
            kw['hotwords_file'] = hw_file
            kw['hotwords_score'] = XASR_HOTWORD_BOOST
            kw['modeling_unit'] = 'cjkchar+bpe'
            kw['bpe_vocab'] = str(offline_dir / 'bpe.vocab')
        self._offline = sherpa_onnx.OfflineRecognizer.from_transducer(**kw)
        vad_model = _find_model_file('silero_vad.onnx')
        if vad_model is None:
            raise RuntimeError('找不到 silero_vad.onnx，本地引擎无法切段')
        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = str(vad_model)
        config.silero_vad.threshold = 0.5
        config.silero_vad.min_silence_duration = XASR_VAD_MIN_SILENCE
        config.silero_vad.min_speech_duration = 0.2
        config.silero_vad.window_size = 512
        config.silero_vad.max_speech_duration = 60.0
        config.sample_rate = TARGET_RATE
        config.num_threads = 1
        config.provider = 'cpu'
        if not config.validate():
            raise RuntimeError('本地引擎 VAD 配置校验未通过')
        self._vad_config = config
        self._vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=100)
        if self._smart_turn_enabled:
            self._smart_turn = SmartTurnDetector(self.log)
        else:
            self.log.info('语义断句未启用：设置中已关闭')
        self.log.info('X-ASR 本地引擎就绪：热词 %d 条、替换 %d 条（glossary.json）',
                      len(hotwords), len(replacements))

    def _reset_vad(self):
        try:
            self._vad.reset()
            return
        except Exception:
            pass
        try:
            import sherpa_onnx
            self._vad = sherpa_onnx.VoiceActivityDetector(self._vad_config,
                                                          buffer_size_in_seconds=100)
        except Exception:
            pass

    def _vad_front(self):
        # 本机 sherpa-onnx 的 front 是属性而非方法，两种都兼容。
        front = self._vad.front
        return front() if callable(front) else front

    @staticmethod
    def _result_text(res):
        if isinstance(res, str):
            return res
        return getattr(res, 'text', '') or ''

    def _decode_offline_chunk(self, samples):
        """单块离线解码；长度必须 ≤ XASR_MAX_DECODE_SECONDS（调用方保证）。

        离线 zipformer2 模型对单次输入长度有硬上限（实测 45 秒必崩、
        40 秒可用），超限会在 encoder self_attn_weights 处 Reshape 失败。
        """

        st = self._offline.create_stream()
        st.accept_waveform(TARGET_RATE, samples)
        self._offline.decode_streams([st])
        return self._result_text(st.result)

    def _split_for_decode(self, samples):
        """把长音频切成 ≤XASR_MAX_DECODE_SECONDS 的块。

        切点在标称边界 ±1.5 秒内取 100ms 能量帧最安静处，尽量避开词中间。
        纯按位置切也能解码，分块只影响拼接质量，不影响安全性。
        """

        max_len = int(XASR_MAX_DECODE_SECONDS * TARGET_RATE)
        if samples is None or len(samples) <= max_len:
            return [samples]
        win = int(0.1 * TARGET_RATE)
        search = int(1.5 * TARGET_RATE)
        chunks = []
        start = 0
        while len(samples) - start > max_len:
            nominal = start + max_len
            lo = max(start + max_len // 2, nominal - search)
            hi = min(len(samples) - win, nominal + search,
                     start + max_len - win // 2)
            best, best_e = nominal, None
            i = lo
            while i <= hi:
                e = float(np.dot(samples[i:i + win], samples[i:i + win]))
                if best_e is None or e < best_e:
                    best_e, best = e, i + win // 2
                i += win // 2
            best = min(best, start + max_len)
            chunks.append(samples[start:best])
            start = best
        chunks.append(samples[start:])
        return chunks

    @staticmethod
    def _join_chunk_texts(parts):
        """分块文本拼回整句：两侧都是 ASCII 字母/数字时补一个空格，其余直接相连。"""

        out = ''
        for p in parts:
            p = (p or '').strip()
            if not p:
                continue
            if not out:
                out = p
            elif out[-1].isascii() and out[-1].isalnum() and p[0].isascii() and p[0].isalnum():
                out += ' ' + p
            else:
                out += p
        return out

    def _decode_offline_full(self, samples):
        """整段离线解码：自动分块（单块 ≤XASR_MAX_DECODE_SECONDS），长音频
        不会触发离线模型的 Reshape 上限；返回后处理前的原始文本。"""

        chunks = self._split_for_decode(samples)
        if len(chunks) > 1:
            self.log.info('X-ASR 长段分块解码：音频 %.1fs 切为 %d 块（单块上限 %.0fs）',
                          len(samples) / TARGET_RATE, len(chunks), XASR_MAX_DECODE_SECONDS)
        return self._join_chunk_texts([self._decode_offline_chunk(c) for c in chunks])

    def _emit_final(self, samples, _raw=None):
        if samples is None or len(samples) < TARGET_RATE // 4:
            return
        t0 = time.time()
        raw = self._decode_offline_full(samples) if _raw is None else _raw
        text = self._post.process(raw) if self._post else raw
        self.final_latencies.append(time.time() - t0)
        if text.strip():
            self.log.info('X-ASR 定稿（音频 %.1fs，解码 %.3fs）：%s',
                          len(samples) / TARGET_RATE, self.final_latencies[-1], text[:60])
            self.callbacks['final'](text, '')

    @staticmethod
    def _should_early_final(text, prev_text, seg_seconds):
        """提前定稿判定（纯函数，便于自检）：流式文本与上一次 partial 完全
        一致（连续两次更新稳定）、以句末标点收尾、本段音频 ≥0.8 秒（防碎段）。"""

        if seg_seconds < 0.8 or not text or text != prev_text:
            return False
        return text.rstrip()[-1:] in '。！？.!?'

    def _early_cut(self, seg_samples):
        """提前定稿：不等 VAD 静音窗，立即离线重算当前段并发出 final。"""

        self.early_finals += 1
        self.log.info('提前定稿：流式句末标点触发（本段音频 %.1fs）', len(seg_samples) / TARGET_RATE)
        self._emit_final(seg_samples)

    @staticmethod
    def _sentence_boundary_end(text):
        """首个“已完成句子”的结束位置（句末标点之后）；没有返回 -1。

        中文句末标点直接算；英文要求标点后跟空格或文本结尾（小数点
        3.5 后跟数字，天然被排除）。标点前至少 3 个字符，防碎片。
        """

        if not text:
            return -1
        for i, ch in enumerate(text):
            if i < 3:
                continue
            if ch in '。！？':
                return i + 1
            if ch in '.!?' and (i + 1 == len(text) or text[i + 1] in ' \t'):
                return i + 1
        return -1

    @staticmethod
    def _find_pause_cut(samples, hint, exclude=frozenset()):
        """在 hint 之前找最近一处真实停顿，返回停顿中点（样本偏移），没有返回 -1。

        停顿 = 50ms 帧 RMS 连续 ≥XASR_MIN_PAUSE_SECONDS 低于自适应门限，
        且停顿之前确有语音；exclude 里的中点（本段内已验证失败）跳过。
        段尾未收口的静音不算（那是 VAD 的活）。纯函数，只看能量包络——
        声学停顿只是句界候选，是否真是句界由 _try_verified_cut 解码验证。
        """

        if samples is None or hint is None or hint <= 0:
            return -1
        hint = min(int(hint), len(samples))
        frame = int(0.05 * TARGET_RATE)
        n = hint // frame
        if n < 6:
            return -1
        seg = samples[:n * frame].reshape(n, frame).astype(np.float64)
        rms = np.sqrt(np.mean(seg * seg, axis=1) + 1e-12)
        peak = float(np.percentile(rms, 90))
        thr = max(0.005, 0.18 * peak)
        min_run = max(2, int(round(XASR_MIN_PAUSE_SECONDS / 0.05)))
        best = -1
        run = 0
        run_start = 0
        for i in range(n):
            if rms[i] < thr:
                if run == 0:
                    run_start = i
                run += 1
            else:
                if run >= min_run and run_start > 0:
                    prev = rms[max(0, run_start - 3):run_start]
                    if len(prev) and float(prev.max()) >= thr:
                        mid = (run_start + i) // 2 * frame + frame // 2
                        if mid not in exclude:
                            best = mid
                run = 0
        return best

    @staticmethod
    def _ends_sentence(text):
        """解码文本是否以句末标点收尾（容忍标点后的引号/括号类收尾符）。"""

        closers = '"' + "'" + ')' + '”’」』>'
        t = (text or '').strip()
        while t and t[-1] in closers:
            t = t[:-1].rstrip()
        return bool(t) and t[-1] in '。！？.!?'

    def _try_verified_cut(self, cur, hint, seg_start_fed):
        """验证式切分：候选切点必须同时满足 (1) 声学上是真实停顿
        (2) 切点前音频的离线解码以句末标点收尾。任一不满足就把该切点
        记入 _rejected_cuts 并回退到更早的停顿重试（≤3 次）；全部失败
        返回 None——宁可晚切，不撕句子（VAD 与 35s 强切仍是后路）。
        成功返回 (cut_len, prefix_raw_text)，prefix 已解码，调用方直接
        交给 _emit_final 复用，不重复解码。"""

        if len(self._rejected_cuts) > 500:
            self._rejected_cuts.clear()
        exclude = {p - seg_start_fed for p in self._rejected_cuts}
        h = int(hint)
        for _ in range(3):
            cut = self._find_pause_cut(cur, h, exclude)
            if cut < int(0.8 * TARGET_RATE):
                return None
            raw = self._decode_offline_full(cur[:cut])
            if self._ends_sentence(raw):
                return cut, raw
            self._rejected_cuts.add(seg_start_fed + cut)
            exclude.add(cut)
            h = cut - 1
        return None

    @staticmethod
    def _frame_rms(a, frame):
        n = len(a) // frame
        if n <= 0:
            return np.zeros(0)
        seg = a[:n * frame].reshape(n, frame).astype(np.float64)
        return np.sqrt(np.mean(seg * seg, axis=1) + 1e-12)

    @classmethod
    def _tail_threshold(cls, cur):
        """尾巴静音/语音能量门限：按最近 3 秒帧 RMS 的 p90 自适应。"""

        frame = int(0.05 * TARGET_RATE)
        rms = cls._frame_rms(cur[-3 * TARGET_RATE:], frame)
        if len(rms) == 0:
            return 0.008
        return max(0.008, 0.15 * float(np.percentile(rms, 90)))

    @classmethod
    def _tail_loud(cls, cur):
        """cur 尾巴最近 100ms 是否有语音能量（预判作废判断）。"""

        frame = int(0.05 * TARGET_RATE)
        if len(cur) < 2 * frame:
            return False
        rms = cls._frame_rms(cur[-2 * frame:], frame)
        return bool(len(rms) and rms.max() >= cls._tail_threshold(cur))

    @classmethod
    def _tail_silence_after_speech(cls, cur):
        """尾巴约 150ms 静音、其前有语音：段尾静音初现的签名（纯函数）。"""

        frame = int(0.05 * TARGET_RATE)
        need = max(1, int(round(SMART_TURN_SPEC_SILENCE_SECONDS / 0.05)))
        if len(cur) < (need + 4) * frame:
            return False
        thr = cls._tail_threshold(cur)
        rms = cls._frame_rms(cur[-(need + 10) * frame:], frame)
        if len(rms) < need + 2:
            return False
        if np.any(rms[-need:] >= thr):
            return False
        return bool(np.sum(rms[:-need] >= thr) >= 2)

    def _smart_turn_spec_launch(self, cur, hist, fed, last_partial, spec):
        """段尾静音初现时启动后台预判；返回 spec 状态。

        VAD 要等满 0.35s 静音才切段，静音攒到约 150ms 就把推理扔进
        后台线程，藏进这段本来就要等的等待里（此时流式解码负载也低），
        切段时结果已就绪、新增延迟约 0。语音恢复（尾巴能量回升）作废
        旧预判，下次静音重新预判；同一时刻最多一个预判线程。窗口取
        最近 8 秒真实音频（含上一句尾巴与段尾后约 0.2s 静音，离线
        校准显示比只喂本段、比窗口止于段尾都更准）。
        """

        det = self._smart_turn
        if det is None or not det.available:
            return None
        cur_start = fed - len(cur)
        if spec is not None:
            if spec['cur_start'] != cur_start:
                spec = None  # 已定稿过，旧预判作废
            elif spec['done'].is_set() and self._tail_loud(cur):
                spec = None  # 语音恢复，旧预判作废，等下次静音重判
            elif spec['done'].is_set() \
                    and fed - spec['launch_fed'] > int(0.6 * TARGET_RATE) \
                    and self._tail_silence_after_speech(cur):
                spec = None  # 预判已过期且又现段尾静音，重新预判
            else:
                return spec

        def _block(reason):
            blocks = self._smart_turn_stats['spec_block']
            blocks[reason] = blocks.get(reason, 0) + 1
            return None

        # 流式文本已句末标点收尾时切段也不会否决，不必预判；文本还没
        # 出来（流式延迟）不拦——那正是预判最容易错过的情形。
        if self._ends_sentence(last_partial):
            return _block('partial_final')
        # cur 含段尾后已攒的静音，段长近似 cur 长减静音；粗筛即可，
        # 切段时还会按真实段长复核。
        if len(cur) < int((SMART_TURN_MIN_SEGMENT_SECONDS
                           + SMART_TURN_SPEC_SILENCE_SECONDS) * TARGET_RATE):
            return _block('too_short')
        if len(cur) > int((SMART_TURN_MAX_SEGMENT_SECONDS + 0.4) * TARGET_RATE):
            return _block('too_long')
        if not self._tail_silence_after_speech(cur):
            return _block('no_silence_sig')
        window = np.array(hist[-8 * TARGET_RATE:], dtype=np.float32)
        state = {'cur_start': cur_start, 'launch_fed': fed, 'p': None,
                 'ms': 0.0, 'done': threading.Event()}

        def _run():
            t0 = time.time()
            state['p'] = det.probability(window)
            state['ms'] = (time.time() - t0) * 1000
            state['done'].set()

        threading.Thread(target=_run, daemon=True,
                         name='smart-turn-spec').start()
        self._smart_turn_stats['spec_launched'] += 1
        return state

    def _smart_turn_veto(self, cur, rel, end_idx, fed, hist, hist_start,
                         last_partial, spec):
        """VAD 切段时决定是否持有（只否决、不提前切）。

        优先取后台预判结果（新增延迟约 0）；预判缺失/过期/没赶上时
        同步推理一次兜底（窗口止于段尾，与离线校准一致；此时流式
        解码负载低，实测约 50-140ms，只发生在预判错过的段尾）。
        段太短/太长、流式文本已句末标点收尾、模型不可用或出错，
        一律不否决（与加入前行为一致）。
        """

        det = self._smart_turn
        if det is None or not det.available:
            return False
        if rel < int(SMART_TURN_MIN_SEGMENT_SECONDS * TARGET_RATE):
            return False
        if rel > int(SMART_TURN_MAX_SEGMENT_SECONDS * TARGET_RATE):
            return False
        if self._ends_sentence(last_partial):
            return False
        p = None
        how = ''
        if spec is not None and spec['cur_start'] == fed - len(cur) \
                and end_idx - int(0.3 * TARGET_RATE) \
                <= spec['launch_fed'] \
                <= end_idx + int(0.45 * TARGET_RATE):
            t0 = time.time()
            ready = spec['done'].wait(SMART_TURN_SPEC_JOIN_SECONDS)
            wait_ms = (time.time() - t0) * 1000
            if ready and spec['p'] is not None:
                p = spec['p']
                how = '预判推理 %.0fms 等待 %.0fms' % (spec['ms'], wait_ms)
        if p is None:
            self._smart_turn_stats['missed'] += 1
            self._smart_turn_stats['fallback'] += 1
            start = max(hist_start, end_idx - 8 * TARGET_RATE)
            if hist_start <= start < end_idx <= hist_start + len(hist):
                window = hist[start - hist_start:end_idx - hist_start]
            else:
                window = cur[:rel][-8 * TARGET_RATE:]
            t0 = time.time()
            p = det.probability(window)
            how = '同步推理 %.0fms' % ((time.time() - t0) * 1000)
            if p is None:
                return False
        self._smart_turn_stats['checked'] += 1
        veto = p < SMART_TURN_VETO_THRESHOLD
        self.log.info('语义断句：P(说完)=%.3f %s %s',
                      p, how, '持有等待' if veto else '正常切句')
        if veto:
            self._smart_turn_stats['vetoed'] += 1
        return veto

    @staticmethod
    def _speech_resumed(tail, ref):
        """持有切点之后是否已有新语音（纯函数）：50ms 帧 RMS 连续 2 帧过门限。

        门限按被持有段的能量自适应（与 _find_pause_cut 同风格）；跳过尾巴
        前 100ms（段尾溢出/换气声）。sherpa VAD 的 is_speech_detected 在
        段弹出后仍为 True（实测），不能用来判恢复，故用能量。
        """

        if tail is None or len(tail) < int(0.15 * TARGET_RATE):
            return False
        frame = int(0.05 * TARGET_RATE)
        thr = 0.008
        if ref is not None and len(ref) >= frame:
            n = len(ref) // frame
            seg = ref[:n * frame].reshape(n, frame).astype(np.float64)
            rms = np.sqrt(np.mean(seg * seg, axis=1) + 1e-12)
            thr = max(0.008, 0.15 * float(np.percentile(rms, 90)))
        body = tail[int(0.1 * TARGET_RATE):]
        n = len(body) // frame
        if n < 2:
            return False
        seg = body[:n * frame].reshape(n, frame).astype(np.float64)
        rms = np.sqrt(np.mean(seg * seg, axis=1) + 1e-12)
        run = 0
        for v in rms:
            run = run + 1 if v >= thr else 0
            if run >= 2:
                return True
        return False

    # ---------- 主循环 ----------
    def run(self):
        try:
            self.callbacks['state']('connecting', 'X-ASR')
            self._init_engine()
            if self.stop_event.is_set():
                return
            self.callbacks['state']('connected', 'X-ASR')
            self._loop()
        except Exception as exc:
            if not self.stop_event.is_set():
                self.log.exception('X-ASR 本地引擎异常')
                self.callbacks['state']('failed', '%s: %s' % (type(exc).__name__, exc))
        finally:
            self.callbacks['state']('stopped', '')

    def _loop(self):
        stream = self._online.create_stream()
        last_partial = ''
        fed = 0
        bnd_prefix = None
        bnd_fed = 0
        bnd_stable = 0
        hist_start = 0
        hist = np.zeros(0, dtype=np.float32)
        cur = np.zeros(0, dtype=np.float32)
        hold_end_idx = None      # 语义断句持有中的切点（绝对送音位置）
        hold_deadline_fed = 0    # 静音持有上限对应的送音位置
        hold_merged = False      # 持有期间语音已恢复，等下一段结束合并定稿
        spec = None              # 语义断句后台预判状态（见 _smart_turn_spec_launch）
        while not self.stop_event.is_set():
            if self._flush_requested:
                self._flush_requested = False
                if len(cur) >= TARGET_RATE // 2:
                    self._emit_final(cur)
                cur = np.zeros(0, dtype=np.float32)
                hold_end_idx = None
                hold_merged = False
                spec = None
                self._reset_vad()
                stream = self._online.create_stream()
                last_partial = ''
                bnd_prefix = None
                bnd_stable = 0
            data = self.audio.get(0.2)
            if not data:
                continue
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            if samples.size == 0:
                continue
            fed += int(samples.size)
            cur = np.concatenate([cur, samples])
            hist = np.concatenate([hist, samples])
            keep_from = max(hist_start, fed - 9 * TARGET_RATE)  # 9 秒：语义断句窗口要段尾前 8 秒
            if keep_from > hist_start:
                hist = hist[keep_from - hist_start:]
                hist_start = keep_from
            self._vad.accept_waveform(samples)
            stream.accept_waveform(TARGET_RATE, samples)
            while self._online.is_ready(stream):
                self._online.decode_stream(stream)
            text = self._result_text(self._online.get_result(stream))
            if text != last_partial:
                last_partial = text
                if text:
                    self.callbacks['partial'](text, '')
            # 句界跟踪：partial 内部出现句末标点 = 前一句已说完。记下前缀
            # 与当时的送音位置；后续更新里前缀保持不变（哪怕尾巴继续长）
            # 即视为稳定。识别改口把前缀改掉时重新跟踪。
            _bnd = self._sentence_boundary_end(text)
            if bnd_prefix is None:
                if _bnd > 0:
                    bnd_prefix = text[:_bnd]
                    bnd_fed = fed
                    bnd_stable = 0
            elif text.startswith(bnd_prefix):
                bnd_stable += 1
            else:
                bnd_prefix = None
                bnd_stable = 0
                if _bnd > 0:
                    bnd_prefix = text[:_bnd]
                    bnd_fed = fed
            if hold_end_idx is None:
                # 段尾静音初现就后台预判说完与否，推理藏进 VAD 的静音等待。
                spec = self._smart_turn_spec_launch(cur, hist, fed, last_partial, spec)
            seg_drained = False
            while not self._vad.empty():
                seg = self._vad_front()
                seg_drained = True
                # 注意：必须先拷贝 samples/start 再 pop——pop 后 segment 即被销毁、samples 清空。
                seg_samples = np.array(seg.samples, dtype=np.float32)
                end_idx = int(seg.start) + len(seg_samples)
                self._vad.pop()
                # 定稿音频取 cur 到本段结尾为止的整段，不用 seg.samples：
                # Silero 段起点会迟报（实测吃掉 0.2~1s 段首），只发
                # seg.samples 时被吃掉的段首又随 cur 清零被丢弃，永远
                # 丢词（“没问”、“分断”的“分”均实测丢过）。cur 自上次
                # 定稿起无间断累积，按段尾切分即无缝覆盖、每份音频恰好
                # 定稿一次；段尾必落在静音里，不粘连下一句。映射异常
                # （段尾不在 cur 内）时回退到 seg.samples 老行为。
                _rel = end_idx - (fed - len(cur))
                if hold_end_idx is not None:
                    # 语义断句持有中又有新段结束：两段合并定稿（治停顿撕句），
                    # 定稿音频仍是 cur 到新段尾，覆盖无间断。
                    self._smart_turn_stats['merged'] += 1
                    self.log.info('语义断句：持有后新段结束，合并定稿（持有切点 %.1fs → 合并段尾 %.1fs）',
                                  hold_end_idx / TARGET_RATE, end_idx / TARGET_RATE)
                    hold_end_idx = None
                    hold_merged = False
                    spec = None
                elif self._smart_turn_veto(cur, _rel, end_idx, fed, hist, hist_start,
                                           last_partial, spec):
                    # 模型确信没说完：先不定稿、不重置流式识别，cur 继续累积。
                    # 静音持续到段尾后 SMART_TURN_HOLD_SECONDS 仍无新语音就按
                    # 原切点定稿；语音恢复则等下一段结束合并（见下方持有处理）。
                    hold_end_idx = end_idx
                    hold_deadline_fed = end_idx + int(SMART_TURN_HOLD_SECONDS * TARGET_RATE)
                    hold_merged = False
                    spec = None
                    continue
                if int(TARGET_RATE * 0.25) <= _rel <= len(cur):
                    self._emit_final(cur[:_rel])
                    cur = cur[_rel:]
                elif _rel > len(cur):
                    # VAD 段跨越了多次提前定稿：段内前几句已逐句发出，
                    # seg_samples 是整段旧音频，整段再发就会把前面几句
                    # 凑成一条重复大长句（2026-12-13 实测）。只发 cur
                    # 里还没定稿的余段。
                    if len(cur) >= int(TARGET_RATE * 0.25):
                        self._emit_final(cur)
                    cur = np.zeros(0, dtype=np.float32)
                else:
                    self._emit_final(seg_samples)
                    cur = np.zeros(0, dtype=np.float32)
                spec = None
                bnd_prefix = None
                bnd_stable = 0
                stream = self._online.create_stream()
                last_partial = ''
                if hist_start <= end_idx < fed and fed - end_idx <= 3 * TARGET_RATE:
                    replay = hist[end_idx - hist_start:]
                    if len(replay) > 0:
                        stream.accept_waveform(TARGET_RATE, replay)
                        while self._online.is_ready(stream):
                            self._online.decode_stream(stream)
                        cur = replay.copy()
            if hold_end_idx is not None:
                _hold_rel = hold_end_idx - (fed - len(cur))
                if not hold_merged:
                    _tail = cur[_hold_rel:] if 0 <= _hold_rel <= len(cur) else np.zeros(0, dtype=np.float32)
                    if self._speech_resumed(_tail, cur[:_hold_rel] if _hold_rel > 0 else cur):
                        hold_merged = True
                        self.log.info('语义断句：持有期间语音恢复，转合并等待下一段结束')
                    elif fed >= hold_deadline_fed:
                        # 静音持有到上限：按原切点定稿。新增延迟约持有上限
                        # 减 VAD 本来已等的静音窗（约 0.4s），有界。
                        self._smart_turn_stats['expired'] += 1
                        _held_ms = (fed - hold_end_idx) / TARGET_RATE * 1000
                        self.log.info('语义断句：段尾后 %.0fms 无新语音，按原切点定稿'
                                      '（较原切点多等约 %.0fms）',
                                      _held_ms,
                                      _held_ms - XASR_VAD_MIN_SILENCE * 1000)
                        hold_end_idx = None
                        spec = None
                        if int(TARGET_RATE * 0.25) <= _hold_rel <= len(cur):
                            self._emit_final(cur[:_hold_rel])
                            cur = cur[_hold_rel:]
                        else:
                            self._emit_final(cur)
                            cur = np.zeros(0, dtype=np.float32)
                        bnd_prefix = None
                        bnd_stable = 0
                        stream = self._online.create_stream()
                        last_partial = ''
                        text = ''
                        if len(cur) > 0:
                            _rep = cur[-6 * TARGET_RATE:]
                            stream.accept_waveform(TARGET_RATE, _rep)
                            while self._online.is_ready(stream):
                                self._online.decode_stream(stream)
                        seg_drained = True  # 本轮已定稿，跳过提前定稿（文本已过期）
                if hold_end_idx is not None and hold_merged \
                        and len(cur) >= int(SMART_TURN_MERGE_MAX_SECONDS * TARGET_RATE):
                    # 合并等待超上限（连续说话且句界验证一直没过）：按持有切点
                    # 定稿前半，余段继续，避免首句延迟无界增长。
                    self.log.info('语义断句：合并等待超 %.0fs 上限，按持有切点定稿前半',
                                  SMART_TURN_MERGE_MAX_SECONDS)
                    hold_end_idx = None
                    hold_merged = False
                    spec = None
                    if int(TARGET_RATE * 0.25) <= _hold_rel <= len(cur):
                        self._emit_final(cur[:_hold_rel])
                        cur = cur[_hold_rel:].copy()
                    stream = self._online.create_stream()
                    _rep = cur[-6 * TARGET_RATE:]
                    if len(_rep) > 0:
                        stream.accept_waveform(TARGET_RATE, _rep)
                        while self._online.is_ready(stream):
                            self._online.decode_stream(stream)
                    last_partial = ''
                    text = ''
                    bnd_prefix = None
                    bnd_stable = 0
                    seg_drained = True
            if not seg_drained and len(cur) >= int(XASR_MAX_SEGMENT_SECONDS * TARGET_RATE):
                # 兜底强切：连续说话无停顿（看视频/长独白）时 VAD 与提前
                # 定稿都可能长时间不切段，段缓冲会无限增长（2026-12-09
                # 65 秒段事故）。到上限即强制定稿并全量重置。
                # 强切也先尝试句界对齐：验证通过的句界就只发前缀、余段
                # 继续攒；找不到才整段强发（分块解码兜底，不回退到整段
                # 单次解码的崩溃老路）。
                hold_end_idx = None
                hold_merged = False
                spec = None
                _res = self._try_verified_cut(cur, len(cur), fed - len(cur))
                if _res is not None:
                    _cut, _raw = _res
                    _rest = cur[_cut:]
                    self.log.info('长段强切：连续音频 %.1fs 达到上限，按句界切分（切点 %.1fs）',
                                  len(cur) / TARGET_RATE, _cut / TARGET_RATE)
                    self._emit_final(cur[:_cut], _raw)
                    cur = _rest.copy()
                    # VAD 不动（同提前定稿的理由）；只重置流式 stream。
                    stream = self._online.create_stream()
                    _rep = _rest[-6 * TARGET_RATE:]
                    if len(_rep) > 0:
                        stream.accept_waveform(TARGET_RATE, _rep)
                        while self._online.is_ready(stream):
                            self._online.decode_stream(stream)
                else:
                    self.log.info('长段强切：连续音频 %.1fs 达到上限，强制定稿',
                                  len(cur) / TARGET_RATE)
                    self._emit_final(cur)
                    cur = np.zeros(0, dtype=np.float32)
                    self._reset_vad()
                    stream = self._online.create_stream()
                last_partial = ''
                text = ''
                bnd_prefix = None
                bnd_stable = 0
            if not seg_drained:
                if self._should_early_final(text, self._iter_prev, len(cur) / TARGET_RATE):
                    # 字面情形触发——但触发只说明“某句刚说完”：句末标点是
                    # 下一句开口后才回填的，此刻 cur 已含下一句开头，整段
                    # 直发必然撕句（2026-12-09 实测 “…what you are, people.”
                    # 事故）。改走验证式切分，余下音频回放续识。
                    _res = self._try_verified_cut(cur, len(cur), fed - len(cur))
                    if _res is not None:
                        _cut, _raw = _res
                        _rest = cur[_cut:]
                        self.early_finals += 1
                        self.log.info('提前定稿：句界验证通过（切点 %.1fs / 本段 %.1fs）',
                                      _cut / TARGET_RATE, len(cur) / TARGET_RATE)
                        self._emit_final(cur[:_cut], _raw)
                        cur = _rest.copy()
                        hold_end_idx = None
                        hold_merged = False
                        spec = None
                        # VAD 不动：其进行中段落跨越切点，段尾仍是余段的
                        # 有效句界（整块回放进刚 reset 的 VAD 会把它喂聋，
                        # 见构建说明 6）。只重置流式 stream 并回放余段
                        # （≤6s）供显示与句界跟踪。
                        stream = self._online.create_stream()
                        _rep = _rest[-6 * TARGET_RATE:]
                        if len(_rep) > 0:
                            stream.accept_waveform(TARGET_RATE, _rep)
                            while self._online.is_ready(stream):
                                self._online.decode_stream(stream)
                        last_partial = ''
                        text = ''
                        bnd_prefix = None
                        bnd_stable = 0
                elif bnd_prefix is not None and bnd_stable >= 1:
                    # 句界情形触发——bnd_fed 是标点“被看见”的时刻（含识别
                    # 延迟与下一句的开头），不能直接当切点。改走验证式切分：
                    # 以它为 hint 往前找真实停顿并解码验证；验证通过才切，
                    # 不过则放弃本次跟踪、等下一个句界。
                    _seg_start_fed = fed - len(cur)
                    _res = self._try_verified_cut(cur, bnd_fed - _seg_start_fed, _seg_start_fed)
                    if _res is not None:
                        _cut, _raw = _res
                        _rest = cur[_cut:]
                        self.early_finals += 1
                        self.log.info('提前定稿：句界验证通过（切点 %.1fs / 本段 %.1fs）',
                                      _cut / TARGET_RATE, len(cur) / TARGET_RATE)
                        self._emit_final(cur[:_cut], _raw)
                        cur = _rest.copy()
                        hold_end_idx = None
                        hold_merged = False
                        spec = None
                        # VAD 不动（同路径 a 的理由）；只重置流式 stream。
                        stream = self._online.create_stream()
                        _rep = _rest[-6 * TARGET_RATE:]
                        if len(_rep) > 0:
                            stream.accept_waveform(TARGET_RATE, _rep)
                            while self._online.is_ready(stream):
                                self._online.decode_stream(stream)
                        last_partial = ''
                        text = ''
                    bnd_prefix = None
                    bnd_stable = 0
            self._iter_prev = text
        try:
            self._vad.flush()
            while not self._vad.empty():
                seg = self._vad_front()
                seg_samples = np.array(seg.samples, dtype=np.float32)
                end_idx = int(seg.start) + len(seg_samples)
                self._vad.pop()
                _rel = end_idx - (fed - len(cur))
                if int(TARGET_RATE * 0.25) <= _rel <= len(cur):
                    self._emit_final(cur[:_rel])
                    cur = cur[_rel:]
                elif _rel > len(cur):
                    # 同主循环：提前定稿已消费段内前句，只发余段防重复大长句。
                    if len(cur) >= int(TARGET_RATE * 0.25):
                        self._emit_final(cur)
                    cur = np.zeros(0, dtype=np.float32)
                else:
                    self._emit_final(seg_samples)
                hold_end_idx = None
            if hold_end_idx is not None and len(cur) >= TARGET_RATE // 4:
                # 语义断句持有中的音频 VAD 已弹出、flush 不会再产段，整段定稿。
                self._emit_final(cur)
        except Exception:
            pass


def srt_time(seconds):
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int(seconds % 3600 // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms >= 1000:
        s, ms = s + 1, 0
    return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'

def build_srt(entries):
    '''每条时长按语速估算，且不跨到下一句（原版每块只活 0.8 秒，播放器里看不见）。'''

    blocks, total = [], len(entries)
    for i, entry in enumerate(entries, 1):
        start = entry.get('t0', 0.0)
        en = (entry.get('en') or '').strip()
        span = max(1.2, min(9.0, len(en.split()) / 2.5 or 1.2))
        end = start + span
        if i < total:
            nxt = entries[i].get('t0', 0.0)
            if nxt > start:
                end = min(end, nxt)
        end = max(end, start + 0.8)
        zh = (entry.get('zh') or '').strip()
        body = f'{zh}\n{en}' if zh and not is_placeholder_zh(zh) else en
        blocks.append(f'{i}\n{srt_time(start)} --> {srt_time(end)}\n{body}\n')
        continue
    return '\n'.join(blocks)

def build_txt(entries):
    lines = []
    for entry in entries:
        zh = (entry.get('zh') or '').strip()
        en = (entry.get('en') or '').strip()
        speaker = entry.get('speaker') or ''
        prefix = f'[{speaker}] ' if speaker else ''
        lines.append(f'{prefix}{en}')
        if zh and not is_placeholder_zh(zh):
            lines.append(zh)
        lines.append('')
    return '\n'.join(lines)

def build_markdown(entries, title):
    out = [f'# {title}', '']
    for entry in entries:
        zh = (entry.get('zh') or '').strip()
        en = (entry.get('en') or '').strip()
        speaker = entry.get('speaker') or ''
        stamp = time.strftime('%H:%M:%S', time.localtime(entry.get('wall', time.time())))
        head = f'**{stamp}**' + (f' · Speaker {speaker}' if speaker else '')
        out.append(f'{head}  ')
        out.append(f'> {en}  ')
        if zh and not is_placeholder_zh(zh):
            out.append(zh)
        out.append('')
        continue
    return '\n'.join(out)

UI_SCALE = 1.0

def enable_dpi_awareness():
    '''声明每显示器 DPI 感知，否则 125%/150% 缩放下窗口被位图拉伸、字发虚。'''

    if sys.platform != 'win32':
        return 1.0
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        hdc = ctypes.windll.user32.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
        ctypes.windll.user32.ReleaseDC(0, hdc)
        if dpi:
            return max(1.0, float(dpi) / 96.0)
    except Exception:
        pass
    return 1.0

def lighten_color(hex_color, amount=0.12):
    try:
        c = str(hex_color).lstrip('#')
        if len(c) != 6:
            return hex_color
        r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
        r = min(255, int(r + (255 - r) * amount))
        g = min(255, int(g + (255 - g) * amount))
        b = min(255, int(b + (255 - b) * amount))
        return f'#{r:02x}{g:02x}{b:02x}'
    except Exception:
        return hex_color

def apply_ttk_theme(root):
    '''ttk 部件跟着深色面板走，但输入框统一做成暖白纸片。

    之前 sv-ttk 把 Combobox / Spinbox 的输入区一起压成近黑色，密码框、模型名、
    参数值都像“关掉了”。这里在主题加载完之后覆盖输入区样式：暖白底、深墨字、
    金色细边、聚焦时青绿边，既保留深色编辑台，也把可输入的控件重新拉亮。
    '''

    theme = 'default'
    try:
        style = ttk.Style(root)
    except Exception:
        try:
            style = ttk.Style(root)
            try:
                style.theme_use('clam')
            except Exception:
                pass
        except Exception:
            return 'default'
        panel, field, accent = '#121A23', '#0B0F14', '#1C2835'
        fg, muted, line = '#EAF0F6', '#A9B5C4', '#263445'
        style.configure('.', background=panel, foreground=fg, fieldbackground=field, bordercolor=line, lightcolor=panel, darkcolor=panel, troughcolor=field, focuscolor=field, selectbackground=field, selectforeground=fg)
        style.configure('Vertical.TScrollbar', background=accent, troughcolor=field, bordercolor=field, arrowcolor=fg, borderwidth=0)
        style.map('Vertical.TScrollbar', background=[('active', lighten_color(accent, 0.18))])
        theme = 'clam-dark'
    try:
        style = ttk.Style(root)
        style.configure('TCombobox', fieldbackground=INPUT_BG, background=INPUT_BG, foreground=INPUT_FG, arrowcolor=INPUT_FG, bordercolor=INPUT_BORDER, lightcolor=INPUT_BG, darkcolor=INPUT_BG, padding=4, borderwidth=0)
        style.map('TCombobox', fieldbackground=[('readonly', INPUT_BG), ('disabled', INPUT_DISABLED)], foreground=[('readonly', INPUT_FG), ('disabled', INPUT_MUTED)], selectbackground=[('readonly', INPUT_SELECT)], selectforeground=[('readonly', INPUT_FG)], arrowcolor=[('!disabled', INPUT_FG), ('disabled', INPUT_MUTED)], bordercolor=[('focus', INPUT_FOCUS), ('!focus', INPUT_BORDER)])
        style.configure('TSpinbox', fieldbackground=INPUT_BG, background=INPUT_BG, foreground=INPUT_FG, arrowcolor=INPUT_FG, bordercolor=INPUT_BORDER, lightcolor=INPUT_BG, darkcolor=INPUT_BG, insertcolor=INPUT_FG, padding=4)
        style.map('TSpinbox', fieldbackground=[('readonly', INPUT_BG), ('disabled', INPUT_DISABLED)], foreground=[('readonly', INPUT_FG), ('disabled', INPUT_MUTED)], arrowcolor=[('!disabled', INPUT_FG), ('disabled', INPUT_MUTED)], bordercolor=[('focus', INPUT_FOCUS), ('!focus', INPUT_BORDER)])
        style.configure('TEntry', fieldbackground=INPUT_BG, foreground=INPUT_FG, bordercolor=INPUT_BORDER, insertcolor=INPUT_FG)
        for name in ('Paper.TCombobox', 'Paper.TSpinbox', 'Paper.TEntry'):
            style.configure(name, fieldbackground=PAPER_CARD, background=PAPER_CARD, foreground=PAPER_FG, arrowcolor=PAPER_FG, bordercolor=PAPER_LINE, lightcolor=PAPER_CARD, darkcolor=PAPER_CARD, insertcolor=PAPER_FG, padding=4)
            style.map(name, fieldbackground=[('readonly', PAPER_CARD), ('disabled', '#E2DAC9')], foreground=[('readonly', PAPER_FG), ('disabled', PAPER_MUTED)], selectbackground=[('readonly', '#C9E0D8')], selectforeground=[('readonly', PAPER_FG)], arrowcolor=[('!disabled', PAPER_FG), ('disabled', PAPER_MUTED)], bordercolor=[('focus', PAPER_FOCUS), ('!focus', PAPER_LINE)])
    except Exception:
        pass
    try:
        root.option_add('*TCombobox*Listbox.background', INPUT_BG)
        root.option_add('*TCombobox*Listbox.foreground', INPUT_FG)
        root.option_add('*TCombobox*Listbox.selectBackground', INPUT_SELECT)
        root.option_add('*TCombobox*Listbox.selectForeground', INPUT_FG)
        root.option_add('*TCombobox*Listbox.font', ('Segoe UI', 9))
    except Exception:
        pass
    return theme

def apply_dark_titlebar(root):
    if sys.platform != 'win32':
        return False
    try:
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(1)
        for attr in (20, 19):
            try:
                try:
                    if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                        return True
                except Exception:
                    continue
            except Exception:
                break
            continue
    except Exception:
        pass
    return False

def decorate_buttons(root):
    '''给深色底 tk.Button 加悬停提亮 + 手型指针。'''

    touched, stack = 0, [root]
    while stack:
        widget = stack.pop()
        try:
            stack.extend(widget.winfo_children())
        except Exception:
            continue
        if not isinstance(widget, tk.Button):
            continue
        try:
            base = widget.cget('bg')
            if not (isinstance(base, str) and base.startswith('#')):
                continue
        except Exception:
            continue
        try:
            hover = lighten_color(base)
            widget.bind('<Enter>', (lambda _e, w=widget, h=hover: w.config(bg=h)), add='+')
            widget.bind('<Leave>', (lambda _e, w=widget, b=base: w.config(bg=b)), add='+')
            widget.configure(cursor='hand2')
            touched += 1
        except Exception:
            continue
    return touched

class CaptionApp:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.log = setup_logging()
        self.glossary = Glossary()
        self.translator = Translator(self.cfg, self.glossary, self.log)
        # 本地 Ollama 常驻显存：不开预热第一句要等 6~8 秒模型加载，预热后首字 0.15 秒。
        if getattr(self.cfg, 'engine', '') == '本地 Ollama':
            threading.Thread(target=self.translator.warmup, daemon=True).start()
        self.audio = AudioRing(max_seconds=20.0)
        self.jobs = queue.Queue(maxsize=JOB_MAX)
        self.skipped_jobs = 0
        self.chunker = self._make_chunker()
        self.captures = None
        self.stt = None
        self.entries = []
        self.entry_seq = 0
        self.entry_lock = threading.Lock()
        self.pairs = []
        self.pairs_lock = threading.Lock()
        self.closing = False
        self._shutdown_lock = threading.Lock()
        atexit.register(self._emergency_stop)
        self.session_started = None
        self.clock_offset = 0.0
        self.wall_started = time.time()
        self.duration_job = None
        self.tick_job = None
        self.last_latency = None
        self.generation = 0
        self.ollama_up = None
        self.model_up = None
        self.focus_mode = False
        self.focus_sync_job = None
        self.input_label_text = ''
        self.ui_queue = queue.Queue()
        self.ui_job = None
        self.latency_value = None
        self.worker = None
        self.workers = []
        self.live_lines = 0
        self.live_pending = ''
        self.live_last_paint = 0.0
        self.live_paint_job = None
        # 实时行也要带译文：边说边译，别让用户干等整句 final 才看见中文。
        self.live_zh = ''
        self.live_zh_src = ''
        self.live_zh_req_src = ''
        self.live_zh_seq = 0
        # 拾音暂停：只是不再把真实音频送进识别流，采集与识别连接都保持不动。
        self.paused = False
        self.live_zh_busy = False
        self.live_zh_last_req = 0.0
        self.live_zh_words = 0
        self.live_jobs = queue.Queue(maxsize=1)
        self.live_translator = None
        self.live_worker = None
        # 列表里正在说的那一条（还没 final）：像 Sokuji 一样原地生长，final 到了就定稿。
        self.live_entry = None
        self.live_draft = ''
        self._live_newline_at = None
        self._follow_bottom = True
        self._chunked_asr = False
        self._local_asr = False
        self._local_partial_prev = ''
        self._local_stable = ''
        self._local_post = None
        self.last_headers = {}
        self._capture_restarts = 0
        self._capture_restart_at = 0.0
        self._silence_warned = False
        self._stall_warned = False
        self._input_base_label = ''
        self._last_voice_at = 0.0
        self._last_partial_at = 0.0
        self._auto_switch_tried = False
        self._forced_commit_at = 0.0
        self._forced_endpoint_at = 0.0
        # 5.0：音频前处理与前缀提交的状态
        self._denoiser = None
        self._vad = None
        self._vad_consumed_end = 0.0
        self._vad_forced_at = 0.0
        self.live_ck_en = ''
        self.live_ck_zh = ''
        self.root.title('LiveCaption 5.1 — 实时同传')
        self.scale = UI_SCALE
        # 窗口尺寸不要跟着 DPI 无限放大：125%/150% 缩放下，1550x1075 会超出屏幕，
        # 底部控制条直接跑到屏幕外，看起来就像“开始按钮消失”。
        want_w, want_h = int(1240 * self.scale), int(780 * self.scale)
        try:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            max_w = max(900, min(int(1460), sw - 60))
            max_h = max(600, min(int(760), sh - 110))
            self.root.geometry(f'{min(want_w, max_w)}x{min(want_h, max_h)}+40+40')
            self.root.minsize(980, 600)
        except Exception:
            self.root.geometry(f'{want_w}x{want_h}+40+40')
        self.root.configure(bg='#0B0F14')
        self.root.attributes('-topmost', bool(self.cfg.always_on_top))
        self.theme_name = apply_ttk_theme(self.root)
        self._build_ui()
        apply_dark_titlebar(self.root)
        decorate_buttons(self.root)
        self.log.info('界面主题：%s · 缩放 %.2f', self.theme_name, self.scale)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self._bind_keys()
        self._start_worker()
        self.root.after(300, self.check_environment)
        self.root.after(200, self._tick_loop)
        self.root.after(60, self._pump_ui)

    def _make_chunker(self):
        hold = float(self.cfg.pause_seconds)
        if not getattr(self, '_chunked_asr', False):
            # AssemblyAI 自己按停顿切句（服务端 final 约 1~2 秒就到），
            # 本地再按 2 秒切一次会把句子拦腰截断、随后又和整句 final 重复上屏。
            hold = max(hold, 8.0)
        return Chunker(mode=self.cfg.segmentation, min_words=self.cfg.min_words, max_words=self.cfg.max_words, hold_seconds=hold)

    def _start_worker(self, count=TRANSLATE_WORKERS):
        # 两条翻译线程并行：一条卡在 DeepSeek 超时上时，另一条还能继续出译文。
        # 以前单线程串行，前面一条卡 30 秒，后面整排字幕就一起停在「翻译中…」。
        for _ in range(max(1, count)):
            th = threading.Thread(target=self._translation_worker, daemon=True, name='translate')
            th.start()
            self.workers.append(th)
        self.worker = self.workers[0] if self.workers else None

    def _ensure_worker(self):
        '''翻译线程意外退出时自动拉起：它一死，界面就只剩“翻译中…”，很难查。'''

        if self.closing:
            return
        self.workers = [t for t in self.workers if t.is_alive()]
        if len(self.workers) < TRANSLATE_WORKERS:
            self.log.warning('翻译线程只剩 %d 条，补齐', len(self.workers))
            self._start_worker(TRANSLATE_WORKERS - len(self.workers))

    def _build_ui(self):
        header = tk.Frame(self.root, bg='#0E1721', height=int(88 * self.scale))
        header.pack(fill='x')
        self.header = header
        header.pack_propagate(False)
        tk.Frame(header, bg='#5BD6C4', width=3).pack(side='left', fill='y')
        brand = tk.Frame(header, bg='#0E1721', padx=18)
        brand.pack(side='left', fill='y')
        logo = tk.Canvas(brand, width=46, height=46, bg='#0E1721', highlightthickness=0)
        logo.pack(side='left', pady=18)
        logo.create_oval(2, 2, 44, 44, fill='#5BD6C4', outline='')
        logo.create_text(23, 23, text='LC', fill='#081016', font=('Segoe UI', 15, 'bold'))
        titles = tk.Frame(brand, bg='#0E1721')
        titles.pack(side='left', padx=(14, 0))
        tk.Label(titles, text='LIVE CAPTION · 5.1', fg='#D8B36A', bg='#0E1721', font=('Segoe UI', 8, 'bold')).pack(anchor='w')
        tk.Label(titles, text='实时同传', fg='#F6F8FA', bg='#0E1721', font=('Microsoft YaHei UI', 20, 'bold')).pack(anchor='w', pady=(1, 0))
        self.subtitle_title = tk.Label(titles, text='English → 中文 · AssemblyAI / X-ASR / DeepSeek', fg='#8592A4', bg='#0E1721', font=('Microsoft YaHei UI', 9))
        self.subtitle_title.pack(anchor='w')
        pill = tk.Frame(header, bg='#162330', padx=14, pady=7)
        pill.pack(side='right', padx=18)
        tk.Label(pill, text='●', fg='#5BD6C4', bg='#162330', font=('Segoe UI', 9, 'bold')).pack(side='left', padx=(0, 7))
        self.top_status = tk.Label(pill, text='就绪', fg='#DCE6F2', bg='#162330', font=('Segoe UI', 9, 'bold'))
        self.top_status.pack(side='left')
        sep_top = tk.Frame(self.root, bg='#263445', height=1)
        sep_top.pack(fill='x')
        self.sep_top = sep_top
        self.bottom_hint = tk.Label(self.root, text='F9 开始/停止 · Ctrl+P 暂停/恢复拾音 · F11 专注模式（全屏只看字幕）· Ctrl+= / Ctrl+- 字号 · 日志：%s' % LOG_DIR, bg='#0E1721', fg='#7E8B9D', anchor='w', padx=14, pady=5, font=('Segoe UI', 8))
        self.bottom_hint.pack(fill='x', side='bottom')

        # 控制条固定在窗口顶部（标题栏下方），不随字幕区/右栏/窗口高度变化。
        # 这样窗口化、最大化、F11 全屏都能看到开始按钮。
        controls = tk.Frame(self.root, bg='#0E1721', padx=18, pady=8)
        controls.pack(fill='x')
        self.controls = controls
        self.start_button = tk.Button(controls, text='开始同传  F9', command=self.start, bg='#2D7F68', fg='white', activebackground='#3AA184', relief='flat', padx=18, pady=8, font=('Segoe UI', 9, 'bold'))
        self.start_button.pack(side='left', padx=(0, 8))
        self.stop_button = tk.Button(controls, text='停止', command=self.stop, state='disabled', bg='#864A55', fg='white', activebackground='#A05D68', relief='flat', padx=18, pady=8, font=('Segoe UI', 9, 'bold'))
        self.stop_button.pack(side='left', padx=6)
        self.pause_button = tk.Button(controls, text='⏸ 暂停拾音', command=self.toggle_pause, state='disabled', bg='#1C2835', fg='#EAF0F6', activebackground='#24323F', relief='flat', padx=14, pady=8, font=('Segoe UI', 9))
        self.pause_button.pack(side='left', padx=6)
        for text, command in ('导出', self.export_dialog), ('复制全部', self.copy_all), ('清空', self.clear):
            tk.Button(controls, text=text, command=command, bg='#1C2835', fg='#EAF0F6', relief='flat', padx=14, pady=8, font=('Segoe UI', 9)).pack(side='left', padx=6)
        self.follow_button = tk.Button(controls, text='↓ 回到底部', command=self.scroll_bottom, bg='#1C2835', fg='#EAF0F6', relief='flat', padx=12, pady=8, font=('Segoe UI', 9))
        self.follow_button.pack(side='right', padx=3)
        tk.Button(controls, text='A−', command=(lambda: self.change_font(-1)), bg='#1C2835', fg='#EAF0F6', relief='flat', padx=11, pady=8, font=('Segoe UI', 9)).pack(side='right', padx=3)
        tk.Button(controls, text='A+', command=(lambda: self.change_font(1)), bg='#1C2835', fg='#EAF0F6', relief='flat', padx=11, pady=8, font=('Segoe UI', 9)).pack(side='right', padx=3)
        self.mic_badge = tk.Label(controls, text='MIC —', fg='#8592A4', bg='#162330', padx=10, pady=6, font=('Segoe UI', 8, 'bold'))
        self.mic_badge.pack(side='left', padx=(16, 0))
        sep_bottom = tk.Frame(self.root, bg='#263445', height=1)
        sep_bottom.pack(fill='x')
        self.sep_bottom = sep_bottom

        content = tk.Frame(self.root, bg='#0B0F14', padx=18, pady=16)
        content.pack(fill='both', expand=True)
        self.content = content
        content.grid_rowconfigure(0, weight=1)
        content.grid_columnconfigure(0, weight=1)
        content.grid_columnconfigure(1, minsize=int(404 * self.scale))
        left = tk.Frame(content, bg='#0B0F14')
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 18))
        right_outer = tk.Frame(content, bg='#121A23', width=int(404 * self.scale), highlightbackground='#263445', highlightthickness=1)
        right_outer.grid(row=0, column=1, sticky='nsew')
        right_outer.pack_propagate(False)
        self.right_outer = right_outer
        right_canvas = tk.Canvas(right_outer, bg='#121A23', highlightthickness=0, width=int(384 * self.scale))
        right_bar = tk.Scrollbar(right_outer, orient='vertical', command=right_canvas.yview)
        right_canvas.configure(yscrollcommand=right_bar.set)
        right_bar.pack(side='right', fill='y')
        right_canvas.pack(side='left', fill='both', expand=True)
        right = tk.Frame(right_canvas, bg='#121A23', padx=18, pady=16)
        right_canvas.create_window((0, 0), window=right, anchor='nw', width=int(372 * self.scale))
        right.bind('<Configure>', (lambda _e: right_canvas.configure(scrollregion=right_canvas.bbox('all'))))
        def _on_wheel(event):
            right_canvas.yview_scroll(int(-event.delta / 120), 'units')

        right_canvas.bind('<Enter>', (lambda _e: right_canvas.bind_all('<MouseWheel>', _on_wheel)))
        right_canvas.bind('<Leave>', (lambda _e: right_canvas.unbind_all('<MouseWheel>')))
        tk.Label(left, text='TRANSCRIPT  /  字幕', fg='#D8B36A', bg='#0B0F14', font=('Segoe UI', 8, 'bold')).pack(anchor='w', pady=(0, 6))
        status_wrap = tk.Frame(left, bg='#0F1720', highlightbackground='#263445', highlightthickness=1)
        status_wrap.pack(fill='x', pady=(0, 12))
        self.status_wrap = status_wrap
        tk.Frame(status_wrap, bg='#5BD6C4', width=3).pack(side='left', fill='y')
        self.partial_label = tk.Label(status_wrap, text='等待连接并开始同传……', anchor='w', justify='left', fg='#8592A4', bg='#0F1720', padx=13, pady=8, wraplength=int(720 * self.scale), font=('Segoe UI', 9))
        self.partial_label.pack(side='left', fill='x', expand=True)

        # 固定“当前一句”面板：说话时英文＋中文都在这里实时刷，不会被列表滚动带走。
        live_wrap = tk.Frame(left, bg='#0F1720', highlightbackground='#2C3E52', highlightthickness=1)
        live_wrap.pack(fill='x', pady=(0, 10))
        self.live_wrap = live_wrap
        tk.Frame(live_wrap, bg='#D8B36A', width=3).pack(side='left', fill='y')
        live_body = tk.Frame(live_wrap, bg='#0F1720', padx=13, pady=7)
        live_body.pack(side='left', fill='x', expand=True)
        tk.Label(live_body, text='▍实时', fg='#D8B36A', bg='#0F1720', anchor='w', font=('Segoe UI', 8, 'bold')).pack(anchor='w')
        self.live_en_label = tk.Label(live_body, text='等待说话…', anchor='w', justify='left', fg='#EAF0F6', bg='#0F1720', font=('Segoe UI', self.cfg.font_size, 'bold'), wraplength=int(660 * self.scale))
        self.live_en_label.pack(anchor='w', fill='x')
        self.live_zh_label = tk.Label(live_body, text='', anchor='w', justify='left', fg='#9AD7E8', bg='#0F1720', font=('Microsoft YaHei UI', self.cfg.font_size), wraplength=int(660 * self.scale))
        self.live_zh_label.pack(anchor='w', fill='x', pady=(3, 0))

        text_frame = tk.Frame(left, bg='#0D131B', highlightbackground='#263445', highlightthickness=1)
        text_frame.pack(fill='both', expand=True)
        self.text_frame = text_frame
        self.caption_text = tk.Text(text_frame, height=12, wrap='word', bg='#0D131B', fg='#EAF0F6', insertbackground='#ffffff', relief='flat', padx=20, pady=16, spacing1=8, spacing3=16, selectbackground='#1C3A40', selectforeground='#F6F8FA', font=('Segoe UI', self.cfg.font_size), state='disabled')
        scrollbar = tk.Scrollbar(text_frame, command=self.caption_text.yview, bg='#1C2835', troughcolor='#0D131B', activebackground='#5BD6C4', relief='flat', width=10)
        self._caption_scrollbar = scrollbar
        self.caption_text.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        self.caption_text.configure(yscrollcommand=scrollbar.set)
        self._apply_font(self.cfg.font_size)
        self._bind_follow_scroll()

        # F11 专注模式的右侧控制栏：标题、状态、实时面板、按钮全部收到右侧，
        # 左栏只留字幕，字幕区因此拿到整屏高度。正常模式下它一直隐藏。
        focus_side = tk.Frame(content, bg='#121A23', highlightbackground='#263445', highlightthickness=1)
        focus_side.grid(row=0, column=1, sticky='nsew')
        focus_side.grid_remove()
        self.focus_side = focus_side
        fs = tk.Frame(focus_side, bg='#121A23', padx=14, pady=12)
        fs.pack(fill='both', expand=True)
        tk.Label(fs, text='LIVE CAPTION · 5.1', fg='#D8B36A', bg='#121A23', anchor='w', font=('Segoe UI', 8, 'bold')).pack(fill='x')
        tk.Label(fs, text='实时同传', fg='#F6F8FA', bg='#121A23', anchor='w', font=('Microsoft YaHei UI', 15, 'bold')).pack(fill='x')
        self.focus_status = tk.Label(fs, text='就绪', fg='#9AB0C8', bg='#121A23', anchor='w', justify='left', wraplength=int(310 * self.scale), font=('Segoe UI', 8))
        self.focus_status.pack(fill='x', pady=(4, 10))
        fz = tk.Frame(fs, bg='#0F1720', highlightbackground='#2C3E52', highlightthickness=1)
        fz.pack(fill='x', pady=(0, 10))
        tk.Frame(fz, bg='#D8B36A', width=3).pack(side='left', fill='y')
        fzb = tk.Frame(fz, bg='#0F1720', padx=10, pady=7)
        fzb.pack(side='left', fill='x', expand=True)
        tk.Label(fzb, text='▍实时', fg='#D8B36A', bg='#0F1720', anchor='w', font=('Segoe UI', 8, 'bold')).pack(fill='x')
        self.focus_en = tk.Label(fzb, text='等待说话…', fg='#EAF0F6', bg='#0F1720', anchor='w', justify='left', wraplength=int(280 * self.scale), font=('Segoe UI', self.cfg.font_size, 'bold'))
        self.focus_en.pack(fill='x')
        self.focus_zh = tk.Label(fzb, text='', fg='#9AD7E8', bg='#0F1720', anchor='w', justify='left', wraplength=int(280 * self.scale), font=('Microsoft YaHei UI', self.cfg.font_size))
        self.focus_zh.pack(fill='x', pady=(3, 0))
        self.focus_mic = tk.Label(fs, text='MIC —', fg='#8592A4', bg='#162330', anchor='w', padx=10, pady=5, font=('Segoe UI', 8, 'bold'))
        self.focus_mic.pack(fill='x', pady=(0, 10))
        self.focus_start = tk.Button(fs, text='开始同传  F9', command=self.start, bg='#2D7F68', fg='white', activebackground='#3AA184', relief='flat', pady=9, font=('Segoe UI', 9, 'bold'))
        self.focus_start.pack(fill='x', pady=(0, 6))
        self.focus_stop = tk.Button(fs, text='停止', command=self.stop, state='disabled', bg='#864A55', fg='white', activebackground='#A05D68', relief='flat', pady=7, font=('Segoe UI', 9, 'bold'))
        self.focus_stop.pack(fill='x', pady=(0, 6))
        self.focus_pause = tk.Button(fs, text='⏸ 暂停拾音', command=self.toggle_pause, state='disabled', bg='#1C2835', fg='#EAF0F6', activebackground='#24323F', relief='flat', pady=7, font=('Segoe UI', 9))
        self.focus_pause.pack(fill='x', pady=(0, 8))
        frow = tk.Frame(fs, bg='#121A23')
        frow.pack(fill='x', pady=(0, 6))
        for text, command in ('导出', self.export_dialog), ('复制全部', self.copy_all), ('清空', self.clear):
            tk.Button(frow, text=text, command=command, bg='#1C2835', fg='#EAF0F6', relief='flat', pady=6, font=('Segoe UI', 9)).pack(side='left', fill='x', expand=True, padx=2)
        frow2 = tk.Frame(fs, bg='#121A23')
        frow2.pack(fill='x')
        tk.Button(frow2, text='A＋', command=(lambda: self.change_font(1)), bg='#1C2835', fg='#EAF0F6', relief='flat', pady=6, font=('Segoe UI', 9)).pack(side='left', fill='x', expand=True, padx=2)
        tk.Button(frow2, text='A−', command=(lambda: self.change_font(-1)), bg='#1C2835', fg='#EAF0F6', relief='flat', pady=6, font=('Segoe UI', 9)).pack(side='left', fill='x', expand=True, padx=2)
        tk.Button(frow2, text='回到底部', command=self.scroll_bottom, bg='#1C2835', fg='#EAF0F6', relief='flat', pady=6, font=('Segoe UI', 9)).pack(side='left', fill='x', expand=True, padx=2)
        tk.Label(fs, text='F11 退出专注模式 · F9 开始/停止', fg='#6C7A8C', bg='#121A23', anchor='w', justify='left', wraplength=int(310 * self.scale), font=('Segoe UI', 8)).pack(fill='x', side='bottom', pady=(10, 0))

        self._build_right(right)

    def _section_header(self, parent, eyebrow, title, pady=(0, 10)):
        wrap = tk.Frame(parent, bg='#121A23')
        wrap.pack(fill='x', pady=pady)
        tk.Frame(wrap, bg='#5BD6C4', width=3, height=32).pack(side='left', padx=(0, 10))
        block = tk.Frame(wrap, bg='#121A23')
        block.pack(side='left', fill='x', expand=True)
        tk.Label(block, text=eyebrow, fg='#D8B36A', bg='#121A23', font=('Segoe UI', 7, 'bold')).pack(anchor='w')
        tk.Label(block, text=title, fg='#F6F8FA', bg='#121A23', font=('Segoe UI', 12, 'bold')).pack(anchor='w')

    def _build_right(self, right):
        self._section_header(right, 'CONTROL ROOM', '设置与状态')
        def make_combo(parent, var, values):
            combo = tk.OptionMenu(parent, var, *(list(values) or ['']))
            style_option_menu(combo, INPUT_BG, INPUT_FG, INPUT_BORDER, INPUT_FOCUS, INPUT_SELECT)
            return combo

        tk.Label(right, text='AssemblyAI Key', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        key_row = tk.Frame(right, bg='#121A23')
        key_row.pack(fill='x', pady=(4, 8))
        self.key_var = tk.StringVar(value=load_secret(ASR_KEY_FILE))
        key_entry = tk.Entry(key_row, textvariable=self.key_var, show='•', relief='flat', bd=0, highlightthickness=1)
        style_input_entry(key_entry)
        key_entry.pack(side='left', fill='x', expand=True, ipady=5)
        tk.Button(key_row, text='保存', command=self.save_key, bg='#1C2835', fg='white', relief='flat', padx=9).pack(side='left', padx=(4, 0))
        tk.Label(right, text='识别模型', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        self.asr_var = tk.StringVar(value=_initial_asr_choice(self.cfg))
        self.asr_combo = make_combo(right, self.asr_var, ASR_MODEL_OPTIONS)
        self.asr_combo.pack(fill='x', pady=(4, 3))
        self.asr_var.trace_add('write', (lambda *_: self._on_asr_changed()))
        tk.Label(right, text='本地翻译时机（仅 X-ASR）', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        self.translate_mode_var = tk.StringVar(value=_local_mode_label(getattr(self.cfg, 'local_translate_mode', 'preview')))
        self.translate_mode_combo = make_combo(right, self.translate_mode_var, LOCAL_TRANSLATE_MODE_OPTIONS)
        self.translate_mode_combo.pack(fill='x', pady=(4, 3))
        self.translate_mode_hint = tk.Label(right, text='边出边译：识别还在说，预览译文先上屏，定稿后由正式译文替换', fg='#7E8B9D', bg='#121A23', font=('Segoe UI', 8), anchor='w', wraplength=300, justify='left')
        self.translate_mode_hint.pack(fill='x', pady=(0, 4))
        self.translate_mode_var.trace_add('write', (lambda *_: self._on_translate_mode_changed()))
        tk.Label(right, text='翻译方向', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        self.direction_var = tk.StringVar(value=getattr(self.cfg, 'direction', '自动检测（中英互译）'))
        self.direction_combo = make_combo(right, self.direction_var, DIRECTION_OPTIONS)
        self.direction_combo.pack(fill='x', pady=(4, 2))
        self.direction_hint = tk.Label(right, text='自动检测：听到中文就译成英文，听到英文就译成中文', fg='#7E8B9D', bg='#121A23', font=('Segoe UI', 8), anchor='w', wraplength=300, justify='left')
        self.direction_hint.pack(fill='x', pady=(0, 4))
        self.direction_var.trace_add('write', (lambda *_: self._on_direction_changed()))
        self.speaker_var = tk.BooleanVar(value=self.cfg.speaker_labels)
        self.speaker_check = tk.Checkbutton(right, text='说话人区分（A/B/C）', variable=self.speaker_var, command=self._update_cost, fg='#A9B5C4', bg='#121A23', selectcolor='#0B0F14', activebackground='#121A23', activeforeground='white', font=('Segoe UI', 9))
        self.speaker_check.pack(anchor='w')
        self.cost_label = tk.Label(right, text='', fg='#61D6B4', bg='#121A23', font=('Segoe UI', 9, 'bold'))
        self.cost_label.pack(anchor='w', pady=(0, 8))
        self._on_asr_changed()
        tk.Label(right, text='输入源', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        self.source_var = tk.StringVar(value=self.cfg.input_source)
        self.source_combo = make_combo(right, self.source_var, ['麦克风', '系统声音（环回）'])
        self.source_combo.pack(fill='x', pady=(4, 3))
        dev_row = tk.Frame(right, bg='#121A23')
        dev_row.pack(fill='x', pady=(0, 3))
        self.device_var = tk.StringVar(value=self.cfg.input_device or '（系统默认）')
        self.device_combo = make_combo(dev_row, self.device_var, list_input_devices())
        self.device_combo.pack(side='left', fill='x', expand=True)
        tk.Button(dev_row, text='刷新', command=self.refresh_devices, bg='#1C2835', fg='white', relief='flat', padx=8).pack(side='left', padx=(4, 0))
        tk.Frame(right, bg='#263445', height=1).pack(fill='x', pady=9)
        tk.Label(right, text='翻译引擎', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold')).pack(anchor='w')
        self.engine_var = tk.StringVar(value=self.cfg.engine)
        self.engine_combo = make_combo(right, self.engine_var, ENGINES)
        self.engine_combo.pack(fill='x', pady=(4, 3))
        self.engine_var.trace_add('write', (lambda *_: self._on_engine_changed()))
        model_row = tk.Frame(right, bg='#121A23')
        model_row.pack(fill='x', pady=(0, 3))
        tk.Label(model_row, text='模型', fg='#7E8B9D', bg='#121A23', font=('Segoe UI', 8)).pack(side='left')
        self.model_var = tk.StringVar(value=self.cfg.ollama_model if self.cfg.engine == '本地 Ollama' else self.cfg.cloud_model)
        model_values = OLLAMA_MODELS if self.cfg.engine == '本地 Ollama' else CLOUD_MODELS.get(self.cfg.engine, [self.cfg.cloud_model] if self.cfg.cloud_model else [''])
        self.model_combo = make_combo(model_row, self.model_var, model_values)
        self.model_combo.pack(side='left', fill='x', expand=True, padx=(6, 0))
        self.model_hint = tk.Label(right, text='', fg='#7E8B9D', bg='#121A23', font=('Segoe UI', 8), anchor='w')
        self.model_hint.pack(fill='x', pady=(0, 4))
        self._refresh_model_hint()
        self.cloud_key_label = tk.Label(right, text=f'{self.cfg.engine} API Key', fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9, 'bold'))
        self.cloud_key_label.pack(anchor='w')
        key2_row = tk.Frame(right, bg='#121A23')
        key2_row.pack(fill='x', pady=(4, 2))
        self.cloud_key_var = tk.StringVar(value=load_secret(cloud_key_file(self.cfg.engine)))
        self.cloud_key_entry = tk.Entry(key2_row, textvariable=self.cloud_key_var, show='•', relief='flat', bd=0, highlightthickness=1)
        style_input_entry(self.cloud_key_entry)
        self.cloud_key_entry.pack(side='left', fill='x', expand=True, ipady=5)
        tk.Button(key2_row, text='保存', command=self.save_cloud_key, bg='#1C2835', fg='white', relief='flat', padx=9).pack(side='left', padx=(4, 0))
        test_row = tk.Frame(right, bg='#121A23')
        test_row.pack(fill='x', pady=(5, 8))
        tk.Button(test_row, text='测试翻译引擎', command=self.test_engine, bg='#1C2835', fg='white', relief='flat', pady=5).pack(side='left', fill='x', expand=True)
        tk.Button(test_row, text='高级设置', command=self.open_settings, bg='#1C2835', fg='white', relief='flat', pady=5).pack(side='left', fill='x', expand=True, padx=(5, 0))
        tk.Frame(right, bg='#263445', height=1).pack(fill='x', pady=(0, 9))
        self._section_header(right, 'TELEMETRY', '服务状态', pady=(0, 7))
        self.asr_state = self._status_row(right, '语音识别', '未连接')
        self.ollama_state = self._status_row(right, '翻译引擎', '未检测')
        self.model_state = self._status_row(right, '模型', '未检测')
        self.test_state = self._status_row(right, '引擎测试', '未测试')
        self.input_state = self._status_row(right, '音频输入', '待启动')
        tk.Frame(right, bg='#263445', height=1).pack(fill='x', pady=9)
        self.duration_value = self._metric_row(right, '本次时长', '00:00:00')
        self.latency_value = self._metric_row(right, '翻译耗时', '暂无')
        self.e2e_value = self._metric_row(right, '端到端延迟', '暂无')
        self.drop_value = self._metric_row(right, '丢帧 / 重连', '0 / 0')
        self.skip_value = self._metric_row(right, '积压跳过', '0')
        self.queue_value = self._metric_row(right, '待译队列', '0')
        tk.Frame(right, bg='#263445', height=1).pack(fill='x', pady=9)
        for text, command in ('检查环境', self.check_environment), ('启动 Ollama（本地翻译）', self.start_ollama), ('一键诊断', self.run_diagnose), ('打开日志目录', self.open_logs):
            tk.Button(right, text=text, command=command, bg='#1C2835', fg='white', relief='flat', pady=6).pack(fill='x', pady=(0, 5))

    def _status_row(self, parent, name, initial):
        row = tk.Frame(parent, bg='#121A23')
        row.pack(fill='x', pady=3)
        tk.Label(row, text=name, fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9)).pack(side='left')
        value = tk.Label(row, text=initial, fg='#D8B36A', bg='#121A23', font=('Segoe UI', 9, 'bold'))
        value.pack(side='right')
        return value

    def _metric_row(self, parent, name, initial):
        row = tk.Frame(parent, bg='#121A23')
        row.pack(fill='x', pady=4)
        tk.Label(row, text=name, fg='#A9B5C4', bg='#121A23', font=('Segoe UI', 9)).pack(side='left')
        value = tk.Label(row, text=initial, fg='#F6F8FA', bg='#121A23', font=('Segoe UI', 9, 'bold'))
        value.pack(side='right')
        return value

    def _apply_font(self, size):
        self.font_size = max(11, min(30, int(size)))
        self.caption_text.tag_configure('english', foreground='#F2F6FA', font=('Segoe UI', self.font_size, 'bold'))
        self.caption_text.tag_configure('chinese', foreground='#9AD7E8', font=('Microsoft YaHei UI', self.font_size))
        self.caption_text.tag_configure('label', foreground='#7E8B9D', font=('Segoe UI', max(8, self.font_size - 6), 'bold'))
        self.caption_text.tag_configure('live', foreground='#DCE6F2', font=('Segoe UI', self.font_size, 'bold'))
        self.caption_text.tag_configure('live_zh', foreground='#9AD7E8', font=('Microsoft YaHei UI', self.font_size))
        try:
            self.live_en_label.config(font=('Segoe UI', self.font_size, 'bold'), wraplength=int(660 * self.scale))
            self.live_zh_label.config(font=('Microsoft YaHei UI', self.font_size), wraplength=int(660 * self.scale))
        except Exception:
            pass
        self.caption_text.configure(font=('Segoe UI', self.font_size))

    def _bind_keys(self):
        self.root.bind('<F9>', (lambda _e: self.stop() if self._running() else self.start()))
        self.root.bind('<F11>', (lambda _e: self.toggle_focus_mode()))
        self.root.bind('<Control-equal>', (lambda _e: self.change_font(1)))
        self.root.bind('<Control-plus>', (lambda _e: self.change_font(1)))
        self.root.bind('<Control-minus>', (lambda _e: self.change_font(-1)))
        self.root.bind('<Control-p>', (lambda _e: self.toggle_pause()))
        self.root.bind('<Control-P>', (lambda _e: self.toggle_pause()))
        self.caption_text.bind('<Control-c>', self._copy_selection)

    def toggle_focus_mode(self):
        self.focus_mode = not self.focus_mode
        try:
            self.root.attributes('-fullscreen', self.focus_mode)
        except Exception:
            pass
        try:
            if self.focus_mode:
                # 标题栏、工具栏、左栏的状态行与实时面板全部让位：
                # 右侧控制栏接管这些信息，左栏只剩字幕，拿到整屏高度。
                self.right_outer.grid_remove()
                self.focus_side.grid()
                self.header.pack_forget()
                self.controls.pack_forget()
                self.sep_top.pack_forget()
                self.sep_bottom.pack_forget()
                self.status_wrap.pack_forget()
                self.live_wrap.pack_forget()
                self.content.grid_columnconfigure(1, minsize=int(360 * self.scale))
                self.content.pack_configure(padx=0, pady=0)
                if self.focus_sync_job is None:
                    self.focus_sync_job = self.root.after(150, self._sync_focus_panel)
            else:
                self.focus_side.grid_remove()
                self.right_outer.grid(row=0, column=1, sticky='nsew')
                # 恢复顶部区：按顺序插回 content 之前（before= 只能指向已 packed 的控件）。
                self.header.pack(fill='x', before=self.content)
                self.sep_top.pack(fill='x', before=self.content)
                self.controls.pack(fill='x', before=self.content)
                self.sep_bottom.pack(fill='x', before=self.content)
                # 左栏恢复：状态行、实时面板都插回字幕框之前。
                self.status_wrap.pack(fill='x', pady=(0, 12), before=self.text_frame)
                self.live_wrap.pack(fill='x', pady=(0, 10), before=self.text_frame)
                self.content.grid_columnconfigure(1, minsize=int(404 * self.scale))
                self.content.pack_configure(padx=18, pady=16)
        except Exception as exc:
            self.log.debug('切换专注模式失败：%s', exc)
        self.set_top_status('专注模式：只看字幕（再按 F11 恢复）' if self.focus_mode else '已退出专注模式')

    def _sync_focus_panel(self):
        '''专注模式下把左栏的状态/实时文本抄到右侧控制栏。

        Tk 不允许把控件挪到别的父容器（can't pack inside），所以这里用低频同步：
        每 150 毫秒读一次左栏控件的文本与按钮状态，抄进右侧副本。
        '''

        self.focus_sync_job = None
        if not self.focus_mode or self.closing:
            return
        try:
            self.focus_status.config(text=self.partial_label.cget('text'))
            self.focus_en.config(text=self.live_en_label.cget('text'))
            self.focus_zh.config(text=self.live_zh_label.cget('text'))
            self.focus_mic.config(text=self.mic_badge.cget('text'), fg=self.mic_badge.cget('fg'))
            self.focus_start.config(state=str(self.start_button.cget('state')))
            self.focus_stop.config(state=str(self.stop_button.cget('state')))
            self.focus_pause.config(state=str(self.pause_button.cget('state')))
        except Exception:
            pass
        try:
            self.focus_sync_job = self.root.after(150, self._sync_focus_panel)
        except Exception:
            self.focus_sync_job = None

    def set_top_status(self, text):
        if not self.closing:
            self.top_status.config(text=text)

    def set_service_state(self, widget, text, good=None):
        if self.closing:
            return
        color = '#61D6B4' if good is True else '#D8B36A' if good is None else '#D98080'
        widget.config(text=text, fg=color)

    def _set_mic_badge(self, text, good=None):
        '''标题栏常驻电平：右栏滚动再深也能一眼看到麦克风有没有信号。'''

        if self.closing or not hasattr(self, 'mic_badge'):
            return
        color = '#61D6B4' if good is True else '#D8B36A' if good is None else '#D98080'
        self.mic_badge.config(text=f'MIC {text}', fg=color)

    def _ui(self, fn, *args):
        '''后台线程只往队列里塞，由主线程泵出来执行。

        不能直接 root.after：Tk 不是线程安全的，跨线程调用会被吞掉（或被 Tcl 阻塞），
        表现就是“某条字幕永远停在翻译中”，但日志里没有任何错误。
        '''

        if self.closing:
            return
        try:
            self.ui_queue.put_nowait((fn, args))
        except Exception:
            pass

    def _pump_ui(self):
        if self.closing:
            return
        for _ in range(300):
            try:
                fn, args = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:
                self.log.exception('界面回调异常：%s', getattr(fn, '__name__', fn))
                continue
        try:
            self.ui_job = self.root.after(60, self._pump_ui)
        except Exception:
            pass

    def _refresh_model_hint(self):
        engine = self.engine_var.get()
        if engine == 'DeepSeek':
            text = 'DeepSeek：flash 快/便宜 · v4-pro 质量优先（更贵）'
        elif engine == 'Groq':
            text = 'Groq：需要支持地区网络（大陆常 403）'
        elif engine == '本地 Ollama':
            try:
                model = self.model_var.get()
            except Exception:
                model = getattr(self.cfg, 'ollama_model', '')
            if is_mt_model(model):
                text = '本地 · 混元翻译专用：热态 0.2~0.4 秒，只做翻译；切模型后点一次「测试」预热'
            else:
                text = '本地：首次冷启动较慢，可先跑一次预热'
        else:
            text = '自定义：填 OpenAI 兼容端点与模型名'
        try:
            self.model_hint.config(text=text)
        except Exception:
            pass

    def _update_subtitle_title(self):
        try:
            direction = self.direction_var.get() if hasattr(self, 'direction_var') else getattr(self.cfg, 'direction', '自动检测（中英互译）')
            if direction == '中文 → 英文':
                head = '中文 → English'
            elif direction == '英文 → 中文':
                head = 'English → 中文'
            else:
                head = '中英互译 · 自动检测'
            self.subtitle_title.config(text=f'{head} · AssemblyAI / X-ASR / DeepSeek')
        except Exception:
            pass

    def _on_translate_mode_changed(self):
        """本地翻译时机切换：立即生效（下一段起）并持久化，不用重启、不用停录。"""

        mode = _local_mode_value(self.translate_mode_var.get())
        if getattr(self.cfg, 'local_translate_mode', 'preview') != mode:
            self.cfg.local_translate_mode = mode
            try:
                save_config(self.cfg)
            except Exception:
                pass
            self.log.info('本地翻译时机已切换：%s', '边出边译（先出预览）' if mode == 'preview' else '定稿后译')
        try:
            self.translate_mode_hint.config(text='边出边译：识别还在说，预览译文先上屏，定稿后由正式译文替换' if mode == 'preview' else '定稿后译：等整段定稿才翻译，译文一次到位、不出预览')
        except Exception:
            pass

    def _on_asr_changed(self):
        self._update_subtitle_title()
        choice = self.asr_var.get()
        deepseek = choice == DEEPSEEK_ASR_LABEL
        local = choice == XASR_ASR_LABEL
        try:
            self.translate_mode_combo.config(state='normal' if local else 'disabled')
        except Exception:
            pass
        try:
            self.speaker_check.config(state='disabled' if (deepseek or local) else 'normal')
        except Exception:
            pass
        if (deepseek or local) and self.speaker_var.get():
            self.speaker_var.set(False)
        self._update_cost()

    def _on_direction_changed(self):
        self._update_subtitle_title()
        direction = self.direction_var.get()
        if direction == '自动检测（中英互译）':
            text = '自动检测：听到中文就译成英文，听到英文就译成中文'
        elif direction == '中文 → 英文':
            text = '中文 → 英文：识别中文语音，字幕显示英文译文'
        else:
            text = '英文 → 中文：识别英文语音，字幕显示中文译文'
        try:
            self.direction_hint.config(text=text)
        except Exception:
            pass
        self._persist()

    def _update_cost(self):
        choice = self.asr_var.get()
        if choice == XASR_ASR_LABEL:
            self.cost_label.config(text='本地离线 · 免费（不耗额度）')
            return
        if choice == DEEPSEEK_ASR_LABEL:
            self.cost_label.config(text='≈ $0.058/小时 · 10 秒分片，非实时')
            return
        base = 0.15 if 'Streaming' in self.asr_var.get() else 0.45
        total = base + (0.12 if self.speaker_var.get() else 0.0)
        self.cost_label.config(text=f'≈ ${total:.2f}/小时' + ('（含说话人区分）' if self.speaker_var.get() else ''))

    def _cloud_label(self):
        name = (self.cfg.cloud_model or '').split('/')[-1][:20]
        return f'{self.cfg.engine} · {name}' if name else self.cfg.engine

    def _on_engine_changed(self, _event=None):
        engine = self.engine_var.get()
        if engine == '本地 Ollama':
            set_option_menu_values(self.model_combo, self.model_var, OLLAMA_MODELS)
            self.model_var.set(self.cfg.ollama_model)
            self.set_service_state(self.ollama_state, '检测中', None)
            self.set_service_state(self.model_state, '检测中', None)
        else:
            values = CLOUD_MODELS.get(engine, [self.cfg.cloud_model] if self.cfg.cloud_model else [''])
            set_option_menu_values(self.model_combo, self.model_var, values)
            if engine in CLOUD_BASE_URLS:
                self.cfg.cloud_base_url = CLOUD_BASE_URLS[engine]
                if self.cfg.cloud_model not in CLOUD_MODELS[engine]:
                    self.cfg.cloud_model = CLOUD_MODELS[engine][0]
            self.model_var.set(self.cfg.cloud_model)
            self.set_service_state(self.ollama_state, '云端引擎（不需要）', True)
            self.set_service_state(self.model_state, self._cloud_label(), True)
            try:
                self.cloud_key_label.config(text=f'{engine} API Key')
                self.cloud_key_var.set(load_secret(cloud_key_file(engine)))
            except Exception:
                pass
            try:
                self.translator.temp_key = ''
            except Exception:
                pass
            if not (load_secret(cloud_key_file(engine)) or self.cloud_key_var.get().strip()):
                self.set_service_state(self.test_state, '未填 Key', False)
        self._refresh_model_hint()
        self._persist()
        self.check_environment()

    def _running(self):
        '''真正意义上的“正在跑”：线程还活着，且没有被 stop() 打上结束标记。

        原版只判 is_alive()，点了停止后线程还没退出，再点开始会被这里挡掉——
        用户侧看到的是“停止后再也开不起来”。
        '''

        return self.stt is not None and self.stt.is_alive() and not self.stt.stop_event.is_set()

    def save_key(self):
        key = self.key_var.get().strip()
        if not key:
            messagebox.showwarning('API Key', '请先输入 AssemblyAI API Key。')
            return
        try:
            save_secret(ASR_KEY_FILE, key)
            self.set_top_status('API Key 已加密保存')
        except Exception as exc:
            messagebox.showerror('保存失败', str(exc))
            return

    def refresh_devices(self):
        values = list_input_devices()
        set_option_menu_values(self.device_combo, self.device_var, values)
        if values and self.device_var.get() not in values:
            self.device_var.set(values[0])

    def save_cloud_key(self):
        key = self.cloud_key_var.get().strip()
        if not key:
            messagebox.showwarning('云端 Key', f'请先输入 {self.cfg.engine} 的 API Key。')
            return
        try:
            save_secret(cloud_key_file(self.cfg.engine), key)
            self.translator.temp_key = key
            self.set_service_state(self.test_state, 'Key 已保存（未实测）', None)
            self.set_top_status('云端 Key 已加密保存')
        except Exception as exc:
            messagebox.showerror('保存失败', str(exc))
            return

    def test_engine(self):
        self._persist()
        self.translator.temp_key = self.cloud_key_var.get().strip()
        engine = self.cfg.engine
        model = self.cfg.ollama_model if engine == '本地 Ollama' else self.cfg.cloud_model
        self.set_service_state(self.test_state, '测试中…', None)
        self.set_top_status(f'正在测试 {engine} · {model}')
        threading.Thread(target=self._test_engine_worker, daemon=True, name='test').start()

    def _test_engine_worker(self):
        engine = self.cfg.engine
        model = self.cfg.ollama_model if engine == '本地 Ollama' else self.cfg.cloud_model
        try:
            zh, used, seconds = self.translator.test()
        except Exception as exc:
            detail = f'{type(exc).__name__}: {exc}'
            self.log.warning('引擎测试失败：%s', detail)
            self._ui(self.set_service_state, self.test_state, f'失败（{type(exc).__name__}）', False)
            self._ui(self.set_top_status, f'引擎测试失败：{detail[:80]}')
            self._ui(messagebox.showerror, '翻译引擎不可用', f'引擎：{engine}\n模型：{model}\n原因：{detail}\n\n逐项检查：Key 是否已填/保存、模型名在该端点是否存在、网络与代理、本地 Ollama 是否在跑且已拉取该模型。')
            return
        quota = ''
        for key, value in (self.translator.last_headers or {}).items():
            if str(key).lower() == 'x-ratelimit-remaining-requests':
                quota = f' · 本窗口剩余请求 {value}'
                break
        self._ui(self.set_service_state, self.test_state, f'通过 {seconds:.1f}s', True)
        self._ui(self.set_top_status, f'引擎测试通过：{engine} · {model}（{seconds:.1f}s）{quota}')
        self._ui(messagebox.showinfo, '翻译引擎可用', f'引擎：{used}\n模型：{model}\n耗时：{seconds:.2f} 秒{quota}\n译文：{zh[:60]}')

    def open_settings(self):
        win = tk.Toplevel(self.root)
        win.title('高级设置')
        win.configure(bg=PAPER_BG)
        try:
            screen_h = win.winfo_screenheight()
            height = max(520, min(820, screen_h - 90))
        except Exception:
            height = 760
        win.geometry(f'600x{height}+{self.root.winfo_x() + 90}+{self.root.winfo_y() + 30}')
        win.transient(self.root)
        footer = tk.Frame(win, bg=PAPER_BG)
        footer.pack(side='bottom', fill='x')
        outer = tk.Frame(win, bg=PAPER_BG)
        outer.pack(fill='both', expand=True)
        canvas = tk.Canvas(outer, bg=PAPER_BG, highlightthickness=0)
        vbar = tk.Scrollbar(outer, orient='vertical', command=canvas.yview, bg='#D8CBB0', troughcolor=PAPER_BG, activebackground='#C9B78E', relief='flat', width=11)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        body = tk.Frame(canvas, bg=PAPER_BG)
        body_id = canvas.create_window((0, 0), window=body, anchor='nw')
        body.bind('<Configure>', (lambda _e: canvas.configure(scrollregion=canvas.bbox('all'))))
        canvas.bind('<Configure>', (lambda e: canvas.itemconfigure(body_id, width=e.width)))
        def on_wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), 'units')

        canvas.bind('<Enter>', (lambda _e: canvas.bind_all('<MouseWheel>', on_wheel)))
        canvas.bind('<Leave>', (lambda _e: canvas.unbind_all('<MouseWheel>')))
        def label(text, hint=''):
            row = tk.Frame(body, bg=PAPER_BG)
            row.pack(fill='x', padx=16, pady=(8, 2))
            tk.Label(row, text=text, fg=PAPER_FG, bg=PAPER_BG, anchor='w', font=('Segoe UI', 9, 'bold')).pack(side='left')
            if hint:
                tk.Label(row, text=hint, fg=PAPER_MUTED, bg=PAPER_BG, anchor='e', font=('Segoe UI', 8)).pack(side='right')

        def spin(var, lo, hi, step, fmt='%.1f'):
            if fmt == '%d':
                fmt = '%0.0f'
            box = tk.Spinbox(body, from_=lo, to=hi, increment=step, textvariable=var, format=fmt, width=10, bg=PAPER_CARD, fg=PAPER_FG, buttonbackground=PAPER_BUTTON, buttoncursor='hand2', relief='flat', bd=0, highlightthickness=1, highlightbackground=PAPER_LINE, highlightcolor=PAPER_FOCUS, insertbackground=PAPER_FG, selectbackground='#C9E0D8', selectforeground=PAPER_FG, font=('Segoe UI', 10))
            box.pack(fill='x', padx=16, pady=(0, 2), ipady=3)
            return box

        label('云端端点（DeepSeek / Groq 固定，自建兼容端点可改）')
        self.url_var = tk.StringVar(value=self.cfg.cloud_base_url)
        self.url_entry = tk.Entry(body, textvariable=self.url_var, relief='flat', bd=0, highlightthickness=1)
        style_input_entry(self.url_entry, PAPER_CARD, PAPER_FG, PAPER_LINE, PAPER_FOCUS)
        self.url_entry.pack(fill='x', padx=16, ipady=5)
        label('云端模型名（Key 在主界面右侧输入）')
        self.cloud_model_var = tk.StringVar(value=self.cfg.cloud_model)
        self.cloud_model_entry = tk.Entry(body, textvariable=self.cloud_model_var, relief='flat', bd=0, highlightthickness=1)
        style_input_entry(self.cloud_model_entry, PAPER_CARD, PAPER_FG, PAPER_LINE, PAPER_FOCUS)
        self.cloud_model_entry.pack(fill='x', padx=16, ipady=5)
        tk.Frame(body, bg=PAPER_LINE, height=1).pack(fill='x', padx=16, pady=(12, 2))
        label('出字参数（改完点保存，下一段语音立即生效）')
        label('断句模式', '整句优先=停顿阈值不减半')
        self.seg_var = tk.StringVar(value=self.cfg.segmentation)
        self.seg_menu = tk.OptionMenu(body, self.seg_var, '整句优先', '快速出字')
        style_option_menu(self.seg_menu)
        self.seg_menu.pack(fill='x', padx=16, ipady=3)
        label('一键方案', '先套一套，再按需微调')
        preset_row = tk.Frame(body, bg=PAPER_BG)
        preset_row.pack(fill='x', padx=16, pady=(0, 4))
        for text, kind in (('省心（推荐）', 'balanced'), ('低延迟', 'low'), ('长会省资源', 'stable')):
            tk.Button(preset_row, text=text, bg=PAPER_BUTTON, fg=PAPER_FG, relief='flat', pady=5, command=(lambda k=kind: self._apply_pace_preset(k))).pack(side='left', expand=True, fill='x', padx=3)
        label('停顿提交（秒）', '静默多久算一句说完，然后送翻译')
        self.pause_var = tk.StringVar(value=f'{self.cfg.pause_seconds:.1f}')
        spin(self.pause_var, 1.0, 10.0, 0.5)
        label('单段最短词数', '低于这个词数不会单独切成一段')
        self.min_words_var = tk.StringVar(value=str(self.cfg.min_words))
        spin(self.min_words_var, 2, 20, 1, '%d')
        label('单段最长词数', '连续不停顿时，超过就强行切一段')
        self.max_words_var = tk.StringVar(value=str(self.cfg.max_words))
        spin(self.max_words_var, 15, 100, 5, '%d')
        label('送翻译的最小词数', '太短的碎片只显示英文，不浪费一次翻译')
        self.translate_min_var = tk.StringVar(value=str(self.cfg.translate_min_words))
        spin(self.translate_min_var, 1, 12, 1, '%d')
        label('英文行刷新间隔（毫秒）', '越小越跟手，越大越省 CPU')
        self.refresh_var = tk.StringVar(value=str(self.cfg.live_refresh_ms))
        spin(self.refresh_var, 50, 300, 10, '%d')
        label('翻译超时（秒，建议 15–30）')
        self.timeout_var = tk.StringVar(value=str(self.cfg.translate_timeout))
        self.timeout_entry = tk.Entry(body, textvariable=self.timeout_var, relief='flat', bd=0, highlightthickness=1)
        style_input_entry(self.timeout_entry, PAPER_CARD, PAPER_FG, PAPER_LINE, PAPER_FOCUS)
        self.timeout_entry.pack(fill='x', padx=16, ipady=5)
        self.fallback_var = tk.BooleanVar(value=self.cfg.cloud_fallback_local)
        tk.Checkbutton(body, text='云端失败时自动回落本地 Ollama', variable=self.fallback_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16, pady=(8, 2))
        self.autoexport_var = tk.BooleanVar(value=self.cfg.auto_export)
        tk.Checkbutton(body, text='停止时自动保存字幕（SRT + TXT）', variable=self.autoexport_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        self.topmost_var = tk.BooleanVar(value=self.cfg.always_on_top)
        self.vad_var = tk.BooleanVar(value=self.cfg.vad_endpoint)
        self.denoise_var = tk.BooleanVar(value=self.cfg.denoise)
        self.prefix_var = tk.BooleanVar(value=self.cfg.prefix_commit)
        self.smart_turn_var = tk.BooleanVar(value=getattr(self.cfg, 'smart_turn', True))
        tk.Checkbutton(body, text='窗口置顶', variable=self.topmost_var, command=(lambda: self.root.attributes('-topmost', self.topmost_var.get())), fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        tk.Checkbutton(body, text='本地 VAD 断句：说完立刻切句（5.0）', variable=self.vad_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        tk.Checkbutton(body, text='麦克风降噪：压空调/风扇等稳态噪声（5.0）', variable=self.denoise_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        tk.Checkbutton(body, text='前缀提交翻译：只翻新增的尾巴（5.0）', variable=self.prefix_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        tk.Checkbutton(body, text='语义断句（Smart Turn）：停顿像没说完时先不切句（5.1 · 仅本地识别）', variable=self.smart_turn_var, fg=PAPER_FG, bg=PAPER_BG, selectcolor=PAPER_CARD, activebackground=PAPER_BG, activeforeground=PAPER_FG).pack(anchor='w', padx=16)
        tk.Button(body, text='术语表（编辑后重新加载）', bg=PAPER_BUTTON, fg=PAPER_FG, relief='flat', pady=5, command=self._edit_glossary).pack(fill='x', padx=16, pady=(14, 4))
        tk.Button(body, text='恢复默认出字参数', bg=PAPER_BUTTON, fg=PAPER_FG, relief='flat', pady=5, command=self._reset_pace_defaults).pack(fill='x', padx=16, pady=(0, 4))
        def save_and_close():
            try:
                self._apply_settings()
            except Exception as exc:
                self.log.exception('保存设置失败')
                messagebox.showerror('保存失败', f'{type(exc).__name__}: {exc}')
                return
            try:
                win.destroy()
            except Exception:
                pass

        tk.Button(footer, text='保存并关闭', bg='#2D7F68', fg='white', relief='flat', pady=7, command=save_and_close).pack(fill='x', padx=16, pady=10)
        decorate_buttons(win)
        decorate_buttons(footer)

    def _reset_pace_defaults(self):
        self.seg_var.set('整句优先')
        self.pause_var.set('3.0')
        self.min_words_var.set('5')
        self.max_words_var.set('45')
        self.translate_min_var.set('2')
        self.refresh_var.set('120')

    def _apply_pace_preset(self, kind):
        '''三套实测更顺的组合；只改输入框，仍要点“保存并关闭”才生效。

        依据：流式识别本身有几百毫秒延迟，停顿阈值低于 1 秒会把半句话切碎；
        超过 4 秒又会让听众明显感到落后。市面同传普遍把“说完一句到出译文”
        控制在 2–4 秒，这里按这个区间分三档。
        '''

        presets = {'balanced': ('快速出字', '2.0', '5', '35', '3', '100'), 'low': ('快速出字', '1.2', '4', '25', '2', '60'), 'stable': ('整句优先', '3.5', '8', '50', '4', '160')}
        seg, pause, minimum, maximum, tmin, refresh = presets.get(kind, presets['balanced'])
        self.seg_var.set(seg)
        self.pause_var.set(pause)
        self.min_words_var.set(minimum)
        self.max_words_var.set(maximum)
        self.translate_min_var.set(tmin)
        self.refresh_var.set(refresh)

    def _edit_glossary(self):
        try:
            if not GLOSSARY_FILE.exists():
                GLOSSARY_FILE.write_text(DEFAULT_GLOSSARY, 'utf-8')
            os.startfile(str(GLOSSARY_FILE))
        except Exception as exc:
            messagebox.showerror('无法打开', str(exc))
            return

    def _apply_settings(self):
        self.cfg.cloud_base_url = self.url_var.get().strip() or self.cfg.cloud_base_url
        if self.engine_var.get() != '本地 Ollama':
            self.cfg.cloud_model = self.cloud_model_var.get().strip() or self.cfg.cloud_model
            self.model_var.set(self.cfg.cloud_model)
        self.cfg.segmentation = self.seg_var.get()
        def _read(var, cast, lo, hi, fallback):
            try:
                return max(lo, min(hi, cast(var.get())))
            except Exception:
                return fallback

        self.cfg.pause_seconds = _read(self.pause_var, float, 0.5, 10.0, self.cfg.pause_seconds)
        self.cfg.min_words = _read(self.min_words_var, int, 2, 20, self.cfg.min_words)
        self.cfg.max_words = _read(self.max_words_var, int, 15, 100, self.cfg.max_words)
        self.cfg.translate_min_words = _read(self.translate_min_var, int, 1, 12, self.cfg.translate_min_words)
        self.cfg.live_refresh_ms = _read(self.refresh_var, int, 50, 300, self.cfg.live_refresh_ms)
        self.cfg.translate_timeout = _read(self.timeout_var, float, 5.0, 120.0, self.cfg.translate_timeout)
        self.chunker = self._make_chunker()
        self.chunker.reset(0.0)
        self.cfg.cloud_fallback_local = self.fallback_var.get()
        self.cfg.auto_export = self.autoexport_var.get()
        self.cfg.always_on_top = self.topmost_var.get()
        self.cfg.vad_endpoint = self.vad_var.get()
        self.cfg.denoise = self.denoise_var.get()
        self.cfg.prefix_commit = self.prefix_var.get()
        self.cfg.smart_turn = self.smart_turn_var.get()
        self.glossary.load()
        self._persist()
        self.set_top_status('设置已保存')

    def _persist(self):
        self.cfg.input_source = self.source_var.get()
        device = self.device_var.get()
        self.cfg.input_device = '' if device == '（系统默认）' else device
        self.cfg.asr_model = self.asr_var.get()
        self.cfg.asr_engine = 'local' if self.asr_var.get() == XASR_ASR_LABEL else ('deepseek' if self.asr_var.get() == DEEPSEEK_ASR_LABEL else 'assemblyai')
        self.cfg.local_translate_mode = _local_mode_value(self.translate_mode_var.get())
        self.cfg.speaker_labels = self.speaker_var.get()
        self.cfg.direction = self.direction_var.get()
        self.cfg.engine = self.engine_var.get()
        if self.cfg.engine == '本地 Ollama':
            self.cfg.ollama_model = self.model_var.get().strip() or self.cfg.ollama_model
        else:
            self.cfg.cloud_model = self.model_var.get().strip() or self.cfg.cloud_model
            if self.cfg.engine in CLOUD_MODELS and self.cfg.cloud_model not in CLOUD_MODELS[self.cfg.engine]:
                self.cfg.cloud_model = CLOUD_MODELS[self.cfg.engine][0]
        if self.cfg.engine in CLOUD_BASE_URLS:
            self.cfg.cloud_base_url = CLOUD_BASE_URLS[self.cfg.engine]
        self.cfg.font_size = self.font_size
        save_config(self.cfg)

    def check_environment(self):
        engine = self.cfg.engine
        if self.asr_var.get() == DEEPSEEK_ASR_LABEL:
            if not self._running():
                has_ds = bool(load_secret(DEEPSEEK_KEY_FILE))
                self.set_service_state(self.asr_state, 'DeepSeek Key 已保存' if has_ds else '未填 DeepSeek Key', True if has_ds else False)
        elif self.asr_var.get() == XASR_ASR_LABEL:
            if not self._running():
                ok = _xasr_models_available()
                self.set_service_state(self.asr_state, '本地模型就绪（无需 Key）' if ok else '本地模型缺失，将回退 AAI', True if ok else False)
        else:
            asr_key = self.key_var.get().strip() or load_secret(ASR_KEY_FILE) or ''
            if asr_key and not self._running():
                threading.Thread(target=self._probe_asr_key, args=(asr_key,), daemon=True, name='asrprobe').start()
        if engine != '本地 Ollama':
            self.set_service_state(self.ollama_state, '云端引擎（不需要）', True)
            self.set_service_state(self.model_state, self._cloud_label(), True)
            has_key = bool(self.cloud_key_var.get().strip() or load_secret(cloud_key_file(engine)))
            self.set_service_state(self.test_state, 'Key 已填（未实测）' if has_key else '未填 Key', True if has_key else False)
            threading.Thread(target=self._probe_cloud, args=(engine,), daemon=True, name='probe').start()
            return
        self.set_service_state(self.ollama_state, '检测中…', None)
        self.set_service_state(self.model_state, '检测中…', None)
        threading.Thread(target=self._probe_ollama, daemon=True, name='probe').start()

    def _probe_asr_key(self, key):
        '''AssemblyAI 没有额度接口（/v2/account 返回 200 空对象），只能确认 Key 是否有效。'''

        if requests is None:
            return
        if self._running():
            return
        try:
            resp = requests.get('https://api.assemblyai.com/v2/account', headers={'authorization': key}, timeout=6)
            if resp.status_code == 401:
                self._ui(self.set_service_state, self.asr_state, 'Key 无效', False)
                self._ui(self.set_top_status, 'AssemblyAI Key 无效，请重新粘贴')
                return
            if resp.status_code == 200:
                self._ui(self.set_service_state, self.asr_state, 'Key 有效', True)
                self._ui(self.set_top_status, 'AssemblyAI Key 有效（官方未提供额度查询接口）')
                return
            self._ui(self.set_service_state, self.asr_state, f'HTTP {resp.status_code}', False)
        except Exception as exc:
            self.log.debug('ASR Key 探测失败：%s', exc)
            return

    def _probe_cloud(self, engine):
        '''云端引擎也要真的探一下端点：否则“检查环境”在 Groq 模式下什么都不做。'''

        if engine == 'Groq':
            host = 'api.groq.com'
        else:
            host = self.cfg.cloud_base_url or ''
            host = host.split('//', 1)[-1].split('/', 1)[0].split(':', 1)[0]
        if not host:
            self._ui(self.set_service_state, self.test_state, '端点未填写', False)
            return
        result = check_endpoint(host)
        good = result.startswith('可达')
        brief = result if len(result) <= 34 else result[:34]
        self._ui(self.set_service_state, self.test_state, f'{host} {brief}', good)
        if not self._running():
            self._ui(self.set_top_status, f'{engine} 端点{result}' if good else f'{engine} 端点不通，检查代理/网络')

    def _probe_ollama(self):
        if self.cfg.engine != '本地 Ollama':
            self._ui(self.check_environment)
            return
        if requests is None:
            self._ui(self.set_service_state, self.ollama_state, '缺少 requests', False)
            return
        try:
            resp = requests.get('http://127.0.0.1:11434/api/tags', timeout=2)
            resp.raise_for_status()
            names = [m.get('name', '') for m in resp.json().get('models', [])]
            model = (self.cfg.ollama_model or '').strip()
            found = any(n == model or n.startswith(model + ':') for n in names)
            self.ollama_up, self.model_up = True, found
            self._ui(self.set_service_state, self.ollama_state, '运行中', True)
            self._ui(self.set_service_state, self.model_state, '已安装' if found else '未安装', found)
        except Exception:
            self.ollama_up, self.model_up = False, False
            self._ui(self.set_service_state, self.ollama_state, '未连接', False)
            self._ui(self.set_service_state, self.model_state, '无法检测', False)

    def start_ollama(self):
        threading.Thread(target=self._start_ollama_worker, daemon=True, name='ollama').start()

    def _start_ollama_worker(self):
        if requests is not None:
            try:
                requests.get('http://127.0.0.1:11434/api/tags', timeout=2).raise_for_status()
                self._ui(self.set_top_status, 'Ollama 已在运行')
                self.check_environment()
                return
            except Exception:
                pass
        exe = shutil.which('ollama')
        if not exe:
            for candidate in Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Ollama' / 'ollama.exe', Path('C:/Program Files/Ollama/ollama.exe'):
                if candidate.is_file():
                    exe = str(candidate)
                    break
        if not exe:
            self._ui(messagebox.showerror, '找不到 Ollama', '没有找到 ollama.exe，请先安装 Ollama，或改用云端引擎（Groq）。')
            return
        if requests is None:
            self._ui(messagebox.showerror, '缺少 requests', '请先 pip install requests')
            return
        try:
            subprocess.Popen([exe, 'serve'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            for _ in range(20):
                time.sleep(0.5)
                try:
                    requests.get('http://127.0.0.1:11434/api/tags', timeout=1).raise_for_status()
                    self._ui(self.set_top_status, 'Ollama 启动成功')
                    self.check_environment()
                except Exception:
                    continue
                return
        except Exception as exc:
            self._ui(messagebox.showerror, '启动失败', str(exc))
            return
        self._ui(messagebox.showerror, '启动超时', 'Ollama 未在 10 秒内响应。')

    def run_diagnose(self):
        lines = diagnose_all(self.cfg)
        win = tk.Toplevel(self.root)
        win.title('诊断结果')
        win.configure(bg='#0B0F14')
        win.geometry(f'640x520+{self.root.winfo_x() + 80}+{self.root.winfo_y() + 60}')
        text = tk.Text(win, bg='#0B0F14', fg='#e9ecf1', relief='flat', wrap='word', font=('Consolas', 10))
        text.pack(fill='both', expand=True, padx=10, pady=10)
        text.insert('1.0', '\n'.join(lines))
        text.config(state='disabled')

    def open_logs(self):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(LOG_DIR))
        except Exception as exc:
            messagebox.showerror('无法打开', str(exc))
            return

    def start(self):
        if self._running():
            return
        if self.stt is not None:
            self.stt.stop()
            self.stt.join(timeout=1.2)
            self.stt = None
        if self.captures is not None:
            try:
                self.captures.stop()
            except Exception:
                pass
            self.captures = None
        self._persist()
        deepseek_asr = self.asr_var.get() == DEEPSEEK_ASR_LABEL
        local_asr = self.asr_var.get() == XASR_ASR_LABEL
        if local_asr and not _xasr_models_available():
            # 5.1：本地模型缺失 → 明确记录并自动回退 AssemblyAI（无 Key 时拦下并说明）。
            self.log.warning('X-ASR 本地模型缺失（Data\\models\\xasr_stream / xasr_offline），自动回退 AssemblyAI')
            local_asr = False
            if not self.key_var.get().strip():
                messagebox.showerror('X-ASR 模型缺失', '未找到本地模型文件（Data\\models\\xasr_stream 与 xasr_offline），且未填写 AssemblyAI Key 无法回退。\n请补齐模型文件，或填入 AssemblyAI Key 后重试。')
                return
        self._chunked_asr = deepseek_asr
        self._asr_name = 'DeepSeek ASR' if deepseek_asr else ('X-ASR 本地识别' if local_asr else 'AssemblyAI')
        self._local_asr = local_asr
        self._local_partial_prev = ''
        self._local_stable = ''
        if local_asr:
            self.log.info('本地翻译时机：%s', '边出边译（先出预览，定稿后替换）' if getattr(self.cfg, 'local_translate_mode', 'preview') == 'preview' else '定稿后译')
        if deepseek_asr:
            ds_key = load_secret(DEEPSEEK_KEY_FILE) or (
                self.cloud_key_var.get().strip() if self.cfg.engine == 'DeepSeek' else ''
            )
            if not ds_key:
                messagebox.showerror(
                    '缺少 DeepSeek Key',
                    'DeepSeek ASR 与翻译共用同一把 Key。\n请先把翻译引擎切到 DeepSeek，填入 Key 并点“保存”，再选择 DeepSeek ASR。',
                )
                return
            if not load_secret(DEEPSEEK_KEY_FILE):
                try:
                    save_secret(DEEPSEEK_KEY_FILE, ds_key)
                except Exception as exc:
                    if not messagebox.askyesno('密钥无法保存', f'{exc}\n仅本次使用，不保存？'):
                        return
        else:
            if not local_asr and not self.key_var.get().strip():
                messagebox.showerror('缺少 API Key', '请先在右侧输入 AssemblyAI API Key。')
                return
            if not load_secret(ASR_KEY_FILE):
                if self.key_var.get().strip():
                    try:
                        save_secret(ASR_KEY_FILE, self.key_var.get().strip())
                    except Exception as exc:
                        if not messagebox.askyesno('密钥无法保存', f'{exc}\n仅本次使用，不保存？'):
                            return
        if self.cfg.engine == '本地 Ollama' and self.model_up is False and not messagebox.askyesno('本地翻译模型未就绪', f'没有检测到 {self.cfg.ollama_model}。\n仍要开始吗？（识别照常进行，字幕会停在「翻译中…」）'):
            return
        self.audio.clear()
        self._drain_jobs()
        self._finalize_pending('（上次未译完）')
        self.skipped_jobs = 0
        self._clear_live()
        self.live_entry = None
        self.live_draft = ''
        self.chunker = self._make_chunker()
        self.glossary.load()
        self.session_started = None
        self.wall_started = time.time()
        selected = ASR_MODELS.get(self.asr_var.get(), 'universal-3-6-pro')
        direction = getattr(self.cfg, 'direction', '自动检测（中英互译）')
        if selected == 'universal-streaming-english' and direction != '英文 → 中文':
            # 纯英文流式模型不支持中文；中英互译/中→英自动换多语言模型。
            selected = 'universal-3-6-pro'
            self.log.info('中英互译需要多语言模型，已改用 Universal 3.6 Pro')
        params = {'sample_rate': TARGET_RATE, 'speech_model': selected}
        if not deepseek_asr:
            # —— 节奏对齐 Sokuji（Silero VAD 那套）——
            # min_turn_silence ≈ Sokuji minSilenceDuration：停顿到点才算一句说完（快速出字 0.7s）；
            # turn_left_pad_ms ≈ preSpeechPadDuration：句首留 0.5s 前置，别吞第一个词；
            # max_turn_duration 触顶强切：服务端下限就是 16000ms，再小会被整组拒掉；
            # format_turns 让 final 自带标点，断句和阅读都更稳。
            fast = self.cfg.segmentation == '快速出字'
            # 700ms 会把句子里的逗号停顿也当句尾（实测一句话被切成三段再重复一遍），
            # 900ms 既能保住整句，又在真实句尾 1.5 秒左右出字。
            # 现在列表里本来就有临时条目在实时刷，断句只负责“定稿”，保持 900/1200 不动，
            # 不为压延迟去切碎句——那样只会把碎句和重复带回来。
            params['min_turn_silence'] = 900 if fast else 1200
            params['turn_left_pad_ms'] = 500
            # 服务端硬校验：max_turn_duration 必须是 16000–128000ms。
            # 曾经这里按方向写成 15000，整组参数被服务端 3006 拒掉，断句回默认、
            # 一句话要等一两分钟才出字——这是“说完几段话没字幕”的真凶。
            params['max_turn_duration'] = 16000
            params['format_turns'] = True
            self.log.info('识别参数：%s', {k: v for k, v in params.items() if k != 'keyterms_prompt'})
            if direction == '英文 → 中文':
                params['language_code'] = 'en'
            else:
                params['language_detection'] = True
                params['language_codes'] = ['zh'] if direction == '中文 → 英文' else ['en', 'zh']
            terms = [en for en, _zh in self.glossary.items if en and en.isascii() and len(en) > 2][:30]
            if terms and direction != '中文 → 英文':
                # 术语直接喂给识别器，减少把专业词听错。
                params['keyterms_prompt'] = terms
        if not deepseek_asr and self.speaker_var.get():
            params['speaker_labels'] = True
            params['continuous_partials'] = True
        elif not deepseek_asr:
            params['mode'] = 'min_latency'
        self.start_button.config(state='disabled')
        self.stop_button.config(state='normal')
        self.paused = False
        if getattr(self, 'pause_button', None) is not None:
            self.pause_button.config(state='normal')
        if getattr(self, 'focus_pause', None) is not None:
            self.focus_pause.config(state='normal')
        self.set_top_status(f'正在连接 {self._asr_name}…')
        self.set_service_state(self.asr_state, '连接中…', None)
        self.set_service_state(self.input_state, '准备启动', None)
        self._set_mic_badge('启动中', None)
        if deepseek_asr:
            self.partial_label.config(text='正在启动 DeepSeek ASR：每 10 秒一片，非实时')
        elif local_asr:
            self.partial_label.config(text='正在启动 X-ASR 本地识别（离线）……')
        else:
            self.partial_label.config(text='正在连接语音识别服务……')
        try:
            self._start_capture()
        except Exception as exc:
            self.log.exception('音频采集启动失败')
            messagebox.showerror('音频启动失败', f'{type(exc).__name__}: {exc}')
            self._reset_buttons()
            return
        if local_asr:
            self.stt = LocalAsrSession(
                audio=self.audio,
                callbacks={'partial': self._on_partial, 'final': self._on_final, 'state': self._on_stt_state, 'error': self._on_stt_error},
                logger=self.log,
                smart_turn=getattr(self.cfg, 'smart_turn', True),
            )
        elif deepseek_asr:
            self.stt = DeepSeekAsrSession(
                api_key=ds_key,
                audio=self.audio,
                callbacks={'partial': self._on_partial, 'final': self._on_final, 'state': self._on_stt_state, 'error': self._on_stt_error},
                logger=self.log,
            )
        else:
            self.stt = SttSession(api_key=self.key_var.get().strip(), params=params, audio=self.audio, callbacks={'partial': self._on_partial, 'final': self._on_final, 'state': self._on_stt_state, 'error': self._on_stt_error}, logger=self.log)
        self.stt.start()
        self._schedule_duration()

    def _on_capture_bytes(self, pcm):
        '''采集回调送进识别缓冲的唯一入口：暂停时换成等长静音帧。

        不能干脆不送——AssemblyAI 的流式接口要求音频按实时节奏持续送达，
        停发会被服务端判成断流、触发重连。送静音既保住连接和时间轴，
        又不会产生新字幕（识别器听到的只是沉默）。
        '''

        if self.paused:
            try:
                pcm = b'\x00' * len(pcm)
            except Exception:
                return
        pcm = self._process_audio(pcm)
        if pcm:
            self.audio.put(pcm)

    def toggle_pause(self):
        '''暂停/恢复拾音：不停止、不重连、不清空，随时按随时回来。'''

        if self.closing:
            return
        if not self._running():
            return
        self.paused = not self.paused
        self.log.info('拾音%s（识别连接保持）', '暂停' if self.paused else '恢复')
        self._update_pause_ui()

    def _update_pause_ui(self):
        if self.closing:
            return
        paused = bool(getattr(self, 'paused', False))
        text = '▶ 继续拾音' if paused else '⏸ 暂停拾音'
        bg = '#8A6A2D' if paused else '#1C2835'
        active_bg = '#A47F38' if paused else '#24323F'
        for button in (getattr(self, 'pause_button', None), getattr(self, 'focus_pause', None)):
            if button is None:
                continue
            try:
                if paused:
                    # 暂停中必然在跑，按钮一定是可点的：只看文字会漏掉“点了没反应”。
                    button.config(text=text, bg=bg, activebackground=active_bg, state='normal')
                else:
                    button.config(text=text, bg=bg, activebackground=active_bg)
            except tk.TclError:
                pass
        try:
            if paused:
                self.set_top_status('拾音已暂停（识别连接保持，按 Ctrl+P 或点按钮继续）')
                self.set_service_state(self.input_state, '已暂停拾音', None)
                self._set_mic_badge('暂停', None)
            elif self._running():
                self.set_top_status('正在听')
                self.set_service_state(self.input_state, self._input_base_label or '在听', True)
                self._set_mic_badge('—', None)
        except tk.TclError:
            pass

    def _start_capture(self):
        self._capture_restarts = 0
        self._capture_restart_at = 0.0
        self._silence_warned = False
        self._auto_switch_tried = False
        self._last_voice_at = time.time()
        if self.cfg.input_source == '系统声音（环回）':
            self.captures = LoopbackCapture(on_bytes=self._on_capture_bytes, logger=self.log)
            self.captures.start()
            self._input_base_label = '系统声音'
        else:
            self.captures = MicCapture(self.cfg.input_device, on_bytes=self._on_capture_bytes, logger=self.log)
            self.captures.start()
            self._input_base_label = f'麦克风 {int(self.captures.rate / 1000)}k'
            if getattr(self.captures, 'fallback_used', False):
                self.log.warning('麦克风已回退：选定「%s」，实际「%s」', self.cfg.input_device, getattr(self.captures, 'used_device_name', '系统默认'))
                self.set_top_status('选定麦克风未找到，已改用系统默认设备')
        self.input_label_text = self._input_base_label
        self.set_service_state(self.input_state, self.input_label_text, True)

    def stop(self):
        if not self._running() and self.captures is None:
            return
        self.log.info('用户停止同传')
        # 暂停状态在停止时静默复位：按钮文字统一交给 _reset_buttons 收拾，
        # 这里不能再动状态行（会被后面的“已停止”覆盖成闪一下）。
        self.paused = False
        if self.stt is not None:
            self.stt.stop(hard=True)
            try:
                self.stt.join(timeout=1.2)
            except Exception:
                pass
        if self.captures is not None:
            try:
                self.captures.stop()
            except Exception:
                pass
            self.captures = None
        self._set_mic_badge('—', None)
        if self.session_started is not None:
            self.clock_offset += time.time() - self.session_started
        self.session_started = None
        if self.duration_job is not None:
            try:
                self.root.after_cancel(self.duration_job)
            except Exception:
                pass
        self.duration_job = None
        try:
            now = elapsed_at(self.clock_offset, self.session_started, time.time())
            for seg in self.chunker.flush_pending(now):
                self._enqueue_segment(seg, from_live=True)
        except Exception as exc:
            self.log.debug('停止时刷新半句失败：%s', exc)
        self._finalize_pending('（已停止，未译完）')
        try:
            self._clear_live()
            self.partial_label.config(text='已停止')
            self._reset_buttons()
            self.set_service_state(self.asr_state, '已断开', False)
            self.set_top_status('已停止')
        except tk.TclError:
            pass
        if self.entries and self.cfg.auto_export:
            if not self.closing:
                threading.Thread(target=self._auto_export, daemon=True, name='export').start()

    def _reset_buttons(self):
        if self.closing:
            return
        try:
            self.start_button.config(state='normal')
            self.stop_button.config(state='disabled')
            if getattr(self, 'pause_button', None) is not None:
                self.pause_button.config(state='disabled')
            if getattr(self, 'focus_pause', None) is not None:
                self.focus_pause.config(state='disabled')
            self.paused = False
            self._update_pause_ui()
        except tk.TclError:
            pass

    def _schedule_duration(self):
        '''只在没有在跑的时候排一个，否则 开始 + 连接成功 会排出两个计时器。'''

        if self.closing:
            return
        if self.duration_job is not None:
            return
        try:
            self.duration_job = self.root.after(500, self._update_duration)
        except Exception:
            pass

    def _update_duration(self):
        if self.closing:
            return
        self.duration_job = None
        total = elapsed_at(self.clock_offset, self.session_started, time.time())
        self.duration_value.config(text=time.strftime('%H:%M:%S', time.gmtime(int(total))))
        self._schedule_duration()

    def _on_stt_state(self, state, detail):
        if state == 'connecting':
            name = getattr(self, '_asr_name', 'AssemblyAI')
            self._ui(self.set_top_status, f'正在连接 {name}…')
            self._ui(self.set_service_state, self.asr_state, '连接中…', None)
            return
        if state == 'connected':
            self._ui(self._on_connected)
            return
        if state == 'reconnecting':
            self._ui(self.set_top_status, f'识别断线，重连中 {detail}')
            self._ui(self.set_service_state, self.asr_state, f'重连 {detail}', None)
            if self.stt is not None:
                self._ui(self._update_drop)
                return
            return
        if state == 'failed':
            self._ui(self._on_conn_failed, detail)
            return
        if state == 'stopped':
            self.log.info('识别线程结束')

    def _update_drop(self):
        if self.closing:
            return
        reconnects = self.stt.reconnects if self.stt is not None else 0
        self.drop_value.config(text=f'{self.audio.dropped} / {reconnects}')

    def _on_connected(self):
        name = getattr(self, '_asr_name', 'AssemblyAI')
        if self.session_started is None:
            self.session_started = time.time()
            self.wall_started = time.time()
        if name == 'DeepSeek ASR':
            self.set_top_status('DeepSeek ASR 分片识别中（每片约 10 秒）')
        elif name.startswith('X-ASR'):
            self.set_top_status('X-ASR 本地识别中（离线 · 免费）')
        else:
            self.set_top_status('正在实时识别与翻译')
        self.set_service_state(self.asr_state, '已连接', True)
        self._schedule_duration()
        self._set_status_line()
        self.log.info('%s 已连接，输入：%s', name, self.cfg.input_source)

    def _on_conn_failed(self, reason):
        '''连续重连失败：停采集、复位按钮、保留已转写内容。'''

        self.log.error('识别连续失败，停止本次会话：%s', reason)
        if self.captures is not None:
            try:
                self.captures.stop()
            except Exception:
                pass
            self.captures = None
        self._set_mic_badge('—', None)
        if self.session_started is not None:
            self.clock_offset += time.time() - self.session_started
        self.session_started = None
        if self.duration_job is not None:
            try:
                self.root.after_cancel(self.duration_job)
            except Exception:
                pass
        self.duration_job = None
        self._finalize_pending('（连接中断，未译完）')
        self._reset_buttons()
        name = getattr(self, '_asr_name', 'AssemblyAI')
        self.set_service_state(self.asr_state, '已断开', False)
        self.set_top_status('识别中断')
        if name.startswith('X-ASR'):
            hint = 'X-ASR 本地引擎失败。\n\n常见原因：模型文件缺失或损坏（Data\\models\\xasr_stream / xasr_offline）、glossary.json 格式错误。\n也可以在设置里改选 AssemblyAI 继续使用。'
        elif name == 'DeepSeek ASR':
            hint = 'DeepSeek ASR 失败。\n\n常见原因：DeepSeek 账户余额不足、Key 失效、网络不通。\nDeepSeek ASR 与翻译共用余额，请先到 platform.deepseek.com 充值。'
        else:
            hint = '常见原因：网络/代理不通、AssemblyAI 额度用完、Key 失效。点「一键诊断」可逐项检查。'
        messagebox.showerror('识别中断，已停止', f'{reason}\n\n{hint}\n\n已转写的内容都保留着，可以直接导出。')
        if self.entries and self.cfg.auto_export:
            if not self.closing:
                threading.Thread(target=self._auto_export, daemon=True, name='export').start()

    def _on_stt_error(self, detail):
        self._ui(self.set_top_status, f'识别服务报错：{detail}')
        self.log.error('STT 错误：%s', detail)

    def _on_partial(self, text, speaker):
        now = elapsed_at(self.clock_offset, self.session_started, time.time())
        self._last_partial_at = time.time()
        if self._chunked_asr:
            # DeepSeek ASR 没有服务端断句，只能靠本地按词数切；切出来的段才上屏。
            segments = self.chunker.observe(text, speaker, now, self.cfg.translate_min_words)
            live = self.chunker.remaining(text)
            self._ui(self._show_live, live)
            for seg in segments:
                self._enqueue_segment(seg, from_live=True)
            return
        # AssemblyAI 实时模式：服务端给我的 partial 就是“这一句到目前为止的全文”，
        # 直接整段显示。以前过一遍 remaining()，超过 max_words（35 词）时会被本地
        # 强行“提交”掉前半段，列表里只剩后半句——这就是长英文像没显示的原因。
        if getattr(self, '_local_asr', False):
            self._ui(self._show_local_partial, clean_text(text))
            return
        self._ui(self._show_live, clean_text(text))

    @staticmethod
    def _stable_prefix(prev, cur):
        """两个连续 partial 的公共前缀，尾部收到词边界：英文不切半个词，
        中文按字即可。识别改口时公共前缀自然缩短，不会把改掉的话当稳定。"""

        if not prev or not cur:
            return ''
        n = 0
        for a, b in zip(prev, cur):
            if a != b:
                break
            n += 1
        stable = cur[:n]
        if 0 < n < len(cur) and stable[-1].isascii() and stable[-1].isalnum() \
                and cur[n].isascii() and cur[n].isalnum():
            cut = stable.rfind(' ')
            stable = stable[:cut] if cut > 0 else ''
        return stable.strip()

    def _show_local_partial(self, text):
        """本地引擎 partial 分发（主线程执行）。

        final 模式：与 5.1 原行为一致，partial 原样上屏显示；实时翻译被
        _maybe_translate_live 的模式守卫挡住，翻译一律等定稿。
        preview 模式：只把“稳定前缀”（连续两次 partial 的公共部分）过一道
        后处理层，再喂给 _show_live——显示与前缀提交实时翻译都走 5.0 既有
        机器；定稿到达后由既有 _display_final 链路以正式译文替换预览。
        后处理只作用于送翻文本，绝不改识别会话自身的状态。
        """

        if self.closing:
            return
        text = (text or '').strip()
        if getattr(self.cfg, 'local_translate_mode', 'preview') != 'preview':
            self._show_live(text)
            return
        prev = self._local_partial_prev
        if prev and text and not text.startswith(prev) and not prev.startswith(text):
            # 与上一段 partial 毫无延续关系：识别已切到新一段，
            # 实时面板先复位，稳定状态从零重新攒。
            self._local_stable = ''
            self._local_partial_prev = text
            self._show_live('')
            return
        stable = self._stable_prefix(prev, text)
        self._local_partial_prev = text
        if len(stable) <= len(self._local_stable):
            return
        self._local_stable = stable
        feed = stable
        try:
            if self._local_post is None:
                _hw, _reps, _md = _load_asr_glossary(ASR_GLOSSARY_FILE)
                self._local_post = AsrPostprocessor(_reps)
            feed = self._local_post.process(stable) or stable
        except Exception:
            feed = stable
        if feed:
            self.log.debug('本地预览送翻（稳定前缀 %d 字）：%s', len(feed), feed[:40])
            self._show_live(feed)

    def _on_final(self, text, speaker):
        now = elapsed_at(self.clock_offset, self.session_started, time.time())
        self._last_partial_at = 0.0
        if getattr(self, '_local_asr', False):
            self._local_partial_prev = ''
            self._local_stable = ''
        text = clean_text(text)
        if len(text.split()) > 22:
            self.log.info('长句 final：%d 字符 / %d 词', len(text), len(text.split()))
        if self._chunked_asr:
            # DeepSeek ASR 返回的是一片 10 秒音频的完整文本，不再走实时断句状态机，
            # 否则两片之间会被 4 秒的 TAIL_HOLD 切成两条。
            text = clean_text(text)
            if not text:
                return
            self._ui(self._clear_live)
            self._enqueue_segment(Segment(text, speaker or '', now))
            return
        # 实时模式：服务端 final 就是一句话，直接上屏；不再过本地断句状态机
        # （partial 一到 min_words 就切，会把半句先上屏再被整句重复）。
        self._display_final(text, speaker, now)

    def _set_status_line(self, extra=''):
        if self.closing:
            return
        latency = '—' if self.last_latency is None else f'{self.last_latency:.1f}s'
        running = self._running()
        if running:
            head = '● 正在听' if self.session_started is not None else '● 连接中'
        else:
            head = '○ 已停止'
        parts = [head, f'队列 {self.jobs.qsize()}', f'翻译 {latency}', self.cfg.engine]
        if running and self.cfg.input_source != '系统声音（环回）':
            gap = time.time() - (self._last_voice_at or 0.0)
            if gap < 0.7:
                parts.append('有声')
            elif gap < 999:
                parts.append(f'静音 {int(gap)}s')
        if extra:
            parts.append(extra)
        self.partial_label.config(text=' · '.join(parts), fg='#e0a04a' if self.jobs.qsize() >= 8 else '#8592A4')

    def _auto_switch_mic(self):
        '''当前麦克风数字静音时，扫一遍系统输入端点，有信号就自动切过去。

        注意同一麦克风在不同 host API 下电平能差 20 倍（WASAPI 拿到未处理声道、
        MME 拿到的才是系统混音），所以这里连「同名不同 host」也要重新测。
        '''

        try:
            name = (getattr(self.captures, 'used_device_name', '') or self.cfg.input_device or '').strip()
            host = (getattr(self.captures, 'used_host', '') or '').strip()
            found = find_working_microphone(exclude_pairs={(name, host)})
            if not found:
                self.log.warning('自动换麦：没有找到有信号的输入端点（当前「%s / %s」无信号）', name, host)
                self._ui(self.set_top_status, '麦克风没有声音：请在系统设置里打开麦克风权限/取消静音，或把输入源改成「系统声音」')
                self._ui(self.set_service_state, self.input_state, '麦克风无信号', False)
                return
            new_name, new_host, rms = found
            self.log.info('自动换麦：%s/%s → %s/%s（RMS %.5f）', name, host, new_name, new_host, rms)
            self.cfg.input_device = new_name
            self._ui(self._restart_with_device, new_name, new_host, rms)
        except Exception as exc:
            self.log.warning('自动换麦失败：%s', exc)

    def _restart_with_device(self, name, host, rms):
        '''在主线程里换设备重开采集，并写回配置。'''

        if self.closing:
            return
        try:
            if self.captures is not None:
                self.captures.stop()
                self.captures = None
            self.captures = MicCapture(name, on_bytes=self._on_capture_bytes, logger=self.log, prefer_host=host)
            self.captures.start()
            self._input_base_label = f'麦克风 {int(self.captures.rate / 1000)}k'
            self.input_label_text = self._input_base_label
            self._last_voice_at = time.time()
            self._silence_warned = False
            self._auto_switch_tried = True
            self.set_service_state(self.input_state, f'已切到 {name}', True)
            host_note = f' / {host}' if host else ''
            self.set_top_status(f'原麦克风没有声音，已自动切到「{name}」{host_note}（RMS {rms:.4f}）')
            try:
                self.device_var.set(name)
            except Exception:
                pass
            try:
                self._persist()
            except Exception:
                pass
        except Exception as exc:
            self.log.error('换设备重开采集失败：%s', exc)
            self.set_top_status('换麦克风失败，请手动在输入源里选一个设备')

    def _check_input_health(self):
        '''盯住采集：回调停摆就自动重启；回调正常但一直静音就明确提示。'''

        if self.captures is None:
            return
        if getattr(self, 'paused', False):
            # 暂停时采集回调仍在跑（电平读到的是真实值），但送进识别的是静音帧。
            # 这里必须提前让位，否则会被下面“电平正常”的分支覆盖，
            # 用户看到的会是“明明有电平却没有字幕”，以为识别坏了。
            base = self._input_base_label or '音频输入'
            self.set_service_state(self.input_state, f'{base} · 已暂停拾音', None)
            self._set_mic_badge('暂停', None)
            return
        cap = self.captures
        now = time.time()
        last = float(getattr(cap, 'last_frame_at', 0.0) or 0.0)
        active = bool(getattr(cap, 'stream_active', True))
        if last <= 0:
            last = self.session_started or now
        stalled = not active or now - last > 3.0
        base = self._input_base_label or '音频输入'
        if stalled:
            if self.cfg.input_source != '系统声音（环回）' and now - self._capture_restart_at > 6.0 and self._capture_restarts < 3:
                self._restart_capture(now - last, active)
                return
            self.set_service_state(self.input_state, '输入中断 · 检查设备', False)
            self._set_mic_badge('无数据', False)
            if not self._stall_warned:
                self._stall_warned = True
                self.log.warning('输入 %.1f 秒没有收到音频帧（流 active=%s），检查静音键 / 隐私权限 / 设备占用', now - last, active)
                self.set_top_status('输入没有数据：检查静音键、隐私权限或设备占用')
            return
        level = float(getattr(cap, 'level', 0.0) or 0.0)
        source_word = '系统声音' if self.cfg.input_source == '系统声音（环回）' else '麦克风'
        if level >= 0.02:
            self._last_voice_at = now
        if level < 0.001:
            quiet_for = now - float(getattr(cap, 'last_loud_at', now) or now)
            text = f'{base} · 电平 0%'
            self._set_mic_badge('0%', None if quiet_for > 6.0 else True)
            # 数字静音（电平≈0，不是“声音小”）≠ 普通静音：麦克风根本没送信号，
            # 这时再怎么等也不会有字幕，必须主动换设备 + 明说。
            digital = (level < 0.0008 and self.cfg.input_source != '系统声音（环回）')
            if digital and quiet_for > 2.5 and not self._auto_switch_tried:
                self._auto_switch_tried = True
                self.log.warning('输入电平 %.6f 持续 %.1f 秒，判定麦克风无信号，开始扫描其它输入设备', level, quiet_for)
                if not getattr(cap, 'exclusive', False) and self.cfg.input_source != '系统声音（环回）':
                    self.log.warning('当前是共享模式（此机共享链路基本是数字静音），先尝试独占该麦克风')
                self.set_top_status('麦克风没有信号（系统静音/未授权/被其它程序占用），正在自动查找…')
                self.set_service_state(self.input_state, '麦克风无信号 · 自动查找中', False)
                threading.Thread(target=self._auto_switch_mic, daemon=True, name='mic-scan').start()
                return
            if quiet_for > 10.0:
                text += ' · 无语音'
                if not self._silence_warned:
                    self._silence_warned = True
                    self.log.info('%s有数据但持续 %.1f 秒接近静音', source_word, quiet_for)
                    self.set_top_status(f'{source_word}有数据但没有声音：检查系统静音 / 输入增益')
            self.set_service_state(self.input_state, text, None if quiet_for > 6.0 else True)
            return
        pct = int(min(1.0, (level * 10.0) ** 0.5) * 100)
        self._set_mic_badge(f'{pct}%', True)
        gain = float(getattr(cap, 'gain', 1.0) or 1.0)
        tail = f' · 增益 ×{gain:.0f}' if gain >= 2 else ''
        self.set_service_state(self.input_state, f'{base} · 电平 {pct}%{tail}', True)
        if self._silence_warned:
            self._silence_warned = False
            self.set_top_status('正在听')

    def _restart_capture(self, quiet_seconds, active):
        '''设备休眠/拔出/被独占后，流可能还 active 但永远不再回调；原地重开一次。'''

        self._capture_restart_at = time.time()
        self._capture_restarts += 1
        self.log.warning('输入 %.1f 秒无回调（active=%s），重启采集（第 %s 次）', quiet_seconds, active, self._capture_restarts)
        self.set_top_status('麦克风无数据，正在重启采集…')
        try:
            self.captures.stop()
            self.captures.start()
            if self.cfg.input_source == '系统声音（环回）':
                self._input_base_label = '系统声音'
            else:
                self._input_base_label = f'麦克风 {int(self.captures.rate / 1000)}k'
            self.input_label_text = self._input_base_label
            self._silence_warned = False
            self._stall_warned = False
            self.set_service_state(self.input_state, self.input_label_text + ' · 已重启', True)
            self.log.info('采集已重启：%s @ %s Hz / %s ch', getattr(self.captures, 'used_device_name', ''), self.captures.rate, self.captures.channels)
            if getattr(self.captures, 'fallback_used', False):
                self.set_top_status('原设备不可用，已改用系统默认麦克风')
                return
            self.set_top_status('采集已恢复')
        except Exception as exc:
            self.log.error('采集重启失败：%s', exc)
            self.set_service_state(self.input_state, '输入不可用', False)
            self.set_top_status(f'麦克风无法打开：{exc}')
            return

    def _tick_loop(self):
        '''停顿提交 + 状态行刷新；顺带盯着翻译线程别死。'''

        if self.closing:
            return
        try:
            now = elapsed_at(self.clock_offset, self.session_started, time.time())
            if self._running():
                if self._chunked_asr:
                    for seg in self.chunker.tick(now, self.cfg.translate_min_words):
                        self._enqueue_segment(seg, from_live=True)
                else:
                    self._maybe_vad_endpoint(now)
                    self._maybe_force_commit(now)
            # 电平显示不依赖 AssemblyAI 是否连上：只要采集还在，就必须刷新。
            if self.captures is not None:
                self._check_input_health()
            else:
                self._set_mic_badge('—', None)
            self._set_status_line()
            if self.stt is not None and self._running():
                self.drop_value.config(text=f'{self.audio.dropped} / {self.stt.reconnects}')
            self._ensure_worker()
        except Exception as exc:
            self.log.debug('tick 异常：%s', exc)
        try:
            self.tick_job = self.root.after(200, self._tick_loop)
        except Exception:
            pass

    def _maybe_force_commit(self, now):
        '''两级兜底出字：先让服务端强制切句，再不行才本地落行。

        用户说完一段话、停顿了，服务端却迟迟不给 final，字幕就一直空着。
        这里先调 force_endpoint（服务端会把当前的整段话正经切出来，带标点、不丢字），
        1.5 秒还没等到 final，才用本地 partial 文本先落一行保底。
        '''

        if not self._chunked_asr:
            # 实时模式不本地抢跑，但可以催服务端：长句说完、静音几秒还没 final 时，
            # 列表里那条“正在听…”会一直挂着，看起来像卡住。
            if self.live_entry is None:
                return
            now_wall = time.time()
            if not self._last_partial_at or now_wall - self._last_partial_at < 3.0:
                return
            if self._last_voice_at and now_wall - self._last_voice_at < 1.2:
                return
            if now_wall - (self._forced_endpoint_at or 0.0) < 2.0:
                return
            self._forced_endpoint_at = now_wall
            stt = self.stt
            if stt is not None and hasattr(stt, 'force_endpoint'):
                self.log.info('实时模式：静音 %.1fs 仍无 final，请求服务端切句',
                              now_wall - (self._last_voice_at or now_wall))
                try:
                    stt.force_endpoint()
                except Exception as exc:
                    self.log.debug('强制切句失败：%s', exc)
            return
        if not self.chunker.turn_text or self.chunker.pending_text():
            return
        now_wall = time.time()
        if not self._last_partial_at or now_wall - self._last_partial_at < 3.0:
            return
        voice_gap = now_wall - (self._last_voice_at or 0.0)
        if self._last_voice_at and voice_gap < 1.2:
            return
        # 第一级：服务端强制切句（每 2 秒最多催一次）。
        if now_wall - (self._forced_endpoint_at or 0.0) >= 2.0:
            self._forced_endpoint_at = now_wall
            stt = self.stt
            if stt is not None and hasattr(stt, 'force_endpoint'):
                self.log.info('停顿 %.1fs 仍无 final，请求服务端强制切句', voice_gap)
                try:
                    stt.force_endpoint()
                    return
                except Exception as exc:
                    self.log.debug('强制切句失败：%s', exc)
        # 第二级：本地兜底，把已经听到的 partial 先落一行，别让屏幕一直空着。
        if now_wall - self._forced_commit_at < 1.2:
            return
        if now_wall - self._forced_endpoint_at < 1.5:
            return
        segs = self.chunker.force_commit(now)
        if not segs:
            return
        self._forced_commit_at = now_wall
        self.log.info('服务端仍未切句，本地兜底提交：%s', segs[0].text[:60])
        for seg in segs:
            self._enqueue_segment(seg, from_live=True)

    def _process_audio(self, pcm):
        """5.0 音频前处理：降噪（仅麦克风源）+ 本地 VAD 喂帧。异常一律直通原音频。"""

        out = pcm
        try:
            if getattr(self.cfg, 'denoise', True) and self.cfg.input_source != '系统声音（环回）':
                if self._denoiser is None:
                    self._denoiser = SpectralDenoiser(self.log)
                out = self._denoiser.process(pcm)
            if getattr(self.cfg, 'vad_endpoint', True):
                if self._vad is None:
                    self._vad = VadTracker(self.log)
                self._vad.feed(out if out else pcm)
        except Exception:
            return pcm
        return out

    def _maybe_vad_endpoint(self, now):
        """5.0：本地 VAD 一判定“说完了”就催服务端切句，不等 partial 停更 3 秒。

        条件：VAD 刚关闭一个语音段（未消费、2.5 秒内）、临时条目还开着、能量上
        也确实安静了（防 VAD 误关段）、距上次催切 ≥1.5 秒。任一不满足就什么
        都不做——4.7 的 _maybe_force_commit 兜底还在后面接着。
        """

        if self._chunked_asr or not getattr(self.cfg, 'vad_endpoint', True):
            return
        vad = self._vad
        if vad is None or not vad.available:
            return
        end_at = vad.last_end_at
        if not end_at or end_at <= self._vad_consumed_end:
            return
        if self.live_entry is None or now - end_at > 2.5:
            self._vad_consumed_end = end_at
            return
        if now - self._last_voice_at < 0.25:
            return
        if now - self._vad_forced_at < 1.5:
            return
        self._vad_consumed_end = end_at
        self._vad_forced_at = now
        stt = self.stt
        if stt is not None and hasattr(stt, 'force_endpoint'):
            self.log.info('本地 VAD 判定说完（段结束 %.2f 秒后），催服务端切句', now - end_at)
            try:
                stt.force_endpoint()
            except Exception as exc:
                self.log.debug('VAD 催切失败：%s', exc)

    @staticmethod
    def _prefix_boundary(text, prefix):
        """检查点前缀是否停在词/字边界：英文要停在空格或标点处，中文按字即可。"""

        if not prefix or len(text) <= len(prefix):
            return text == prefix
        nxt = text[len(prefix)]
        if nxt in ' \t,.;:!?':
            return True
        return cjk_chars(prefix[-1:]) > 0 or cjk_chars(nxt) > 0

    def _note_live_checkpoint(self, seq, full_src, full_zh):
        """5.0：一次实时翻译完整跑完 → 记下检查点（源文 → 译文）。

        只收仍与当前 partial 互为前缀的结果；识别改口后前缀对不上，
        检查点在送翻与定稿时都会被再次校验、丢弃，不会拼错句子。
        """

        if self.closing:
            return
        full_src = (full_src or '').strip()
        full_zh = (full_zh or '').strip()
        if not full_src or not full_zh or is_placeholder_zh(full_zh):
            return
        current = (self.live_pending or self.live_zh_req_src or '')
        if current and not current.startswith(full_src) and not full_src.startswith(current):
            return
        self.live_ck_en = full_src
        self.live_ck_zh = full_zh

    def _show_live(self, text):
        '''边说边显示：同一行原地刷新，英文下面直接跟中文译文。

        只在界面主线程里改状态——识别线程通过 _ui 投递到这里，保证和 final 不打架。
        '''

        if self.closing:
            return
        text = (text or '').strip()
        self.live_pending = text
        interval = max(0.05, float(self.cfg.live_refresh_ms) / 1000.0)
        now = time.time()
        if text and now - self.live_last_paint < interval:
            if self.live_paint_job is None:
                self.live_paint_job = self.root.after(int(interval * 1000) + 10, self._paint_live_pending)
            return
        self._paint_live(text)

    def _paint_live_pending(self):
        self.live_paint_job = None
        if not self.closing:
            self._paint_live(self.live_pending)

    def _see_bottom(self, entry=None):
        '''跟随最新内容；但正在说的那条如果太长，得保住它的开头。

        只贴底的话，一条 8 个屏幕行的长英文，你永远只能看到末尾几个词，
        看起来就像“长句没显示”。这里贴底后检查条顶是否还在视野里，
        被滚出去就把条顶拉回来。
        '''

        text = self.caption_text
        try:
            text.yview_moveto(1.0)
            # 窗口最小化/未映射时 bbox 一律返回 None，不能据此判断“条顶滚出去了”，
            # 否则会一直 see(条顶)，把自动贴底弄坏。
            if entry is not None and text.winfo_ismapped():
                top = f'{self.ROWS_PER_ENTRY * int(entry.get("order", 0)) + 1}.0'
                if text.bbox(top) is None:
                    text.update_idletasks()
                    if text.bbox(top) is None:
                        text.see(top)
        except Exception:
            pass

    def _live_window(self, text, limit, word_boundary=False):
        '''实时面板只显示“当下这一小段”，太长就取尾巴，别把面板撑成半个屏幕。'''

        text = text or ''
        if len(text) <= limit:
            return text
        cut = text[-limit:]
        if word_boundary:
            space = cut.find(' ')
            if 0 < space < 20:
                cut = cut[space + 1:]
        return '…' + cut

    def _paint_live(self, text):
        if self.closing:
            return
        self.live_last_paint = time.time()
        if not text:
            # 服务端每次换 turn 都会把 partial 清空一次；这时只清上方面板，
            # 绝不能把列表里正在说的那条冻结成“上次未译完”（否则满屏空壳条目）。
            self._reset_live_panel()
            return
        shown = self._live_window(text, 150, word_boundary=True)
        try:
            self.live_en_label.config(text=shown)
        except Exception:
            pass
        self.live_lines = 1 + shown.count('\n')
        # 关键：临时句直接长进字幕列表（像 Sokuji），不用等 final 才出现。
        self._upsert_live_entry(text)
        # 送给翻译的必须是完整句子，不能用上方面板的截断版（shown 只保留尾巴 150 字符）。
        # 以前传 shown，导致中文每长几个词就从头换一种说法——就是“中文一直在改”。
        self._maybe_translate_live(text)

    def _reset_live_panel(self):
        '''partial 变空：只重置上方实时面板，绝不动列表里那条临时字幕。

        实时译文状态（live_zh / live_zh_seq）故意保留：紧接着的 final 还要用它
        给中文打底，不能因为服务端换 turn 时的一次空 partial 就丢掉。
        '''

        self.live_pending = ''
        try:
            self.live_en_label.config(text='等待说话…')
            self.live_zh_label.config(text='')
        except Exception:
            pass
        self.live_lines = 0

    def _ensure_live_worker(self):
        if self.live_worker is not None:
            return
        if self.live_translator is None:
            self.live_translator = self.translator
        self.live_worker = threading.Thread(target=self._live_translate_loop, daemon=True, name='live-zh')
        self.live_worker.start()

    def _maybe_translate_live(self, text):
        '''实时行的译文：攒够几个词就翻一次，只保留最新一次的请求。'''

        if getattr(self, '_local_asr', False) and getattr(self.cfg, 'local_translate_mode', 'preview') == 'final':
            return  # 5.1 修订：本地“定稿后译”模式，partial 只显示、不送实时翻译
        words = len(text.split())
        cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
        if words < 2 and cjk < 3:
            return
        # 4.6.1：队列里有整句在等翻译，就先别插实时请求。
        # final 排在唯一那把 GPU 锁后面，实时行每插一次都把整句往后推 0.3~0.5 秒；
        # 中文字幕宁可这几百毫秒不刷新，也要保证说完一句马上能出完整译文。
        try:
            if self.jobs.qsize() > 0:
                return
        except Exception:
            pass
        if text == self.live_zh_req_src:
            return
        # 4.4：只补了标点/空格/大小写的 partial 不再重发请求——中文结果不会变，
        # 但每发一次都占掉一次模型生成，还会把 final 的整句翻译往后挤。
        if text and self.live_zh_req_src and _norm_src(text) == _norm_src(self.live_zh_req_src):
            return
        engine = self.cfg.engine
        # 本地模型（gemma3:4b / qwen3.5:2b）热态一句只要 0.6~0.9 秒，够快做实时行；
        # 冷启动的第一句会被预热拦掉，所以这里可以放心跟上识别节奏。
        if engine not in ('本地 Ollama', 'DeepSeek', 'Groq', 'OpenAI 兼容（自定义）'):
            return
        local = engine == '本地 Ollama'
        if self.live_translator is not None and time.time() < getattr(self.live_translator, '_cloud_down_until', 0.0):
            return
        # 云端连续失败时先把实时行停 20 秒：这时候再往里塞请求只会让它更堵，
        # 而 final 的整句翻译要抢同一条队列。宁可这几句中文字先不实时刷新，
        # 也要保证说完一句马上能出完整译文。
        if time.time() < getattr(self, 'live_zh_pause_until', 0.0):
            return
        now = time.time()
        grew = abs((words or cjk) - self.live_zh_words)
        # 短句要快（1.0 秒 / 3 词），长句 1.7 秒 / 7 词。
        # 4.1 的 3.0 秒 / 10 词太粗（中文一跳一大段像卡住），4.0 的 1.8 秒 / 6 词在整条重绘下会闪。
        # 4.3 把模型全放到 GPU 后单次只要 0.4 秒（原来 0.74），同样算力占用可以换成更短的间隔：
        # 一句 40 词约更新 5~6 次，跳动幅度更小，观感是“跟着说”。
        if local:
            gap, need = (1.5, 5) if words < 8 else (2.2, 8)
        elif words < 8:
            gap, need = (1.0, 3)
        else:
            gap, need = (1.7, 7)
        if now - self.live_zh_last_req < gap and grew < need:
            return
        # 句子越长越不划算：只把最近这一小段拿去翻，别让延迟跟着句长线性涨。
        # 5.0 前缀提交：已有检查点（上一段已翻完、仍是当前文本的前缀）时只翻
        # 新增的尾巴，检查点译文作为上下文给出、显示时拼在前面；前缀对不上
        # 就整句翻（4.7 行为）。尾巴本身超长被 _live_tail 截断时前缀不对齐，
        # 同样退回整句。
        base_en = ''
        base_zh = ''
        send = text
        if getattr(self.cfg, 'prefix_commit', True):
            ck_en = getattr(self, 'live_ck_en', '')
            ck_zh = getattr(self, 'live_ck_zh', '')
            if ck_en and ck_zh and text.startswith(ck_en) and self._prefix_boundary(text, ck_en):
                suffix = text[len(ck_en):].strip()
                if suffix:
                    base_en, base_zh, send = ck_en, ck_zh, suffix
        src = self._live_tail(send, 300, 45) if local else self._live_tail(send)
        if base_en and src != send:
            base_en = ''
            base_zh = ''
            src = self._live_tail(text, 300, 45) if local else self._live_tail(text)
        full_src = text if base_en else src
        ctx = self._context()
        if base_en:
            ctx = ctx + [(base_en, base_zh)]
        self.live_zh_last_req = now
        self.live_zh_words = words or cjk
        self.live_zh_req_src = text
        self.live_zh_seq += 1
        seq = self.live_zh_seq
        try:
            self._ensure_live_worker()
            try:
                self.live_jobs.get_nowait()
            except queue.Empty:
                pass
            self.live_jobs.put_nowait((seq, src, ctx, base_zh, full_src))
        except Exception as exc:
            self.log.debug('实时翻译排队失败：%s', exc)

    @staticmethod
    def _live_tail(text, max_chars=400, max_words=60):
        '''实时翻译的源文：整句都翻，保证中文从句首稳定长出来。

        以前只取最后 130 字符/25 词：说到第 30 个词时，开头 5 个词被切掉，
        中文开头就换了一种说法——用户看到的是“中文一直在改”。现在 60 词以内
        整句送翻，实测 52 词也只要 1.3 秒，够快；只有超长才截尾保延迟。
        '''

        text = (text or '').strip()
        if len(text) <= max_chars:
            return text
        cut = text[-max_chars:]
        space = cut.find(' ')
        if 0 < space < 20:
            cut = cut[space + 1:]
        words = cut.split()
        if len(words) > max_words:
            cut = ' '.join(words[-max_words:])
        return cut

    def _live_translate_loop(self):
        while not self.closing:
            try:
                item = self.live_jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            seq, src, ctx, base_zh, full_src = item if len(item) >= 5 else (item[0], item[1], item[2], '', item[1])
            if seq != self.live_zh_seq:
                continue
            stream = None
            try:
                stream = self.live_translator.translate_stream(
                    src, ctx, allow_fallback=False,
                    num_predict=getattr(self.live_translator, 'OLLAMA_NUM_PREDICT_LIVE', 48))
                _live_done = True
                _live_last_zh = ''
                for partial, _used in stream:
                    # 4.6.1：整句一进队列就立刻收尾——这时实时行已经垫得够用，
                    # 再占着唯一那把 GPU 锁往下吐，只会让 final 干等（表现就是“说完不马上出译文”）。
                    if self.closing or seq != self.live_zh_seq or self.jobs.qsize() > 0:
                        _live_done = False
                        break
                    zh = (partial or '').strip()
                    if zh:
                        _live_last_zh = zh
                        self._ui(self._apply_live_zh, seq, full_src, _join_zh(base_zh, zh) if base_zh else zh)
                if _live_done and _live_last_zh:
                    self._ui(self._note_live_checkpoint, seq, full_src, _join_zh(base_zh, _live_last_zh) if base_zh else _live_last_zh)
                self.live_fail_streak = 0
            except Exception as exc:
                self.live_fail_streak = getattr(self, 'live_fail_streak', 0) + 1
                # 云端这一阵子不行：先停 20 秒实时行，把队列让给 final 的整句翻译。
                if self.live_fail_streak >= 2:
                    self.live_zh_pause_until = time.time() + 20.0
                    self.live_fail_streak = 0
                self.log.debug('实时行翻译失败：%s', exc)
            finally:
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

    @staticmethod
    def _head_common(a, b):
        n = 0
        for x, y in zip(a, b):
            if x != y:
                break
            n += 1
        return n

    @staticmethod
    def _stable_zh(prev, new):
        '''已经翻好的开头别再闪：新旧译文的公共前缀够长就保留旧前缀，只换尾巴。

        长句每重翻一次，模型措辞都会小幅漂移（“你绝不能像…”变成“别像…”），
        整段中文在屏幕上反复重刷，看着就是“译文一直在变”。
        这里只在公共前缀 ≥4 字且 ≥ 旧译文六成时才冻结旧开头；
        模型整体换了说法（前缀很短）就照新的来，免得把错误冻进去。
        '''

        prev = (prev or '').strip()
        new = (new or '').strip()
        if not prev or not new:
            return new
        if is_placeholder_zh(prev) or len(prev) < 4:
            return new
        n = 0
        for a, b in zip(prev, new):
            if a != b:
                break
            n += 1
        if n >= 4 and n >= int(len(prev) * 0.6):
            return prev[:n] + new[n:]
        return new

    def _apply_live_zh(self, seq, src, zh):
        if self.closing or seq != self.live_zh_seq:
            return
        prev = (self.live_zh or '').strip()
        zh = (zh or '').strip()
        # 模型这次只是把措辞微调了一下、长度几乎没有增加：不值得整行重画。
        # 长句里这种“无意义重绘”是闪烁的主要来源之一。
        if prev and zh and len(zh) <= len(prev) + 2 and self._head_common(prev, zh) >= 2:
            return
        zh = self._stable_zh(prev, zh)
        self.live_zh = zh
        self.live_zh_src = src
        try:
            self.live_zh_label.config(text=self._live_window(zh, 110))
        except Exception:
            pass
        entry = self.live_entry
        if entry is not None and entry.get('gen') == self.generation:
            entry['zh'] = zh
            # 每个 token 都重画整条会让中文“一直在变”；限到每 0.12 秒一次。
            # final 定稿与停止时会强制重画，最后一次不会丢。
            now = time.time()
            if now - getattr(self, 'live_zh_paint_at', 0.0) >= 0.12:
                self.live_zh_paint_at = now
                self._render_zh(entry)

    def _upsert_live_entry(self, text):
        '''说话时就在列表里生成/更新“正在听…”这一条，final 到达后原位定稿。'''

        text = (text or '').strip()
        if not text or self.closing:
            return
        entry = self.live_entry
        if entry is not None and entry.get('gen') != self.generation:
            entry = None
        if entry is None:
            now = time.time()
            # 上一句的实时译文不能拿来给新句子打底：只有和这段文字明显是同一句才复用。
            seed = self.live_zh if (self.live_zh and text_overlap(text, self.live_zh_src) >= 0.5) else '…'
            with self.entry_lock:
                order = self.entry_seq
                self.entry_seq += 1
                entry = {'order': order, 'en': text, 'zh': seed,
                         't0': now, 'wall': now, 'speaker': '',
                         'gen': self.generation, 'live': True, 'zh_lines': 2}
                self.entries.append(entry)
            self.live_entry = entry
            self._append_entry(entry)
            self.log.debug('临时条目 #%d 建立', order)
        else:
            entry['en'] = text
            entry['wall'] = time.time()
            # 只有在真的有实时中文可垫时才动中文行：否则 '…' 原样保留，
            # 每次 partial 只改英文那一行（少一次 delete/insert 与一次贴底）。
            need_zh = (not entry.get('zh') or entry.get('zh') == '…') and bool(self.live_zh)
            if need_zh:
                entry['zh'] = self.live_zh
            # 4.4：partial 只改英文行；中文行仅在种子变化时单独改一行。
            # 以前这里整条 3 行删了重插，长句里每次 partial 都闪一下。
            if need_zh:
                self._render_entry_en(entry, follow=False)
                self._render_zh(entry)
            else:
                self._render_entry_en(entry)

    def _take_live_entry(self, text, speaker):
        '''final 到达：把临时条目定稿，别再多加一行。'''

        entry = self.live_entry
        self.live_entry = None
        self.live_draft = ''
        if entry is None or entry.get('gen') != self.generation:
            return None
        prev = (entry.get('en') or '').strip()
        # final 比临时行短时（少一截尾巴），保留更长的版本。
        if len(prev) > len(text) and text_overlap(prev, text) >= 0.8:
            text = prev
        entry['en'] = text
        entry['live'] = False
        entry['speaker'] = speaker or entry.get('speaker') or ''
        entry['wall'] = time.time()
        return entry

    def _seed_live_zh(self, entry):
        '''final 定稿时先保留这一条自己的实时译文，正式译文流回来后原地覆盖。

        不在这里卡整句相似度（实时译文本来就可能只翻了句尾窗口），但要确认
        这段实时译文确实属于这一句：否则上一句残留的译文会被垫到新句子下面。
        '''

        if not (self.live_zh and self.live_zh_src):
            return False
        # 中文源同样是"字符包含关系"让 text_overlap 恒为 1：上一句残留的译文
        # 会被垫到新句子下面，所以先按汉字长度拦一道。
        ent_cjk = cjk_chars(entry.get('en'))
        if ent_cjk >= 6 and cjk_chars(self.live_zh_src) < ent_cjk * 0.5:
            return False
        if text_overlap(entry.get('en') or '', self.live_zh_src) < 0.5:
            return False
        entry['zh'] = self.live_zh
        return True

    def _live_zh_complete(self, text):
        '''判断实时译文是不是已经把这一整句翻完了。

        两条都要满足：实时翻译的源文和 final 文本几乎一致（说明翻的就是这句，
        不是更早的半句），且中文长度和英文词数大致匹配（说明不是只吐了开头两个字）。
        '''

        zh = (self.live_zh or '').strip()
        if not zh or is_placeholder_zh(zh):
            return False
        # 关键：实时行翻的那段源文必须覆盖 final 的绝大部分。
        # text_overlap 用的是“交集 / 较小集合”，当实时源文只是 final 的前半句时，
        # 它会把 30 词 ⊂ 42 词 判成 100% 重合，于是长句后半段永远没有译文
        # （用户看到的就是“有些句子只翻了一半”）。
        src_words = len((self.live_zh_src or '').split())
        fin_words = len((text or '').split())
        if fin_words and src_words < fin_words * 0.9:
            return False
        # 中文源（中译英）没有空格：split() 恒等于 1，上面那条对中文等于没判。
        # 实测半句源文（15 字）对完整 final（30 字），text_overlap 也会算 100%
        # （字符集合是包含关系），于是"只翻了前半句"的实时译文被当成完整译文
        # 直接定稿，后半句永远不会再翻——用户看到的就是"翻译不完整"。
        src_cjk = cjk_chars(self.live_zh_src)
        fin_cjk = cjk_chars(text)
        if fin_cjk >= 6 and src_cjk < fin_cjk * 0.9:
            return False
        if text_overlap(text, self.live_zh_src) < 0.85:
            return False
        min_len = max(6, int(fin_words * 0.8))
        if fin_cjk >= 6:
            min_len = max(min_len, int(fin_cjk * 0.5))
        if len(zh) < min_len:
            return False
        # 译文被 token 上限/流中断截在半句时，源文覆盖率和长度都能过关，
        # 只有句尾露馅：final 是完整句（句末标点收尾）而译文没有收尾标点，
        # 就不能直接定稿，必须整句重翻（2026-12-13 实测“翻译不完整”）。
        fin = (text or '').rstrip()
        if fin and fin[-1] in '.!?。！？…' and zh[-1] not in '.!?。！？…”’"\')）】':
            return False
        return True

    def _clear_live(self):
        if self.closing:
            return
        if self.live_paint_job is not None:
            try:
                self.root.after_cancel(self.live_paint_job)
            except Exception:
                pass
            self.live_paint_job = None
        self.live_pending = ''
        self.live_zh = ''
        self.live_zh_src = ''
        self.live_zh_req_src = ''
        self.live_zh_seq += 1
        self.live_zh_words = 0
        self.live_ck_en = ''
        self.live_ck_zh = ''
        # 如果列表里那条还没 final，就把它留成“上次未译完”，别再当成临时句复用。
        if self.live_entry is not None:
            entry = self.live_entry
            self.live_entry = None
            if entry.get('live'):
                entry['live'] = False
                entry['zh'] = '（上次未译完）'
                self._render_entry(entry)
        try:
            self.live_en_label.config(text='等待说话…')
            self.live_zh_label.config(text='')
        except Exception:
            pass
        self.live_lines = 0

    def _enqueue_segment(self, seg, from_live=False, seed_zh=''):
        with self.entry_lock:
            order = self.entry_seq
            self.entry_seq += 1
            entry = {'order': order, 'en': seg.text, 'zh': seed_zh or '翻译中…', 't0': float(seg.t_commit), 'wall': time.time(), 'speaker': seg.speaker or '', 'gen': self.generation, 'zh_lines': 2}
            self.entries.append(entry)
        if from_live:
            self._ui(self._clear_live)
        self._ui(self._append_entry, entry)
        job = entry, seg.text, self._context(), float(entry.get('wall') or 0.0)  # 4.7：版本号随 job 走
        push_job(self.jobs, job, self._mark_skipped)
        self._ui(self._set_backlog)

    def _context(self):
        with self.pairs_lock:
            return list(self.pairs[-max(0, self.cfg.context_sentences):])

    def _mark_skipped(self, entry):
        '''翻译线程里只计数；改界面必须回主线程。'''

        self.skipped_jobs += 1
        entry['zh'] = '（积压跳过，未翻译）'
        self._ui(self._apply_skipped, entry)

    def _apply_skipped(self, entry):
        if self.closing:
            return
        self.skip_value.config(text=str(self.skipped_jobs))
        self._render_zh(entry)

    def _bind_follow_scroll(self):
        '''用户自己滚轮/拖条上翻时暂停自动跟随；滚回底部再恢复。'''

        t = self.caption_text
        for seq in ('<MouseWheel>', '<Button-4>', '<Button-5>', '<Prior>', '<Next>', '<Up>', '<Down>', '<Home>', '<End>'):
            try:
                t.bind(seq, self._on_user_scroll, add='+')
            except Exception:
                pass
        try:
            self._caption_scrollbar.bind('<B1-Motion>', self._on_user_scroll, add='+')
            self._caption_scrollbar.bind('<ButtonRelease-1>', self._on_user_scroll, add='+')
        except Exception:
            pass

    def _on_user_scroll(self, _event=None):
        try:
            self.root.after(40, self._sync_follow)
        except Exception:
            pass

    def _sync_follow(self):
        try:
            at_bottom = self.caption_text.yview()[1] >= 0.99
        except Exception:
            at_bottom = True
        self._follow_bottom = at_bottom

    def _should_follow(self):
        '''默认一直跟着最新内容走；只有用户上翻看历史时才不抢视图。'''

        return bool(self._follow_bottom)

    @staticmethod
    def _is_long_entry(entry):
        en = (entry or {}).get('en') or ''
        return len(en) > 110 or len(en.split()) > 22

    ROWS_PER_ENTRY = 3

    def _entry_head(self, entry):
        stamp = time.strftime('%H:%M:%S', time.localtime(entry['wall']))
        return (f'{stamp}' + (' · 正在听…' if entry.get('live') else '')
                + (f' · Speaker {entry["speaker"]}' if entry.get('speaker') else ''))

    @staticmethod
    def _one_line(value):
        '''字幕正文只能是单行：换行会把“每条 4 行”的行号结构冲掉。'''

        return ' '.join((value or '').replace('\r', ' ').replace('\n', ' ').split())

    def _entry_block(self, entry):
        return (self._entry_head(entry) + '\n'
                + self._one_line(entry.get('en')) + '\n'
                + self._one_line(entry.get('zh')) + '\n')

    def _rebuild_list(self):
        '''全量重建：行号与 entries 一一对应，不依赖任何 Tk 标记位置。'''

        text = self.caption_text
        text.configure(state='normal')
        try:
            text.delete('1.0', 'end')
            for index, entry in enumerate(self.entries):
                entry['order'] = index
                base = self.ROWS_PER_ENTRY * index + 1
                text.insert('end', self._entry_block(entry))
                text.tag_add('label', f'{base}.0', f'{base}.0 lineend')
                text.tag_add('english', f'{base + 1}.0', f'{base + 1}.0 lineend')
                text.tag_add('chinese', f'{base + 2}.0', f'{base + 2}.0 lineend')
        finally:
            text.configure(state='disabled')
        if self._should_follow():
            self._see_bottom(self.entries[-1] if self.entries else None)

    def _render_entry(self, entry):
        '''只重画这一条：按“每条固定 3 个逻辑行”的行号定位。

        以前用 Tk 标记划区间，删除后相邻标记会落到同一个点，下一次重画就把
        别人的内容一起删掉（用户看到的是一排时间戳、正文全空）。行号定位下
        每条起止位置只由 order 决定，永远不会互相吞内容。
        '''

        if self.closing or entry.get('gen') != self.generation:
            return
        text = self.caption_text
        rows = self.ROWS_PER_ENTRY
        try:
            order = int(entry.get('order', 0))
            total = len(self.entries)
            # 行数要用 index('end') 减一：文本以换行结尾时，end-1c 会落在倒数第二行，
            # 拿它当行数会让判断在 N 和 N-1 之间来回跳（每次都白白整表重建）。
            lines = int(str(text.index('end')).split('.')[0]) - 1
            if order < 0 or order >= total or self.entries[order] is not entry:
                self._rebuild_list()
                return
            # 每条 3 个逻辑行 + 末尾那行：n 条的文本行号是 3n+1（实测 Tk 的 end-1c 落在第 3n+1 行）。
            full_lines = rows * total + 1
            new_lines = rows * (total - 1) + 1
            if lines not in (full_lines, new_lines):
                self.log.debug('行数 %d 与条目数 %d 不匹配，重建列表', lines, total)
                self._rebuild_list()
                return
            follow = self._should_follow()
            base = rows * order + 1
            text.configure(state='normal')
            if lines == new_lines:
                # 新条目：直接接在上一块的结尾空行后面。
                text.insert('end', self._entry_block(entry))
            else:
                start = f'{base}.0'
                # 只删本条的 rows 行，不删末尾那行空行：删到 'end' 会连最后一条
                # 的收尾空行一起删掉，行数就永远比基准少 1，于是每次都判定“不匹配”
                # 又去整表重建（表现出来就是列表反复闪、滚动条乱跳）。
                end = f'{base + rows}.0'
                text.delete(start, end)
                text.insert(start, self._entry_block(entry))
            text.tag_add('label', f'{base}.0', f'{base}.0 lineend')
            text.tag_add('english', f'{base + 1}.0', f'{base + 1}.0 lineend')
            text.tag_add('chinese', f'{base + 2}.0', f'{base + 2}.0 lineend')
        except tk.TclError:
            self.log.exception('重画字幕条目失败：#%s', entry.get('order'))
        finally:
            try:
                self.caption_text.configure(state='disabled')
            except tk.TclError:
                pass
        if self._should_follow():
            self._see_bottom(entry)

    def _append_entry(self, entry):
        if self.closing or entry.get('gen') != self.generation:
            return
        self._render_entry(entry)

    def _render_entry_en(self, entry, follow=True):
        '''只重画英文那一行（4.4）。

        结构与 _render_zh 完全一致：行号定位下英文行固定是 base+1，
        正文经 _one_line 压成单行，所以只改这一行不动头部/中文行，
        也不改变"每条 3 行 + 收尾空行"的行数结构；行数对不上就退回整条重绘。
        '''

        if self.closing or entry.get('gen') != self.generation:
            return
        text = self.caption_text
        rows = self.ROWS_PER_ENTRY
        try:
            order = int(entry.get('order', 0))
            total = len(self.entries)
            if order < 0 or order >= total or self.entries[order] is not entry:
                self._render_entry(entry)
                return
            lines = int(str(text.index('end')).split('.')[0]) - 1
            if lines not in (rows * total + 1, rows * (total - 1) + 1):
                self._render_entry(entry)
                return
            en_line = rows * order + 2
            text.configure(state='normal')
            text.delete(f'{en_line}.0', f'{en_line}.0 lineend')
            text.insert(f'{en_line}.0', self._one_line(entry.get('en')))
            text.tag_add('english', f'{en_line}.0', f'{en_line}.0 lineend')
        except tk.TclError:
            self.log.exception('重画英文行失败：#%s', entry.get('order'))
        finally:
            try:
                self.caption_text.configure(state='disabled')
            except tk.TclError:
                pass
        if follow and self._should_follow():
            self._see_bottom(entry)

    def _render_zh(self, entry, follow=True):
        '''只重画中文那一行：英文行和头部完全不动。

        以前这里跟 _render_entry 一样整条 3 行删掉再插回来——中文每更新一次，
        整条字幕（连英文行）都闪一下，长句里看着就是“页面一直在闪”。
        行号定位下中文行的位置固定是 base+2，只改这一行就不会动到别的字。
        '''

        if self.closing or entry.get('gen') != self.generation:
            return
        text = self.caption_text
        rows = self.ROWS_PER_ENTRY
        try:
            order = int(entry.get('order', 0))
            total = len(self.entries)
            if order < 0 or order >= total or self.entries[order] is not entry:
                self._render_entry(entry)
                return
            lines = int(str(text.index('end')).split('.')[0]) - 1
            if lines not in (rows * total + 1, rows * (total - 1) + 1):
                self._render_entry(entry)
                return
            zh_line = rows * order + 1 + 2
            text.configure(state='normal')
            text.delete(f'{zh_line}.0', f'{zh_line}.0 lineend')
            text.insert(f'{zh_line}.0', self._one_line(entry.get('zh')))
            text.tag_add('chinese', f'{zh_line}.0', f'{zh_line}.0 lineend')
        except tk.TclError:
            self.log.exception('重画中文行失败：#%s', entry.get('order'))
        finally:
            try:
                self.caption_text.configure(state='disabled')
            except tk.TclError:
                pass
        if follow and self._should_follow():
            self._see_bottom(entry)

    def _refresh_live_head(self, entry):
        # 标签与正文一起由 _render_entry 更新，保留方法兼容旧调用。
        return

    def _display_final(self, text, speaker, now):
        '''整句 final：优先把列表里那条“正在听”的临时条目原地定稿。

        这里可能跑在识别线程里；先把临时条目的英文/中文状态在本地改完，
        再往界面队列里丢渲染，保证 _seed_live_zh 读到的是同一份状态。
        '''

        text = clean_text(text)
        if not text:
            return
        # final 一到就让实时行歇 1.2 秒，把 Ollama 让给整句翻译。
        # 否则实时请求正占着模型，final 得排队，用户感觉“有时快有时慢”。
        self.live_zh_pause_until = time.time() + 1.2
        # 再加上“作废进行中的实时请求”：只设暂停标识挡不住已经发出去的那一次，
        # 它还会跑完 0.4~0.5 秒才轮到 final。seq 加一后实时流会立刻 break + close，
        # Ollama 收到断连就停生成，算力马上交给整句。
        self.live_zh_seq += 1
        live = self.live_entry
        if live is not None and live.get('gen') == self.generation:
            entry = self._take_live_entry(text, speaker)
            if entry is not None:
                entry['t0'] = float(now)
                seeded = self._seed_live_zh(entry)
                if not seeded:
                    entry['zh'] = '翻译中…'
                self._ui(self._clear_live)
                self._ui(self._render_entry_en, entry)
                self._ui(self._render_zh, entry)
                # 实时译文已经把这一整句翻完：直接定稿，不再发第二个请求。
                # 同一句在云端翻两遍（实时一遍、final 一遍）是“等 5~10 秒”的大头：
                # 两个请求在同一条队列里互相排队，第二个还得再等一次首字节。
                if seeded and self._live_zh_complete(text):
                    with self.pairs_lock:
                        self.pairs.append((entry['en'], entry['zh']))
                        self.pairs = self.pairs[-12:]
                    self.log.info('实时译文直接定稿（省一次重翻）：%s', entry['en'][:50])
                    return
                # 5.0 前缀提交：检查点已覆盖整句大半时，final 只翻剩下的尾巴，
                # 检查点译文随 job 带走，worker 流式与定稿时拼在前面；检查点
                # 正好覆盖整句且实时译文已垫上时，连尾巴都不用翻。
                job_text = entry['en']
                job_ctx = self._context()
                job_prefix = ''
                if getattr(self.cfg, 'prefix_commit', True):
                    ck_en = getattr(self, 'live_ck_en', '')
                    ck_zh = getattr(self, 'live_ck_zh', '')
                    ent = entry['en']
                    if ck_en and ck_zh and ent.startswith(ck_en) and self._prefix_boundary(ent, ck_en):
                        suffix = ent[len(ck_en):].strip()
                        if not suffix and seeded and not (
                                ent.rstrip()[-1:] in '.!?。！？…'
                                and (entry.get('zh') or '').rstrip()[-1:]
                                not in '.!?。！？…”’"\')）】'):
                            with self.pairs_lock:
                                self.pairs.append((entry['en'], entry['zh']))
                                self.pairs = self.pairs[-12:]
                            self.log.info('检查点译文覆盖整句，直接定稿：%s', ent[:50])
                            return
                        if suffix:
                            total_units = max(len(ent.split()), cjk_chars(ent))
                            ck_units = max(len(ck_en.split()), cjk_chars(ck_en))
                            if total_units and ck_units >= total_units * 0.4:
                                job_text = suffix
                                job_ctx = job_ctx + [(ck_en, ck_zh)]
                                job_prefix = ck_zh
                if job_prefix:
                    push_job(self.jobs, (entry, job_text, job_ctx, float(entry.get('wall') or 0.0), job_prefix), self._mark_skipped)
                    self.log.info('前缀提交定稿：只翻尾巴 %d 字：%s', len(job_text), entry['en'][:50])
                else:
                    push_job(self.jobs, (entry, entry['en'], self._context(), float(entry.get('wall') or 0.0)), self._mark_skipped)
                self.log.info('临时条目定稿：%s', entry['en'][:60])
                return

        last = None
        with self.entry_lock:
            if self.entries and self.entries[-1].get('gen') == self.generation:
                last = self.entries[-1]
        if last is not None:
            prev = (last.get('en') or '').strip()
            new_norm = ' '.join(text.lower().split())
            prev_norm = ' '.join(prev.lower().split())
            if prev_norm and (new_norm == prev_norm or new_norm in prev_norm):
                return
            if prev_norm and new_norm.startswith(prev_norm):
                # 同一句的续写/修订：换成更长的版本，重新翻一次。
                last['en'] = text
                last['zh'] = '翻译中…'
                last['wall'] = time.time()
                self._ui(self._render_entry_en, last)
                self._ui(self._render_zh, last)
                push_job(self.jobs, (last, text, self._context(), float(last.get('wall') or 0.0)), self._mark_skipped)
                self.log.info('合并同一句 final：%s', text[:60])
                return
            overlap = text_overlap(text, prev)
            if overlap >= 0.6 and time.time() - float(last.get('wall') or 0.0) < 90.0:
                # 同一段音频的另一个版本：覆盖上一条，别再多占一行、也别重复翻译。
                if len(prev) >= len(text):
                    self.log.info('丢弃同句的短版本：%s', text[:50])
                    return
                last['en'] = text
                last['zh'] = '翻译中…'
                last['wall'] = time.time()
                self._ui(self._render_entry_en, last)
                self._ui(self._render_zh, last)
                push_job(self.jobs, (last, text, self._context(), float(last.get('wall') or 0.0)), self._mark_skipped)
                self.log.info('用修订版替换同一条（重合 %.0f%%）：%s', overlap * 100, text[:60])
                return
        # 实时行已经有译文就直接拿来垫上：整句 final 一到，中文不会又从“翻译中…”开始。
        seed = ''
        if self.live_zh and text_overlap(text, self.live_zh_src) >= 0.8:
            seed = self.live_zh
        self._ui(self._clear_live)
        self._enqueue_segment(Segment(text, speaker or '', now), seed_zh=seed)

    def _finalize_pending(self, reason):
        for entry in self.entries:
            if is_placeholder_zh(entry.get('zh')):
                entry['zh'] = reason
                self._render_zh(entry)

    def _translation_worker(self):
        '''外层兜底：单轮里任何未预料异常都不能让翻译线程悄悄死掉。'''

        try:
            self._translation_loop()
        except Exception:
            self.log.exception('翻译线程异常，0.5s 后重启')
            if self.closing:
                return
            time.sleep(0.5)

    def _translation_loop(self):
        while not self.closing:
            try:
                job = self.jobs.get(timeout=0.4)
            except queue.Empty:
                if self.closing:
                    return
                continue
            if job is None:
                return
            batch = [job]
            text = job[1].strip()
            # 4.4/4.7：job 自带入队那一刻的条目版本号。同一句被重新排队（续写/修订）时
            # _display_final 会更新 entry['wall']，旧 job 的译文就不许再写回去。
            # 4.7 修正：版本号必须随 job 走——以前是取到 job 后再读 entry['wall']，
            # 那时读到的已经是新版本号，检查形同虚设，旧 job 后完成照样覆盖新译文。
            stamp = float(job[3]) if len(job) > 3 else float(job[0].get('wall') or 0.0)
            # 5.0：job 第 5 元是检查点译文前缀（前缀提交），流式与定稿时拼回。
            job_prefix = job[4] if len(job) > 4 else ''
            if float(job[0].get('wall') or 0.0) != stamp:
                # 还在排队就已经被新版本取代：模型都不用调，直接丢弃。
                self.log.debug('条目已被新版本取代，丢弃排队中的旧 job：#%s', job[0].get('order'))
                try:
                    self.jobs.task_done()
                except Exception:
                    pass
                continue
            # 队列里躺太久的旧条目直接跳过：积压越滚越大，用户看到的是“整排停在翻译中”。
            age = time.time() - stamp  # 4.7：按入队时刻算排队时长，不用会被修订刷新的 entry['wall']
            if age > JOB_STALE:
                self._mark_skipped(job[0])
                self.log.warning('积压 %.1fs，跳过一条未翻译：%s', age, text[:30])
                try:
                    self.jobs.task_done()
                except Exception:
                    pass
                continue
            started = time.perf_counter()
            stale = False
            # 单条总时限必须比读超时更长：读超时 20 秒时若 18 秒就收尾，云端即便
            # 正常返回也会被自己砍成“翻译超时”。
            deadline = max(JOB_DEADLINE, float(self.cfg.translate_timeout) + 6.0)
            zh = ''
            used = self.cfg.engine
            paint_interval = max(0.05, min(0.18, float(self.cfg.live_refresh_ms) / 1000.0))
            last_paint = 0.0
            try:
                for partial, used in self.translator.translate_stream(text, batch[-1][2]):
                    if float(batch[0][0].get('wall') or 0.0) != stamp:
                        stale = True
                        self.log.debug('条目已被新版本取代，停止写入旧译文：#%s', batch[0][0].get('order'))
                        break
                    zh = (partial or '').strip()
                    if zh:
                        entry = batch[0][0]
                        entry['zh'] = _join_zh(job_prefix, zh) if job_prefix else zh
                        now_paint = time.perf_counter()
                        if now_paint - last_paint >= paint_interval:
                            last_paint = now_paint
                            self._ui(self._render_zh, entry)
                    if time.perf_counter() - started > deadline:
                        # 到点收尾：已经有半成品就用半成品，别让这条永远挂在“翻译中”。
                        raise TimeoutError(f'翻译超过 {deadline:.0f} 秒')
                if not zh:
                    raise RuntimeError('模型未返回译文')
            except Exception as exc:
                if stale:
                    self.log.debug('旧 job 已作废，忽略收尾异常：%s', exc)
                else:
                    self.log.warning('翻译失败：%s', exc)
                words = len((text or '').split())
                # 流式只吐了一两个字就断，那不是译文，是半截；别把“我”“收发”这种
                # 半个词当成结果显示出去。
                truncated = bool(zh) and len(zh) < 6 and words >= 3
                if not zh or truncated:
                    # 云端这一条挂了，但这句其实已经有实时译文：那是真的翻出来的
                    # 中文，不能拿“（网络断开，未译完）”把它盖掉。
                    keep = (batch[0][0].get('zh') or '').strip()
                    if len(keep) >= 6 and not is_placeholder_zh(keep):
                        zh = keep
                        used = 'live-keep'
                    else:
                        zh = ''
                        used = 'error'
                        if isinstance(exc, TimeoutError):
                            zh = '（翻译超时）'
                        elif 'timed out' in str(exc).lower() or 'Timeout' in type(exc).__name__:
                            zh = '（翻译超时）'
                        elif 'Connection' in type(exc).__name__:
                            zh = '（网络断开，未译完）'
                        else:
                            zh = '（翻译失败）'
            if stale:
                for _ in batch:
                    try:
                        self.jobs.task_done()
                    except Exception:
                        break
                continue
            elapsed = time.perf_counter() - started
            # 5.0：把检查点前缀拼回（失败保留分支的 zh 已是拼好的全文，靠 startswith 防重复拼）。
            if job_prefix and zh and not is_placeholder_zh(zh) and not zh.startswith(job_prefix) and not zh.startswith('（'):
                zh = _join_zh(job_prefix, zh)
            zh = clean_translation(zh) or '（模型未返回译文）'
            for index, item in enumerate(batch):
                entry = item[0]
                entry['zh'] = zh if index == 0 else '（已并入上一条）'
                self._ui(self._render_zh, entry)
            if used != 'error' and zh and not is_placeholder_zh(zh):
                first = batch[0][0]
                with self.pairs_lock:
                    self.pairs.append((first['en'], zh))
                    self.pairs = self.pairs[-12:]
            self._ui(self._show_latency, elapsed, batch[0][0]['t0'], used, self.jobs.qsize())
            for _ in batch:
                try:
                    self.jobs.task_done()
                except Exception:
                    break
            # 继续处理队列里的下一条，不要每条都让线程退出再被 _tick_loop 重新拉起；
            # 旧写法会让翻译队列多等约 200ms/条，长句连续来时字幕明显落后。
            continue

    def _show_latency(self, seconds, t0, used, backlog):
        if self.closing:
            return
        self.last_latency = seconds
        self.latency_value.config(text=f'{seconds:.1f} 秒')
        now = elapsed_at(self.clock_offset, self.session_started, time.time())
        self.e2e_value.config(text=f'{max(0.0, now - t0):.1f} 秒')
        self.queue_value.config(text=str(backlog))
        if used == 'ollama-fallback':
            self.set_service_state(self.test_state, '云端失败→本地', False)
        elif used == 'ollama':
            self.set_service_state(self.test_state, '本地已连通', True)
        elif used in ('Groq', 'OpenAI 兼容（自定义）'):
            self.set_service_state(self.test_state, f'{used} 已连通', True)
        self._set_status_line()

    def _set_backlog(self):
        if self.closing:
            return
        self.queue_value.config(text=str(self.jobs.qsize()))

    def scroll_bottom(self):
        try:
            self.follow_button.config(text='↓ 回到底部')
        except Exception:
            pass
        self._follow_bottom = True
        self._see_bottom()

    def change_font(self, delta):
        self._apply_font(self.font_size + delta)

    def _copy_selection(self, _event=None):
        try:
            selected = self.caption_text.get('sel.first', 'sel.last')
        except tk.TclError:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(selected)
        return 'break'

    def copy_all(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(build_txt(self.entries))
        self.set_top_status('已复制到剪贴板')

    def clear(self):
        if not self.entries:
            return
        if self._running() and not messagebox.askyesno('清空', '正在同传，确定清空屏幕上的字幕吗？'):
            return
        self.generation += 1
        self._drain_jobs()
        with self.entry_lock:
            self.entries.clear()
            self.entry_seq = 0
        with self.pairs_lock:
            self.pairs.clear()
        self.live_entry = None
        self.live_draft = ''
        self.chunker = self._make_chunker()
        self.skip_value.config(text='0')
        self.skipped_jobs = 0
        self.live_lines = 0
        self.live_pending = ''
        self.live_zh = ''
        self.live_zh_src = ''
        self.live_zh_req_src = ''
        self.live_zh_seq += 1
        self.live_zh_words = 0
        self.live_ck_en = ''
        self.live_ck_zh = ''
        if self.live_paint_job is not None:
            try:
                self.root.after_cancel(self.live_paint_job)
            except Exception:
                pass
            self.live_paint_job = None
        self.caption_text.configure(state='normal')
        self.caption_text.delete('1.0', 'end')
        self.caption_text.configure(state='disabled')
        self._follow_bottom = True
        self.partial_label.config(text='已清空')

    def export_dialog(self):
        if not self.entries:
            messagebox.showinfo('导出', '还没有字幕内容。')
            return
        path = filedialog.asksaveasfilename(title='导出字幕', defaultextension='.srt', initialdir=str(SESSION_DIR if SESSION_DIR.exists() else Path.home() / 'Desktop'), filetypes=[('SRT 字幕', '*.srt'), ('纯文本', '*.txt'), ('Markdown', '*.md')], initialfile=f'captions_{time.strftime("%Y%m%d_%H%M%S")}.srt')
        if not path:
            return
        try:
            self._write_export(Path(path))
            self.set_top_status(f'已导出：{Path(path).name}')
            if messagebox.askyesno('导出完成', f'已保存到：\n{path}\n\n打开所在文件夹？'):
                os.startfile(str(Path(path).parent))
                return
        except Exception as exc:
            messagebox.showerror('导出失败', str(exc))
            return

    def _write_export(self, path):
        suffix = path.suffix.lower()
        if suffix == '.srt':
            path.write_text(build_srt(self.entries), 'utf-8')
            return
        if suffix == '.md':
            title = f'LiveCaption · {time.strftime("%Y-%m-%d %H:%M")}'
            path.write_text(build_markdown(self.entries, title), 'utf-8-sig')
            return
        path.write_text(build_txt(self.entries), 'utf-8-sig')

    def _auto_export(self):
        try:
            SESSION_DIR.mkdir(parents=True, exist_ok=True)
            base = SESSION_DIR / f'captions_{time.strftime("%Y%m%d_%H%M%S")}'
            self._write_export(base.with_suffix('.srt'))
            self._write_export(base.with_suffix('.txt'))
            self._ui(self.set_top_status, f'已自动保存：{base.name}.srt / .txt')
        except Exception as exc:
            self.log.warning('自动保存失败：%s', exc)
            return

    def _drain_jobs(self):
        while True:
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return

    def _emergency_stop(self):
        '''退出兜底：哪怕 UI 线程卡住，也要先把识别 WebSocket 断开。'''

        with self._shutdown_lock:
            stt = self.stt
            if stt is not None:
                try:
                    stt.stop(hard=True)
                except Exception:
                    pass
                try:
                    stt.join(timeout=2.0)
                except Exception:
                    pass
            captures = self.captures
            if captures is not None:
                try:
                    captures.stop()
                except Exception:
                    pass
                self.captures = None

    def close(self):
        if self.closing:
            return
        self.closing = True
        close_watchdog = threading.Timer(4.0, (lambda: os._exit(0)))
        close_watchdog.daemon = True
        close_watchdog.start()
        self.log.info('退出程序：先断开 AssemblyAI 会话')
        try:
            self.stop()
        except Exception:
            self.log.exception('退出时停止同传失败')
        self._emergency_stop()
        for job in self.duration_job, self.tick_job:
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    continue
        self.duration_job = self.tick_job = None
        if self.ui_job is not None:
            try:
                self.root.after_cancel(self.ui_job)
            except Exception:
                pass
            self.ui_job = None
        self._drain_jobs()
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass
        try:
            if self.entries and self.cfg.auto_export:
                self._auto_export()
            self._persist()
        except Exception:
            self.log.exception('退出保存失败')
        try:
            self.root.destroy()
        except Exception:
            pass
        close_watchdog.cancel()
        logging.shutdown()
        os._exit(0)


def check_endpoint(host, port=443, timeout=3.0):
    try:
        ip = socket.gethostbyname(host)
    except Exception as exc:
        return f'DNS 解析失败（{exc}）'
    started = time.perf_counter()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return f'可达（{ip} · {time.perf_counter() - started:.2f}s）'
    except Exception as exc:
        return f'TCP 不通（{exc}）'

def probe_input(cfg, seconds=1.0):
    '''用程序自己的采集类实测 1 秒，判断是“打不开”还是“打得开但没声音”。'''

    if sd is None:
        return ['sounddevice 缺失，无法测试输入设备']
    logger = logging.getLogger('LiveCaption.probe')
    cap = MicCapture(cfg.input_device, on_bytes=(lambda _b: None), logger=logger)
    try:
        cap.start()
    except Exception as exc:
        return [f'打开失败：{type(exc).__name__}: {exc}', '排查：设备是否被通话软件独占 / 是否被禁用 / 采样率是否被其他程序改掉']
    peak = 0.0
    started = time.time()
    while time.time() - started < seconds:
        peak = max(peak, float(getattr(cap, 'level', 0.0) or 0.0))
        time.sleep(0.05)
    frames = int(getattr(cap, 'frames', 0))
    rate = int(cap.rate)
    channels = int(cap.channels)
    used = getattr(cap, 'used_device_name', '')
    host = getattr(cap, 'used_host', '')
    fallback = bool(getattr(cap, 'fallback_used', False))
    errors = int(getattr(cap, 'errors', 0))
    cap.stop()
    lines = [f'实际设备    : {used} [{host}] @ {rate} Hz / {channels} ch' + ('（选定设备未找到，已回退系统默认）' if fallback else '')]
    lines.append(f'实测 {seconds:.1f}s : 回调帧 {frames} · 峰值 {peak:.3f} · 回调异常 {errors}')
    if frames <= 0:
        lines.append('判定        : 没有任何回调帧 —— 设备被独占、驱动异常或权限被拒')
    elif peak < 0.01:
        lines.append('判定        : 有回调但几乎静音 —— 检查静音键、Windows 隐私权限、麦克风增益（也可能只是当时没说话）')
    else:
        lines.append(f'判定        : 有信号（峰值 {peak:.2f}），采集链路正常')
    return lines

def diagnose_all(cfg=None):
    cfg = cfg or load_config()
    lines = [f'LiveCaption 4.5 诊断  {time.strftime("%Y-%m-%d %H:%M:%S")}', '']
    lines.append(f'Python      : {sys.version.split()[0]}  ({sys.executable})')
    lines.append(f'平台        : {sys.platform}  缩放 {UI_SCALE:.2f}')
    for name, module in ('requests', requests), ('numpy', np), ('sounddevice', sd), ('assemblyai', RealTimeTranscriber), ('pyaudiowpatch', pyaudio_lb):
        lines.append(f'{name:<12}: {"OK" if module is not None else "缺失（pip install %s）" % name}')
    try:
        import tkinter
        tkinter.Tcl()
        tk_version = 'OK'
    except Exception as exc:
        tk_version = f'不可用（{type(exc).__name__}）；需要 python.org 安装包里的 Tcl/Tk'
    lines.append(f'Tk          : {tk_version}')
    try:
        import sv_ttk
        lines.append('sv-ttk      : OK（深色主题走 sv-ttk）')
    except Exception:
        lines.append('sv-ttk      : 未安装（使用内置 clam 深色主题）')
    lines.append('')
    lines.append('— 网络 —')
    lines.append(f'api.assemblyai.com:443 : {check_endpoint("api.assemblyai.com")}')
    if cfg.engine in CLOUD_BASE_URLS or cfg.asr_model == DEEPSEEK_ASR_LABEL:
        lines.append(f'api.deepseek.com:443 : {check_endpoint("api.deepseek.com")}')
    if cfg.engine in CLOUD_BASE_URLS:
        host = CLOUD_BASE_URLS[cfg.engine].split('//', 1)[-1].split('/', 1)[0]
        lines.append(f'{host}:443 : {check_endpoint(host)}')
    lines.append('127.0.0.1:11434        : ' + ('Ollama 运行中' if requests is not None and _ollama_alive() else '未响应'))
    lines.append('')
    lines.append('— 配置 —')
    lines.append(f'引擎        : {cfg.engine}')
    lines.append(f'模型        : {cfg.ollama_model if cfg.engine == "本地 Ollama" else cfg.cloud_model}')
    lines.append(f'识别模型    : {cfg.asr_model}')
    if cfg.asr_model == DEEPSEEK_ASR_LABEL:
        lines.append('DeepSeek ASR: 文件式接口，10 秒分片；≤120 秒 / 8 MiB；非流式')
    lines.append(f'输入源      : {cfg.input_source}' + (f' / {cfg.input_device}' if cfg.input_device else ''))
    lines.append(f'断句模式    : {cfg.segmentation}（超时 {cfg.translate_timeout}s）')
    _st_model = _find_model_file(SMART_TURN_MODEL_FILE)
    lines.append(f'语义断句    : {"开" if getattr(cfg, "smart_turn", True) else "关"} · 模型 {"已找到" if _st_model else "缺失（回退普通断句）"} · onnxruntime {"OK" if importlib.util.find_spec("onnxruntime") is not None else "缺失"}')
    try:
        pause = cfg.pause_seconds / 2.0 if cfg.segmentation == '快速出字' else cfg.pause_seconds
        pause = max(0.8, pause)
    except Exception:
        pause = 3.0
    lines.append(f'出字参数    : 停顿 {pause:.1f}s · 段落 {cfg.min_words}–{cfg.max_words} 词 · 送译≥{cfg.translate_min_words} 词 · 刷新 {cfg.live_refresh_ms}ms')
    lines.append('')
    lines.append('— 音频输入（实测 1 秒） —')
    lines.extend(probe_input(cfg))
    lines.append('')
    lines.append(f'Key 文件    : AssemblyAI {"已保存" if ASR_KEY_FILE.exists() else "未保存"} · DeepSeek {"已保存" if DEEPSEEK_KEY_FILE.exists() else "未保存"} · Groq/自定义 {"已保存" if CLOUD_KEY_FILE.exists() else "未保存"}')
    lines.append(f'配置/日志   : {CONFIG_FILE} · {LOG_DIR}')
    return lines

def _ollama_alive():
    if requests is None:
        return False
    try:
        requests.get('http://127.0.0.1:11434/api/tags', timeout=1.5).raise_for_status()
        return True
    except Exception:
        return False

def missing_briefly():
    missing = []
    for name, module in ('requests', requests), ('numpy', np), ('sounddevice', sd), ('assemblyai', RealTimeTranscriber):
        if module is None:
            missing.append(name)
    if missing:
        return '缺少依赖：' + '、'.join(missing) + '\n请先执行：pip install -r requirements.txt\n（或运行 python LiveCaption.py --setup 自动安装；requirements.txt 与程序放在同一目录）'
    return ''

PACKAGES = ['requests', 'numpy', 'sounddevice', 'assemblyai', 'sv-ttk', 'pyaudiowpatch']

def setup_packages():
    '''换电脑时的第一步：把缺失的包装到当前解释器里。可选的装失败不算错。'''

    required = {'numpy', 'requests', 'assemblyai', 'sounddevice'}
    print(f'解释器：{sys.executable}')
    code = 0
    for pkg in PACKAGES:
        mod = pkg.replace('-', '_')
        if importlib.util.find_spec(mod) is not None:
            print(f'已安装  {pkg}')
            continue
        print(f'安装中  {pkg} …')
        rc = subprocess.call([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', pkg])
        if rc != 0:
            print(f'失败    {pkg}（退出码 {rc}）')
            if pkg in required:
                code = 1
    return code

def main():
    global UI_SCALE
    logger = setup_logging()
    log_optional_deps(logger)
    argv = [a.lower() for a in sys.argv[1:]]
    if '--setup' in argv:
        return setup_packages()
    if '--diagnose' in argv or '-d' in argv:
        # 命令行诊断里 Python 版本串带 ®（U+00AE），GBK 控制台直接编码失败、
        # 整段诊断一个字都打不出来（4.1/4.2 都有这个坑）。这里把输出流切到 UTF-8。
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass
        for line in diagnose_all():
            print(line)
        return 0
    UI_SCALE = enable_dpi_awareness()
    brief = missing_briefly()
    root = tk.Tk()
    root.withdraw()
    if brief:
        if messagebox.askyesno('依赖不全', brief + '\n\n现在自动安装吗？'):
            setup_packages()
            still = missing_briefly()
            if still:
                messagebox.showerror('仍然缺依赖', still)
                return 1
            messagebox.showinfo('依赖已就绪', '依赖装好了，重新启动程序即可生效。')
            return 0
        return 1
    def _launch():
        root.deiconify()
        app = CaptionApp(root)
        root.app_icon_ref = app

    try:
        _launch()
    except Exception:
        logger.exception('界面初始化失败')
        messagebox.showerror('启动失败', '界面初始化失败，详情见日志：\n' + str(LOG_DIR / 'livecaption.log'))
        return 1
    root.mainloop()
    return 0

if __name__ == '__main__':
    sys.exit(main())

