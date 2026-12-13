# LiveCaption 5.1 — 更新说明 / Changelog

## 中文

### 本地识别引擎（默认）
- 新增 X-ASR 本地流式识别（sherpa-onnx 驱动，CPU 运行），成为默认识别引擎；AssemblyAI 与 DeepSeek 云端识别保留为可切换备选。
- 双路解码：流式结果只用于实时显示；每段语音结束后用离线模型整段重解码，定稿文本才送去翻译，准确率与显示速度兼顾。
- 确定性后处理：型号拼合（把被拆开的字母/数字型号拼回规范形式）+ 术语替换表，零模型、微秒级。
- 术语表单一数据源：`Data/glossary.json` 同时提供识别热词（偏置力度可调）与事后替换规则；格式示例见 `glossary.example.json`。文件缺失时引擎照常工作，只是没有术语加成。
- 长语音保护：超长连续语音在最安静处切分并有强制时限，不会因为一段话太长而崩溃或丢字。

### 语义断句（Smart Turn）
- 在 VAD 静音切句点增加一层语义判断（Smart Turn v3.2 INT8 ONNX）：判断说话人还没说完时暂缓切句，避免把一句话撕成两条字幕。
- 只延迟、不提前：持有时间有上限，超时照常切句；模型缺失或判断不确定时自动回退到原 VAD 逻辑，绝不更差。
- 设置里可开关（默认开），每次判断都写日志，方便调阈值。

### 翻译
- 本地翻译时机可切换：边出边译（预览，默认）或定稿后译。
- 修复长译文被截断的问题（提高 token 上限 + 句末标点校验，截断的译文不再被当作定稿）。
- 修复一段语音产生多条定稿时重复输出已发句子的 bug，只输出未发出的剩余部分。

### 其他
- 模型文件查找：环境变量 `LIVECAPTION_MODEL_DIR`、程序同级 `Data/models` 或 `models`，不再写死任何本机路径。
- 新增纯函数单元测试 `test_5_1_pure.py`（断句、译文拼接、术语替换、prompt 拼装、导出格式等）。
- 新增 PyInstaller 打包配置 `LiveCaption.spec`（相对路径，克隆后可直接打包）。
- `doctor.py` 增加本地识别模型与 Smart Turn 模型的检查项。

### 需要自备的模型文件（不在仓库内）
- `xasr_stream`、`xasr_offline`：X-ASR 流式/离线模型目录，放进 `models\` 或 `Data\models\`。
- `silero_vad.onnx`：`setup.bat` 会自动下载。
- `smart-turn-v3.2-cpu.onnx`：可选，缺失时语义断句自动关闭。

---

## English

### Local ASR engine (new default)
- X-ASR local streaming recognition (sherpa-onnx, CPU) is now the default engine; AssemblyAI and DeepSeek cloud ASR remain switchable fallbacks.
- Dual-pass decoding: streaming partials are display-only; each finished segment is re-decoded offline and only the final text goes to translation.
- Deterministic post-processing: model-code joining plus a glossary replacement table — no extra model, microsecond cost.
- Single-source glossary: `Data/glossary.json` feeds both ASR hotwords and post-recognition replacements (see `glossary.example.json`). Missing file = engine still works, just without the terminology boost.
- Long-speech protection: very long continuous speech is split at the quietest point with a hard time cap, instead of crashing or losing text.

### Semantic endpointing (Smart Turn)
- A Smart Turn v3.2 INT8 ONNX model now vets VAD silence cuts: if the speaker sounds mid-thought, the cut is briefly held so one sentence is not torn into two captions.
- Delay-only with a hard cap; missing model or uncertain verdict falls back to plain VAD cuts — never worse than before.
- Toggleable in Settings (default on); every decision is logged for threshold tuning.

### Translation
- Local translation timing is switchable: streaming preview (default) or translate-on-final.
- Fixed truncated long translations (higher token cap + terminal-punctuation guard).
- Fixed multi-final segments re-emitting already-shown sentences; only the un-emitted remainder is emitted.

### Misc
- Model lookup via `LIVECAPTION_MODEL_DIR`, `Data/models`, or `models` — no machine-specific paths in code.
- Pure-function unit tests in `test_5_1_pure.py`; PyInstaller config in `LiveCaption.spec` (relative paths).
- `doctor.py` now also checks the local ASR and Smart Turn model files.

### Model files you provide (not in this repo)
- `xasr_stream`, `xasr_offline` — X-ASR streaming/offline model folders, placed in `models\` or `Data\models\`.
- `silero_vad.onnx` — downloaded automatically by `setup.bat`.
- `smart-turn-v3.2-cpu.onnx` — optional; semantic endpointing disables itself without it.
