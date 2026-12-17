# 方案便签 (PlanNote)

> 贴在各个 AI 对话窗口旁的轻量桌面方案便签：多平台跟 AI 聊方案，不再忘定论、不反复重讲。

![方案便签概览](assets/overview.jpg)

## 为什么做这个工具？

日常同时在多个 AI 客户端里讨论和推进方案时，经常会遇到三个痛点：
- **对话太长忘了定论**：聊了几十轮后，最终敲定的目的、方案和下一步淹没在聊天记录里。
- **换个 AI 就得从头搬运**：切到另一个模型或新对话时，不得不手动翻记录、拼上下文。
- **方案改来改去缺少溯源**：不知道某个方案为什么从 A 改成了 B，也没有清晰的人工确认状态。

**方案便签** 用最克制的方式解决这三件事：

1. **随窗绑定 · 独立记账**
   在受支持的桌面 AI 窗口标题栏旁挂载轻量「方案便签」按钮，点击才识别当前会话（零后台常驻盯屏），每个对话自带独立便签，不乱猜、不串台。
2. **三栏沉淀 · 演变可溯**
   只聚焦三件事：**任务目的 / 当前方案 / 下一步**。支持手动记录，也可接入当前对话 AI 顺手提炼变化并附原话出处；每条变更带明确检查状态（`未经检查` / `已确认` / `已修正` / `已撤回`），**AI 整理、人来拍板**。
3. **主动关联 · 共同演进**
   多段对话推进同一件事时，可手动勾选关联为「共同总账」：关联前旧史分账折叠保留，两处说法不同时并列展示待拍板；随时可解除关联并保留快照。
4. **脱敏交接 · 一拖续聊**
   换平台或新开窗口时，点击「准备交接」核对全文与来源——自动隐藏常见路径、URL 与疑似密钥/Token 所在行，支持手动抹除选中文字，直接**拖进目标输入框**（绝不自动发送）。

---

## 支持平台（Windows）

目前面向 **Windows 10 / 11** 桌面端：
- **Codex 桌面端**（标题栏跟随 + 会话识别 + 可选 Hook 联动）
- **Antigravity 桌面端**（标题栏跟随 + 会话识别 + 可选 Hook 联动）
- **DeepSeek 桌面端**（标题栏跟随 + 本地会话识别与读取）
- **Multica 浏览器端**（可选会话与评论读取）
- 也可完全独立作为 **本地跨工具方案便签** 手动建账、关联总账和脱敏拖放交接。

---

## 快速开始

### 环境要求
- Windows 10 / 11
- Python 3.10+（推荐 Python 3.12，需包含标准库 `tkinter`）

### 1. 安装依赖

```powershell
git clone https://github.com/yzh5310/plan-note.git
cd plan-note
pip install -r requirements.txt
```

### 2. 先体验匿名交接预览（零配置、不影响真实数据）

双击根目录的 **`交接预览.cmd`**，或在终端运行：

```powershell
python preview.py sample
```

这会在独立隔离目录生成匿名示例便签，你可以直接体验三栏总账、演变时间线、手动记变化、关联总账，以及「准备交接 → 脱敏 → 拖给智能体」（配合 `python preview.py receiver` 本机练习框测试拖放）。

### 3. 日常启动

双击根目录的 **`启动方案便签.cmd`**，或在终端运行：

```powershell
pythonw launcher.pyw
```

- 仅启动标题栏跟随按钮（不立即弹出主窗口）：
  ```powershell
  pythonw launcher.pyw --button
  ```
- 单独打开便签主窗口：
  ```powershell
  pythonw plannote/window.pyw
  ```

所有本地数据默认保存在 `%LOCALAPPDATA%\CrossPlanNote-Fusion\notes.sqlite`，纯本地 SQLite 存储，不上传云端。

---

## 可选：接入当前对话 AI 自动读写（Hook 联动）

方案便签支持通过 `plannote/ai_bridge.py` 让当前正在对话的 AI（Codex / Antigravity）在**已绑定便签的会话**里自动感知当前总账，并在方案有实质变化时顺手写入一条「未经检查」记录（绝不覆盖你已确认的决定；未绑定会话毫秒级静默跳过）：

```powershell
# 安装到 Codex / Antigravity 的 hooks.json（无损合并）
python -m plannote.ai_bridge install-hooks

# 卸载 Hook
python -m plannote.ai_bridge uninstall-hooks
```

> 如需使用旧版独立后台轮询守护进程（调用 DeepSeek API 自动整理），可复制 `config.example.toml` 为 `config.toml` 并填入 API Key 后运行 `python -m plannote.daemon`。日常更推荐零后台守护的「手动 + 当前对话 AI 联动」模式。

---

## 设计底线

- **AI 整理，人拍板**：AI 写入的变化默认标记为「未经检查」，冲突候选项并列展示，不覆盖用户已确认结论。
- **不自动乱合并**：不同对话默认独立记账，仅在用户主动勾选并确认范围后才建立共同总账。
- **不自动代发送**：拖放交接只写入目标输入框文本（`CF_UNICODETEXT`），绝不模拟回车发送。
- **隐私优先与本地可回退**：交接前自动遮蔽常见疑似凭据与路径行，支持手动隐去敏感词；数据与快照均存本机。

---

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## License

[MIT License](LICENSE)
