# nursing-mm-qbank

**护理类题库**工具链（**当前推荐能力**）：对 **已导出的结果 xlsx** 用文本模型批注 **「讲师提醒」**（要点/易错/辨析；**流式 CSV** 断点续跑、**另存新表**；命令行 `xlsx-lecture-tips` 或 `mm-qbank-gui` 选结果表）。VLM 转写、教材向修正、拆题等见下文主流程。

## 安装

```bash
pip install -U pip
pip install -e .
# 需 OpenAI 兼容网关；在 .env 中配置 VLM_* 与 LLM_*（见 .env.example）
```

## 配置

- 项目根目录 **`.env`**：网关与模型名——整页读图 **`VLM_BASE_URL` + `VLM_API_KEY` + `VLM_MODEL`**；拆题/修正/讲课 **`LLM_BASE_URL` + `LLM_API_KEY` + `LLM_MODEL`**（可与 VLM 不同服务）。见 `.env.example`。
- **`configs/default.yaml`**：预处理 `preprocess`、并发、温度、**`web_search`** 等；**模型名已统一放在 `.env`**，不再从 yaml 读取。

## 主流程

1. **`vlm-text`** — 多模态读图，输出每页 `.{page_id}.json`（`题号/类型/内容`）+ `.txt` + `pages.jsonl`  
2. **`vlm-refine`** — 按**题号 + 题目类型**合并「问题」和「解析」（避免单选/多选同号串题），经文本 LLM 填写修正后字段，生成 **`refined_merged.xlsx` + `refined_merged.jsonl`**  
3.（可选）**`llm-compose`** — 读每页 `text_file` 的整段字，再拆为题目数组（JSONL 每行一页）

### 1. 整页转写（VLM）

```bash
mm-qbank vlm-text --in data/inbound/某目录
mm-qbank vlm-text --in data/inbound/某目录 -v
```

默认输出 **`data/out/vlm_text/pages/`**（`structured_file` 在 `pages.jsonl` 中）。

### 2. 合并 + 教材向修正 + 导出 xlsx

```bash
mm-qbank vlm-refine --manifest data/out/vlm_text/pages/pages.jsonl
# 可指定: --out-xlsx  --out-jsonl
```

### 3.（可选）拆题

```bash
mm-qbank llm-compose --manifest data/out/vlm_text/pages/pages.jsonl --out data/out/llm/pages_items.jsonl
```

## 开发

```bash
pip install -e ".[dev]"
python -m pytest test/ -q
```

## 图形界面

### Windows 桌面版（pywebview）

在项目根目录运行 `venv\Scripts\python.exe -m pip install -e ".[web]"` 后双击 `启动新版GUI.bat`，也可运行 `python -m mm_qbank.web_app`。运行 `python -m mm_qbank.web_app --demo` 或单独打开 `docs/gui-prototype.html` 只体验界面，不读取真实账号，不保存桌面配置。

1. 打开齿轮，添加 OpenAI Chat Completions 兼容的提供商。Base URL 填写接口前缀（如 `https://api.example.com/v1`），不要带 `/chat/completions`。远程使用 HTTPS，本机服务可用 `http://localhost:11434/v1` 等地址。
2. 点「获取可用模型」读取该地址下的 `/models`，搜索、勾选并更新列表。也可手工填写模型 ID。列表未声明输入能力时默认仅文本，请根据提供商文档确认图片支持。
3. 文本模型用于拆题和生成讲义，图片模型用于读图。勾选两项可用同一个模型完成全流程。按提供商、模型的列表顺序分别确定各阶段的主备，跳过禁用项。推理档位可映射为服务端的 `reasoning_effort` 值，`off` 表示省略此参数，模型是否自行推理由服务端决定。最大输出填写后随请求发送 `max_tokens`，上下文窗口用于记录和校验，不自动裁剪输入。
4. 保存后下一次任务生效。首次启动沿用原有环境配置，相同地址及密钥会合并。保存的桌面配置独立于 `.env`，由 Windows 当前用户的 DPAPI 加密写入 `%LOCALAPPDATA%\NursingMMQBank\models.dpapi`。长密钥仅显示前 8 位与后 4 位，短密钥会额外遮挡。更换地址时需重新输入密钥。旧版与命令行继续读取各自原有配置。
5. OpenCode Go 优先使用设置中的独立查询密钥，否则使用第一个启用且有启用模型的官方 Go 提供商密钥。显示 5 小时、每周、每月的剩余比例。点击标题栏查看重置时间或手动刷新。正常情况下每 5 分钟、任务结束或保存设置时刷新。仅查询官方 [Go 用量接口](https://opencode.ai/docs/console/go/#usage)，不发送题目或图片。

#### 九页设置中心

从右上角齿轮进入。切换页面不会丢弃草稿，保存时统一校验。恢复全部默认值保留提供商与密钥，模型页可单独撤销本次修改。界面主题和显示偏好在保存后更新。正在运行的任务沿用启动时的模型、处理、限流和输出设置。

| 页面 | 使用要点 |
| --- | --- |
| 通用设置 | 可选森林绿、深色、德古拉、Win11 浅色、Win11 深色、北境夜或跟随系统；卡片直接预览配色，点选后整页即时生效，取消设置会退回原主题。还可记住窗口和目录、启用托盘、设置关闭确认和完成提醒。微信分章默认复制到新目录，确认移动才会移除对应原图。 |
| 账号与额度 | 设置标题栏、独立查询密钥、低额度提醒与刷新频率。自动刷新和任务结束刷新可分别控制。 |
| 模型与提供商 | 支持 OpenAI 兼容接口与 Azure OpenAI v1。连接测试读取模型列表，文本与图片测试需确认且可能消耗额度。图片能力测试使用生成的色块。最近调用状态仅保留在当前程序进程。 |
| 图片预处理 | 选一张本机图片对照原图与效果。修改参数后自动刷新，预览不调用模型。 |
| 图片识别 | 单独选择优先图片模型、设置并发、温度、超时及坏页策略。跳过坏页时会在日志标出不完整的批次。 |
| 题目拆分 | 配置优先文本模型、跨页补充、去重和部分失败处理。 |
| 讲义生成 | 配置优先模型、联网搜索、JSON 修复及 Word 版式。联网取决于上游服务。图片转讲义默认并发 4，独立生成默认 2。教材修正参数只在相应流程生效。 |
| 请求与重试 | 同一次任务的主备模型共享并发上限和 60 秒滚动请求量、Token 额度。0 表示不限制 RPM 或 TPM。请求前预估输入，返回后用服务端 usage 校正，不是账单数据。 |
| 日志与存储 | 选择导出格式、输出目录、命名模板及中间文件保留策略。开启断点保留会保留识别、拆题中间结果。关闭后可分别设置，续跑目录中已有文件不会自动清理。 |

程序从 `configs/default.yaml` 载入参数，个人覆盖值与模型配置一起加密保存，不修改默认文件。点击「查看生效配置」会在 `%LOCALAPPDATA%\\NursingMMQBank\\effective.yaml` 生成当前已保存的参数快照，不含提供商和密钥。不要直接编辑快照。旧版 CLI 可用 `--config` 显式指定此文件读取相应 YAML 参数，例如 `correction-scan` 使用 `refine`。桌面专用行为仍只对新版生效。窗口大小、位置和上次目录单独在本机记录。

默认仅导出 Word。Excel、CSV、TXT 包含题号、类型、问题、解析、要点和讲课内容，不受 Word 栏目显示设置影响。文件命名可用 `{chapter}`、`{date}`、`{time}`、`{batch}`，目录模板不使用 `{chapter}`。不同任务遇到同名输出目录会自动编号。

#### 处理日志

界面默认保留最近 1000 行。可以筛选、复制及导出当前视图。向上滚动会暂停跟随，点击新日志提示可回到末尾。点击有箭头的记录查看技术详情或失败项。默认每次运行会在输出目录写入一份 `处理日志_*.txt`。历史日志默认永久保存，指定保留天数后，新任务会在同一输出位置清理已过期且包含本程序标记的日志。清空界面不会删除磁盘记录。暂停、结束在当前请求完成后生效。

### 原有 Tkinter 版

```bash
mm-qbank-gui
# 或: python -m mm_qbank.gui_app
```

选择**图片文件夹**或**多选图片文件**（多选会复制到临时目录，结束后删除），在窗口**「转写控制」**区域使用 **开始 / 暂停·继续 / 结束** 控制 VLM 整页转写（位于「输出位置」与「进度」之间）；**暂停**与**结束**在相邻两页之间才会生效，当前页正在与模型通信时需等当次完成。输出到 **输入目录下的 `_输出_<时间戳>/`**（v0.2.1 起；此前是项目内的 `data/out/`），窗口内为**日志**与**进度条**；**完成**或**已结束**后会自动打开输出文件夹，也可用「打开输出目录」再打开一次。

### v0.2.0 界面变化

- 处理分支只保留 **教师讲解**；「按文件夹分层分批」**默认开启**
- **不分批**时只处理所选文件夹 **本层**图片，不再递归子目录
- 分批运行时进度显示 **`[批次 i/n]`**，每批开始写一条日志
- 新增 **「一键分章…」**：先选文件夹 → 弹窗粘贴微信聊天记录 → 图片按「图片后面那条章节消息」自动分到 `1\`、`2\`、`内科8\` 等子文件夹；分完自动选中该文件夹，可直接点「开始」
  - 按 `微信图片_<14位时间>_<序号>` 与聊天记录中的 `[图片]` 占位配对，**不需要解密微信数据**
  - 章节消息 = 12 字以内且含数字（`内科8` / `第8章` / `8`）；「好的」「收到」不会误判
  - 只采用**发过图片的人**的消息，群聊里其他人的发言一律忽略；「某某撤回了一条消息」这类提示也整条跳过
  - 文件名对不上但数量一致时按时间顺序兜底；缺图 / 未使用文件会在确认框里列出

## 打包为 Windows 可执行文件（exe）

项目提供 PyInstaller 的整项目打包配置：

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

- 产物：
  - `dist/mm-qbank-gui/` — onedir，可直接拷贝整个文件夹运行
  - `dist/mm-qbank-gui-setup.exe` — **自解压 exe**（默认生成，需本机安装 [7-Zip](https://www.7-zip.org/)：`winget install 7zip.7zip`）；用户双击解压后运行 `mm-qbank-gui\mm-qbank-gui.exe`
- 运行时会从 **exe 同目录**读取 `configs/` 与 `.env`（如需改 key/模型，放一个 `.env` 在 exe 旁边即可）。

## 其他

- 可维护脚本 **`scripts/gen_test_page_images.py`**，生成用于联调的多题+解析风格测试图（输出到 `data/inbound/...`）。
