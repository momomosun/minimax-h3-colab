# MiniMax-H3 Google Colab 完整部署手册

本手册记录从零部署 **MiniMax-H3 on Google Colab Pro+**（固定域名 + 远程客户端 + 24/7 自动抢卡自愈看门狗）的全流程与实战避坑总结。

---

## 一、前置要求与显存铁律

### 1. 硬件/账号要求
- **Google Colab Pro+** 账号（需要足够 Compute Units；单账号并发上限为 **1 张高端 GPU**，强行开第 2 张会触发 `HTTP 400 AssignFailure [4]`）。
- **Cloudflare 托管的域名**（用于 Named Tunnel 固定域名，如 `h3.example.com`；若不需要固定域名，可直接用 Notebook 内置的免费 `trycloudflare.com` 临时隧道）。
- **一台常驻开机的 Mac**（可选，如 Mac Mini，用于运行 24/7 看门狗，实现 Colab 掉线自动重连、无需人工值守）。
- **客户端机器**：任意带 Python 3 的 macOS / Linux 机器（`h3_colab.py` 仅用标准库，零依赖）。

### 2. 显存铁律（非常重要）
MiniMax-H3（`ref2va` 竖屏 `768x1344`）推理峰值显存约 **~78 GB**，因此**必须保证可用显存 `>= 75 GB`**：

| Colab GPU 型号 | 右下角状态栏标识 | 实际显存 | 算力消耗（参考） | 能否使用 |
| --- | --- | --- | --- | --- |
| **G4（RTX PRO 6000 Blackwell）** | `G4 High RAM (Python 3)` | **~95 GB** | ~6.7 单元/小时 | **最推荐**（显存最大、最省算力、最稳） |
| **A100 80GB** | `A100 High RAM (Python 3)` | **~79.25 GB** | ~10–13 单元/小时 | **可用**（必须带 `High RAM`！） |
| **H100 80GB** | `H100 High RAM (Python 3)` | **~79.25 GB** | ~18 单元/小时 | **可用**（偏贵） |
| **A100 40GB** | `A100 (Python 3)`（**无** High RAM） | **~39.49 GB** | ~9.6 单元/小时 | **不可用**（必 OOM，需立即踢掉） |
| **L4 / T4** | `L4` / `T4` / `T4 High RAM` | 24 GB / 14.6 GB | 低 | **不可用**（需立即踢掉） |

> **关键踩坑经验**：在 Colab 里，不带 `High RAM` 的 `A100 (Python 3)`（系统内存 83.5 GB）就是 **40GB 阉割版 A100**；勾选了 `High-RAM` 后显示的 `A100 High RAM (Python 3)`（系统内存 167 GB）才是 **80GB A100**。

---

## 二、配置 Cloudflare Named Tunnel（固定域名）

> 如果只想临时试用，可跳过本章，直接看第三章（Notebook 会自动生成 `https://xxxx.trycloudflare.com` 临时地址）。

在任意一台安装了 `cloudflared` 的机器上执行：

```bash
# 1. 安装 cloudflared（macOS）
brew install cloudflared

# 2. 登录 Cloudflare（浏览器授权选择你的域名）
cloudflared tunnel login

# 3. 创建命名隧道
cloudflared tunnel create h3-colab
# 记下输出的 Tunnel UUID，以及生成的凭证文件路径：
# ~/.cloudflared/<TUNNEL_UUID>.json

# 4. 绑定固定子域名 DNS（例如 h3.example.com）
cloudflared tunnel route dns h3-colab h3.example.com

# 5. 生成一个高强度随机 API Token（妥善保存，绝不提交 git）
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

你会得到 3 个值，下一步填入 Google Colab Secrets：
1. `H3_CF_CREDS_JSON`：`~/.cloudflared/<TUNNEL_UUID>.json` 的完整 JSON 文本
2. `H3_API_TOKEN`：第 5 步生成的随机 Token
3. `H3_HOSTNAME`：你的固定域名，如 `h3.example.com`（不含 `https://`）

> **安全提醒**：`~/.cloudflared/<TUNNEL_UUID>.json` 权限设为 `chmod 600`，**永远不要提交到 git 或放到共享目录**。

---

## 三、部署 Google Colab Notebook

1. 登录你的 Colab Pro+ 账号，打开 https://colab.research.google.com。
2. 点击 **File → Upload notebook**，上传本仓库的 `minimax_h3_colab_server.ipynb`。
3. 记下浏览器地址栏里的 Notebook URL（例如 `https://colab.research.google.com/drive/<YOUR_COLAB_NOTEBOOK_ID>`）。
4. 配置 **Colab Secrets**（左侧边栏 **钥匙图标 🔑**）：
   - 添加 `H3_CF_CREDS_JSON`（粘贴隧道凭证 JSON），打开 **Notebook access** 开关
   - 添加 `H3_API_TOKEN`（粘贴你的 Bearer Token），打开 **Notebook access** 开关
   - 添加 `H3_HOSTNAME`（填 `h3.example.com`），打开 **Notebook access** 开关
5. 配置 GPU 运行时：
   - 顶部菜单 **Runtime → Change runtime type**
   - Hardware accelerator 选 **G4**（首选）、**H100** 或 **A100**
   - 务必打开 **High-RAM** 开关，点击 **Save**
6. 运行所有单元格（**Runtime → Run all**，或依次点击 Cell 1–5）：
   - **Cell 1**：检查 GPU 型号、显存（VRAM）、系统内存与磁盘空间。
   - **Cell 2**：可选挂载 Google Drive 备份目录。**如果弹出 Google Drive 授权弹窗，直接点 `No, thanks` 即可**（Cell 2 内有 `try/except`，会安全跳过并设置 `ACTIVE_DRIVE_DIR = None`）。
     > **注意**：千万不要完全跳过不跑 Cell 2，否则未定义 `ACTIVE_DRIVE_DIR` 会导致 Cell 5 的 `/health` 报 HTTP 500。
   - **Cell 3**：安装依赖与 `cloudflared`。
   - **Cell 4**：从 Hugging Face 下载并加载 `MiniMaxAI/MiniMax-H3`（约 124 GB，Colab 机房一般 5–10 分钟；默认 `WORKFLOW = "ref2va"`，可按需改为 `"t2va"` 或 `"fl2va"`）。
   - **Cell 5**：启动本地 FastAPI（`127.0.0.1`）+ `cloudflared` 隧道，输出 `Tunnel URL` 和 `configure` 命令。

---

## 四、客户端配置与 Claude Code 接入

在你需要调用视频生成的机器（如 Mac Studio / 笔记本）上执行：

### 1. 配置客户端（只需一次）

```bash
python3 h3_colab.py configure \
  --url https://h3.example.com \
  --token "<YOUR_H3_API_TOKEN>"
```

配置保存在 `~/.config/minimax-h3-colab.json`（权限 `0600`），并自动请求 `/health` 验通。

### 2. 常用客户端命令

```bash
# 查健康状态、GPU 型号、总显存、已占显存、排队数
python3 h3_colab.py health

# 生成竖屏口播视频（ref2va：参考图 + 参考音色）
python3 h3_colab.py generate \
  --prompt "Picture 1 里的男人坐在 Picture 2 的咖啡馆里对着镜头说话，声音用 Audio 1 的音色，口型同步。他说：<d>[Chinese] 大家好，这是测试台词。</d>。无字幕，无音乐。" \
  --ref-image face.jpg \
  --ref-image bg.jpg \
  --ref-audio voice.mp3 \
  --width 768 --height 1344 --frames 245 \
  --out output.mp4

# 文生音视频（需在 Cell 4 切 WORKFLOW = "t2va"）
python3 h3_colab.py generate \
  --prompt "A cinematic shot of rain falling on a neon street at night, realistic rain sound" \
  --width 864 --height 480 --frames 124 --steps 20 \
  --out output.mp4

# 文生图（MiniMax-H3-Image，固定 6 步直出，支持最高 4K；首次生图自动热切换并复用已加载的 62 GiB Text Encoder）
python3 h3_colab.py generate-image \
  --prompt "An overhead photograph of a minimalist studio desk with warm morning light" \
  --width 1536 --height 2048 \
  --out cover.png

# 多图参考生图 / 编辑（最多 16 张 --ref-image，prompt 中用 <Picture 1> / <Picture 2> 引用）
python3 h3_colab.py generate-image \
  --prompt "Keep the character in <Picture 1>, place them in the cafe from <Picture 2> with soft evening lighting" \
  --ref-image face.jpg \
  --ref-image cafe.jpg \
  --width 1536 --height 2048 \
  --out edited.png

# 若网络抖动导致轮询中断，可按 job_id 断点续查并下载成品（视频 MP4 与图片 PNG/JPG 均支持）
python3 h3_colab.py fetch --job-id <JOB_ID> --out output.mp4

# 主动释放 Colab GPU 运行时（省计算单元）
# 注意：如果已开启 24/7 看门狗，请改用 `ctl/h3_colab_ctl.py stop`（或先 `watchdog_off`），
# 否则直接 shutdown 后看门狗会在 retry_interval_sec 后自动重新抢卡！
python3 h3_colab.py shutdown
```

参数约束：
- **视频（`generate`）**：分辨率自动对齐 32 倍数；帧数自动对齐 `17n + 5`（24fps）。`ref2va` 模式下传了 `--ref-audio` 时必须至少传 1 张 `--ref-image`，帧数区间 `141..345`（约 5–15 秒）。
- **生图（`generate-image` / `image`）**：基于 `MiniMaxAI/MiniMax-H3-Image` 固定 6 步蒸馏架构（无需传 `--steps`），支持最高 16 张 `--ref-image`（prompt 中用 `<Picture 1>` 引用；单张上限 25 MB，且 Cloudflare 免费隧道单请求总大小上限 100 MB，多图请适当压缩）；分辨率自动对齐 32 倍数且总像素 ≤ 20 MP（支持 4K 级预设：`2048x2048`、`1536x2048` 竖屏 3:4、`4096x4096`、`4736x3552` 4:3、`5472x3072` 16:9、`6272x2688` 21:9）。
- **视频/生图自动热切换与磁盘要求**：
  - 两个模型**仅共享**完全一致的 62 GiB Qwen3VL `text_encoder`（`tokenizer` 与 `processor` 体积小、各自独立加载避免预处理配置冲突）；服务端单次只在内存保留一个 Transformer，避免超过 167 GiB 系统内存。
  - **磁盘要求**：仅跑视频需约 134 GiB；若同盘开启生图，首次生图前会先预校验缓存盘可用空间（需 `>= 70 GiB`，合计约 205 GiB）并**在拆掉视频管线之前**预下载约 64 GiB 图像权重（`transformer_diffusers` + `vae_diffusers`，约 2.5–5 分钟），若空间不足或网络中断不会影响正在线的视频服务，也不会删除任何用户作品。
  - 建议将视频任务与生图任务**分批提交**，减少频繁热切换加载 60+ GiB 权重的耗时；`/health` 会返回 `active_mode`（`video` / `image` / `switching` / `error`）、`supports_image`（按缓存与磁盘空间实时判断）、`image_cached` 与 `last_switch_error`。

### 3. 给 Claude Code 的使用说明（可写入项目 `CLAUDE.md`）

```markdown
- MiniMax-H3 远程生成服务已配置在 `~/.config/minimax-h3-colab.json`，通过 `h3_colab.py` 调用：
  - 健康检查：`python3 /path/to/h3_colab.py health`（需确认 `ok: true` 且 `vram_total_gb >= 75`）
  - 生成视频：`python3 /path/to/h3_colab.py generate --prompt ... --ref-image ... --ref-audio ... --width 768 --height 1344 --frames 245 --out out.mp4`
  - 生成/编辑图片：`python3 /path/to/h3_colab.py generate-image --prompt ... [--ref-image ...] --width 1536 --height 2048 --out out.png`
- 如果 `/health` 返回 `530 / 1033`，表示 Colab 正在重启或加载权重，等待几分钟重试即可（若已部署看门狗会自动恢复）。
```

---

## 五、部署 24/7 自动抢卡 & 掉线自愈看门狗（可选，强烈推荐）

Colab Pro+ 运行满 ~24 小时或网络抖动时会断开；重新连接时 Google 又经常临时降级分配 `T4 / L4 / 40GB A100`。

看门狗方案的设计原则：
- **不依赖任何 AI / Claude Code**，纯 Python + Playwright 控制专用本地 Chrome（CDP 仅监听 `127.0.0.1:9222`）。
- **零密钥共享目录**：通过 `/Users/Shared/h3-colab-ctl/` 的 `inbox/ outbox/ done/` 目录队列收发指令，目录里**不存放任何 Token 或 Cloudflare 凭证**。
- **自动热重载**：更新 `/Users/Shared/h3-colab-ctl/scripts/h3_colab_watcher.py` 后，常驻进程会自动 `os.execv` 重载，无需手动重启。

### 1. 在常驻 Mac（如 Mac Mini）初始化共享目录

> **安全前提（重要）**：
> - 看门狗使用专用 Chrome 的本机 CDP 端口（`127.0.0.1:9222`，无鉴权），并且支持脚本 `os.execv` 热重载，因此**常驻 Mac 必须为单人可信主机（不要与其他不可信本地用户共用）**。
> - `scripts/` 与 `state/` 目录及 `h3_colab_watcher.py` 仅对**看门狗运行用户**可写（`750`）：所有 `watchdog_on / watchdog_off / stop` 都通过 `inbox/` 指令由看门狗单写者原子更新 `state/watchdog.json`，避免跨账号权限冲突或代码被篡改。
> - `inbox/ outbox/ done/` 使用专用组 + sticky 位（`1770`），避免使用 macOS 默认包含全员的 `staff` 组或 `777`。
> - `LaunchAgent` 使用 `LimitLoadToSessionType=Aqua`（需要图形会话承载 Chrome 窗口），请确保常驻 Mac 开启自动登录图形界面或保持登录会话，并关闭休眠。

假设常驻 Mac 上运行看门狗的 macOS 账号为 `WATCHER_USER`，远程 SSH 控制账号为 `SSH_USER`（两者可以相同或不同）：

```bash
WATCHER_USER="$(whoami)"
SSH_USER="${WATCHER_USER}"   # 如跨账号控制，改为你的 SSH 登录用户名
CTL_GROUP="h3ctl"

# 1. 创建仅包含 WATCHER_USER 与 SSH_USER 的专用 macOS 组（避免用包含所有本地用户的 staff 组）
sudo dseditgroup -o create "${CTL_GROUP}" 2>/dev/null || true
sudo dseditgroup -o edit -a "${WATCHER_USER}" -t user "${CTL_GROUP}"
sudo dseditgroup -o edit -a "${SSH_USER}" -t user "${CTL_GROUP}"

# 2. 初始化目录权限（state/ 与 scripts/ 仅 WATCHER_USER 可写；inbox/outbox/done 组内可投递 + sticky 位）
sudo mkdir -p /Users/Shared/h3-colab-ctl/{inbox,outbox,done,state,scripts}
sudo chown -R "${WATCHER_USER}:${CTL_GROUP}" /Users/Shared/h3-colab-ctl
sudo chmod 750 /Users/Shared/h3-colab-ctl /Users/Shared/h3-colab-ctl/scripts /Users/Shared/h3-colab-ctl/state
sudo chmod 1770 /Users/Shared/h3-colab-ctl/{inbox,outbox,done}

# 3. 以 WATCHER_USER 复制脚本与配置模板
cp ctl/h3_colab_watcher.py /Users/Shared/h3-colab-ctl/scripts/h3_colab_watcher.py
chmod 750 /Users/Shared/h3-colab-ctl/scripts/h3_colab_watcher.py

cp ctl/config.example.json /Users/Shared/h3-colab-ctl/config.json
chmod 640 /Users/Shared/h3-colab-ctl/config.json

cp ctl/watchdog.example.json /Users/Shared/h3-colab-ctl/state/watchdog.json
chmod 640 /Users/Shared/h3-colab-ctl/state/watchdog.json
```

> **从旧版升级提示**：如果旧版部署把 `watchdog.json` 放在 `/Users/Shared/h3-colab-ctl/watchdog.json`，升级时**不要**执行 `cp ctl/watchdog.example.json ...`（否则会覆盖掉原来的配置并把已暂停的看门狗重新打开）。只需补建 `state/`（`chmod 750`）并执行 `mv /Users/Shared/h3-colab-ctl/watchdog.json /Users/Shared/h3-colab-ctl/state/watchdog.json`（或不手动复制，由新版看门狗首次启动自动迁移旧文件）；即使未建 `state/`，新版看门狗也会自动兼容读取旧路径。

编辑 `/Users/Shared/h3-colab-ctl/config.json`，填入你的实际 Notebook URL 与固定域名（看门狗启动时会校验，若仍是占位符会直接报错退出）：

```json
{
  "colab_url": "https://colab.research.google.com/drive/<YOUR_COLAB_NOTEBOOK_ID>",
  "health_url": "https://h3.example.com/health",
  "cdp_port": 9222
}
```

编辑 `/Users/Shared/h3-colab-ctl/state/watchdog.json`（推荐 `retry_interval_sec: 600` 防止触发 Google 高频重试冷却）：

```json
{
  "enabled": true,
  "prefer_gpus": ["G4", "H100", "A100"],
  "min_vram_gb": 75.0,
  "retry_interval_sec": 600
}
```

### 2. 在登录 Colab 账号的 macOS 用户下运行一键安装

```bash
bash ctl/setup_watcher.sh
```

脚本会自动完成：
1. 创建 `~/.h3-colab-watcher-venv` 并安装 `playwright`。
2. 启动独立 Chrome Profile（`~/.h3-colab-chrome-profile`，不影响日常浏览器），等待你**人工登录一次 Google 账号**并确认打开目标 Notebook（脚本**绝不绕过**任何 Google 登录、2FA 或验证码）。
3. 安装并启动 `~/Library/LaunchAgents/com.h3colab.watcher.plist`（开机自启 + 崩溃自动拉起）。

### 3. 看门狗内置保护机制
- **防抖 + 运行态保护**：必须连续 3 次探活离线才触发离线恢复，且调用 `_trigger_run_all` 前先检查是否有 Cell 正在执行，避免单次网络抖动误中断在线的 Cell 5。
- **0 秒秒踢弱卡**：通过递归遍历 `colab-status-bar` Shadow DOM 读取右下角徽章；一旦发现 `T4`、`L4` 或**不带 `High RAM` 的 `A100 (Python 3)`（40GB 阉割版）**，立刻断开重抢，不浪费 1 秒下载模型。
- **自动勾选 `High-RAM`**：切换运行时类型时自动识别 Colab 新版 `md-switch` 开关并勾选 `High-RAM`。
- **Cell 1 显存二次核验**：对 `A100 High RAM` 在启动 Cell 1–5 后 20 秒自动滚到 Cell 1 底部读输出，确保 VRAM `>= min_vram_gb`。
- **自动点掉 Drive 弹窗**：Cell 2 弹出 Google Drive 授权框时自动点 `No, thanks`，让 Cell 3–5 顺畅执行。
- **防 `repair` 误杀在线服务或下载**：当 `/health` 已在线（含 401 Bearer 可达）或 Cell 4/5 正在运行且无报错时，`start` / `repair` 不会强行重启或打断下载。
- **反卡死轮转**：如果 `Allocating runtime` 卡住超过 6 分钟，自动刷新页面并轮转请求下一个候选 GPU。
- **关闭即静默**：当 `state/watchdog.json` 中 `enabled: false` 时，看门狗不执行任何踢卡、自动 Run all 或抢卡动作。

### 4. 从客户端远程操控看门狗

在客户端配置好 SSH 免密登录（例如 `~/.ssh/config` 中起别名 `macmini`）后，使用 `ctl/h3_colab_ctl.py`：

```bash
# 查看看门狗心跳 + 鉴权后的 /health
python3 ctl/h3_colab_ctl.py heartbeat --ssh macmini

# 查看 Colab 页面实时状态（单元格输出、弹窗、连接状态）
python3 ctl/h3_colab_ctl.py status --ssh macmini

# 查看剩余计算单元与实时显存（截图保存在 outbox/colab-resources.png）
python3 ctl/h3_colab_ctl.py resources --ssh macmini

# 截屏排错（保存在 outbox/colab-screen.png）
python3 ctl/h3_colab_ctl.py screenshot --ssh macmini

# 查看看门狗日志
ssh macmini "tail -n 30 /Users/Shared/h3-colab-ctl/outbox/watchdog.log"

# 暂停/开启 24/7 看门狗
python3 ctl/h3_colab_ctl.py watchdog_off --ssh macmini
python3 ctl/h3_colab_ctl.py watchdog_on --ssh macmini

# 主动停止 Colab 运行时（同时会自动暂停看门狗，防止立刻重拉）
python3 ctl/h3_colab_ctl.py stop --ssh macmini
```

---

## 六、常见问题排查

| 现象 | 原因 | 解决方法 |
| --- | --- | --- |
| `/health` 返回 `HTTP 530` / `error code: 1033` | Colab 离线、正在下载 124GB 模型、或 Cell 5 尚未启动 | 跑 `ctl/h3_colab_ctl.py status` 看 Cell 4 下载进度；下载通常需 5–10 分钟，期间不要重启 |
| `/health` 返回 `HTTP 401 Missing Bearer token` | 服务已在线，但请求未带正确 `Authorization: Bearer ...` | 重新运行 `h3_colab.py configure --url ... --token ...` |
| `/health` 返回 `HTTP 500 NameError: ACTIVE_DRIVE_DIR` | Cell 2 被跳过未执行 | 运行 `ctl/h3_colab_ctl.py fix_cell2_cell5` 热修复（不丢已加载权重） |
| 一直被降级成 `T4 / L4` 或弹 `Failed to assign a backend`（`AssignFailure [4]`） | 刚释放高端卡或短时间高频重试，触发 Google 冷却限流 | 将 `state/watchdog.json` 的 `retry_interval_sec` 设为 `600`（10 分钟）并暂停外部脚本的高频 `repair`，等待冷却结束 |
| 拿到 `A100` 但显存只有 `39.49 GB` | Colab 分配了不带 `High RAM` 的 40GB A100 | 确认 `h3_colab_watcher.py` 已更新到最新版（0 秒自动踢掉 `A100 (Python 3)` 并自动勾选 `High-RAM`） |
| 报错 `need_human_auth` | Google 登录态过期或出现 2FA/验证码 | 在常驻 Mac 的专用 Chrome 窗口里人工完成登录即可恢复 |
| 想开第 2 台并发跑 | 单 Colab Pro+ 账号硬性限制最多 1 张高端 GPU | 需使用第 2 个独立 Colab Pro+ 账号 + 第 2 条 Cloudflare Named Tunnel（如 `h3-2.example.com`） |
