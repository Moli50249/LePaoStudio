# Third-party notices / 第三方来源与许可

LePao Studio 的界面、轨迹编辑器、登录中心、会话协调与文档为本项目新写；
底层能力复用了以下 MIT 许可项目的成果，特此致谢。

## 直接复用或改编的 MIT 项目

1. **wmuj/budao-lepao** — <https://github.com/wmuj/budao-lepao>  
   Copyright (c) 2026 wmuj — MIT License（见本目录 `LICENSE`）。  
   本项目的 `studio/geo.py`、`studio/mumu.py`、`studio/sensors.py`、`studio/track.py`
   直接取自该项目，`studio/sim.py` 的运动模型也参考了它。

2. **EdmundMad0309/budao-lepao-runner** — <https://github.com/EdmundMad0309/budao-lepao-runner>  
   Copyright (c) 2026 EdmundMad0309 — MIT License。  
   MuMu 网关定位/摇一摇机制、坐标系预补偿与稳定步频上限来自该项目的公开实现与说明。

3. **a28638296-hub/budao-lepao-assistant** — <https://github.com/a28638296-hub/budao-lepao-assistant>  
   Copyright (c) 2026 EdmundMad0309（其许可证沿用上游 MIT）。  
   `studio/screens.py` 的只读页面状态判定取自该项目的 `src/lepao/autolink.py`；
   4.3.1 APK 的 SHA-256、签名指纹与版本兼容性记录参考了该项目的
   `docs/app-4.3.1-recovery.json` / `docs/APP_UPDATE_RECOVERY.md`。

## 仅作为资料参考、未复制代码的项目

- **ssbngb/lapao-assistant**（地图/路线绘制交互思路）
- **hhfcjkut/LeRunAssistant**（Zygisk 方案研究资料）
- **dan-cun/lepao3**（协议研究，LRL-1.0；本项目未使用其代码或凭证通道）
- **barbeau/gpstest**（定位回读验证所用的 GPSTest osmdroid 构建，Apache-2.0）

以上项目仅作为公开资料参考，其许可证与版权归各自作者所有。

## 官方应用与模拟器

- 步道乐跑（`com.lptiyu.tanke`）版权归乐跑体育互联网（武汉）有限公司所有。
- 微信（`com.tencent.mm`）版权归腾讯公司所有。
- MuMu 模拟器版权归网易公司所有。

本仓库不包含步道乐跑、微信、MuMu 模拟器或 GPSTest 的安装包；这些软件请自行从官方渠道获取，并遵守各自的许可与服务条款。
