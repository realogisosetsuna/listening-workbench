# 接入一项听测实验

第一次使用可先照着[一题三音轨的完整发布示例](publishing.md)验证，再查本页的字段和接口。

同一仓库内，每个实验占一个 `evaluations/<slug>/` 目录。目录名决定链接 `/#project=<slug>` 和数据绑定。使用小写字母或数字开头，其余可包含小写字母、数字、短横线、下划线，总长最多 80 个字符。新接口与已有方言和情感任务共用登录会话，单独存储实验版本及回答。

## 1. 选择一个起点

| 样例 | 适用实验 |
| --- | --- |
| [single](../evaluations/single/task.json) | 单音频，评分、分类、文本转写 |
| [ab](../evaluations/ab/task.json) | 参考音、多个盲听候选、允许平局 |
| [panel](../evaluations/panel/task.json) | 候选逐条打分，再整体排序 |
| [staged](../evaluations/staged/task.json) | 先确认初判，再看提示评分 |
| [custom](../evaluations/custom/task.json) | 在受限页面中实现自定义交互 |

从仓库根目录运行以下命令。演示仅在回环地址启动，使用新生成的测试音和临时访问码，退出后丢弃测试记录。

```bash
cp -R evaluations/ab evaluations/my-listening
python run.py --dev --project my-listening
```

公开仓库只存放可以公开的页面定义和示例。不要提交真实录音、凭据、答案表、实验对象身份、模型名称映射或服务器路径。需要保密的逐题描述可使用下方的私有占位符。自助模式下请勿用题目级 `steps` 改写公开规则。公共定义里的提示即使延迟展示，任何人仍能从仓库读到。

### 逐题保密提示

自助项目可在第 2 步及后续步骤的题干 `label` 中添加一个限定可选词的占位符。例如公开定义写 `"label": "语气符合「{{private:低声耳语|兴高采烈}}」吗"`。每道私有题目复制完整的 `steps` 数组，将这处题干替换为 `"label": "语气符合「低声耳语」吗"` 或 `"label": "语气符合「兴高采烈」吗"`。每题都要填齐占位符。前一步提交后，题目接口才返回该题的下一步描述。

**候选词表是公开的，具体哪道题用了哪个词由私有题单指定。** 选择 2 至 100 个不同的词或短语，每个最多 120 字符，用竖线分隔。占位符之外必须保留固定的提问文字。系统逐题核对其余文案、步骤顺序、问题编号、题型、必听条件、选项和分值范围。请确认公开措辞和映射均适合实验，勿把答案、身份或模型映射作提示。词表本身也要保密或需要逐题改变规则时，请安排私下审核和手工绑定。

## 2. 编写 task.json

```json
{
  "title": "偏好比较",
  "description": "听完所有候选后选出最自然的一段。",
  "renderer": "standard",
  "shuffle": true,
  "steps": [
    {
      "listen": ["candidate"],
      "fields": [
        {"id":"winner","kind":"pick","label":"哪一段更自然？","tie":true},
        {"id":"note","kind":"text","label":"原因","optional":true,"limit":300}
      ]
    }
  ]
}
```

`title` 和 `steps` 必填。`renderer` 默认为 `standard`。设为 `custom` 时同目录还需提供 `page.html`、`style.css`、`page.js`。宿主页统一处理登录、播放、保存、提交和导航。自定义页面通过 [桥接脚本](../static/frame-bridge.js) 接收当前题面和报告操作，不持有正式凭据。默认 `shuffle: true` 按人、版本和题目稳定打乱候选顺序，保留参考音和目标音的位置。关闭后使用清单顺序。

每个步骤包含 `listen` 与 `fields`。前者是必听音轨角色数组，接受 `target`、`reference`、`candidate`。例如 `["candidate"]` 要求所有候选都听完。`[]` 表示本步骤没有额外听音要求。后者是问题列表。每个字段需要唯一的 `id`、题面 `label`、类型 `kind`。默认必答，可通过 `optional: true` 允许省略。所有步骤的字段编号必须互不重复。

| kind | 配置 | 提交值 |
| --- | --- | --- |
| `choice` | `options` 字符串数组 | 单个选项字符串 |
| `multiple_choice` | `options`，可选 `min`、`max` | 去重选项数组 |
| `text` | 可选 `limit`，默认 2000，最多 10000 | 字符串 |
| `scale` | 整数 `min` 和 `max` | 闭区间内的整数 |
| `pick` | 可选 `tie: true` | 一个候选匿名 ID 或允许时的 `"tie"` |
| `rank` | 无 | 按偏好排序的全部候选匿名 ID，各出现一次 |
| `each_scale` | 整数 `min` 和 `max` | 键为所有候选匿名 ID，值为整数分数 |
| `interval` | 无 | `{"track":"匿名ID","start":0.1,"end":0.5}`，单位秒，起点小于终点，不能越界 |

比较、排序和逐条评分需要至少两条候选。不要把 A、B、C 等显示标签或数组索引直接保存。以服务端给出的音轨顺序显示标签，提交对应的匿名 ID。不要自行按 ID 排序。

## 3. 在私有目录准备音频

每个数据目录包含一个 UTF-8 的 `manifest.jsonl`。每行一题，题号在项目版本内唯一。下例配合第 2 节只听候选的 `winner` / `note` 定义。如果沿用第 1 节复制的原版 `ab`，每行还要有 `reference`，字段为 `pick` / `comment`，请使用[带参考音的题单](publishing.md)。

```jsonl
{"id":"q1","tracks":[{"id":"m1","role":"candidate","path":"audio/u1-m1.wav"},{"id":"m2","role":"candidate","path":"audio/u1-m2.wav"}]}
{"id":"q2","tracks":[{"id":"m1","role":"candidate","path":"audio/u2-m1.wav"},{"id":"m2","role":"candidate","path":"audio/u2-m2.wav"}]}
```

- `tracks` 每题 1 到 64 段，每条包含私有 `id`、`role` 和相对 `path`。同一题的音轨编号不得重复。
- 版本号、题号、音轨编号和字段编号以英文字母或数字开头，总长最多 100，可包含点、短横线和下划线。保留字为 `tie`、`constructor`、`prototype`。
- 支持 16 位 PCM WAV，单声道或立体声，采样率 8–192 kHz。单文件与整份清单各限 64 MiB。数据目录内的路径不允许绝对路径、上级目录或符号链接。建议使用只读冻结副本。
- 手工绑定时可逐题提供完整 `steps` 替代公共步骤，以便每题有不同的描述、选项或听音要求。首个步骤确认之前不会通过题目接口发送后续提示。

预览会执行当前分支代码。使用授权音频前，确认单人开发环境、代码和依赖均可信，无法确认时只使用合成音。下例中的环境变量由开发者设置，指向含清单的目录。

```bash
python run.py --dev --project my-listening --data "$MY_DATASET"
```

## 4. 授权发布与版本

新项目优先使用[私有自助登记](publishing.md)，由站长一次性授权。自助项目仅支持通用（`standard`）和自定义（`custom`）作答区，私有题单必须保留 `task.json` 规定的评分规则，允许按[逐题保密提示](#逐题保密提示)填充公开候选中的指定提示。服务器运行目录的 `projects.json` 只管理手工项目。部署程序会把它与已核验的自助申请合并。使用本仓库部署程序时，正式进程加载与当前部署 SHA 对应的私有绑定快照。请遵循[绑定时机与切换流程](deployment.md)，仅修改待发布文件不会立即改变正在运行的站点。下例路径和凭据 ID 均为占位示例，`codes` 填写 `credentials.json` 中的凭据 **ID**，不要填写访问码本身。

```json
{
  "my-listening": {
    "root": "/srv/listening/releases/preference-v1",
    "version": "v1",
    "codes": ["project-owner", "volunteers"],
    "listener_visible": false
  }
}
```

启用自助后，初始化会记录历史手工项目所需的凭据角色，新发布的两类项目都在快照中保存角色。启动或回退时取快照、当前手工配置或自助授权、现有凭据的交集，同一 ID 还须角色一致。准备好服务器数据与授权后，由部署流程验证并重启加载。未绑定的模块在生产环境不可访问。所有角色都必须列于 `codes`，开发者也一样。试听者还需开启 `listener_visible`，且始终只读。授予开发者权限前请确认其有权查看项目内所有人的回答。旧任务的地区权限由原有配置控制。

应用启动时会核对任务定义、清单及音频内容，并在数据库中登记版本指纹。自定义页的三个文件也计入指纹。改变这些内容后须使用新版本号，旧版本的记录保留在数据库。访问授权可以单独调整。运行中替换音频会使播放请求失败，避免悄悄改变已发布的题目。

切换版本前，协作者先导出或确认原版答卷安排。自助项目首次登记不加 `--replace-version`。已有项目从当前的 `v1` 换成 `v2` 时使用 `--version v2 --replace-version v1`，详见[换版示例](../CONTRIBUTING.md#现有项目从-v1-换到-v2)。线上统计和导出接口只展示当前绑定版本。换版后可由站长[导出自助项目旧版](owner-guide.md#换版后再导出旧答卷)。实验版本与用户、题目共同确定回答记录。同角色使用同一固定代号时会共享进度，请在同一个实验内约定唯一代号。

## 5. API 与导出核对

这些接口由宿主页使用。所有请求需要登录，写入还需 `X-Workbench-Session` 会话头。前端自定义页面应使用上面的桥接脚本。

| 请求 | 返回与约束 |
| --- | --- |
| `GET /api/projects` | 当前身份可访问项目的 `projects` 数组，含题数、进度和首个未完成题号 `resume` |
| `GET /api/projects/<slug>/items/<n>` | 题号从 1 开始，返回版本、匿名音轨、当前步骤、已锁字段摘要、已听记录、草稿和修订号 |
| `GET /api/projects/<slug>/items/<n>/audio/<token>` | 只读取当前参与者、当前题和版本的已授权音轨，去掉原始 WAV 元数据 |
| `PUT /api/projects/<slug>/items/<n>` | 保存草稿或提交当前步骤，返回最新题面 |
| `GET /api/projects/<slug>/stats` | 开发者按人查看正式提交和草稿数量 |
| `GET /api/projects/<slug>/export` | 开发者下载当前版本的 JSON |

PUT 示例中的匿名音轨 ID 需要替换为本题实际值。

```json
{
  "version": "v1",
  "revision": 0,
  "heard": ["track-token-1", "track-token-2"],
  "values": {"winner":"track-token-2"},
  "confirm": true
}
```

`heard` 为累计的完整播放记录，不能撤回。播放行为由浏览器记录，此信号用于流程约束，不能独立证明用户认真听完。仅保存听音进度时可以提交空的 `values` 和 `confirm: false`。草稿是当前步骤的完整快照，允许部分回答。确认后锁定当前步骤。最后一步确认才计为整题完成。并发修改返回 HTTP 409 和 `current`，请提示用户对照草稿。实验版本改变也会返回 409，须重新打开项目。请求体受公共服务 256 KiB 限制。

导出中 `answers` 每行对应一个人对一道题的当前记录。正式分析按 `done: true` 筛选，按需排除开发者的测试结果。`state.locked` 为已确认回答，`state.draft` 为部分回答。`track_map` 保留呈现顺序，记录匿名 `id`、原始 `source` 和 `role`。分析偏好、逐条分数和重复题时，用**本行**映射表还原原始身份。不同人或不同题的匿名 ID 不可直接比较。导出的参与者代号、回答和盲测身份映射均需按实验授权范围保存。
