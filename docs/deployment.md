# 从主分支发布与回退

仅供有服务器授权的维护者和运维 Agent。代码、运行数据和可信控制程序各自独立。公共仓库看不到真实的登录配置和路径。本实例从校园网或学校 VPN 访问。旧公网域名已停用，正式入口私下发放。

## 自助发布模式

已启用的实例日常使用[站长手册](owner-guide.md)和[协作者手册](../CONTRIBUTING.md)。相同的 GitHub 仓库和部署服务同时支持手工项目和自助项目。站点私有配置中 `deploy.json` 的 `publisher: true` 与 `review.json` 的 `publish` 必须同时启用。首次安装时先完成普通版本部署、审核程序安装和验证，再用站长工具初始化。升级现有站点时须在两个定时器暂停、没有在途任务的窗口，备份配置和独立控制程序，复核后安装完整的 `ops/*.py` 和 `audit/`。确认新旧手工项目一致后再恢复定时器。

- 自助登记端使用 Linux、glibc 2.28 或以上。协作者按[独立安装步骤](../CONTRIBUTING.md#首次安装独立登记工具)在投稿仓库外安装可信主线工具。交付位置要支持 POSIX ACL 和 `renameat2` 的 `RENAME_NOREPLACE`，详见[目录权限与复制](publishing.md#让服务账号读取材料)。
- 手工项目保留在 `runtime/projects.json` 中。启用自助后此文件必须存在，纯自助站点也应保留空对象。禁止把自助项目再写入其中。首次初始化会在 `deploy.json` 的 `legacy_roles` 记录当时凭据的角色，供旧手工快照使用。后续手工项目也在发布快照中冻结凭据 ID 与角色的对应关系。
- 新 SHA 发布时，[部署程序](../ops/deploy.py)会将手工配置、当前已启用的自助副本及本次有合并证据的版本合成完整快照。未变更的自助项目沿用上一版数据副本，暂停投稿不会移除已发布的项目。自助项目在涉及当前主线的上一批发布完成后才允许继续自动合并。每个变更项目核对主线合并提交、父提交、整棵代码树、作者与现行授权，再次校验数据指纹。缺少对应记录时停止切换，保留上一个版本。以 `state/bindings/<SHA>.json` 为准，不要手改历史快照。
- 真实数据保存在站点独占的版本副本中，普通协作者不可修改。自助项目支持通用和自定义作答区，私有题单不能改写评分规则，允许在已审公开范围内[逐题填入提示](project-api.md#逐题保密提示)。后续更换音频、题单、评分或交互时，请协作者先导出或确认旧答卷安排，再新建 PR 并按[换版步骤](../CONTRIBUTING.md#现有项目从-v1-换到-v2)登记。首次发布仅指定新版本，已有项目需同时指定当前生效版本，例如 `--version v2 --replace-version v1`。暂停投稿不会下架已上线项目。若已合并而尚未激活的版本被暂停，应先核实授权和代码，处理未完成发布，不能通过删除授权或跳过校验恢复。
- 以下手工步骤仅用于旧项目和手工模式。正常的自助 PR 无需人为暂停部署、手动编辑映射或重新启动。

## 给已有站点手工增加一个项目

手工投稿也需要工作台的 `legacy` 凭证及双审。`legacy` 仅证明允许提交页面代码，私有数据仍由维护者管理。协作者先按[从录音到正式链接](publishing.md)交付页面和私有题单。下面以已启用审核、自动合并和部署定时器的站点为例。新安装请先阅读下一节。

### 先认清三个版本

| 标识 | 由谁设定 | 什么时候变化 |
| --- | --- | --- |
| 主线提交 SHA | GitHub 合并产生 | 代码或文档发布，决定本次部署采用哪份绑定快照 |
| 项目 `version` | 维护者在私有映射中设定 | 题单、音频、任务定义或自定义作答区等改变指纹时换新。旧版回答留存，线上导出只查当前项目版本 |
| 凭据 `version` | 维护者在私有登录配置中设定 | 登录策略或凭据变更时递增，会使原会话失效，提前安排通知和保存 |

在 `deploy.json` 中确认 `state` 和 `runtime`。前者保存控制程序、发布版本和绑定快照，后者保存站点的数据库、凭据及待发布映射。**`runtime/projects.json` 是将要启用的全部手工项目集合。** 仅手工模式下，新 SHA 发布时文件缺失等价于空映射。旧项目即使代码仍在，也会从大厅消失。

[deploy.py](../ops/deploy.py) 将新 SHA 的映射复制到 `state/bindings/<SHA>.json`。[serve.py](../ops/serve.py) 通过 `WORKBENCH_BINDINGS` 加载对应快照。快照只保存映射，音频仍在 `root` 指向的目录。不要就地替换素材或手改历史快照。仅重启服务或对当前 SHA 再次使用 `--approve-core` 都不会刷新映射。

### 让页面和数据在同一次发布生效

1. **先准备。** 私下核实授权和题量，在服务器上准备独立、不可被投稿人继续改写的发布副本。用服务账号验证只读权限。在私有暂存目录准备合并后的完整映射，逐项对照当前快照、待发布配置和其他未发布变更。核对所有 `codes`、角色和试听开关。提前导出将切换的旧版本答卷。保留恢复用的原映射和旧数据。
2. **协调时机。** 能自动合并的 PR 可先保留为草稿。若必须同步上线，在转为可审查之前记录定时器原状态，暂时停止本实例的 `workbench-deploy.timer`，确认没有在途发布，也没有其他维护者手动发布。审核定时器和正式站可继续运行。单独停止定时器不会中断已经启动的发布服务。无需同步时也可先发布未绑定的代码，等后续新主线版本再启用项目。
3. **锁定目标。** 确认合并后的 `main` 包含所需页面，push CI 成功，目标提交与 `current` 不同。核对本次会带上的全部提交，包括其他项目。受控窗口内用同目录临时文件和原子替换写入完整的 `runtime/projects.json`，保留私有权限。不要把单项目示例覆盖到现有配置上。若主线已移动，先核实新的范围再继续。
4. **演练和切换。** 普通项目用已安装的 `workbench-deploy.service` 触发一次常规检查。程序会再次拉取最新主线、校验条件、冻结绑定、演练、备份并切换。含核心修改时要走下文的精确 SHA 审批流程。不要从 PR 目录运行发布程序。定时器和普通服务面向当时最新的 `main`，不会替某个 PR 预留版本。
5. **核验和收尾。** 对照实际 `/healthz` 中的 `release`、对应绑定快照、项目列表和三类角色，完成[校园网与 VPN 验收](publishing.md#6-校园网与学校-vpn-验收)。成功后恢复定时器原状。若取消或演练失败，先确认正式版本、恢复或纠正待发布映射，再恢复原调度。若切换失败产生 `paused`，按下文回退流程排查，切勿直接解除暂停。

**注意容易错过的时机。** 即使只合并文档，下一次符合条件的发布也会携带整份待发布映射。如果程序已经为新提交开始演练，先等本次结束，再检查实际生效的快照。若未包含新项目且该提交已上线，安排下一次新主线发布，避免覆盖已运行版本的配置。

### 演练覆盖范围

- 自动演练使用独立端口、正式数据库的临时副本和替换后的临时口令。它会读取真实数据。只对已受信任的主线代码演练。
- `--stage-only` 使用解析后代码目录的末级名称查找 `state/bindings/<目录名>.json`。匹配时快照优先，名为 `legacy` 时去掉绑定。验证待发布映射请使用已核验代码的独立目录，确认没有同名快照。最终仍以正式发布演练为准。
- 预检查验证各凭据实际可见项目的**并集**，抽取各项目首题首轨，检查旧任务和记录数量。它不会替你核对每个凭据预期能看什么，也不会逐题试填。逐角色验证请使用隔离环境，确认预期以外的凭据打不开项目、试听者只读、仅指定开发者可以导出。若只授予新项目，凭据的旧任务范围应显式设为 `regions: []`。
- 需要紧急撤销访问时，及时禁用或轮换相应凭据并更新凭据版本，检查影响范围和现有会话。随后更新完整映射并发布，不要单靠修改待发布映射撤权。

## 第一次安装

以下以 Linux 用户级 systemd 和已有正式数据库为例。新实例先准备独立的运行目录、凭据和数据库，禁止把本地演示端口直接开放到公网。

```bash
umask 077
S="$HOME/.local/share/listening-workbench"
mkdir -p "$S" "$S/ops" "$S/audit" "$S/releases" "$S/bindings" "$S/backups"
python3 -m venv "$S/venv"
"$S/venv/bin/python" -m pip install -r requirements/base.txt
cp ops/*.py "$S/ops/"
cp audit/*.py audit/*.md audit/*.json "$S/audit/"
mkdir -p "$HOME/.config/systemd/user"
cp ops/workbench*.service ops/workbench*.timer "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
```

控制程序只从已复核的版本复制。不要让定时器用候选版本覆盖它自身。使用已有服务的站点应保留原有监听地址、代理和服务名，单独核对启动命令。部署程序需要 Git、已授权的 GitHub CLI 和读取仓库及检查状态的权限。无需公网入站部署端口。

### 运行目录

正式环境私下准备 `credentials.json`，格式为对象，含随机生成的 `session_secret`、整数 `version`、数组 `codes`。每条凭据有独立 `id`、`role`、随机 `passcode` 和可用的旧项目 `regions` 数组。用 `secrets.token_urlsafe(32)` 独立生成密钥及访问码。无旧任务时 `regions` 设为空数组，`datasets.json` 写入 `{"datasets":[]}`。保护目录权限 0700、文件 0600。更改登录策略后递增凭据版本。

通过私有 `projects.json` 绑定数据集、版本与允许的凭据 ID，详见 [项目接口](project-api.md)。真实清单和文件均不放进版本库。在私有暂存目录准备新版本映射，按上文控制写入时机。若只改映射，也要配套发布新的主分支提交。激活时会按提交版本保存映射快照。紧急撤权应立即禁用对应凭据并更新其版本，不要等待发布。

### 节点部署配置

在 `$S/deploy.json` 中写入以下字段，所有路径换成机器上的绝对路径，预发布端口和正式端口必须不同。音频根目录按操作系统路径分隔符分隔，使用尽量小的范围。

```json
{
  "state": "/srv/listening",
  "runtime": "/srv/listening-data",
  "backup_dir": "/srv/listening/backups",
  "repo": "OWNER/listening-workbench",
  "python": "/srv/listening/venv/bin/python",
  "unit": "workbench.service",
  "listen": ["127.0.0.1:18080"],
  "port": 18080,
  "stage_port": 18090,
  "regions": [],
  "settings": {
    "WORKBENCH_FFMPEG": "/usr/bin/ffmpeg",
    "WORKBENCH_AUDIO_ROOTS": "/srv/speech",
    "WORKBENCH_FLAC_CACHE": "/srv/listening-data/flac",
    "WORKBENCH_YIELD_REPORT": "/srv/listening-data/reports"
  }
}
```

`state` 必须与安装目录 `$S` 一致。示例用 `/srv/listening` 作为占位。示例的监听地址仅允许本机，校内服务另需配置受控的内网入口，保留本机健康探测能力。不要改动运行正常的正式端口。仅配置实际需要的附加路径。已有旧任务可将 `regions` 设为需要验证的地区键。操作前确认备份目录容量足以容纳演练副本和独立备份。

已有站点在启用定时器前，先把已验证的可回退代码放到 `$S/releases/legacy`，由 `$S/current` 软链接指向它。旧代码需兼容 `create_app(runtime_dir=...)`，如有必要在独立测试机验证原环境。旧版启动适配提供健康检查和空项目列表。全新站点可用已核准的本仓库首版作为该基线，初次创建数据库时单独运行一次 `WORKBENCH_RUNTIME=/private/runtime python -c 'from server import create_app; create_app()'`，替换示例路径。保留既有实例时不要重新引导正式库。

### 启动前核对 Python 环境

正式服务、部署演练和定时器都依赖可执行的解释器。部署配置的 `python` 决定演练进程，systemd 的 `ExecStart` 决定常驻进程与后台任务。仅修好当前终端激活的虚拟环境还不够。私下核对三个单元的实际配置与独立目录。下面的命令不切换版本。

```bash
S="$HOME/.local/share/listening-workbench"
systemctl --user show workbench.service workbench-review.service workbench-deploy.service -p ExecStart
readlink -e "$S/venv/bin/python"
"$S/venv/bin/python" -I -c 'import flask, waitress, sqlite3, sys; print(sys.executable, sys.version)'
"$S/venv/bin/python" -I -m pip check
```

解释器链接失效而原服务仍在运行时，先保留旧进程。暂停自动调度并等在途任务结束，备份单元和配置，选用可长期保留的 Python 3.11 或 3.12 创建独立的新环境，在受信任主线安装固定依赖。保留备用环境和旧配置，核对 `deploy.json`、所有相关的 `ExecStart` 和脚本路径，单元变更后执行 `systemctl --user daemon-reload`。用新环境执行下方的 `--stage-only`，已有站点优先指定 `"$S/current"` 来验证现有数据和绑定。只有演练成功并确认回退路径可用后，才允许切换或重启。若有 `switch-from`，按下方的中断恢复流程处理。

## 发布

```bash
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --stage-only "$PWD"
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --approve-core "$(git rev-parse HEAD)"
# 首次安装在完成上述部署后启用常驻服务
systemctl --user enable --now workbench.service
```

第一步只在私有临时目录用 SQLite 在线备份、全新临时密钥及测试端口检查已复核的代码。核对三类角色、可见项目、旧任务音频、绑定及记录数量。不要对陌生代码运行此步骤。第二步仅在指定提交就是最新主分支且同一提交已通过 push CI 时允许部署。首次安装应确认重启后用户服务能启动，用户退出登录后两个定时器仍能工作。

准备[独立审核配置](automation.md#方案-a--受信任节点按需运行本地-codex)，确认受信安装包含 `ops/owner.py`、`ops/fork_ci.py`、`ops/export_version.py` 及其配套文件，核对服务环境下的 GitHub CLI、Codex 登录和 PATH。使用站长工具前确认 `review.json` 的 `auto_merge` 已设为布尔值 `true`，`state` 指向 `$S/review-state`，该目录归本站账号独占。按[首次配置步骤](owner-guide.md#维护者命令速查)初始化一次并检查 `list`。仅在当前实例初始化或维护已完成后恢复自动调度。

```bash
systemctl --user enable --now workbench-review.timer workbench-deploy.timer
systemctl --user list-timers 'workbench-*'
```

两个定时器分别在各自上一轮结束后约十分钟检查一次，并附加最多 15 秒随机延迟。仅自动发布受保护主分支中的普通项目文件和文档新增或修改。公共代码、依赖、工作流、删除、迁移等需要独立代码复核和按 SHA 提升。依赖及控制程序需单独更新。主分支上积累了核心改动时，后续项目也会等待这次提升。新任务在服务器完成授权绑定、独立演练和发布后才可访问。

### 判断新版本是否已经上线

| 证据 | 可以确认什么 |
| --- | --- |
| GitHub 显示 Merged | 页面已进入主线。部署仍需主线 push 测试、对应私有合并回执及独立演练 |
| `bindings/<SHA>.json` | 该版本准备使用的完整绑定。演练、切换或权限检查仍可能失败 |
| `current` 与 `/healthz` 的 `release` 一致 | 服务正在对应版本上应答。还需核对访问范围、是否遗留切换标记及项目实际可用性 |
| `activated/<SHA>.json` | 正式检查通过后写入的自助项目和绑定摘要。只有已记录成功激活的对应副本才从 8 GiB 待发布额度中移出，旧副本保留以便回退 |

服务启动会将发布快照与当前角色、允许凭据和试听开关取交集。以前允许但现已撤销的凭据不能因重启或回退恢复。角色不匹配的旧会话不能继续访问。切换前会复核旧版本可加载、候选权限仍与演练一致。正式启动后还会复核健康状态、权限和自助项目在数据库中的版本指纹。只有验证通过才会完成切换。

**如何判断某批数据已经上线。** 应用初始化时会写入数据库版本，健康检查可能在其后失败。单有版本行或 `current` 软链接不能证明发布成功。节点会核对健康检查后生成的激活记录和副本内容。若有未完成的 `switch-from` 标记，停止在该基线上接收或合并私有申请，部署服务先恢复上一个版本。每次接收前会按独立目录复核已激活材料，历史发布沿用同一份材料时本次盘点只读取一次。恢复备份时既要保留内容和只读权限，也要保留扩展属性及对应快照、审核记录和激活记录。

## 回退与检查

```bash
systemctl --user status workbench-deploy.timer
journalctl --user -u workbench-deploy.service -n 40
PORT=$("$S/venv/bin/python" -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$S/deploy.json")
curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/healthz"
readlink -e "$S/current"
readlink -e "$S/previous"
```

先根据现场选择一种处理方式。

- **演练失败，尚未切换。** 保留原站。只有本次刚创建、尚未激活且不是当前版本的绑定，会在演练失败时改名为 `<SHA>.failed-<随机串>`。核实数据、角色和版本后，下一轮可重新生成。已有快照不会被覆盖。演练中断且文件状态不明确时先查历史，不要移走原快照。
- **切换时发生异常。** 部署程序在切换前将旧版本记在 `switch-from`。捕获到健康或权限等检查失败后会尝试创建 `paused`，恢复旧链接、重启并确认旧版。确认成功才移除 `switch-from`。
- **切换中断电或进程被终止。** 下一次正常部署调用会先处理 `switch-from`，恢复原版本并核对健康结果，然后才检查是否暂停。仅执行 `--stage-only` 不会自动恢复。若不希望随即再次尝试新版本，请先暂停定时器并确认没有运行中的部署，在私有状态目录保留或创建 `paused` 后再触发一次部署服务。不要自行改写切换链接。若原版本无法启动，先恢复原环境和私有材料。
- **上线后发现功能问题。** 查明 `previous` 指向正确版本且备份可用，再执行下方显式回退。该操作会切换正式服务，勿将它当作日常巡检命令。

```bash
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --rollback
```

切换前通过 SQLite 在线备份保存答卷。检查健康端点失败会自动切回原代码并暂停自动发布。手动回退会先对上一版本及其绑定快照演练，也会暂停。启用自助后，每次启动和回退都沿用该版的材料目录和实验版本，访问范围取快照、当前授权和现有凭据的交集。手工项目按当前手工配置、自助项目按现行授权限制受众。只保留各方均允许且角色一致的凭据 ID，试听还需快照与现行授权均开启。已禁用凭据不可用。请维护者保留故障现场和暂停标记，先核对授权、快照和服务可用性，不得恢复已撤销的访问范围。维护者确认故障已排除、无在途切换、受审主线可以重新发布，且已核对健康状态和当前答卷后，才可清除 `$S/paused` 标记，恢复原有定时器。代码回退不覆盖正在收集的回答。仅允许向后兼容的数据变更自动上线。破坏性迁移需单独设计恢复和写入冻结方案。备份含私有答卷，定期检查容量与保留策略，切勿上传到 GitHub。

审查定时器的独立配置和权限见 [自动审查](automation.md)。
