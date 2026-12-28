# YB-Distill 视觉与界面设计规范（元宝盒中猫主题）

> 本文档为 **YB-Distill（D² Lab）** 前端的唯一视觉基线规范。所有色值、字号、圆角、间距与阴影必须统一收口于 `app/static/tokens.css` 的 CSS Custom Properties（`--cf-*`），由自动化测试 `tests/test_ui_design_tokens.py` 强制守卫。

---

## 1. 色彩系统

延续温润耐看的本地桌面工具气质：
- **画布底色**：浅米白（`#F7F5F0`）与柔灰衬底（`#EEF2F6`），久读不刺眼。
- **顶栏与主文字**：深咖炭黑（`#231E1C`），兼顾清晰度与柔和对比。
- **主操作高亮**：元宝猫眼蓝（`#1D74D8`），克制用于主按钮、激活页签、分段切换激活项与聚焦框。
- **语义状态灯（8px 实心圆点）**：
  - 绿点（`--cf-status-ok`）：已连接 / 已登录 / 正常；
  - 琥珀黄点（`--cf-status-warn`）：提示 / 待配置 / 免登模式；
  - 蓝点（`--cf-accent-primary`）：直连待命；
  - 红点（`--cf-status-danger`）：报错 / 拦截；
  - 灰点（`--cf-text-muted`）：待命 / 离线。

---

## 2. 图标与零 Emoji 规范

- **全站零 Unicode Emoji**：前端 HTML、JS 动态文案、CSS、后端返回提示语与内置专题标题严禁出现任何 Unicode Emoji 表情符号。
- **单色线性 SVG 图标**：功能按钮与分段页签统一使用 `14px–16px` 单色线性内联 SVG（`stroke-width: 1.5`，`stroke="currentColor"`，`fill="none"`）。

---

## 3. 统一平面网格与几何规范

1. **全局居中对齐网格（`1120px`）**：
   - 顶栏内层（`.topbar-inner`）、主导航栏内层（`.tabs-inner`）、主内容容器（`.container`）与页脚内层共用统一居中定宽网格（`max-width: 1120px; margin: 0 auto; padding: 0 24px`）。
   - `.brand`、`.tab:first-child` 与 `#tab-capture .card` 左边缘偏差 `<= 2px`。
2. **紧凑单行顶栏**：
   - 左侧：透明底小猫图标 `mascot.png` + `YB-Distill` + 精简副标题；
   - 右侧：`CUDA 加速` / `CPU 模式` 短胶囊（hover 显示显卡型号与显存余量）+ 「抖音」状态胶囊 + 「YouTube」状态胶囊 + 运行态高亮急停按钮（仅活动任务时显示）+ 「使用手册」 + 「设置」 + 「中文 / EN」切换键。
   - 在 `1280px` 与 `1440px` 视口下中英文均保持单行零折行、零水平溢出。
3. **控件与圆角**：
   - 单行输入框、下拉框、标准按钮统一高度 `40px`（`--cf-control-height`）；
   - 圆角严格保持 2 档：`--cf-radius-sm: 6px` 与 `--cf-radius-lg: 12px`。
4. **双语零刷新架构**：
   - 结构化词典收口于 `app/static/i18n.js`（`zh-CN` / `en`），由自动化测试校验键集合 100% 对齐与模板/脚本零漏键。

---

## 4. 自动化守卫红线

- **零散装色号**：`app/static/` 与 `app/corpus_factory/web/` 下除 `tokens.css` 外严禁出现硬编码 `#xxx` / `rgb()` / `rgba()` / `hsl()`。
- **零 Unicode Emoji**：扫描 `app/` 下全部 `.py` / `.html` / `.js` / `.css` / `.svg`。
- **零禁用黑话与旧品牌字样**：保持自然直白的用户文案。
- **视觉资产零元数据**：`mascot.png`、`yb_distill.ico`、`favicon.ico`、`yb_hero.jpg`、`social_preview.png` 不含 EXIF/tEXt/iTXt 元数据残留。
