# 自定义作答区

如果标准组件已经支持需要的交互，直接改 [task.json](project-api.md) 即可。要制作自己的量表、比较面板或排序控件，可复制 [custom 示例](../evaluations/custom)。

```bash
cp -R evaluations/custom evaluations/distance
python run.py --dev --project distance
```

在浏览器打开 [distance 演示](http://127.0.0.1:5000/#project=distance)。示例把五个距离标签映射为整数 1–5。听完后选「几步远」，保存并刷新应恢复选中状态，提交后导出应有 `state.locked.distance === 3`。

## 文件约定

| 文件 | 内容 |
| --- | --- |
| [task.json](../evaluations/custom/task.json) | 设置 `"renderer":"custom"`，声明步骤、字段和校验范围 |
| [page.html](../evaluations/custom/page.html) | 作答区 HTML 片段，使用语义化按钮、标签、键盘焦点 |
| [style.css](../evaluations/custom/style.css) | 独立样式，考虑窄屏与长文本 |
| [page.js](../evaluations/custom/page.js) | 注册一次视图回调，绑定交互事件 |

HTML、CSS、JS 每个文件最多 256 KiB，使用 UTF-8 普通文件。不写外链脚本、行内事件处理器或网络请求。三个文件由宿主装入同一受限 iframe。宿主已有播放器、标题、进度、保存状态、提交和导航按钮。试听模式及已完成的题目不挂载可编辑页面。

## 桥接 API

`page.js` 启动时可以直接使用 `window.workbench`。下例可替换 distance 示例中的 `page.js`，沿用同目录的 HTML 和任务定义。

```js
const group = document.querySelector('fieldset');
const output = document.querySelector('output');
const scores = [1, 2, 3, 4, 5];
let draft = {};

for (const score of scores) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = String(score);
  button.onclick = () => {
    draft = { ...draft, distance: score };
    output.textContent = '已选 ' + score;
    workbench.saveDraft(draft);
  };
  document.querySelector('.scale').append(button);
}

workbench.onView((view) => {
  draft = { ...view.draft };
  group.disabled = !view.ready;
  output.textContent = view.ready ? '当前评分 ' + (draft.distance ?? '待选') : '请先听完音频';
});
```

| 调用 | 行为 |
| --- | --- |
| `workbench.onView(fn)` | 注册唯一回调。收到初始题面或宿主同步状态时调用。请用已有草稿恢复界面，不要在回调内重复绑定监听器 |
| `workbench.play(track.id)` | 请求宿主播放或暂停本题某一条音轨。使用真实点击触发，避免浏览器拦截自动播放 |
| `workbench.saveDraft(values)` | 上报当前步骤的**完整草稿**。省略的字段会从本步骤草稿移除 |
| `workbench.submit(values)` | 提交建议值供宿主暂存。仍需听测者点击宿主页面的确认按钮才会锁定并前进 |

方法通过消息通道发送请求，不返回服务器保存凭证。用户以宿主的保存状态和步骤变化为准。

宿主在切题或确认步骤时销毁旧 iframe 和消息通道，再为可作答的新步骤挂载页面。因此可以在每个页面第一次收到视图时构建字段。后续视图仍要更新草稿和禁用状态。不能依赖旧页面变量跨步骤保存数据。

`saveDraft` 发送当前步骤的完整草稿。普通保存成功不会触发 `onView`，也不会用服务器回执覆盖已交给宿主的新输入。选择计数、当前分数等提示请在输入事件里立即更新，再在收到视图时校准。发生版本冲突时宿主会暂停编辑，显示本地及服务器内容供用户选择。`ready=false` 也可能表示存在冲突，避免一概提示“尚未听完”。离开页面前请以宿主的已保存提示为准。

回调中的 `view` 只包含以下内容。

| 属性 | 用法 |
| --- | --- |
| `tracks` | 按呈现顺序排列的音轨，含匿名 `id`、`role`、`label`、秒数 `duration` |
| `step` | 当前步骤的 `listen` 与 `fields` |
| `heard` | 已完整播放的音轨 ID 数组 |
| `draft` | 本步骤的草稿对象 |
| `locked` | 此前步骤已确认的只读答案 |
| `ready` | 宿主当前是否允许作答。为假时应禁用答题控件，仍可请求播放 |

A/B 题先用 `view.tracks.filter(t => t.role === 'candidate')` 取得候选，按当前顺序显示 `t.label`，选择时传回对应的 `t.id`。不要排序 ID、假定第一段一定是参考音，或把私有模型名写进代码。多阶段页面可根据 `view.step.fields` 生成本步骤控件。

## 权限和验证

宿主经 [sandbox.js](../static/sandbox.js) 与 [frame-bridge.js](../static/frame-bridge.js) 交换数据。页面没有宿主的 DOM、音频 URL、凭据或通用请求接口。请勿自行导航、请求外站、读取其他项目或保存用户身份。嵌入外部内容需先与维护者讨论。沙箱仍需配合代码审核。

答案应为普通 JSON 对象，键只能来自当前字段，桥接上限是序列化后 131072 个 JavaScript 字符单位。宿主与服务器还会校验权限、步骤、音轨、范围与版本。测试时请覆盖未听完、刷新、连续点击、无效评分、窄屏、断线以及提交失败后的恢复。提交前参考[贡献指南](../CONTRIBUTING.md)。
