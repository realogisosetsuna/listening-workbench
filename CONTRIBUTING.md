# 提交你的听测实验

**有自己的录音，想做完页面就发链接给志愿者？** 按[从本地题单到公网验收的完整示例](docs/publishing.md)操作。先和维护者约定未占用的项目名，提供 GitHub 用户名用于审查授权。你可以独立开发页面和准备数据，正式绑定由维护者或受托运维 Agent 完成。

目标是一个实验一个目录。网页、接口定义和合成样例可以公开。真实音频、身份、评价、标准答案、访问码和数据目录只留在私有环境。即使之后删掉文件，已推送的提交及公开 PR 仍可能包含内容，提交前请检查完整差异。

## 1. 从最新版 main 创建分支

一般贡献者先点击仓库右上角 **Fork**。将下面的 `YOUR-GITHUB-LOGIN` 换成自己的 GitHub 用户名。在已有同名仓库时，先核对远程地址。

```bash
git clone https://github.com/YOUR-GITHUB-LOGIN/listening-workbench.git
cd listening-workbench
git remote add upstream https://github.com/realogisosetsuna/listening-workbench.git
git fetch upstream
git switch -c feat/my-listening upstream/main
```

已有原仓库写权限的同事可以直接克隆 [原仓库](https://github.com/realogisosetsuna/listening-workbench)，从最新 `origin/main` 创建自己的分支。以下示例里的 `my-listening` 均可替换为新的项目名。

## 2. 复制样例并在自己的电脑上运行

推荐 Linux 或 WSL，使用 Python 3.11、Node.js 22、FFmpeg 和 SoX。以下命令从仓库根目录运行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m playwright install --with-deps chromium
cp -R evaluations/ab evaluations/my-listening
python run.py --dev --project my-listening
```

打开 [本地演示](http://127.0.0.1:5000/#project=my-listening)，填写一个固定代号，从终端选择对应角色的临时访问码。每次启动独立生成合成测试音和数据库。退出后测试答卷会丢弃，导出验证请在退出前完成。

| 需求 | 复制哪个目录 |
| --- | --- |
| 单段音频评分、单选、听写 | [single](evaluations/single) |
| 参考音和多个候选、允许平局 | [ab](evaluations/ab) |
| 逐段打分、整体排序 | [panel](evaluations/panel) |
| 先锁定初判，再看提示 | [staged](evaluations/staged) |
| 自定义交互和样式 | [custom](evaluations/custom) |

标准任务只需编辑 `task.json`。字段、步骤、逐题清单和导出格式见[项目接口](docs/project-api.md)。需要特殊控件时看[自定义作答区](docs/custom-page.md)。如果跨项目修改公共逻辑，请在 PR 中说明影响并补充回归测试。

也可以把以下任务交给自己的 Codex，按需修改实验描述。

> 请阅读 AGENTS.md 和 docs/project-api.md。只在 evaluations/my-listening 下实现一项有参考音的盲听比较。候选可变，允许平局和文字备注。请使用合成音频验证，检查交换顺序后选中的匿名音轨是否正确入库，列出我还需确认的实验规则。

## 3. 复测并提交

直接复制 `ab` 后，每道题需要一条参考音和至少两条候选。可复制[配套的三音轨题单](docs/publishing.md)，也可在去掉 `listen` 中的 `reference` 后使用纯候选题。

启动时追加 `--data "$MY_DATASET"` 可读取自己有权使用的私有目录。目录内准备 `manifest.jsonl` 及对应的 PCM WAV，目录应位于仓库外。实际数据只在可信本地环境验证。提交记录、PR 正文、截图、日志和 CI 都使用合成数据。

- 用标注者身份测试必听条件、缺项提示、保存草稿、刷新恢复、提交和重复打开。打开两个窗口模拟版本冲突。
- 多音频任务交换候选位置，使用开发者的「统计与导出」核对 JSON 中 `track_map` 和已提交回答。试听者应只能播放和切题。
- 在手机宽度、桌面和键盘操作下各试一次。自动浏览器测试覆盖内置样例，新增项目需要单独打开验证。

```bash
python -m unittest discover -v
python scripts/browser_test.py
git add -- evaluations/my-listening
git diff --cached --check
git diff --cached
python scripts/check_public.py
git commit -m "Add preference evaluation for my-listening"
git push -u origin feat/my-listening
```

在 GitHub 向原仓库的 `main` 创建 Pull Request，填写[PR 模板](.github/pull_request_template.md)，说明项目名、实验规则、复测结果和导出含义。审查后继续向原分支提交修复即可。若主分支更新，先在自己的分支中合入最新 `upstream/main`，原仓库分支使用 `origin/main`，再复测并推送。

## 4. 等待审核和发布

若希望代码和录音同时上线，先开草稿 PR，私下交付[数据和授权信息](docs/publishing.md)，等维护者安排好发布窗口再转为可审查。已授权的普通单项目 PR 有可能自动合并。修改其他项目、共享代码或文档需要另外安排审查。

[Codex 审核流程](docs/automation.md)会核对具体提交。外部贡献者的 PR 可能需要维护者启动审核。正式发布前，通过私有渠道让维护者确认数据使用授权、目录、版本和访问范围。合并代码后，只有服务器已绑定且验证通过的项目才能在任务大厅看到。用有权限的访问码测试 `/#project=my-listening`，再分发志愿者链接。详见[部署指南](docs/deployment.md)。
