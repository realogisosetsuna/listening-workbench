# 从主分支发布与回退

仅供有服务器授权的维护者和运维 Agent。代码、运行数据和可信控制程序各自独立。公共仓库看不到真实的登录配置和路径。

## 给已有站点增加一个项目

协作者先按[从录音到正式链接](publishing.md)交付页面和私有题单。下面以已启用审核、自动合并和部署定时器的站点为例。新安装请先阅读下一节。

### 先认清三个版本

| 标识 | 由谁设定 | 什么时候变化 |
| --- | --- | --- |
| 主线提交 SHA | GitHub 合并产生 | 代码或文档发布，决定本次部署采用哪份绑定快照 |
| 项目 `version` | 维护者在私有映射中设定 | 题单、音频、任务定义或自定义作答区等改变指纹时换新。旧版回答留存，线上导出只查当前项目版本 |
| 凭据 `version` | 维护者在私有登录配置中设定 | 登录策略或凭据变更时递增，会使原会话失效，提前安排通知和保存 |

在 `deploy.json` 中确认 `state` 和 `runtime`。前者保存控制程序、发布版本和绑定快照，后者保存站点的数据库、凭据及待发布映射。**`runtime/projects.json` 是将要启用的完整项目集合。** 新 SHA 发布时文件缺失等价于空映射。旧项目即使代码仍在，也会从大厅消失。

[deploy.py](../ops/deploy.py) 将新 SHA 的映射复制到 `state/bindings/<SHA>.json`。[serve.py](../ops/serve.py) 通过 `WORKBENCH_BINDINGS` 加载对应快照。快照只保存映射，音频仍在 `root` 指向的目录。不要就地替换素材或手改历史快照。仅重启服务或对当前 SHA 再次使用 `--approve-core` 都不会刷新映射。

### 让页面和数据在同一次发布生效

1. **先准备。** 私下核实授权和题量，在服务器上准备独立、不可被投稿人继续改写的发布副本。用服务账号验证只读权限。在私有暂存目录准备合并后的完整映射，逐项对照当前快照、待发布配置和其他未发布变更。核对所有 `codes`、角色和试听开关。提前导出将切换的旧版本答卷。保留恢复用的原映射和旧数据。
2. **协调时机。** 能自动合并的 PR 可先保留为草稿。若必须同步上线，在转为可审查之前记录定时器原状态，暂时停止本实例的 `workbench-deploy.timer`，确认没有在途发布，也没有其他维护者手动发布。审核定时器和正式站可继续运行。单独停止定时器不会中断已经启动的发布服务。无需同步时也可先发布未绑定的代码，等后续新主线版本再启用项目。
3. **锁定目标。** 确认合并后的 `main` 包含所需页面，push CI 成功，目标提交与 `current` 不同。核对本次会带上的全部提交，包括其他项目。受控窗口内用同目录临时文件和原子替换写入完整的 `runtime/projects.json`，保留私有权限。不要把单项目示例覆盖到现有配置上。若主线已移动，先核实新的范围再继续。
4. **演练和切换。** 普通项目用已安装的 `workbench-deploy.service` 触发一次常规检查。程序会再次拉取最新主线、校验条件、冻结绑定、演练、备份并切换。含核心修改时要走下文的精确 SHA 审批流程。不要从 PR 目录运行发布程序。定时器和普通服务面向当时最新的 `main`，不会替某个 PR 预留版本。
5. **核验和收尾。** 对照实际 `/healthz` 中的 `release`、对应绑定快照、项目列表和三类角色，完成[公网验收](publishing.md)。成功后恢复定时器原状。若取消或演练失败，先确认正式版本、恢复或纠正待发布映射，再恢复原调度。若切换失败产生 `paused`，按下文回退流程排查，切勿直接解除暂停。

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
  "repo": "realogisosetsuna/listening-workbench",
  "python": "/srv/listening/venv/bin/python",
  "unit": "workbench.service",
  "listen": ["127.0.0.1:8080"],
  "port": 8080,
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

`state` 必须与安装目录 `$S` 一致。示例用 `/srv/listening` 作为占位。仅配置实际需要的附加路径。已有旧任务可将 `regions` 设为需要验证的地区键。操作前确认备份目录容量足以容纳演练副本和独立备份。

已有站点在启用定时器前，先把已验证的可回退代码放到 `$S/releases/legacy`，由 `$S/current` 软链接指向它。旧代码需兼容 `create_app(runtime_dir=...)`，如有必要在独立测试机验证原环境。旧版启动适配提供健康检查和空项目列表。全新站点可用已核准的本仓库首版作为该基线，初次创建数据库时单独运行一次 `WORKBENCH_RUNTIME=/private/runtime python -c 'from server import create_app; create_app()'`，替换示例路径。保留既有实例时不要重新引导正式库。

## 发布

```bash
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --stage-only "$PWD"
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --approve-core "$(git rev-parse HEAD)"
systemctl --user enable --now workbench-deploy.timer
```

第一步只在私有临时目录用 SQLite 在线备份、全新临时密钥及测试端口检查已复核的代码。核对三类角色、可见项目、旧任务音频、绑定及记录数量。不要对陌生代码运行此步骤。第二步仅在指定提交就是最新主分支且同一提交已通过 push CI 时允许部署。首次安装应确保服务具有开机启动配置，必要时单独启用用户服务。

定时器约每十分钟检查一次。仅自动发布受保护主分支中的普通项目文件和文档新增或修改。公共代码、依赖、工作流、删除、迁移等需要独立代码复核和按 SHA 提升。依赖及控制程序需单独更新。主分支上积累了核心改动时，后续项目也会等待这次提升。新任务在服务器完成授权绑定、独立演练和发布后才可访问。

## 回退与检查

```bash
systemctl --user status workbench-deploy.timer
journalctl --user -u workbench-deploy.service -n 40
curl -fsS http://127.0.0.1:8080/healthz
"$S/venv/bin/python" "$S/ops/deploy.py" --config "$S/deploy.json" --rollback
```

切换前通过 SQLite 在线备份保存答卷。检查健康端点失败会自动切回原代码并暂停自动发布。手动回退会先对上一版本及其绑定快照演练，也会暂停。维护者确认故障已排除后才可清除 `$S/paused` 标记。代码回退不覆盖正在收集的回答。仅允许向后兼容的数据变更自动上线。破坏性迁移需单独设计恢复和写入冻结方案。备份含私有答卷，定期检查容量与保留策略，切勿上传到 GitHub。

审查定时器的独立配置和权限见 [自动审查](automation.md)。
