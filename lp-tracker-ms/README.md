---
domain:
- multi-modal
tags:
- leapauto
- docker
- fastapi
license: Apache License 2.0
---

# 离谱汽车 · 通用私有动态轨迹采集服务端（自建服务器 / 家庭 NAS / 容器云全兼容）

面向「离谱汽车」App 的标准轻量化动态行车轨迹只读采集与查询服务（默认监听 `7860` 端口，支持 Docker、Docker Compose、纯 Python 裸跑及各类容器云平台；目录名保留 `lp-tracker-ms` 以兼容历史自动热更新路径）。

> ⚠️ **机房 WAF 避坑提醒**：零跑官方车况网关目前已对阿里云（含**魔搭创空间 ModelScope**、阿里云 ECS）等部分公有云机房出口启用阿里云盾 WAF 拦截（采集报 `HTTP 405 (query)`）。**请勿在魔搭直接部署**；推荐使用**自有非受限云服务器（VPS）、家庭 NAS / 软路由**或 **Hugging Face 等容器云**（受限机房服务器亦可配置 `LEAP_PROXY_URL` 代理出口）。

- 🖥️ **全环境通用部署**：内置官方标准 `python:3.11-slim` 跨架构镜像 `Dockerfile.universal` 与一键 `docker-compose.yml`（同时支持无 Docker 纯 Python `bootstrap.py` 直接启动），兼容任意 Linux 云服务器、飞牛 fnOS、群晖、极空间、OpenWrt 及常开电脑；
- 💾 **数据库自动适配**：有本地持久化磁盘时默认使用单文件 SQLite（`./data/leapauto-tracker.db`，仅需填 `API_SECRET`）；部署在无持久磁盘的免费容器云（Hugging Face / Render / Koyeb / Zeabur 等）时只需配置 `DATABASE_URL=postgresql://...`（如免费 Neon / Supabase）；
- 🔄 **全自动免打扰热更新（v6.3.3+）**：默认每 30 分钟自动巡检 GitHub 官方发布仓（SHA-256 强校验 + 驻车空闲无感热更 + 异常自动回滚）；
- 🔒 **透明只读与强加密隔离**：仅调用零跑官方只读车况查询接口（`signal/info/query`），绝不含任何控车或短信指令；零跑会话经 `API_SECRET` 派生的 Fernet (AES) 强加密落盘，业务接口走独立 `X-Tracker-Secret` 头 + 5 次防爆破锁定。

> 📖 **全平台手把手部署指南**：**[《动态轨迹通用私有部署保姆级指南》](../docs/动态轨迹私有部署保姆级指南.md)**  
> 📘 **完整架构原理与进阶反代配置**：**[《动态行车轨迹实现方案与私有部署指南》](../docs/云端轨迹实现方案与部署指南.md)**

---

## 一、 自有云服务器（VPS）/ 家庭 NAS / 软路由 / 裸机快速启动

### 1. Docker Compose 一键启动（Linux 云服务器 / NAS / 软路由推荐）
```bash
git clone --depth=1 https://github.com/stephenwang1011/lpauto-release.git
cd lpauto-release/lp-tracker-ms
API_SECRET=替换为你自定义的16位强密码 docker compose up -d --build
```
*（飞牛 fnOS / 群晖 / 1Panel / 宝塔用户直接在 Docker Compose 界面选择本目录并设置环境变量 `API_SECRET` 启动即可，SQLite 数据持久保存在 `./data`。）*

### 2. 无 Docker 纯 Python 3.10+ 裸机启动
```bash
pip install -r requirements.txt
API_SECRET=替换为你自定义的16位强密码 python -u bootstrap.py --entry app.py
```

### 3. 网络暴露与填入手机 App 两框
- **公网云服务器（VPS）**：使用 Caddy（`track.example.com { reverse_proxy 127.0.0.1:7860 }`）、Nginx、1Panel、宝塔或 Cloudflare Tunnel 配置 HTTPS 反向代理，在 App 填入 `https://track.example.com` + `API_SECRET`（公网地址强制要求 `https://`）；
- **家庭 NAS / 无公网 IP 服务器**：推荐安装免费 **Tailscale / ZeroTier** 异地组网填 `http://100.x.y.z:7860`（户外 5G 随时可连），或家庭局域网直连填 `http://192.168.x.x:7860`。

---

## 二、 免服务器容器云平台部署（HF / Render / Koyeb / Zeabur + 免费 PG 库）

1. 在 [Neon (`https://neon.tech`)](https://neon.tech) 或 Supabase 免费创建 PostgreSQL，复制 `postgresql://...` 连接串；
2. 将本目录下的 **`Dockerfile.universal` 重命名为 `Dockerfile`**（覆盖原文件），部署至任意支持 Docker 的容器云平台（端口 `7860`；若使用 Hugging Face Spaces，选择 `Docker -> Blank` 并将空间设为 `Public`）；
3. 在平台密文环境变量（Secrets）中配置 `API_SECRET` 与 `DATABASE_URL`；
4. 复制平台分配的 HTTPS 运行域名（如 `https://用户名-lp-tracker.hf.space`）与 `API_SECRET` 填入手机 App 两框即可！

---

## 三、 环境变量参考

| 名称 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `API_SECRET` | **是** | 无 | 至少 8 位（推荐 16 位以上），用于 Fernet 会话加密与 `X-Tracker-Secret` 鉴权 |
| `DATABASE_URL` | 否 | `sqlite:////mnt/workspace/leapauto-tracker.db` | Docker Compose 默认挂载 `./data` 持久化 SQLite；无状态容器云填 `postgresql://...` |
| `LEAP_PROXY_URL` | 否 | 空 | 可选 HTTP/HTTPS 正向代理地址（用于受 WAF 限制的机房借代理出口请求零跑网关） |
| `PORT` | 否 | `7860` | 服务监听端口（Docker Compose 可通过宿主机 `TRACKER_PORT` 调整外部映射端口） |
| `POLL_DRIVING_SEC` | 否 | `15` | 行车态采集间隔（秒） |
| `POLL_STANDBY_SEC` | 否 | `30` | 待命 / 停稳缓冲 / App 联动预备采集间隔（秒） |
| `POLL_PRE_DRIVE_SEC` | 否 | `20` | 解锁/开车门/远程空调预热期的临战快采间隔（秒） |
| `POLL_CHARGING_SEC` | 否 | `90` | 充电中功率切片采集基准间隔（秒，叠加随机抖动） |
| `POLL_PARKED_SEC` | 否 | `90` | 日间（05:00~00:30）停车巡检基准间隔（秒，叠加 ±15% 抖动） |
| `POLL_NIGHT_PARKED_SEC` | 否 | `180` | 凌晨（00:30~05:00）静默休眠基准间隔（秒，叠加 ±15% 抖动） |
| `PARK_FINISH_SEC` | 否 | `1800` | 挂 P 挡未下电停稳确认结单时长（秒，默认 30 分钟；锁车下电或插枪充电则立即结单） |
| `OTA_AUTO_UPDATE` | 否 | `1` | 是否开启每 30 分钟自动对比 GitHub 发布仓并无感热更（设 `0` 可关闭） |
| `OTA_CHECK_INTERVAL_SEC` | 否 | `1800` | 自动巡检 GitHub 最新版本的周期（秒，默认 1800 秒 = 30 分钟） |
| `OTA_GITHUB_REPO` | 否 | `stephenwang1011/lpauto-release` | 自动热更新拉取的公开 GitHub 仓库 |
