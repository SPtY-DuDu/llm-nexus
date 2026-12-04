# 📱 LLM Nexus 手机应用

把网关装进手机：**PWA 控制台 + Termux 一键部署**。不是简单的网页，而是可以添加到桌面、全屏运行、离线可用的应用。

[English README](README.md) · [简体中文](README_CN.md)

---

## 它是什么

在手机上运行 LLM Nexus 后，你会得到一个：

- **📊 实时监控台** — 请求量、错误率、延迟分位数、token 消耗、每把 key 的健康度
- **💬 内置测试聊天** — 直接在手机上发消息验证网关，支持 OpenAPI / Anthropic 协议切换
- **⚙️ 设置面板** — 查看系统信息、限流状态、一键复制网关地址
- **📲 PWA 应用** — 添加到主屏幕后全屏运行，像原生 App 一样，断网也能打开界面

全部手机优先设计：底部导航、大按钮、安全区域适配（刘海屏/手势条）、深色主题。

---

## 一键安装（Termux）

在手机的 Termux 里执行一条命令：

```bash
curl -fsSL https://raw.githubusercontent.com/SPtY-DuDu/llm-nexus/master/mobile/install-termux.sh | bash
```

安装器会自动：
1. 检查并安装 Python、Git
2. 克隆仓库到 `~/llm-nexus`
3. 生成配置文件（提示你填 key）
4. 校验配置
5. 写好启动脚本 `~/llm-nexus/start.sh`
6. 询问是否立即启动

---

## 日常使用

```bash
# 启动网关
bash ~/llm-nexus/start.sh
```

启动后终端会显示：

```
⚡ LLM Nexus 启动中...
   控制台: http://127.0.0.1:8080/dashboard
```

在手机浏览器打开这个地址，然后：

**添加到桌面（变成 App）**
- Chrome：右上角菜单 ⋮ → 「添加到主屏幕」/「安装应用」
- 之后桌面会出现「Nexus」图标，点开全屏运行

**界面三大页**
- 📊 **概览**：实时卡片、上游/密钥健康状态、最近请求
- 💬 **测试**：选模型和协议，直接发消息测网关
- ⚙️ **设置**：系统信息、限流、复制网关地址

---

## 让局域网其他设备也能用

默认 `listen_host` 是 `0.0.0.0`（配置文件里），启动后终端会打印局域网地址，比如：

```
http://192.168.1.23:8080/dashboard
```

同一 WiFi 下的电脑/平板打开这个地址就能连到手机上的网关。电脑上配客户端时：

```python
from openai import OpenAI
client = OpenAI(base_url="http://192.168.1.23:8080/v1", api_key="x")
```

---

## 后台常驻（可选）

想让网关常驻后台，用 Termux 的 wake lock 防止被杀：

```bash
termux-wake-lock          # 防止休眠
nohup bash ~/llm-nexus/start.sh > ~/nexus.log 2>&1 &
```

查看日志：

```bash
tail -f ~/nexus.log
```

停止：

```bash
pkill -f "nexus run"
```

---

## PWA 特性

| 特性 | 说明 |
|---|---|
| 添加到主屏幕 | 全屏运行，无浏览器地址栏 |
| 离线外壳 | 断网时界面仍可打开（数据需联网） |
| 实时刷新 | 每 2 秒自动拉取状态 |
| 自适应布局 | 手机单列、平板/桌面多列 |
| 安全区域 | 适配刘海屏、手势导航条 |
| 移动输入优化 | 回车即发送、大按钮、数字键盘 |

---

## 脱离 Termux？

Termux 里的 Python 是完整环境，能直接跑网关。如果不想装 Termux，也可以：

- **Termux:Widget** — 桌面小组件一键启动/停止
- **Termux:Boot** — 开机自启网关

这两个是 Termux 官方插件，F-Droid 可装。

---

## 故障排查

| 问题 | 解决 |
|---|---|
| 打不开控制台 | 确认 `start.sh` 在运行；检查端口是否被占用 |
| PWA 装不上 | 必须用 HTTP  localhost 或 HTTPS；局域网 IP 的 PWA 安装部分浏览器受限 |
| 数据不刷新 | 看右上角是否显示「离线」，检查网关进程 |
| key 全红 | 去 `config.json` 更新 key，重启网关 |

---

## 技术构成

```
mobile/
  install-termux.sh       Termux 一键安装器
nexus/web/
  index.html              移动优先 PWA 控制台
  manifest.webmanifest    PWA 清单
  sw.js                   Service Worker（离线缓存）
  icon-192.png / icon-512.png  应用图标
```

所有资源由网关内置 HTTP 服务提供（`/dashboard`、`/app/*`），无需额外 Web 服务器。
