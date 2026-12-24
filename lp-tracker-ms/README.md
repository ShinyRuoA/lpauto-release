---
domain:
- multi-modal
tags:
- leapauto
- docker
- fastapi
license: Apache License 2.0
---

# 离谱汽车 · 私有云端轨迹服务（魔搭创空间一键部署版 `lp-tracker-ms`）

面向「离谱汽车」App 的国内极速免魔法动态行车轨迹只读采集与查询服务。**魔搭（ModelScope，简称 `MS`）是「离谱汽车」App 官方推荐配置动态轨迹的首选服务平台**，本目录专为 **魔搭创空间（ModelScope Studios · Docker 免费 CPU）** 定制：

- ⚡ **国内直连极速响应**：阿里云国内机房，手机蜂窝 4G/5G 直连仅几十毫秒，彻底告别海外域名高延迟；
- 💾 **免外部数据库（开箱即用）**：默认自动挂载魔搭运行时持久化目录 `/mnt/workspace/leapauto-tracker.db`（SQLite WAL 模式），**只需填 1 个 `API_SECRET` 环境变量即可运行**；
- 🔒 **透明只读与强加密隔离**：仅调用零跑官方只读车况查询接口（`signal/info/query`），绝不含任何控车或短信指令；零跑会话经 `API_SECRET` 派生的 Fernet (AES) 强加密落盘，业务接口走独立 `X-Tracker-Secret` 头 + 5 次防爆破锁定，即使创空间设为公开也无法被外人读取任何数据。

> 📖 **零基础小白图文级专项手册（强烈推荐）**：**[《魔搭创空间 + UptimeRobot 保姆级部署配置指南 (Markdown)》](../docs/魔搭创空间与UptimeRobot保姆级部署配置指南.md)** ｜ **[点击下载 Word (.docx) 版](../docs/魔搭创空间与UptimeRobot保姆级部署配置指南.docx)**  
> 📘 完整技术原理与家庭 NAS / VPS Docker 部署参考：**[《动态行车轨迹实现方案与私有部署指南》](../docs/云端轨迹实现方案与部署指南.md)**

---

## 一、 魔搭创空间 5 分钟一键部署步骤

### 前置准备（一次性）
登录 [魔搭社区 https://www.modelscope.cn](https://www.modelscope.cn)，在「个人中心」完成**阿里云账号绑定与实名认证**（魔搭官方规定 Docker 创空间仅向实名用户免费开放，全程 0 费用、无需绑信用卡；**注意云资源只选免费的 `CPU 基础档（2vCPU · 8GB/16GB）`，切勿选付费机型**）。

### 方式 A：魔搭「快速创建并部署」一键上传（最简单，推荐）
本目录已内置符合魔搭最新 Schema 的官方 `ms_deploy.json`（自动锁定 `docker` 模式、免费 `platform/2v-cpu-16g-mem` 算力与 `7860` 端口）及阿里云镜像加速 `Dockerfile`：
1. 打开魔搭 **[快速创建并部署页面](https://www.modelscope.cn/studios/create?template=quick)**（或在「创建创空间 → 编程式创空间」顶部切换至「**快速创建并部署**」）；
2. 填写基础信息：
   - **创空间英文名**：如 `lp-tracker`
   - **可见性**：推荐选 **体验公开、代码仓库不可见（`protected`）** 或 **公开**（这样别人看不到你的仓库文件列表，同时能获得免登录墙的 `.ms.show` 域名供 App 和 UptimeRobot 使用；所有业务接口均由您的 `API_SECRET` 强加密保护）
3. 将本地解压后的 **`lp-tracker-ms`** 文件夹上传并确认创建（注：尚未配密码前首次自动启动若暂显「运行错误」属正常保护，配好下一步密码重启即变绿灯）；
4. 进入创空间 **「设置 → 密文变量（Secrets）」**（⚠️ 务必填在**密文变量 Secrets**，切勿填进公开可读的明文变量 Variables），新增 **1 个必填项**：
   | 变量名 | 示例值 | 说明 |
   | --- | --- | --- |
   | `API_SECRET` | 自定义 16 位以上强密码（字母+数字） | **唯一必填项**！用于加密零跑会话与 App 接口鉴权 |
5. 点击设置页的 **「重启创空间 / 上线」**，等待约 1~3 分钟状态变为 **运行中（Running）**。

### 方式 B：手动新建创空间上传（适配魔搭 2026 新版三步部署向导）/ Git 推送
1. 打开 [创建创空间](https://www.modelscope.cn/studios/create)，填写英文名（如 `lp-tracker`），可见性选 **体验公开、代码仓库不可见** 或 **公开**；
2. 在「空间文件 → 添加文件 → 上传文件」中，点进 `lp-tracker-ms` 文件夹内部，将里面的全部 14 个部署文件（`Dockerfile`、`ms_deploy.json`、`README.md`、`requirements.txt`、`tracker-version.json`、`bootstrap.py`、`ota_updater.py`、`app.py`、`web_ui.py`、`guide.html`、`db.py`、`leap_client.py`、`poller.py`、`service.py`）选中上传至**创空间根目录**（⚠️ 确保创空间根目录直接能看到 `Dockerfile` 与 `app.py`，不要把外层 `lp-tracker-ms` 文件夹套进去！）；
3. **关键避坑**：点击 **「下一步：部署设置」** 时，务必将 **「应用部署框架 / SDK 类型」** 从默认的 `Gradio` / `Static` 手动切换为 **`Docker`**（云资源选免费 **`CPU` 基础档**；切勿选 `Gradio` 或 `Static`，否则确认页会报 *“部署入口文件缺失：识别到当前配置的启动文件与选择的框架不匹配”*）；
4. 在「密文管理 / 设置 → 密文变量（Secrets）」中添加 `API_SECRET`（勿填明文变量），点击 **确认并部署 / 重启创空间**。

---

## 二、 获取直连域名并填入「离谱汽车」App

创空间状态变为 **运行中** 后：
1. 点击创空间展示区右上角的 **「独立窗口打开」** 图标，复制浏览器地址栏中的 **`.ms.show` 直连域名**（形如 `https://xxxx-lp-tracker.ms.show`，哪怕复制时带了 `?studio_token=...` 参数也没关系，App 会自动清洗干净；**注意不要填 `modelscope.cn/studios/...` 网页壳地址**）；
2. 打开手机「离谱汽车」App → **设置 → 动态轨迹服务配置**，填写仅有的两个输入框：
   - **魔搭 / 自建服务地址 (HTTPS)**：粘贴 `https://xxxx-lp-tracker.ms.show`
   - **管理密码 (API_SECRET)**：填入第 1 步设置的 `API_SECRET`
3. 点击 **「保存测试」** 显示连接成功后，点击 **「同步凭据」** 即可开始 24 小时自动采集！

---

## 三、 配置免费 UptimeRobot 5 分钟防休眠保活（必配）

魔搭免费 CPU 创空间空闲约 15~60 分钟无外部访问会自动休眠，配置一个免费的 UptimeRobot 即可 24 小时常驻在线：

1. 注册并登录 [https://uptimerobot.com](https://uptimerobot.com)（`$0 Free` 免费计划，无需绑卡）；
2. 进入左侧 `Monitoring` → 点击右上角 **`+ New`**：
   - **顶部类型下拉框**（默认显示 `HTTP / website monitoring`）：点开切换为第 2 项 **`Keyword monitoring`**（⚠️ 必选 `Keyword`，魔搭边缘网关默认拦截 `HEAD` 请求返回 `403`，选 `Keyword` 会强制发送 `GET` 请求并返回 `200 OK`）
   - **`URL to monitor`**：`https://xxxx-lp-tracker.ms.show/health`（换成你的 `.ms.show` 域名 + `/health`）
   - **`Keyword to look for`**：`leapauto-tracker`
   - **右侧下拉框（极易选反！）**：点开将默认的 `exists` 改为 **`Start incident when keyword does not exist`**（找不到该词时才报警）
   - **`Monitor interval`**：**`5m`**（每 5 分钟）
3. 点击 **`Create monitor`**，状态变为绿色 **`Up`** 即可 24 小时稳定录轨迹与夜间分时充电功率切片。

---

## 四、 可选环境变量参考

| 名称 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `API_SECRET` | **是** | 无 | 至少 8 位（推荐 16 位以上），用于 Fernet 会话加密与 `X-Tracker-Secret` 鉴权 |
| `DATABASE_URL` | 否 | `sqlite:////mnt/workspace/leapauto-tracker.db` | 默认自动使用魔搭持久盘 SQLite；亦可自定义外部 `postgresql://...` |
| `POLL_DRIVING_SEC` | 否 | `15` | 行车态采集间隔（秒） |
| `POLL_STANDBY_SEC` | 否 | `30` | 待命 / 停稳缓冲 / App 联动预备采集间隔（秒） |
| `POLL_PRE_DRIVE_SEC` | 否 | `20` | 解锁/开车门/远程空调预热期的临战快采间隔（秒） |
| `POLL_CHARGING_SEC` | 否 | `90` | 充电中功率切片采集基准间隔（秒，叠加随机抖动） |
| `POLL_PARKED_SEC` | 否 | `90` | 日间（05:00~00:30）停车巡检基准间隔（秒，叠加 ±15% 抖动） |
| `POLL_NIGHT_PARKED_SEC` | 否 | `180` | 凌晨（00:30~05:00）静默休眠基准间隔（秒，叠加 ±15% 抖动） |
| `PARK_FINISH_SEC` | 否 | `1800` | 挂 P 挡未下电停稳确认结单时长（秒，默认 30 分钟；锁车下电或插枪充电则立即结单） |
| `OTA_AUTO_UPDATE` | 否 | `1` | 是否开启每 30 分钟自动对比 GitHub 发布仓并无感热更（设 `0` 可关闭，亦可在 Web 运维管理面板随时开关） |
| `OTA_CHECK_INTERVAL_SEC` | 否 | `1800` | 自动巡检 GitHub 最新版本的周期（秒，默认 1800 秒 = 30 分钟） |
| `OTA_GITHUB_REPO` | 否 | `stephenwang1011/lpauto-release` | 自动热更新拉取的公开 GitHub 仓库（支持高级用户指向自己的 Fork 派生仓） |
