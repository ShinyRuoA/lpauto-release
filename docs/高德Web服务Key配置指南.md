# 高德 Web 服务 Key 配置指南

## 1. 创建 Key

1. 打开 [高德开放平台](https://lbs.amap.com/)，注册或登录。
2. 进入控制台的「应用管理」，创建新应用。
3. 在应用内点击「添加 Key」。
4. 服务平台选择 **Web 服务**，提交后复制生成的 Key。

官方说明：[创建应用和 Web 服务 API Key](https://developer.amap.com/api/webservice/create-project-and-key)

## 2. 在 App 中保存

进入：

```text
我的 → 数据与互联服务 → 高德 Web 服务配置
```

粘贴 32 位 Key 后点击「保存生效」。App 会在本机加密保存，看到「已启用专属 Key」即表示配置完成。

## 3. 使用范围

- 车辆经纬度转换为附近地址、社区或 POI；
- 行程起点和终点地名解析；
- 首页车辆位置附近的实况天气。

官方逆地理编码说明：[地理 / 逆地理编码 Web 服务 API](https://developer.amap.com/api/webservice/guide/api/georegeo/)

## 4. 验证配置

保存后打开车辆位置或行驶记录页面。车辆存在有效坐标时，位置卡片会逐步出现中文地址或附近 POI；打开首页天气区域可以验证天气查询是否正常。
