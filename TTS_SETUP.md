# SmartCut 测试版本地配音说明

本说明只适用于桌面测试版 `C:\Users\qifan\Desktop\SmartCut-Test`。正式版目录、8000 端口、正式数据库和正式任务不会被这些脚本修改。

## 当前结构

- SmartCut 测试版：`http://127.0.0.1:18081`
- CosyVoice 3 本地服务：`http://127.0.0.1:18082`
- 模型：`FunAudioLLM/Fun-CosyVoice3-0.5B-2512`
- 官方代码测试版本：`074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc`
- 独立 Python 环境：`runtime_voice\smartcut-cosyvoice`
- 模型目录：`models\cosyvoice\Fun-CosyVoice3-0.5B`
- 克隆音色：`data_test\tts\voices\<voice_id>`
- TTS 日志：`logs_test\tts`
- 配音项目：`output\copywriting\<项目名>_<项目ID>`

CosyVoice 和原有音色同时保留：

- “原有内置音色”包含原来的 5 个本地 Qwen3 音色和 26 个兼容音色。
- “我的克隆音色”使用 CosyVoice 3，参考音频和缓存永久保存在测试版目录。
- Qwen3 与 CosyVoice 为本地模型；Edge 兼容备用音色可能需要网络，但不使用收费 API。

## 启动与停止

日常双击桌面测试版目录中的：

`启动SmartCut测试版.bat`

SmartCut 会自动检查并启动 CosyVoice 服务，模型在服务进程内只加载一次。页面显示 `READY` 后即可使用克隆音色。

停止时双击：

`停止SmartCut测试版.bat`

停止脚本只校验并停止当前测试目录自己的 18081 和 18082 进程，不按端口误杀正式服务。

也可单独检查或启动 TTS：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\check_cosyvoice.ps1
powershell -ExecutionPolicy Bypass -File scripts\start_cosyvoice.ps1
```

## 第一次安装

如果换电脑或清空了独立运行环境，在测试版根目录运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_cosyvoice.ps1
```

脚本会创建独立 venv、检出经过测试的官方 CosyVoice 版本、安装独立依赖并下载模型。下载支持续传；Hugging Face 失败时页面和下载脚本可切换 ModelScope。不会把依赖安装进 SmartCut 正式环境。

## 创建克隆音色

1. 进入“文案生产 → 本地配音”。
2. 点击“克隆新音色”。
3. 上传 2～30 秒、推荐 5～15 秒的 WAV / MP3 / M4A。
4. 准确填写参考音频实际说的原文。
5. 填写名称、标签，并确认拥有该声音的使用或克隆授权。
6. 创建完成后先使用“快速试听”比较效果，再批量生成。

参考音频应只有一个说话人，尽量无音乐、无混响、无削波。系统会保留原始参考文件，并另存模型用的单声道参考 WAV。

## 逐句配音与气口

- 每一行文案生成一个独立 WAV，同时保存 `raw` 和 `processed`。
- 默认保留约 180 ms 的自然收声，再增加 150 ms 句间间隔；不使用极短淡出。
- 句间间隔可以选择 0 / 100 / 150 / 200 / 300 ms 或自定义。
- 完成后生成 `merged.wav`；单独重做一句不会重做其他成功句。
- 文案或参数没变化时会复用已有成功片段。

## 同步混剪

三个文案版本配音完成后，每个分镜文件夹中会生成：

- `voice_V1.wav`
- `voice_V2.wav`
- `voice_V3.wav`
- 对应脚本与 `metadata.json`

混剪生成多条视频时按均衡轮换方式从该分镜的三个配音中取一条，使用次数差不超过 1。同步只复制测试版生成的配音和元数据，不删除用户原视频。

## 常见问题

- 页面显示“加载中”：首次加载通常需要一段时间，查看 `logs_test\tts\service.log`。
- 显存不足：任务会停止并保留已成功片段；关闭其他占显存程序后继续未完成配音。
- 参考音频失败：检查时长、是否静音、是否严重削波，以及参考原文是否准确。
- 原有音色不可用：本地 Qwen 需要原模型环境；Edge 备用音色需要可访问其免费在线服务。
- 服务异常：先运行 `scripts\check_cosyvoice.ps1`，再单独运行 `scripts\start_cosyvoice.ps1`。

配置位于测试版私有的 `tts_config.json`，其中包含本地服务令牌，不要提交或复制到正式版。
