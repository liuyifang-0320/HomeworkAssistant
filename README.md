# 收作业助手 · HomeworkAssistant

面向教师的作业收集和整理工具。教师导入花名册、创建作业并分享二维码，学生使用学号和姓名提交文件。教师可以查看提交进度、下载带勾选记录的 Excel，并把当前有效的作业文件打包为 ZIP。

适合在本机用虚构数据体验，也可作为需要自主部署的开源项目。首个公开版本为 **v1.0.0**，项目源代码采用 [MIT 协议](LICENSE)。

**[访问收作业助手网站](https://szyzs.site/)** · [下载开源版 v1.0.0](https://github.com/liuyifang-0320/HomeworkAssistant/releases/tag/v1.0.0)

## 核心功能

- **管理员账号**：用户名与密码注册、登录、退出、修改密码和一次性恢复码。不同管理员拥有独立的工作空间，项目、花名册、文件和导出均按工作空间隔离。
- **Excel 花名册**：上传 `.xls` 或 `.xlsx`，预览并确认身份列与附加字段。项目创建时保留名单快照，随后在受管工作簿写入作业列与已交标记。
- **作业收集**：学生凭项目链接进入，无需创建账号。支持文件类型和体积限制、提交回执、迟交记录，以及按项目设置开放重交。
- **二维码与链接分享**：从项目页复制分享链接或下载 SVG 二维码。
- **教师 ZIP**：生成前可预览内容。只打包每名学生当前有效版本，自动处理重名，并附带提交情况 Excel。

## 界面截图

### 教师项目管理

![教师项目管理界面，包含项目状态与提交进度](docs/screenshots/dashboard.png)

### 学生提交

![学生提交界面，包含身份字段与文件上传区域](docs/screenshots/student.png)

截图均来自本机的虚构演示数据。

## 技术架构

```mermaid
flowchart LR
    Teacher[教师浏览器] --> Frontend[Vue 3 界面]
    Student[学生浏览器] --> Frontend
    Frontend -->|同源 API| Backend[FastAPI]
    Backend --> Database[(SQLite)]
    Backend --> Files[本地受管文件与导出]
```

前端使用 Vue 3、Vue Router、Vite，测试使用 Vitest。FastAPI 提供业务接口并托管构建后的前端。SQLite 保存账号、工作空间、作业和提交状态，文件存放在数据目录下。Excel 读写使用 openpyxl，旧版 `.xls` 的读取使用 xlrd。

## 安装与启动

准备 **Python 3.12 或 3.13**、**Node.js 22.12+（22.x）或 24 及以上**和 npm。从仓库根目录运行。首次安装需要下载锁文件中的依赖。

```sh
git clone https://github.com/liuyifang-0320/HomeworkAssistant.git
cd HomeworkAssistant
python -m venv .venv
```

Windows PowerShell 安装与构建：

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-lock.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
.\.venv\Scripts\python.exe scripts/run_local.py --data-dir ./data --allow-registration
```

macOS 或 Linux 的对应命令：

```sh
.venv/bin/python -m pip install -r backend/requirements-lock.txt
npm --prefix frontend ci
npm --prefix frontend run build
.venv/bin/python scripts/run_local.py --data-dir ./data --allow-registration
```

启动后打开 `http://127.0.0.1:8000`，进入「创建账号」。先注册自己的管理员，再保存页面一次性显示的恢复码。按 **Ctrl+C** 停止服务，用同一数据目录重启时可以去掉 `--allow-registration`，已有账号仍可登录。若 8000 被占用，可用 `--port 8765` 选择端口。也可指定 [示例配置](config.example.json)，具体优先级和依赖锁定见 [运行配置](docs/configuration.md)。

## 用虚构数据体验一次收集

1. 在「创建项目」中选择随库提供的 [虚构花名册](examples/虚构花名册.xlsx)，确认学号、姓名和导入的字段。
2. 填写项目名与截止时间。将允许上传的类型设置为 PNG，并按需开启再次提交。创建后从「分享项目」复制链接或下载二维码。
3. 从同一台电脑打开分享链接，用花名册中的虚构身份提交示例文件。可以依次验证同名学生、重交，以及被拒绝的文件类型。
4. 回到项目详情查看进度。下载受管 Excel 核对已交标记，在「打包预览」中生成教师 ZIP，检查附件与提交情况 Excel。

详细操作和预期结果见 [演示数据说明](examples/README.md)。本机回环地址仅供当前电脑访问。跨设备使用需要实际可达的 HTTPS 服务与相应的认证配置。

## 测试

先按安装步骤构建前端。运行前端测试：

```sh
npm --prefix frontend test
```

后端测试从 `backend/` 运行，以便 Python 找到 `app` 包。Windows PowerShell 示例：

```powershell
Push-Location backend
..\.venv\Scripts\python.exe -m pytest -q
Pop-Location
```

macOS 或 Linux 使用 `cd backend`，再运行 `../.venv/bin/python -m pytest -q`。后端测试使用临时数据目录。涉及符号链接和 POSIX 权限的用例会按平台能力执行或跳过。

## 目录结构

```text
HomeworkAssistant/
├── frontend/        # Vue 页面、接口调用、样式、前端测试及 npm 锁文件
├── backend/         # FastAPI、SQLite 数据层、业务逻辑、pytest 和依赖锁
├── scripts/         # 本机启动及复核脚本
├── examples/        # 虚构花名册、提交样例和演示步骤
└── docs/            # 运行配置和界面截图
```

## 使用边界

- 本机入口仅监听回环地址，SQLite 与本地文件用于单实例运行。跨设备或互联网使用前需评估代理、权限、备份、容量及数据保护。
- 建议用新数据目录体验。旧版本 SQLite 数据需要先制作备份并确认版本与数据归属。
- 管理员自助注册需在启动时明确启用。用户名模式无需邮箱。演示资料均为虚构，请使用自己的私有数据目录存放实际材料。

各版本变更见 [CHANGELOG.md](CHANGELOG.md)。第三方软件和素材许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
