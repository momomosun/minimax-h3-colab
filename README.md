# MiniMax-H3 Google Colab 部署与 24/7 自动看门狗

在 Google Colab Pro+ 的高显存 GPU（**G4 96GB / H100 80GB / A100 High-RAM 80GB**）上运行原版 BF16 **MiniMaxAI/MiniMax-H3**（`t2va` / `fl2va` / `ref2va` 音视频同步生成）与 **MiniMaxAI/MiniMax-H3-Image**（4K 文生图 / 最多 16 图参考编辑，共享 62 GiB Text Encoder 按需热切换），通过 **Cloudflare Named Tunnel** 暴露为**固定 HTTPS 域名**，并配套一套 **macOS 24/7 纯 Python Playwright 看门狗**实现掉线自愈、自动抢卡、秒踢低配卡（T4 / L4 / 40GB A100）。

> 完整一步步部署手册请看 **[DEPLOY.md](./DEPLOY.md)**。

## 架构总览

```mermaid
flowchart LR
    Client["本机 / Claude Code<br/>h3_colab.py"] -->|"HTTPS + Bearer Token<br/>https://h3.example.com"| CF["Cloudflare Named Tunnel<br/>固定域名"]
    CF -->|"cloudflared (Cell 5)"| Colab["Google Colab Pro+ GPU<br/>G4 96GB / H100 80GB / A100 80GB<br/>FastAPI + MiniMax-H3"]
    Client -.->|"SSH 目录队列 (零密钥)<br/>ctl/h3_colab_ctl.py"| Watcher["常驻 Mac (macOS LaunchAgent)<br/>ctl/h3_colab_watcher.py"]
    Watcher -->|"Playwright CDP 127.0.0.1:9222"| Chrome["专用 Chrome Profile<br/>登录 Colab Pro+ 账号"]
    Chrome --> Colab
```

## 目录结构

| 文件 | 说明 |
| --- | --- |
| `DEPLOY.md` | **完整部署与运维手册**（固定域名、Colab Secrets、客户端、24/7 看门狗、避坑指南） |
| `minimax_h3_colab_server.ipynb` | 上传到 Google Colab 运行的服务器端 Notebook（Cell 1–5） |
| `h3_colab.py` | 本机客户端 CLI（纯 Python 3 标准库，零外部依赖；支持 `configure` / `health` / `generate` / `generate-image` / `fetch` / `shutdown`） |
| `ctl/h3_colab_watcher.py` | 常驻 Mac 上运行的 24/7 看门狗 + 目录队列控制器（自动抢卡、自动点掉 Drive 弹窗、0 秒踢 T4/L4/40GB A100、自动热重载） |
| `ctl/h3_colab_ctl.py` | 远程控制 CLI（通过 SSH 往 `/Users/Shared/h3-colab-ctl/inbox/` 写指令：`heartbeat` / `status` / `resources` / `screenshot` / `sessions` / `test_second_gpu` / `fix_cell2_cell5` / `watchdog_on` / `watchdog_off` / `start` / `stop` / `repair`） |
| `ctl/setup_watcher.sh` | 常驻 Mac 一键安装 venv + Playwright + Chrome 首次登录 + `LaunchAgent` 守护进程 |
| `ctl/config.example.json` | 看门狗基础配置模板（复制为 `/Users/Shared/h3-colab-ctl/config.json`） |
| `ctl/watchdog.example.json` | 24/7 抢卡策略模板（复制为 `/Users/Shared/h3-colab-ctl/state/watchdog.json`） |

## 极速上手（3 步）

1. **配置 Cloudflare 固定隧道与 Colab Secrets**：按 [DEPLOY.md](./DEPLOY.md) 创建 Named Tunnel，并在 Colab 左侧钥匙图标（Secrets）填入 `H3_CF_CREDS_JSON`、`H3_API_TOKEN`、`H3_HOSTNAME`（也可跳过此步直接使用默认 Quick Tunnel 临时域名）。
2. **上传并运行 Notebook**：将 `minimax_h3_colab_server.ipynb` 上传到 Colab，选 **G4 / H100 / A100 + 开启 High-RAM**，运行 Cell 1–5（首次下载权重约 124 GB，耗时 5–10 分钟）。
3. **本机配置并生成**：

```bash
# 配置连接（凭证仅保存在本机 ~/.config/minimax-h3-colab.json，权限 0600，绝不提交 git）
python3 h3_colab.py configure \
  --url https://h3.example.com \
  --token <YOUR_API_TOKEN>

# 检查服务与显存
python3 h3_colab.py health

# 生成竖屏口播视频（ref2va 模式）
python3 h3_colab.py generate \
  --prompt "Picture 1 里的人物在 Picture 2 的场景里对着镜头说话，声音用 Audio 1 的音色，口型同步。他说：<d>[Chinese] 你的台词</d>。无字幕，无音乐。" \
  --ref-image face.jpg \
  --ref-image scene.jpg \
  --ref-audio voice.mp3 \
  --width 768 --height 1344 --frames 245 \
  --out take.mp4

# 生成高清图片 / 参考图改图（MiniMax-H3-Image，6 步直出，首次调用自动按需加载 ~64 GiB 图像权重）
python3 h3_colab.py generate-image \
  --prompt "An overhead studio photo of a minimalist desk setup, warm morning sunlight" \
  --width 1536 --height 2048 \
  --out cover.png

# 多图参考编辑（最多 16 张 --ref-image，prompt 中用 <Picture 1> 引用）
python3 h3_colab.py generate-image \
  --prompt "Keep the person in <Picture 1>, change the background to a cozy Tokyo coffee shop at dusk" \
  --ref-image face.jpg \
  --width 1536 --height 2048 \
  --out edited.png
```

## 安全说明

- 本仓库**不包含任何密钥、Token、Cloudflare 凭证或个人账号信息**。
- 所有敏感信息仅存放于：
  - Google Colab Secrets（`H3_CF_CREDS_JSON`、`H3_API_TOKEN`、`H3_HOSTNAME`）
  - 客户端本机 `~/.config/minimax-h3-colab.json`（权限 `0600`）
- `/Users/Shared/h3-colab-ctl/` 目录队列中**零密钥**（`outbox` 权限 `1770` 且输出强制脱敏 `--token` / `API Token` / `Bearer` / 长串 Token）；看门狗仅做无鉴权可达性探活，不接触任何 Token。
- 常驻 Mac 的 CDP 端口仅绑定 `127.0.0.1:9222`，仅建议在**单人可信主机**上部署看门狗。
