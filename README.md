# 离谱汽车

[![GitHub 最新版本](https://img.shields.io/github/v/release/stephenwang1011/lpauto-release?label=GitHub%20Release)](https://github.com/stephenwang1011/lpauto-release/releases/latest)

**离谱汽车**是一款专为零跑汽车车主打造的个人免费自用 Android 智能座舱车况与远程控车应用。采用智能座舱级微晶毛玻璃视觉设计，提供秒级首屏响应、全套安全远控、近场 BLE 蓝牙数字钥匙、全车健康诊断、桌面微晶小组件以及充放电与行驶能耗账单。

> **重要声明**：本项目为个人车主业余开发的非官方免费自用工具，不代表零跑官方，仓库仅用于功能展示、版本分发与问题反馈（闭源发布，保留所有权利）。请在确认车辆周边环境安全的前提下使用远程控制功能；**严禁任何商业售卖、有偿代部署，严禁将本应用或修改包发布至小红书、抖音等短视频平台引流，以免触发官方风控影响大家正常使用。**

---

## 📥 官方下载渠道

- **蒲公英国内极速下载（推荐 · 免代理高速直下）**：**[https://www.pgyer.com/lingpaozhikong](https://www.pgyer.com/lingpaozhikong)**（应用内置后台自动检测蒲公英最新版本并支持应用内直载与官方签名校验覆盖升级）
- **GitHub Releases 官方发布页**：**[点击前往查看最新正式版 Release](https://github.com/stephenwang1011/lpauto-release/releases/latest)**（仅保留当前最新正式版本）

---

## 动态行程轨迹回放演示

<p align="center">
  <img src="docs/assets/trip-track-demo.webp" alt="离谱汽车 · 动态行程轨迹回放演示" width="300" />
</p>

<p align="center">
  <sub>高清双层地图轨迹回放 · 五档车速色带 · 实时悬浮车速胶囊 · 2x/5x/8x 智能倍速</sub>
</p>

<p align="center">
  📖 <b><a href="docs/魔搭创空间与UptimeRobot保姆级部署配置指南.md">《魔搭创空间 + UptimeRobot 国内极速保姆级教程》</a></b>（<a href="docs/魔搭创空间与UptimeRobot保姆级部署配置指南.docx">Word 版下载</a>） &nbsp;｜&nbsp; 📘 <a href="docs/云端轨迹实现方案与部署指南.md">《多平台部署总指南》</a><br />
  📦 配套只读采集脚本：<b><a href="lp-tracker-ms/"><code>lp-tracker-ms/</code>（魔搭推荐版 · ModelScope 简称 MS，本 App 首选推荐平台）</a></b> · <b><a href="lp-tracker-hf/"><code>lp-tracker-hf/</code>（HF 国际版）</a></b>
</p>

---

## 界面实机预览

<table>
  <tr>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/01_home.webp" alt="1. 爱车主页" width="210" /><br />
      <sub><b>1. 爱车主页 · 3D 展台与近 7 天里程</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/02_trip_history.webp" alt="2. 行驶记录" width="210" /><br />
      <sub><b>2. 行驶记录 · 月/日折叠与能耗账单</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/03_track_replay.webp" alt="3. 行驶轨迹" width="210" /><br />
      <sub><b>3. 动态行驶轨迹回放</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/04_charging_center.webp" alt="4. 充电中心" width="210" /><br />
      <sub><b>4. 充电中心 · 健康/预约与电池预热</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/06_health_check.webp" alt="6. 全车健康诊断" width="210" /><br />
      <sub><b>6. 全车健康诊断 · 体检与一键修复</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/07_settings.webp" alt="7. 设置中心" width="210" /><br />
      <sub><b>7. 设置中心 · 主题/插件/钥匙/电费</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/08_charge_history.webp" alt="8. 充电记录" width="210" /><br />
      <sub><b>8. 充电记录 · 7 天/月/年电费统计</b></sub>
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/screenshots/09_climate.webp" alt="9. 空调与座舱舒适" width="210" /><br />
      <sub><b>9. 空调温控 · 风量风向与二排座椅</b></sub>
    </td>
  </tr>
</table>

---

## 核心亮点

- **智能座舱 · 真微晶毛玻璃（Liquid Crystal Glassmorphism）**  
  双对角微晶渐变、1dp 三阶高光切边与极光折射晕，纯原生硬件加速渲染；配备极薄半透四栏线性底部导航（`爱车 | 空调 | 行驶 | 充电`，含空调/充电活体微状态点与零黑屏极速融切），安装包体积仅约 **3.0 MiB**，老机型同样满帧丝滑。
- **全链路本地缓存与冷启瞬出**  
  首屏车况快照垫底回显、首页四张能耗图表本地持久化（支持实时总里程差值即时补偿与后台自动收口），杀进程重开秒出内容。
- **纯电 / 增程双动力深度适配**  
  纯电车型展示单电量槽与纯电续航；增程车型自适应呈现油电双续航看板、油电双进度条及行程油电混合能耗核算，支持自动识别与手动切换。
- **BLE 无感蓝牙数字钥匙**  
  集成低功耗蓝牙车钥匙，支持近场扫描、国密握手鉴权、无感迎宾解锁/离车落锁与本地蓝牙秒级直连控锁（蓝牙超时自动无缝回退 4G 云端兜底）。
- **桌面小组件、控制中心磁贴与语音快捷指令**  
  提供 4×2 经典小组件与 2×2 紧凑小组件（4 档微晶透明度 + 原厂主题皮肤 + 快捷按键自由排序），支持 Android 下拉通知栏 Quick Settings 磁贴及系统快捷方式 / 小爱同学语音控车。
- **本地硬件安全与零数据收集**  
  纯客户端本地直连，无任何中心化后台；账号凭据与 4 位操作密码均经本机 Android Keystore 硬件密钥加密保存，车辆定位仅驻留内存不落盘，外部地图导航仅由用户主动触发。

---

## 版本与环境要求

| 项目 | 说明 |
| --- | --- |
| 应用名称 | 离谱汽车 |
| 系统要求 | Android 8.0 及以上（`Android 8.0 ~ Android 15+`） |
| 安装包体积 | 约 `3.0 MiB`（`arm64-v8a` / `armeabi-v7a`） |
| 最新发布版本 | [![GitHub 最新版本](https://img.shields.io/github/v/release/stephenwang1011/lpauto-release?label=Release)](https://github.com/stephenwang1011/lpauto-release/releases/latest) |
| 官方下载地址 | [蒲公英国内高速下载（推荐）](https://www.pgyer.com/lingpaozhikong) · [GitHub Releases 最新版](https://github.com/stephenwang1011/lpauto-release/releases/latest) |

---

## 功能矩阵

### 1. 远程安全控车
- **车身与门锁**：车门上锁/解锁（蓝牙直连 + 云端兜底）、前备箱开闭、后备箱开闭、天幕遮阳帘开闭；
- **车窗微调**：车窗通风、车窗半开、车窗全关，以及车窗开合百分比精细调节；
- **智能安防**：鸣笛寻车、开启/关闭哨兵模式、锁车后未关门窗异常检测提醒；
- **空调与座舱舒适**：空调启停、16~32°C 调温、极速降温、一键制热、前挡除霜、快速除味、内外循环、风量与出风方向调节；**定时空调**支持联动座椅通风/加热与方向盘加热；支持主/副驾与二排座椅加热/通风、方向盘加热、后视镜加热及车载冰箱控制；
- **充电中心**：实时电池温度/功率/剩余时间监控、开始/停止充电、解锁充电枪、健康充电上限设定（如 80%/90%）、预约充电计划、电池预热及充电完成/异常本地通知。

> 远程功能是否可用取决于具体车型硬件配置、账号权限（主账号/共享账号）与车辆当前状态；所有控车操作均经过回执轮询与实车遥测确认。

### 2. 车况诊断、能耗与账单
- **全车健康诊断**：点击首页俯视车模进入一键体检（100 分健康评分），分项检测动力与三电、底盘与制动、车身与密闭、环控与电气，支持对未关遮阳帘等提醒项一键闭环修复；
- **能耗看板（4 页滑动）**：近 7 天行驶里程折线图、累计能耗总览、近 6 周百公里能耗曲线、上周能耗分布；
- **行驶记录、动态轨迹与充电记录**：本地开箱即用自动核算单程里程、百公里电耗/油耗与预估花费（支持按月/日折叠归档）；选配自建私有只读采集端（本 App 首选推荐配置 **魔搭 `ModelScope`（简称 `MS`）** 平台，对应 [`lp-tracker-ms/`](lp-tracker-ms/)；亦兼容 [`lp-tracker-hf/`](lp-tracker-hf/) HF 版）后可自动融合 24 小时行车路线、自动补全起终点地名并支持 **60 FPS 高清双层地图动态轨迹回放**（详见[魔搭保姆级教程](docs/魔搭创空间与UptimeRobot保姆级部署配置指南.md)与[多平台部署指南](docs/云端轨迹实现方案与部署指南.md)）；充电记录支持近 7 天/月/年电费统计及家充/快充自定义单价（受官方接口权限限制，充电记录仅车主主账号可见）；
- **位置感知与寻车**：支持配置个人专属高德 Web Key 解析精确道路地址与实时天气、查看底盘驻车实景照片寻车、一键调起高德/百度/腾讯等外部地图导航。

---

## 📖 快速使用指南

1. **登录与控车密码**：使用零跑绑定手机号收验证码登录；首次远程控车时输入您在零跑官方 App 设置的 **4 位数字操作密码**（仅加密保存在本机硬件密钥库）。
2. **桌面小组件与下拉磁贴**：手机桌面长按空白处添加「离谱汽车」4×2 或 2×2 微件；在「设置」中可调节微晶透明度、切换全景皮肤、拖拽排序快捷按钮（敏感控车默认开启指纹/密码二次确认）；下拉系统控制中心可添加「车锁 / 空调 / 寻车」快捷磁贴。
3. **3D 展台主题与爱车主图定制**：在「设置 → 主题中心」可切换多套 3D 展车全景主题与夜间亮度；在「爱车主图定制」中可从相册上传个性化透明抠图（内置 AI 生图提示词指南），随时可一键恢复官图。
4. **高德 Key 与电费单价配置**：前往高德开放平台免费申请个人「Web 服务」Key 填入「设置 → 高德 Web 服务配置」，即可独享每日免费额度解析道路位置与实况天气；在「电池电费配置」中可设定电池容量与家充单价。
5. **蓝牙数字钥匙**：在「设置 → 蓝牙数字钥匙」中同步钥匙证书并完成近场校准；为避免与官方 App 后台争抢蓝牙连接，建议不要在同一台手机上让两个 App 同时开启后台蓝牙钥匙保活。
6. **动态行驶轨迹（0 元私有云端自建）**：为保障行踪隐私零第三方托管与避免共享服务器 IP 风控，动态轨迹采用车友私有自建架构。仓库已公开透明提供两套官方一键部署目录：**[`lp-tracker-ms/`](lp-tracker-ms/)（魔搭创空间 · 国内免魔法极速直连 + 自带持久盘 SQLite）** 与 **[`lp-tracker-hf/`](lp-tracker-hf/)（Hugging Face Spaces + Neon · 48 小时免外部保活，亦兼容家庭 NAS / 软路由 / 轻量云 Docker 部署）**；完成后在「设置 → 动态轨迹服务配置」填入个人 HTTPS 地址与密钥即可无缝回放 60 FPS 高清轨迹。完整手把手图文步骤请阅读 👉 **[《动态行车轨迹实现方案与多平台私有部署指南》](docs/云端轨迹实现方案与部署指南.md)**。

---

## 支持作者

个人业余时间用爱发电维护，完全免费无广告。如果它为你的日常用车带来了便利，欢迎自愿请作者喝杯咖啡！

| 微信支持 | 支付宝支持 |
| :---: | :---: |
| ![微信收款码](docs/assets/support_wechat_qr.webp) | ![支付宝收款码](docs/assets/support_alipay_qr_safe.webp) |
| **微信扫码** | **支付宝扫码** |

---

## 许可与免责声明

本软件按 **[《个人免费自用软件许可协议与远控安全免责声明》](LICENSE)** 发布（闭源保留所有权利，严禁反编译、二次修改、商业化及公开短视频平台引流）。下载、安装或使用本软件即视为您已阅读并同意 [LICENSE](LICENSE) 中的全部免责与风险自担条款。
