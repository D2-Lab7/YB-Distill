<div align="center">
  <img src="docs/assets/yb_hero.jpg" alt="YB-Distill 元宝主图" width="320" />
  <h1>YB-Distill（元宝视频知识蒸馏工坊）</h1>
  <p><strong>简体中文 | <a href="./README_EN.md">English</a></strong></p>
  <p><strong>把冗长的抖音、YouTube 视频和博主主页，榨成干爽好读、能直接喂给 AI Agent 的 Markdown 知识包</strong></p>
  <p>
    <img alt="Version" src="https://img.shields.io/badge/version-v1.1.5-1D74D8?style=flat-square" />
    <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-231E1C?style=flat-square" />
    <img alt="License" src="https://img.shields.io/badge/license-MIT%20%2B%20Anti--Anthropic-B4690E?style=flat-square" />
    <img alt="Local-First" src="https://img.shields.io/badge/privacy-本地运行%20·%20零遥测-177A48?style=flat-square" />
  </p>
  <p>
    <a href="https://github.com/D2-Lab7/YB-Distill/releases/latest"><strong>下载 Windows 安装版 / 便携版</strong></a>
    &nbsp;·&nbsp;
    <a href="docs/ARCHITECTURE.md">技术架构说明</a>
    &nbsp;·&nbsp;
    <a href="docs/UI_DESIGN_SYSTEM.md">界面设计规范</a>
    &nbsp;·&nbsp;
    <a href="THIRD_PARTY_NOTICES.md">第三方开源许可</a>
  </p>
</div>

---

![YB-Distill Social Preview](docs/assets/social_preview.png)

## 它解决哪两件具体的事

**YB-Distill** 是一个运行在你本机 `127.0.0.1` 的桌面视频知识蒸馏工具，同时打通个人阅读和 AI Agent 知识补盲两个闭环：

1. **个人几分钟读完几小时视频**：收藏夹里躺着一堆长教程和播客，真点开一半是寒暄废话；遇到软件操作录屏，纯文字转录看不出主播点了哪；同一个主题看七八个博主，观点打架不知道该信谁。它会自动滤掉水话、把关键画面截在文字旁，并把客观事实与主观推论拆开摆清楚。
2. **给项目里的 AI Agent 补齐专业盲区**：通用大模型一到垂直业务或冷门工程场景就容易一本正经地编参数。把业内十来位实战博主的视频批量收下来，按专题提纯成保留具体数字、触发条件和踩坑红线的纯净 Markdown 知识包，直接丢进 Agent 上下文或知识库就能当约束规则用。

全程本地运行，支持 **抖音** 和 **YouTube**（单条视频 / 图文，或整号博主主页），中英双语界面零刷新切换，没有后台上传或遥测统计。

---

## 界面实拍

| 1. 采集素材（双平台胶囊 + 5 项 KPI 战报 + 筛选与交付形态） | 2. 软件演示初稿（声画对齐关键帧与结构化指标） |
| :---: | :---: |
| ![采集素材](docs/assets/ui_overview.png) | ![软件演示图文](docs/assets/ui_visual_demo.png) |

| 3. 知识蒸馏（免 API / API 双模与批处理进度面板） | 4. 知识库阅读与双档 Agent 知识包 Token 预估导出 |
| :---: | :---: |
| ![知识蒸馏](docs/assets/ui_dual_mode_distill.png) | ![知识库与投喂导出](docs/assets/ui_library_reader.png) |

---

## 11 套深加工预置专题与专题管理

三个工作页签共用同一个「当前专题」，切换页签不会跳回默认项。出厂内置 **11 套中英双语专题**，首项为万能兜底收件箱：

1. 通用干货与随手收藏 / General Knowledge & Inbox（默认兜底）
2. 编程开发与 AI 工程 / Coding & AI Engineering
3. 金融投研与商业分析 / Finance, Research & Business
4. 电商运营与营销增长 / E-Commerce & Growth Marketing
5. 软件产品与界面拆解 / Software UI & Product Teardown
6. 数码硬件与选购避坑 / Tech Hardware & Buying Guide
7. 职场技能与效率工具 / Workplace Skills & Productivity
8. 备考考证与外语精学 / Exam Prep & Language Learning
9. 美食菜谱与料理复刻 / Recipes & Culinary Guide
10. 健身康复与健康管理 / Fitness, Rehab & Health
11. 人文社科与深度播客 / Humanities & Deep Podcasts

每套内置提炼规则都写死了 **5 项硬约束**：
- **强制保留量化与具体锚点**：保留命令参数、版本号、财务阈值、配料克数/火候秒数、价格区间与型号，禁止写成“合理配置”“注意控制风险”这类空话。
- **客观事实与主观观点硬分离**：拆开写“视频展示的实测数据/客观事实”与“博主个人推论”，并注明适用前提与失效边界。
- **可执行 `场景 -> 动作 -> 踩坑红线` 结构**：导出的 Agent 投喂知识包可直接作为垂直项目 Agent 的决策约束引用。
- **防迎合式脑补（原片未提供）**：遇到原片未提及的参数、条件、前提或结论时，必须明确标注「原片未提供」，严禁靠猜测补全或迎合提问编造。
- **`[YYYY-MM]` 时效年份锚定**：涉及模型版本、接口价格、平台规则或行业政策等有时效性的结论，必须统一附带 `[YYYY-MM]` 发布年月锚点，避免把过期做法当成长期铁律。

点「所属专题」旁的 **「专题管理」** 即可重命名（只改显示名，不影响底层目录与已有数据关联）、上移/下移/置顶排序、隐藏暂时不用的预置专题，或安全删除自建专题；在「编辑提炼规则」弹窗底部可一键 **「恢复默认规则」**。

---

## 4 步快速上手

### 第 1 步：启动与双平台连接
- **标准向导安装版（推荐大多数 Windows 用户）**：前往 [Releases 最新版](https://github.com/D2-Lab7/YB-Distill/releases/latest) 下载 `YB-Distill-v1.1.5-win64-setup.exe`，双击按向导选择安装目录（免管理员权限，支持中文与空格路径），自动创建桌面与开始菜单快捷方式，并支持系统「已安装的应用」或目录内 `unins000.exe` 标准卸载。覆盖安装自动保留 `user_data/`；卸载时可选保留（默认）或彻底清除安装目录下的 `user_data/`（外部自定义知识库目录不受影响）。
- **免安装绿色便携版（适合移动硬盘 / 多实例用户）**：下载 `YB-Distill-v1.1.5-win64-portable.zip` 后右键「全部解压缩」到普通文件夹（**不要直接在压缩包预览窗口里双击**），双击 `YB-Distill.exe` 直接打开独立桌面窗口（`pywebview + WebView2`、系统托盘后台驻留、原生「另存为」与选目录对话框；不再弹出多余浏览器标签页）。内置 `yt-dlp-ejs` 与轻量官方 `Deno` 运行时开箱支持 YouTube 视频流解密、两阶段原生字幕直通（含华语自动字幕单字空格清洗）及失效 Cookie 自动免登 `web_embedded` 快路径回退；基础包轻巧精简（`< 400 MB`），有 NVIDIA 独显的用户可在设置页第 3 栏**一键下载并启用 CUDA 12 显卡加速**（强制 SHA-256 校验，落盘 `user_data/cache/cuda12_runtime/`，日后覆盖升级永久保留），下载、模型拉取与语音转写全程展示实时百分比进度条。
- **源码本地热测**：直接双击仓库根目录的 `本地热测启动.bat`，默认直接拉起独立桌面窗口（同目录已有实例在线时自动唤醒置顶）；支持 `--restart` 空闲态平滑重启加载新代码，以及 `--headless-server` 供命令行无头调试（完整保留 `user_data/` 登录态和测试数据）。
- 顶栏右侧内置两个状态胶囊，点开即可管理：
  - **抖音胶囊**（`已登录` / `免登模式`）：单条视频通常免登录直抓；批量抓博主主页或遇频繁滑块时，点「打开隔离浏览器扫码登录」并刷新状态。
  - **YouTube 胶囊**（`已挂凭证` / `免登直连`）：公开视频默认免登录直采；遇人机校验、年龄受限或会员视频时，弹窗并列提供双通道：① **方式一（弹窗直接登录）**——打开隔离窗口登录一次并点同步（遇 Google 通行密钥 Passkey / `g.co/sc` 安全码拦截时，防卡死分流条支持一键关窗切方式二）；② **方式二（日常已登录浏览器导出，推荐绕过通行密钥拦截）**——内置 `Get cookies.txt LOCALLY` 官方商店直达与网址复制按钮（Edge 点击页内「获取」即可安装），导出 Netscape 格式 `.txt` 后顺手关掉 YouTube 标签页（勿点退出账号），选入即完成五级格式防呆校验并自动续跑挂起批次（仅存本地 `user_data/.local_profile/`，绝不进入诊断包）。

### 第 2 步：采集素材与日常整理
- **单条视频 / 图文精拆**：粘贴抖音或 YouTube 链接自动识别平台。教程录屏勾上「截取关键画面配在文字旁」；拆解重点保留 4 个高频选项，「补充备注」默认单行，切到「自定义拆解要求」才展开。
- **博主主页批量采集与容错战报**：采用异步两层任务引擎，支持发现/消费双阶段实时进度条、**暂停 / 继续 / 终止 / 归档**、暂停长批次后切去单条精拆插队再无缝续跑。提供 **5 项 KPI 批次战报摘要卡**（总发现 / 新增成功 / 已有跳过 / 永久受限跳过 / 可重试失败），可展开逐条查看会员专享、年龄受限、未开播首映、进程超时等人话原因；支持状态筛选胶囊、单条重试与专题级 **「一键补抓失败项」**（含可选复查首映）。
- **明确交付形态标签**：入库记录直接标注 `字幕直通 · 免下原片`、`图文与关键帧 · 免下原片`、`语音转写 · 免下原片` 或 `已存本地原片`，杜绝只出文字图片误以为失败。
- **跨专题移动与干净删除**：在「最近采集记录」和「知识库」中都支持把条目原子化移动到其他专题（同步迁移文稿、关键帧、精拆笔记与数据库归属），或删除条目（可选是否一并清理本地 `media_archive` 原视频）。

### 第 3 步：知识蒸馏（两种方式任选）

| 对比维度 | 免 API · 复制指令（零接口费） | API 自动蒸馏（软件内一键出稿） |
| --- | --- | --- |
| **适合谁** | 手头已有本地 AI Agent、不想另付 API 费用 | 想点一下全自动批量出稿并汇总专题总库 |
| **怎么用** | 选任务 → 点「一键复制蒸馏指令」→ 粘贴给 Agent → 回来刷新状态 | 去「设置 → API 模型配置」填好 Base URL / 模型名 / Key，先点 **「测试连接」** 测通耗时再跑 |
| **兼容工具说明** | 指令含本地路径，需交给支持读写本地文件的 Agent：**Antigravity、Codex、Cursor / Trae、Gemini 桌面端 / CLI、豆包电脑版工作模式、通义千问桌面 Agent** 等 | 支持任意 OpenAI 兼容接口（主文字模型 + 可选视觉 VLM 模型，均内置独立测速探测） |
| **网页版退路** | 只用网页版聊天（ChatGPT / 豆包网页版等）时，直接从「3. 知识库」打开初稿复制文本即可 | — |

### 第 4 步：阅读与双终点导出
- **个人速读**：左侧树按专题自定义顺序排列，支持图文混排阅读、复制排版内容（粘贴到微信 / 飞书），以及 **导出带图 Word (.docx)**。
- **喂给 AI Agent**：范围选「当前专题完整包」，点击 **「导出 Agent 投喂知识包 (.md)」**，得到一份去掉 frontmatter 和历史过程流水账、保留代码围栏和量化约束的单文件 Markdown。

---

## 常见问题（FAQ）

1. **Windows 弹出蓝屏「已保护你的电脑」（SmartScreen）怎么办？**
   独立开源工具未购买商业代码签名证书，首次运行 Windows 会提示一次。点击 **「更多信息」→「仍要运行」** 即可。正式发布包可配合同页 `.sha256` 校验完整性。
2. **带背景音乐或停顿较多的口播视频会被误判为无声吗？**
   不会。语音判定已校准动态背景音与有效字数保护，正常口播都会完整保留；真正无人声的纯画面录屏会自动保存原视频到本地，且语音识别组件报错会直接显式提醒，绝不静默吞成无声。
3. **YouTube 报代理失败或人机校验怎么办？**
   点顶栏「YouTube」胶囊：代理拒绝/超时就点「一键读取本机代理」并点「测试 YouTube 连通性」（开了 TUN 全局模式或身处海外请留空代理）；需要登录或解除人机校验时双通道任选：① **方式一（弹窗直接登录）**——点「打开浏览器登录 YouTube」在隔离窗口登录一次（看到头像后无需手动关窗，回弹窗点同步自动保存并收起）；② **方式二（日常浏览器导出，遇通行密钥 Passkey / `g.co/sc` 安全码拦截推荐）**——点「关闭登录窗」，在日常已登录 YouTube 的 Chrome / Edge 打开内置链接安装 `Get cookies.txt LOCALLY`（Edge 点「获取」即可），切换到 YouTube 标签页导出 Netscape `.txt` 后顺手关掉标签页（不要点退出账号），回软件导入即自动防呆校验并续跑。
4. **升级与卸载怎么不丢数据？**
   - **标准安装版（`setup.exe`）**：升级前先彻底退出正在运行的程序（含系统托盘），再运行新版 `setup.exe` 覆盖安装到原目录，安装器自动清理旧 `app/` 并保留全部 `user_data/`。卸载时可选择保留 `user_data/`（默认按钮为「是」）或彻底清除安装目录下的 `user_data/`（不会影响设置中单独指向安装目录之外的外部知识库）。
   - **免安装便携版（`portable.zip`）及从 `v1.0.x` 升级**：升级前请先彻底退出正在运行的旧版程序，解压新版后仅将 `YB-Distill.exe` 与 `app/` 文件夹覆盖到旧目录，**保留 `user_data/` 文件夹不动**。首次启动将自动备份旧库（`user_data/backups/state_pre_v110_*.db`）并无损迁移全部历史作品、配置、登录态、原视频和知识库。

```text
YB-Distill/
├── YB-Distill.exe                   # 便携版无黑框启动器
├── unins000.exe                     # 标准安装版卸载程序（仅 setup.exe 安装态）
├── 本地热测启动.bat                   # 源码开发一键热测启动脚本
├── app/                             # 程序文件（升级时替换这里）
└── user_data/                       # 你的全部数据（升级时务必保留）
    ├── config.yaml / state.db       # 配置、专题元数据与采集记录
    ├── .local_profile/              # 抖音与 YouTube 隔离浏览器配置及登录通行证
    ├── media_archive/               # 保存的原视频 / 原图
    └── Corpus_Library/              # 蒸馏后的 Markdown 笔记与关键帧
```

---

## 硬件与速度参考

| 电脑配置 | 运行模式 | 推荐语音模型 | 转写 10 分钟视频耗时参考 | 备注 |
| --- | --- | --- | --- | --- |
| 普通轻薄本（无独显） | `CPU 模式` | `small` / `medium` | 约 4–12 分钟 | YouTube 优先走字幕直通，几秒完成 |
| 入门独显（6–8 GB 显存） | `CUDA 加速` | `medium` / `large-v3-turbo` | 约 40–90 秒 | 顶栏 hover 可查看型号与剩余显存 |
| 主流独显（12–16+ GB 显存） | `CUDA 加速` | `large-v3-turbo` | 约 20–45 秒 | 批量扫博主主页体验最流畅 |

---

## 隐私边界与网络说明

- **零后台遥测**：软件完全在你电脑本地运行（服务仅监听 `127.0.0.1`），不包含任何统计上报、崩溃回传或隐藏上传。
- **网络出站边界**：仅在以下明确操作时对外发起请求——① 你主动粘贴并采集抖音 / YouTube 链接；② 首次使用本地语音识别且缓存目录为空时，从你所选的镜像源一次性拉取 Whisper 权重；③ 你主动填写并点击测试或调用「API 自动蒸馏」时访问你配置的 LLM / VLM 接口。
- **密钥与诊断包保护**：API Key 在界面上默认以密码掩码显示（支持图标切换显隐），导出脱敏诊断包自动剔除密钥、Cookie 与本机用户名。
- **合规提醒**：仅限个人学习、研究与合法资料整理，请遵守目标平台规则并尊重原作者版权。
- **许可证（MIT + 反 Anthropic / 禁止 Claude 抓取与模型训练排他条款）**：对全球个人、独立开发者与非关联团队按 **MIT License** 免费开放；依据根目录 [`LICENSE`](LICENSE) 与 [`ai.txt`](ai.txt)，明确禁止 **Anthropic, PBC** 及其关联实体与旗下爬虫/产品将本仓库内容用于抓取、索引、训练、微调或商业用途。随包第三方组件许可详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

---

## 源码开发者运行指南

```powershell
# 1. 克隆仓库并准备 Python 3.12 虚拟环境与依赖
git clone https://github.com/D2-Lab7/YB-Distill.git
cd YB-Distill
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# 2. 将合规编译的 ffmpeg.exe / ffprobe.exe / yt-dlp.exe 放入 app\bin\（或确保已在系统 PATH）
# 3. 启动本地开发热测（自动复用 user_data\，仅重启本应用进程，端口冲突自动顺延）
.\run_dev.bat            # 英文提示（中文环境也可双击 .\本地热测启动.bat）

# 4. 跑全量自动化测试与语法检查
.\.venv\Scripts\python.exe -B -m pytest -q
node --check app/static/i18n.js
node --check app/static/app.js
```

---

## 关于「YB（元宝）」

这个工具叫 **YB-Distill**，「YB」取自陪伴了我很多年的蓝眼重点色小猫——**元宝**。他以前最喜欢把自己塞进透明收纳盒里，歪着脑袋安安静静看人干活。

借着这个亲手做的小软件，把这只爱窝在盒子里的小家伙留在这里——希望他在赛博世界里，也能一直开心、自在地举着小爪子。

<p align="center"><sub>Made with care by <strong>D² Lab</strong>.</sub></p>
