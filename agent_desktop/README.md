# agent_desktop

`agent-desktop` CLI 的 shell-skill 包装：把桌面 GUI 子命令（快照 / 查找 / 点击 / 输入 / 窗口 / 应用 /
通知 / 截图）翻译成统一信封调用。动作语义、快照与 ref 规则全部来自它自带的技能文档：

```bash
agent-desktop skills get desktop          # 核心循环：snapshot → 动作 → 再验证
agent-desktop skills get platform         # 当前系统的差异（Windows 需 --headed 的动作等）
agent-desktop <command> --help            # 单个子命令的参数
```

## 二进制不入库

仓库只放 `skill.py`。执行前按下面顺序找可执行文件，任选一种放好后即可用：

1. 环境变量 `AGENT_DESKTOP_BIN`（绝对路径）
2. 技能目录下的 `agent-desktop.exe`（Windows）/ `agent-desktop`（Linux、macOS）
3. `PATH` 里的 `agent-desktop`

找不到时返回 `code=not_installed`。开发版本 1.0.2（协议 2.5）验证通过；更高版本只要子命令不变即可直接替换。

## 调用

```bash
python dp.py run agent_desktop '{"action":"status"}'
python dp.py run agent_desktop '{"action":"snapshot","app":"chrome.exe","interactive_only":true,"compact":true}'
python dp.py run agent_desktop '{"action":"click","ref":"@s8f3k2p9:e5"}'
```

`action` 用 agent-desktop 的子命令名（`list_apps` 与 `list-apps` 等价），参数用 snake_case 自动翻成
`--kebab-case`；未覆盖的参数用 `args=[...]` 透传，整条命令用 `action=raw, argv=[...]`。

注意 `type` / `double_click` / `focus` / `hover` / `drag` 在 Windows 上需要 `headed=true`（物理输入），
其余 ref 动作默认 headless 语义执行。
