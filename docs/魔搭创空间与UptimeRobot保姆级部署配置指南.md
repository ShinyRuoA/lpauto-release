# 离谱汽车 —— 魔搭创空间（ModelScope）+ UptimeRobot 0 元国内极速轨迹服务保姆级配置指南

> **官方首选推荐平台**：**魔搭（英文名 `ModelScope`，简称 `MS`）** 是「离谱汽车」App 官方推荐配置动态轨迹的首选服务平台（仓库配套唯一一键部署目录为 [`lp-tracker-ms/`](../lp-tracker-ms/)）  
> **适用人群**：零基础小白车友（全程纯网页点击、**0 费用、无需绑信用卡、无需买服务器、无需买域名、无需注册外部云数据库、国内手机 4G/5G 免魔法几十毫秒极速直连**）  
> **预计耗时**：首次完整配置约 **8 ~ 10 分钟**（配置一次，长期 24 小时全自动运行）

---

## 目录

1. [一、方案原理与安全性说明（必读 1 分钟）](#一方案原理与安全性说明必读-1-分钟)
2. [二、第 1 步：下载官方 `lp-tracker-ms` 一键部署包](#二第-1-步下载官方-lp-tracker-ms-一键部署包)
3. [三、第 2 步：注册魔搭社区并完成免费实名认证](#三第-2-步注册魔搭社区并完成免费实名认证)
4. [四、第 3 步：创建 Docker 创空间并上传代码（两种方式任选）](#四第-3-步创建-docker-创空间并上传代码两种方式任选)
5. [五、第 4 步：配置唯一必填密钥 `API_SECRET` 并启动上线](#五第-4-步配置唯一必填密钥-api_secret-并启动上线)
6. [六、第 5 步：获取正确的 `.ms.show` 直连运行域名（避坑关键）](#六第-5-步获取正确的-msshow-直连运行域名避坑关键)
7. [七、第 6 步：配置免费 UptimeRobot 每 5 分钟防休眠保活（2026 新版界面逐项详解）](#七第-6-步配置免费-uptimerobot-每-5-分钟防休眠保活2026-新版界面逐项详解)
8. [八、第 7 步：在「离谱汽车」App 中填入配置与防顶号同步技巧](#八第-7-步在离谱汽车app-中填入配置与防顶号同步技巧)
9. [九、懒人神器：AI Agent 一句话全自动代部署提示词（免手动点网页）](#九懒人神器ai-agent-一句话全自动代部署提示词免手动点网页)
10. [十、常见问题与报错速查表（FAQ）](#十常见问题与报错速查表faq)

---

## 一、方案原理与安全性说明（必读 1 分钟）

### 1.1 为什么推荐用「魔搭创空间 + UptimeRobot」？

| 特性 | 说明 |
| --- | --- |
| **国内网络极速直连** | 魔搭创空间运行在**阿里云国内机房**，无论你在地下车库还是户外使用手机 4G/5G 蜂窝网络，打开 App 同步行程、点开 60 FPS 轨迹回放均是**几十毫秒秒开**，彻底告别海外节点高延迟或连不上的问题。 |
| **自带持久盘免外部数据库** | 容器自动挂载魔搭官方持久化目录 **`/mnt/workspace/leapauto-tracker.db`**（本地嵌入式 SQLite WAL 模式）。**你不需要去注册任何海外数据库**，单车跑满 1 年仅占用约 `12 ~ 18 MB`，魔搭免费持久盘容量足够单车记录数十年。 |
| **为什么要配 UptimeRobot？** | 魔搭免费 CPU 实例在**连续 15 ~ 60 分钟没有任何外部访问**时会自动进入休眠（休眠期间后台无法采集行车轨迹）。配合永久免费的 **UptimeRobot 每 5 分钟自动访问一次 `/health` 健康检查地址**，就能让创空间 **24 小时常驻在线**，不错过任何一趟起步轨迹与夜间分时充电功率切片。 |

### 1.2 创空间设为「体验公开」会不会泄露我的车辆位置或账号？

**绝对不会，100% 安全隔离**，原因有四层硬件与协议级保护：
1. **代码仓库可隐藏**：创建创空间时可见性可选择 **「体验公开、代码仓库不可见（`protected`）」**——外人连你的空间代码文件列表都看不到；
2. **密钥与数据库完全不在代码树中**：你的管理密码 `API_SECRET` 保存在魔搭平台的**密文环境变量（Secrets）**中；SQLite 数据库文件保存在运行时独立挂载卷 `/mnt/workspace` 中，外人无法下载或查看；
3. **零跑凭据强加密落盘**：同步进云端的零跑登录令牌使用由 `API_SECRET` 派生的 **Fernet（AES-128-CBC + HMAC-SHA256）** 强加密后才写入数据库，库内绝无明文 Token 或手机号；
4. **全接口恒定时间鉴权 + 防爆破锁定**：公开免密的 `/health` 接口仅返回固定状态 JSON `{"status":"ok","service":"leapauto-tracker","version":"6.0.0"}`（不含任何车辆、账号或位置信息）；所有 `/api/*` 业务接口与网页工作台均强制校验 `X-Tracker-Secret` 并带有**连续输错 5 次自动封锁 IP** 的防爆破机制；且整套采集代码**仅调用官方只读车况查询接口，绝不包含任何远程控车或发短信指令**。

---

## 二、第 1 步：下载官方 `lp-tracker-ms` 一键部署包

1. 用电脑浏览器打开「离谱汽车」官方公开发布仓首页：  
   **`https://github.com/stephenwang1011/lpauto-release`**
2. 点击页面右上角绿色按钮 **`<> Code`** → 在下拉菜单点击 **`Download ZIP`**，将压缩包下载到电脑并解压。
3. 打开解压后的文件夹，找到 **`lp-tracker-ms`** 目录。点进去确认包含以下 **14 个部署文件**（等会儿上传时全部要用到，特别是 `Dockerfile`、`ms_deploy.json`、`bootstrap.py`、`ota_updater.py` 和 `web_ui.py` 千万别漏；自 `v6.3.3` 起部署一次后支持每 30 分钟自动从 GitHub 无感热更新）：

| 文件名 | 作用说明 |
| --- | --- |
| `Dockerfile` | **必传**：魔搭 Docker 容器构建脚本（已内置阿里云北京官方基础镜像与阿里云 PyPI 加速源） |
| `ms_deploy.json` | **必传**：魔搭「快速创建并部署」一键识别配置文件（自动锁定 Docker 模式、免费 CPU 与 `7860` 端口） |
| `README.md` | **必传**：魔搭创空间卡片元数据头（Docker 规范：不声明 `entry_file: app.py`，由 `Dockerfile` 接管入口）与说明文档 |
| `requirements.txt` | **必传**：轻量 Python 运行依赖清单（约 20 秒极速完成构建） |
| `tracker-version.json` | **必传**：采集服务端版本号、更新摘要与逐文件 SHA-256 校验清单 |
| `bootstrap.py` | **必传**：持久盘热更版本仲裁启动器与防变砖异常自动回滚看门狗 |
| `ota_updater.py` | **必传**：每 30 分钟自动对比 GitHub 最新版、逐文件 SHA-256 校验与驻车空闲 0.5s 无感热更引擎 |
| `app.py` | **必传**：FastAPI 接口 + `/mnt/workspace` 持久盘自动挂载主入口 |
| `web_ui.py` | **必传**：内置 Web 智能座舱行程地图、动态回放与充电账单可视化工作台（带首屏密码锁） |
| `db.py` | **必传**：SQLite WAL 持久化加密存储层 |
| `leap_client.py` | **必传**：零跑官方只读车况查询协议客户端 |
| `poller.py` | **必传**：昼夜自适应变速轮询、行程切段、5 分钟充电功率切片与驻车掉电引擎 |
| `service.py` | **必传**：恒定时间鉴权与防爆破限流服务编排层 |
| `guide.html` | **必传**：内置网页版交互式图文部署手册 |

---

## 三、第 2 步：注册魔搭社区并完成免费实名认证

> **为什么需要实名认证？** 魔搭社区官方规定：**Docker 类型的创空间仅向绑定阿里云并完成实名认证的用户免费开放**（如果不选 Docker 而选普通 Gradio 模式，平台会接管端口导致 App 的 `/api/*` 接口无法被外部调用，因此必须用 Docker 模式）。全程 **0 费用、无需绑定信用卡**。

1. 电脑浏览器打开魔搭社区官网：**`https://www.modelscope.cn`**，注册并登录账号。
2. 点击右上角头像 → 进入 **「账号设置 / 个人中心」**。
3. 找到 **「绑定阿里云账号 / 实名认证」**（如已有淘宝/支付宝实名过的阿里云账号可直接一键绑定；授权页面请**勾选全部授权项**后确认）。

> ⚠️ **防扣费唯一铁律**：后续创建创空间选择算力资源时，**只选标注了「免费」的 `CPU` 基础档（如 `CPU · 2vCPU · 8GB/16GB · 免费按需分配`）**，**绝对不要**去选任何标注了按小时计费的付费 GPU / PAI-EAS 升级机型！

---

## 四、第 3 步：创建 Docker 创空间并上传代码（两种方式任选）

下面 **方式 A** 和 **方式 B** 效果完全一样，任选你觉得最顺手的一种即可：

### 方式 A：使用魔搭「快速创建并部署」一键上传文件夹（最简单，推荐）

1. 登录魔搭后，浏览器直接打开快速创建页：  
   **`https://www.modelscope.cn/studios/create?template=quick`**  
   *(或者点击页面右上角头像 →「创建创空间」→ 在顶部切换栏点击 **「快速创建并部署」**)*。
2. 填写基础信息：
   - **创空间英文名称**：填一个简短英文名，例如 `lp-tracker`（只能包含字母、数字、中划线 `-`）；
   - **中文名称 / 显示名称**：随便填，例如 `LP Tracker`；
   - **许可证（License）**：保持默认 `Apache License 2.0`；
   - **可见性 / 是否公开（重要！）**：推荐选择 **「体验公开、代码仓库不可见」**（若界面只有公开/非公开二选一，请选择 **「公开」**；**切勿选「完全私有 / 仅自己可见」**，否则手机 App 和 UptimeRobot 会被魔搭平台登录墙拦截）。
3. 在「上传项目文件」区域，上传第 1 步解压出来的 **`lp-tracker-ms` 文件夹**（系统会自动识别里面的 `ms_deploy.json` 和 `Dockerfile`，自动配好 `Docker` 模式、免费 CPU 算力与 `7860` 端口；确保预览文件列表中 `Dockerfile` 与 `app.py` 直接位于顶层根目录）。
4. 点击确认创建。*(注：刚创建尚未配第 4 步 `API_SECRET` 前，若首次自动运行暂显「运行错误」是正常安全保护，配好下一步密码重启即变绿灯「运行中」。)*

### 方式 B：手动创建创空间再网页上传文件（魔搭 2026 新版三步部署向导）

如果你打开的是常规「自定义创建」页面（`https://www.modelscope.cn/studios/create`）：
1. 创建创空间基础信息：
   - **创空间英文名称**：如 `lp-tracker`
   - **可见性**：选择 **「体验公开、代码仓库不可见」** 或 **「公开」**
   - *(若页面此时已有「接入 SDK」选项，请直接选 **`Docker`** + 免费 **`CPU`**)*
2. 上传空间文件：进入「空间文件 → 添加文件 → 上传文件」，打开电脑上的 `lp-tracker-ms` 文件夹，把里面的 **`Dockerfile`、`ms_deploy.json`、`README.md`、`requirements.txt`、`tracker-version.json`、`bootstrap.py`、`ota_updater.py`、`app.py`、`web_ui.py`、`guide.html`、`db.py`、`leap_client.py`、`poller.py`、`service.py` 共 14 个文件**全部选中拖入上传框（确保 `Dockerfile` 和 `app.py` 直接位于创空间根目录，不要多套一层子文件夹）。
3. **关键避坑 ——「下一步：部署设置」必选 `Docker`**：
   - 文件上传后点击 **「下一步：部署设置」** 时，**「应用部署框架 / SDK 类型」默认勾选的是 `Gradio` 或 `Static`，请务必手动切换为 `Docker`**！（千万别保留默认的 `Gradio` 或 `Static`，否则下一步确认页会红字拦截报错：**`部署入口文件 缺失：识别到当前配置的启动文件与选择的框架不匹配`**；若 `Docker` 选项置灰不可点，请先完成第 2 步绑定阿里云免费实名认证）；
   - **云资源**：选择免费的 **`CPU` 基础档（2vCPU · 8GB/16GB 免费资源）**。
4. 点击 **「确认并部署」**（或先提交文件到 `master` 分支，再执行下一步配好 `API_SECRET` 后重启上线）。

---

## 五、第 4 步：配置唯一必填密钥 `API_SECRET` 并启动上线

代码传好后，只需要配 **1 个密码变量** 就能启动：

1. 在你的创空间页面顶部，点击 **「设置」** 标签页。
2. 向下滚动找到 **「密文变量 / 密文管理（Secrets）」** 区域：
   - ⚠️ **安全铁律**：魔搭创空间分「**密文变量（Secrets）**」和「明文变量（Variables）」两栏（公开/半公开创空间的「明文变量」对其他登录用户可见！），请**务必在「密文变量（Secrets）」中点击新建**（保存后任何人包括你自己都无法再读回明文，绝对不可填进明文变量）：
   - **变量名称（Key / Name）**：准确填写（全大写）：
     ```text
     API_SECRET
     ```
   - **变量值（Value）**：自己设一个 **至少 8 位（强烈推荐 12 ~ 20 位字母+数字组合）** 的专属管理密码，例如 `MyLeap2026Safe88`（**请牢记这个密码**，一会儿手机 App 里要填一模一样的！）。
   - *(提示：**不需要**配置 `DATABASE_URL`！服务端不填 `DATABASE_URL` 时会自动挂载 `/mnt/workspace/leapauto-tracker.db` 持久盘。)*
3. 保存密文变量后，在「设置」页右侧（或顶部）找到「创空间管理」，点击 **「上线」**（如果之前已经自动触发过部署，请务必点一次 **「重启创空间」** 让刚才填的 `API_SECRET` 生效！）。
4. **怎么看启动成功了没有？**
   - 点击页面上的 **「查看日志」**：
     - **构建日志（Build）**：首次构建 Docker 镜像需要下载依赖，大约耗时 **3 ~ 6 分钟**（以后重启只需十几秒），看到绿色 `run step successfully!` 代表镜像打包完成；
     - **运行日志（Run）**：切换到运行日志，看到下面这两行日志，就代表持久盘挂载成功且服务已正式就绪：
       ```text
       INFO Using persistent tracker database backend: SQLite (/mnt/workspace)
       INFO Uvicorn running on http://0.0.0.0:7860
       ```
   - 同时创空间顶部的状态徽标会变成绿色的 **「运行中（Running）」**。

---

## 六、第 5 步：获取正确的 `.ms.show` 直连运行域名（避坑关键）

> ⚠️ **新手头号易错点**：浏览器地址栏里的 `https://www.modelscope.cn/studios/你的用户名/lp-tracker` 是**魔搭社区的外层网页壳地址**，**不是**你的容器接口直连地址！不能拿 `modelscope.cn/studios/...` 去填 App 或 UptimeRobot！

**正确获取 `.ms.show` 直连域名的方法（只需 5 秒）**：
1. 确保创空间已处于 **「运行中」**，切换到创空间的 **「空间内容 / 展示」** 标签页（能看到「离谱汽车 · 行程轨迹工作台」密码锁屏页面）。
2. 在展示框的**右上角**，点击 **「独立窗口打开 / 新标签页打开」** 小图标（一个方框带右上角箭头 `↗`）。
3. 浏览器会弹出一个新标签页，看新标签页的地址栏，网址长这样：
   ```text
   https://你的前缀-lp-tracker.ms.show/?studio_token=xxxxxx&backend_url=/
   ```
4. 我们只需要最前面的纯净根域名部分（把问号 `?` 及其后面的尾巴去掉）：
   ```text
   https://你的前缀-lp-tracker.ms.show
   ```
   *(注：在「离谱汽车」App 里哪怕你偷懒把整串带 `?studio_token=...` 的链接直接粘贴进去，新版 App 也会自动帮你清洗成纯净根域名；但在下面配置 UptimeRobot 时，我们需要自己在末尾拼上 `/health`。)*

---

## 七、第 6 步：配置免费 UptimeRobot 每 5 分钟防休眠保活（2026 新版界面逐项详解）

魔搭免费 CPU 实例如果半小时左右没人访问就会自动休眠。现在我们用永久免费的 **UptimeRobot** 每 5 分钟自动戳一下它的 `/health` 接口，让它 **24 小时全年无休**！

### 7.1 注册并进入 UptimeRobot 控制台

1. 电脑浏览器打开：**`https://uptimerobot.com/`**
2. 点击右上角 **`Register for FREE`**，填写姓名（任意英文）、你的常用邮箱和登录密码完成注册（无需绑信用卡，默认就是永久免费的 `$0 Free` 计划，免费支持 50 个监控项）。
3. 打开你的邮箱，点击 UptimeRobot 发来的激活邮件链接登录后台。
4. **注意（跳过首次极简引导）**：首次登录如果弹出极简引导页（页面上只有一个填网址的框、没看到类型切换），请先点击页面左侧菜单栏的 **`Monitoring`**，然后再点击右上角的 **`+ New`**（或 **`Add single monitor`**）进入完整新建监控页面。

### 7.2 逐项填写监控参数（⚠️ 两处生死避坑点请仔细核对！）

进入新建监控（`Add single monitor`）页面后，**从上到下**严格按下面 6 步操作：

#### ① 切换监控类型为 `Keyword monitoring`（避坑点 1！）
- 新版 UptimeRobot 页面最顶部**没有写 `Monitor Type` 标题**，最上面第一行直接就是一个带地球图标 🌐 的大下拉框，里面默认写着：  
  **`HTTP / website monitoring`** *(如果你开了浏览器中文网页翻译，会显示为“HTTP / 网站监控”)*。
- **⚠️ 千万不要保持默认的 `HTTP / website monitoring`！**（因为它默认发的是 `HEAD` 请求，魔搭边缘网关会直接拦截 `HEAD` 返回 `403 Forbidden` 红灯！）
- **正确操作**：直接点击顶部这个 **`HTTP / website monitoring`** 大框，在下拉菜单里点击选择第 2 项：  
  👉 **`Keyword monitoring`** *(中文翻译为“关键字监控”，免费且强制发送标准 `GET` 请求！)*

#### ② 填写 `URL to monitor`（监控地址，末尾必带 `/health`！）
- 在 **`URL to monitor`** 输入框中，填入你第 5 步拿到的 `.ms.show` 域名，并在**末尾加上 `/health`**（注意不要带 `?studio_token=...`）：
  ```text
  https://你的前缀-lp-tracker.ms.show/health
  ```
  *(示例：假如你的域名是 `https://zhangsan-lp-tracker.ms.show`，这里就填 `https://zhangsan-lp-tracker.ms.show/health`)*
- 下方的 `Friendly name` 会自动生成名字，你也可以点旁边的 `Rename` 改成好认的名字（如 `lp-tracker-ms`）。

#### ③ 填写 `Keyword to look for` 与右侧告警条件（避坑点 2 · 最容易填反！）
切换到 Keyword 模式后，页面中间会出现 **`Keyword to look for`** 一栏（左边是输入框，右边是一个下拉框）：
1. **左边输入框（`Keyword to look for`）**：准确复制粘贴下面这个词（全小写，中间有短横线）：
   ```text
   leapauto-tracker
   ```
2. **⚠️ 右边下拉框（极其关键！默认是反的，不改必报红灯！）**：
   - 新版界面右边下拉框**默认选中的是**：`Start incident when keyword exists`（意思是“当页面出现 `leapauto-tracker` 时触发故障报警”——如果不改，你的服务正常运行时反而会被当成故障发红灯报警！）。
   - **正确操作**：点击右边这个下拉框，把它改成另一个选项：  
     👉 **`Start incident when keyword does not exist`**  
     *(中文翻译为：“当关键字不存在时启动事件/告警”。含义：正常返回 `{"status":"ok","service":"leapauto-tracker","version":"6.0.0"}` 时保持绿灯在线 `Up`，只有找不到该词时才判定为掉线！)*
3. 下面的 **`Case-sensitive check`**（区分大小写）开关：保持默认关闭即可。

#### ④ 设置通知（`Notifications and alerts`）
- `E-mail` 默认勾选了你的注册邮箱（如果以后创空间真掉线了会发邮件提醒你；如果你不想收到任何偶发网络波动的提醒邮件，也可以把邮箱前面的勾取消掉，不影响 5 分钟自动保活）。

#### ⑤ 确认监控间隔（`Monitor interval`）
- 继续往下滚动页面找到 **`Monitor interval`** 滑块，确认它停在免费版最左侧最短的一档：**`5m`（Every 5 minutes / 每 5 分钟）**。

#### ⑥ 保存并确认变绿灯 `Up`
- 点击页面最底部的 **`Create monitor`** 按钮完成创建！
- 等待约 5 ~ 15 秒刷新一下 `Monitoring` 列表，看到该监控项前面亮起**绿色圆点 `Up`（100%）**，就代表你的魔搭创空间已经拥有 24 小时不间断自动保活了！

---

## 八、第 7 步：在「离谱汽车」App 中填入配置与防顶号同步技巧

现在回到你的 Android 手机，打开最新版 **「离谱汽车」App**：

### 8.1 填入魔搭服务地址与密钥

1. 点击底部导航栏进入设置（或首页右上角进入 **「设置」**），向下滑动找到 **「动态轨迹服务配置」** 卡片，点击展开。
2. 填写卡片中的两个输入框：
   - **魔搭 / 自建服务地址 (HTTPS)**：粘贴你的 `.ms.show` 直连地址：
     ```text
     https://你的前缀-lp-tracker.ms.show
     ```
     *(注：哪怕粘贴时末尾带了 `/` 或 `?studio_token=...`，App 保存时都会自动帮你清洗干净。)*
   - **管理密码 (`API_SECRET`)**：填入你在第 4 步魔搭后台设置的 `API_SECRET` 密码。
3. 点击左下角 **`保存测试`**：
   - 几百毫秒内卡片会弹出绿色提示：**`连接成功 · 采集线程运行中 · 尚未导入零跑凭据，请点击「同步凭据」`**。

### 8.2 同步零跑凭据（强烈推荐「家庭共享副账号」永不互踢大法！）

- **直接用主账号能用吗？** 能用！直接点 **`同步凭据` → `确认同步`**，看到 `凭据同步成功！已绑定车辆 ...` 就立刻开始 24 小时自动录轨迹了。
- **为什么要推荐用「副账号」同步给云端？**  
  如果云端 24 小时轮询和你手机平时打开 App 共用**同一个零跑手机号**，某天两边恰好同时触发 Token 续期时，可能会把另一边顶下线要求重新收验证码登录。
- **一劳永逸的「副账号防顶号 3 步法」（强烈推荐）**：
  1. 在零跑官方 App 里，用家人（或自己第二个手机号）开通一个**家庭共享车辆副账号**；
  2. 在「离谱汽车」App 里，先临时退出主账号，**登录一次这个副账号** → 进入「设置 → 动态轨迹服务配置」→ 点击 **`同步凭据`** → **`确认同步`**（把副账号的只读查车令牌喂给你的魔搭云端）；
  3. 同步成功后，在「离谱汽车」App 退出副账号，**重新登录回你的车主主账号**！（放心：退出零跑账号**绝对不会清空**你刚填好的魔搭服务地址和密码！从此你的主账号在手机上安心控车+看官方充电记录，魔搭云端在后台用副账号静默采 24 小时轨迹和充电功率切片，两边彻底解耦、永不互踢！）

### 8.3 家人手机「零手输」一键共享轨迹与高德地名

如果你家里人也在用「离谱汽车」App 开同一台车：
1. 在你已经配好的手机上，展开「动态轨迹服务配置」卡片 → 点击 **`分享凭证`**（可勾选顺带附上你的个人高德 Web Key）→ 点击 **`复制口令`** 发到家人微信；
2. 家人复制整条微信消息后打开他/她的「离谱汽车」App，**首页会自动弹出授权确认框**（或点卡片里的 **`导入凭证`**），点一下确认就能一键配好轨迹服务、高德 Key 并同步全车历史账本！
   > ⚠️ 注意：家人手机导入启用后**直接就能看轨迹，千万不要再点「同步凭据」**，以免覆盖云端正在稳定运行的采集会话。

---

## 九、懒人神器：AI Agent 一句话全自动代部署提示词（免手动点网页）

如果你电脑上装有 **OpenCode、Claude Code、Cursor、Trae、Windsurf 或 Qwen Code** 等具备终端执行能力的 AI 编程助手，甚至**不需要手动去点魔搭网页创建和上传文件**！

只需先完成第 2 步的**魔搭阿里云免费实名认证**，然后打开魔搭 **[个人中心 → 访问令牌](https://www.modelscope.cn/my/myaccesstoken)** 复制一串带写权限的 `ms-...` 令牌，把下面这段提示词前两行的尖括号替换后发给本机 AI 助手，约 2 分钟即可全自动建仓、推送、配密文密钥、验证 `/health` 并直接把 `.ms.show` 地址交到你手里：

```text
请帮我将「离谱汽车」动态轨迹采集服务端全自动部署到我的魔搭创空间（ModelScope Studio）：
1. 我的魔搭 SDK 访问令牌：<在此填入你的 ms-... 访问令牌>
2. 我要设置的服务管理密码 API_SECRET：<在此填入自定义的12位以上字母+数字强密码>
3. 期望创空间英文名称：lp-tracker

请严格按以下经实测验证的魔搭官方 OpenAPI v1 流程自动执行（全程仅在系统临时目录中操作，严禁将我的令牌写入项目文件或日志，执行完毕后彻底删除本地临时克隆目录与环境变量）：
1) 从 https://github.com/stephenwang1011/lpauto-release 下载最新 main 分支代码包，提取 lp-tracker-ms/ 目录下的全部部署文件（Dockerfile, ms_deploy.json, README.md, requirements.txt, tracker-version.json, bootstrap.py, ota_updater.py, app.py, web_ui.py, guide.html, db.py, leap_client.py, poller.py, service.py，以及 .gitignore 和 .dockerignore）；
2) 调用 GET https://modelscope.cn/openapi/v1/users/me（Authorization: Bearer <令牌>，取 data.username）获取我的魔搭用户名（owner）；再调用 GET https://modelscope.cn/openapi/v1/studios/hardware?sdk_type=docker（Authorization: Bearer <令牌>）获取当前账号可用的免费 CPU 规格名称（取 resource_type=="free" 的 name，如 platform/2v-cpu-8g-mem 或 platform/2v-cpu-16g-mem，严禁选用任何 paid/ 付费机型）；
3) 先调用 GET https://modelscope.cn/openapi/v1/studios/<owner>/lp-tracker 检查空间是否已存在：若不存在则调用 POST https://modelscope.cn/openapi/v1/studios 创建创空间（owner=我的用户名，repo_name="lp-tracker"，display_name="LP Tracker"，sdk_type="docker"，visibility="protected" 体验公开代码仓库不可见，hardware=第2步查到的免费 CPU 规格）；若已存在同名空间则直接复用，并调用 PATCH https://modelscope.cn/openapi/v1/studios/<owner>/lp-tracker/settings（JSON: {"sdk_type": "docker", "visibility": "protected", "hardware": "<第2步查到的免费CPU规格>"}）确保框架纠偏为 docker；
4) 在临时目录克隆 https://oauth2:<令牌>@www.modelscope.cn/studios/<owner>/lp-tracker.git，将 lp-tracker-ms 的全部部署文件直接覆盖至仓库根目录（确保 Dockerfile 与 app.py 位于根目录），commit 并 git push 到 master 分支；
5) 调用 POST（若已存在则 PUT）https://modelscope.cn/openapi/v1/studios/<owner>/lp-tracker/secrets 写入密文环境变量（严禁写入明文 variables）：{"key": "API_SECRET", "value": "<我的API_SECRET>"}（无需配置 DATABASE_URL，程序会自动挂载 /mnt/workspace/leapauto-tracker.db 持久盘 SQLite）；
6) 调用 POST https://modelscope.cn/openapi/v1/studios/<owner>/lp-tracker/deploy 触发构建上线，轮询 GET https://modelscope.cn/openapi/v1/studios/<owner>/lp-tracker 直到 runtime.status 变为 "Running"，读取返回的 host 直连域名（形如 https://xxx-lp-tracker.ms.show）；
7) 使用浏览器兼容 User-Agent（注意请求 .ms.show 时不要携带 Authorization 请求头）请求 GET <host>/health 确认返回 200 OK 且包含 "leapauto-tracker"，再带 X-Tracker-Secret 头请求 GET <host>/api/status 确认 storage.backend == "sqlite"；
8) 清理所有本地临时目录后，把最终要填进手机「离谱汽车」App 的 .ms.show 服务地址，以及配置免费 UptimeRobot 5 分钟保活（Monitor Type 必选 Keyword monitoring、URL 末尾加 /health、Keyword 填 leapauto-tracker、条件必选 Start incident when keyword does not exist）的完整参数清单发给我。
```

> ⚠️ **令牌安全提示**：请仅在**您自己电脑上的本地可信 AI 编程工具**中使用该提示词，切勿将包含真实 `ms-...` 令牌的消息发送到公共群聊或在线网页聊天室。AI 自动部署上线完成后，您可以随时前往魔搭后台**刷新或删除该访问令牌**，已上线的创空间仍会继续稳定运行！

---

## 十、常见问题与报错速查表（FAQ）

| 序号 | 遇到的现象或报错 | 真实原因 | 一步解决方法 |
| --- | --- | --- | --- |
| **1** | UptimeRobot 刚建好就变红灯 **`Down`**，提示 `Keyword exists` | `Keyword to look for` 右边的下拉框保留了默认的 `Start incident when keyword exists`（填反了！） | 点进该监控点 `Edit`，把右边下拉框改为 **`Start incident when keyword does not exist`** 保存即可秒变绿灯 |
| **2** | UptimeRobot 一直红灯 **`Down (403 Forbidden)`** | 监控类型没改，用了默认的 `HTTP / website monitoring`（发了 `HEAD` 请求被魔搭网关拦截） | 重新建或编辑监控，把最顶部类型框从 `HTTP / website monitoring` 改为 **`Keyword monitoring`** |
| **3** | App 保存时提示 **“不能直接使用魔搭网页地址 (modelscope.cn/studios/...)”** | 复制了魔搭社区外层网页链接，而不是容器运行域名 | 打开创空间展示页右上角 **`↗` 独立窗口**，复制形如 **`https://xxx.ms.show`** 的域名填入 App |
| **4** | App 点保存测试提示 **“魔搭网关要求登录 (Please login first)”** | 创建创空间时可见性选成了“完全私有 / 仅自己可见” | 在魔搭创空间「设置」里将可见性改为 **「体验公开、代码仓库不可见」** 或 **「公开」** |
| **5** | App 点保存测试报 **`HTTP 502 / 503 / 504`** 或“返回了网页而非 JSON” | 创空间此前休眠了，当前请求正在触发冷启动唤醒容器 | 等待 **20 ~ 40 秒**后再点一次「保存测试」即可连通；随后务必配好第 6 步的 UptimeRobot 5 分钟保活防止再次休眠 |
| **6** | App 提示 **“管理密码 (API_SECRET) 不正确”** 或创空间首次启动报 **`运行错误 (API_SECRET 未设置)`** | 尚未在魔搭「设置 → 密文变量（Secrets）」添加 `API_SECRET`、密码不一致、或加完后忘了点重启 | 在魔搭「设置 → 密文变量（Secrets）」核对 `API_SECRET`（勿填明文变量，注意首尾别多空格），保存后点一次 **「重启创空间」** 即可变绿灯「运行中」 |
| **7** | 魔搭重启或更新代码后，之前录的轨迹会丢吗？ | `/mnt/workspace/leapauto-tracker.db` 挂载在独立持久盘上 | **不会丢！** 日常重启、休眠唤醒、更新代码数据均完好保留；但切记**不要删除创空间或修改创空间英文名**（删空间或改名会清空持久卷） |
| **8** | 确认部署页报 **「部署入口文件 缺失：识别到当前配置的启动文件与选择的框架不匹配」** | ①「下一步：部署设置」未将默认框架（`Gradio` / `Static`）切换为 **`Docker`**；② 上传文件时多套了一层 `lp-tracker-ms` 子目录导致根目录无 `Dockerfile`；③ 使用了含旧版 `entry_file: app.py` 的 `README.md` | 返回「部署设置」将应用部署框架改为 **`Docker`**（若置灰请先完成免费阿里云实名绑定），确认创空间根目录直接有 `Dockerfile` 与 `app.py`，并使用最新部署包（或删掉旧 `README.md` 顶部的 `deployspec` / `entry_file: app.py` 两行） |
| **9** | App 提示 **「发现新版采集服务，可升级至 vX.X.X」** | 公开仓发布了新版采集端或网页工作台功能 | 从 `lpauto-release` 下载最新 ZIP，将 `lp-tracker-ms` 内的全部文件同名覆盖上传至创空间根目录（确认框架为 `Docker` 后部署或点「重启创空间」），或直接用第 9 节 AI 提示词一键无损覆盖升级（持久盘历史数据 100% 保留） |
