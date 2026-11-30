# EchoPass

## 项目功能简介

EchoPass 是一款可自部署的语音会议工作台。在浏览器录制会议或导入已有音频后，可以在同一个录音库里查看转录、回听音频和整理会议资料。

- **录制与导入**。现场录音支持实时波形、暂停和继续。可导入 WAV、MP3、M4A、AAC，查看转写进度、重试失败任务或仅保存音频。
- **语音转写**。配置模板默认使用 SenseVoice 本地分段转写，也可切换到火山引擎云端 ASR。可按需启用 CAM++ 说话人识别、LLM 纠错，以及支持热词的 ASR 后端。
- **转录工作台**。三栏分别显示录音库、转录和会议工具。支持搜索、点击时间戳回听、拖动波形、倍速播放和高亮跟随。可双击段落校订，也可在术语表配置常用写法。校订和术语表保存在当前浏览器，纪要、章节、问答和 ZIP 导出使用服务端转录。
- **会议工具**。支持生成 AI 纪要和章节、查看说话人统计，以及围绕当前录音进行文字或语音问答。可选用「小云小云」唤醒助手并语音播报。录音可导出为包含 WAV、转录和纪要文件的 ZIP。

项目采用 [MIT 许可证](LICENSE)。第三方代码与模型说明见 [NOTICE](NOTICE)。

## 项目代码结构

```text
EchoPass/
├── echopass/
│   ├── app.py                     # FastAPI 入口、HTTP 路由组装、WebSocket 和服务协调
│   ├── config.py                  # YAML 配置与环境变量覆盖
│   ├── engine.py                  # ASR 后端选择、声纹识别、文本纠错与唤醒
│   ├── sensevoice.py              # SenseVoice 本地分段转写
│   ├── volc_*.py                  # 火山引擎 ASR 和双向流式 TTS 客户端
│   ├── campplus_model.py           # CAM++ 网络定义
│   ├── audio_features.py          # 声纹特征提取
│   ├── recordings/
│   │   ├── routes.py              # 录音库、音频回放、会议资料和导出接口
│   │   ├── import_routes.py        # 文件上传、重试与仅保存音频接口
│   │   ├── importer.py            # FFmpeg 解码、后台转写与进度恢复
│   │   └── store.py               # SQLite、音频分块和 WAV 存储
│   ├── meeting/                   # 转录缓冲、纪要与章节
│   ├── agent/                     # LLM 客户端、对话管理与参会人筛选
│   ├── session/                   # 会话生命周期管理
│   ├── transport/                 # WebSocket 广播与事件结构
│   └── static/
│       ├── index.html             # 三栏工作台与浏览器交互入口
│       ├── css/workbench.css       # 工作台布局、响应式样式与主题
│       ├── js/                    # 录音缓存、波形、转录合段与校订、章节、主题
│       └── audio/                 # 唤醒应答音效
├── config/prod.yaml.example       # 部署配置模板
├── scripts/                      # macOS、Linux 和 Windows 的安装与启动脚本
├── start.sh                      # macOS、Linux 启动入口
├── sql/                          # 可选 PostgreSQL 声纹表及迁移
├── data/                        
    ├── audio                     # 默认录音保存路径
│                               
├── Dockerfile                    # 容器构建、运行与健康检查
└── requirements.txt              # Python 运行依赖及版本锁定
```

接口、事件和配置项详见 [技术概览](TECHNICAL_OVERVIEW.md)。

## 部署条件说明

### 运行条件

| 项目 | 条件 |
| --- | --- |
| 服务环境 | 本机运行使用 Python 3.8，按 `requirements.txt` 安装依赖。Docker 镜像自带 Python 3.8、FFmpeg 与 OpenSSL。 |
| 音频导入 | 本机运行时，启动服务的环境需要能执行 `ffmpeg -version`。文件最长 6 小时，默认上限为 256 MiB。可通过 `recordings.upload_max_bytes` 或 `ECHOPASS_RECORDING_UPLOAD_MAX_BYTES` 调整大小限制。 |
| 浏览器录音 | 浏览器需支持 AudioWorklet，并允许访问麦克风。通过非本机地址访问时使用 HTTPS。启动脚本默认使用现有证书，或在可用时调用 OpenSSL 生成自签证书。 |
| 数据存储 | 录音、转录、纪要和对话默认写入可写目录 `data/recordings/`。可用 `recordings.data_dir` 或 `ECHOPASS_RECORDINGS_DIR` 指定位置。已注册声纹默认保存在内存，需要持久化时可配置 PostgreSQL。 |

### 配置服务

从 [配置模板](config/prod.yaml.example) 准备 `config/prod.yaml`。配置优先级为环境变量、YAML、代码默认值。可用 `ECHOPASS_CONFIG` 指定其他配置文件。

| 使用功能 | 需要准备 |
| --- | --- |
| SenseVoice 本地转写 | 下载完整的 SenseVoiceSmall 模型快照，默认放在 `pretrained/iic/SenseVoiceSmall`。模型在服务端使用 CPU 推理。 [模型下载步骤](docs/LOCAL_QUICKSTART.md#使用-sensevoice-本地转写) |
| 火山引擎转写（可选） | 将 `asr.provider` 改为 `volcengine`，填写 `asr.volc.appid` 和 `asr.volc.token`。选择 `bigmodel` 并开启 `asr.volc.streaming` 时使用云端流式转写。 |
| 纪要、章节、问答、LLM 纠错 | 填写 OpenAI 兼容的 `llm.api_url`、`llm.model` 及服务所需的 `llm.api_key`。 |
| 声纹识别、语音唤醒和播报 | 声纹识别依赖 CAM++ 权重，在注册或启用识别时按需加载。唤醒需启用 `kws.enabled` 并准备唤醒模型。播报需配置 `tts` 服务。 |

### 本机启动

在仓库根目录创建并激活 Python 3.8 环境，然后运行安装脚本。脚本会安装依赖，并在缺少本地配置时从模板生成 `config/prod.yaml`。

```bash
conda create -n echopass python=3.8 -y
conda activate echopass
./scripts/first-run.sh
```

准备好所选 ASR 后端后执行 `./start.sh`。首次从模型仓库拉取 CAM++ 或唤醒权重时，可用 `FORCE_ONLINE=1 ./start.sh` 启动。在 Windows 的 PowerShell 中，安装与启动脚本分别为 `.\scripts\first-run-windows.ps1` 和 `.\scripts\run.ps1`。 [分平台安装步骤](docs/LOCAL_QUICKSTART.md)

按终端提示打开工作台，默认地址为 `https://127.0.0.1:8765`。可通过页面「设置 → 服务状态」或 `/api/health` 查看转写服务是否就绪。

### Docker 部署

先准备 `config/prod.yaml`。使用默认的 SenseVoice 时，将模型快照放到宿主机的 `.docker_data/pretrained/iic/SenseVoiceSmall`。

```bash
mkdir -p .docker_data/{data,cache,pretrained}
docker build -t echopass .
docker run -d --name echopass -p 8765:8765 \
  -v "$PWD/config/prod.yaml:/app/config/prod.yaml:ro" \
  -v "$PWD/.docker_data/data:/app/data" \
  -v "$PWD/.docker_data/cache:/app/.cache" \
  -v "$PWD/.docker_data/pretrained:/app/pretrained" \
  echopass
```

上述挂载会保留录音数据和模型文件。通过反向代理提供服务时，需转发 WebSocket，并将代理的请求体上限设为至少与应用上传上限相同。
