"""零外链自包含 Web 智能座舱行程轨迹与充电可视化工作台（FastAPI 直出单页应用）。

安全与隐私契约：
1. 本 HTML 静态壳绝不内嵌任何车辆 VIN、账号、经纬度或地名数据；
2. 默认展示微晶密码锁，所有数据均由前端携带 `X-Tracker-Secret` 请求受防爆破保护的 `/api/*` 接口加载；
3. 使用浏览器本地 `localStorage`（带内存回退）保存可选记住状态，完美兼容魔搭创空间与 HF Spaces 的跨域 iframe（不依赖 Cookie）；
4. 零国外 CDN 依赖：内置 HTML5 Canvas + 高德矢量瓦片无级缩放/拖拽与 60FPS 轨迹回放引擎，国内毫秒级秒开。
"""

from __future__ import annotations

import html
from pathlib import Path


def render_dashboard_html(platform_badge: str = "Private Cloud", pre_authenticated: bool = False) -> str:
    safe_badge = html.escape((platform_badge or "Private Cloud").strip()[:32])
    lock_attrs = ' style="display:none;"' if pre_authenticated else ""
    shell_attrs = ' class="unlocked" data-preauthed="1"' if pre_authenticated else ""
    return (
        _DASHBOARD_HTML_TEMPLATE.replace("__PLATFORM_BADGE__", safe_badge)
        .replace("__LOCK_OVERLAY_ATTRS__", lock_attrs)
        .replace("__APP_SHELL_ATTRS__", shell_attrs)
    )


def render_deploy_guide_html() -> str:
    """读取与本模块同目录保存的独立部署教程 HTML 源文件（支持各服务器独立托管与免发版热更新）。"""
    guide_file = Path(__file__).resolve().with_name("guide.html")
    if guide_file.is_file():
        return guide_file.read_text(encoding="utf-8")
    return "<!DOCTYPE html><html><head><meta charset='utf-8'/></head><body>Guide not found</body></html>"


_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=1.0,user-scalable=no"/>
<title>离谱汽车 · 行程轨迹工作台</title>
<style>
  :root {
    --bg-root: #0f1318;
    --bg-header: #141920;
    --bg-sidebar: #141920;
    --bg-card: rgba(24, 30, 38, 0.94);
    --bg-inset: rgba(255, 255, 255, 0.055);
    --bg-hover: rgba(255, 255, 255, 0.075);
    --bg-selected: rgba(0, 200, 83, 0.13);
    --border-soft: rgba(255, 255, 255, 0.09);
    --border-strong: rgba(255, 255, 255, 0.16);
    --text-main: #f0f3f6;
    --text-sub: #8b95a5;
    --text-muted: #5e6775;
    --accent-green: #00c853;
    --accent-warn: #f59e0b;
    --accent-red: #ef4444;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%; height: 100%; overflow: hidden;
    background: var(--bg-root); color: var(--text-main);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  button, input, textarea { font-family: inherit; color: inherit; }

  /* 密码门禁遮罩 */
  #lockOverlay {
    position: fixed; inset: 0; z-index: 200;
    background: radial-gradient(circle at 50% 25%, #1c2430 0%, #0d1117 75%);
    display: flex; align-items: center; justify-content: center; padding: 20px;
  }
  .lock-card {
    width: 100%; max-width: 400px;
    background: #181e27; border: 1px solid var(--border-strong);
    border-radius: 20px; padding: 28px 26px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.55);
  }
  .lock-title { display: flex; align-items: center; gap: 10px; font-size: 19px; font-weight: 700; margin-bottom: 6px; }
  .lock-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--accent-green); box-shadow: 0 0 10px var(--accent-green); }
  .lock-desc { font-size: 12.5px; color: var(--text-sub); line-height: 1.55; margin-bottom: 20px; }
  .lock-input {
    width: 100%; height: 44px; padding: 0 14px;
    background: rgba(0,0,0,0.28); border: 1px solid var(--border-strong);
    border-radius: 12px; font-size: 14px; outline: none; transition: border-color 0.18s;
  }
  .lock-input:focus { border-color: var(--accent-green); }
  .lock-row { display: flex; align-items: center; justify-content: space-between; margin: 12px 0 18px; font-size: 12.5px; color: var(--text-sub); }
  .lock-row label { display: flex; align-items: center; gap: 7px; cursor: pointer; user-select: none; }
  .lock-btn {
    width: 100%; height: 44px; border: none; border-radius: 12px;
    background: #e6edf3; color: #11161d; font-size: 14px; font-weight: 700;
    cursor: pointer; transition: opacity 0.15s;
  }
  .lock-btn:hover { opacity: 0.92; }
  .lock-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .lock-err { margin-top: 12px; font-size: 12.5px; color: var(--accent-red); min-height: 18px; line-height: 1.45; }

  /* 主工作台骨架 */
  #appShell { display: none; flex-direction: column; width: 100%; height: 100%; }
  #appShell.unlocked { display: flex; }

  /* 顶部总览栏 */
  .topbar {
    min-height: 50px; flex-shrink: 0;
    background: var(--bg-header); border-bottom: 1px solid var(--border-soft);
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 16px; gap: 12px; z-index: 30;
  }
  .brand-left { display: flex; align-items: center; gap: 10px; min-width: 0; flex-shrink: 0; }
  .menu-toggle {
    display: none; background: var(--bg-inset); border: 1px solid var(--border-soft);
    border-radius: 8px; width: 32px; height: 32px; cursor: pointer; align-items: center; justify-content: center; font-size: 15px;
  }
  .status-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accent-green); box-shadow: 0 0 8px rgba(0,200,83,0.75); flex-shrink: 0; }
  .status-dot.paused { background: var(--accent-warn); box-shadow: 0 0 8px rgba(245,158,11,0.65); }
  .brand-name { font-size: 15px; font-weight: 700; white-space: nowrap; letter-spacing: 0.2px; }
  .role-badge {
    font-size: 11px; padding: 2px 8px; border-radius: 999px;
    background: var(--bg-inset); border: 1px solid var(--border-soft); color: var(--text-sub); white-space: nowrap;
  }

  .top-right { display: flex; align-items: center; gap: 14px; overflow-x: auto; scrollbar-width: none; }
  .top-right::-webkit-scrollbar { display: none; }
  .top-stats { display: flex; align-items: center; gap: 12px; font-size: 12.5px; color: var(--text-sub); white-space: nowrap; }
  .top-stats b { color: var(--text-main); font-weight: 700; margin-left: 3px; font-variant-numeric: tabular-nums; }
  .top-live-group, .top-cum-group { display: inline-flex; align-items: center; gap: 12px; }
  .top-stats-divider {
    display: inline-block; width: 1px; height: 14px;
    background: rgba(255, 255, 255, 0.14); flex-shrink: 0;
  }
  .stat-live-loc {
    display: inline-flex; align-items: center; gap: 2px;
    padding: 3px 8px; border-radius: 7px;
    background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-soft);
    transition: background 0.15s, border-color 0.15s;
  }
  .stat-live-loc.clickable { cursor: pointer; }
  .stat-live-loc.clickable:hover { background: rgba(255, 255, 255, 0.10); border-color: var(--border-strong); }
  .stat-live-loc b {
    max-width: 175px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; vertical-align: bottom;
  }
  .stat-tone-charging b { color: #4ade80; }
  .stat-tone-warn b { color: #fbbf24; }
  .stat-tone-alert b { color: #f87171; }
  .stat-tone-active b { color: #e2e8f0; }
  .stat-guard-chip {
    display: inline-flex; align-items: center;
    padding: 2px 8px; border-radius: 6px;
    background: rgba(255, 255, 255, 0.045); border: 1px solid var(--border-soft);
  }
  .stat-guard-chip b { margin-left: 0; font-weight: 600; font-size: 12px; }
  .stat-guard-chip.good { background: rgba(0, 200, 83, 0.09); border-color: rgba(0, 200, 83, 0.28); }
  .stat-guard-chip.good b { color: #4ade80; }
  .stat-guard-chip.warn { background: rgba(245, 158, 11, 0.15); border-color: rgba(245, 158, 11, 0.48); }
  .stat-guard-chip.warn b { color: #fbbf24; }
  .stat-storage-chip {
    padding: 3px 9px; border-radius: 7px;
    background: rgba(0, 200, 83, 0.10); border: 1px solid rgba(0, 200, 83, 0.34);
    cursor: pointer; transition: background 0.15s, border-color 0.15s;
  }
  .stat-storage-chip:hover { background: rgba(0, 200, 83, 0.18); border-color: rgba(0, 200, 83, 0.55); }
  .stat-storage-chip.warn { background: rgba(245, 158, 11, 0.14); border-color: rgba(245, 158, 11, 0.48); }
  .stat-storage-chip.warn b { color: #fbbf24; }
  .top-actions { display: flex; align-items: center; gap: 7px; flex-shrink: 0; }
  .pill-btn {
    height: 30px; padding: 0 11px; border-radius: 8px;
    background: var(--bg-inset); border: 1px solid var(--border-soft);
    font-size: 12px; font-weight: 500; color: var(--text-main);
    cursor: pointer; white-space: nowrap; transition: background 0.15s, border-color 0.15s;
  }
  .pill-btn:hover { background: var(--bg-hover); border-color: var(--border-strong); }

  /* 下方主分栏 */
  .workspace { flex: 1; display: flex; min-height: 0; position: relative; }

  /* 左侧边栏 */
  .sidebar {
    width: 315px; flex-shrink: 0;
    background: var(--bg-sidebar); border-right: 1px solid var(--border-soft);
    display: flex; flex-direction: column; min-height: 0; z-index: 25;
  }
  .side-controls {
    padding: 12px 12px 10px; border-bottom: 1px solid var(--border-soft);
    display: flex; flex-direction: column; gap: 9px; position: relative; z-index: 20;
  }
  .search-box {
    width: 100%; height: 35px; padding: 0 11px;
    background: rgba(255,255,255,0.045); border: 1px solid var(--border-soft);
    border-radius: 9px; font-size: 12.5px; outline: none;
  }
  .search-box:focus { border-color: rgba(255,255,255,0.28); }
  .filter-tabs { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }
  .filter-tabs.has-years { grid-template-columns: 1.24fr 0.92fr 0.92fr 0.92fr; gap: 5px; }
  .filter-tab {
    height: 28px; border-radius: 7px; border: 1px solid transparent;
    background: transparent; color: var(--text-sub); font-size: 12px; cursor: pointer;
    display: flex; align-items: center; justify-content: center; gap: 4px; white-space: nowrap;
  }
  .filter-tab:hover { background: var(--bg-inset); color: var(--text-main); }
  .filter-tab.active {
    background: rgba(0, 200, 83, 0.16); border-color: rgba(0, 200, 83, 0.48);
    color: #4ade80; font-weight: 600;
  }
  .mini-arrow { font-size: 9.5px; opacity: 0.85; line-height: 1; }

  /* 高对比度纯实色跨年下拉账单浮层（不透明防背景杂光干扰，支持 10~20+ 年鼠标滚轮纵向滚动） */
  .year-dropdown {
    position: absolute; left: 12px; right: 12px; top: calc(100% - 2px);
    background: #181f29; border: 1px solid rgba(255, 255, 255, 0.20);
    border-radius: 11px; padding: 5px 5px 6px;
    box-shadow: 0 18px 42px rgba(0, 0, 0, 0.75);
    z-index: 30; display: none;
  }
  .year-dropdown.open { display: block; }
  .yd-title {
    padding: 5px 9px 6px; font-size: 10.5px; color: var(--text-muted);
    border-bottom: 1px solid var(--border-soft); margin-bottom: 3px;
    display: flex; justify-content: space-between; align-items: center;
  }
  .yd-scroll { max-height: 228px; overflow-y: auto; padding-right: 2px; }
  .yd-scroll::-webkit-scrollbar { width: 5px; }
  .yd-scroll::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.22); border-radius: 3px; }
  .yd-item {
    padding: 7px 9px; border-radius: 7px;
    display: flex; align-items: center; justify-content: space-between;
    font-size: 12px; cursor: pointer; font-variant-numeric: tabular-nums;
  }
  .yd-item:hover { background: var(--bg-hover); }
  .yd-item.selected { background: rgba(0, 200, 83, 0.15); color: #4ade80; font-weight: 600; }
  .yd-left { display: flex; align-items: center; gap: 6px; }
  .yd-dot { width: 6px; height: 6px; border-radius: 50%; background: transparent; flex-shrink: 0; }
  .yd-item.selected .yd-dot { background: var(--accent-green); }
  .yd-right { font-size: 11.5px; color: var(--text-sub); }
  .yd-item.selected .yd-right { color: #4ade80; }

  .trip-list { flex: 1; overflow-y: auto; padding-bottom: 16px; }
  .trip-list::-webkit-scrollbar { width: 5px; }
  .trip-list::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.14); border-radius: 3px; }
  .month-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 8px 14px; background: #171d26;
    border-top: 1px solid rgba(255, 255, 255, 0.05);
    border-bottom: 1px solid rgba(255, 255, 255, 0.07);
    cursor: pointer; user-select: none;
    position: sticky; top: 0; z-index: 3; transition: background 0.14s;
  }
  .month-header:hover { background: #1d2530; }
  .mh-left { display: flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 700; color: var(--text-main); }
  .mh-caret { display: inline-block; width: 11px; font-size: 10px; color: var(--text-sub); transition: transform 0.16s ease; }
  .mh-caret.open { transform: rotate(90deg); color: #4ade80; }
  .mh-badge {
    font-size: 10.5px; font-weight: 500; padding: 1px 6px; border-radius: 999px;
    background: rgba(255, 255, 255, 0.06); color: var(--text-sub); font-variant-numeric: tabular-nums;
  }
  .mh-right { font-size: 11.5px; font-weight: 600; color: #4ade80; font-variant-numeric: tabular-nums; }
  .day-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 14px 5px; font-size: 11.5px; color: var(--text-muted);
    background: var(--bg-sidebar); font-variant-numeric: tabular-nums;
  }
  .day-header .today-dot { color: var(--text-main); font-weight: 600; }
  .trip-item {
    padding: 11px 14px; border-bottom: 1px solid rgba(255,255,255,0.045);
    cursor: pointer; transition: background 0.14s; position: relative;
  }
  .trip-item:hover { background: var(--bg-hover); }
  .trip-item.selected { background: rgba(0, 200, 83, 0.12); }
  .trip-item.selected::before {
    content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 3px; background: var(--accent-green);
  }
  .trip-route {
    font-size: 13.5px; font-weight: 600; color: var(--text-main);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-bottom: 5px;
    display: flex; align-items: center; gap: 6px;
  }
  .trip-route .arrow { color: var(--text-muted); font-weight: 400; }
  .live-tag {
    font-size: 10.5px; padding: 1px 6px; border-radius: 999px;
    background: rgba(0,200,83,0.18); color: var(--accent-green); border: 1px solid rgba(0,200,83,0.45); flex-shrink: 0;
  }
  .trip-meta {
    display: flex; align-items: center; flex-wrap: wrap; gap: 4px 7px; font-size: 12px; color: var(--text-sub);
    font-variant-numeric: tabular-nums;
  }
  .trip-dist { color: #4ade80; font-weight: 600; }
  .empty-hint { padding: 36px 18px; text-align: center; font-size: 12.5px; color: var(--text-muted); line-height: 1.6; }

  /* 右侧地图主舞台 */
  .map-stage { flex: 1; position: relative; min-width: 0; background: #e9eef2; overflow: hidden; }
  #mapCanvas { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  #mapCanvas:active { cursor: grabbing; }

  /* 左上角地图缩放与图层工具组 */
  .map-tools {
    position: absolute; top: 14px; left: 14px; z-index: 12;
    display: flex; flex-direction: column; border-radius: 10px; overflow: hidden;
    background: var(--bg-card); border: 1px solid var(--border-strong);
    box-shadow: 0 8px 24px rgba(0,0,0,0.25);
  }
  .map-tool-btn {
    width: 34px; height: 34px; border: none; background: transparent;
    color: var(--text-main); font-size: 17px; font-weight: 600; cursor: pointer;
    border-bottom: 1px solid var(--border-soft); display: flex; align-items: center; justify-content: center;
  }
  .map-tool-btn:last-child { border-bottom: none; }
  .map-tool-btn:hover { background: var(--bg-hover); }
  .map-tool-btn.active { background: rgba(0, 200, 83, 0.18); color: #4ade80; }

  /* 右上角悬浮行程详情卡 */
  .detail-card {
    position: absolute; top: 14px; right: 16px; width: 312px; z-index: 14;
    max-height: calc(100vh - 144px); overflow-y: auto;
    background: var(--bg-card); border: 1px solid var(--border-strong);
    border-radius: 14px; padding: 14px 15px;
    box-shadow: 0 14px 36px rgba(0,0,0,0.34);
    backdrop-filter: blur(8px);
  }
  .detail-card::-webkit-scrollbar { width: 4px; }
  .detail-card::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.16); border-radius: 2px; }
  .detail-card.hidden { display: none; }
  .detail-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
  .detail-title { font-size: 15px; font-weight: 700; }
  .detail-close {
    width: 24px; height: 24px; border: none; border-radius: 6px;
    background: transparent; color: var(--text-sub); font-size: 16px; cursor: pointer;
  }
  .detail-close:hover { background: var(--bg-hover); color: var(--text-main); }
  .detail-route-box {
    background: rgba(255,255,255,0.055); border-radius: 9px;
    padding: 8px 10px; font-size: 12.5px; color: #dbe2eb;
    line-height: 1.45; margin-bottom: 11px; word-break: break-all;
  }
  .detail-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px 10px; margin-bottom: 11px; }
  .metric-lbl { font-size: 11px; color: var(--text-sub); margin-bottom: 2px; white-space: nowrap; }
  .metric-val { font-size: 14.5px; font-weight: 700; font-variant-numeric: tabular-nums; white-space: nowrap; }
  #dtSocUsed { white-space: normal; line-height: 1.24; word-break: break-word; }
  .bat-section { margin-bottom: 11px; }
  .bat-section.hidden { display: none; }
  .ec-section { margin-bottom: 11px; }
  .ec-section.hidden { display: none; }
  .ec-bar-track {
    height: 6px; width: 100%; border-radius: 999px; overflow: hidden;
    background: rgba(255,255,255,0.08); display: flex; gap: 1.5px; margin-bottom: 7px;
  }
  .ec-seg-drive { background: #00c853; height: 100%; transition: width 0.24s ease; }
  .ec-seg-ac { background: #f59e0b; height: 100%; transition: width 0.24s ease; }
  .ec-seg-other { background: #94a3b8; height: 100%; transition: width 0.24s ease; }
  .ec-legend {
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px;
    font-size: 11px; color: var(--text-sub); font-variant-numeric: tabular-nums;
  }
  .ec-legend-item { display: flex; flex-direction: column; gap: 1px; }
  .ec-legend-lbl { display: flex; align-items: center; gap: 4px; font-size: 10.5px; color: var(--text-sub); }
  .ec-legend-val { font-size: 12.5px; font-weight: 700; color: var(--text-main); white-space: nowrap; }
  .ec-legend-pct { font-size: 10.5px; font-weight: 500; color: var(--text-muted); margin-left: 3px; }
  .bat-divider {
    display: flex; align-items: center; gap: 8px; margin: 2px 0 9px;
    font-size: 11px; color: var(--text-muted); letter-spacing: 0.4px;
  }
  .bat-divider::before, .bat-divider::after {
    content: ""; flex: 1; height: 1px; background: var(--border-soft);
  }
  .thermal-badge {
    font-size: 10px; padding: 1px 6px; border-radius: 999px;
    background: rgba(245, 158, 11, 0.16); color: var(--accent-warn);
    border: 1px solid rgba(245, 158, 11, 0.42); font-weight: 600;
  }
  .thermal-badge.hidden { display: none; }
  .bat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 9px 12px; margin-bottom: 9px; }
  .bat-spark-wrap {
    background: rgba(255,255,255,0.035); border: 1px solid var(--border-soft);
    border-radius: 9px; padding: 6px 8px 5px; margin-bottom: 8px;
  }
  .bat-spark-Wrap-hidden { display: none; }
  .bat-spark-head {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 10.5px; color: var(--text-sub); margin-bottom: 4px;
    font-variant-numeric: tabular-nums;
  }
  .spark-legend { display: flex; align-items: center; gap: 8px; }
  .spark-dot { display: inline-block; width: 6px; height: 6px; border-radius: 50%; margin-right: 3px; vertical-align: middle; }
  #dtSparkCanvas { width: 100%; height: 48px; display: block; cursor: ew-resize; touch-action: none; }
  .bat-live-box {
    background: rgba(255,255,255,0.055); border: 1px solid rgba(255,255,255,0.07);
    border-radius: 10px; padding: 8px 9px;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .bat-live-grid {
    flex: 1; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 5px 6px; font-size: 11px; color: var(--text-sub);
    font-variant-numeric: tabular-nums; white-space: nowrap;
  }
  .bat-live-grid b { color: var(--text-main); font-weight: 700; margin-left: 2px; }
  .bat-live-grid b.regen { color: #4ade80; }
  .bat-replay-btn {
    border: 1px solid rgba(0, 200, 83, 0.45); background: rgba(0, 200, 83, 0.14);
    color: #4ade80; border-radius: 7px; padding: 5px 8px; font-size: 11.5px;
    font-weight: 700; cursor: pointer; flex-shrink: 0; transition: background 0.14s;
  }
  .bat-replay-btn:hover { background: rgba(0, 200, 83, 0.24); }
  .detail-foot {
    padding-top: 9px; border-top: 1px solid var(--border-soft);
    display: flex; align-items: center; justify-content: space-between;
    font-size: 11.5px; color: var(--text-muted);
  }
  .del-link { background: none; border: none; color: var(--text-muted); font-size: 11.5px; cursor: pointer; }
  .del-link:hover { color: var(--accent-red); }
  .diag-link {
    background: none; border: none; color: #7dd3fc; font-size: 11.5px; font-weight: 600;
    cursor: pointer; padding: 0; margin-right: 10px;
  }
  .diag-link:hover { color: #bae6fd; text-decoration: underline; }
  .diag-toolbar {
    display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 8px; margin-bottom: 10px;
  }
  .diag-pills { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; }
  .diag-pill {
    height: 28px; padding: 0 11px; border-radius: 999px;
    border: 1px solid var(--border-soft); background: var(--bg-inset);
    color: var(--text-sub); font-size: 12px; cursor: pointer;
  }
  .diag-pill.active {
    background: rgba(0,200,83,0.18); border-color: rgba(0,200,83,0.55);
    color: #4ade80; font-weight: 700;
  }
  .diag-kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
    gap: 8px; margin-bottom: 10px;
  }
  .diag-kpi {
    background: var(--bg-inset); border: 1px solid var(--border-soft);
    border-radius: 10px; padding: 8px 10px;
  }
  .diag-kpi .k-l { font-size: 11px; color: var(--text-sub); }
  .diag-kpi .k-v { font-size: 15px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .diag-table-wrap {
    max-height: 52vh; overflow: auto; border: 1px solid var(--border-soft);
    border-radius: 10px; background: rgba(0,0,0,0.22);
  }
  .diag-table {
    width: 100%; border-collapse: collapse; font-size: 11.5px;
    font-variant-numeric: tabular-nums; white-space: nowrap;
  }
  .diag-table th {
    position: sticky; top: 0; background: #1c2128; color: var(--text-sub);
    text-align: left; padding: 7px 9px; border-bottom: 1px solid var(--border-soft);
    font-weight: 600; z-index: 1;
  }
  .diag-table td {
    padding: 6px 9px; border-bottom: 1px solid rgba(255,255,255,0.045); color: var(--text-main);
  }
  .diag-table tr:hover td { background: rgba(255,255,255,0.035); }
  .dg-tag {
    display: inline-block; padding: 1px 6px; border-radius: 5px;
    font-size: 10.5px; font-weight: 600;
  }
  .dg-good { background: rgba(0,200,83,0.16); color: #4ade80; }
  .dg-pre  { background: rgba(56,189,248,0.16); color: #7dd3fc; }
  .dg-warn { background: rgba(245,158,11,0.18); color: #fbbf24; }
  .dg-err  { background: rgba(239,68,68,0.20); color: #fca5a5; }
  .dg-idle { background: rgba(255,255,255,0.07); color: var(--text-sub); }

  /* 底部悬浮回放控制坞 */
  .playback-dock {
    position: absolute; left: 18px; right: 18px; bottom: 16px; z-index: 14;
    max-width: 960px; margin: 0 auto;
    background: var(--bg-card); border: 1px solid var(--border-strong);
    border-radius: 14px; padding: 9px 14px;
    display: flex; align-items: center; gap: 12px;
    box-shadow: 0 14px 36px rgba(0,0,0,0.35); backdrop-filter: blur(8px);
  }
  .playback-dock.hidden { display: none; }
  .play-btn {
    width: 36px; height: 36px; border-radius: 50%; border: none; flex-shrink: 0;
    background: var(--accent-green); color: #0b140e; font-size: 14px; font-weight: 700; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
  }
  .play-btn:hover { opacity: 0.92; }
  .timeline-wrap { flex: 1; display: flex; flex-direction: column; gap: 3px; min-width: 90px; }
  #scrubRange { width: 100%; accent-color: var(--accent-green); cursor: pointer; height: 4px; }
  .time-row { display: flex; justify-content: space-between; font-size: 11px; color: var(--text-sub); font-variant-numeric: tabular-nums; }
  .live-readout { display: flex; align-items: center; gap: 12px; font-size: 12px; color: var(--text-sub); white-space: nowrap; font-variant-numeric: tabular-nums; }
  .live-readout b { color: var(--text-main); font-size: 13px; margin-left: 3px; }
  .speed-pills { display: flex; align-items: center; gap: 4px; flex-shrink: 0; }
  .spd-pill {
    height: 26px; padding: 0 8px; border-radius: 6px; border: 1px solid transparent;
    background: transparent; color: var(--text-sub); font-size: 11.5px; cursor: pointer;
  }
  .spd-pill:hover { background: var(--bg-inset); color: var(--text-main); }
  .spd-pill.active { background: rgba(0,200,83,0.18); border-color: rgba(0,200,83,0.52); color: #4ade80; font-weight: 700; }

  .map-toast {
    position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
    background: var(--bg-card); border: 1px solid var(--border-strong);
    padding: 12px 20px; border-radius: 12px; font-size: 13px; color: var(--text-sub);
    pointer-events: none; z-index: 11; display: none;
  }

  /* 高对比度实色弹窗（严格遵循设计规范：弹窗不透明防背景杂光干扰阅读） */
  .modal-backdrop {
    position: fixed; inset: 0; z-index: 120;
    background: rgba(0, 0, 0, 0.62);
    display: none; align-items: center; justify-content: center; padding: 18px;
  }
  .modal-backdrop.open { display: flex; }
  .modal-box {
    width: 100%; max-width: 720px; max-height: 84vh;
    background: #171c24; border: 1px solid var(--border-strong);
    border-radius: 18px; display: flex; flex-direction: column; overflow: hidden;
    box-shadow: 0 24px 64px rgba(0,0,0,0.65);
  }
  .modal-header {
    padding: 15px 20px; border-bottom: 1px solid var(--border-soft);
    display: flex; align-items: center; justify-content: space-between;
  }
  .modal-header h3 { font-size: 15.5px; font-weight: 700; }
  .modal-body { padding: 16px 20px; overflow-y: auto; font-size: 13px; line-height: 1.55; }
  .data-table { width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }
  .data-table th { text-align: left; padding: 9px 10px; color: var(--text-sub); border-bottom: 1px solid var(--border-strong); font-weight: 600; }
  .data-table td { padding: 9px 10px; border-bottom: 1px solid var(--border-soft); }
  .tag-fast { color: var(--accent-warn); font-weight: 600; }
  .tag-slow { color: var(--accent-green); font-weight: 600; }

  .admin-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 13px; }
  .storage-panel {
    background: #12171f; border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 12px; padding: 12px 14px; margin-bottom: 13px;
    display: flex; flex-direction: column; gap: 10px;
  }
  .sp-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12.5px; flex-wrap: wrap; }
  .sp-title { font-weight: 700; color: var(--text-main); display: flex; align-items: center; gap: 7px; }
  .sp-sub-tag {
    font-size: 10.5px; font-weight: 500; padding: 1px 7px; border-radius: 999px;
    background: rgba(255, 255, 255, 0.06); color: var(--text-sub);
  }
  .sp-pct { font-size: 12px; font-weight: 700; color: #4ade80; font-variant-numeric: tabular-nums; }
  .sp-pct.warn { color: var(--accent-warn); }
  .sp-bar-track {
    height: 7px; width: 100%; border-radius: 999px;
    background: rgba(255, 255, 255, 0.08); overflow: hidden; display: flex;
  }
  .sp-bar-db { background: var(--accent-green); height: 100%; transition: width 0.24s ease; }
  .sp-bar-other { background: rgba(255, 255, 255, 0.28); height: 100%; transition: width 0.24s ease; }
  .sp-bar-other.warn { background: var(--accent-warn); }
  .sp-metrics { display: grid; grid-template-columns: repeat(4, 1fr); gap: 9px; font-variant-numeric: tabular-nums; }
  .spm-item {
    background: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 9px; padding: 8px 10px; display: flex; flex-direction: column; gap: 2px; min-width: 0;
  }
  .spm-lbl { font-size: 11px; color: var(--text-sub); display: flex; align-items: center; gap: 4px; white-space: nowrap; }
  .spm-dot { width: 6px; height: 6px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .spm-val { font-size: 14px; font-weight: 700; color: var(--text-main); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .spm-val.good { color: #4ade80; }
  .spm-val.warn { color: #fbbf24; }
  .spm-hint { font-size: 10.5px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  @media (max-width: 640px) { .sp-metrics { grid-template-columns: repeat(2, 1fr); } }
  .cfg-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 9px; font-variant-numeric: tabular-nums; }
  @media (max-width: 600px) { .cfg-grid { grid-template-columns: 1fr; } }
  .cfg-item {
    background: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 9px; padding: 8px 10px; display: flex; flex-direction: column; gap: 4px;
  }
  .cfg-lbl { font-size: 11.5px; font-weight: 600; color: var(--text-main); display: flex; justify-content: space-between; gap: 6px; }
  .cfg-lim { font-size: 10.5px; font-weight: 500; color: var(--text-sub); }
  .cfg-input {
    width: 100%; height: 31px; border-radius: 7px; border: 1px solid rgba(255, 255, 255, 0.14);
    background: #0d1117; color: var(--text-main); padding: 0 9px; font-size: 12.5px;
    font-family: Consolas, Monaco, monospace; outline: none;
  }
  .cfg-input:focus { border-color: rgba(0, 200, 83, 0.65); }
  .cfg-input.invalid { border-color: #ef4444 !important; background: rgba(239, 68, 68, 0.10); color: #fca5a5; }
  .cfg-time-row { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 6px; }
  .cfg-status-msg { font-size: 11.5px; line-height: 1.45; padding: 6px 9px; border-radius: 8px; }
  .cfg-status-msg.ok { background: rgba(0, 200, 83, 0.10); color: #4ade80; border: 1px solid rgba(0, 200, 83, 0.28); }
  .cfg-status-msg.err { background: rgba(239, 68, 68, 0.12); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.35); }
  .admin-pre {
    background: #0d1117; border: 1px solid var(--border-soft); border-radius: 10px;
    padding: 12px; font-family: Consolas, Monaco, monospace; font-size: 12px;
    max-height: 230px; overflow: auto; white-space: pre-wrap; word-break: break-all; color: #c9d1d9;
  }
  .import-box { margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--border-soft); display: flex; flex-direction: column; gap: 8px; }

  @media (max-width: 1580px) and (min-width: 821px) {
    .topbar { flex-wrap: wrap; padding: 7px 16px; row-gap: 6px; }
    .top-right { display: contents; }
    .brand-left { order: 1; }
    .top-actions { order: 2; margin-left: auto; }
    .top-stats {
      order: 3; width: 100%; padding-top: 6px;
      border-top: 1px solid rgba(255, 255, 255, 0.06);
      flex-wrap: wrap; row-gap: 5px; justify-content: space-between;
    }
    .stat-live-loc b { max-width: 240px; }
  }

  @media (max-width: 820px) {
    .menu-toggle { display: flex; }
    .top-stats { display: none; }
    .sidebar {
      position: absolute; left: 0; top: 0; bottom: 0;
      transform: translateX(-100%); transition: transform 0.22s ease;
      box-shadow: 12px 0 32px rgba(0,0,0,0.5);
    }
    .sidebar.mobile-open { transform: translateX(0); }
    .detail-card { width: 268px; max-height: calc(100vh - 130px); padding: 12px; top: 10px; right: 10px; }
    .bat-live-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .live-readout { display: none; }
    .playback-dock { left: 10px; right: 10px; bottom: 10px; padding: 8px 10px; gap: 8px; }
  }
</style>
</head>
<body>

<!-- 1. 首屏微晶密码门禁（未验证 API_SECRET 前页面零车辆与行程数据） -->
<div id="lockOverlay"__LOCK_OVERLAY_ATTRS__>
  <div class="lock-card">
    <div class="lock-title">
      <span class="lock-dot"></span>
      <span>离谱汽车 · 行程轨迹工作台</span>
    </div>
    <div class="lock-desc">
      私有云端采集节点（__PLATFORM_BADGE__）。所有行车路线与充电账单均受 <code>API_SECRET</code> 加密保护，请输入管理密码解锁看板。
    </div>
    <form id="unlockForm">
      <input id="secretField" class="lock-input" type="password" autocomplete="current-password" placeholder="请输入管理密码 (API_SECRET)" required />
      <div class="lock-row">
        <label><input id="rememberChk" type="checkbox" checked /> 本机浏览器记住解锁状态</label>
        <span>只读安全采集</span>
      </div>
      <button id="unlockBtn" class="lock-btn" type="submit">解锁进入工作台</button>
      <div id="lockErr" class="lock-err"></div>
    </form>
  </div>
</div>

<!-- 2. 解锁后主工作台 -->
<div id="appShell"__APP_SHELL_ATTRS__>
  <header class="topbar">
    <div class="brand-left">
      <button id="menuBtn" class="menu-toggle" type="button" title="展开/收起行程列表">☰</button>
      <span id="pollerDot" class="status-dot"></span>
      <span class="brand-name">行程轨迹</span>
      <span id="roleBadge" class="role-badge">连接中...</span>
    </div>
    <div class="top-right">
      <div class="top-stats">
        <div id="liveVehicleStats" class="top-live-group" style="display:none;">
          <span id="statLocChip" class="stat-live-loc" title="车辆实时位置">📍 <b id="statLiveLoc">--</b></span>
          <span id="statLiveSocWrap"><span id="statLiveSocLbl">电量</span> <b id="statLiveSoc">--</b></span>
          <span id="statLiveTempWrap" style="display:none;">车内 <b id="statLiveTemp">--</b></span>
          <span id="statLiveOdoWrap" style="display:none;">总里程 <b id="statLiveOdo">--</b></span>
          <span id="statLiveGuardWrap" class="stat-guard-chip" style="display:none;"><b id="statLiveGuard">--</b></span>
          <i class="top-stats-divider" aria-hidden="true"></i>
        </div>
        <div class="top-cum-group">
          <span title="云端已采集记录的行程总次数与累计轨迹里程">行程 <b id="statTrips">0 次 / 0.0 km</b></span>
          <span title="本月已采集记录的行程轨迹里程">本月 <b id="statMonthKm">0.0 km</b></span>
          <span>充电 <b id="statCharge">-</b></span>
          <span id="statStorageWrap" class="stat-storage-chip" style="display:none;" title="点击查看存储空间详情">存储 <b id="statStorage">-</b></span>
        </div>
      </div>
      <div class="top-actions">
        <button id="btnChargeModal" class="pill-btn" type="button">充电记录</button>
        <button id="btnHealthModal" class="pill-btn" type="button">驻车/健康</button>
        <button id="btnDiagModal" class="pill-btn" type="button" title="查看或导出脱敏采集诊断日志">采集日志</button>
        <button id="btnAdminModal" class="pill-btn" type="button">运维管理</button>
        <button id="btnRefresh" class="pill-btn" type="button">刷新</button>
        <button id="btnLock" class="pill-btn" type="button" title="清除本机解锁缓存并锁屏">锁屏</button>
      </div>
    </div>
  </header>

  <div class="workspace">
    <!-- 左侧行程列表 -->
    <aside id="sidebar" class="sidebar">
      <div id="sideControls" class="side-controls">
        <input id="searchInput" class="search-box" type="search" placeholder="搜索地名 / 日期（如 2026-12 或 12月17日）" />
        <div class="filter-tabs" id="rangeTabs">
          <button id="btnAllYears" class="filter-tab active" data-days="0" type="button">全部</button>
          <button class="filter-tab" data-days="1" type="button">今天</button>
          <button class="filter-tab" data-days="7" type="button">7 天</button>
          <button class="filter-tab" data-days="30" type="button">30 天</button>
        </div>
        <div id="yearDropdown" class="year-dropdown" role="menu"></div>
      </div>
      <div id="tripList" class="trip-list"></div>
    </aside>

    <!-- 右侧高德矢量地图与回放舞台 -->
    <main class="map-stage">
      <canvas id="mapCanvas"></canvas>

      <div class="map-tools">
        <button id="btnZoomIn" class="map-tool-btn" type="button" title="放大">+</button>
        <button id="btnZoomOut" class="map-tool-btn" type="button" title="缩小">−</button>
        <button id="btnFit" class="map-tool-btn" type="button" title="居中适配整段轨迹" style="font-size:14px;">⊡</button>
        <button id="btnFollowCar" class="map-tool-btn" type="button" title="回放时镜头自动跟随车辆" style="font-size:13px;">➤</button>
        <button id="btnMapTheme" class="map-tool-btn" type="button" title="切换浅色/深色地图底图" style="font-size:13px;">☀</button>
      </div>

      <div id="mapToast" class="map-toast">正在加载轨迹点...</div>

      <!-- 右上角悬浮行程详情卡 -->
      <section id="detailCard" class="detail-card hidden">
        <div class="detail-head">
          <div id="dtTitle" class="detail-title">--:-- 的行程</div>
          <button id="dtClose" class="detail-close" type="button" title="收起详情卡">×</button>
        </div>
        <div id="dtRoute" class="detail-route-box">-- → --</div>
        <div class="detail-grid">
          <div><div class="metric-lbl">里程</div><div id="dtDist" class="metric-val">-- km</div></div>
          <div><div class="metric-lbl">时长</div><div id="dtDur" class="metric-val">-- 分钟</div></div>
          <div><div class="metric-lbl">平均速度</div><div id="dtAvgSpd" class="metric-val">-- km/h</div></div>
          <div><div class="metric-lbl">最高速度</div><div id="dtMaxSpd" class="metric-val">-- km/h</div></div>
          <div><div id="dtEnergyLbl" class="metric-lbl">消耗电量</div><div id="dtSocUsed" class="metric-val">--</div></div>
          <div><div class="metric-lbl">轨迹点</div><div id="dtPts" class="metric-val">--</div></div>
        </div>

        <!-- 原厂三项分路能耗构成（行车 / 空调 / 其他 度电与占比条） -->
        <div id="dtEcSection" class="ec-section hidden">
          <div class="bat-divider"><span id="dtEcTitle">能耗构成</span></div>
          <div class="ec-bar-track">
            <div id="dtEcSegDrive" class="ec-seg-drive" style="width:70%;"></div>
            <div id="dtEcSegAc" class="ec-seg-ac" style="width:15%;"></div>
            <div id="dtEcSegOther" class="ec-seg-other" style="width:15%;"></div>
          </div>
          <div class="ec-legend">
            <div class="ec-legend-item">
              <span class="ec-legend-lbl"><i class="spark-dot" style="background:#00c853;"></i>行车</span>
              <div class="ec-legend-val"><span id="dtEcDriveVal">--</span><span id="dtEcDrivePct" class="ec-legend-pct"></span></div>
            </div>
            <div class="ec-legend-item">
              <span class="ec-legend-lbl"><i class="spark-dot" style="background:#f59e0b;"></i>空调</span>
              <div class="ec-legend-val"><span id="dtEcAcVal">--</span><span id="dtEcAcPct" class="ec-legend-pct"></span></div>
            </div>
            <div class="ec-legend-item">
              <span class="ec-legend-lbl"><i class="spark-dot" style="background:#94a3b8;"></i>其他</span>
              <div class="ec-legend-val"><span id="dtEcOtherVal">--</span><span id="dtEcOtherPct" class="ec-legend-pct"></span></div>
            </div>
          </div>
        </div>

        <!-- 电池与热管理统计 + 迷你趋势曲线 + 回放实时电驱读数（旧行程无采样数据时自动隐藏） -->
        <div id="dtBatterySection" class="bat-section hidden">
          <div class="bat-divider">
            <span>电池与热管理</span>
            <span id="dtThermalBadge" class="thermal-badge hidden">预热激活</span>
          </div>
          <div class="bat-grid">
            <div><div class="metric-lbl">电压 均值</div><div id="dtVoltStat" class="metric-val">-- V</div></div>
            <div><div class="metric-lbl">电流 均值/峰</div><div id="dtCurrStat" class="metric-val">-- A</div></div>
            <div><div class="metric-lbl">电池温度 区间</div><div id="dtBatTempStat" class="metric-val">-- °C</div></div>
            <div><div class="metric-lbl">座舱温度 区间</div><div id="dtCabinTempStat" class="metric-val">-- °C</div></div>
          </div>
          <div id="dtSparkWrap" class="bat-spark-wrap">
            <div class="bat-spark-head">
              <span class="spark-legend">
                <span><i class="spark-dot" style="background:#00c853;"></i>功率</span>
                <span><i class="spark-dot" style="background:#f59e0b;"></i>电池温</span>
              </span>
              <span id="dtPwrPeakTxt">峰值 -- kW</span>
            </div>
            <canvas id="dtSparkCanvas" title="拖动曲线游标可联动定位地图轨迹点"></canvas>
          </div>
          <div class="bat-live-box">
            <div class="bat-live-grid">
              <span>电压 <b id="dtLiveVolt">--</b></span>
              <span>电流 <b id="dtLiveCurr">--</b></span>
              <span>功率 <b id="dtLivePwr">--</b></span>
              <span>电池 <b id="dtLiveBatTemp">--</b></span>
              <span>座舱 <b id="dtLiveCabinTemp">--</b></span>
              <span>时刻 <b id="dtLiveClock">--:--</b></span>
            </div>
            <button id="dtInlinePlayBtn" class="bat-replay-btn" type="button">回放</button>
          </div>
        </div>

        <div class="detail-foot">
          <span id="dtVin">车辆 --</span>
          <div style="display:flex;align-items:center;">
            <button id="dtDiagBtn" class="diag-link" type="button" title="截取本段行程出发前15分钟至结束后5分钟的脱敏采集诊断日志">🩺 诊断日志</button>
            <button id="dtDeleteBtn" class="del-link" type="button">删除记录</button>
          </div>
        </div>
      </section>

      <!-- 底部动态回放控制坞 -->
      <section id="playbackDock" class="playback-dock hidden">
        <button id="btnPlay" class="play-btn" type="button" title="播放/暂停轨迹回放">▶</button>
        <div class="timeline-wrap">
          <input id="scrubRange" type="range" min="0" max="1000" value="0" />
          <div class="time-row">
            <span id="timeCur">00:00</span>
            <span id="timeTotal">00:00</span>
          </div>
        </div>
        <div class="live-readout">
          <span>速度 <b id="liveSpd">0 km/h</b></span>
          <span>SOC <b id="liveSoc">--%</b></span>
          <span id="livePwrWrap" style="display:none;">功率 <b id="livePwr">-- kW</b></span>
          <span id="liveBatTempWrap" style="display:none;">电池 <b id="liveBatTemp">--°C</b></span>
        </div>
        <div class="speed-pills" id="speedPills">
          <button class="spd-pill" data-rate="5" type="button">×5</button>
          <button class="spd-pill" data-rate="15" type="button">×15</button>
          <button class="spd-pill active" data-rate="30" type="button">×30</button>
          <button class="spd-pill" data-rate="60" type="button">×60</button>
        </div>
      </section>
    </main>
  </div>
</div>

<!-- 3. 充电记录弹窗 -->
<div id="chargeModal" class="modal-backdrop">
  <div class="modal-box">
    <div class="modal-header">
      <h3>⚡ 充电记录账本（含云端 5 分钟分时功率切片统计）</h3>
      <button class="detail-close" data-close="chargeModal" type="button">×</button>
    </div>
    <div id="chargeModalBody" class="modal-body">加载中...</div>
  </div>
</div>

<!-- 4. 驻车掉电与胎压电池健康弹窗 -->
<div id="healthModal" class="modal-backdrop">
  <div class="modal-box">
    <div class="modal-header">
      <h3>🛡️ 驻车待机/哨兵掉电 & 每日胎压温控快照</h3>
      <button class="detail-close" data-close="healthModal" type="button">×</button>
    </div>
    <div id="healthModalBody" class="modal-body">加载中...</div>
  </div>
</div>

<!-- 5. 运维管理弹窗 -->
<div id="adminModal" class="modal-backdrop">
  <div class="modal-box">
    <div class="modal-header">
      <h3>⚙️ 采集节点运行状态与运维管理</h3>
      <button class="detail-close" data-close="adminModal" type="button">×</button>
    </div>
    <div class="modal-body">
      <div class="admin-actions">
        <button id="admRefresh" class="pill-btn" type="button">刷新状态</button>
        <button id="admPollOnce" class="pill-btn" type="button">立即采样一次</button>
        <button id="admPause" class="pill-btn" type="button">暂停采集</button>
        <button id="admResume" class="pill-btn" type="button">恢复采集</button>
        <button id="admClearAuth" class="pill-btn" type="button" style="color:#fca5a5;">清空云端凭据</button>
      </div>
      <div id="admOtaPanel" class="storage-panel">
        <div class="sp-head" style="flex-wrap:wrap;gap:8px;">
          <div class="sp-title">
            <span>🔄 GitHub 自动热更新</span>
            <span id="admOtaVerTag" class="sp-sub-tag">v--</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <button id="admOtaToggleBtn" class="pill-btn" style="height:26px;font-size:11.5px;padding:0 10px;" type="button">自动热更：开启</button>
            <button id="admOtaCheckBtn" class="pill-btn" style="height:26px;font-size:11.5px;padding:0 11px;background:rgba(0,200,83,0.18);border-color:rgba(0,200,83,0.55);color:#4ade80;font-weight:700;" type="button">立即检查并更新</button>
          </div>
        </div>
        <div id="admOtaMsg" style="font-size:12px;color:var(--text-main);margin-top:6px;line-height:1.45;">
          每 30 分钟自动对比 GitHub 发布仓版本，低于最新版时自动拉取 SHA-256 校验并无感热更。
        </div>
        <div id="admOtaSub" style="font-size:11px;color:var(--text-sub);margin-top:4px;line-height:1.4;">
          仓库：-- · 上次检查：尚未执行
        </div>
      </div>
      <div id="admPollerCfgPanel" class="storage-panel">
        <div class="sp-head">
          <div class="sp-title">
            <span>⏱️ 采集频率与防风控时段设置</span>
            <span id="admCfgSourceTag" class="sp-sub-tag">默认推荐</span>
          </div>
          <span id="admCfgBudgetBadge" class="sp-pct">预估静置 ~870 次/天（上限 ≤1200）</span>
        </div>
        <div class="cfg-grid">
          <div class="cfg-item">
            <div class="cfg-lbl"><span>行车中采集间隔 (秒)</span><span class="cfg-lim">安全 ≥10 ~ 120s</span></div>
            <input id="cfgDrivingSec" class="cfg-input" type="number" min="10" max="120" step="1" value="15" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>解锁/开门/空调预备 (秒)</span><span class="cfg-lim">≥15 ~ 180s 且 ≥行车</span></div>
            <input id="cfgPreDriveSec" class="cfg-input" type="number" min="15" max="180" step="1" value="20" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>上电待命/停稳缓冲 (秒)</span><span class="cfg-lim">≥20 ~ 300s 且 ≥预备</span></div>
            <input id="cfgStandbySec" class="cfg-input" type="number" min="20" max="300" step="1" value="30" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>充电中采样间隔 (秒)</span><span class="cfg-lim">安全 ≥60 ~ 600s</span></div>
            <input id="cfgChargingSec" class="cfg-input" type="number" min="60" max="600" step="1" value="90" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>日间停车休眠间隔 (秒)</span><span class="cfg-lim">安全 ≥60 ~ 1800s</span></div>
            <input id="cfgParkedSec" class="cfg-input" type="number" min="60" max="1800" step="1" value="90" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>夜间静默休眠间隔 (秒)</span><span class="cfg-lim">≥120 ~ 3600s 且 ≥日间</span></div>
            <input id="cfgNightParkedSec" class="cfg-input" type="number" min="120" max="3600" step="1" value="180" />
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>夜间静默时段 (北京时间)</span><span class="cfg-lim">跨度强制 ≥3h ~ 12h</span></div>
            <div class="cfg-time-row">
              <input id="cfgNightStart" class="cfg-input" type="time" value="00:30" />
              <span style="color:var(--text-sub);font-size:11.5px;">至</span>
              <input id="cfgNightEnd" class="cfg-input" type="time" value="05:00" />
            </div>
          </div>
          <div class="cfg-item">
            <div class="cfg-lbl"><span>随机抖动 (%) / 挂P结单缓冲 (分)</span><span class="cfg-lim">抖动 ≥10% · 缓冲 2~60m</span></div>
            <div class="cfg-time-row">
              <input id="cfgJitterPct" class="cfg-input" type="number" min="10" max="35" step="1" value="15" title="驻车随机抖动百分比 (10%~35%)" />
              <span style="color:var(--text-sub);font-size:11px;">% /</span>
              <input id="cfgParkFinishMin" class="cfg-input" type="number" min="2" max="60" step="1" value="30" title="挂P挡未锁车结单缓冲分钟 (2~60分钟)" />
            </div>
          </div>
        </div>
        <div id="admCfgValidationMsg" class="cfg-status-msg ok">
          🔒 防封安全护栏已启用：低于安全下限或全天预估静置请求超 1200 次将被自动拦截禁止保存。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;">
          <button id="admCfgResetBtn" class="pill-btn" style="height:29px;font-size:12px;" type="button">恢复默认推荐值</button>
          <button id="admCfgSaveBtn" class="pill-btn" style="height:29px;font-size:12px;padding:0 13px;background:rgba(0,200,83,0.18);border-color:rgba(0,200,83,0.55);color:#4ade80;font-weight:700;" type="button">保存并立即生效</button>
        </div>
      </div>
      <div id="admStoragePanel" class="storage-panel" style="display:none;">
        <div class="sp-head">
          <div class="sp-title">
            <span>存储空间状态</span>
            <span id="admSpBackend" class="sp-sub-tag">SQLite 持久盘</span>
          </div>
          <div id="admSpPct" class="sp-pct">--</div>
        </div>
        <div id="admSpBarWrap" class="sp-bar-track">
          <div id="admSpBarDb" class="sp-bar-db" style="width:0%;"></div>
          <div id="admSpBarOther" class="sp-bar-other" style="width:0%;"></div>
        </div>
        <div class="sp-metrics">
          <div class="spm-item">
            <div class="spm-lbl"><span class="spm-dot" style="background:#00c853;"></span>轨迹库数据</div>
            <div id="admSpDbVal" class="spm-val">--</div>
            <div id="admSpDbHint" class="spm-hint">--</div>
          </div>
          <div class="spm-item">
            <div class="spm-lbl"><span class="spm-dot" style="background:rgba(255,255,255,0.35);"></span>磁盘总已用</div>
            <div id="admSpUsedVal" class="spm-val">--</div>
            <div id="admSpTotalHint" class="spm-hint">--</div>
          </div>
          <div class="spm-item">
            <div class="spm-lbl">磁盘可用空间</div>
            <div id="admSpFreeVal" class="spm-val good">--</div>
            <div id="admSpFreeHint" class="spm-hint">--</div>
          </div>
          <div class="spm-item">
            <div class="spm-lbl">预计可继续记录</div>
            <div id="admSpEstYears" class="spm-val">--</div>
            <div class="spm-hint">按日均 1h 约 18MB/年</div>
          </div>
        </div>
      </div>
      <pre id="admOutput" class="admin-pre">点击上方按钮查看实时脱敏状态...</pre>
      <div class="import-box">
        <div style="font-size:12.5px;font-weight:600;color:var(--text-sub);">手动导入 / 更新零跑登录凭据（日常推荐直接在手机 App 点「同步凭据」）</div>
        <input id="admRawAuth" class="lock-input" style="height:36px;font-size:12.5px;" type="password" placeholder='{"accountId":"...","token":"...","refreshToken":"..."}' />
        <div style="display:flex;gap:8px;">
          <input id="admPhone" class="lock-input" style="height:36px;font-size:12.5px;" type="password" placeholder="手机号（可选）" />
          <input id="admVin" class="lock-input" style="height:36px;font-size:12.5px;" type="text" placeholder="指定 VIN（可选，默认首辆车）" />
          <button id="admImportBtn" class="pill-btn" style="height:36px;padding:0 16px;font-weight:600;" type="button">导入验证</button>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- 6. 采集诊断日志弹窗（自动隐私脱敏：不含原始经纬度与完整 VIN，支持一键复制或下载 .log 发给开发者排查） -->
<div id="diagModal" class="modal-backdrop">
  <div class="modal-box" style="max-width:980px;">
    <div class="modal-header">
      <h3 id="diagModalTitle">🩺 采集诊断日志（已自动隐私脱敏 · 保留最近 72 小时）</h3>
      <button class="detail-close" data-close="diagModal" type="button">×</button>
    </div>
    <div class="modal-body">
      <div class="diag-toolbar">
        <div class="diag-pills" id="diagRangePills">
          <button id="diagTripPill" class="diag-pill" data-mode="trip" type="button" style="display:none;">本段行程 (-15m~+5m)</button>
          <button class="diag-pill" data-mode="1" type="button">近 1 小时</button>
          <button class="diag-pill active" data-mode="6" type="button">近 6 小时</button>
          <button class="diag-pill" data-mode="24" type="button">近 24 小时</button>
          <button class="diag-pill" data-mode="72" type="button">近 72 小时</button>
          <label style="display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--text-sub);margin-left:6px;cursor:pointer;">
            <input id="diagAbnormalOnly" type="checkbox" style="accent-color:var(--accent-green);" />
            <span>仅看异常/拒点/起止</span>
          </label>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <button id="diagRefreshBtn" class="pill-btn" type="button">刷新</button>
          <button id="diagClearBtn" class="pill-btn" style="color:#fca5a5;border-color:rgba(248,113,113,0.32);" type="button">清空日志</button>
          <button id="diagCopyBtn" class="pill-btn" style="background:rgba(0,200,83,0.18);border-color:rgba(0,200,83,0.55);color:#4ade80;font-weight:700;" type="button">📋 一键复制日志</button>
          <button id="diagDownloadBtn" class="pill-btn" type="button">⬇ 下载 .log</button>
        </div>
      </div>
      <div id="diagNoticeBar" style="font-size:11.5px;color:var(--text-sub);margin-bottom:8px;">
        提示：日志已自动隐藏完整 VIN 且完全不含任何经纬度坐标（仅保留位移米数、车速、挡位与拒点原因码），可安全复制发送排查。
      </div>
      <div class="diag-kpis">
        <div class="diag-kpi"><div class="k-l">时间窗事件数</div><div id="dgKpiTotal" class="k-v">--</div></div>
        <div class="diag-kpi"><div class="k-l">有效轨迹写点</div><div id="dgKpiOk" class="k-v" style="color:#4ade80;">--</div></div>
        <div class="diag-kpi"><div class="k-l">无GPS / 跳点拦截</div><div id="dgKpiRej" class="k-v" style="color:#fbbf24;">--</div></div>
        <div class="diag-kpi"><div class="k-l">网关报错退避</div><div id="dgKpiErr" class="k-v" style="color:#fca5a5;">--</div></div>
        <div class="diag-kpi"><div class="k-l">最大采样间隔</div><div id="dgKpiGap" class="k-v">--</div></div>
      </div>
      <div id="diagTableContainer" class="diag-table-wrap">
        <div style="padding:20px;text-align:center;color:var(--text-sub);">正在加载采集诊断日志...</div>
      </div>
    </div>
  </div>
</div>

<script>
(function() {
  "use strict";

  const STORAGE_KEY = "leapauto_tracker_secret_v1";
  const THEME_KEY = "leapauto_web_map_dark_v1";
  const LIVE_ACTIVE_POLL_MS = 5000;
  const LIVE_IDLE_POLL_MS = 30000;
  const LIVE_GLIDE_MS = 1200;

  let apiSecret = "";
  let cookieSessionActive = false;
  let rememberSessionPref = true;
  let statusData = null;
  let liveVehicleData = null;
  let liveVehicleFocusPin = null;
  let lastTopbarHeight = 0;
  let allTrips = [];
  let filteredTrips = [];
  let chargeData = null;
  let selectedTripId = null;
  let currentPoints = [];
  let filterDays = 0;
  let selectedYear = "all";
  let yearDropdownOpen = false;
  const expandedMonths = new Set();
  const transientCollapsedMonths = new Set();
  let monthsSeeded = false;
  let searchQuery = "";
  let livePollTimer = 0;
  let livePollInFlight = false;
  let livePollGeneration = 0;
  let liveGlideRafId = 0;

  // 地图与回放状态
  let mapDark = false;
  try { mapDark = localStorage.getItem(THEME_KEY) === "1"; } catch (_e) {}
  let zoom = 13.5;
  let centerLat = 30.2741;
  let centerLon = 120.1551;
  let progress = 0; // 0 .. currentPoints.length - 1
  let playing = false;
  let speedRate = 30;
  let rafId = 0;
  let lastFrameMs = 0;
  let basePtsPerSec = 1.0;
  let currentTripIsLive = false;
  let followCar = false;
  let curAngle = 0;
  let angleInitialized = false;

  const tileCache = new Map();
  const trackCache = new Map();
  const BASE_X = [], BASE_Y = [], SEG_COLORS = [];
  const SEG_C1X = [], SEG_C1Y = [], SEG_C2X = [], SEG_C2Y = [];

  const $ = (id) => document.getElementById(id);
  const canvas = $("mapCanvas");
  const ctx = canvas.getContext("2d", { alpha: false });
  let viewW = 1, viewH = 1, dpr = Math.min(window.devicePixelRatio || 1, 2.5);

  function hasActiveAuth() {
    return Boolean((apiSecret && apiSecret.length >= 8) || cookieSessionActive);
  }
  function readSavedSecret() {
    try { return localStorage.getItem(STORAGE_KEY) || sessionStorage.getItem(STORAGE_KEY) || ""; }
    catch (_e) { return ""; }
  }
  function readRememberPref() {
    try {
      if (localStorage.getItem(STORAGE_KEY)) return true;
      if (sessionStorage.getItem(STORAGE_KEY)) return false;
    } catch (_e) {}
    return true;
  }
  function saveSecret(sec, remember) {
    rememberSessionPref = !!remember;
    try {
      if (remember) { localStorage.setItem(STORAGE_KEY, sec); sessionStorage.removeItem(STORAGE_KEY); }
      else { localStorage.removeItem(STORAGE_KEY); sessionStorage.setItem(STORAGE_KEY, sec); }
    } catch (_e) {}
  }
  function clearSavedSecret() {
    try { localStorage.removeItem(STORAGE_KEY); sessionStorage.removeItem(STORAGE_KEY); } catch (_e) {}
  }

  async function apiFetch(path, opts) {
    const options = Object.assign({ credentials: "same-origin" }, opts || {});
    const baseHeaders = {
      "X-Tracker-Requested-With": "LeapAutoWeb",
      "X-Tracker-Remember": rememberSessionPref ? "1" : "0"
    };
    if (apiSecret) {
      baseHeaders["X-Tracker-Secret"] = apiSecret;
    }
    const headers = Object.assign(baseHeaders, options.headers || {});
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    options.headers = headers;
    const resp = await fetch(path, options);
    if (resp.status === 401 || resp.status === 403 || resp.status === 429) {
      let detail = "管理密码不正确或请求受限";
      try { const j = await resp.json(); detail = j.detail || j.Message || detail; } catch (_e) {}
      const err = new Error(detail);
      err.authError = true;
      err.invalidSecret = (resp.status === 401 || resp.status === 403);
      err.rateLimited = (resp.status === 429);
      err.status = resp.status;
      throw err;
    }
    if (!resp.ok) {
      let msg = "请求失败 (HTTP " + resp.status + ")";
      try { const j = await resp.json(); msg = j.detail || msg; } catch (_e) {}
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }
    return resp.json();
  }

  function escHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function pad2(n) { return n < 10 ? "0" + n : "" + n; }
  const WEEK_NAMES = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  function fmtHHMM(ms) {
    if (!ms) return "--:--";
    const d = new Date(ms);
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }
  function fmtDateKey(ms) {
    const d = new Date(ms);
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  }
  function fmtMonthKey(ms) {
    const d = new Date(ms);
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1);
  }
  function fmtDayTitle(ms) {
    const d = new Date(ms);
    return (d.getMonth() + 1) + "月" + d.getDate() + "日 " + WEEK_NAMES[d.getDay()];
  }
  function fmtDateTimeFull(ms, refYear) {
    if (!ms) return "--";
    const d = new Date(ms);
    const curY = refYear != null ? refYear : new Date().getFullYear();
    const yPrefix = d.getFullYear() !== curY ? (d.getFullYear() + "年") : "";
    return yPrefix + (d.getMonth() + 1) + "月" + pad2(d.getDate()) + "日 " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }
  function fmtParkedPeriodHtml(startMs, endMs, refYear) {
    if (!startMs) return "--";
    const curY = refYear != null ? refYear : new Date().getFullYear();
    const s = new Date(startMs);
    const sY = s.getFullYear();
    const e = (endMs && endMs > startMs) ? new Date(endMs) : null;
    const eY = e ? e.getFullYear() : sY;
    const needSY = (sY !== curY) || (sY !== eY);
    const sDate = (needSY ? (sY + "年") : "") + (s.getMonth() + 1) + "月" + pad2(s.getDate()) + "日";
    const sTime = pad2(s.getHours()) + ":" + pad2(s.getMinutes());
    if (!e) {
      return escHtml(sDate + " " + sTime);
    }
    const needEY = (eY !== curY) || (sY !== eY);
    const eDate = (needEY ? (eY + "年") : "") + (e.getMonth() + 1) + "月" + pad2(e.getDate()) + "日";
    const eTime = pad2(e.getHours()) + ":" + pad2(e.getMinutes());
    if (sY === eY && s.getMonth() === e.getMonth() && s.getDate() === e.getDate()) {
      return '<span style="white-space:nowrap;">' + escHtml(sDate) + '</span> ' +
        '<span style="white-space:nowrap;">' + escHtml(sTime + " → " + eTime) + '</span>';
    }
    return '<div style="white-space:nowrap;">' + escHtml(sDate + " " + sTime) + '</div>' +
      '<div style="white-space:nowrap;color:var(--text-sub);font-size:11.5px;">→ ' + escHtml(eDate + " " + eTime) + '</div>';
  }
  function summarizeTripYears(trips) {
    const byYear = new Map();
    let totalCount = 0;
    let totalKm = 0;
    for (const t of (trips || [])) {
      if (!t || !t.start_time_ms) continue;
      const yr = new Date(t.start_time_ms).getFullYear();
      if (!isFinite(yr)) continue;
      const dist = Number(t.distance_km) || 0;
      totalCount++;
      totalKm += dist;
      let entry = byYear.get(yr);
      if (!entry) {
        entry = { year: yr, count: 0, km: 0 };
        byYear.set(yr, entry);
      }
      entry.count++;
      entry.km += dist;
    }
    const years = Array.from(byYear.values()).sort((a, b) => b.year - a.year);
    return { totalCount, totalKm, years, isMultiYear: years.length >= 2 };
  }
  function groupTripsByMonthAndDay(trips, nowMs, selectedYr) {
    const refMs = nowMs || Date.now();
    const curYear = new Date(refMs).getFullYear();
    const todayKey = fmtDateKey(refMs);
    const months = [];
    const byMonth = new Map();
    const explicitSingleYear = Boolean(selectedYr && selectedYr !== "all");

    for (const t of (trips || [])) {
      if (!t || !t.start_time_ms) continue;
      const d = new Date(t.start_time_ms);
      const yr = d.getFullYear();
      const mo = d.getMonth() + 1;
      const ym = yr + "-" + pad2(mo);
      let mg = byMonth.get(ym);
      if (!mg) {
        const showYearPrefix = !explicitSingleYear && yr !== curYear;
        const title = (showYearPrefix ? (yr + "年") : "") + pad2(mo) + "月";
        mg = { ym, year: yr, month: mo, title, count: 0, km: 0, fuelLiters: 0, days: [], _byDay: new Map() };
        byMonth.set(ym, mg);
        months.push(mg);
      }
      const dist = Number(t.distance_km) || 0;
      const tripFm = (typeof computeWebTripFuelMetrics === "function") ? computeWebTripFuelMetrics(t) : null;
      const tripFuel = (tripFm && tripFm.liters > 0) ? tripFm.liters : 0;
      mg.count++;
      mg.km += dist;
      mg.fuelLiters += tripFuel;

      const dk = fmtDateKey(t.start_time_ms);
      let dg = mg._byDay.get(dk);
      if (!dg) {
        const isToday = dk === todayKey;
        const baseDayTitle = fmtDayTitle(t.start_time_ms);
        dg = {
          key: dk,
          isToday,
          title: isToday ? ("今天 · " + baseDayTitle) : baseDayTitle,
          trips: [],
          km: 0,
          fuelLiters: 0
        };
        mg._byDay.set(dk, dg);
        mg.days.push(dg);
      }
      dg.trips.push(t);
      dg.km += dist;
      dg.fuelLiters += tripFuel;
    }
    for (const mg of months) { delete mg._byDay; }
    return months;
  }
  function fmtMMSS(sec) {
    const s = Math.max(0, Math.round(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return pad2(m) + ":" + pad2(r);
  }
  function fmtSoc(v) {
    if (v == null || v === "" || typeof v === "boolean") return null;
    const n = Number(v);
    if (!isFinite(n)) return null;
    const clamped = Math.max(0, Math.min(100, n));
    const r1 = Math.round((clamped + Number.EPSILON) * 10) / 10;
    return Math.abs(r1).toFixed(1);
  }
  function resolveWebFuelTankLiters() {
    const vp = (statusData && statusData.vehicle_profile) || null;
    if (vp && vp.fuel_tank_liters != null && Number(vp.fuel_tank_liters) >= 10) {
      return Number(vp.fuel_tank_liters);
    }
    const rawModel = String((vp && vp.model) || (statusData && statusData.session && statusData.session.car_type) || "").toUpperCase();
    if (rawModel.includes("C11") || rawModel.includes("C01")) return 47.0;
    return 50.0;
  }
  function resolveWebBatteryCapacityKwh(hasFuel) {
    const vp = (statusData && statusData.vehicle_profile) || null;
    if (vp && vp.battery_capacity_kwh != null && Number(vp.battery_capacity_kwh) >= 10) {
      return Number(vp.battery_capacity_kwh);
    }
    const rawModel = String((vp && vp.model) || (statusData && statusData.session && statusData.session.car_type) || "").toUpperCase();
    if (rawModel.includes("T03")) return 41.3;
    if (rawModel.includes("C11") || rawModel.includes("C01")) return hasFuel ? 43.7 : 78.5;
    if (rawModel.includes("C10")) return hasFuel ? 28.4 : 69.9;
    if (rawModel.includes("B10") || rawModel.includes("B01")) return hasFuel ? 28.4 : 56.2;
    return hasFuel ? 28.4 : 67.7;
  }
  function computeWebTripFuelMetrics(t) {
    if (!t || t.start_fuel_soc == null || t.end_fuel_soc == null) return null;
    const sf = Number(t.start_fuel_soc), ef = Number(t.end_fuel_soc);
    if (!isFinite(sf) || !isFinite(ef) || sf < 0 || ef < 0) return null;
    const tankL = resolveWebFuelTankLiters();
    const hasPiecewiseDrop = t.net_fuel_drop_pct != null && isFinite(Number(t.net_fuel_drop_pct)) && Number(t.net_fuel_drop_pct) >= 0;
    const pwGain = (t.refueled_gain_pct != null && isFinite(Number(t.refueled_gain_pct))) ? Number(t.refueled_gain_pct) : 0;
    const rise = ef - sf;
    const refueled = pwGain >= 3.0 || (!hasPiecewiseDrop && rise >= 3.0);
    const refueledLiters = pwGain >= 3.0 ? Math.max(0.5, Math.round(((pwGain / 100.0) * tankL) * 10) / 10) : 0;
    if (!hasPiecewiseDrop && rise >= 3.0) {
      return { refueled: true, refueledLiters: 0, liters: 0, genRechargedPct: 0, sf, ef };
    }
    const drop = hasPiecewiseDrop ? Math.max(0, Number(t.net_fuel_drop_pct)) : Math.max(0, sf - ef);
    const rawL = (drop / 100.0) * tankL;
    const liters = rawL >= 0.04 ? Math.max(0.1, Math.round(rawL * 10) / 10) : 0;
    let genRechargedPct = 0;
    if (liters > 0 && rawL >= 0.15 && t.start_soc != null && t.end_soc != null) {
      const sRise = Number(t.end_soc) - Number(t.start_soc);
      if (isFinite(sRise) && sRise >= 1.5) genRechargedPct = Math.round(sRise * 10) / 10;
    }
    return { refueled, refueledLiters, liters, genRechargedPct, sf, ef };
  }
  function fmtTripSocSpan(startSoc, endSoc) {
    const s = fmtSoc(startSoc);
    const e = fmtSoc(endSoc);
    return (s !== null && e !== null) ? (s + "→" + e + "%") : "";
  }
  function fmtReevOrEvTripSocSpan(startSoc, endSoc, fm) {
    if (fm && (fm.sf > 0 || fm.ef > 0)) {
      const s = fmtSoc(startSoc);
      const e = fmtSoc(endSoc);
      const elecPart = (s !== null && e !== null) ? ("电" + Math.round(Number(s)) + "→" + Math.round(Number(e)) + "% · ") : "";
      return elecPart + "油" + fm.sf.toFixed(1) + "→" + fm.ef.toFixed(1) + "%";
    }
    return fmtTripSocSpan(startSoc, endSoc);
  }
  function fmtSocUsedFallback(startSoc, endSoc) {
    const s = fmtSoc(startSoc);
    const e = fmtSoc(endSoc);
    if (s === null || e === null) return "--";
    const diff1 = Math.round((Number(s) - Number(e)) * 10) / 10;
    return diff1 >= 0 ? (Math.abs(diff1).toFixed(1) + "%") : ("+" + Math.abs(diff1).toFixed(1) + "%(回收)");
  }
  function fmtChargeSocSpan(startSoc, endSoc) {
    const s = fmtSoc(startSoc);
    const e = fmtSoc(endSoc);
    return (s !== null && e !== null) ? (s + "% → " + e + "%") : "--";
  }
  function tripEffectiveEndMs(t, nowEpochMs) {
    if (!t) return 0;
    const baseEnd = Number(t.end_time_ms) || Number(t.start_time_ms) || 0;
    if (t.status === "active") {
      const nowVal = nowEpochMs != null ? Number(nowEpochMs) : Date.now();
      if (isFinite(nowVal) && nowVal > baseEnd && (nowVal - baseEnd) <= 10 * 60 * 1000) {
        return nowVal;
      }
    }
    return baseEnd;
  }
  function tripDurationMin(t, nowEpochMs) {
    const endMs = tripEffectiveEndMs(t, nowEpochMs);
    const ms = Math.max(0, endMs - (Number(t && t.start_time_ms) || 0));
    return Math.max(1, Math.round(ms / 60000));
  }
  function shouldGlideLiveUpdate(isActiveTrip, isPlaying, isGliding, currentProg, oldMaxIdx) {
    if (!isActiveTrip || isPlaying) return false;
    if (isGliding || oldMaxIdx <= 0) return true;
    return currentProg >= oldMaxIdx - 0.25;
  }
  function mergeUpdatedTripsList(existingTrips, incomingTopTrips) {
    const baseArr = Array.isArray(existingTrips) ? existingTrips : [];
    if (!Array.isArray(incomingTopTrips) || !incomingTopTrips.length) return baseArr.slice();
    const byId = new Map();
    for (const t of baseArr) {
      if (t && t.id != null) byId.set(t.id, t);
    }
    for (const inc of incomingTopTrips) {
      if (!inc || inc.id == null) continue;
      const prev = byId.get(inc.id);
      if (prev) {
        byId.set(inc.id, Object.assign({}, prev, inc, {
          start_location: inc.start_location || prev.start_location,
          end_location: inc.end_location || prev.end_location
        }));
      } else {
        byId.set(inc.id, inc);
      }
    }
    return Array.from(byId.values()).sort((a, b) => (Number(b.start_time_ms) || 0) - (Number(a.start_time_ms) || 0));
  }
  function isValidTrackCoord(p) {
    if (!p || p.lat == null || p.lon == null || p.lat === "" || p.lon === "") return false;
    const lat = Number(p.lat);
    const lon = Number(p.lon);
    if (!isFinite(lat) || !isFinite(lon)) return false;
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) return false;
    if (lat === 0 && lon === 0) return false;
    return true;
  }
  function filterStrictlyNewTrackPoints(existingPts, fetchedPts) {
    if (!Array.isArray(fetchedPts) || !fetchedPts.length) return [];
    const validFetched = fetchedPts.filter(isValidTrackCoord);
    if (!Array.isArray(existingPts) || !existingPts.length) return validFetched;
    const lastTs = Number(existingPts[existingPts.length - 1].ts_ms) || 0;
    return validFetched.filter(p => (Number(p.ts_ms) || 0) > lastTs);
  }
  function resolveLivePollIntervalMs(trips) {
    const hasActive = Array.isArray(trips) && trips.some(t => t && t.status === "active");
    return hasActive ? LIVE_ACTIVE_POLL_MS : LIVE_IDLE_POLL_MS;
  }
  function inferNearbyTripPoi(latVal, lonVal, knownTrips) {
    if (!isValidTrackCoord({ lat: latVal, lon: lonVal })) return "";
    const lat = Number(latVal), lon = Number(lonVal);
    const pool = Array.isArray(knownTrips) ? knownTrips : allTrips;
    let bestKm = Infinity;
    let bestName = "";
    for (const item of pool) {
      if (!item) continue;
      const eLoc = (item.end_location || "").trim();
      if (eLoc && isValidTrackCoord({ lat: item.end_lat, lon: item.end_lon })) {
        const d = geoDistanceKm(lat, lon, Number(item.end_lat), Number(item.end_lon));
        if (d < bestKm) { bestKm = d; bestName = eLoc; }
      }
      const sLoc = (item.start_location || "").trim();
      if (sLoc && isValidTrackCoord({ lat: item.start_lat, lon: item.start_lon })) {
        const d = geoDistanceKm(lat, lon, Number(item.start_lat), Number(item.start_lon));
        if (d < bestKm) { bestKm = d; bestName = sLoc; }
      }
    }
    if (!bestName) return "";
    if (bestKm <= 0.15) return bestName;
    if (bestKm <= 1.20) return bestName + "附近";
    return "";
  }
  function tripDisplayNames(t, knownTrips) {
    const pool = Array.isArray(knownTrips) ? knownTrips : allTrips;
    const rawS = (t && t.start_location ? String(t.start_location) : "").trim();
    const rawE = (t && t.end_location ? String(t.end_location) : "").trim();
    const hasStartCoord = t && isValidTrackCoord({ lat: t.start_lat, lon: t.start_lon });
    const hasEndCoord = t && isValidTrackCoord({ lat: t.end_lat, lon: t.end_lon });

    const s = rawS
      || (hasStartCoord ? inferNearbyTripPoi(t.start_lat, t.start_lon, pool) : "")
      || (hasStartCoord ? (Number(t.start_lat).toFixed(3) + "," + Number(t.start_lon).toFixed(3)) : "起点");

    let e = rawE;
    if (!e) {
      if (t && t.status === "active") {
        const liveInferred = hasEndCoord ? inferNearbyTripPoi(t.end_lat, t.end_lon, pool) : "";
        e = (liveInferred && liveInferred !== s && liveInferred !== (s + "附近")) ? liveInferred : "行驶中";
      } else {
        e = (hasEndCoord ? inferNearbyTripPoi(t.end_lat, t.end_lon, pool) : "")
          || (hasEndCoord ? (Number(t.end_lat).toFixed(3) + "," + Number(t.end_lon).toFixed(3)) : "终点");
      }
    }
    return { s, e };
  }

  // ==================== 解锁与数据加载 ====================
  function enterWorkspaceImmediate() {
    $("lockErr").textContent = "";
    $("lockOverlay").style.display = "none";
    $("appShell").classList.add("unlocked");
    updateMapThemeBtn();
    resizeCanvas();
  }

  function lockWorkspace(clearServerCookie) {
    livePollGeneration++;
    clearLivePollTimer();
    cancelLiveGlide();
    stopPlayback();
    clearSavedSecret();
    apiSecret = "";
    cookieSessionActive = false;
    if (clearServerCookie) {
      fetch("./api/auth/logout", {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Tracker-Requested-With": "LeapAutoWeb" }
      }).catch(() => null);
    }
    statusData = null;
    liveVehicleData = null;
    liveVehicleFocusPin = null;
    chargeData = null;
    allTrips = [];
    currentPoints = [];
    selectedYear = "all";
    yearDropdownOpen = false;
    expandedMonths.clear();
    transientCollapsedMonths.clear();
    monthsSeeded = false;
    trackCache.clear();
    renderStorageTelemetry(null);
    if ($("liveVehicleStats")) $("liveVehicleStats").style.display = "none";
    $("secretField").value = "";
    $("appShell").removeAttribute("data-preauthed");
    $("appShell").classList.remove("unlocked");
    $("lockOverlay").style.display = "flex";
  }

  async function tryUnlock(secret, remember) {
    apiSecret = secret.trim();
    rememberSessionPref = !!remember;
    if (apiSecret.length < 8) {
      $("lockErr").textContent = "管理密码长度至少 8 位";
      return;
    }
    $("unlockBtn").disabled = true;
    $("lockErr").textContent = "";
    try {
      const loginRes = await apiFetch("./api/auth/login", {
        method: "POST",
        json: { remember: !!remember }
      });
      cookieSessionActive = true;
      statusData = (loginRes && loginRes.status) ? loginRes.status : await apiFetch("./api/status");

      // 优先仅使用 HttpOnly 签名会话 Cookie（防恶意浏览器插件读取 localStorage 明文密钥）；
      // 仅当处于跨域 iframe 导致第三方 Cookie 被浏览器拦截时，才自动降级保存至本地存储
      let cookieWorksStandalone = false;
      try {
        const probeResp = await fetch("./api/poller/config", {
          method: "GET",
          credentials: "same-origin",
          headers: { "X-Tracker-Requested-With": "LeapAutoWeb" }
        });
        cookieWorksStandalone = (probeResp && probeResp.status === 200);
      } catch (_e) {}

      if (cookieWorksStandalone) {
        apiSecret = "";
        clearSavedSecret();
      } else {
        saveSecret(apiSecret, remember);
      }
      enterWorkspaceImmediate();
      await reloadAllData(true);
    } catch (err) {
      $("lockErr").textContent = err.message || "解锁失败，请检查密码";
      if (err && err.invalidSecret) clearSavedSecret();
    } finally {
      $("unlockBtn").disabled = false;
    }
  }

  $("unlockForm").addEventListener("submit", function(ev) {
    ev.preventDefault();
    tryUnlock($("secretField").value, $("rememberChk").checked);
  });

  function cancelLiveGlide() {
    if (liveGlideRafId) {
      cancelAnimationFrame(liveGlideRafId);
      liveGlideRafId = 0;
    }
  }

  function clearLivePollTimer() {
    if (livePollTimer) {
      clearTimeout(livePollTimer);
      livePollTimer = 0;
    }
  }

  $("btnLock").addEventListener("click", function() {
    lockWorkspace(true);
  });

  async function fetchAllTripsPaginated(maxTotal) {
    const cap = maxTotal || 6000;
    const maxPages = Math.max(6, Math.ceil(cap / 500));
    const collected = [];
    const seen = new Set();
    let cursor = null;
    for (let page = 0; page < maxPages && collected.length < cap; page++) {
      let url = "./api/trips?limit=500";
      if (cursor && cursor > 0) url += "&before_start_ms=" + encodeURIComponent(cursor);
      const tr = await apiFetch(url);
      const arr = (tr && Array.isArray(tr.trips)) ? tr.trips : [];
      if (!arr.length) break;
      let minStart = Infinity;
      let added = 0;
      for (const item of arr) {
        if (!seen.has(item.id)) {
          seen.add(item.id);
          collected.push(item);
          added++;
        }
        if (item.start_time_ms > 0 && item.start_time_ms < minStart) {
          minStart = item.start_time_ms;
        }
      }
      if (arr.length < 500 || added === 0 || !isFinite(minStart) || (cursor && minStart >= cursor)) break;
      cursor = minStart;
    }
    return collected;
  }

  let ecBackfillInFlight = false;

  async function maybeBackfillMissingTripEc() {
    if (ecBackfillInFlight || !allTrips.length) return;
    const nowMs = Date.now();
    const hasPending = allTrips.some(t => {
      if (
        t.status !== "completed" ||
        t.driver_ec_kwh != null ||
        t.ac_ec_kwh != null ||
        t.other_ec_kwh != null
      ) {
        return false;
      }
      const startMs = Number(t.start_time_ms || 0);
      const endMs = Number(t.end_time_ms || 0);
      if (endMs <= startMs || (nowMs - endMs) < 120000) return false;
      const checked = Number(t.ec_checked_count || 0);
      return checked < 6 || (checked >= 99 && (nowMs - endMs) < 86400000);
    });
    if (!hasPending) return;
    ecBackfillInFlight = true;
    try {
      const res = await apiFetch("./api/trips/backfill-ec", { method: "POST", json: { limit: 20 } });
      if (res && Number(res.settled || 0) > 0) {
        allTrips = await fetchAllTripsPaginated(6000);
        applyFiltersAndRenderList();
        if (selectedTripId) {
          const cur = allTrips.find(t => t.id === selectedTripId);
          if (cur) renderDetailCard(cur);
        }
      }
    } catch (_e) {
    } finally {
      ecBackfillInFlight = false;
    }
  }

  async function reloadAllData(selectFirstIfNone) {
    livePollGeneration++;
    try {
      const [st, tripsList, ch] = await Promise.all([
        apiFetch("./api/status"),
        fetchAllTripsPaginated(6000),
        apiFetch("./api/charge-ledger?limit=500").catch(() => null)
      ]);
      statusData = st;
      cookieSessionActive = true;
      if (!allTrips.length && $("mapToast").textContent.indexOf("重连") >= 0) {
        $("mapToast").style.display = "none";
      }
      if (st && st.live_vehicle !== undefined) {
        liveVehicleData = st.live_vehicle;
      }
      allTrips = tripsList;
      chargeData = ch;
      renderTopBar();
      applyFiltersAndRenderList();
      if (allTrips.length > 0) {
        const stillExists = selectedTripId && allTrips.some(t => t.id === selectedTripId);
        if (!stillExists && selectFirstIfNone) {
          await selectTrip(filteredTrips.length ? filteredTrips[0].id : allTrips[0].id);
        } else if (stillExists) {
          const cur = allTrips.find(t => t.id === selectedTripId);
          if (cur) renderDetailCard(cur);
        }
        maybeBackfillMissingTripEc();
      } else {
        selectedTripId = null;
        currentPoints = [];
        $("detailCard").classList.add("hidden");
        $("playbackDock").classList.add("hidden");
        renderMap();
      }
      scheduleNextLivePoll();
    } catch (err) {
      if (err && err.invalidSecret) {
        lockWorkspace(true);
      } else {
        if (!allTrips.length) {
          $("mapToast").textContent = "云端节点连接同步中，稍后自动恢复...";
          $("mapToast").style.display = "block";
        }
        scheduleNextLivePoll(3000);
      }
    }
  }

  function scheduleNextLivePoll(customDelayMs) {
    clearLivePollTimer();
    if (!hasActiveAuth() || !$("appShell").classList.contains("unlocked") || document.hidden) return;
    const waitMs = customDelayMs != null ? Math.max(500, Number(customDelayMs)) : resolveLivePollIntervalMs(allTrips);
    livePollTimer = window.setTimeout(pollLiveActiveTripTick, waitMs);
  }

  async function pollLiveActiveTripTick() {
    clearLivePollTimer();
    if (!hasActiveAuth() || !$("appShell").classList.contains("unlocked") || document.hidden) return;
    if (livePollInFlight) {
      scheduleNextLivePoll();
      return;
    }
    livePollInFlight = true;
    const gen = livePollGeneration;
    const prevActive = allTrips.find(t => t && t.status === "active") || null;

    try {
      // 若此前因容器滚动重启首轮尚未加载全量数据，后台轮询恢复时自动补齐完整看板
      if (!statusData) {
        livePollInFlight = false;
        await reloadAllData(true);
        return;
      }
      const tr = await apiFetch("./api/trips?limit=5");
      if (gen !== livePollGeneration || !hasActiveAuth()) return;
      if (tr && tr.live_vehicle !== undefined) {
        liveVehicleData = tr.live_vehicle;
        if (statusData) statusData.live_vehicle = tr.live_vehicle;
      }
      const topTrips = (tr && Array.isArray(tr.trips)) ? tr.trips : [];
      if (topTrips.length > 0) {
        allTrips = mergeUpdatedTripsList(allTrips, topTrips);
      }
      const nowActive = allTrips.find(t => t && t.status === "active") || null;

      // 场景 1：网页开着期间车辆刚挂 D 挡新发车 -> 刷新列表并自动聚焦实时跟车
      if (!prevActive && nowActive) {
        if (nowActive.start_time_ms) {
          expandedMonths.add(fmtMonthKey(nowActive.start_time_ms));
        }
        renderTopBar();
        applyFiltersAndRenderList();
        if (!playing) {
          await selectTrip(nowActive.id);
        }
        return;
      }

      // 场景 2：正在存在活跃行程 -> 每 5 秒刷新侧边栏里程/时长/精准电量，若当前选中该行程则增量追点并 1.2s 平滑滑行
      if (nowActive) {
        renderTopBar();
        applyFiltersAndRenderList();
        if (selectedTripId === nowActive.id) {
          currentTripIsLive = true;
          renderDetailCard(nowActive);
          const lastKnownTs = currentPoints.length ? (Number(currentPoints[currentPoints.length - 1].ts_ms) || 0) : 0;
          let trackUrl = "./api/tracks?trip_id=" + encodeURIComponent(nowActive.id);
          if (lastKnownTs > 0) trackUrl += "&after_ts_ms=" + encodeURIComponent(lastKnownTs);
          const ptRes = await apiFetch(trackUrl);
          if (gen !== livePollGeneration || selectedTripId !== nowActive.id) return;
          const deltaPts = filterStrictlyNewTrackPoints(currentPoints, (ptRes && ptRes.points) || []);
          if (deltaPts.length > 0) {
            const oldMaxIdx = Math.max(0, currentPoints.length - 1);
            const shouldGlide = shouldGlideLiveUpdate(true, playing, liveGlideRafId !== 0, progress, oldMaxIdx);
            appendLiveTrackPoints(deltaPts, nowActive, shouldGlide);
          }
        }
        return;
      }

      // 场景 3：刚才进行中的行程刚挂 P 挡下电结单 -> 无感补齐终点、原位补画红色「终」圆标、缓存轨迹并触发三项能耗回填
      if (prevActive && !nowActive) {
        const settled = allTrips.find(t => t && t.id === prevActive.id) || null;
        const freshSt = await apiFetch("./api/status").catch(() => null);
        if (gen !== livePollGeneration || !hasActiveAuth()) return;
        if (freshSt) {
          statusData = freshSt;
          if (freshSt.live_vehicle !== undefined) liveVehicleData = freshSt.live_vehicle;
        }
        renderTopBar();
        applyFiltersAndRenderList();

        if (settled && selectedTripId === settled.id) {
          const lastKnownTs = currentPoints.length ? (Number(currentPoints[currentPoints.length - 1].ts_ms) || 0) : 0;
          let tailUrl = "./api/tracks?trip_id=" + encodeURIComponent(settled.id);
          if (lastKnownTs > 0) tailUrl += "&after_ts_ms=" + encodeURIComponent(lastKnownTs);
          const tailRes = await apiFetch(tailUrl).catch(() => null);
          if (gen !== livePollGeneration || selectedTripId !== settled.id) return;
          const tailDelta = filterStrictlyNewTrackPoints(currentPoints, (tailRes && tailRes.points) || []);
          if (tailDelta.length > 0) {
            const oldMaxIdx = Math.max(0, currentPoints.length - 1);
            const shouldGlide = shouldGlideLiveUpdate(true, playing, liveGlideRafId !== 0, progress, oldMaxIdx);
            appendLiveTrackPoints(tailDelta, settled, shouldGlide);
          }
          currentTripIsLive = false;
          if (currentPoints.length > 0) {
            trackCache.set(settled.id, currentPoints.slice());
          }
          renderDetailCard(settled);
          updatePlaybackHud();
          renderMap();
        }
        maybeBackfillMissingTripEc();
        return;
      }

      // 场景 4：驻车/充电静默巡检态（30s）-> 自动刷新顶栏实时位置、当前电量/充电功率、车内温度与门锁安防状态
      renderTopBar();
      if (liveVehicleFocusPin) {
        const info = formatLiveVehicleTelemetry(liveVehicleData, allTrips, Date.now());
        if (info && info.hasCoords) {
          liveVehicleFocusPin = { lat: info.targetLat, lon: info.targetLon, label: info.locText || "当前车辆位置" };
          renderMap();
        }
      }
    } catch (err) {
      if (err && err.invalidSecret) {
        lockWorkspace(true);
        return;
      }
    } finally {
      livePollInFlight = false;
      if (hasActiveAuth() && $("appShell").classList.contains("unlocked") && !document.hidden) {
        scheduleNextLivePoll();
      }
    }
  }

  document.addEventListener("visibilitychange", function() {
    if (document.hidden) {
      clearLivePollTimer();
    } else if (hasActiveAuth() && $("appShell").classList.contains("unlocked")) {
      pollLiveActiveTripTick();
    }
  });

  const ELASTIC_VOLUME_THRESHOLD_BYTES = 100 * 1024 * 1024 * 1024 * 1024; // 100 TB 共享弹性云存储识别阈值

  function fmtStorageBytes(bytes, compact) {
    if (bytes == null || typeof bytes === "boolean") return "--";
    const b = Number(bytes);
    if (!isFinite(b) || b < 0) return "--";
    if (b < 1024) return Math.round(b) + " B";
    const kb = b / 1024;
    if (kb < 1024) return kb.toFixed(1) + " KB";
    const mb = kb / 1024;
    if (mb < 1024) return (mb < 10 && !compact ? mb.toFixed(2) : mb.toFixed(1)) + " MB";
    const gb = mb / 1024;
    if (gb < 1024) return (compact ? gb.toFixed(1) : gb.toFixed(2)) + " GB";
    const tb = gb / 1024;
    return (compact ? tb.toFixed(1) : tb.toFixed(2)) + " TB";
  }

  function formatStorageTelemetry(storage) {
    if (!storage || typeof storage !== "object") return null;
    const dbBytes = (storage.db_size_bytes != null && isFinite(Number(storage.db_size_bytes)) && Number(storage.db_size_bytes) >= 0)
      ? Number(storage.db_size_bytes)
      : ((storage.db_size_mb != null && isFinite(Number(storage.db_size_mb)) && Number(storage.db_size_mb) >= 0)
        ? Math.round(Number(storage.db_size_mb) * 1024 * 1024)
        : -1);
    if (dbBytes < 0) return null;

    const totalBytes = (storage.disk_total_bytes != null && isFinite(Number(storage.disk_total_bytes)) && Number(storage.disk_total_bytes) > 0)
      ? Number(storage.disk_total_bytes)
      : ((storage.neon_free_quota_mb != null && isFinite(Number(storage.neon_free_quota_mb)) && Number(storage.neon_free_quota_mb) > 0)
        ? Math.round(Number(storage.neon_free_quota_mb) * 1024 * 1024)
        : -1);
    const freeBytes = (storage.disk_free_bytes != null && isFinite(Number(storage.disk_free_bytes)) && Number(storage.disk_free_bytes) >= 0)
      ? Number(storage.disk_free_bytes)
      : ((storage.neon_remaining_mb != null && isFinite(Number(storage.neon_remaining_mb)) && Number(storage.neon_remaining_mb) >= 0)
        ? Math.round(Number(storage.neon_remaining_mb) * 1024 * 1024)
        : -1);
    const usedBytes = (storage.disk_used_bytes != null && isFinite(Number(storage.disk_used_bytes)) && Number(storage.disk_used_bytes) >= 0)
      ? Number(storage.disk_used_bytes)
      : ((totalBytes > 0 && freeBytes >= 0) ? Math.max(0, totalBytes - freeBytes) : -1);

    const hasDisk = totalBytes > 0 && freeBytes >= 0 && usedBytes >= 0;
    const isElastic = hasDisk && totalBytes >= ELASTIC_VOLUME_THRESHOLD_BYTES;
    const usagePct = (hasDisk && !isElastic)
      ? Math.min(100, Math.max(0, (storage.disk_usage_pct != null && isFinite(Number(storage.disk_usage_pct)))
        ? Number(storage.disk_usage_pct)
        : ((usedBytes / totalBytes) * 100)))
      : 0;

    const isLowSpace = hasDisk && !isElastic && (
      usagePct >= 92.0 ||
      (totalBytes >= 2 * 1024 * 1024 * 1024 && freeBytes < 256 * 1024 * 1024) ||
      freeBytes < 48 * 1024 * 1024
    );

    const dbLabel = fmtStorageBytes(dbBytes, false);
    const dbCompact = fmtStorageBytes(dbBytes, true);
    const backendName = storage.backend === "postgresql"
      ? "PostgreSQL 云库"
      : (storage.volume_kind === "persistent_workspace" ? "SQLite 持久盘 (WAL)" : "SQLite 本地库 (WAL)");

    let topText = dbCompact;
    let topTitle = "轨迹库占用 " + dbLabel + "（点击查看存储空间详情）";
    let pctHeader = "仅统计数据库体积";
    let usedVal = "--";
    let totalHint = "未上报磁盘配额";
    let freeVal = "--";
    let freeHint = "状态正常";
    let estYears = "--";
    let dbBarPct = 0;
    let otherBarPct = 0;

    if (isElastic) {
      topText = dbCompact + " / 弹性持久盘";
      topTitle = "轨迹库占用 " + dbLabel + " · 云端弹性共享持久盘空间充裕";
      pctHeader = "云端弹性持久卷 · 空间充裕";
      usedVal = dbLabel;
      totalHint = "弹性共享云存储";
      freeVal = "充裕";
      freeHint = "持久卷读写正常";
      estYears = "> 50 年";
      dbBarPct = 1.5;
      otherBarPct = 0;
    } else if (hasDisk) {
      const freeCompact = fmtStorageBytes(freeBytes, true);
      topText = dbCompact + " / 余 " + freeCompact;
      usedVal = fmtStorageBytes(usedBytes, false);
      totalHint = "总容量 " + fmtStorageBytes(totalBytes, true);
      freeVal = fmtStorageBytes(freeBytes, false);
      freeHint = isLowSpace ? "建议清理宿主机其他大文件" : "持久卷读写正常";
      pctHeader = (isLowSpace ? "⚠️ " : "") + "磁盘使用率 " + usagePct.toFixed(1) + "% · " + (isLowSpace ? "可用空间不足" : "空间充裕");
      topTitle = "轨迹库 " + dbLabel + " · 磁盘已用 " + usedVal + " / 可用 " + freeVal + " (" + totalHint + ")";

      const estPerYearBytes = 18 * 1024 * 1024;
      const yearsRaw = freeBytes / estPerYearBytes;
      estYears = yearsRaw >= 50 ? "> 50 年" : (yearsRaw >= 1 ? ("约 " + Math.floor(yearsRaw) + " 年") : "< 1 年");

      const rawDbPct = Math.min(100, Math.max(0, (dbBytes / totalBytes) * 100));
      dbBarPct = dbBytes > 0 ? Math.max(0.8, rawDbPct) : 0;
      otherBarPct = Math.max(0, Math.min(100 - dbBarPct, usagePct - rawDbPct));
    }

    const tripsCnt = Number(storage.trip_count) || 0;
    const ptsCnt = Number(storage.point_count) || 0;
    const dbHint = tripsCnt.toLocaleString() + " 趟 · " + ptsCnt.toLocaleString() + " 轨迹点";

    return {
      backendName,
      isLowSpace,
      hasDisk,
      isElastic,
      topText,
      topTitle,
      pctHeader,
      dbLabel,
      dbHint,
      usedVal,
      totalHint,
      freeVal,
      freeHint,
      estYears,
      dbBarPct,
      otherBarPct
    };
  }

  function renderStorageTelemetry(storage) {
    const info = formatStorageTelemetry(storage);
    const chip = $("statStorageWrap");
    const panel = $("admStoragePanel");
    if (!info) {
      if (chip) chip.style.display = "none";
      if (panel) panel.style.display = "none";
      return;
    }
    if (chip) {
      chip.style.display = "inline-flex";
      chip.classList.toggle("warn", info.isLowSpace);
      chip.title = info.topTitle;
      $("statStorage").textContent = info.topText;
    }
    if (panel) {
      panel.style.display = "flex";
      $("admSpBackend").textContent = info.backendName;
      const pctEl = $("admSpPct");
      pctEl.textContent = info.pctHeader;
      pctEl.classList.toggle("warn", info.isLowSpace);
      $("admSpBarWrap").style.display = (info.hasDisk || info.isElastic) ? "flex" : "none";
      $("admSpBarDb").style.width = info.dbBarPct.toFixed(2) + "%";
      const otherEl = $("admSpBarOther");
      otherEl.style.width = info.otherBarPct.toFixed(2) + "%";
      otherEl.classList.toggle("warn", info.isLowSpace);
      $("admSpDbVal").textContent = info.dbLabel;
      $("admSpDbHint").textContent = info.dbHint;
      $("admSpUsedVal").textContent = info.usedVal;
      $("admSpTotalHint").textContent = info.totalHint;
      const freeEl = $("admSpFreeVal");
      freeEl.textContent = info.freeVal;
      freeEl.className = "spm-val " + (info.isLowSpace ? "warn" : "good");
      $("admSpFreeHint").textContent = info.freeHint;
      $("admSpEstYears").textContent = info.estYears;
    }
  }

  function geoDistanceKm(lat1, lon1, lat2, lon2) {
    const r = 6371.0088;
    const toRad = (deg) => (deg * Math.PI) / 180;
    const p1 = toRad(lat1), p2 = toRad(lat2);
    const dp = toRad(lat2 - lat1), dl = toRad(lon2 - lon1);
    const a = Math.sin(dp / 2) * Math.sin(dp / 2) +
      Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) * Math.sin(dl / 2);
    return 2 * r * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
  }

  function fmtSyncAgeShort(tsMs, nowEpochMs) {
    const ts = Number(tsMs) || 0;
    if (ts <= 0) return "";
    const nowVal = nowEpochMs != null ? Number(nowEpochMs) : Date.now();
    const diffSec = Math.max(0, Math.round((nowVal - ts) / 1000));
    if (diffSec < 45) return "刚刚";
    const diffMin = Math.round(diffSec / 60);
    if (diffMin < 60) return diffMin + "分钟前";
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return diffHr + "小时前";
    return Math.floor(diffHr / 24) + "天前";
  }

  function fmtCompactTemp(val) {
    if (val == null || typeof val === "boolean") return "";
    const n = Number(val);
    if (!isFinite(n)) return "";
    return (Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(1)) + "°C";
  }

  function fmtOdometerKm(val) {
    if (val == null || typeof val === "boolean") return "";
    const n = Number(val);
    if (!isFinite(n) || n <= 0) return "";
    const hasFrac = Math.abs(n - Math.round(n)) >= 0.05;
    const raw = hasFrac ? n.toFixed(1) : String(Math.round(n));
    const parts = raw.split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return parts.join(".") + " km";
  }

  function formatLiveVehicleTelemetry(liveVehicle, trips, nowEpochMs) {
    const lv = (liveVehicle && typeof liveVehicle === "object") ? liveVehicle : null;
    const tripArr = Array.isArray(trips) ? trips : [];
    const activeTrip = tripArr.find(t => t && t.status === "active") || null;
    const latestTrip = tripArr.length > 0 ? tripArr[0] : null;
    if (!lv && !latestTrip) return null;

    const nowVal = nowEpochMs != null ? Number(nowEpochMs) : Date.now();
    const syncTs = (lv && (Number(lv.received_at_ms) || Number(lv.ts_ms))) ||
      (latestTrip && (Number(latestTrip.end_time_ms) || Number(latestTrip.start_time_ms))) || 0;
    const syncAge = fmtSyncAgeShort(syncTs, nowVal);

    // 1. 实时坐标与历史常去中文地名就近匹配（180m 精准命中短地名，1.5km 命中“XX附近”）
    let targetLat = null, targetLon = null, fromLiveCoord = false;
    if (lv && lv.has_location && isValidTrackCoord(lv)) {
      targetLat = Number(lv.lat);
      targetLon = Number(lv.lon);
      fromLiveCoord = true;
    } else if (activeTrip) {
      const aCand = isValidTrackCoord({ lat: activeTrip.end_lat, lon: activeTrip.end_lon })
        ? { lat: activeTrip.end_lat, lon: activeTrip.end_lon }
        : { lat: activeTrip.start_lat, lon: activeTrip.start_lon };
      if (isValidTrackCoord(aCand)) {
        targetLat = Number(aCand.lat);
        targetLon = Number(aCand.lon);
      }
    } else if (latestTrip && isValidTrackCoord({ lat: latestTrip.end_lat, lon: latestTrip.end_lon })) {
      targetLat = Number(latestTrip.end_lat);
      targetLon = Number(latestTrip.end_lon);
    }
    const hasCoords = targetLat != null && targetLon != null;

    let matchedPoi = (lv && lv.location_name && String(lv.location_name).trim()) ? String(lv.location_name).trim() : "";
    if (!matchedPoi && hasCoords) {
      let bestKm = Infinity;
      let bestName = "";
      for (const t of tripArr) {
        if (!t) continue;
        const eLoc = (t.end_location || "").trim();
        if (eLoc && isValidTrackCoord({ lat: t.end_lat, lon: t.end_lon })) {
          const d = geoDistanceKm(targetLat, targetLon, Number(t.end_lat), Number(t.end_lon));
          if (d < bestKm) { bestKm = d; bestName = eLoc; }
        }
        const sLoc = (t.start_location || "").trim();
        if (sLoc && isValidTrackCoord({ lat: t.start_lat, lon: t.start_lon })) {
          const d = geoDistanceKm(targetLat, targetLon, Number(t.start_lat), Number(t.start_lon));
          if (d < bestKm) { bestKm = d; bestName = sLoc; }
        }
      }
      if (bestName && bestKm <= 0.18) {
        matchedPoi = bestName;
      } else if (bestName && bestKm <= 1.50) {
        matchedPoi = bestName + "附近";
      }
    }
    if (!matchedPoi && !fromLiveCoord && latestTrip) {
      matchedPoi = (latestTrip.end_location || latestTrip.start_location || "").trim();
    }

    const isDriving = Boolean((lv && lv.is_driving) || activeTrip);
    const spdVal = (lv && lv.speed_kmh != null && isFinite(Number(lv.speed_kmh))) ? Math.max(0, Math.round(Number(lv.speed_kmh))) : null;
    let locText = "";
    if (isDriving) {
      const spdPart = (spdVal != null && spdVal > 0) ? (spdVal + " km/h") : "行驶中";
      locText = matchedPoi ? (matchedPoi + " · " + spdPart) : ("行驶中" + (spdVal != null && spdVal > 0 ? (" · " + spdVal + " km/h") : ""));
    } else {
      locText = matchedPoi || (hasCoords ? "已驻车 · 点击定位" : "");
    }
    const locTitleParts = [];
    if (hasCoords) locTitleParts.push("点击在地图定位车辆当前位置");
    if (matchedPoi) locTitleParts.push("位置: " + matchedPoi);
    if (!fromLiveCoord && hasCoords) locTitleParts.push("来源: 最近行程终点");
    if (syncAge) locTitleParts.push("同步: " + syncAge);

    // 2. 当前电量 + 剩余续航 / 充电中实时功率与剩余时间
    const socNum = (lv && lv.soc != null && isFinite(Number(lv.soc)) && Number(lv.soc) >= 0 && Number(lv.soc) <= 100)
      ? Number(lv.soc)
      : ((latestTrip && latestTrip.end_soc != null && isFinite(Number(latestTrip.end_soc)) && Number(latestTrip.end_soc) >= 0)
        ? Number(latestTrip.end_soc)
        : null);
    const socStr = socNum != null ? (fmtSoc(socNum) + "%") : "";
    const chargeState = (lv && lv.charge_state != null && isFinite(Number(lv.charge_state))) ? Number(lv.charge_state) : null;
    const elecKm = (lv && lv.remaining_range_km != null && Number(lv.remaining_range_km) > 0) ? Math.round(Number(lv.remaining_range_km)) : null;
    const fuelSoc = (lv && lv.fuel_soc != null && isFinite(Number(lv.fuel_soc)) && Number(lv.fuel_soc) >= 0) ? Number(lv.fuel_soc) : null;
    const fuelKm = (lv && lv.fuel_range_km != null && Number(lv.fuel_range_km) > 0) ? Math.round(Number(lv.fuel_range_km)) : null;
    const combKm = (lv && lv.combined_range_km != null && Number(lv.combined_range_km) > 0) ? Math.round(Number(lv.combined_range_km)) : null;

    let socLabel = "电量";
    let socText = "";
    let socTone = "normal";
    if (chargeState === 1 && !isDriving) {
      socLabel = "⚡ 充电中";
      socTone = "charging";
      const pwrNum = (lv && lv.charging_power_kw != null && Number(lv.charging_power_kw) >= 0.3) ? Number(lv.charging_power_kw) : null;
      const remMin = (lv && lv.charge_remain_min != null && Number(lv.charge_remain_min) > 0) ? Math.round(Number(lv.charge_remain_min)) : 0;
      const remStr = remMin > 0
        ? (remMin < 60 ? ("余" + remMin + "分") : ("余" + Math.floor(remMin / 60) + "h" + (remMin % 60 ? (remMin % 60) + "m" : "")))
        : "";
      const extras = [];
      if (pwrNum != null) extras.push(pwrNum.toFixed(1) + " kW");
      if (remStr) extras.push(remStr);
      socText = (socStr || "--%") + (extras.length ? (" · " + extras.join(" ")) : "");
    } else if (chargeState === 2 && !isDriving && socNum != null && socNum >= 99.5) {
      socLabel = "⚡ 已充满";
      socTone = "charging";
      socText = socStr + (elecKm != null ? (" · " + elecKm + " km") : "");
    } else if (chargeState === 3 && !isDriving) {
      socLabel = "⚠️ 充电故障";
      socTone = "alert";
      socText = socStr || "请检查";
    } else if (chargeState === 4 && !isDriving) {
      socLabel = "预约充电";
      socText = (socStr || "--%") + (elecKm != null ? (" · " + elecKm + " km") : "");
    } else if (socStr) {
      if (socNum != null && socNum < 15) socTone = "warn";
      if (fuelSoc != null && (fuelKm != null || combKm != null)) {
        const ePart = elecKm != null ? (elecKm + " km") : (combKm != null ? ("综合 " + combKm + " km") : "");
        const fPart = fuelKm != null ? ("油 " + fuelKm + " km") : ("油 " + Math.round(fuelSoc) + "%");
        socText = socStr + (ePart ? (" · " + ePart) : "") + " · " + fPart;
      } else {
        socText = socStr + (elecKm != null ? (" · " + elecKm + " km") : "");
      }
    }

    const socTitleParts = [];
    if (socStr) socTitleParts.push("当前电量: " + socStr);
    if (elecKm != null) socTitleParts.push("纯电续航: " + elecKm + " km");
    if (fuelKm != null) socTitleParts.push("燃油续航: " + fuelKm + " km");
    if (combKm != null) socTitleParts.push("综合续航: " + combKm + " km");
    let odoVal = (lv && lv.mileage_km != null && Number(lv.mileage_km) > 0) ? Number(lv.mileage_km) : null;
    if (odoVal == null) {
      for (const t of tripArr) {
        if (!t) continue;
        const em = Number(t.end_mileage);
        const sm = Number(t.start_mileage);
        if (isFinite(em) && em > 0 && (odoVal == null || em > odoVal)) odoVal = em;
        if (isFinite(sm) && sm > 0 && (odoVal == null || sm > odoVal)) odoVal = sm;
      }
    }
    const odoText = odoVal != null ? fmtOdometerKm(odoVal) : "";
    const odoTitle = odoText ? ("整车仪表盘累计总里程: " + odoText) : "";
    if (odoText) socTitleParts.push("整车总里程: " + odoText);
    if (lv && lv.min_battery_temp_c != null && isFinite(Number(lv.min_battery_temp_c))) {
      socTitleParts.push("电池最低温: " + fmtCompactTemp(lv.min_battery_temp_c));
    }

    // 3. 车内温度 + 空调运行状态
    let tempText = "";
    let tempTone = "normal";
    const inTempStr = lv ? fmtCompactTemp(lv.interior_temp_c) : "";
    const acOn = Boolean(lv && lv.ac_on === true);
    const acSetStr = lv ? fmtCompactTemp(lv.ac_target_temp_c) : "";
    if (inTempStr) {
      if (acOn) {
        tempText = inTempStr + " · 空调" + (acSetStr ? (" " + acSetStr) : "开");
        tempTone = "active";
      } else {
        tempText = inTempStr;
      }
    } else if (acOn) {
      tempText = "空调" + (acSetStr ? (" " + acSetStr) : "已开启");
      tempTone = "active";
    }
    const tempTitleParts = [];
    if (inTempStr) tempTitleParts.push("车内实测温度: " + inTempStr);
    if (lv && lv.ac_on != null) tempTitleParts.push("空调状态: " + (acOn ? ("开启" + (acSetStr ? ("（设定 " + acSetStr + "）") : "")) : "关闭"));
    if (lv && lv.min_battery_temp_c != null) tempTitleParts.push("动力电池最低温: " + fmtCompactTemp(lv.min_battery_temp_c));

    // 4. 门锁 / 车窗 / 舱门 / 哨兵 / 四轮胎压安防胶囊
    let guardText = "";
    let guardTone = "normal";
    const openDoors = (lv && Array.isArray(lv.open_doors)) ? lv.open_doors.filter(Boolean) : [];
    const openWins = (lv && Array.isArray(lv.open_windows)) ? lv.open_windows.filter(Boolean) : [];
    const locked = lv ? lv.locked : null;
    const sentry = Boolean(lv && lv.sentry_mode === true);
    const tires = (lv && lv.tires_kpa && typeof lv.tires_kpa === "object") ? lv.tires_kpa : null;
    const tireNums = tires ? [tires.lf, tires.rf, tires.lr, tires.rr].filter(v => v != null && isFinite(Number(v))).map(Number) : [];
    const lowTire = tireNums.some(v => v < 200);
    const highTire = tireNums.some(v => v > 320);

    if (openDoors.length > 0) {
      guardText = "⚠️ " + (openDoors.length === 1 ? (openDoors[0] + "未关") : (openDoors[0] + "等" + openDoors.length + "处未关"));
      guardTone = "warn";
    } else if (!isDriving && locked === false) {
      guardText = openWins.length > 0 ? "⚠️ 未锁·窗未关" : "⚠️ 未落锁";
      guardTone = "warn";
    } else if (!isDriving && openWins.length > 0) {
      guardText = "⚠️ " + (openWins.length === 1 ? (openWins[0] + "窗未关") : ("车窗未关(" + openWins.length + ")"));
      guardTone = "warn";
    } else if (lowTire) {
      guardText = "⚠️ 胎压偏低";
      guardTone = "warn";
    } else if (highTire) {
      guardText = "⚠️ 胎压偏高";
      guardTone = "warn";
    } else if (!isDriving && locked === true) {
      guardText = sentry ? "已落锁 · 哨兵" : "已落锁";
      guardTone = "good";
    } else if (!isDriving && sentry) {
      guardText = "哨兵开启";
      guardTone = "good";
    }

    const guardTitleParts = [];
    if (locked != null) guardTitleParts.push("门锁: " + (locked ? "已落锁" : "未落锁"));
    if (openDoors.length) guardTitleParts.push("未关舱门: " + openDoors.join("、"));
    if (openWins.length) guardTitleParts.push("未关车窗: " + openWins.join("、"));
    if (lv && lv.sentry_mode != null) guardTitleParts.push("哨兵模式: " + (sentry ? "开启" : "关闭"));
    if (tires && tireNums.length > 0) {
      const fp = (v) => (v != null && isFinite(Number(v))) ? Math.round(Number(v)) : "--";
      guardTitleParts.push("四轮胎压(kPa): 左前" + fp(tires.lf) + " / 右前" + fp(tires.rf) + " / 左后" + fp(tires.lr) + " / 右后" + fp(tires.rr));
    }
    if (odoText) guardTitleParts.push("整车总里程: " + odoText);
    if (syncAge) guardTitleParts.push("车况更新: " + syncAge);

    const hasAnyVisible = Boolean(locText || socText || tempText || odoText || guardText);
    if (!hasAnyVisible) return null;

    return {
      hasCoords,
      targetLat,
      targetLon,
      isDriving,
      activeTripId: activeTrip ? activeTrip.id : null,
      locText,
      locTitle: locTitleParts.join(" · "),
      socLabel,
      socText,
      socTone,
      socTitle: socTitleParts.join(" · "),
      tempText,
      tempTone,
      tempTitle: tempTitleParts.join(" · "),
      odoText,
      odoTitle,
      guardText,
      guardTone,
      guardTitle: guardTitleParts.join(" · ")
    };
  }

  function renderLiveVehicleTopBar() {
    const wrap = $("liveVehicleStats");
    if (!wrap) return;
    const src = liveVehicleData || (statusData && statusData.live_vehicle) || null;
    const info = formatLiveVehicleTelemetry(src, allTrips, Date.now());
    if (!info) {
      wrap.style.display = "none";
      return;
    }
    wrap.style.display = "inline-flex";

    const locChip = $("statLocChip");
    if (info.locText) {
      locChip.style.display = "inline-flex";
      locChip.classList.toggle("clickable", info.hasCoords);
      locChip.title = info.locTitle || "车辆当前位置";
      $("statLiveLoc").textContent = info.locText;
    } else {
      locChip.style.display = "none";
    }

    const socWrap = $("statLiveSocWrap");
    if (info.socText) {
      socWrap.style.display = "inline";
      socWrap.className = info.socTone !== "normal" ? ("stat-tone-" + info.socTone) : "";
      socWrap.title = info.socTitle || "";
      $("statLiveSocLbl").textContent = info.socLabel;
      $("statLiveSoc").textContent = info.socText;
    } else {
      socWrap.style.display = "none";
    }

    const tempWrap = $("statLiveTempWrap");
    if (info.tempText) {
      tempWrap.style.display = "inline";
      tempWrap.className = info.tempTone !== "normal" ? ("stat-tone-" + info.tempTone) : "";
      tempWrap.title = info.tempTitle || "";
      $("statLiveTemp").textContent = info.tempText;
    } else {
      tempWrap.style.display = "none";
    }

    const odoWrap = $("statLiveOdoWrap");
    if (odoWrap) {
      if (info.odoText) {
        odoWrap.style.display = "inline";
        odoWrap.title = info.odoTitle || "";
        $("statLiveOdo").textContent = info.odoText;
      } else {
        odoWrap.style.display = "none";
      }
    }

    const guardWrap = $("statLiveGuardWrap");
    if (info.guardText) {
      guardWrap.style.display = "inline-flex";
      guardWrap.className = "stat-guard-chip" + (info.guardTone === "warn" ? " warn" : (info.guardTone === "good" ? " good" : ""));
      guardWrap.title = info.guardTitle || "";
      $("statLiveGuard").textContent = info.guardText;
    } else {
      guardWrap.style.display = "none";
    }
  }

  function renderTopBar() {
    const poller = (statusData && statusData.poller) || {};
    const sess = (statusData && statusData.session) || {};
    const paused = !!poller.paused;
    const wafCooling = !!poller.waf_circuit_open;
    $("pollerDot").className = "status-dot" + ((paused || wafCooling) ? " paused" : "");
    const car = sess.car_type ? (" · " + sess.car_type) : "";
    const ver = (statusData && statusData.server_version) ? (" · v" + statusData.server_version) : "";
    const role = !sess.logged_in ? "待同步凭据" : (paused ? "已暂停" : (wafCooling ? "WAF避险冷却中" : "采集中"));
    $("roleBadge").textContent = role + car + ver;

    renderLiveVehicleTopBar();

    const now = new Date();
    const curYm = now.getFullYear() + "-" + pad2(now.getMonth() + 1);
    let totalKm = 0, monthKm = 0;
    for (const t of allTrips) {
      const d = Number(t.distance_km) || 0;
      totalKm += d;
      if (fmtDateKey(t.start_time_ms).startsWith(curYm)) monthKm += d;
    }
    $("statTrips").textContent = allTrips.length + " 次 / " + totalKm.toFixed(1) + " km";
    $("statMonthKm").textContent = monthKm.toFixed(1) + " km";

    const cycles = (chargeData && Array.isArray(chargeData.cycles)) ? chargeData.cycles : [];
    if (cycles.length > 0) {
      const sumKwh = cycles.reduce((acc, c) => acc + (Number(c.energy_kwh) || 0), 0);
      $("statCharge").textContent = cycles.length + " 次 / " + sumKwh.toFixed(0) + " kWh";
    } else {
      $("statCharge").textContent = "-";
    }
    renderStorageTelemetry(statusData && statusData.storage);

    const tb = document.querySelector(".topbar");
    if (tb && tb.offsetHeight > 0 && tb.offsetHeight !== lastTopbarHeight) {
      lastTopbarHeight = tb.offsetHeight;
      if (typeof resizeCanvas === "function" && canvas && canvas.parentElement) {
        window.requestAnimationFrame(resizeCanvas);
      }
    }
  }

  // ==================== 侧边栏过滤与行程列表渲染（方式 A-1：跨年下拉账单 + 月度可折叠分组） ====================
  function closeYearDropdown() {
    yearDropdownOpen = false;
    const dd = $("yearDropdown");
    if (dd) dd.classList.remove("open");
  }

  function renderYearFilterControls(yearSummary, curYear) {
    const tabsWrap = $("rangeTabs");
    const allBtn = $("btnAllYears");
    const dd = $("yearDropdown");
    if (!tabsWrap || !allBtn || !dd) return;

    if (selectedYear !== "all" && !yearSummary.years.some(y => String(y.year) === String(selectedYear))) {
      selectedYear = "all";
    }

    if (!yearSummary.isMultiYear) {
      tabsWrap.classList.remove("has-years");
      allBtn.textContent = "全部";
      closeYearDropdown();
      dd.innerHTML = "";
    } else {
      tabsWrap.classList.add("has-years");
      const btnLabel = selectedYear === "all" ? "全部年份" : (selectedYear + "年");
      allBtn.innerHTML = '<span>' + escHtml(btnLabel) + '</span><span class="mini-arrow">▾</span>';

      let itemsHtml =
        '<div class="yd-item' + (selectedYear === "all" ? ' selected' : '') + '" data-pick-year="all">' +
          '<div class="yd-left"><span class="yd-dot"></span><span>全部年份</span></div>' +
          '<div class="yd-right">' + yearSummary.totalCount.toLocaleString() + ' 趟 · ' + Math.round(yearSummary.totalKm).toLocaleString() + ' km</div>' +
        '</div>';
      for (const y of yearSummary.years) {
        const isSel = String(y.year) === String(selectedYear);
        const ySuffix = y.year === curYear ? " (今年)" : "";
        itemsHtml +=
          '<div class="yd-item' + (isSel ? ' selected' : '') + '" data-pick-year="' + y.year + '">' +
            '<div class="yd-left"><span class="yd-dot"></span><span>' + y.year + ' 年' + ySuffix + '</span></div>' +
            '<div class="yd-right">' + y.count.toLocaleString() + ' 趟 · ' + Math.round(y.km).toLocaleString() + ' km</div>' +
          '</div>';
      }
      const prevYdScroll = dd.querySelector(".yd-scroll") ? dd.querySelector(".yd-scroll").scrollTop : 0;
      dd.innerHTML =
        '<div class="yd-title"><span>按年份筛选（共 ' + yearSummary.years.length + ' 年）</span><span>趟数 · 年度里程</span></div>' +
        '<div class="yd-scroll">' + itemsHtml + '</div>';
      const nextYdScrollEl = dd.querySelector(".yd-scroll");
      if (nextYdScrollEl && prevYdScroll > 0) nextYdScrollEl.scrollTop = prevYdScroll;
      dd.classList.toggle("open", yearDropdownOpen);
    }

    document.querySelectorAll("#rangeTabs .filter-tab").forEach(b => {
      const bDays = Number(b.getAttribute("data-days")) || 0;
      b.classList.toggle("active", bDays === filterDays);
    });
  }

  function applyFiltersAndRenderList() {
    const nowMs = Date.now();
    const curYear = new Date(nowMs).getFullYear();
    const todayKey = fmtDateKey(nowMs);
    const q = searchQuery.trim().toLowerCase();

    const yearSummary = summarizeTripYears(allTrips);
    renderYearFilterControls(yearSummary, curYear);

    filteredTrips = allTrips.filter(t => {
      if (filterDays === 1) {
        if (fmtDateKey(t.start_time_ms) !== todayKey) return false;
      } else if (filterDays > 1) {
        if (nowMs - t.start_time_ms > filterDays * 86400000) return false;
      } else if (selectedYear !== "all") {
        if (String(new Date(t.start_time_ms).getFullYear()) !== String(selectedYear)) return false;
      }
      if (q) {
        const names = tripDisplayNames(t);
        const dt = new Date(t.start_time_ms);
        const yNum = dt.getFullYear();
        const mNum = dt.getMonth() + 1;
        const dNum = dt.getDate();
        const dayStr =
          fmtDayTitle(t.start_time_ms) + " " +
          fmtDateKey(t.start_time_ms) + " " +
          yNum + "年" + mNum + "月" + dNum + "日 " +
          yNum + "年" + pad2(mNum) + "月";
        const hay = (names.s + " " + names.e + " " + dayStr + " " + (t.distance_km || "")).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const container = $("tripList");
    if (!filteredTrips.length) {
      container.innerHTML = '<div class="empty-hint">暂无匹配的行程记录<br/>开车出行挂 D 挡后将自动采集并归档</div>';
      return;
    }

    const effectiveYrMode = filterDays === 0 ? selectedYear : "all";
    const monthGroups = groupTripsByMonthAndDay(filteredTrips, nowMs, effectiveYrMode);
    if (!monthsSeeded && monthGroups.length > 0) {
      expandedMonths.add(monthGroups[0].ym);
      monthsSeeded = true;
    }
    const autoExpandMode = q.length > 0 || filterDays > 0;

    const htmlParts = [];
    for (const mg of monthGroups) {
      const isMonthOpen = autoExpandMode
        ? !transientCollapsedMonths.has(mg.ym)
        : expandedMonths.has(mg.ym);
      const mhFuelHtml = mg.fuelLiters > 0
        ? (' · <span style="color:#f59e0b;font-weight:600;">' + mg.fuelLiters.toFixed(1) + 'L</span>')
        : '';
      htmlParts.push(
        '<div class="month-header" data-ym="' + escHtml(mg.ym) + '">' +
          '<div class="mh-left">' +
            '<span class="mh-caret' + (isMonthOpen ? ' open' : '') + '">▶</span>' +
            '<span>' + escHtml(mg.title) + '</span>' +
            '<span class="mh-badge">' + mg.count + ' 趟</span>' +
          '</div>' +
          '<div class="mh-right">' + mg.km.toFixed(1) + ' km' + mhFuelHtml + '</div>' +
        '</div>'
      );
      if (!isMonthOpen) continue;

      for (const g of mg.days) {
        const dayFuelHtml = g.fuelLiters > 0
          ? (' · <span style="color:#f59e0b;font-weight:600;">' + g.fuelLiters.toFixed(1) + 'L</span>')
          : '';
        htmlParts.push(
          '<div class="day-header"><span class="' + (g.isToday ? 'today-dot' : '') + '">' + escHtml(g.title) + '</span><span>' +
          g.trips.length + ' 趟 · ' + g.km.toFixed(1) + ' km' + dayFuelHtml + '</span></div>'
        );
        for (const t of g.trips) {
          const names = tripDisplayNames(t);
          const isSel = t.id === selectedTripId;
          const isLive = t.status === "active";
          const dist = (Number(t.distance_km) || 0).toFixed(1);
          const dur = tripDurationMin(t, nowMs);
          const timeSpan = fmtHHMM(t.start_time_ms) + "–" + (isLive ? "今" : fmtHHMM(t.end_time_ms));
          const fm = computeWebTripFuelMetrics(t);
          const baseSocSpan = fmtTripSocSpan(t.start_soc, t.end_soc);
          const socSpan = (fm && (fm.sf > 0 || fm.ef > 0))
            ? fmtReevOrEvTripSocSpan(t.start_soc, t.end_soc, fm)
            : baseSocSpan;
          let fuelTag = '';
          if (fm && fm.liters > 0 && fm.refueled) {
            const addTxt = fm.refueledLiters >= 0.5 ? ('加油+' + fm.refueledLiters.toFixed(1) + 'L') : '途中有加油';
            fuelTag = '<span style="color:#f59e0b;font-weight:600;">耗油 ' + fm.liters.toFixed(1) + 'L · ' + addTxt + '</span>';
          } else if (fm && fm.refueled) {
            const addTxt = fm.refueledLiters >= 0.5 ? ('途中有加油 +' + fm.refueledLiters.toFixed(1) + 'L') : '途中有加油';
            fuelTag = '<span style="color:#f59e0b;font-weight:600;">' + addTxt + '</span>';
          } else if (fm && fm.liters > 0) {
            fuelTag = '<span style="color:#f59e0b;font-weight:600;">耗油 ' + fm.liters.toFixed(1) + 'L</span>';
          }
          htmlParts.push(
            '<div class="trip-item' + (isSel ? ' selected' : '') + '" data-tid="' + t.id + '">' +
              '<div class="trip-route">' +
                (isLive ? '<span class="live-tag">进行中</span>' : '') +
                '<span>' + escHtml(names.s) + '</span>' +
                '<span class="arrow">→</span>' +
                '<span>' + escHtml(names.e) + '</span>' +
              '</div>' +
              '<div class="trip-meta">' +
                '<span>' + timeSpan + '</span>' +
                '<span class="trip-dist">' + dist + ' km</span>' +
                '<span>' + dur + ' 分钟</span>' +
                (fuelTag ? fuelTag : '') +
                (socSpan ? '<span>' + socSpan + '</span>' : '') +
              '</div>' +
            '</div>'
          );
        }
      }
    }
    const prevScrollTop = container.scrollTop;
    container.innerHTML = htmlParts.join("");
    if (prevScrollTop > 0) container.scrollTop = prevScrollTop;
  }

  $("tripList").addEventListener("click", function(ev) {
    const mh = ev.target.closest(".month-header");
    if (mh) {
      const ym = mh.getAttribute("data-ym");
      if (!ym) return;
      const autoExpandMode = searchQuery.trim().length > 0 || filterDays > 0;
      if (autoExpandMode) {
        if (transientCollapsedMonths.has(ym)) transientCollapsedMonths.delete(ym);
        else transientCollapsedMonths.add(ym);
      } else {
        if (expandedMonths.has(ym)) expandedMonths.delete(ym);
        else expandedMonths.add(ym);
      }
      applyFiltersAndRenderList();
      return;
    }
    const card = ev.target.closest(".trip-item");
    if (!card) return;
    const tid = Number(card.getAttribute("data-tid"));
    if (tid) {
      $("sidebar").classList.remove("mobile-open");
      selectTrip(tid);
    }
  });

  $("searchInput").addEventListener("input", function(ev) {
    searchQuery = ev.target.value || "";
    transientCollapsedMonths.clear();
    applyFiltersAndRenderList();
  });

  $("rangeTabs").addEventListener("click", function(ev) {
    const btn = ev.target.closest(".filter-tab");
    if (!btn) return;
    const targetDays = Number(btn.getAttribute("data-days")) || 0;
    if (targetDays === 0) {
      const yearSummary = summarizeTripYears(allTrips);
      if (yearSummary.isMultiYear) {
        if (filterDays === 0) {
          yearDropdownOpen = !yearDropdownOpen;
        } else {
          filterDays = 0;
          transientCollapsedMonths.clear();
          yearDropdownOpen = Boolean(ev.target.closest(".mini-arrow"));
        }
      } else {
        filterDays = 0;
        selectedYear = "all";
        transientCollapsedMonths.clear();
        closeYearDropdown();
      }
    } else {
      filterDays = targetDays;
      transientCollapsedMonths.clear();
      closeYearDropdown();
    }
    applyFiltersAndRenderList();
  });

  $("yearDropdown").addEventListener("click", function(ev) {
    const item = ev.target.closest(".yd-item");
    if (!item) return;
    const picked = item.getAttribute("data-pick-year") || "all";
    selectedYear = picked;
    filterDays = 0;
    transientCollapsedMonths.clear();
    closeYearDropdown();
    const firstMatch = picked === "all"
      ? allTrips[0]
      : allTrips.find(t => t && t.start_time_ms && String(new Date(t.start_time_ms).getFullYear()) === String(picked));
    if (firstMatch && firstMatch.start_time_ms) {
      expandedMonths.add(fmtMonthKey(firstMatch.start_time_ms));
    }
    applyFiltersAndRenderList();
  });

  document.addEventListener("click", function(ev) {
    if (!yearDropdownOpen) return;
    if (!ev.target.closest("#sideControls")) {
      closeYearDropdown();
    }
  });
  document.addEventListener("keydown", function(ev) {
    if (ev.key === "Escape" && yearDropdownOpen) {
      closeYearDropdown();
    }
  });

  $("menuBtn").addEventListener("click", function() {
    $("sidebar").classList.toggle("mobile-open");
  });

  $("btnRefresh").addEventListener("click", function() {
    trackCache.clear();
    reloadAllData(true);
  });

  // ==================== 单趟轨迹点加载与详情渲染 ====================
  let currentBatterySummary = null;

  function pointPowerKw(pt) {
    if (!pt || pt.voltage_v == null || pt.current_a == null) return null;
    const v = Number(pt.voltage_v);
    const a = Number(pt.current_a);
    return (isFinite(v) && isFinite(a)) ? ((v * a) / 1000) : null;
  }

  function computeBatterySummary(pts) {
    if (!Array.isArray(pts) || !pts.length) return null;
    const volts = [], currs = [], pwrs = [], bTemps = [], cTemps = [];
    let anyThermal = false;
    const pwrSeries = new Array(pts.length).fill(null);
    const tempSeries = new Array(pts.length).fill(null);

    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      if (!p) continue;
      if (p.voltage_v != null && isFinite(Number(p.voltage_v))) volts.push(Number(p.voltage_v));
      if (p.current_a != null && isFinite(Number(p.current_a))) currs.push(Number(p.current_a));
      const pk = pointPowerKw(p);
      if (pk != null) { pwrs.push(pk); pwrSeries[i] = pk; }
      if (p.battery_temp_c != null && isFinite(Number(p.battery_temp_c))) {
        const bt = Number(p.battery_temp_c);
        bTemps.push(bt);
        tempSeries[i] = bt;
      }
      if (p.interior_temp_c != null && isFinite(Number(p.interior_temp_c))) cTemps.push(Number(p.interior_temp_c));
      if (Number(p.thermal_active) === 1) anyThermal = true;
    }

    if (!volts.length && !currs.length && !bTemps.length && !cTemps.length) return null;

    const avg = arr => arr.reduce((s, x) => s + x, 0) / arr.length;
    const minVal = arr => {
      let m = arr[0];
      for (let i = 1; i < arr.length; i++) if (arr[i] < m) m = arr[i];
      return m;
    };
    const maxVal = arr => {
      let m = arr[0];
      for (let i = 1; i < arr.length; i++) if (arr[i] > m) m = arr[i];
      return m;
    };
    const maxAbsVal = arr => {
      let m = Math.abs(arr[0]);
      for (let i = 1; i < arr.length; i++) {
        const v = Math.abs(arr[i]);
        if (v > m) m = v;
      }
      return m;
    };
    const voltTxt = volts.length ? (avg(volts).toFixed(1) + " V") : "--";
    let currTxt = "--";
    if (currs.length) {
      const meanC = avg(currs);
      const peakC = maxAbsVal(currs);
      const peakFmt = peakC >= 10 ? String(Math.round(peakC)) : peakC.toFixed(1);
      currTxt = meanC.toFixed(1) + "/" + peakFmt + " A";
    }
    const bTempMin = bTemps.length ? minVal(bTemps) : 0;
    const bTempMax = bTemps.length ? maxVal(bTemps) : 1;
    const bTempTxt = bTemps.length ? (bTempMin.toFixed(1) + "~" + bTempMax.toFixed(1) + " °C") : "--";
    const cTempTxt = cTemps.length ? (minVal(cTemps).toFixed(1) + "~" + maxVal(cTemps).toFixed(1) + " °C") : "--";

    const maxDrive = pwrs.length ? Math.max(0, maxVal(pwrs)) : 0;
    const minRegen = pwrs.length ? Math.min(0, minVal(pwrs)) : 0;
    let peakTxt = "实时曲线";
    if (pwrs.length) {
      const driveTxt = maxDrive >= 0.05 ? ("-" + maxDrive.toFixed(1)) : "0.0";
      peakTxt = minRegen < -0.3
        ? ("耗 " + driveTxt + " / 回 +" + Math.abs(minRegen).toFixed(1) + " kW")
        : ("峰值 " + driveTxt + " kW");
    }

    return {
      voltTxt,
      currTxt,
      bTempTxt,
      cTempTxt,
      peakTxt,
      anyThermal,
      hasPower: pwrs.length > 0,
      hasBatTemp: bTemps.length > 0,
      hasSpark: (pwrs.length >= 2 || bTemps.length >= 2),
      pwrMin: minRegen,
      pwrMax: pwrs.length ? Math.max(1, maxDrive) : 1,
      tempMin: bTempMin,
      tempMax: bTempMax,
      pwrSeries,
      tempSeries
    };
  }

  function updateBatterySectionForPoints(pts) {
    currentBatterySummary = computeBatterySummary(pts);
    const sec = $("dtBatterySection");
    if (!currentBatterySummary) {
      sec.classList.add("hidden");
      $("livePwrWrap").style.display = "none";
      $("liveBatTempWrap").style.display = "none";
      return;
    }
    $("dtVoltStat").textContent = currentBatterySummary.voltTxt;
    $("dtCurrStat").textContent = currentBatterySummary.currTxt;
    $("dtBatTempStat").textContent = currentBatterySummary.bTempTxt;
    $("dtCabinTempStat").textContent = currentBatterySummary.cTempTxt;
    $("dtPwrPeakTxt").textContent = currentBatterySummary.peakTxt;
    $("dtThermalBadge").classList.toggle("hidden", !currentBatterySummary.anyThermal);
    $("dtSparkWrap").style.display = currentBatterySummary.hasSpark ? "block" : "none";
    $("livePwrWrap").style.display = currentBatterySummary.hasPower ? "inline" : "none";
    $("liveBatTempWrap").style.display = currentBatterySummary.hasBatTemp ? "inline" : "none";
    sec.classList.remove("hidden");
    requestAnimationFrame(drawBatterySparkline);
  }

  function drawBatterySparkline() {
    if (!currentBatterySummary || !currentBatterySummary.hasSpark || !currentPoints.length) return;
    const sc = $("dtSparkCanvas");
    if (!sc) return;
    const rect = sc.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const sw = rect.width, sh = rect.height;
    const targetW = Math.floor(sw * dpr), targetH = Math.floor(sh * dpr);
    if (sc.width !== targetW || sc.height !== targetH) {
      sc.width = targetW;
      sc.height = targetH;
    }
    const sctx = sc.getContext("2d");
    sctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    sctx.clearRect(0, 0, sw, sh);

    const n = currentPoints.length;
    const padX = 3, padY = 4;
    const innerW = Math.max(1, sw - padX * 2);
    const innerH = Math.max(1, sh - padY * 2);
    const xOf = idx => padX + (n > 1 ? (idx / (n - 1)) * innerW : innerW * 0.5);

    // 1. 功率面积折线（0 kW 基准虚线上方 = +动能回收，下方 = -行车消耗，与电池收支正负号一致）
    if (currentBatterySummary.hasPower) {
      let pMin = Math.min(-1.0, currentBatterySummary.pwrMin);
      let pMax = Math.max(1.0, currentBatterySummary.pwrMax);
      if (pMax - pMin < 1.0) pMax = pMin + 1.0;
      const yPwr = val => padY + ((val - pMin) / (pMax - pMin)) * innerH;
      const yZero = yPwr(0);

      if (pMin < -0.2) {
        sctx.save();
        sctx.setLineDash([3, 3]);
        sctx.strokeStyle = "rgba(255,255,255,0.16)";
        sctx.lineWidth = 1;
        sctx.beginPath();
        sctx.moveTo(padX, yZero);
        sctx.lineTo(sw - padX, yZero);
        sctx.stroke();
        sctx.restore();
      }

      const ptsP = [];
      for (let i = 0; i < n; i++) {
        const v = currentBatterySummary.pwrSeries[i];
        if (v != null) ptsP.push({ x: xOf(i), y: yPwr(v) });
      }
      if (ptsP.length >= 2) {
        sctx.beginPath();
        sctx.moveTo(ptsP[0].x, yZero);
        for (let k = 0; k < ptsP.length; k++) sctx.lineTo(ptsP[k].x, ptsP[k].y);
        sctx.lineTo(ptsP[ptsP.length - 1].x, yZero);
        sctx.closePath();
        sctx.fillStyle = "rgba(0, 200, 83, 0.16)";
        sctx.fill();

        sctx.beginPath();
        sctx.moveTo(ptsP[0].x, ptsP[0].y);
        for (let k = 1; k < ptsP.length; k++) sctx.lineTo(ptsP[k].x, ptsP[k].y);
        sctx.strokeStyle = "#00c853";
        sctx.lineWidth = 1.6;
        sctx.stroke();
      }
    }

    // 2. 电池温度趋势线（暖琥珀 #F59E0B）
    if (currentBatterySummary.hasBatTemp) {
      let tMin = currentBatterySummary.tempMin;
      let tMax = currentBatterySummary.tempMax;
      if (tMax - tMin < 2.0) { tMin -= 1.0; tMax += 1.0; }
      const yTmp = val => padY + (1 - (val - tMin) / (tMax - tMin)) * innerH;
      const ptsT = [];
      for (let i = 0; i < n; i++) {
        const v = currentBatterySummary.tempSeries[i];
        if (v != null) ptsT.push({ x: xOf(i), y: yTmp(v) });
      }
      if (ptsT.length >= 2) {
        sctx.beginPath();
        sctx.moveTo(ptsT[0].x, ptsT[0].y);
        for (let k = 1; k < ptsT.length; k++) sctx.lineTo(ptsT[k].x, ptsT[k].y);
        sctx.strokeStyle = "#f59e0b";
        sctx.lineWidth = 1.4;
        sctx.stroke();
      }
    }

    // 3. 当前回放实时垂直游标
    if (n > 1) {
      const clamped = Math.max(0, Math.min(n - 1, progress));
      const cx = xOf(clamped);
      sctx.beginPath();
      sctx.moveTo(cx, 1);
      sctx.lineTo(cx, sh - 1);
      sctx.strokeStyle = "rgba(255, 255, 255, 0.78)";
      sctx.lineWidth = 1.2;
      sctx.stroke();
    }
  }

  async function selectTrip(tripId) {
    livePollGeneration++;
    liveVehicleFocusPin = null;
    cancelLiveGlide();
    stopPlayback();
    selectedTripId = tripId;
    currentBatterySummary = null;
    $("dtBatterySection").classList.add("hidden");
    $("livePwrWrap").style.display = "none";
    $("liveBatTempWrap").style.display = "none";
    const trip = allTrips.find(t => t.id === tripId);
    if (trip && trip.start_time_ms) {
      expandedMonths.add(fmtMonthKey(trip.start_time_ms));
    }
    applyFiltersAndRenderList();
    if (!trip) return;
    renderDetailCard(trip);

    if (trackCache.has(tripId) && trip.status !== "active") {
      setTrackPoints(trackCache.get(tripId), trip);
      return;
    }

    const reqGen = livePollGeneration;
    $("mapToast").textContent = "正在加载轨迹点...";
    $("mapToast").style.display = "block";
    try {
      const res = await apiFetch("./api/tracks?trip_id=" + encodeURIComponent(tripId));
      if (reqGen !== livePollGeneration || selectedTripId !== tripId) return;
      const pts = (res && Array.isArray(res.points)) ? res.points : [];
      if (trip.status !== "active" && pts.length > 0) {
        trackCache.set(tripId, pts);
      }
      $("mapToast").style.display = pts.length ? "none" : "block";
      if (!pts.length) $("mapToast").textContent = trip.status === "active" ? "车辆刚起步，等待首个 GPS 轨迹点..." : "该行程暂无轨迹坐标点";
      setTrackPoints(pts, trip);
      if (trip.status === "active") {
        followCar = true;
        $("btnFollowCar").classList.add("active");
      }
    } catch (err) {
      if (reqGen === livePollGeneration) {
        $("mapToast").textContent = "加载轨迹失败：" + err.message;
      }
    }
  }

  function renderDetailCard(trip) {
    const names = tripDisplayNames(trip);
    const nowRefMs = Date.now();
    const durMin = tripDurationMin(trip, nowRefMs);
    const dist = Number(trip.distance_km) || 0;
    const effEndMs = tripEffectiveEndMs(trip, nowRefMs);
    const durHours = Math.max(1 / 60, (effEndMs - trip.start_time_ms) / 3600000);
    const avgSpd = dist > 0 ? Math.round(dist / durHours) : 0;
    const maxSpd = Math.round(Number(trip.max_speed_kmh) || 0);
    let socHtml = "--";
    let energyLabelTxt = "消耗电量";
    let netBatteryKwhForNote = 0;
    const hasEc = trip.driver_ec_kwh != null || trip.ac_ec_kwh != null || trip.other_ec_kwh != null;
    const fm = computeWebTripFuelMetrics(trip);
    if (fm && fm.liters > 0) {
      energyLabelTxt = "本次能耗";
      const avgFuel = dist > 0 ? Math.min(dist < 2.0 ? 15.0 : 99.0, (fm.liters / dist) * 100) : 0;
      const rateSub = avgFuel > 0 ? ('<div style="font-size:10px;font-weight:500;opacity:0.74;margin-top:1px;">' + avgFuel.toFixed(1) + 'L/百' + (fm.refueled ? (fm.refueledLiters >= 0.5 ? (' · +' + fm.refueledLiters.toFixed(1) + 'L油') : ' · 加油') : '') + '</div>') : '';
      if (fm.genRechargedPct >= 1.5) {
        socHtml = '<span style="color:#f59e0b;">' + fm.liters.toFixed(1) + 'L</span> <span style="color:#00c853;font-size:11px;">反充+' + fm.genRechargedPct.toFixed(1) + '%</span>' + rateSub;
      } else if (trip.start_soc != null && trip.end_soc != null) {
        const sDrop = Math.max(0, Number(trip.start_soc) - Number(trip.end_soc));
        const netKwh = Math.round(((sDrop / 100.0) * resolveWebBatteryCapacityKwh(true)) * 10) / 10;
        netBatteryKwhForNote = netKwh;
        socHtml = '<span style="color:#f59e0b;">' + fm.liters.toFixed(1) + 'L</span>' +
          (netKwh > 0 ? (' + <span style="color:#00c853;">' + netKwh.toFixed(1) + '度</span>') : '') + rateSub;
      } else {
        socHtml = '<span style="color:#f59e0b;">' + fm.liters.toFixed(1) + 'L</span>' + rateSub;
      }
    } else if (fm && fm.refueled) {
      energyLabelTxt = "本次能耗";
      const baseElec = hasEc
        ? ((Math.max(0, Number(trip.driver_ec_kwh) || 0) + Math.max(0, Number(trip.ac_ec_kwh) || 0) + Math.max(0, Number(trip.other_ec_kwh) || 0)).toFixed(1) + " kWh")
        : fmtSocUsedFallback(trip.start_soc, trip.end_soc);
      const addSub = fm.refueledLiters >= 0.5 ? ('加油 +' + fm.refueledLiters.toFixed(1) + 'L') : '途中有加油';
      socHtml = escHtml(baseElec) + '<div style="font-size:10.2px;color:#f59e0b;font-weight:600;margin-top:1px;">' + addSub + '</div>';
    } else if (hasEc) {
      const sumEc = Math.max(0, Number(trip.driver_ec_kwh) || 0) +
        Math.max(0, Number(trip.ac_ec_kwh) || 0) +
        Math.max(0, Number(trip.other_ec_kwh) || 0);
      socHtml = escHtml(sumEc.toFixed(1) + " kWh");
    } else if (trip.start_soc != null && trip.end_soc != null) {
      socHtml = escHtml(fmtSocUsedFallback(trip.start_soc, trip.end_soc));
    }
    $("dtTitle").textContent = (trip.status === "active" ? "正在行驶中 · " : "") + fmtHHMM(trip.start_time_ms) + " 的行程";
    $("dtRoute").textContent = names.s + " → " + names.e;
    $("dtDist").textContent = dist.toFixed(1) + " km";
    $("dtDur").textContent = durMin + " 分钟";
    $("dtAvgSpd").textContent = avgSpd + " km/h";
    $("dtMaxSpd").textContent = maxSpd + " km/h";
    if ($("dtEnergyLbl")) $("dtEnergyLbl").textContent = energyLabelTxt;
    $("dtSocUsed").innerHTML = socHtml;
    $("dtPts").textContent = String(trip.point_count || currentPoints.length || 0);

    const ecSec = $("dtEcSection");
    if (hasEc) {
      const dKwh = Math.max(0, Number(trip.driver_ec_kwh) || 0);
      const aKwh = Math.max(0, Number(trip.ac_ec_kwh) || 0);
      const oKwh = Math.max(0, Number(trip.other_ec_kwh) || 0);
      const sumKwh = dKwh + aKwh + oKwh;
      if ($("dtEcTitle")) {
        $("dtEcTitle").textContent = (fm && fm.liters > 0 && sumKwh > netBatteryKwhForNote + 0.35)
          ? ("整车电驱负载构成（共 " + sumKwh.toFixed(1) + " kWh，含增程发电）")
          : "能耗构成";
      }
      $("dtEcDriveVal").textContent = dKwh.toFixed(1) + " kWh";
      $("dtEcAcVal").textContent = aKwh.toFixed(1) + " kWh";
      $("dtEcOtherVal").textContent = oKwh.toFixed(1) + " kWh";
      if (sumKwh > 0.001) {
        const dPct = Math.round((dKwh / sumKwh) * 100);
        const aPct = Math.round((aKwh / sumKwh) * 100);
        const oPct = Math.max(0, 100 - dPct - aPct);
        $("dtEcDrivePct").textContent = dPct + "%";
        $("dtEcAcPct").textContent = aPct + "%";
        $("dtEcOtherPct").textContent = oPct + "%";
        $("dtEcSegDrive").style.width = ((dKwh / sumKwh) * 100).toFixed(1) + "%";
        $("dtEcSegAc").style.width = ((aKwh / sumKwh) * 100).toFixed(1) + "%";
        $("dtEcSegOther").style.width = ((oKwh / sumKwh) * 100).toFixed(1) + "%";
      } else {
        $("dtEcDrivePct").textContent = "0%";
        $("dtEcAcPct").textContent = "0%";
        $("dtEcOtherPct").textContent = "0%";
        $("dtEcSegDrive").style.width = "100%";
        $("dtEcSegAc").style.width = "0%";
        $("dtEcSegOther").style.width = "0%";
      }
      ecSec.classList.remove("hidden");
    } else {
      ecSec.classList.add("hidden");
    }

    const maskedVin = (statusData && statusData.session && statusData.session.vin_masked) || maskVinLocal(trip.vin);
    $("dtVin").textContent = "车辆 " + maskedVin;
    $("detailCard").classList.remove("hidden");
  }

  function maskVinLocal(v) {
    const s = String(v || "").trim();
    return s.length >= 8 ? (s.slice(0, 4) + "****" + s.slice(-4)) : (s || "--");
  }

  $("dtClose").addEventListener("click", function() {
    $("detailCard").classList.add("hidden");
  });

  $("dtDeleteBtn").addEventListener("click", async function() {
    if (!selectedTripId) return;
    if (!window.confirm("确定从当前云端数据库永久删除这趟行程记录及轨迹点吗？")) return;
    try {
      await apiFetch("./api/trips/" + encodeURIComponent(selectedTripId) + "/delete", { method: "POST", json: {} });
      trackCache.delete(selectedTripId);
      selectedTripId = null;
      await reloadAllData(true);
    } catch (err) {
      window.alert("删除失败：" + err.message);
    }
  });

  // ==================== 高德矢量瓦片地图 + 60FPS 回放引擎 ====================
  function lon2bx(lon) { return ((lon + 180) / 360) * 256; }
  function lat2by(lat) {
    const rad = lat * Math.PI / 180;
    return (1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) * 128;
  }
  function bx2lon(bx) { return (bx / 256) * 360 - 180; }
  function by2lat(by) {
    const n = Math.PI - 2 * Math.PI * by / 256;
    return 180 / Math.PI * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
  }

  function speedColor(spd) {
    if (spd > 95) return "#15803d";
    if (spd >= 55) return "#16a34a";
    if (spd >= 30) return "#22c55e";
    if (spd >= 15) return "#f59e0b";
    return "#ef4444";
  }

  // 与手机 App (TrackReplayDialog) 同款向心 Catmull-Rom + 路口圆角 + 180° 掉头贝塞尔样条拟合
  function rebuildSplineControls() {
    const n = BASE_X.length;
    SEG_C1X.length = 0; SEG_C1Y.length = 0; SEG_C2X.length = 0; SEG_C2Y.length = 0;
    if (n < 2) return;
    const refLat = currentPoints.length ? (Number(currentPoints[0].lat) || 30.0) : 30.0;
    const cosLat = Math.max(0.2, Math.cos(refLat * Math.PI / 180));
    const metersPerUnit = (40075016.686 * cosLat) / 256.0;
    const eps = 0.20 / metersPerUnit;
    const minRoadArm = 5.0 / metersPerUnit;
    const minCornerSpan = 15.0 / metersPerUnit;
    const maxTurnSpan = 360.0 / metersPerUnit;
    const maxUturnSpan = 160.0 / metersPerUnit;
    const minUturnSpan = 6.0 / metersPerUnit;
    const maxUturnArm = 95.0 / metersPerUnit;
    const maxGeneralArm = 85.0 / metersPerUnit;
    const TENSION = 0.85;
    const STRAIGHT_MIN_COS = 0.970;

    function findPrevDistinct(idx) {
      for (let k = idx - 1; k >= 0; k--) {
        if (Math.hypot(BASE_X[idx] - BASE_X[k], BASE_Y[idx] - BASE_Y[k]) > eps) return k;
      }
      return -1;
    }
    function findNextDistinct(idx) {
      for (let k = idx + 1; k < n; k++) {
        if (Math.hypot(BASE_X[k] - BASE_X[idx], BASE_Y[k] - BASE_Y[idx]) > eps) return k;
      }
      return -1;
    }

    const lockedStartX = new Array(n - 1).fill(NaN);
    const lockedStartY = new Array(n - 1).fill(NaN);
    const lockedEndX = new Array(n - 1).fill(NaN);
    const lockedEndY = new Array(n - 1).fill(NaN);

    for (let i = 0; i < n - 1; i++) {
      const p0x = BASE_X[i], p0y = BASE_Y[i];
      const p1x = BASE_X[i + 1], p1y = BASE_Y[i + 1];
      const dx = p1x - p0x, dy = p1y - p0y;
      const segLen = Math.hypot(dx, dy);
      if (segLen <= eps) {
        SEG_C1X.push(p0x); SEG_C1Y.push(p0y);
        SEG_C2X.push(p1x); SEG_C2Y.push(p1y);
        continue;
      }
      const prevIdx = findPrevDistinct(i);
      const nextIdx = findNextDistinct(i + 1);
      const cx = dx / segLen, cy = dy / segLen;
      let hasIn = false, uInX = cx, uInY = cy, isStraightApproach = true;
      if (prevIdx >= 0) {
        const vx = p0x - BASE_X[prevIdx], vy = p0y - BASE_Y[prevIdx];
        const len = Math.hypot(vx, vy);
        if (len >= minRoadArm) {
          hasIn = true; uInX = vx / len; uInY = vy / len;
          const prev2Idx = findPrevDistinct(prevIdx);
          if (prev2Idx >= 0) {
            const v2x = BASE_X[prevIdx] - BASE_X[prev2Idx], v2y = BASE_Y[prevIdx] - BASE_Y[prev2Idx];
            const len2 = Math.hypot(v2x, v2y);
            if (len2 >= minRoadArm) isStraightApproach = ((v2x * uInX + v2y * uInY) / len2) >= STRAIGHT_MIN_COS;
          }
        }
      }
      let hasOut = false, uOutX = cx, uOutY = cy, isStraightExit = true;
      if (nextIdx >= 0) {
        const vx = BASE_X[nextIdx] - p1x, vy = BASE_Y[nextIdx] - p1y;
        const len = Math.hypot(vx, vy);
        if (len >= minRoadArm) {
          hasOut = true; uOutX = vx / len; uOutY = vy / len;
          const next2Idx = findNextDistinct(nextIdx);
          if (next2Idx >= 0) {
            const v2x = BASE_X[next2Idx] - BASE_X[nextIdx], v2y = BASE_Y[next2Idx] - BASE_Y[nextIdx];
            const len2 = Math.hypot(v2x, v2y);
            if (len2 >= minRoadArm) isStraightExit = ((uOutX * v2x + uOutY * v2y) / len2) >= STRAIGHT_MIN_COS;
          }
        }
      }

      const prevWasLocked = i > 0 && !isNaN(lockedEndX[i - 1]);
      if (!prevWasLocked) {
        if (hasIn && hasOut && segLen >= minUturnSpan && segLen <= maxUturnSpan) {
          const dotInOut = Math.max(-1, Math.min(1, uInX * uOutX + uInY * uOutY));
          const dotInChord = uInX * cx + uInY * cy;
          const dotChordOut = cx * uOutX + cy * uOutY;
          if (dotInOut < -0.35 && dotInChord > -0.75 && dotChordOut > -0.75) {
            const alongIn = dx * uInX + dy * uInY;
            const lateralW = Math.hypot(dx - alongIn * uInX, dy - alongIn * uInY);
            const radius = Math.max(lateralW * 0.5, segLen * 0.25);
            const bezierArc = (4.0 / 3.0) * radius;
            const armCap = Math.min(segLen * 1.35, maxUturnArm);
            const arm0 = Math.max(segLen * 0.25, Math.min(armCap, Math.max(0, alongIn) + bezierArc));
            const arm1 = Math.max(segLen * 0.25, Math.min(armCap, Math.max(0, -alongIn) + bezierArc));
            lockedStartX[i] = uInX; lockedStartY[i] = uInY;
            lockedEndX[i] = uOutX; lockedEndY[i] = uOutY;
            SEG_C1X.push(p0x + arm0 * uInX); SEG_C1Y.push(p0y + arm0 * uInY);
            SEG_C2X.push(p1x - arm1 * uOutX); SEG_C2Y.push(p1y - arm1 * uOutY);
            continue;
          }
        }
        if (hasIn && hasOut && isStraightApproach && isStraightExit && segLen >= minCornerSpan && segLen <= maxTurnSpan) {
          const cross1 = uInX * cy - uInY * cx;
          const cross2 = cx * uOutY - cy * uOutX;
          const denom = uInX * uOutY - uInY * uOutX;
          const dotInOutRaw = uInX * uOutX + uInY * uOutY;
          if (cross1 * cross2 > 1e-4 && Math.abs(denom) > 0.45 && dotInOutRaw <= 0.885) {
            const s0 = (dx * uOutY - dy * uOutX) / denom;
            const s1 = (uInX * dy - uInY * dx) / denom;
            if (s0 > 0 && s1 > 0 && s0 <= segLen * 1.85 && s1 <= segLen * 1.85) {
              const dotInOut = Math.max(-0.95, Math.min(0.95, dotInOutRaw));
              const theta = Math.acos(dotInOut);
              const tanHalf = Math.max(1e-4, Math.tan(theta * 0.5));
              const kappa = Math.max(0.38, Math.min(0.67, (4.0 / 3.0) * (Math.tan(theta * 0.25) / tanHalf)));
              const rTurn = Math.min(s0, s1);
              const arm0 = Math.max(segLen * 0.12, Math.min(segLen * 0.92, s0 - (1.0 - kappa) * rTurn));
              const arm1 = Math.max(segLen * 0.12, Math.min(segLen * 0.92, s1 - (1.0 - kappa) * rTurn));
              lockedStartX[i] = uInX; lockedStartY[i] = uInY;
              lockedEndX[i] = uOutX; lockedEndY[i] = uOutY;
              SEG_C1X.push(p0x + arm0 * uInX); SEG_C1Y.push(p0y + arm0 * uInY);
              SEG_C2X.push(p1x - arm1 * uOutX); SEG_C2Y.push(p1y - arm1 * uOutY);
              continue;
            }
          }
        }
      }

      const pPrevX = prevIdx >= 0 ? BASE_X[prevIdx] : (p0x - dx);
      const pPrevY = prevIdx >= 0 ? BASE_Y[prevIdx] : (p0y - dy);
      const pNextX = nextIdx >= 0 ? BASE_X[nextIdx] : (p1x + dx);
      const pNextY = nextIdx >= 0 ? BASE_Y[nextIdx] : (p1y + dy);
      const dt0 = Math.sqrt(Math.max(Math.hypot(p0x - pPrevX, p0y - pPrevY), eps));
      const dt1 = Math.sqrt(segLen);
      const dt2 = Math.sqrt(Math.max(Math.hypot(pNextX - p1x, pNextY - p1y), eps));

      let m0x = TENSION * dt1 * ((p0x - pPrevX) / dt0 - (p1x - pPrevX) / (dt0 + dt1) + dx / dt1);
      let m0y = TENSION * dt1 * ((p0y - pPrevY) / dt0 - (p1y - pPrevY) / (dt0 + dt1) + dy / dt1);
      let m1x = TENSION * dt1 * (dx / dt1 - (pNextX - p0x) / (dt1 + dt2) + (pNextX - p1x) / dt2);
      let m1y = TENSION * dt1 * (dy / dt1 - (pNextY - p0y) / (dt1 + dt2) + (pNextY - p1y) / dt2);

      const maxTan = Math.min(segLen * 1.10, maxGeneralArm * 3.0);
      const m0Len = Math.hypot(m0x, m0y);
      if (m0Len > maxTan && m0Len > 1e-12) { const sc = maxTan / m0Len; m0x *= sc; m0y *= sc; }
      const m1Len = Math.hypot(m1x, m1y);
      if (m1Len > maxTan && m1Len > 1e-12) { const sc = maxTan / m1Len; m1x *= sc; m1y *= sc; }

      SEG_C1X.push(p0x + m0x / 3.0); SEG_C1Y.push(p0y + m0y / 3.0);
      SEG_C2X.push(p1x - m1x / 3.0); SEG_C2Y.push(p1y - m1y / 3.0);
    }

    for (let i = 0; i < n - 1; i++) {
      const segLen = Math.hypot(BASE_X[i + 1] - BASE_X[i], BASE_Y[i + 1] - BASE_Y[i]);
      if (segLen <= eps) continue;
      const arm = Math.min(segLen * (TENSION / 3.0), maxGeneralArm);
      if (i > 0 && isNaN(lockedStartX[i]) && !isNaN(lockedEndX[i - 1])) {
        SEG_C1X[i] = BASE_X[i] + arm * lockedEndX[i - 1];
        SEG_C1Y[i] = BASE_Y[i] + arm * lockedEndY[i - 1];
      }
      if (i + 1 < n - 1 && isNaN(lockedEndX[i]) && !isNaN(lockedStartX[i + 1])) {
        SEG_C2X[i] = BASE_X[i + 1] - arm * lockedStartX[i + 1];
        SEG_C2Y[i] = BASE_Y[i + 1] - arm * lockedStartY[i + 1];
      }
    }
  }

  function interpolatePoint(prog) {
    if (!BASE_X.length) return null;
    if (BASE_X.length === 1) {
      return { i0: 0, i1: 0, t: 0, bx: BASE_X[0], by: BASE_Y[0], q0x: BASE_X[0], q0y: BASE_Y[0], r0x: BASE_X[0], r0y: BASE_Y[0], tx: 0, ty: 0 };
    }
    const maxI = BASE_X.length - 1;
    const clamped = Math.max(0, Math.min(maxI, prog));
    if (clamped >= maxI) {
      const lastSeg = maxI - 1;
      let tx = BASE_X[maxI] - (lastSeg < SEG_C2X.length ? SEG_C2X[lastSeg] : BASE_X[lastSeg]);
      let ty = BASE_Y[maxI] - (lastSeg < SEG_C2Y.length ? SEG_C2Y[lastSeg] : BASE_Y[lastSeg]);
      if (Math.hypot(tx, ty) <= 1e-11) {
        tx = BASE_X[maxI] - BASE_X[lastSeg];
        ty = BASE_Y[maxI] - BASE_Y[lastSeg];
      }
      return { i0: maxI, i1: maxI, t: 0, bx: BASE_X[maxI], by: BASE_Y[maxI], q0x: BASE_X[maxI], q0y: BASE_Y[maxI], r0x: BASE_X[maxI], r0y: BASE_Y[maxI], tx, ty };
    }
    const i0 = Math.floor(clamped);
    const i1 = Math.min(maxI, i0 + 1);
    const t = clamped - i0;
    const p0x = BASE_X[i0], p0y = BASE_Y[i0];
    const p1x = BASE_X[i1], p1y = BASE_Y[i1];
    const c1x = i0 < SEG_C1X.length ? SEG_C1X[i0] : p0x;
    const c1y = i0 < SEG_C1Y.length ? SEG_C1Y[i0] : p0y;
    const c2x = i0 < SEG_C2X.length ? SEG_C2X[i0] : p1x;
    const c2y = i0 < SEG_C2Y.length ? SEG_C2Y[i0] : p1y;

    const q0x = p0x + (c1x - p0x) * t;
    const q0y = p0y + (c1y - p0y) * t;
    const q1x = c1x + (c2x - c1x) * t;
    const q1y = c1y + (c2y - c1y) * t;
    const q2x = c2x + (p1x - c2x) * t;
    const q2y = c2y + (p1y - c2y) * t;
    const r0x = q0x + (q1x - q0x) * t;
    const r0y = q0y + (q1y - q0y) * t;
    const r1x = q1x + (q2x - q1x) * t;
    const r1y = q1y + (q2y - q1y) * t;
    const bx = r0x + (r1x - r0x) * t;
    const by = r0y + (r1y - r0y) * t;
    let tx = r1x - r0x;
    let ty = r1y - r0y;
    if (Math.hypot(tx, ty) <= 1e-11) {
      tx = p1x - p0x;
      ty = p1y - p0y;
    }
    return { i0, i1, t, bx, by, q0x, q0y, r0x, r0y, tx, ty };
  }

  function shortestAngleDiff(from, to) {
    let diff = (to - from + Math.PI) % (Math.PI * 2) - Math.PI;
    if (diff < -Math.PI) diff += Math.PI * 2;
    return diff;
  }

  function syncHeadingImmediate(prog) {
    const interp = interpolatePoint(prog);
    if (!interp) return;
    if (Math.hypot(interp.tx, interp.ty) > 1e-10) {
      curAngle = Math.atan2(interp.ty, interp.tx);
      angleInitialized = true;
      return;
    }
    const n = BASE_X.length;
    if (n < 2) return;
    const idx = Math.max(0, Math.min(n - 1, Math.round(prog)));
    for (let k = idx; k < n - 1; k++) {
      const dx = BASE_X[k + 1] - BASE_X[k], dy = BASE_Y[k + 1] - BASE_Y[k];
      if (Math.hypot(dx, dy) > 1e-10) { curAngle = Math.atan2(dy, dx); angleInitialized = true; return; }
    }
    for (let k = idx; k >= 1; k--) {
      const dx = BASE_X[k] - BASE_X[k - 1], dy = BASE_Y[k] - BASE_Y[k - 1];
      if (Math.hypot(dx, dy) > 1e-10) { curAngle = Math.atan2(dy, dx); angleInitialized = true; return; }
    }
  }

  function setFollowCar(enabled) {
    followCar = !!enabled;
    $("btnFollowCar").classList.toggle("active", followCar);
    if (followCar && currentPoints.length > 0) {
      const interp = interpolatePoint(progress);
      if (interp) {
        centerLon = bx2lon(interp.bx);
        centerLat = by2lat(interp.by);
        if (zoom < 14.8) zoom = 15.2;
        renderMap();
      }
    }
  }

  function setTrackPoints(pts, trip) {
    cancelLiveGlide();
    currentPoints = pts;
    currentTripIsLive = !!(trip && trip.status === "active");
    BASE_X.length = 0; BASE_Y.length = 0; SEG_COLORS.length = 0;
    for (let i = 0; i < pts.length; i++) {
      BASE_X.push(lon2bx(pts[i].lon));
      BASE_Y.push(lat2by(pts[i].lat));
      SEG_COLORS.push(speedColor(Number(pts[i].speed_kmh) || 0));
    }
    rebuildSplineControls();
    angleInitialized = false;
    $("dtPts").textContent = String(pts.length || (trip && trip.point_count) || 0);
    updateBatterySectionForPoints(pts);

    if (pts.length > 0) {
      progress = pts.length - 1; // 默认首次展示全段完整轨迹（点播放从 0 起播）
      syncHeadingImmediate(progress);
      const totalSec = Math.max(1, ((pts[pts.length - 1].ts_ms || 0) - (pts[0].ts_ms || 0)) / 1000);
      // 1x 基准对应真实行车秒数推进，×30 倍速即 15 分钟车程 30 秒播完
      basePtsPerSec = Math.max(0.08, (pts.length - 1) / totalSec);
      $("playbackDock").classList.remove("hidden");
      updatePlaybackHud();
      fitBounds();
    } else {
      $("playbackDock").classList.add("hidden");
      renderMap();
    }
  }

  function appendLiveTrackPoints(deltaPts, trip, shouldGlide) {
    if (!Array.isArray(deltaPts) || !deltaPts.length) return;
    const cleanDelta = deltaPts.filter(isValidTrackCoord);
    if (!cleanDelta.length) return;
    if (!currentPoints.length) {
      $("mapToast").style.display = "none";
      setTrackPoints(cleanDelta, trip);
      followCar = true;
      $("btnFollowCar").classList.add("active");
      return;
    }

    const prevProg = progress;
    for (let i = 0; i < cleanDelta.length; i++) {
      const p = cleanDelta[i];
      const latNum = Number(p.lat);
      const lonNum = Number(p.lon);
      currentPoints.push(p);
      BASE_X.push(lon2bx(lonNum));
      BASE_Y.push(lat2by(latNum));
      SEG_COLORS.push(speedColor(Number(p.speed_kmh) || 0));
    }
    rebuildSplineControls();
    const totalSec = Math.max(1, ((currentPoints[currentPoints.length - 1].ts_ms || 0) - (currentPoints[0].ts_ms || 0)) / 1000);
    basePtsPerSec = Math.max(0.08, (currentPoints.length - 1) / totalSec);
    $("dtPts").textContent = String(currentPoints.length);
    $("playbackDock").classList.remove("hidden");
    updateBatterySectionForPoints(currentPoints);

    const targetProg = currentPoints.length - 1;
    if (!shouldGlide || playing || targetProg <= prevProg) {
      updatePlaybackHud();
      renderMap();
      return;
    }

    cancelLiveGlide();
    const startProg = prevProg;
    const startPerf = performance.now();
    function stepLiveGlide(nowPerf) {
      const u = Math.min(1, Math.max(0, (nowPerf - startPerf) / LIVE_GLIDE_MS));
      const eased = 1 - Math.pow(1 - u, 3);
      progress = startProg + (targetProg - startProg) * eased;
      const interp = interpolatePoint(progress);
      if (interp) {
        if (Math.hypot(interp.tx, interp.ty) > 1e-10) {
          const targetAngle = Math.atan2(interp.ty, interp.tx);
          if (!angleInitialized) {
            curAngle = targetAngle;
            angleInitialized = true;
          } else {
            curAngle += shortestAngleDiff(curAngle, targetAngle) * 0.22;
          }
        }
        if (followCar) {
          const targetLat = by2lat(interp.by);
          const targetLon = bx2lon(interp.bx);
          centerLat += (targetLat - centerLat) * 0.22;
          centerLon += (targetLon - centerLon) * 0.22;
        }
      }
      updatePlaybackHud();
      renderMap();
      if (u < 1) {
        liveGlideRafId = requestAnimationFrame(stepLiveGlide);
      } else {
        progress = targetProg;
        liveGlideRafId = 0;
        updatePlaybackHud();
        renderMap();
      }
    }
    liveGlideRafId = requestAnimationFrame(stepLiveGlide);
  }

  function fitBounds() {
    if (!currentPoints.length) { renderMap(); return; }
    let minX = 256, maxX = 0, minY = 256, maxY = 0;
    for (let i = 0; i < BASE_X.length; i++) {
      if (BASE_X[i] < minX) minX = BASE_X[i];
      if (BASE_X[i] > maxX) maxX = BASE_X[i];
      if (BASE_Y[i] < minY) minY = BASE_Y[i];
      if (BASE_Y[i] > maxY) maxY = BASE_Y[i];
    }
    for (let i = 0; i < SEG_C1X.length; i++) {
      if (SEG_C1X[i] < minX) minX = SEG_C1X[i];
      if (SEG_C1X[i] > maxX) maxX = SEG_C1X[i];
      if (SEG_C1Y[i] < minY) minY = SEG_C1Y[i];
      if (SEG_C1Y[i] > maxY) maxY = SEG_C1Y[i];
      if (SEG_C2X[i] < minX) minX = SEG_C2X[i];
      if (SEG_C2X[i] > maxX) maxX = SEG_C2X[i];
      if (SEG_C2Y[i] < minY) minY = SEG_C2Y[i];
      if (SEG_C2Y[i] > maxY) maxY = SEG_C2Y[i];
    }
    centerLon = bx2lon((minX + maxX) * 0.5);
    centerLat = by2lat((minY + maxY) * 0.5);
    const spanX = Math.max(1e-6, maxX - minX);
    const spanY = Math.max(1e-6, maxY - minY);
    const padW = Math.max(120, (viewW - 310) * 0.72);
    const padH = Math.max(120, (viewH - 110) * 0.70);
    zoom = Math.max(4, Math.min(16.6, Math.min(Math.log2(padW / spanX), Math.log2(padH / spanY))));
    renderMap();
  }

  function bakeDarkTile(img) {
    try {
      const w = img.naturalWidth || 256, h = img.naturalHeight || 256;
      const c = document.createElement("canvas");
      c.width = w; c.height = h;
      const bctx = c.getContext("2d");
      bctx.filter = "invert(92%) hue-rotate(180deg) brightness(0.90) contrast(1.05)";
      bctx.drawImage(img, 0, 0, w, h);
      return c;
    } catch (_e) { return img; }
  }

  function getTile(tx, ty, tz) {
    const key = (mapDark ? "D:" : "L:") + tz + "/" + tx + "/" + ty;
    let entry = tileCache.get(key);
    if (entry) return entry;
    const img = new Image();
    img.crossOrigin = "anonymous";
    const sub = ((tx + ty) & 3) + 1;
    entry = { drawable: img, loaded: false };
    tileCache.set(key, entry);
    if (tileCache.size > 220) tileCache.delete(tileCache.keys().next().value);
    img.onload = function() {
      entry.drawable = mapDark ? bakeDarkTile(img) : img;
      entry.loaded = true;
      requestAnimationFrame(renderMap);
    };
    img.src = "https://webrd0" + sub + ".is.autonavi.com/appmaptile?lang=zh_cn&size=1&scl=1&style=8&x=" + tx + "&y=" + ty + "&z=" + tz;
    return entry;
  }

  function resizeCanvas() {
    const rect = canvas.parentElement.getBoundingClientRect();
    viewW = Math.max(1, rect.width);
    viewH = Math.max(1, rect.height);
    canvas.width = Math.floor(viewW * dpr);
    canvas.height = Math.floor(viewH * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    renderMap();
    drawBatterySparkline();
  }
  window.addEventListener("resize", resizeCanvas);

  function renderMap() {
    ctx.fillStyle = mapDark ? "#151921" : "#eaeef2";
    ctx.fillRect(0, 0, viewW, viewH);

    const worldScale = Math.pow(2, zoom);
    const cBx = lon2bx(centerLon);
    const cBy = lat2by(centerLat);
    const halfW = viewW * 0.5, halfH = viewH * 0.5;

    const tz = Math.max(3, Math.min(18, Math.round(zoom)));
    const tileScale = Math.pow(2, zoom - tz);
    const tileSize = 256 * tileScale;
    const cxPx = cBx * worldScale, cyPx = cBy * worldScale;
    const minTx = Math.floor((cxPx - halfW) / tileSize), maxTx = Math.floor((cxPx + halfW) / tileSize);
    const minTy = Math.floor((cyPx - halfH) / tileSize), maxTy = Math.floor((cyPx + halfH) / tileSize);
    const maxTileIdx = (1 << tz) - 1;

    for (let tx = minTx; tx <= maxTx; tx++) {
      if (tx < 0 || tx > maxTileIdx) continue;
      for (let ty = minTy; ty <= maxTy; ty++) {
        if (ty < 0 || ty > maxTileIdx) continue;
        const entry = getTile(tx, ty, tz);
        const dx = tx * tileSize - cxPx + halfW;
        const dy = ty * tileSize - cyPx + halfH;
        if (entry.loaded) {
          ctx.drawImage(entry.drawable, dx, dy, tileSize + 0.6, tileSize + 0.6);
        }
      }
    }

    const sx = (bx) => (bx - cBx) * worldScale + halfW;
    const sy = (by) => (by - cBy) * worldScale + halfH;

    function fillPillPath(x, y, w, h, r) {
      const rr = Math.min(r, w * 0.5, h * 0.5);
      ctx.beginPath();
      ctx.moveTo(x + rr, y);
      ctx.lineTo(x + w - rr, y);
      ctx.arcTo(x + w, y, x + w, y + rr, rr);
      ctx.lineTo(x + w, y + h - rr);
      ctx.arcTo(x + w, y + h, x + w - rr, y + h, rr);
      ctx.lineTo(x + rr, y + h);
      ctx.arcTo(x, y + h, x, y + h - rr, rr);
      ctx.lineTo(x, y + rr);
      ctx.arcTo(x, y, x + rr, y, rr);
      ctx.closePath();
    }

    function drawLiveFocusMarker() {
      if (!liveVehicleFocusPin || !isValidTrackCoord(liveVehicleFocusPin)) return;
      const fx = sx(lon2bx(Number(liveVehicleFocusPin.lon)));
      const fy = sy(lat2by(Number(liveVehicleFocusPin.lat)));
      ctx.save();
      ctx.beginPath();
      ctx.arc(fx, fy, 18, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(0, 200, 83, 0.22)";
      ctx.fill();
      ctx.beginPath();
      ctx.arc(fx, fy, 11, 0, Math.PI * 2);
      ctx.fillStyle = "#00C853";
      ctx.fill();
      ctx.lineWidth = 2.2;
      ctx.strokeStyle = "#FFFFFF";
      ctx.stroke();
      ctx.fillStyle = "#FFFFFF";
      ctx.font = "bold 10px -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("车", fx, fy + 0.5);

      const lbl = "当前车辆 · " + (liveVehicleFocusPin.label || "已驻车");
      ctx.font = "bold 11px -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";
      const padX = 9, pillH = 23;
      const pillW = Math.ceil(padX * 2 + ctx.measureText(lbl).width);
      const px = Math.max(8, Math.min(viewW - pillW - 8, fx - pillW * 0.5));
      const pyAbove = fy - 20 - pillH;
      const py = pyAbove < 14 ? Math.min(viewH - pillH - 8, fy + 20) : pyAbove;
      fillPillPath(px, py, pillW, pillH, pillH * 0.5);
      ctx.fillStyle = mapDark ? "rgba(18, 22, 29, 0.94)" : "rgba(22, 27, 34, 0.90)";
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = "rgba(0, 200, 83, 0.55)";
      ctx.stroke();
      ctx.fillStyle = "#4ade80";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(lbl, px + padX, py + pillH * 0.5 + 0.5);
      ctx.restore();
    }

    if (!currentPoints.length) {
      drawLiveFocusMarker();
      return;
    }

    // 1. 全段圆弧贝塞尔平滑底轨（深色外描边底衬 + 浅底轨，路口圆角与 180° 掉头与手机 App 完全一致）
    const interp = interpolatePoint(progress);
    if (currentPoints.length >= 2) {
      ctx.lineCap = "round"; ctx.lineJoin = "round";
      ctx.beginPath();
      ctx.moveTo(sx(BASE_X[0]), sy(BASE_Y[0]));
      for (let i = 1; i < BASE_X.length; i++) {
        const seg = i - 1;
        ctx.bezierCurveTo(
          sx(SEG_C1X[seg]), sy(SEG_C1Y[seg]),
          sx(SEG_C2X[seg]), sy(SEG_C2Y[seg]),
          sx(BASE_X[i]), sy(BASE_Y[i])
        );
      }
      ctx.strokeStyle = mapDark ? "rgba(0,0,0,0.55)" : "rgba(25,40,30,0.30)";
      ctx.lineWidth = 7.5;
      ctx.stroke();

      ctx.strokeStyle = mapDark ? "rgba(255,255,255,0.20)" : "rgba(100,116,139,0.26)";
      ctx.lineWidth = 5.0;
      ctx.stroke();

      // 2. 已播放区间按真实车速平滑分段着色（相邻同色段合并绘制 + De Casteljau 精确尾部微段）
      if (interp) {
        ctx.lineWidth = 5.0;
        let i = 1;
        while (i <= interp.i0) {
          const batchColor = SEG_COLORS[i];
          ctx.beginPath();
          ctx.moveTo(sx(BASE_X[i - 1]), sy(BASE_Y[i - 1]));
          while (i <= interp.i0 && SEG_COLORS[i] === batchColor) {
            const seg = i - 1;
            ctx.bezierCurveTo(
              sx(SEG_C1X[seg]), sy(SEG_C1Y[seg]),
              sx(SEG_C2X[seg]), sy(SEG_C2Y[seg]),
              sx(BASE_X[i]), sy(BASE_Y[i])
            );
            i++;
          }
          ctx.strokeStyle = batchColor;
          ctx.stroke();
        }
        if (interp.t > 0.001 && interp.i0 < BASE_X.length - 1) {
          ctx.beginPath();
          ctx.moveTo(sx(BASE_X[interp.i0]), sy(BASE_Y[interp.i0]));
          ctx.bezierCurveTo(
            sx(interp.q0x), sy(interp.q0y),
            sx(interp.r0x), sy(interp.r0y),
            sx(interp.bx), sy(interp.by)
          );
          ctx.strokeStyle = SEG_COLORS[interp.i1];
          ctx.stroke();
        }
      }
    }

    // 3. 与手机 App 同款「起」/「终」圆标
    function drawPin(px, py, label, bg) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(px, py, 11, 0, Math.PI * 2);
      ctx.fillStyle = bg;
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#FFFFFF";
      ctx.stroke();
      ctx.fillStyle = "#FFFFFF";
      ctx.font = "bold 10px -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(label, px, py + 0.5);
      ctx.restore();
    }

    drawPin(sx(BASE_X[0]), sy(BASE_Y[0]), "起", "#00C853");
    if (!currentTripIsLive && BASE_X.length >= 2) {
      const last = BASE_X.length - 1;
      drawPin(sx(BASE_X[last]), sy(BASE_Y[last]), "终", "#FF3B30");
    }

    // 4. 与手机 App 同款：平滑转向燕尾导航箭头 + 水平悬浮实时车速胶囊（● XX km/h）
    const showActiveCar = interp && (currentTripIsLive || playing || progress < BASE_X.length - 1 - 1e-4);
    if (showActiveCar) {
      const cx = sx(interp.bx);
      const cy = sy(interp.by);
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(curAngle);
      ctx.beginPath();
      ctx.arc(0, 0, 14, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(0, 200, 83, 0.24)";
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(10, 0);
      ctx.lineTo(-7, -6);
      ctx.lineTo(-4, 0);
      ctx.lineTo(-7, 6);
      ctx.closePath();
      ctx.fillStyle = "#00C853";
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#FFFFFF";
      ctx.stroke();
      ctx.restore();

      const lastIdx = currentPoints.length - 1;
      const isTerminalStop = !currentTripIsLive && currentPoints.length >= 2;
      const s0 = (isTerminalStop && interp.i0 === lastIdx) ? 0 : (Number(currentPoints[interp.i0].speed_kmh) || 0);
      const s1 = (isTerminalStop && interp.i1 === lastIdx) ? 0 : (Number(currentPoints[interp.i1].speed_kmh) || 0);
      const curSpd = (isTerminalStop && progress >= lastIdx - 1e-4) ? 0 : Math.max(0, s0 + (s1 - s0) * interp.t);
      const spdText = Math.round(curSpd) + " km/h";
      const dotColor = speedColor(curSpd);

      ctx.save();
      ctx.font = "bold 11px -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";
      const padX = 8, dotR = 3.2, gap = 5, pillH = 22;
      const textW = ctx.measureText(spdText).width;
      const pillW = Math.ceil(padX * 2 + dotR * 2 + gap + textW);
      const px = Math.max(8, Math.min(viewW - pillW - 8, cx - pillW * 0.5));
      const pyAbove = cy - 18 - pillH;
      const py = pyAbove < 16 ? Math.min(viewH - pillH - 8, cy + 18) : pyAbove;

      fillPillPath(px, py, pillW, pillH, pillH * 0.5);
      ctx.fillStyle = mapDark ? "rgba(18, 20, 25, 0.90)" : "rgba(24, 28, 34, 0.86)";
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = mapDark ? "rgba(255, 255, 255, 0.24)" : "rgba(255, 255, 255, 0.36)";
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(px + padX + dotR, py + pillH * 0.5, dotR, 0, Math.PI * 2);
      ctx.fillStyle = dotColor;
      ctx.fill();

      ctx.fillStyle = "#FFFFFF";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(spdText, px + padX + dotR * 2 + gap, py + pillH * 0.5 + 0.5);
      ctx.restore();
    }

    if (liveVehicleFocusPin && !currentTripIsLive) {
      drawLiveFocusMarker();
    }
  }

  async function focusLiveVehicleOnMap() {
    const src = liveVehicleData || (statusData && statusData.live_vehicle) || null;
    const info = formatLiveVehicleTelemetry(src, allTrips, Date.now());
    if (!info || !info.hasCoords) return;
    if (info.activeTripId) {
      liveVehicleFocusPin = null;
      if (selectedTripId !== info.activeTripId) {
        await selectTrip(info.activeTripId);
      }
      followCar = true;
      $("btnFollowCar").classList.add("active");
      centerLat = info.targetLat;
      centerLon = info.targetLon;
      zoom = Math.max(zoom, 15.8);
      renderMap();
      return;
    }
    stopPlayback();
    followCar = false;
    $("btnFollowCar").classList.remove("active");
    liveVehicleFocusPin = {
      lat: info.targetLat,
      lon: info.targetLon,
      label: info.locText || "已驻车"
    };
    centerLat = info.targetLat;
    centerLon = info.targetLon;
    zoom = Math.max(zoom, 16.0);
    $("mapToast").style.display = "none";
    renderMap();
  }
  $("statLocChip").addEventListener("click", focusLiveVehicleOnMap);

  // 地图鼠标拖拽与滚轮缩放（手动拖拽地图时自动解除镜头跟随，不抢夺用户视角）
  let dragging = false, lastMx = 0, lastMy = 0;
  canvas.addEventListener("pointerdown", function(ev) {
    dragging = true; lastMx = ev.clientX; lastMy = ev.clientY;
    canvas.setPointerCapture(ev.pointerId);
  });
  canvas.addEventListener("pointermove", function(ev) {
    if (!dragging) return;
    const dx = ev.clientX - lastMx, dy = ev.clientY - lastMy;
    lastMx = ev.clientX; lastMy = ev.clientY;
    if (followCar && Math.hypot(dx, dy) > 2) {
      setFollowCar(false);
    }
    const ws = Math.pow(2, zoom);
    centerLon = bx2lon(lon2bx(centerLon) - dx / ws);
    centerLat = Math.max(-85, Math.min(85, by2lat(lat2by(centerLat) - dy / ws)));
    renderMap();
  });
  canvas.addEventListener("pointerup", () => { dragging = false; });
  canvas.addEventListener("pointercancel", () => { dragging = false; });

  canvas.addEventListener("wheel", function(ev) {
    ev.preventDefault();
    const rect = canvas.getBoundingClientRect();
    const mx = ev.clientX - rect.left - viewW * 0.5;
    const my = ev.clientY - rect.top - viewH * 0.5;
    const oldScale = Math.pow(2, zoom);
    const focusBx = lon2bx(centerLon) + mx / oldScale;
    const focusBy = lat2by(centerLat) + my / oldScale;
    const delta = ev.deltaY < 0 ? 0.45 : -0.45;
    zoom = Math.max(3.5, Math.min(18.0, zoom + delta));
    const newScale = Math.pow(2, zoom);
    centerLon = bx2lon(focusBx - mx / newScale);
    centerLat = Math.max(-85, Math.min(85, by2lat(focusBy - my / newScale)));
    renderMap();
  }, { passive: false });

  $("btnZoomIn").addEventListener("click", () => { zoom = Math.min(18, zoom + 0.8); renderMap(); });
  $("btnZoomOut").addEventListener("click", () => { zoom = Math.max(3.5, zoom - 0.8); renderMap(); });
  $("btnFit").addEventListener("click", () => { setFollowCar(false); fitBounds(); });
  $("btnFollowCar").addEventListener("click", () => { setFollowCar(!followCar); });

  function updateMapThemeBtn() {
    $("btnMapTheme").textContent = mapDark ? "🌙" : "☀";
  }
  $("btnMapTheme").addEventListener("click", () => {
    mapDark = !mapDark;
    try { localStorage.setItem(THEME_KEY, mapDark ? "1" : "0"); } catch (_e) {}
    updateMapThemeBtn();
    renderMap();
  });

  function lerpNullable(p0, p1, key, frac) {
    const v0 = (p0 && p0[key] != null && isFinite(Number(p0[key]))) ? Number(p0[key]) : null;
    const v1 = (p1 && p1[key] != null && isFinite(Number(p1[key]))) ? Number(p1[key]) : null;
    if (v0 != null && v1 != null) return v0 + (v1 - v0) * frac;
    return v0 != null ? v0 : v1;
  }

  function fmtHHMMSS(ms) {
    if (!ms) return "--:--";
    const d = new Date(ms);
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  // 回放控制
  function updatePlaybackHud() {
    if (!currentPoints.length) return;
    const maxI = Math.max(1, currentPoints.length - 1);
    const clamped = Math.max(0, Math.min(currentPoints.length - 1, progress));
    $("scrubRange").value = String(Math.round((clamped / maxI) * 1000));

    const t0 = currentPoints[0].ts_ms || 0;
    const tEnd = currentPoints[currentPoints.length - 1].ts_ms || t0;
    const i0 = Math.floor(clamped);
    const i1 = Math.min(currentPoints.length - 1, i0 + 1);
    const f = clamped - i0;
    const p0 = currentPoints[i0];
    const p1 = currentPoints[i1];
    const curTs = (p0.ts_ms || t0) + ((p1.ts_ms || t0) - (p0.ts_ms || t0)) * f;
    $("timeCur").textContent = fmtMMSS((curTs - t0) / 1000);
    $("timeTotal").textContent = fmtMMSS((tEnd - t0) / 1000);

    const isAtEnd = !currentTripIsLive && !playing && clamped >= currentPoints.length - 1;
    const spd0 = Number(p0.speed_kmh) || 0;
    const spd1 = Number(p1.speed_kmh) || 0;
    const spd = isAtEnd ? 0 : Math.round(spd0 + (spd1 - spd0) * f);
    $("liveSpd").textContent = spd + " km/h";
    const socVal = lerpNullable(p0, p1, "soc", f);
    const socFmt = fmtSoc(socVal);
    const trackHasPositiveFuel = currentPoints.some(pt => pt.fuel_soc != null && isFinite(Number(pt.fuel_soc)) && Number(pt.fuel_soc) > 0);
    const fuelVal = trackHasPositiveFuel ? lerpNullable(p0, p1, "fuel_soc", f) : null;
    const fuelFmt = fuelVal != null ? fmtSoc(fuelVal) : null;
    let soc = socFmt !== null ? (socFmt + "%") : "--%";
    if (fuelFmt !== null && socFmt !== null) {
      soc = "电" + socFmt + "%·油" + fuelFmt + "%";
    } else if (fuelFmt !== null) {
      soc = "油" + fuelFmt + "%";
    }
    $("liveSoc").textContent = soc;
    $("btnPlay").textContent = playing ? "⏸" : "▶";
    $("dtInlinePlayBtn").textContent = playing ? "暂停" : "回放";

    if (currentBatterySummary) {
      const liveV = lerpNullable(p0, p1, "voltage_v", f);
      const liveA = lerpNullable(p0, p1, "current_a", f);
      const liveP = (liveV != null && liveA != null) ? ((liveV * liveA) / 1000) : null;
      const liveBt = lerpNullable(p0, p1, "battery_temp_c", f);
      const liveCt = lerpNullable(p0, p1, "interior_temp_c", f);

      $("dtLiveVolt").textContent = liveV != null ? (liveV.toFixed(1) + " V") : "--";
      $("dtLiveCurr").textContent = liveA != null ? (liveA.toFixed(1) + " A") : "--";
      const pwrEl = $("dtLivePwr");
      if (liveP != null) {
        const pwrLedgerTxt = liveP <= -0.3
          ? ("+" + Math.abs(liveP).toFixed(1) + " kW")
          : (liveP >= 0.3 ? ("-" + Math.abs(liveP).toFixed(1) + " kW") : "0.0 kW");
        pwrEl.textContent = pwrLedgerTxt;
        pwrEl.classList.toggle("regen", liveP <= -0.3);
        $("livePwr").textContent = pwrLedgerTxt;
      } else {
        pwrEl.textContent = "--";
        pwrEl.classList.remove("regen");
        $("livePwr").textContent = "-- kW";
      }
      $("dtLiveBatTemp").textContent = liveBt != null ? (liveBt.toFixed(1) + " °C") : "--";
      $("liveBatTemp").textContent = liveBt != null ? (liveBt.toFixed(1) + "°C") : "--°C";
      $("dtLiveCabinTemp").textContent = liveCt != null ? (liveCt.toFixed(1) + " °C") : "--";
      $("dtLiveClock").textContent = fmtHHMMSS(curTs);
      drawBatterySparkline();
    }
  }

  function stepPlayback(nowMs) {
    if (!playing) { rafId = 0; return; }
    const dt = lastFrameMs ? Math.min(0.06, Math.max(0, (nowMs - lastFrameMs) / 1000)) : 0.016;
    lastFrameMs = nowMs;
    const maxI = currentPoints.length - 1;
    progress = Math.min(maxI, progress + dt * basePtsPerSec * speedRate);

    const interp = interpolatePoint(progress);
    if (interp) {
      if (Math.hypot(interp.tx, interp.ty) > 1e-10) {
        const targetAngle = Math.atan2(interp.ty, interp.tx);
        if (!angleInitialized) {
          curAngle = targetAngle;
          angleInitialized = true;
        } else {
          curAngle += shortestAngleDiff(curAngle, targetAngle) * Math.min(1, dt * 16);
        }
      }
      if (followCar) {
        const targetLat = by2lat(interp.by);
        const targetLon = bx2lon(interp.bx);
        const lerpFactor = Math.min(1, dt * 6.5);
        centerLat += (targetLat - centerLat) * lerpFactor;
        centerLon += (targetLon - centerLon) * lerpFactor;
      }
    }

    updatePlaybackHud();
    renderMap();
    if (progress >= maxI) {
      playing = false; rafId = 0;
      updatePlaybackHud();
      renderMap();
      return;
    }
    rafId = requestAnimationFrame(stepPlayback);
  }

  function stopPlayback() {
    cancelLiveGlide();
    playing = false;
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    updatePlaybackHud();
  }

  function togglePlayback() {
    if (currentPoints.length < 2) return;
    cancelLiveGlide();
    if (!playing && progress >= currentPoints.length - 1 - 0.01) {
      progress = 0;
      syncHeadingImmediate(0);
      if (followCar) {
        const interp0 = interpolatePoint(0);
        if (interp0) { centerLon = bx2lon(interp0.bx); centerLat = by2lat(interp0.by); }
      }
    }
    playing = !playing;
    if (playing) {
      lastFrameMs = 0;
      if (!rafId) rafId = requestAnimationFrame(stepPlayback);
    } else {
      stopPlayback();
      renderMap();
    }
    updatePlaybackHud();
  }

  $("btnPlay").addEventListener("click", togglePlayback);
  $("dtInlinePlayBtn").addEventListener("click", togglePlayback);

  function applyManualScrub(nextProg) {
    cancelLiveGlide();
    playing = false;
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    progress = nextProg;
    syncHeadingImmediate(progress);
    if (followCar) {
      const interp = interpolatePoint(progress);
      if (interp) { centerLon = bx2lon(interp.bx); centerLat = by2lat(interp.by); }
    }
    updatePlaybackHud();
    renderMap();
  }

  (function bindSparklineScrub() {
    const sc = $("dtSparkCanvas");
    if (!sc) return;
    let scrubbing = false;
    function scrubAt(clientX) {
      if (currentPoints.length < 2) return;
      const rect = sc.getBoundingClientRect();
      if (rect.width <= 6) return;
      const frac = Math.max(0, Math.min(1, (clientX - rect.left - 3) / Math.max(1, rect.width - 6)));
      applyManualScrub(frac * (currentPoints.length - 1));
    }
    sc.addEventListener("pointerdown", function(ev) {
      scrubbing = true;
      sc.setPointerCapture(ev.pointerId);
      scrubAt(ev.clientX);
    });
    sc.addEventListener("pointermove", function(ev) {
      if (!scrubbing) return;
      scrubAt(ev.clientX);
    });
    sc.addEventListener("pointerup", () => { scrubbing = false; });
    sc.addEventListener("pointercancel", () => { scrubbing = false; });
  })();

  $("scrubRange").addEventListener("input", function(ev) {
    if (currentPoints.length < 2) return;
    const frac = Number(ev.target.value) / 1000;
    applyManualScrub(frac * (currentPoints.length - 1));
  });

  $("speedPills").addEventListener("click", function(ev) {
    const btn = ev.target.closest(".spd-pill");
    if (!btn) return;
    speedRate = Number(btn.getAttribute("data-rate")) || 30;
    document.querySelectorAll(".spd-pill").forEach(b => b.classList.toggle("active", b === btn));
  });

  // ==================== 弹窗：充电记录 / 驻车健康 / 运维管理 ====================
  document.querySelectorAll("[data-close]").forEach(btn => {
    btn.addEventListener("click", () => $(btn.getAttribute("data-close")).classList.remove("open"));
  });
  document.querySelectorAll(".modal-backdrop").forEach(bd => {
    bd.addEventListener("click", (ev) => { if (ev.target === bd) bd.classList.remove("open"); });
  });

  $("btnChargeModal").addEventListener("click", async function() {
    $("chargeModal").classList.add("open");
    $("chargeModalBody").textContent = "正在读取充电账本...";
    try {
      const ch = await apiFetch("./api/charge-ledger?limit=200");
      chargeData = ch;
      const cycles = (ch && Array.isArray(ch.cycles)) ? ch.cycles : [];
      if (!cycles.length) {
        $("chargeModalBody").innerHTML = '<div class="empty-hint">暂无充电记录（插枪充电或由手机 App 同步后自动展示）</div>';
        return;
      }
      const rows = cycles.map(c => {
        const fast = !!c.is_fast_charge;
        const slices = Array.isArray(c.energy_slices) ? c.energy_slices.length : 0;
        const socTxt = fmtChargeSocSpan(c.start_soc, c.end_soc);
        const driven = c.settled_driven_km != null ? (Number(c.settled_driven_km).toFixed(1) + " km") : (c.is_in_progress ? "充电中" : "本周期内");
        return '<tr>' +
          '<td>' + escHtml(fmtDateTimeFull(c.start_time_ms)) + '</td>' +
          '<td><span class="' + (fast ? 'tag-fast' : 'tag-slow') + '">' + (fast ? '直流快充' : '交流慢充') + '</span></td>' +
          '<td><b>' + Number(c.energy_kwh || 0).toFixed(2) + ' kWh</b>' + (slices > 0 ? ' <span style="font-size:11px;color:#00c853;">[实测' + slices + '片]</span>' : '') + '</td>' +
          '<td>' + socTxt + '</td>' +
          '<td>' + escHtml(driven) + '</td>' +
        '</tr>';
      }).join("");
      $("chargeModalBody").innerHTML =
        '<table class="data-table"><thead><tr><th>开始时间</th><th>类型</th><th>充入电量</th><th>SOC 变化</th><th>充后行驶</th></tr></thead><tbody>' +
        rows + '</tbody></table>';
    } catch (err) {
      $("chargeModalBody").textContent = "读取失败：" + err.message;
    }
  });

  $("btnHealthModal").addEventListener("click", async function() {
    $("healthModal").classList.add("open");
    $("healthModalBody").textContent = "正在读取驻车掉电与每日健康快照...";
    try {
      const [dr, hs] = await Promise.all([
        apiFetch("./api/parked-drains?limit=30"),
        apiFetch("./api/health-snapshots?limit=30")
      ]);
      const drains = (dr && Array.isArray(dr.items)) ? dr.items : [];
      const snaps = (hs && Array.isArray(hs.items)) ? hs.items : [];
      let html = '<h4 style="margin-bottom:8px;">1. 最近锁车静置 / 哨兵掉电记录</h4>';
      if (!drains.length) {
        html += '<div style="color:var(--text-muted);margin-bottom:18px;">暂无长时驻车掉电记录</div>';
      } else {
        html += '<table class="data-table" style="margin-bottom:20px;"><thead><tr><th>静置时段</th><th style="white-space:nowrap;">时长</th><th>掉电</th><th style="white-space:nowrap;">哨兵占比</th></tr></thead><tbody>' +
          drains.map(d => '<tr><td>' + fmtParkedPeriodHtml(d.start_time_ms, d.end_time_ms) +
            '</td><td style="white-space:nowrap;">' + Number(d.duration_hours || 0).toFixed(1) + ' h</td><td>' +
            '<span style="white-space:nowrap;">-' + Number(d.soc_drop_pct || 0).toFixed(1) + '%</span> ' +
            '<span style="white-space:nowrap;color:var(--text-sub);">(' + Number(d.energy_kwh || 0).toFixed(2) + ' kWh)</span>' +
            '</td><td style="white-space:nowrap;">' + Math.round((Number(d.sentry_active_ratio) || 0) * 100) + '%</td></tr>').join("") + '</tbody></table>';
      }
      html += '<h4 style="margin-bottom:8px;">2. 每日四轮胎压与动力电池最低温快照</h4>';
      if (!snaps.length) {
        html += '<div style="color:var(--text-muted);">暂无每日健康趋势快照</div>';
      } else {
        const fmtP = (v) => v != null ? (Number(v) / 100).toFixed(2) + " bar" : "--";
        html += '<table class="data-table"><thead><tr><th>日期</th><th>左前/右前</th><th>左后/右后</th><th>电池最低温</th></tr></thead><tbody>' +
          snaps.map(s => '<tr><td>' + escHtml(s.day_key) + '</td><td>' + fmtP(s.lf_kpa) + ' / ' + fmtP(s.rf_kpa) + '</td><td>' +
            fmtP(s.lr_kpa) + ' / ' + fmtP(s.rr_kpa) + '</td><td>' + (s.min_battery_temp_c != null ? Number(s.min_battery_temp_c).toFixed(1) + ' °C' : '--') + '</td></tr>').join("") +
          '</tbody></table>';
      }
      $("healthModalBody").innerHTML = html;
    } catch (err) {
      $("healthModalBody").textContent = "读取失败：" + err.message;
    }
  });

  function redactStatusForAdminDisplay(st) {
    if (!st || typeof st !== "object") return st;
    const copy = Object.assign({}, st);
    if (copy.live_vehicle && typeof copy.live_vehicle === "object") {
      const lvCopy = Object.assign({}, copy.live_vehicle);
      if (lvCopy.lat != null) lvCopy.lat = "<已脱敏>";
      if (lvCopy.lon != null) lvCopy.lon = "<已脱敏>";
      if (lvCopy.location_name) lvCopy.location_name = "<已脱敏>";
      copy.live_vehicle = lvCopy;
    }
    return copy;
  }

  let latestOtaState = null;

  function renderAdminOtaPanel(ota) {
    const panel = $("admOtaPanel");
    if (!panel) return;
    if (!ota || typeof ota !== "object") {
      $("admOtaVerTag").textContent = statusData && statusData.server_version ? ("v" + statusData.server_version) : "v--";
      return;
    }
    latestOtaState = ota;
    const srcLabel = ota.active_source === "ota" ? "OTA 热更盘" : "镜像内置";
    $("admOtaVerTag").textContent = "v" + (ota.current_version || "--") + " · " + srcLabel;

    const toggleBtn = $("admOtaToggleBtn");
    const isEnabled = !!ota.enabled;
    toggleBtn.textContent = isEnabled ? "自动热更：已开启" : "自动热更：已暂停";
    toggleBtn.style.color = isEnabled ? "#4ade80" : "var(--text-sub)";
    toggleBtn.style.borderColor = isEnabled ? "rgba(0,200,83,0.45)" : "var(--border-soft)";

    $("admOtaMsg").textContent = ota.message || "每 30 分钟自动对比 GitHub 最新版本";
    if (ota.state === "check_error" || ota.state === "stage_error") {
      $("admOtaMsg").style.color = "#fca5a5";
    } else if (ota.state === "restarting" || ota.state === "up_to_date") {
      $("admOtaMsg").style.color = "#4ade80";
    } else if (ota.state === "update_available" || ota.state === "staged_waiting_idle" || ota.state === "requires_docker_rebuild") {
      $("admOtaMsg").style.color = "#fbbf24";
    } else {
      $("admOtaMsg").style.color = "var(--text-main)";
    }

    const parts = [];
    if (ota.github_repo) parts.push("源仓 " + ota.github_repo + "@" + (ota.github_branch || "main"));
    if (ota.check_interval_sec) parts.push("周期 " + Math.round(ota.check_interval_sec / 60) + " 分钟");
    if (ota.remote_version) parts.push("GitHub 最新 v" + ota.remote_version);
    if (ota.last_check_ms && ota.last_check_ms > 0) {
      parts.push("上次巡检 " + fmtDateTimeFull(ota.last_check_ms));
    } else {
      parts.push("启动 45s 后自动首检");
    }
    if (ota.last_rollback_reason) {
      parts.push("保护记录：" + ota.last_rollback_reason);
    }
    $("admOtaSub").textContent = parts.join(" · ");
  }

  function parseHhmmToMin(s) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(s || "").trim());
    if (!m) return -1;
    const hh = Number(m[1]), mm = Number(m[2]);
    if (hh < 0 || hh > 23 || mm < 0 || mm > 59) return -1;
    return hh * 60 + mm;
  }

  function calcNightSpanMin(sMin, eMin) {
    if (sMin < 0 || eMin < 0 || sMin === eMin) return 0;
    return eMin > sMin ? (eMin - sMin) : ((1440 - sMin) + eMin);
  }

  function renderAdminPollerCfgPanel(cfg) {
    if (!cfg || typeof cfg !== "object" || !$("admPollerCfgPanel")) return;
    $("cfgDrivingSec").value = cfg.driving_interval_sec != null ? cfg.driving_interval_sec : 15;
    $("cfgPreDriveSec").value = cfg.pre_drive_interval_sec != null ? cfg.pre_drive_interval_sec : 20;
    $("cfgStandbySec").value = cfg.standby_interval_sec != null ? cfg.standby_interval_sec : 30;
    $("cfgChargingSec").value = cfg.charging_interval_sec != null ? cfg.charging_interval_sec : 90;
    $("cfgParkedSec").value = cfg.parked_interval_sec != null ? cfg.parked_interval_sec : 90;
    $("cfgNightParkedSec").value = cfg.night_parked_interval_sec != null ? cfg.night_parked_interval_sec : 180;
    if (cfg.night_start_hhmm) {
      $("cfgNightStart").value = cfg.night_start_hhmm;
    } else if (cfg.night_window_shanghai && cfg.night_window_shanghai.indexOf("-") > 0) {
      const sp = cfg.night_window_shanghai.split("-");
      $("cfgNightStart").value = sp[0];
      $("cfgNightEnd").value = sp[1];
    }
    if (cfg.night_end_hhmm) {
      $("cfgNightEnd").value = cfg.night_end_hhmm;
    }
    $("cfgJitterPct").value = cfg.parked_jitter_pct != null ? cfg.parked_jitter_pct : Math.round((cfg.parked_jitter_ratio || 0.15) * 100);
    $("cfgParkFinishMin").value = cfg.park_finish_min != null ? cfg.park_finish_min : Math.round((cfg.park_finish_sec || 1800) / 60);
    const isCustom = cfg.config_source === "custom";
    $("admCfgSourceTag").textContent = isCustom ? "自定义已持久化" : "默认安全推荐";
    $("admCfgSourceTag").style.color = isCustom ? "#4ade80" : "var(--text-sub)";
    validateAdminPollerCfgForm(false);
  }

  function validateAdminPollerCfgForm(showReadyHint) {
    const fields = [
      "cfgDrivingSec", "cfgPreDriveSec", "cfgStandbySec", "cfgChargingSec",
      "cfgParkedSec", "cfgNightParkedSec", "cfgNightStart", "cfgNightEnd",
      "cfgJitterPct", "cfgParkFinishMin"
    ];
    fields.forEach(id => { if ($(id)) $(id).classList.remove("invalid"); });

    function readIntField(id, label, lo, hi, unit) {
      const raw = String($(id).value || "").trim();
      if (!/^-?\d+$/.test(raw)) {
        $(id).classList.add("invalid");
        return { err: label + " 必须填写整数（安全范围 " + lo + "~" + hi + unit + "）" };
      }
      const v = Number(raw);
      if (v < lo) {
        $(id).classList.add("invalid");
        return { err: "⚠️ " + label + " 低于安全下限 " + lo + unit + "（当前 " + v + unit + "），为防零跑封禁已禁止保存" };
      }
      if (v > hi) {
        $(id).classList.add("invalid");
        return { err: label + " 不能超过上限 " + hi + unit + "（当前 " + v + unit + "）" };
      }
      return { val: v };
    }

    const rDrv = readIntField("cfgDrivingSec", "行车中采集间隔", 10, 120, "秒");
    const rPre = readIntField("cfgPreDriveSec", "预备快采间隔", 15, 180, "秒");
    const rStb = readIntField("cfgStandbySec", "上电待命间隔", 20, 300, "秒");
    const rChg = readIntField("cfgChargingSec", "充电中采样间隔", 60, 600, "秒");
    const rPrk = readIntField("cfgParkedSec", "日间停车休眠间隔", 60, 1800, "秒");
    const rNgt = readIntField("cfgNightParkedSec", "夜间静默休眠间隔", 120, 3600, "秒");
    const rJit = readIntField("cfgJitterPct", "驻车随机抖动比例", 10, 35, "%");
    const rFin = readIntField("cfgParkFinishMin", "挂P挡结单缓冲", 2, 60, "分钟");

    let firstErr = rDrv.err || rPre.err || rStb.err || rChg.err || rPrk.err || rNgt.err || rJit.err || rFin.err || "";

    if (!firstErr && rPre.val < rDrv.val) {
      $("cfgPreDriveSec").classList.add("invalid");
      firstErr = "⚠️ 预备快采间隔（" + rPre.val + "s）不能小于行车采集间隔（" + rDrv.val + "s）";
    }
    if (!firstErr && rStb.val < rPre.val) {
      $("cfgStandbySec").classList.add("invalid");
      firstErr = "⚠️ 上电待命间隔（" + rStb.val + "s）不能小于预备快采间隔（" + rPre.val + "s）";
    }
    if (!firstErr && rNgt.val < rPrk.val) {
      $("cfgNightParkedSec").classList.add("invalid");
      firstErr = "⚠️ 夜间静默间隔（" + rNgt.val + "s）不能小于日间停车间隔（" + rPrk.val + "s）";
    }

    const sMin = parseHhmmToMin($("cfgNightStart").value);
    const eMin = parseHhmmToMin($("cfgNightEnd").value);
    const spanMin = calcNightSpanMin(sMin, eMin);
    if (!firstErr && (sMin < 0 || eMin < 0)) {
      $("cfgNightStart").classList.add("invalid");
      $("cfgNightEnd").classList.add("invalid");
      firstErr = "夜间静默开始/结束时间格式无效";
    }
    if (!firstErr && spanMin < 180) {
      $("cfgNightStart").classList.add("invalid");
      $("cfgNightEnd").classList.add("invalid");
      firstErr = "⚠️ 夜间静默时段跨度至少需 3 小时（当前仅 " + spanMin + " 分钟），禁止关闭夜间防风控保护";
    }
    if (!firstErr && spanMin > 720) {
      $("cfgNightStart").classList.add("invalid");
      $("cfgNightEnd").classList.add("invalid");
      firstErr = "夜间静默时段跨度不能超过 12 小时（当前 " + spanMin + " 分钟）";
    }

    const useParked = rPrk.val || 90;
    const useNight = rNgt.val || 180;
    const useSpan = (spanMin >= 1 && spanMin <= 1439) ? spanMin : 270;
    const estDaily = Math.round(((1440 - useSpan) * 60 / useParked) + (useSpan * 60 / useNight));
    const badge = $("admCfgBudgetBadge");
    badge.textContent = "预估静置 ~" + estDaily + " 次/天（上限 ≤1200）";
    badge.className = "sp-pct" + (estDaily > 1200 ? " warn" : "");

    if (!firstErr && estDaily > 1200) {
      $("cfgParkedSec").classList.add("invalid");
      $("cfgNightParkedSec").classList.add("invalid");
      firstErr = "⚠️ 当前组合预估全天静置请求达 " + estDaily + " 次/天，超过防封红线 1200 次/天，请调大日间/夜间停车间隔";
    }

    const msgBox = $("admCfgValidationMsg");
    const saveBtn = $("admCfgSaveBtn");
    if (firstErr) {
      msgBox.className = "cfg-status-msg err";
      msgBox.textContent = firstErr;
      saveBtn.disabled = true;
      saveBtn.style.opacity = "0.45";
      saveBtn.style.cursor = "not-allowed";
      return null;
    }

    saveBtn.disabled = false;
    saveBtn.style.opacity = "1";
    saveBtn.style.cursor = "pointer";
    msgBox.className = "cfg-status-msg ok";
    if (showReadyHint !== false) {
      const spanHrs = (Math.round((spanMin / 60) * 10) / 10);
      msgBox.textContent = "✓ 参数符合防封安全规范（夜间降频 " + spanHrs + " 小时，预估全天静置约 " + estDaily + " 次），点击右侧保存立即生效。";
    }
    return {
      driving_interval_sec: rDrv.val,
      pre_drive_interval_sec: rPre.val,
      standby_interval_sec: rStb.val,
      charging_interval_sec: rChg.val,
      parked_interval_sec: rPrk.val,
      night_parked_interval_sec: rNgt.val,
      night_start_hhmm: String($("cfgNightStart").value).trim(),
      night_end_hhmm: String($("cfgNightEnd").value).trim(),
      parked_jitter_pct: rJit.val,
      park_finish_min: rFin.val
    };
  }

  [
    "cfgDrivingSec", "cfgPreDriveSec", "cfgStandbySec", "cfgChargingSec",
    "cfgParkedSec", "cfgNightParkedSec", "cfgNightStart", "cfgNightEnd",
    "cfgJitterPct", "cfgParkFinishMin"
  ].forEach(id => {
    const el = $(id);
    if (el) {
      el.addEventListener("input", () => validateAdminPollerCfgForm(true));
      el.addEventListener("change", () => validateAdminPollerCfgForm(true));
    }
  });

  $("admCfgSaveBtn").addEventListener("click", async () => {
    const payload = validateAdminPollerCfgForm(true);
    if (!payload) return;
    const btn = $("admCfgSaveBtn");
    const msgBox = $("admCfgValidationMsg");
    const origTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      const res = await apiFetch("./api/poller/config", { method: "POST", json: payload });
      if (res && res.config) {
        renderAdminPollerCfgPanel(res.config);
      }
      msgBox.className = "cfg-status-msg ok";
      msgBox.textContent = "✅ 已保存至数据库并立即唤醒新采集周期（容器重启或热更新后自动保留）！";
      await reloadAllData(false);
    } catch (err) {
      msgBox.className = "cfg-status-msg err";
      msgBox.textContent = "保存被拦截：" + err.message;
    } finally {
      btn.textContent = origTxt;
      validateAdminPollerCfgForm(false);
    }
  });

  $("admCfgResetBtn").addEventListener("click", async () => {
    const msgBox = $("admCfgValidationMsg");
    try {
      const res = await apiFetch("./api/poller/config", { method: "POST", json: { reset_default: true } });
      if (res && res.config) {
        renderAdminPollerCfgPanel(res.config);
      }
      msgBox.className = "cfg-status-msg ok";
      msgBox.textContent = "✅ 已恢复默认防封安全推荐参数并立即生效！";
      await reloadAllData(false);
    } catch (err) {
      msgBox.className = "cfg-status-msg err";
      msgBox.textContent = "恢复默认失败：" + err.message;
    }
  });

  async function openAdminModalAndRefresh() {
    $("adminModal").classList.add("open");
    try {
      const st = await apiFetch("./api/status");
      statusData = st;
      if (st && st.live_vehicle !== undefined) liveVehicleData = st.live_vehicle;
      renderTopBar();
      renderAdminOtaPanel(st && st.ota);
      renderAdminPollerCfgPanel(st && st.poller && st.poller.config);
      $("admOutput").textContent = JSON.stringify(redactStatusForAdminDisplay(st), null, 2);
    } catch (err) {
      $("admOutput").textContent = "获取失败：" + err.message;
    }
  }
  $("btnAdminModal").addEventListener("click", openAdminModalAndRefresh);
  $("statStorageWrap").addEventListener("click", openAdminModalAndRefresh);

  $("admOtaToggleBtn").addEventListener("click", async () => {
    const nextEnabled = !(latestOtaState && latestOtaState.enabled);
    try {
      const r = await apiFetch("./api/ota/config", { method: "POST", json: { enabled: nextEnabled } });
      renderAdminOtaPanel(r);
    } catch (err) {
      $("admOtaMsg").textContent = "切换自动热更开关失败：" + err.message;
    }
  });

  $("admOtaCheckBtn").addEventListener("click", async () => {
    const btn = $("admOtaCheckBtn");
    const origTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = "正在检查 GitHub...";
    $("admOtaMsg").style.color = "var(--text-main)";
    $("admOtaMsg").textContent = "正在连接 GitHub 官方发布仓对比版本与文件 SHA-256...";
    try {
      let r = await apiFetch("./api/ota/check", { method: "POST", json: { force_restart: false } });
      renderAdminOtaPanel(r);
      if (r && r.action === "staged_waiting_idle" && r.target_version) {
        if (window.confirm("新版本 v" + r.target_version + " 已下载校验就绪！当前检测到行程/缓冲进行中，是否不等停车立即热重启切换？")) {
          r = await apiFetch("./api/ota/check", { method: "POST", json: { force_restart: true } });
          renderAdminOtaPanel(r);
        }
      }
      if (r && r.action === "restarting") {
        btn.textContent = "正在热重启...";
        setTimeout(async () => {
          try {
            await openAdminModalAndRefresh();
            await reloadAllData(true);
          } catch (_e) {}
          btn.disabled = false;
          btn.textContent = origTxt;
        }, 2000);
        return;
      }
    } catch (err) {
      $("admOtaMsg").style.color = "#fca5a5";
      $("admOtaMsg").textContent = "检查更新失败：" + err.message;
    }
    btn.disabled = false;
    btn.textContent = origTxt;
  });

  // ====== 采集诊断日志查看与一键脱敏导出 ======
  let diagBoundTripId = null;
  let diagActiveMode = "6";
  let latestDiagReportText = "";

  function classifyDiagTagClass(act, rc) {
    if (act === "api_error" || rc === "API_ERROR" || rc === "WAF_CIRCUIT_BREAKER") return "dg-err";
    if (rc === "NO_GPS_COORD" || rc === "STS_BACKWARD" || rc === "JUMP_MAX_DIST" || rc === "JUMP_HIGH_SPEED" || rc === "START_NO_GPS" || rc === "PARK_DRIFT_FILTERED") return "dg-warn";
    if (act === "pre_drive_ready" || act === "parked_boost" || act === "boost_wake") return "dg-pre";
    if (act === "trip_started" || act === "point_recorded" || act === "trip_completed") return "dg-good";
    return "dg-idle";
  }

  function syncDiagModeButtons() {
    const tripBtn = $("diagTripPill");
    if (tripBtn) {
      tripBtn.style.display = diagBoundTripId ? "inline-block" : "none";
      if (diagBoundTripId) {
        tripBtn.textContent = "行程 #" + diagBoundTripId + " (-15m~+5m)";
      }
    }
    document.querySelectorAll("#diagRangePills .diag-pill").forEach(btn => {
      btn.classList.toggle("active", btn.getAttribute("data-mode") === diagActiveMode);
    });
  }

  async function loadDiagLogs() {
    const box = $("diagTableContainer");
    box.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-sub);">正在读取采集诊断日志...</div>';
    const abnormal = $("diagAbnormalOnly").checked ? "true" : "false";
    let qs = "abnormal_only=" + abnormal + "&limit=900";
    if (diagActiveMode === "trip" && diagBoundTripId) {
      qs += "&trip_id=" + encodeURIComponent(diagBoundTripId);
    } else {
      const hrs = Number(diagActiveMode) || 6;
      qs += "&hours=" + encodeURIComponent(hrs);
    }
    try {
      const res = await apiFetch("./api/diag/logs?" + qs);
      latestDiagReportText = (res && res.report_text) ? String(res.report_text) : "";
      const sum = (res && res.summary) || {};
      $("dgKpiTotal").textContent = sum.total_count != null ? (sum.total_count + " 条") : "0 条";
      $("dgKpiOk").textContent = sum.appended_count != null ? String(sum.appended_count) : "0";
      $("dgKpiRej").textContent = sum.rejected_count != null ? String(sum.rejected_count) : "0";
      $("dgKpiErr").textContent = sum.api_error_count != null ? String(sum.api_error_count) : "0";
      $("dgKpiGap").textContent = sum.max_gap_sec != null ? (sum.max_gap_sec + "s") : "--";

      if (res && res.trip) {
        $("diagNoticeBar").textContent =
          "当前聚焦行程 #" + res.trip.id + "（" + res.trip.start_time_bj + " ~ " + res.trip.end_time_bj +
          "，自动向前扩展 15 分钟以包含发车前休眠/预唤醒记录）· 已自动脱敏不含经纬度。";
      } else {
        $("diagNoticeBar").textContent =
          "时间窗：" + (sum.start_time_bj || "--") + " ~ " + (sum.end_time_bj || "--") +
          " · 日志已自动隐藏完整 VIN 且完全不含经纬度坐标，可放心一键复制发送分析。";
      }

      const logs = (res && Array.isArray(res.logs)) ? res.logs : [];
      if (!logs.length) {
        box.innerHTML = '<div style="padding:24px;text-align:center;color:var(--text-sub);">当前筛选时间窗内暂无匹配的采集日志记录</div>';
        return;
      }
      let html = '<table class="diag-table"><thead><tr>' +
        '<th>采样时间 (北京)</th><th>距上拍</th><th>车机sts延迟</th><th>状态 / 原因码</th>' +
        '<th>挡位·车速·电·锁·空调</th><th>里程 / 油电</th><th>GPS / 位移</th><th>下次等待</th><th>备注</th>' +
        '</tr></thead><tbody>';
      for (let i = logs.length - 1; i >= 0; i--) {
        const it = logs[i];
        const gapTxt = it.gap_prev_sec != null ? (Math.round(it.gap_prev_sec) + "s") : "--";
        const gapStyle = (it.action !== "parked_idle" && it.gap_prev_sec != null && it.gap_prev_sec > 240) ? ' style="color:#fbbf24;font-weight:700;"' : '';
        const lagTxt = it.sts_lag_sec != null ? ((it.sts_lag_sec >= 0 ? "+" : "") + Math.round(it.sts_lag_sec) + "s") : "--";
        const tagCls = classifyDiagTagClass(it.action, it.reason_code);
        const gTxt = it.gear || "-";
        const spdTxt = it.speed_kmh != null ? (Math.round(it.speed_kmh) + "km/h") : "-";
        const vsTxt = it.vehicle_state != null ? ("v" + it.vehicle_state) : "-";
        const lkTxt = it.locked === 1 ? "闭锁" : (it.locked === 0 ? "解锁" : "-");
        const acTxt = it.ac_on === 1 ? "空调开" : (it.ac_on === 0 ? "空调关" : "-");
        const vehTxt = gTxt + " · " + spdTxt + " · " + vsTxt + " · " + lkTxt + " · " + acTxt;
        let odoTxt = it.mileage_km != null ? (Number(it.mileage_km).toFixed(1) + "km") : "--";
        if (it.soc != null) odoTxt += " / 电" + Number(it.soc).toFixed(1) + "%";
        if (it.fuel_soc != null) odoTxt += "·油" + Number(it.fuel_soc).toFixed(1) + "%";
        let gpsTxt = it.has_gps ? '<span style="color:#4ade80;">有效</span>' : '<span style="color:#fbbf24;">无坐标</span>';
        if (it.dist_prev_m != null) gpsTxt += " (" + Number(it.dist_prev_m).toFixed(1) + "m)";
        const nxtTxt = it.next_wait_sec != null ? (it.next_wait_sec + "s") : "--";
        const noteStr = (it.trip_id != null ? ("#" + it.trip_id + " ") : "") + (it.note || "");
        html += '<tr>' +
          '<td>' + escHtml(it.poll_time_bj) + '</td>' +
          '<td' + gapStyle + '>' + escHtml(gapTxt) + '</td>' +
          '<td>' + escHtml(lagTxt) + '</td>' +
          '<td><span class="dg-tag ' + tagCls + '">' + escHtml(it.action + " / " + it.reason_code) + '</span></td>' +
          '<td>' + escHtml(vehTxt) + '</td>' +
          '<td>' + escHtml(odoTxt) + '</td>' +
          '<td>' + gpsTxt + '</td>' +
          '<td>' + escHtml(nxtTxt) + '</td>' +
          '<td style="color:var(--text-sub);">' + escHtml(noteStr.trim()) + '</td>' +
          '</tr>';
      }
      html += '</tbody></table>';
      box.innerHTML = html;
    } catch (err) {
      box.innerHTML = '<div style="padding:20px;text-align:center;color:#fca5a5;">读取日志失败：' + escHtml(err.message) + '</div>';
    }
  }

  function openDiagModal(forTripId) {
    if (forTripId) {
      diagBoundTripId = Number(forTripId);
      diagActiveMode = "trip";
    } else if (!diagBoundTripId && diagActiveMode === "trip") {
      diagActiveMode = "6";
    }
    syncDiagModeButtons();
    $("diagModal").classList.add("open");
    loadDiagLogs();
  }

  $("btnDiagModal").addEventListener("click", () => openDiagModal(null));
  $("dtDiagBtn").addEventListener("click", () => {
    if (selectedTripId) openDiagModal(selectedTripId);
    else openDiagModal(null);
  });
  document.querySelectorAll("#diagRangePills .diag-pill").forEach(btn => {
    btn.addEventListener("click", () => {
      diagActiveMode = btn.getAttribute("data-mode") || "6";
      syncDiagModeButtons();
      loadDiagLogs();
    });
  });
  $("diagAbnormalOnly").addEventListener("change", loadDiagLogs);
  $("diagRefreshBtn").addEventListener("click", loadDiagLogs);
  $("diagClearBtn").addEventListener("click", async () => {
    if (!window.confirm("确定清空全部采集诊断日志（含内存缓冲与数据库近 72 小时日志）吗？\n\n注：仅清空诊断日志，不会影响任何已录行程、轨迹点与登录凭据。")) {
      return;
    }
    const clearBtn = $("diagClearBtn");
    const origTxt = clearBtn.textContent;
    clearBtn.disabled = true;
    clearBtn.textContent = "清空中...";
    try {
      await apiFetch("./api/diag/clear", { method: "POST", json: {} });
      latestDiagReportText = "";
      await loadDiagLogs();
    } catch (err) {
      window.alert("清空日志失败：" + err.message);
    } finally {
      clearBtn.disabled = false;
      clearBtn.textContent = origTxt;
    }
  });
  $("diagCopyBtn").addEventListener("click", async () => {
    if (!latestDiagReportText) {
      await loadDiagLogs();
    }
    if (!latestDiagReportText) return;
    const copyBtn = $("diagCopyBtn");
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(latestDiagReportText);
      } else {
        const ta = document.createElement("textarea");
        ta.value = latestDiagReportText;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      const orig = copyBtn.textContent;
      copyBtn.textContent = "✓ 已复制脱敏日志";
      setTimeout(() => { copyBtn.textContent = orig; }, 2000);
    } catch (_e) {
      window.alert("复制失败，请点击右侧「下载 .log」保存文件");
    }
  });
  $("diagDownloadBtn").addEventListener("click", async () => {
    if (!latestDiagReportText) {
      await loadDiagLogs();
    }
    if (!latestDiagReportText) return;
    const blob = new Blob([latestDiagReportText], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const stamp = new Date().toISOString().replace(/[:T]/g, "-").slice(0, 16);
    a.href = url;
    a.download = (diagActiveMode === "trip" && diagBoundTripId)
      ? ("leapauto-trip-" + diagBoundTripId + "-diag-" + stamp + ".log")
      : ("leapauto-poller-diag-" + stamp + ".log");
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });

  $("admRefresh").addEventListener("click", async () => {
    const st = await apiFetch("./api/status");
    statusData = st;
    if (st && st.live_vehicle !== undefined) liveVehicleData = st.live_vehicle;
    renderTopBar();
    renderAdminOtaPanel(st && st.ota);
    renderAdminPollerCfgPanel(st && st.poller && st.poller.config);
    $("admOutput").textContent = JSON.stringify(redactStatusForAdminDisplay(st), null, 2);
  });
  $("admPollOnce").addEventListener("click", async () => {
    $("admOutput").textContent = "正在立即采样一次...";
    const r = await apiFetch("./api/poll/once", { method: "POST", json: {} });
    $("admOutput").textContent = JSON.stringify(r, null, 2);
    reloadAllData(false);
  });
  $("admPause").addEventListener("click", async () => {
    const r = await apiFetch("./api/poller/control", { method: "POST", json: { paused: true } });
    $("admOutput").textContent = JSON.stringify(r, null, 2);
    reloadAllData(false);
  });
  $("admResume").addEventListener("click", async () => {
    const r = await apiFetch("./api/poller/control", { method: "POST", json: { paused: false } });
    $("admOutput").textContent = JSON.stringify(r, null, 2);
    reloadAllData(false);
  });
  $("admClearAuth").addEventListener("click", async () => {
    if (!window.confirm("确定清空云端已保存的零跑账号登录凭据吗？")) return;
    const r = await apiFetch("./api/session/clear", { method: "POST", json: {} });
    liveVehicleData = null;
    liveVehicleFocusPin = null;
    $("admOutput").textContent = JSON.stringify(r, null, 2);
    reloadAllData(false);
  });
  $("admImportBtn").addEventListener("click", async () => {
    const raw = $("admRawAuth").value.trim();
    if (!raw) { $("admOutput").textContent = "请先粘贴零跑凭据"; return; }
    $("admOutput").textContent = "正在导入并验证凭据...";
    try {
      const r = await apiFetch("./api/session/import", {
        method: "POST",
        json: { raw_auth: raw, phone: $("admPhone").value.trim(), vin: $("admVin").value.trim() }
      });
      $("admRawAuth").value = "";
      $("admOutput").textContent = JSON.stringify(r, null, 2);
      reloadAllData(true);
    } catch (err) {
      $("admOutput").textContent = "导入失败：" + err.message;
    }
  });

  // 已登录会话（服务端签名 HttpOnly Cookie 优先，跨域 iframe 降级存储兜底）刷新时 0ms 直进主工作台
  const serverPreAuthed = $("appShell").getAttribute("data-preauthed") === "1";
  const saved = readSavedSecret();
  rememberSessionPref = readRememberPref();
  if (serverPreAuthed) {
    cookieSessionActive = true;
    apiSecret = "";
    // HttpOnly Cookie 已生效时自动清理旧版遗留在 localStorage 的明文密钥
    if (saved) clearSavedSecret();
    enterWorkspaceImmediate();
    reloadAllData(true);
  } else if (saved && saved.length >= 8) {
    cookieSessionActive = false;
    apiSecret = saved;
    enterWorkspaceImmediate();
    reloadAllData(true);
  }
})();
</script>
</body>
</html>
"""
