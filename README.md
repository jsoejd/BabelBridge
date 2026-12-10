# BabelBridge

**Be peaceful.**

> **中文简介**：实时双语同传字幕（英 → 中），为 Windows 上的会议和通话打造。捕获麦克风与系统声音，实时转写英语语音，再用**本地大模型**（腾讯混元 Hy-MT，经 Ollama 运行）逐句翻译，以悬浮双语字幕呈现——本地引擎下，会议文本不出本机。为母语中文、英文听力跟不上语速的人而做：一台 4GB 显存的普通笔记本就能跑，每句译文延迟约 0.2 秒。
>
> **快速上手**：装好 Python 3.11+，运行 `setup.bat` 一键部署（自动建虚拟环境、装依赖、下 VAD 模型、按显卡拉取翻译模型），再在设置里填入你自己的 AssemblyAI 密钥即可开始。详细部署指南见 [SETUP.md](SETUP.md)。

Real-time bilingual (EN → ZH) live captioning for meetings and calls on Windows — built for a 4 GB-VRAM laptop. Named after the Babel fish: put it on, and language stops being the stressful part of the meeting.

**Who it is for:** native Chinese speakers who need English — for work meetings, study, or following English-language content in real time. If you understand Chinese natively but English speech moves too fast to follow comfortably, this is for you.

BabelBridge (the app itself is LiveCaption) captures microphone and system audio, streams speech to AssemblyAI for real-time English transcription, and translates sentence-by-sentence with a **local** LLM (Tencent Hunyuan MT via Ollama) or a cloud engine (DeepSeek / Groq / any OpenAI-compatible endpoint). Captions appear as floating bilingual subtitles with ~0.2 s translation latency per sentence on local hardware.

## Why I built it

For native Chinese speakers who have English needs. Cross-language meetings, calls, lectures and videos are hard to follow in real time — and tiring. BabelBridge is a personal simultaneous-interpretation assistant: it listens, transcribes English speech, and shows the Chinese translation as live bilingual captions, sentence by sentence.

The goal is simple convenience: follow a foreign-language conversation without pausing it, without a human interpreter, and — with the local engine — without sending your meeting audio's text to the cloud. It is tuned for everyday and business/technical vocabulary, runs on modest hardware, and is free to use with your own API keys.

## Highlights

- **Local VAD endpointing** — Silero VAD (via sherpa-onnx) force-endpoints a sentence ~0.4 s after speech ends instead of waiting for cloud-side timeouts
- **Prefix-commit streaming translation** — completed live translations become checkpoints; only the new tail is re-translated, cutting latency and cost
- **Spectral-gate denoising** on the microphone path (numpy)
- **Engine-flexible** — local Ollama models or DeepSeek / Groq / OpenAI-compatible cloud endpoints, with automatic fallback
- **Runs on modest hardware** — designed for an RTX 3050 Ti Laptop (4 GB VRAM) + a ~1.8B local translation model
- Single-file Python application (~5,300 lines), packaged with PyInstaller as a double-click Windows exe

## Quick start

**One-click (Windows):** install Python 3.11+, then run `setup.bat` — it creates a virtualenv, installs dependencies, downloads the Silero VAD model, detects your GPU, and pulls the right translation model for it.

Then launch the app, paste your AssemblyAI key in Settings, and start captioning. Anything broken? Run `python doctor.py` — it checks Python, dependencies, GPU, Ollama, models and keys, and tells you in plain language what to fix.

Full deployment guide — engine/ASR options, model download links, key placement, hardware notes, troubleshooting: **[SETUP.md](SETUP.md)**

## Third-party components & licenses

| Component | Use | License |
|---|---|---|
| Silero VAD model (`silero_vad.onnx`) | Voice activity detection, via sherpa-onnx | MIT (Silero) / Apache-2.0 (sherpa-onnx) — model file is **not** included in this repo; download it from the sherpa-onnx releases |
| AssemblyAI Python SDK | Real-time speech recognition API client | Apache-2.0 |
| httpx / requests / numpy / sounddevice / PyAudioWPatch | HTTP, audio DSP and capture | MIT / Apache-2.0 / BSD |
| Hunyuan MT (Hy-MT) models | Local translation, served by Ollama | Run locally by the user; not redistributed here |

This project's own code is released under the MIT License (see `LICENSE`).

## Roadmap

- Evaluate Grok API models as a cloud translation/recognition engine alongside the current local and DeepSeek/Groq options
- Public demo video and an English UI pass

## Status

Current version: **5.0** (see `CHANGELOG_5.0.md`). Actively used and maintained by the author.

**Be peaceful. Enjoy it.**
