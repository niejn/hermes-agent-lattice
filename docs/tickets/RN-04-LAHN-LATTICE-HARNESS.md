# RN-04 LAHN Lattice Harness 全栈品牌化升级规范与分阶段规划

> **项目代码**：LAHN (Lattice Harness)  
> **项目经理**：Julien  
> **目标工程**：`/opt/lattice` (本地 `D:/code/hermes-agent-lattice`)  
> **状态**：专项阶段推进中 (P0 已完成，P1/P2 分期实施规范)

---

## 一、 任务目标与背景

根据公司 2026-11 官方立项总表，狼腾自研 Agent 底座与桌面壳正式定名为 **Lattice Harness**（中文名：**晶格**；立项代码 **LAHN**），项目负责人为 Julien。本系统是基于 Nous Research 开源框架定制的桌面与 Agent 运行中枢。

由于 LAHN 是跨 Python 核心、Node/Electron 桌面壳、Tauri/Rust 安装器、Docusaurus 文档站和 45 个 CI 流水线的超大单体仓库，按管理层决策采用**分阶段专项治理**策略，确保桌面主干与分发渠道不受破坏。

---

## 二、 现状评估与已完成资产 (P0 Completed)

截至 2026-11-13，**P0 阶段（桌面壳中性化）已实施落地**：
- `apps/desktop/product-identity.cjs`：已完成品牌单一来源配置，支持 `Lattice`、`Lattice Light`、`Lattice Agent` 三种变体。
- `appId` 与组织证书：已切换为 `com.langtonphotonics.*` 与 `LangtengPhotonics.*`。
- 图标资产：已生成专属晶格图标（99 个多平台成品资产提交至主干）。
- 模型直连：已预置内网模型网关 Provider `lattice-internal`。

---

## 三、 后续分阶段实施规划 (P1 & P2 Roadmap)

### Phase 1：CLI 命令与 Python/Node 包名规范化（核心执行层）

#### 1. 目标
将核心包名与 CLI 执行命令由 `hermes` 切换为 `lattice`。

#### 2. 改动清单
1. **Python 核心包与打包配置**：
   - `pyproject.toml`：`name = "lattice-agent"`，脚本入口 `[project.scripts] lattice = "lattice_cli.main:cli"`。
   - 包名目录映射（或保留平滑导入别名）：`hermes_cli/` → `lattice_cli/`，`hermes_agent/` → `lattice_agent/`。
2. **Node 根工作区**：
   - 根 `package.json`：`"name": "lattice-agent"`，更新 pnpm filter 引用。
   - `apps/desktop/package.json`：`name: "lattice"`，`description: "Native desktop shell for Lattice Agent"`。
3. **环境变量平滑过渡**：
   - 优先读取 `LATTICE_HOME`、`LATTICE_*`，向后兼容读取 `HERMES_HOME`、`HERMES_*`，保障已部署运行实例不中断。

---

### Phase 2：桌面 i18n 文案与安装器（交互与分发层）

#### 1. 目标
清理所有界面硬编码的 "Hermes" 展示名，使普通用户在安装与使用全流程只看到 "Lattice 晶格"。

#### 2. 改动清单
1. **多语言 UI 字典 (`apps/desktop/src/i18n/`)**：
   - 覆盖 12 种语言、26 个本地化文件（共计约 250+ 处文案）。
   - 将 `Hermes Agent` 替换为 `Lattice Agent` 或 `Lattice 晶格`。
   - 重点文件：`en_onboarding.ts`、`zh_onboarding.ts`、`en_notices.ts`、`zh_notices.ts`。
2. **Tauri 极速安装器 (`apps/bootstrap-installer/`)**：
   - `index.html`：`<title>Lattice</title>`。
   - `src-tauri/tauri.conf.json`：`productName: "Lattice"`，`appId: "com.langtonphotonics.lattice.setup"`。
   - `src-tauri/Cargo.toml`：`[[bin]] name = "Lattice-Setup"`。
   - 产物更名为 `Lattice-Setup.exe`，更新 Windows Manifest 声明。

---

### Phase 3：Docusaurus 文档站与 CI 流水线（资产与发布层）

#### 1. 目标
对齐内外部技术文档与自动化流水线。

#### 2. 改动清单
1. **技术文档站 (`website/`)**：
   - 181+ Markdown 文档的 title、description 与概念说明替换。
   - 静态徽章与 Logo（`nous-logo` → `lattice-logo`）。
2. **CI/CD 流水线 (`.github/workflows/`)**：
   - 45 个 workflow 规范化更新（构建产物命名为 `lattice-desktop-*`）。
   - 内部化自动更新源（解除对上游公开 GitHub raw 域名的依赖）。

---

## 四、 云端开发机专项执行指引 (Cloud Dev Action)

在 `/opt/lattice` 执行开发时：
1. 优先执行 **Phase 1**，保持单元测试 `pytest tests/` 与前端编译 `pnpm -r build` 正常。
2. 不得一次性粗暴全局替换 `Hermes`（避免破坏上游底层协议库及模型权重名）。
3. 任何改动后，在 Linux 环境下验证 `lattice --version` 与 GUI 界面启动无异常。
