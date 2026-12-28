# 协作者手册 · 把你的听测页面发布到工作台

> **这份手册适用于已开通自助发布的工作台。** 正式站从校园网或学校 VPN 访问，旧公网域名已停用。原仓库用于协作开发。请向站长私下领取站点入口、服务账号名和统一交付根目录。

假设你有一批录音，想请志愿者听一段参考音，从两个候选中选出更接近参考的一段。下面用项目名 `voice-match` 走一遍从开发到发布的流程。请把示例名、PR 编号和版本换成自己的。

**推荐流程**　一次开通项目或前缀 → Fork 后开发 → 用合成音和私有题单分别试做 → 提草稿 PR → 在私有目录登记数据 → 转为可审查 → 系统审查、合并和发布 → 登录正式站验收。

项目开通自助发布后，每次投稿由你直接把数据位置登记给部署节点。站长无需逐次转发地址、复制文件或重启服务。**GitHub 仓库和 PR 都是公开的。** 任何时候都不要把实际路径、录音、答案、模型对应表、个人信息、答卷、申请文件或访问码贴到 PR、提交记录、附件、截图和日志中。

## 1. 先看网站怎样找到你的项目

| 位置 | 谁维护 | 在本例中做什么 |
| --- | --- | --- |
| [evaluations/](evaluations/) | 你 | `voice-match/task.json` 定义标题、必听音轨、问题和提交字段。可选自定义作答区 |
| [static/](static/)、[server.py](server.py)、[core/](core/) | 平台 | 公用前端负责登录、播放、草稿和切题。Python 服务检查权限、读取题单、保存答卷并导出 |
| 仓库外的私有交付目录 | 你 | 保存 `manifest.jsonl`、WAV 和对应本次 PR 的申请文件，支持 node2 只读访问 |
| [audit/](audit/)、[ops/](ops/) 和 GitHub Actions | 站点维护者 | 按作者和项目审核，核对申请、复制发布数据、部署及回退 |

目录名 `voice-match` 就是项目 ID，也称 `slug`。它同时出现在页面目录、私有申请和网址 `/#project=voice-match` 中。项目 ID 最长 80 个字符，首字符为小写英文字母或数字，之后还可用短横线和下划线。你可以直接复用工作台的后端、数据库和站点入口。

### 首次开通时，私下发给站长或受托维护者

> 我的 GitHub 用户名是 ______，申请维护项目 `voice-match`。我在 node2 或共享存储使用的账号是 ______，我会按站点约定在自己账号下准备项目专用交付目录。如需持续发布多个同受众的实验，申请以该名称作为授权前缀。录音获准用于 ______，允许的标注者、试听者和结果查看者分别是 ______，使用期限为 ______。请帮我开通按项目审核和私有自助发布，并告知正式站入口。

默认交付目录按 `交付根目录/服务器用户名/listening-inbox/项目名` 约定。向维护者确认站点统一的交付根目录和服务账号，按[目录权限示例](docs/publishing.md#让服务账号读取材料)建好自己的目录，只需通知对方已准备好。首次开通也不用把真实地址发给站长。若使用约定外的独立挂载，请提前私下协调。维护者核对 GitHub 数字 ID、服务器文件所有者、目录和参与者权限。首次自助授权只开通新项目。你可以一边等待开通，一边完成本地开发。使用你自己的系统账号，不需要站长的工作区、登录凭据或原仓库写权限。更换作者、交付目录或开放范围时需要重新确认。GitHub 授权与网站访问码分别管理，能提 PR 并不自动获得查看答卷的权限。

### 单独项目和一组项目怎样选

| 授权方式 | 你可以独立做什么 |
| --- | --- |
| 只开通 `voice-match` | 维护这一个项目，按需从 `v1` 更新到 `v2`，每版一个新 PR |
| 站长给 `voice-match` 开通 `--family` | 可用根项目，也可以直接投稿 `voice-match-ab`、`voice-match-score` 等。各项目有自己的目录、版本、链接和答卷。根项目可以先不发布 |

子项目名必须是根名加一个短横线，再加符合项目 ID 规则的后缀。全名不超过 80 字符，不能占用已有或保留项目。每组上限 20 个，含根项目、暂停项目和已开通但未上线的项目。首次送审时节点核对归属和名称，并在调用模型前登记具体授权。**每个子项目单独提 PR，沿用相同的私有收件箱、文件所有者、受众和角色。** 如果本次录音允许的听众不同，请先申请独立授权。

例如为 `voice-match-ab` 首次发布，以下所有页面目录、分支、`--project` 和网址中的项目名都换成 `voice-match-ab`。登记时第一项仍是 `…/listening-inbox/voice-match`，第二项可以填 `…/listening-inbox/voice-match/ab/v1` 对应的完整绝对路径。另一个项目可用 `score/v1`。无需向站长报送子目录。

## 2. 从最新主线创建开发分支

在站长提供的原仓库页面点击 **Fork**，得到自己账号下的副本。将下方 `YOUR-GITHUB-LOGIN` 换成自己的用户名。已有本地副本时用 `git remote -v` 核对地址，跳过已完成的克隆和远程配置。

```bash
git clone https://github.com/YOUR-GITHUB-LOGIN/listening-workbench.git
cd listening-workbench
# 在原仓库页面用 Code → HTTPS 复制克隆地址，注意与自己的 Fork 区分
read -r -p '原仓库 HTTPS 克隆地址 ' UPSTREAM
git remote add upstream "$UPSTREAM"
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

现在编辑 `evaluations/voice-match/task.json`，改标题和题干，重启预览。例如保留 `listen` 中的 `reference` 与 `candidate`，要求听完参考音和所有候选。让 `pick` 问题允许平局，另加可选 `text` 备注。对照[原版题型](evaluations/ab/task.json)和[字段说明](docs/project-api.md)调整。没有参考音的实验要同时调整必听角色和题单。自助发布时请把步骤写在公开的 `task.json`，若提示要保密，用[延迟揭示的占位符](docs/project-api.md#逐题保密提示)填写私下的描述。需要改变逐题评分规则、选项或必听条件时，请提前协调手工核验。

**一份自助 PR 只新增或修改一个已获授权项目的文件。** 标准题只要 `task.json`。自定义题型另加 `page.html`、`page.js`、`style.css`，按[自定义作答区接口](docs/custom-page.md)把选择交给工作台保存。使用普通文件，保留非可执行权限。仓库会拒绝混合提交，即使是同时改 README、测试、另一个授权项目或由站长投稿。删除、重命名、可执行文件、软链接和其他文件也不符合评测 PR 规则。平台改动请独立协调，复测证据写在 PR 正文。同步最新主线后，公开文本补丁须不超过 160,000 字节，不含二进制。

也可以把下面的任务交给你的 Codex。

> 先阅读 AGENTS.md 和 CONTRIBUTING.md，只在 evaluations/voice-match 下开发。请实现有参考音的多候选盲听，允许平局和文字备注。使用合成音验证必听限制、刷新续答和导出的匿名音轨映射。列出需要我确认的实验规则。不要接触私有数据或正式服务。

## 4. 用你自己的题单验证

在仓库外准备私有交付目录，下文用 `INBOX` 表示。把本次材料放入它的下级目录 `v1/`，里面有 `manifest.jsonl` 和 `audio/`。**清单与按路径去重的 WAV 合计最多 1 GiB**，重复引用音频按次累计最多 4 GiB，每条 WAV 最多 64 MiB。[完整限制](docs/publishing.md#自助发布的材料限制)适用于每次申请。**第一次操作先看[一题三音轨示例](docs/publishing.md)**，可以直接生成合成音跑通预览，再准备获授权的材料。

预览会执行开发分支的代码。读取真实数据前，在单人使用的可信开发机上核对项目代码、页面脚本和依赖，确认安全并有权使用材料。无法确认时只用合成音。下例假设材料已放入交付目录。若仍在本机设计页面，预览时也可指向一份单独的、已获准在本机使用的副本。共享节点上其他用户有可能看到命令行展开的路径，请在本机完成预览。

```bash
read -r -p '请输入包含 v1 的目录绝对路径 ' INBOX
python run.py --dev --project voice-match --data "$INBOX/v1"
```

预览与登记是两步。登记工具无法判断评分的含义。请在预览时试听并核对题量、参考音与候选、评分方向、平局和匿名音轨对应关系。测试提交和导出时用合成数据。退出前分别检查以下情况。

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

## 6. 私下登记数据，再转为可审查

这是**填写数据地址**的步骤。请用交付目录所有者的账号在 Linux（glibc 2.28+）上操作。交付位置须支持 POSIX ACL 和安全重命名。请按[目录与复制示例](docs/publishing.md#让服务账号读取材料)设置项目目录的访问和默认 ACL，仅允许指定服务账号读取，普通组读不可用。交付目录的每级父目录必须归你、指定的服务账号或 root 所有，组和其他人不可写，只有 root 拥有且设了 sticky bit 的父目录允许例外。

### 首次安装独立登记工具

在能读写交付目录的机器上，使用自己的账号和新开的可信终端。**登记工具、投稿分支和交付目录分开放。** 不要激活投稿分支的虚拟环境，也不要用它的脚本或依赖读取私有材料。下面从原仓库的 `main` 单独克隆工具，创建专用虚拟环境，只安装主线固定的服务端依赖。无需安装浏览器。

```bash
TOOLS="$HOME/.local/share/listening-submit"
(
  set -eu
  umask 077
  cd "$HOME"
  test ! -e "$TOOLS"
  read -r -p '已核实的原仓库 HTTPS 克隆地址 ' UPSTREAM
  git clone --branch main --single-branch "$UPSTREAM" "$TOOLS"
  cd "$TOOLS"
  python3 -I -m venv .venv
  .venv/bin/python -I -m pip install -r requirements/base.txt
)
```

安装失败先排查，已有同名目录时请核对来源。工具目录只跟随可信主线，勿在其中切换到投稿分支。更换安装位置后，请同步修改下文的 `TOOLS`。协议或工具更新时，核对独立目录的 `origin` 确实是原仓库、当前分支是 `main` 且无本地改动，再在该目录执行 `git pull --ff-only origin main`，并用专用虚拟环境重新安装 `requirements/base.txt`。

### 每次登记

1. 进入**投稿分支的仓库根目录**，让工具读取本次提交。开发机不能访问交付目录时，在 node2 或共享挂载机器上另行检出已推送的分支。例如首次执行 `git clone --branch feat/voice-match https://github.com/YOUR-GITHUB-LOGIN/listening-workbench.git`，再 `cd listening-workbench`。以后每次推送后同步这份副本。登记时无需安装投稿分支依赖。
2. 在新终端重新设置 `TOOLS` 和 `SERVICE_USER`。服务账号名必须由站长通过可信渠道私下提供，工具用它独立核对目录和文件的授权对象，不能根据现有 ACL 推测账号。核对 `git rev-parse HEAD` 与 PR 最后一次提交一致。
3. **首次发布**用下方命令，不加 `--replace-version`。**项目已经上线**时请改用下方换版命令。

```bash
TOOLS="$HOME/.local/share/listening-submit"
read -r -p '站长私下提供的服务账号名 ' SERVICE_USER
git rev-parse HEAD
"$TOOLS/.venv/bin/python" -IB "$TOOLS/scripts/submit_project.py" --service-user "$SERVICE_USER" --project voice-match --pr 123 --version v1
```

- 按终端提示依次输入两个**绝对路径**。第一项是事先登记的交付目录，第二项是包含本次 `manifest.jsonl` 的下级目录，例如第一项路径后加 `/v1`。输入时屏幕不会显示路径，请写完整路径，不能用 `~` 或变量名。GitHub 中不填写地址。给可信自动化脚本使用的双行私有管道见[登记示例](docs/publishing.md#4-为一次-pr-登记并检查结果)。
- 独立工具离线核对本地提交与材料，写入私有文件 `PR-123-<完整提交号>.json`。它将相对目录、题数和内容摘要与 PR 编号、项目及本次提交对应起来。数据文件留在交付目录，节点稍后自行读取。**请不要把生成的 JSON 贴进 PR。**
- 确认登记成功、文件可读、材料允许按约定范围开放，再返回 PR，勾选自助发布声明，点击 **Ready for review**。勾选框只帮助沟通，授权和数据以私有登记为准。

### 现有项目从 v1 换到 v2

1. **先处理旧答卷。** 在登记新版前，与实验负责人确认切换时间和旧答卷安排。有权限时先导出旧版，或与有权限的接收人确认如何完成旧版归档。旧答卷会保留，但正式站只展示和导出当前版。换版参数不会自动替你导出。
2. 用新分支、新 PR、未使用过的版本号和新子目录 `v2/`。如果只更新材料，可以在 `task.json` 标题或描述中注明可公开的批次或更新日期。没有页面变更时请与维护者协调。
3. 假设这次是 PR #124，正式站该项目正在运行 `v1`，在投稿仓库根目录按上节核对提交号后，用下面的命令登记，再按提示输入原交付目录和新的 `v2` 目录。

```bash
TOOLS="$HOME/.local/share/listening-submit"
read -r -p '站长私下提供的服务账号名 ' SERVICE_USER
"$TOOLS/.venv/bin/python" -IB "$TOOLS/scripts/submit_project.py" --service-user "$SERVICE_USER" --project voice-match --pr 124 --version v2 --replace-version v1
```

`--version` 是新版本，`--replace-version` 是你确认要替换的**正式站当前项目版本**，与 Git 提交号、PR 编号无关。当前版本不确定时先向维护者核实。版本不匹配时，系统会阻止替换。若有人先发布了别的版本，请重新核对当前版和旧答卷安排。

### 审查期间又修改了页面

收到修改意见后，向同一个分支提交修复。若主线上有新提交，先在项目分支运行 `git fetch upstream` 和 `git merge upstream/main`，解决冲突、复测并推送。**每次推送改变了提交号，都要重新运行第 6 节的登记命令**，沿用原 PR 编号。若题单还没准备好，保留草稿即可。

### 草稿显示 Action required 怎么办

首次从个人 Fork 发起 PR 时，GitHub 有时会先显示 `Action required` 或 `Awaiting approval`。草稿阶段节点会跳过自动审核。无需关闭 PR 或反复点 Re-run。确认分支跟上 `main`、登记文件对应最新提交后，点 **Ready for review**。两份审查通过后节点才会核对并批准测试。若最新提交在双审通过后的后续轮询仍未获批准，把 PR 链接和 Actions 运行链接发给维护者，不要发数据路径或访问码。

同时开发多个项目时，每个 PR 用一个独立来源分支。建议先让一份进入审查，其他保持草稿。等前一份上线后，切到下一份分支，确保工作区干净，再执行以下命令。这里 `upstream` 指原仓库，`origin` 指自己的 Fork。

```bash
git fetch upstream
git merge upstream/main
# 如有冲突，先解决并完成合并。复测通过后再推送。
git push origin HEAD
git rev-parse HEAD
```

提交号变了就按上面的“每次登记”重新运行命令，沿用该 PR 的编号、项目和首次发布版本。材料没有变化时可以复用原目录。新提交登记成功后再转为可审查。先前提交上的黄色提示不能代表新提交的状态。

## 7. 确认审查、发布和正式访问

| 看到的进度 | 系统正在做什么 | 你需要做什么 |
| --- | --- | --- |
| PR 的 `workbench-ci` | GitHub 用合成材料运行测试 | 本人公开 Fork 首次显示 Awaiting approval 时，等节点完成双审并核对唯一的测试运行。失败时打开日志，身份或版本有疑问时见[审批条件](docs/automation.md#首次-fork-为什么显示-awaiting-approval) |
| `workbench-review` 等待中 | 节点核对授权，调用 Codex 独立审查两次。双审通过后仍暂时显示 `pending`，等待私有数据 | 如果审查失败，打开详情看修改意见。若仍在等待，查看下方数据状态 |
| `workbench-data` | 节点复核当前 PR、自助授权和私有申请，核验并复制清单与音频。公开状态只含通用结论和核验标识，不含私有路径 | 保留材料和读取权限，检查 PR 编号和提交号。见[排查清单](docs/publishing.md) |
| `workbench-data` 通过，`workbench-review` 随后通过 | 节点向主线工作流重新提交双审报告和数据就绪状态。主线核对通过后，审核检查才转绿 | 等节点后续轮询复核并合并。无需重发申请或请求人工批准 |
| GitHub 显示 Merged | 节点将本次改动合成一次主线提交。主线测试通过后，部署服务在独立端口演练、备份并切换 | 等待部署后从正式入口验证项目 |
| 正式站能打开项目 | 已授权的参与者可使用相应功能 | 核对项目标题、题量、音频和访问范围，再分发链接 |

GitHub 分支保护要求 `workbench-ci` 和 `workbench-review`。所有评测 PR 都要核对数据凭证，自助项目必须通过私有数据检查，`workbench-data` 帮你判断等在哪一步。只认可本 PR 及当前主线、投稿提交对应的最新有效状态，失败或过期后不能凭旧的绿色状态合并。审查和部署各有定时器，通常在上一轮结束约十分钟后检查。流程可能跨越多轮。项目不会因为生成申请或收到绿色状态就立即公开。详情见[自动审查与合并](docs/automation.md)。

连接校园网或学校 VPN，首次正式登录前先按[安全入口验收](docs/publishing.md#6-校园网与学校-vpn-验收)确认站长提供的是证书有效的 HTTPS 入口。仅有明文源站时只做无凭据的连通性检查，勿输入正式口令、播放私有音频或提交答卷。验收通过后，在安全入口末尾加 `/#project=voice-match`。用获准的身份登录验证。访问码经私有渠道单独发放，自助发布不会自动发码。不要为测试写入正式答卷。旧公网域名已停用，无需申请新端口。

## 8. 常见问题

**数据应该在什么时候交？** 音频和清单可以在开发前备好。申请要等拿到原仓库 PR 编号、推送确定的分支提交后生成。在草稿阶段登记最省事。自助项目缺申请时会等，无法自动合并。在审核发起后的 24 小时内可以补交，下一轮会再检查，站长无需重启网站。请给测试和合并留足时间。

**写完申请后还要发地址吗？** 不用。登记成功只说明本机按当前提交写入了文件。节点会自己找文件、检查、复制私有材料。看 `workbench-data` 确认服务端是否通过。把音频放在另一台机器的同名路径、在 PR 评论补地址或直接改收件箱里的音频都不会更新正式站。

**提交后发现题单有误，怎样重试？** 原申请内容完全一致时可重复运行。单纯修复 ACL 后可等下轮复核。更改题单、音频、版本、目标子目录或替换声明时，请先把 PR 转回草稿，做对应的页面或批次说明修订，提交并推送，再为新的 HEAD 登记。已经冻结的数据不会随源目录改变。已经合并时走换版流程。

**双审通过却迟迟没合并？** 从本次审核开始计算 24 小时，超时或撤权后旧凭证失效。先看是否需要合入最新主线、修复失败测试或重交申请。请勿反复点重跑或请求手动合并。仍无法定位时私下发送 PR 编号、项目名、出现时间和脱敏状态，勿发送材料或口令。

**如何让两个实验同时保留？** 用两个项目名和两份 PR。更换同一个项目的版本会让大厅和在线统计切到新版。多个项目同时开发时，先上线的 PR 会改变主线，其他分支请同步最新主线并重新登记。

**例外情况**　若你只想交页面代码、缺少 node2 可读的私有目录、需要变更参与人群，或项目已经由维护者手工管理，请参照[发布示例](docs/publishing.md)第 5 节与维护者协调。维护者见[站点管理手册](docs/owner-guide.md)。
