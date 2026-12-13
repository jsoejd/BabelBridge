# BabelBridge

**Be peaceful.**

> **中文简介**：实时双语同传字幕（英 → 中），为 Windows 上的通话、讲座和视频打造。捕获麦克风与系统声音，实时转写英语语音，再用**本地大模型**（腾讯混元 Hy-MT，经 Ollama 运行）逐句翻译，以悬浮双语字幕呈现。5.1 起识别默认也走本地（X-ASR），本地引擎下语音和文本都不出本机。为母语中文、英文听力跟不上语速的人而做：一台 4GB 显存的普通笔记本就能跑。
>
> **快速上手**：装好 Python 3.11+，运行 `setup.bat` 一键部署（自动建虚拟环境、装依赖、下 VAD 模型、按显卡拉取翻译模型），把本地识别模型放进 `models\` 即可开始；云端识别（AssemblyAI）为可选备选。详细部署指南见 [SETUP.md](SETUP.md)。

Real-time bilingual (EN → ZH) live captioning for calls, lectures and videos on Windows — built for a 4 GB-VRAM laptop. Named after the Babel fish: put it on, and language stops being the stressful part of the conversation.

**Who it is for:** native Chinese speakers who need English — for study, calls, or following English-language content in real time. If you understand Chinese natively but English speech moves too fast to follow comfortably, this is for you.

BabelBridge (the app itself is LiveCaption) captures microphone and system audio, transcribes English speech in real time — locally with X-ASR by default since 5.1, or via AssemblyAI / DeepSeek cloud ASR — and translates sentence-by-sentence with a **local** LLM (Tencent Hunyuan MT via Ollama) or a cloud engine (DeepSeek / Groq / any OpenAI-compatible endpoint). Captions appear as floating bilingual subtitles.

## Why I built it

For native Chinese speakers who have English needs. Cross-language calls, lectures and videos are hard to follow in real time — and tiring. BabelBridge is a personal simultaneous-interpretation assistant: it listens, transcribes English speech, and shows the Chinese translation as live bilingual captions, sentence by sentence.

The goal is simple convenience: follow a foreign-language conversation without pausing it, without a human interpreter, and — with the local engines — without sending your audio or its text to the cloud. It is free to use with your own API keys where cloud services are involved.

## Highlights (5.1)

- **Local streaming ASR (X-ASR via sherpa-onnx)** — dual-pass: streaming partials for display, an offline re-decode of each finished segment feeds translation; deterministic post-processing (model-code joining, glossary replacements) and hotword biasing from a single `glossary.json` (see `glossary.example.json`)
- **Smart Turn semantic endpointing** — a small ONNX model vetoes sentence cuts that land mid-thought (delay-only, capped, toggleable, fully logged); falls back to plain VAD cuts when the model is absent
- **Local VAD endpointing** — Silero VAD (via sherpa-onnx) ends a sentence shortly after speech stops instead of waiting for cloud-side timeouts
- **Prefix-commit streaming translation** — completed live translations become checkpoints; only the new tail is re-translated, cutting latency and cost
- **Spectral-gate denoising** on the microphone path (numpy)
- **Engine-flexible** — local Ollama models or DeepSeek / Groq / OpenAI-compatible cloud endpoints, with automatic fallback; AssemblyAI / DeepSeek ASR remain switchable fallbacks
- **Runs on modest hardware** — designed for a 4 GB-VRAM laptop GPU + a ~1.8B local translation model
- Single-file Python application (~7,000 lines), packageable with PyInstaller (`LiveCaption.spec`) as a double-click Windows exe; pure-function tests in `test_5_1_pure.py`

## Quick start

**One-click (Windows):** install Python 3.11+, then run `setup.bat` — it creates a virtualenv, installs dependencies, downloads the Silero VAD model, detects your GPU, and pulls the right translation model for it.

Then place the local ASR model folders (`xasr_stream`, `xasr_offline`) in `models\` (see SETUP.md), launch the app, and start captioning. Prefer cloud recognition? Paste your own AssemblyAI key in Settings instead. Anything broken? Run `python doctor.py` — it checks Python, dependencies, GPU, Ollama, models and keys, and tells you in plain language what to fix.

Full deployment guide — engine/ASR options, model placement, key placement, hardware notes, troubleshooting: **[SETUP.md](SETUP.md)**

## Third-party components & licenses

| Component | Use | License |
|---|---|---|
| X-ASR models (`xasr_stream`, `xasr_offline`) | Local streaming + offline speech recognition, via sherpa-onnx | Model files are **not** included in this repo; obtain them separately and place them in `models\` |
| Smart Turn model (`smart-turn-v3.2-cpu.onnx`) | Semantic endpointing, via onnxruntime | Model file is **not** included in this repo; optional |
| Silero VAD model (`silero_vad.onnx`) | Voice activity detection, via sherpa-onnx | MIT (Silero) / Apache-2.0 (sherpa-onnx) — model file is **not** included in this repo; `setup.bat` downloads it from the sherpa-onnx releases |
| AssemblyAI Python SDK | Optional cloud speech recognition API client | Apache-2.0 |
| httpx / requests / numpy / sounddevice / PyAudioWPatch | HTTP, audio DSP and capture | MIT / Apache-2.0 / BSD |
| Hunyuan MT (Hy-MT) models | Local translation, served by Ollama | Run locally by the user; not redistributed here |

This project's own code is released under the MIT License (see `LICENSE`).

## Roadmap

- Evaluate Grok API models as a cloud translation/recognition engine alongside the current local and DeepSeek/Groq options
- Public demo video and an English UI pass

## Status

Current version: **5.1** (see `CHANGELOG_5.1.md`; previous release notes in `CHANGELOG_5.0.md`). Actively used and maintained by the author.

**Be peaceful. Enjoy it.**
