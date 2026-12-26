# 协作者手册 · 把你的听测页面发布到工作台

假设你有一批录音，想请志愿者听一段参考音，从两个候选中选出更接近参考的一段。下面用项目名 `voice-match` 走一遍从开发到发布的流程。请把示例名、PR 编号和版本换成自己的。

**推荐流程**　约定项目和受众 → Fork 主线并复制示例 → 用合成音验证页面 → 私下核实题单 → 开草稿 PR → 维护 Agent 准备数据绑定 → 转为可审查 → 系统审核、合并和演练 → 登录验收。

**当前主线采用维护者绑定。** 有权限的维护 Agent 可以直接接收你的交付说明和材料信息。站长只需决定作者和开放范围。公开 PR 只写代码、实验逻辑和使用合成数据的测试结果。不要在 Git 历史、PR、附件、截图、评论或日志中放真实路径、音频、答案、访问码或答卷。

## 1. 先看网站怎样找到你的项目

| 位置 | 谁维护 | 在本例中做什么 |
| --- | --- | --- |
| [evaluations/](evaluations/) | 你 | `voice-match/task.json` 定义标题、必听音轨、问题和提交字段。可选自定义作答区 |
| [static/](static/)、[server.py](server.py)、[core/](core/) | 平台 | 公用前端负责登录、播放、草稿和切题。Python 服务检查权限、读取题单、保存答卷并导出 |
| 仓库外的私有交付目录 | 你 | 保存 `manifest.jsonl` 和 WAV。通过约定的私有方式交付，部署节点需要能读取 |
| [audit/](audit/)、[ops/](ops/) 和 GitHub Actions | 站点维护者 | 按作者和项目审核，核对申请、复制发布数据、部署及回退 |

目录名 `voice-match` 就是项目 ID，也称 `slug`。它同时出现在页面目录、私有配置和网址 `/#project=voice-match` 中。项目 ID 最长 80 个字符，首字符为小写英文字母或数字，之后还可用短横线和下划线。你可以直接复用工作台的后端、数据库和域名。

### 第一次合作时，私下发给站长或受托维护者

> 我的 GitHub 用户名是 ____，申请维护项目 `voice-match`。实验要比较 ____，计划 ____ 题。录音获准用于 ____，允许标注、试听、查看答卷的对象分别是 ____。允许从 ____ 网络访问，截止时间 ____。请为我的账号开通这个项目的自动审核，并告诉我向哪位维护者私下交付材料。

授权审核需要 GitHub 数字 ID 与项目名匹配。维护者核对身份后配置。你可以先开发，不需要原仓库写权限、站长的工作区或正式站开发者码。详情见[站长手册](docs/owner-guide.md)。

## 2. 从最新主线创建开发分支

在[原仓库](https://github.com/realogisosetsuna/listening-workbench)点击 **Fork**，得到自己账号下的副本。将下方 `YOUR-GITHUB-LOGIN` 换成自己的用户名。已有本地副本时用 `git remote -v` 核对地址，跳过已完成的克隆和远程配置。

```bash
git clone https://github.com/YOUR-GITHUB-LOGIN/listening-workbench.git
cd listening-workbench
git remote add upstream https://github.com/realogisosetsuna/listening-workbench.git
git fetch upstream
git switch -c feat/voice-match upstream/main
```

`origin` 指向你的副本，`upstream` 指向原仓库。下一次开发从最新的 `upstream/main` 再建分支。推荐 Linux 或 WSL、Python 3.11、Node.js 22、FFmpeg 和 SoX。以下命令在仓库根目录执行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements/dev.txt
python -m playwright install --with-deps chromium
```

## 3. 复制模板，设计自己的作答页面

| 需要志愿者做什么 | 从哪个示例开始 |
| --- | --- |
| 听一段、打分、分类、听写 | [single](evaluations/single) |
| 听参考音，盲选候选，允许平局 | [ab](evaluations/ab) |
| 对多段候选分别打分，再整体排序 | [panel](evaluations/panel) |
| 先锁定初判，再显示提示和下一组问题 | [staged](evaluations/staged) |
| 多选问题类型、标记起止时间 | [segment](evaluations/segment) |
| 自己画评分控件或设计交互 | [custom](evaluations/custom) |

本例选 `ab`。新项目只复制一次。维护已有项目时直接编辑原目录。

```bash
cp -R evaluations/ab evaluations/voice-match
python run.py --dev --project voice-match
```

打开[本地预览](http://127.0.0.1:5000/#project=voice-match)，填一个固定代号，用终端里的 `annotator` 临时码登录，先试做三道合成音题。Ctrl+C 停止服务。每次重启会生成新临时码并清空演示答卷。

现在编辑 `evaluations/voice-match/task.json`，改标题和题干，重启预览。例如保留 `listen` 中的 `reference` 与 `candidate`，要求听完参考音和所有候选。让 `pick` 问题允许平局，另加可选 `text` 备注。对照[原版题型](evaluations/ab/task.json)和[字段说明](docs/project-api.md)调整。没有参考音的实验要同时调整必听角色和题单。分步题的公开评分规则和私有逐题提示按[项目接口](docs/project-api.md)约定处理。先做初判再揭示私有提示时，请检查第一步的界面和接口响应。

**一份普通项目 PR 只新增或修改一个已获授权项目的文件。** 标准题只要 `task.json`。自定义题型另加 `page.html`、`page.js`、`style.css`，按[自定义作答区接口](docs/custom-page.md)把选择交给工作台保存。使用普通文件，保留非可执行权限。删除、重命名、跨项目修改、共享代码或新接口需要另行协调。

也可以把下面的任务交给你的 Codex。

> 先阅读 AGENTS.md 和 CONTRIBUTING.md，只在 evaluations/voice-match 下开发。请实现有参考音的多候选盲听，允许平局和文字备注。使用合成音验证必听限制、刷新续答和导出的匿名音轨映射。列出需要我确认的实验规则。不要接触私有数据或正式服务。

## 4. 用你自己的题单验证

在仓库外准备私有交付目录，下文用 `INBOX` 表示。把本次材料放入它的下级目录 `v1/`，里面有 `manifest.jsonl` 和 `audio/`。**第一次操作先看[一题三音轨示例](docs/publishing.md)**，可以直接生成合成音跑通预览，再准备获授权的材料。

预览会执行开发分支的代码。读取真实数据前，在单人使用的可信开发机上核对项目代码、页面脚本和依赖，确认安全并有权使用材料。无法确认时只用合成音。下例假设材料已放入交付目录。若仍在本机设计页面，预览时也可指向一份单独的、已获准在本机使用的副本。共享节点上其他用户有可能看到命令行展开的路径，请在本机完成预览。

```bash
read -r -p '请输入包含 v1 的目录绝对路径 ' INBOX
python run.py --dev --project voice-match --data "$INBOX/v1"
```

本地预览不会发布项目。自动测试无法判断评分的含义。请在预览时试听并核对题量、参考音与候选、评分方向、平局和匿名音轨对应关系。测试提交和导出时用合成数据。退出前分别检查以下情况。

- **标注者**能听完后作答，缺项时有提示。能保存、刷新、继续作答、提交。用两个窗口测试保存冲突。
- **开发者**能在「统计与导出」用同一行的 `track_map` 还原选择。调换候选顺序后仍对应正确音频。
- **试听者**能播放和切题，不能保存、提交或导出。
- 桌面、手机宽度、键盘操作、长文本和失败重试都试一次。自动浏览器测试只覆盖内置样例。

## 5. 推送代码，创建草稿 PR

确认提交内容只有你的页面。检查完整差异后再执行提交和推送。

```bash
python -m unittest discover -v
python scripts/browser_test.py
git add -- evaluations/voice-match
git diff --cached --check
git diff --cached
python scripts/check_public.py
```

```bash
git commit -m "Add voice-match listening evaluation"
git push -u origin feat/voice-match
```

在 GitHub 选择原仓库 `main` 作为目标，你的 Fork 中的 `feat/voice-match` 作为来源。按 [PR 模板](.github/pull_request_template.md)写清项目 ID、评分规则、导出含义和合成样例测试结果。选择 **Create draft pull request**，记下原仓库的 PR 编号，例如 `#123`。草稿方便你继续准备材料，节点会等你标记完成后再审查。

## 6. 把材料交给维护者，确认发布顺序

给维护 Agent 发送下面的消息，按[完整例子](docs/publishing.md)补全信息。仅通过站长指定的私有渠道发送。题单与音频放在部署节点实际可读的专用目录，题单里的音轨使用相对路径。另一个节点上同名的本地目录不会自动共享。

> 项目 `voice-match`，草稿 PR #123，本轮实验版本 `v1`，题量 ____。私有交付目录 ____，题单位于目录内的 `manifest.jsonl`。音频授权和人员范围 ____。首中末题已试做，验收重点 ____。请在目标节点核验可读性和版本，安排与 PR 同时发布，告知何时可转为 Ready for review。

| 情况 | 应当怎么做 |
| --- | --- |
| 希望合并后第一次部署就有录音 | 推荐保留草稿，等维护者确认发布窗口、私有副本和完整配置已准备好再点 **Ready for review** |
| 只需要先合并页面 | 告知维护者。没有绑定本身不影响代码审查和 CI。上线后缺少绑定的页面不会进入大厅 |
| 已经合并，才交材料 | 请维护者安排下一次主线版本。只改待发布配置、重启或刷新网页无法更新当前版本 |
| 已上线项目要换题单 | 先核对旧答卷的导出与归档计划，使用新的版本号和独立目录，保留旧批次 |

## 7. 查看进度与验收

1. `workbench-ci` 是 GitHub 用合成数据执行的自动测试。首次 Fork 的 CI 可能需要维护者确认。打开失败步骤了解原因。
2. `workbench-review` 是主线工作流核验后的审查结果。授权的单项目页面由节点调用 Codex。修复后向同一分支推送。主线有更新时合入最新主线并复测。审查规则见[审核指南](docs/automation.md)。
3. 符合自动合并条件的项目由节点合并。主线 CI 通过后，部署程序再检查、演练、备份和切换。审核和部署分别约每十分钟检查一次，完整流程可能需要多轮。
4. 使用获准的站点账号访问正式站 `/#project=voice-match`，核对标题、题量、首中末音频、必听提示和权限。正式站不要写入测试答卷。若许可覆盖校外，先从校外实测 HTTPS，再分发链接。访问码另行私发。

**关于私有自助登记**　[候选版流程说明](https://github.com/realogisosetsuna/listening-workbench/blob/26f4252cd43510b3706dadf280ecc6b2d007d801/CONTRIBUTING.md)介绍如何将 PR 和私有材料直接配对。此功能尚未纳入本版主线。请勿使用候选分支处理真实材料。
