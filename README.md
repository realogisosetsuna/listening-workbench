# Listening Workbench · 语音听测工作台

[持续集成](.github/workflows/ci.yml) · [私有交付示例](docs/publishing.md)

[协作者手册](CONTRIBUTING.md) · [站点管理手册](docs/owner-guide.md) · [题目接口](docs/project-api.md) · [自定义页面](docs/custom-page.md) · [PR 审查](docs/automation.md) · [部署](docs/deployment.md)

一套适合科研团队的听测与标注网站。演示自带合成测试音、三类临时访问码和独立 SQLite 数据库。团队成员只需新增自己的评测目录，即可复用任务大厅、播放、草稿保存、进度恢复、权限检查和结果导出。

## 在本地体验

使用 Linux 或 macOS，Python 3.11 或 3.12。安装 FFmpeg、SoX 后可完整测试旧任务的转码和无损音频功能。Windows 可使用 WSL。

```bash
# 在原仓库 Code → HTTPS 复制公开仓库的克隆地址
read -r -p '原仓库 HTTPS 克隆地址 ' UPSTREAM
git clone "$UPSTREAM" listening-workbench
cd listening-workbench
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements/base.txt
python run.py --dev
```

打开 [本地工作台](http://127.0.0.1:5000/)，填写一个测试代号，从启动终端复制临时访问码。选择 `annotator` 作答，`developer` 查看统计和导出，或 `listener` 只试听。Ctrl+C 退出后演示数据会被清理。仓库不含任何正式访问码。

## 三地方言语音盲评

本地启动后打开[方言选择页](http://127.0.0.1:5000/#study=dialect)，在上海话、天津话和川渝话中任选一套。每套演示有三道合成测试题。正式卷每地 100 题，全部使用同一张五维评分卡。每题先听参考原声，对照目标文本，只评价第二段语音。标注者确认母语背景和耳机后作答，开发者可直接试填和跳题，试听者只读。正式实验使用[私有导入和离线计分](docs/dialect-study.md)。

## 选择一个接近实验需求的起点

| 项目 | 用来验证 | 本地入口 |
| --- | --- | --- |
| [single](evaluations/single/task.json) | 单段音频、评分、单选、文本、可选备注 | [本地体验](http://127.0.0.1:5000/#project=single) |
| [ab](evaluations/ab/task.json) | 参考音、多候选盲选、平局 | [本地体验](http://127.0.0.1:5000/#project=ab) |
| [panel](evaluations/panel/task.json) | 多音轨分别打分、偏好排序 | [本地体验](http://127.0.0.1:5000/#project=panel) |
| [staged](evaluations/staged/task.json) | 先确认初判，再显示描述评分 | [本地体验](http://127.0.0.1:5000/#project=staged) |
| [segment](evaluations/segment/task.json) | 多选特征、起止时间与可选备注 | [本地体验](http://127.0.0.1:5000/#project=segment) |
| [custom](evaluations/custom/) | 沙箱内自定义 HTML、CSS 和 JavaScript | [本地体验](http://127.0.0.1:5000/#project=custom) |

```bash
git switch -c feat/my-listening
cp -r evaluations/ab evaluations/my-listening
python run.py --dev --project my-listening
```

编辑 `evaluations/my-listening/task.json` 后重新启动。使用真实音频前请确认已获授权，预览环境、代码和依赖均可信。准备 [私有题目清单](docs/project-api.md)，在命令末尾追加 `--data /path/to/private-directory`。实验代码走 PR，**音频、标准答案、原始标注和服务器映射只留在私有环境**。正式服务只加载明确授权的项目和版本。公开代码不意味着对外公开评测数据。

## 怎样协作

**开发新页面请读[协作者手册](CONTRIBUTING.md)，授权和日常管理请读[站长手册](docs/owner-guide.md)。** 用[一题三音轨示例](docs/publishing.md)跑通预览、草稿和导出。也可以让你的 Codex 先读 [AGENTS.md](AGENTS.md)。

1. **站长一次开通。** 确认项目作者、私有收件箱和参与人群。经常做多项实验的协作者可获一个专属前缀，使用同一收件箱自行新增项目。根项目、子项目和已暂停的项目合计最多 20 个。
2. **协作者独立发布。** Fork 后从最新 `main` 建分支，一次只改一个项目，创建草稿 PR。在能访问交付目录的机器上用[独立登记工具](CONTRIBUTING.md#首次安装独立登记工具)隐藏输入数据路径。每次申请最多 1 GiB。确认提交号和题量后点 **Ready for review**。公开 PR 只写页面和测试说明。
3. **系统检查并上线。** 节点调用两次 Codex，按需批准已授权 Fork 的测试，校验私有数据和访问权限。全部通过后自动合并，等主线测试通过，再用独立端口演练、备份和切换。审核和部署各约十分钟检查一次，通常需要多轮。自助项目从开始审核起有 24 小时合并窗口。
4. **协作者验收。** 本实例使用校园网或学校 VPN，旧公网域名已经停用。正式登录前先按[传输验收](docs/publishing.md#6-校园网与学校-vpn-验收)核对证书有效的 HTTPS 入口。用私下提供的安全入口加 `/#project=项目名`，凭获授权的访问码核对题量、试听和权限。上传到 GitHub 的代码可公开查看，实验数据和答卷只在授权范围内提供。

## 运行检查

```bash
python -m pip install -r requirements/dev.txt
python -m playwright install chromium
python -m unittest discover -v
python scripts/browser_test.py
python scripts/check_public.py
```

浏览器测试自动启动本机临时端口。CI 还会通过 Node.js 检查脚本语法。`check_public.py` 检查 Git 暂存区，请在按路径暂存后再次运行。更多边界见 [安全说明](SECURITY.md)。

## 仓库结构

新增实验从 [evaluations/](evaluations/) 开始。根目录保留两个启动入口。`python run.py --dev` 启动隔离演示，正式启动器通过 [server.py](server.py) 的 `create_app` 加载服务。

| 位置 | 主要职责 |
| --- | --- |
| [evaluations/](evaluations/) | 每个项目一个目录，存放题型定义及可选自定义作答区 |
| [static/](static/) | 工作台、播放器、评分控件和样式 |
| [core/](core/) | 项目绑定、通用校验、盲测顺序、方言题型、按版本保存和导出 |
| [core/emotion/](core/emotion/) | 两阶段情感评测、播放和数据升级 |
| [core/reviews/](core/reviews/) | 复核任务、转写补充和地区生产报告 |
| [scripts/](scripts/) | 导入、批次登记、离线计分、浏览器测试和公开文件检查 |
| [tests/](tests/) | 接口、项目、审核和发布回归测试 |
| [requirements/](requirements/) | `base.txt` 用于运行站点，`dev.txt` 同时安装开发与测试依赖 |
| [audit/](audit/) · [.github/workflows/](.github/workflows/) | Codex 审核规范及 GitHub 自动化 |
| [ops/](ops/) | 独立安装的审核、部署和服务启动程序 |
| [docs/](docs/) | 接入、数据格式、审查、部署与计分说明 |

### 更新旧命令

从旧版拉取后，按上方命令选择运行或开发依赖。已有的 `python run.py --dev`、`python -m unittest discover -v` 及 `python scripts/browser_test.py` 命令保持可用。以下命令在仓库根目录运行，原有参数沿用。导入工具仅供获授权的维护者操作私有材料。

| 用途 | 当前命令 |
| --- | --- |
| 登记方言批次 | `python scripts/register_batch.py --help` |
| 导入情感评测 | `python scripts/import_emotion.py --help` |
| 情感音频工具 | `python -m core.emotion.audio --help` |
| 单独运行测试模块 | `python -m unittest tests.test_projects -v` |

新项目音频支持单/双声道 16 位 PCM WAV。无前端构建步骤。已有方言与情感任务继续使用原有任务、计时、质检和导出协议，现有 `#task=` 链接保留。新项目使用 `#project=`，提供分步锁定、统计与 JSON 导出。
