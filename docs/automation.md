# 从 PR 到可部署版本

公开仓库允许外部同学通过 fork 提交 PR。GitHub 协作权限、网站访问码、服务器登录权限彼此独立。项目作者无需进入生产机器。请勿把实际音频、访问码、答案、私人路径或人员信息放入 PR、运行日志和审查意见。自动审查需要将补丁和公开接口说明交给模型，审查结果会出现在公开的 Actions 页面。

普通 PR 的 CI 使用 `pull_request`。高权限审查工作流只接受仓库所有者在受保护的 `main` 发起的 `workflow_dispatch`，由节点程序自动派发或维护者手动触发。保留 GitHub 对公开仓库 [pull_request_target 的默认限制](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)。未获授权的 PR 保持待审。

## 提交者会看到什么

| 检查 | 工作内容 | 失败或等待时如何处理 |
| --- | --- | --- |
| `workbench-ci` | [GitHub 托管的临时 Linux 环境](../.github/workflows/ci.yml)运行公开文件检查、JS 语法检查、单元和浏览器测试 | 打开失败步骤，复现并推送修复。首次 fork 运行可能需要维护者允许 |
| `workbench-review` | [主分支审核流程](../.github/workflows/review.yml)将审查结论写到本次 PR 提交 | 打开状态详情看审查摘要。等待授权时联系项目维护者。新提交或更新主分支后需要重新审查 |

同一个 `evaluations/<slug>/` 内仅新增或修改普通的 `task.json`、`page.html`、`page.js`、`style.css` 文件，进行一轮技术审查。跨项目、改动公共模块、删除文件、重命名、可执行位变化、链接及工作流修改，进入两轮独立审查。模型分别检查实验正确性和权限、并发、兼容性、回滚风险。第二轮看不到第一轮结论。

`pass` 必须没有阻塞项，`changes` 需要技术修复或补充证据，`policy` 需要实验负责人决定数据授权、实验规则或不可逆操作。修复后推送到同一分支。对超过 160,000 字节的补丁、二进制文件和没有同步最新主分支的改动，先拆小 PR、移除二进制或同步分支。仅有一条 Codex 评论或没有发现问题的通知无法满足此检查。

## 维护者首次配置

1. 将默认分支设置为 `main`。启用经典分支保护，要求通过 PR、分支与主线同步、对管理员同样生效、禁用强推和删除。加入必需的 `workbench-ci` 和 `workbench-review`，可用时为两个状态指定 GitHub Actions 应用为来源。设置核准人数时，注意 GitHub 的人工批准与本仓库的审查状态是两个独立条件。
2. 在 Actions 设置中限制默认令牌权限，外部协作者走 fork。不给不受信任的作者仓库写权限。即使指定了状态来源，其他具备写权限的工作流也能使用同一个 GitHub Actions 身份。不要在生产服务器安装用于执行 PR 的自托管 runner。
3. 选择下面的一种审查方式。关闭付费自动触发且没有配置本地审核时，外部 PR 会等待授权。不应把审核超时、取消、漏报、旧提交报告或跳过当成通过。
4. 先用一个只包含示例页面的 PR 核验分支保护、审查轮数、测试和合并资格。再分批授权同学。自动部署由运营侧独立拉取已合并的主分支版本，仓库 Actions 无生产机 SSH 密钥。实际出现在任务大厅还需要服务器完成[私有数据绑定](project-api.md)。

## 方案 A · 受信任节点按需运行本地 Codex

适合已经登录 Codex CLI 的维护者。使用单独的受信目录安装 [ops/review.py](../ops/review.py) 与同级仓库结构下的 [audit/](../audit/)，保留 `ops/` 和 `audit/` 两个相邻目录。使用 Python 3.11+、Git、已认证的 GitHub CLI 及支持脚本所用选项的 Codex CLI。此流程使用本地账号的额度。运行身份须能读取 PR 和分支保护、以仓库所有者身份触发主分支的工作流。自动合并还需要合并 PR 的权限。审查副本只在独立核验更新后更换，不跟随网站自动发布。

在仓库外创建权限为 0600 的审查配置。示例中的账号和目录仅作占位。通过 `gh api users/<login> --jq .id` 确认对方的 GitHub 数字 ID，再授权对应的项目目录。

```json
{
  "repo": "OWNER/listening-workbench",
  "authors": {
    "123456": ["my-listening"],
    "654321": ["*"]
  },
  "state": "/srv/workbench-private/review-state",
  "auto_merge": false
}
```

`authors` 为空时不消耗模型额度。普通同学只授予具体 slug。`["*"]` 可审查该作者的所有项目和核心代码，只授予团队认定的维护者。审核程序以 PR 创建者的数字 ID 识别授权，不可据此证明每次提交的作者身份。合作者应保护自己的开发分支。状态目录使用独立绝对路径，归运行账号所有且权限 0700。

从受信任副本运行以下命令。可由 systemd 用户定时器调用，每次调用最多处理一个 PR 或检查一次合并资格。服务需要能找到 `git`、`gh` 和 `codex`，双审时建议给单次执行预留至少 25 分钟。

```bash
python3 -I ops/review.py --config "$REVIEW_CONFIG"
```

程序只拉取远程 Git 对象，从中提取差异和主分支接口文档。每轮在空临时目录独立运行只读、无 shell、无应用连接、无记忆、无子 Agent 和无 Web 搜索的 Codex。审批规则和[输出格式](../audit/review.schema.json)来自受信任安装目录。脚本在调用前后核对当前 PR，再由主分支检查一次作用范围、当前提交对和报告格式。工作流 `local` 模式信任仓库所有者提交的审查证明，无法单凭两份 JSON 证明模型确实独立运行。请通过受信任的本地程序生成报告。

开放 PR 列表仅用于分页发现任务。翻页时其他 PR 关闭导致的遗漏由下次轮询补查。授权和合并资格只依据目标 PR 的实时信息、授权表与独立报告。每个 PR、base 和 head 组合在独立状态目录中记录一次。失败时不自动重复付费。排除原因后可将对应状态文件移至私有归档位置，再对同一版本执行一次。更新项目授权后也按此方式重试先前标为 `outside-grant` 的版本。

默认关闭合并。仅在显式设置 `auto_merge` 为 JSON 布尔值 `true` 后，已批准的单项目普通文件改动才会进入等待队列。下一次调用重新检查作者授权、PR 版本、主分支保护、两个 GitHub 状态的工作流来源和运行标题中的 PR 编号及完整提交对。只有全部匹配才请求锁定 head 的 squash 合并。超过 24 小时自动停止等待。节点不推测重跑的先后顺序。同一 PR 和提交上的 CI 尝试需全部成功。存在失败、取消、无法识别的检查或超过 100 条检查时不会自动合并。请修复问题后推送新提交，或由维护者核对完整历史。跨项目和核心改动即使双审通过，本地程序也不会自动合并。

### 同一提交被多个 PR 使用时

GitHub 的状态按提交 SHA 共享，不能用它表示某个人获得项目权限。本实例仅仓库所有者有写入权限，所有其他贡献者通过 fork 提交；需要直接推送分支的团队应在授予其他写权限之前暂停自动合并，另行配置可信合并权限。GitHub 上仅显示绿色状态不能作为合并依据。

GitHub 按提交共享状态，绿色图标可能同时出现在其他 PR 中。节点逐份检查 PR 编号、授权、项目、完整 base 和 head、本地报告和两项远端工作流。别人的草稿不能代替或取消本人的授权。不要向外部作者授予仓库写权限。只有仓库所有者和受其控制的合并程序可以执行合并。

若同一提交进入多个获准的 PR，最新审核状态可能指向另一份 PR，节点会保留待处理状态。检查 GitHub 上实际的运行标题、分支保护和合并资格。存在歧义时将自己的分支更新到新版本再审。审核派发中断时先核实 GitHub 上是否已有对应运行，避免重复派发。同一个 PR 关闭后重开且作者、授权、提交对均不变时，24 小时内的待合并记录可继续使用。

托管模式或核心改动均由维护者或受托 Agent 在 GitHub 核对 PR 编号、完整提交对、工作流来源、所需审查轮数和检查结果后合并。若 PR 修改 CI、测试脚本或审计规则，还要在隔离环境对照可信基线检查实际测试覆盖，禁止凭绿色图标放行。不要在生产机器运行这一类候选代码。首次迁移时旧版运行标题没有 PR 编号，请核对节点的本地记录、实际 GitHub PR 和两个完整提交号。部署后同步更新受信任安装目录中的审核程序。

## 方案 B · GitHub 托管 Codex 审查

若使用本地定时器，请让 `CODEX_REVIEW_ENABLED` 保持关闭，避免重复审查。若选择托管方式，先建立仅允许受保护 `main` 分支的 GitHub Environment `codex-review`，在环境内配置 `OPENAI_API_KEY`，再把仓库变量 `CODEX_REVIEW_ENABLED` 设为 `true`。只有仓库所有者发起的指定提交审查可以调用此模式，使用 API 计费。

托管方式需要仓库所有者明确授权本次 PR 的提交对。例如在仓库的受信任副本中执行下列命令，将 12 替换为目标 PR 编号。

```bash
pr=12
base=$(gh api "repos/{owner}/{repo}/pulls/$pr" --jq .base.sha)
head=$(gh api "repos/{owner}/{repo}/pulls/$pr" --jq .head.sha)
gh workflow run review.yml --ref main -f mode=codex -f pr="$pr" -f base="$base" -f head="$head"
```

[官方 Codex Action](https://learn.chatgpt.com/docs/github-action) 在独立的 GitHub 托管任务中处理补丁文本，使用只读权限、禁用命令工具的受信任配置和 `drop-sudo`。最后由无模型密钥的任务验证报告、核实当前 PR 并写入状态。此模式负责出具审核状态，合并仍由分支保护及维护者的合并操作控制。

## 调整规范与排查

- 演练本地策略可运行 `python3 -m unittest test_audit test_review -v`。测试使用合成 Git 提交及模拟 API，不触发真实合并和付费请求。
- 审查重点见 [reviewer.md](../audit/reviewer.md)，程序规则见 [gate.py](../audit/gate.py)。评测类型发生变化时补充可复现测试。请勿把有权限的任务改成检出候选分支、安装其依赖或执行它的脚本。
- 维护者可对照 [GitHub 分支保护说明](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches) 和 [GitHub Actions 安全指南](https://docs.github.com/en/actions/reference/security/secure-use) 核实仓库设置。复杂变更保留独立技术复核，数据授权和实验规则由对应负责人决定。
