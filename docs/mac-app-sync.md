# Apple Silicon Mac 复用官方龙湖 App 凭据 + launchd 常驻部署指南

本指南整理了一套**无需开启自动滑块求解（保持 `LONGHU_CAPTCHA=off`）**、在 Apple Silicon Mac（M1/M2/M3/M4）上稳定运行「小程序 + APP」双入口每日自动签到的实践方案。

## 为什么推荐这套方案

在部分账号或网络环境下，直接走网页「手机号 + 验证码」添加账号容易遇到两个问题：

1. **虚拟指纹触发签到滑块与风控降级**：网页登录会由服务端 `app/dxrisk.py` 生成一份新的虚拟 Android 设备指纹。新「(账号, 指纹)」组合首次签到容易返回 `8040012`（需过滑块），而看板「立即签到」按钮本身不弹滑块；反复手动点击重试，很容易进一步降级成 `801810`（活动太火爆了，明日再来试试~）。
2. **多端 App 会话互踢**：网页短信登录拿到的是 App 端登录态。如果同一账号同时在手机或 Mac 官方龙湖 App 上登录/刷新会话，看板里旧的 App token 可能提前被服务端吊销（续期报错 `Not Acceptable`，签到报错 `鉴权失败：token 已失效`）。

**核心思路**：**同时复用 Mac 上官方龙湖 App 的 `token` 与真实设备指纹 `dx_token`**（而不只是单独填指纹）。

- 你先在官方龙湖 App 内手动完成一次签到（如弹滑块亲自拖过一次），让上游信任「账号 + 官方 App 真实指纹」这一组合；
- 再把这套真实 `token` 和 `dx_token` 一并同步到看板；
- 看板每天执行 `token2key → key2token` 滚动续期时通常保持 token 原值不变，与 Mac App 共享同一会话，既不互踢，也能连续多天稳定跑通小程序和 APP 两个入口。

---

## 前置条件

- Apple Silicon Mac（可从 App Store 安装官方 iOS 版龙湖 App：`com.longfor.supera`）
- Python 3.10+（推荐 `uv` 或 `venv`）
- 龙湖账号已在 Mac 官方龙湖 App 中登录

---

## 操作步骤

### 1. 在 Mac 官方龙湖 App 完成一次手动签到

1. 打开 Mac 上的官方龙湖 App 并登录你的主账号。
2. 进入「**会员 → 赚珑珠 → App专享连签赚珑珠 → 去签到**」，完成当天的签到（如首次弹出滑块，亲手拖动通过）。
3. **之后保持登录状态，不要退出或重新登录该账号**（重新登录会刷新 token，导致看板里的旧 token 失效）。

### 2. 给终端开启「完全磁盘访问权限」

macOS 对 `~/Library/Containers/` 做了沙盒保护，未授权直接运行 `tools/read_mac_app.py` 会报 `PermissionError: Operation not permitted`。

1. 打开「**系统设置 → 隐私与安全性 → 完全磁盘访问权限**」。
2. 为你运行命令的终端（例如 Terminal / iTerm2）打开开关。
3. **完全退出并重启终端**使权限生效。

### 3. 启动看板并一键同步真实 `token + dx_token`

先安装依赖并启动本地看板（仅监听本机 `127.0.0.1`，避免无鉴权面板暴露到局域网）：

```bash
cd /path/to/longhu-checkin
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

DATA_DIR=./data TZ=Asia/Shanghai LONGHU_CAPTCHA=off \
  .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

然后另开一个终端窗口，使用 `tools/read_mac_app.py` 一键同步（默认不回显明文 token）：

- **首次导入新账号**：
  ```bash
  .venv/bin/python tools/read_mac_app.py --sync-url http://127.0.0.1:8000
  ```
- **替换已有账号的凭据**（保留原账号 ID 与历史日志，推荐）：
  ```bash
  # 先看账号列表确认 account_id（例如 1）
  curl -s http://127.0.0.1:8000/api/accounts
  .venv/bin/python tools/read_mac_app.py --sync-url http://127.0.0.1:8000 --account-id 1
  ```

同步时服务端会自动校验 token、检查指纹唯一性，并只读核对当天两个入口的签到日历状态：今天已在 App 签过的入口会自动记为「今日已完成」，避免同一天重复打签到接口。

### 4. 配置错峰与随机时间窗口

在看板右上角「设置」（`http://127.0.0.1:8000`）中调整排期：

- **小程序入口**：例如起点 `11:30`，随机浮动 `15` 或 `20` 分钟（窗口 `11:30–11:50`）
- **APP 入口**：建议与小程序窗口**错开且尽量不重叠**（例如起点 `11:55` 或 `12:30`，浮动 `15–20` 分钟）
- **APP 专享签到**：保持 `auto`（双入口叠加成长值）
- **告警推送（强烈建议）**：填入 Bark / 企业微信 / 钉钉机器人地址，偶发失效或风控时第一时间知晓

### 5. 配置 macOS `launchd` 后台常驻（开机自启 + 唤醒错峰补签）

相比手工在终端里挂着 `uvicorn`，用 `launchd` 可以让服务开机自启、异常自动拉起，并且即使窗口时段 Mac 处于睡眠，当天唤醒后调度器也会在 1–5 分钟内自动补签。调度层内置了**三层防并发与唤醒错峰保护**（全进程单飞互斥锁 + 同账号 5 分钟 / 全局 60 秒冷却延后 + 排期去重错峰），避免休眠唤醒瞬间同时并发请求小程序与 APP 两个入口而触发风控。

创建 `~/Library/LaunchAgents/com.longhu.checkin.plist`（将 `/path/to/longhu-checkin` 替换为你的实际仓库路径）：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.longhu.checkin</string>

    <key>ProgramArguments</key>
    <array>
        <string>/path/to/longhu-checkin/.venv/bin/python</string>
        <string>-m</string>
        <string>uvicorn</string>
        <string>app.main:app</string>
        <string>--host</string>
        <string>127.0.0.1</string>
        <string>--port</string>
        <string>8000</string>
    </array>

    <key>WorkingDirectory</key>
    <string>/path/to/longhu-checkin</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>DATA_DIR</key>
        <string>/path/to/longhu-checkin/data</string>
        <key>TZ</key>
        <string>Asia/Shanghai</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
        <key>LONGHU_CAPTCHA</key>
        <string>off</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>

    <key>StandardOutPath</key>
    <string>/path/to/longhu-checkin/data/launchd.stdout.log</string>
    <key>StandardErrorPath</key>
    <string>/path/to/longhu-checkin/data/launchd.stderr.log</string>
</dict>
</plist>
```

校验并启动服务（启动前先停掉第 3 步前台临时运行的 `uvicorn`）：

```bash
plutil -lint ~/Library/LaunchAgents/com.longhu.checkin.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.longhu.checkin.plist

# 查看运行状态
launchctl print gui/$(id -u)/com.longhu.checkin | grep -E 'state =|pid ='
curl -s http://127.0.0.1:8000/api/overview
```

常用维护命令：

```bash
# 停止服务
launchctl bootout gui/$(id -u)/com.longhu.checkin

# 重启服务（改代码后）
launchctl kickstart -k gui/$(id -u)/com.longhu.checkin
```

---

## 注意事项与限制

1. **一机一号原则**：一台 Apple Silicon Mac 的官方龙湖 App 同一时间只对应一个账号。**不要**在多账号之间共用同一份 `dx_token`，也**不要**在同一个 App 里来回切换账号登录（会挤掉前一个账号的会话）。
2. **不要频繁点「立即签到」**：首次同步后可观察次日排期自动执行，避免短时间内反复打签到接口拉低风控分。
3. **偶发再次弹滑块（`8040012` / `801810`）的处理**：不要在看板里换指纹或删号重加，直接打开 Mac 官方龙湖 App 手动签一次（拖过滑块）即可；如果会话因重新登录而变化，再执行一次 `read_mac_app.py --sync-url ... --account-id <ID>` 刷新凭据。
4. **Mac 需当天开机或唤醒**：如果整天未开机，当天不会执行签到；只要当天任意时刻唤醒且联网，调度器会自动补签。
