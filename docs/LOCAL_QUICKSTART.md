# 本地跑起来（最短）

更全的配置说明、环境变量表见仓库根目录 [TECHNICAL_OVERVIEW.md](../TECHNICAL_OVERVIEW.md)（§9、§11）。

---

## 目录

- [macOS / Linux](#macos--linux统一流程)
- [Windows](#windows推荐-conda)
- [使用 SenseVoice 本地转写](#使用-sensevoice-本地转写)
- [必配项小结](#必配项小结)
- [验证安装](#验证安装)
- [故障排错](#故障排错)

---

## macOS / Linux（统一流程）

依赖 **Python 3.8**。推荐 **Miniconda/Anaconda**（macOS、Linux 均可）；也可自建 **venv**，只要 `python` 为 3.8 即可。

### 1. 创建并进入环境（示例：conda）

```bash
conda create -n echopass python=3.8 -y
conda activate echopass
cd /path/to/ECHOPASS   # 换成你的克隆目录
```

若用 venv（Linux 常见）：

```bash
cd /path/to/ECHOPASS
python3.8 -m venv .venv && source .venv/bin/activate
```

### 2. 一键准备环境 + 生成配置模板

在**已激活的 3.8 环境**下执行（只装依赖、从模板复制 `config/prod.yaml`，**不启动服务**）：

```bash
./scripts/first-run.sh
```

### 3. 填写 `config/prod.yaml`

用编辑器打开 `config/prod.yaml`，按使用的功能填写下表。新配置默认用 SenseVoice。启动前先[下载本地权重](#使用-sensevoice-本地转写)。使用火山云端 ASR 时，将 `asr.provider` 改为 `volcengine`。

| 配置路径 | 说明 |
| --- | --- |
| `llm.api_url` | 使用 LLM 功能时填写 OpenAI 兼容 Chat Completions 地址，如 `https://api.xxx/v1/chat/completions` |
| `llm.api_key` | 该 LLM 的 API Key |
| `llm.model` | 模型名，如 `qwen-plus`、`deepseek-chat` |
| `asr.sensevoice.model_dir` | 使用 SenseVoice 时填写本地模型目录 |
| `asr.volc.appid` | 使用火山 ASR 时填写项目 AppID |
| `asr.volc.token` | 使用火山 ASR 时填写 Access Token |

**常用可选**：`asr.volc.api`（`bigmodel` / `common`）、`tts.*`（播报）、`speaker.pg_dsn`（声纹落库）、`kws.enabled: true`（本地「小云小云」唤醒，会多下 KWS 模型）。

填完后**保存**；不需要再设 `ECHOPASS_CONFIG`（仓库根存在 `config/prod.yaml` 时会自动使用）。

### 4. 启动服务

**首次**在本机拉取 CAM++ 等模型需能访问外网：

```bash
FORCE_ONLINE=1 ./scripts/run.sh
```

缓存齐了之后，**日常**直接：

```bash
./scripts/run.sh
```

浏览器打开 **https://127.0.0.1:8765**（默认端口 **8765**；自签证书选「继续访问」）。若未装 `openssl`，脚本可能以 **HTTP** 启动，以终端提示为准。均在仓库根、已激活环境下执行。

---

## Windows（推荐 conda）

本仓库依赖 **Python 3.8**。请用 **「Anaconda Prompt」或已初始化的 PowerShell 里的 conda**。

### 1. 环境

```powershell
conda create -n echopass python=3.8 -y
conda activate echopass
cd C:\path\to\ECHOPASS
```

### 2. 首次安装

```powershell
.\scripts\first-run-windows.ps1
```

会安装依赖、若无 `config\prod.yaml` 则从模板复制。

### 3. 配置

用编辑器打开 `config\prod.yaml`，按上表和所选 ASR 后端配置。使用 SenseVoice 时，先[下载本地权重](#使用-sensevoice-本地转写)。

### 4. 启动

首次拉模型（联网）：

```powershell
$env:FORCE_ONLINE = "1"
.\scripts\run.ps1
```

之后日常：

```powershell
.\scripts\run.ps1
```

浏览器：**https://127.0.0.1:8765**。若本机无 `openssl`，可能为 HTTP，以终端为准。

---

## 使用 SenseVoice 本地转写

在仓库根目录激活项目的 Conda 环境。SenseVoiceSmall 使用现有的 FunASR 1.3.1，在 EchoPass 进程内用 CPU 推理。第一次需要联网获取[官方模型快照](https://modelscope.cn/models/iic/SenseVoiceSmall)。

### 1. 下载权重

```bash
python -c "from modelscope.hub.snapshot_download import snapshot_download; print(snapshot_download('iic/SenseVoiceSmall', revision='master', cache_dir='pretrained'))"
```

模型目录应包含 `model.pt`、`config.yaml` 和快照中的其他文件。默认保存到 `pretrained/iic/SenseVoiceSmall`。若下载到其他位置，在 `config/prod.yaml` 的现有 `asr` 节点更新 `model_dir`。

```yaml
asr:
  provider: sensevoice
  sensevoice:
    model_dir: "./pretrained/iic/SenseVoiceSmall"
    language: "zh"
    use_itn: true
```

相对路径以仓库根目录为基准。`language` 支持 `zh`、`yue`、`en`、`ja`、`ko` 和 `auto`，`use_itn` 控制数字和日期等文本规范化。

### 2. 启动并验证

```bash
./scripts/run.sh
```

Windows 使用 `.\scripts\run.ps1`。首次下载 CAM++ 时按上文开启 `FORCE_ONLINE`。预加载开启时，访问 `https://127.0.0.1:8765/api/health` 应看到 `asr_provider="sensevoice"`、`asr_ready=true`、`asr_streaming=false`、`asr_ws_url=""` 和 `asr_hotwords=false`。如果启动脚本报告 HTTP，使用 `http://127.0.0.1:8765/api/health`。若关闭 `preload_models`，收到第一段有效音频后才加载。加载失败时检查服务日志，修复本地模型目录后重启。

打开网页设置，检查「SenseVoice · 分段转写」。开始录音后说一句并停顿，再说一句后立即停止，检查字幕、尾段和 ZIP 中的录音及转录时间。浏览器按 VAD 配置切段，单段最多 30 秒。每个进程同时推理 1 段，允许 1 段等待。模型未就绪或队列满时返回 503，PCM 无效或超长时返回 400，推理异常时返回 500。失败片段的时间和原因会显示在页面上，对应音频仍保存在会议录音中。

准备好模型后，可断网重启并重复录音检查。若要让纪要、纠错、助手和语音合成也在本地处理，检查各自的服务配置。

### 3. 可选的火山引擎转写

先结束会议，在 `config/prod.yaml` 中设置 `asr.provider: volcengine` 并填好 `asr.volc` 凭据，再重启。`SPEAKER_ASR_PROVIDER` 的优先级高于 YAML。`bigmodel` 且 `asr.volc.streaming: true` 时使用云端流式字幕。`common` 或关闭 streaming 时使用浏览器分段录音。

---

## 必配项小结

- SenseVoice 使用 `asr.sensevoice.model_dir` 指定本地权重目录。选择火山 ASR 时填写 `asr.volc.appid` 和 `asr.volc.token`。
- 使用 LLM 纠错、纪要或助手时，按需填写 `llm.api_url`、`llm.api_key` 和 `llm.model`。若要求会议数据留在本机，也要检查这些功能及 TTS 的服务地址。
- 火山 TTS 可独立配置 `tts.volc.appid` 和 `tts.volc.access_key`，也可沿用现有火山 ASR 凭据。

---

## 验证安装

启动成功后，浏览器访问 `https://127.0.0.1:8765`，快速检查几个关键功能：

1. **健康检查**：访问 `/api/health`，应返回 JSON 包含 `"ok": true, "asr_ready": true`
2. **注册声纹**：设置抽屉 → 「录音注册」，说 3~5 秒话，名字出现在列表中
3. **实时转写**：主界面点「开始录音」，说话后左侧出现转录气泡
4. **生成纪要**：说几句话后，右侧「AI 纪要」点刷新

---

## 故障排错

### 启动阶段

**启动时报 modelscope 导入错误？**

原因：modelscope >= 1.11 用了 Python 3.9+ 语法，3.8 会崩溃。解决：`pip install --force-reinstall --no-deps modelscope==1.10.0`

**启动时卡在预加载很久？**

首次需从 ModelScope 下载模型。确认网络能访问 modelscope.cn，用 `FORCE_ONLINE=1` 启动。

**启动时报火山 ASR 凭据未配置？**

使用火山后端时，在 `config/prod.yaml` 填写 `asr.volc.appid` 和 `asr.volc.token` 后重启。使用本地后端时，核对 `asr.provider` 和 `SPEAKER_ASR_PROVIDER` 的实际取值。

### 运行时问题

**浏览器无法使用麦克风？**

非 localhost 必须 HTTPS。`scripts/run.sh` 会自动生成自签证书，访问时点「高级 → 继续访问」。

**转录结果为空？**

检查 `/api/health` 中 `asr_ready` 状态；确认麦克风权限；确认说的中文；查看终端 ASR 日志。

**纪要一直为空？**

检查 LLM 三件套（api_url / api_key / model）是否可访问。可用 curl 测试连通性。LLM 不可用时会自动回退规则摘要。

**声纹识别不准？**

注册时说 3~5 秒以上；同设备同环境使用；可调低 `speaker.threshold`（默认 0.45）；多人会议可设参与者白名单。

### 其他

**Python 3.8 装 psycopg2 报错？**

Apple Silicon 需要 `brew install libpq` 后设置 PATH。

**能用 Python 3.9+ 吗？**

不建议。依赖版本为 3.8 锁定，高版本需自行解决兼容问题。

---

更全的说明见 [README.md](../README.md)、[TECHNICAL_OVERVIEW.md](../TECHNICAL_OVERVIEW.md)。


## 录音库与升级

录音归档默认写入项目的 `data/recordings`。SQLite 索引与音频文件在同一目录下，迁移时需要一并保留。可用 `ECHOPASS_RECORDINGS_DIR` 指定其他目录。Docker 部署应将 `/app/data` 绑定到宿主持久目录。

录音列表按浏览器保存的访问凭据隔离。同一浏览器重开后可恢复录音。清除站点数据会移除该凭据与未上传的本地分块。若有旧版页面中的录音仍可回听，请先用旧页面下载 ZIP，再刷新页面。新版从第一次「新建录音」起归档。


## 可选说话人识别

新录音默认只转写语音。需要显示姓名时，在「设置 → 说话人识别」注册声纹并确认开启。参与者可选，留空时会匹配全部已注册声纹。声纹模型按需加载，开关调整从下一条新录音起生效。
