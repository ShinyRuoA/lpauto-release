---
title: Lp Tracker
emoji: 🚗
colorFrom: green
colorTo: gray
sdk: gradio
sdk_version: 6.33.0
python_version: '3.12'
app_file: app.py
pinned: false
---

# LeapAuto Cloud Trajectory Tracker (Hugging Face Spaces / 通用版)

面向「离谱汽车」的私有轻量化动态行车轨迹只读采集与查询服务（**`lp-tracker-hf/`**），原生适配 **Hugging Face Spaces (Gradio Free) + Neon PostgreSQL (Free)**（48 小时超长免外部保活），同时支持 **家庭 NAS / 软路由 / 轻量云 VPS (Docker + 本地 SQLite)** 部署。

> 💡 **官方推荐首选平台**：**魔搭（ModelScope，简称 `MS`）是「离谱汽车」App 推荐配置动态轨迹的首选服务平台**（国内 4G/5G 直连更低延迟且免注册外部云数据库），国内车友推荐优先使用仓库同级的魔搭一键部署目录 👉 **[`../lp-tracker-ms/`](../lp-tracker-ms/)**。

- 📖 **完整零基础图文/多平台部署教程**：**[《云端行车轨迹实现方案与多平台部署指南》](../docs/云端轨迹实现方案与部署指南.md)**
- 🔒 **透明只读承诺**：本目录共 8 个纯 Python/配置脚本（`README.md`、`requirements.txt`、`app.py`、`web_ui.py`、`db.py`、`leap_client.py`、`poller.py`、`service.py`），仅调用官方只读车况查询接口（`signal/info/query`），绝不包含任何远程控车或短信指令，所有数据仅保存在您自己的私有数据库中。

## 环境变量配置（在 HF Space `Settings → Variables and secrets` 或 Docker 环境变量中设置）

| 名称 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `DATABASE_URL` | Secret | 是 | 数据库连接串：HF Space 填 Neon Pooled `postgresql://...`；自建 Docker 推荐本地单文件 `sqlite:////data/tracker.db` |
| `API_SECRET` | Secret | 是 | 自定义强密码（至少 8 位，推荐 16 位以上），同时用于 Fernet 加密云库中的零跑会话与校验 API/管理页访问 |
| `POLL_DRIVING_SEC` | Variable | 否 | 行车态采集间隔（秒），默认 `15` |
| `POLL_STANDBY_SEC` | Variable | 否 | 上电待命/停稳缓冲/App联动预备采集间隔（秒），默认 `30` |
| `POLL_CHARGING_SEC` | Variable | 否 | 通电充电中（`chargeState == 1`）功率切片采集基准间隔（秒），默认 `90`（叠加随机抖动；预约等待与充满未拔枪自动恢复静默休眠） |
| `POLL_PARKED_SEC` | Variable | 否 | 白天（07:00~23:30）停车休眠基准间隔（秒），默认 `90`（叠加 `±15%` 随机抖动） |
| `POLL_NIGHT_PARKED_SEC` | Variable | 否 | 深夜（23:30~07:00）静默休眠基准间隔（秒），默认 `600`（10 分钟，叠加 `±15%` 随机抖动） |
| `POLL_JITTER_RATIO` | Variable | 否 | 停车巡检随机抖动比例，默认 `0.15`（范围 `0.0~0.4`） |
| `PARK_FINISH_SEC` | Variable | 否 | 停车结单阈值（秒），默认 `120` |

## API 接口（供「离谱汽车」App 调用）

> 若 HF Space 为 `Private`（强烈推荐），外部客户端请求时需同时携带：
> - `Authorization: Bearer <HF Read Token>`（HF 私有空间网关放行）
> - `X-Tracker-Secret: <API_SECRET>`（本服务业务密码校验）

- `GET / HEAD /health`：轻量健康检查与保活（不返回任何车辆或用户数据，同时兼容 UptimeRobot `HTTP(s)` 与 `Keyword` 探针）
- `GET /api/status`：采集器运行状态、最近采样时间、已记录行程数与存储占用（脱敏）
- `GET /api/trips?vin=...&limit=50`：查询已归档及进行中的行程摘要列表
- `GET /api/tracks?vin=...&start_ms=...&end_ms=...` 或 `GET /api/tracks?trip_id=...`：查询指定时间段或指定行程的轨迹点数组（支持 `after_ts_ms` 实时追点增量拉取）
- `DELETE /api/trips/{trip_id}`：删除单条行程并级联清理关联轨迹点
- `POST /api/session/import`：导入零跑登录凭据并自动换取新网关会话与路由
- `POST /api/poll/once`：手动触发一次立即采样
- `POST /api/poller/control`：暂停或恢复后台自动采集
- `POST /api/poller/boost`：App 打开或解锁时触发短时预备待命（默认 5 分钟内按 `30s` 巡检）
- `GET /api/charge-ledger?vin=...`：查询指定车辆的充后里程锚点、补能周期档案与电价配置（零坐标落库）
- `POST /api/charge-ledger/sync`：主/副账号多手机双向同步合并充后里程账本与快/慢充分时电价配置
- `POST /api/trips/locations`：回填已逆地理编码的行程起终点中文短地名（供家人手机免高德 Key 直接共享）
- `GET / POST /api/vehicle-profile(/sync)`：按 VIN 加密同步爱车外观配置与电池/油箱/油价参数
- `GET /api/parked-drains?vin=...`：查询长时锁车静置待机与哨兵模式掉电统计记录（零坐标落库）
- `GET /api/health-snapshots?vin=...`：查询按日摘录的四轮胎压与动力电池最低温度历史趋势快照（零坐标落库）

## 快速上传到 Hugging Face Space

- **方式 A（推荐 · 网页拖拽零门槛）**：从官方发布仓 [`stephenwang1011/lpauto-release`](https://github.com/stephenwang1011/lpauto-release) 下载 ZIP 解压后，将本 `lp-tracker-hf/` 目录下的全部 8 个文件直接拖拽上传至你新建的 **Gradio Space** 的 `Files → Upload files` 并提交即可。
- **方式 B（Git 命令行推送）**：请勿提交任何 `.env`、密码或个人车辆凭据，在克隆的 `lp-tracker-hf/` 目录独立推送：

```bash
cd lp-tracker-hf
git init
git remote add hf https://huggingface.co/spaces/<你的HF用户名>/<你的Space名>
git add README.md requirements.txt app.py web_ui.py db.py leap_client.py poller.py service.py
git commit -m "init leapauto tracker"
git push -u hf HEAD:main --force
```
